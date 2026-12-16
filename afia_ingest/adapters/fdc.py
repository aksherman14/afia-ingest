"""USDA FoodData Central Branded Foods: brand-owner-submitted ingredient lists by GTIN."""
from __future__ import annotations

import csv
import io
import re
import zipfile

from .. import store
from ..config import settings
from ..http import PermanentError
from ..identifiers import InvalidIdentifier, normalize_gtin
from ..ingredients import parse_label
from ..registry import Ctx, handler
from .notices import _date, relink_identifier

BASE = "https://api.nal.usda.gov/fdc/v1"


def ingest_fdc_food(conn, f: dict, *, expected_gtin: str | None = None, is_fixture=False) -> str | None:
    try:
        gtin = normalize_gtin(f.get("gtinUpc") or "")
    except InvalidIdentifier:
        return None
    if expected_gtin and gtin != expected_gtin:
        return None     # search hit for a different barcode: never attach
    url = f"https://fdc.nal.usda.gov/food-details/{f['fdcId']}/nutrients"
    market = "US" if (f.get("marketCountry") or "United States") == "United States" else "INTL"
    with conn.transaction():
        obs = store.observe(conn, "usda_fdc", str(f["fdcId"]), f, url=url,
                            published_at=_date(f.get("publishedDate")), is_fixture=is_fixture)
        pid, created = store.get_or_create_product(
            conn, "gtin", gtin, kind="drink" if "beverage" in (f.get("brandedFoodCategory") or "").lower() else "food",
            market=market, fields={"canonical_name": f.get("description"), "brand": f.get("brandName") or f.get("brandOwner"),
                                   "manufacturer": f.get("brandOwner"), "size_text": f.get("packageWeight")},
            source_id="usda_fdc", raw_value=f.get("gtinUpc"), is_fixture=is_fixture)
        if created:
            relink_identifier(conn, "gtin", gtin)
        store.add_identifier(conn, pid, "fdc_id", str(f["fdcId"]), source_id="usda_fdc")
        text = f.get("ingredients")
        fid, new = store.store_formulation(
            conn, pid, market=market, source_id="usda_fdc", observation_id=obs, source_url=url,
            ingredients_text=text, parsed=parse_label(text) if text else None,
            label_version=f.get("modifiedDate") or f.get("publishedDate"),
            effective_from=_date(f.get("modifiedDate") or f.get("publishedDate")))
        if text:
            store.add_claim(conn, "formulation", fid, "ingredients_text", text, source_id="usda_fdc",
                            observation_id=obs, source_url=url, published_at=_date(f.get("publishedDate")),
                            scope={"product_id": pid, "gtin": gtin}, verification_state="verified")
            store.close_gap(conn, pid, "ingredients", "usda_fdc")
            if new:
                store.open_origin_gaps(conn, fid, pid)
        store.bump_coverage(conn, "usda_fdc", f.get("brandedFoodCategory") or "uncategorized", market,
                            with_ingredients=bool(text))
    return pid


@handler("fdc.gtin")
def h_fdc_gtin(ctx: Ctx):
    gtin = ctx.payload["gtin"]
    if not settings.fdc_api_key and not ctx.is_fixture:
        from ..http import PermanentError
        raise PermanentError("FDC_API_KEY not configured")
    data = ctx.get_json("usda_fdc", f"{BASE}/foods/search",
                        {"query": gtin.lstrip("0"), "dataType": "Branded", "pageSize": 25,
                         "api_key": settings.fdc_api_key or "fixture"})
    hit = None
    for f in data.get("foods", []):
        hit = ingest_fdc_food(ctx.conn, f, expected_gtin=gtin, is_fixture=ctx.is_fixture) or hit
    pid = store.find_product(ctx.conn, "gtin", gtin)
    if not hit and pid:
        store.record_check(ctx.conn, pid, "ingredients", "usda_fdc", "no exact GTIN match")


@handler("fdc.discover")
def h_fdc_discover(ctx: Ctx):
    if not settings.fdc_api_key and not ctx.is_fixture:
        from ..http import PermanentError
        raise PermanentError("FDC_API_KEY not configured")
    page = ctx.payload.get("page", 1)
    q = ctx.payload.get("query", "*")
    data = ctx.get_json("usda_fdc", f"{BASE}/foods/search",
                        {"query": q, "dataType": "Branded", "pageSize": 200, "pageNumber": page,
                         "sortBy": "publishedDate", "sortOrder": "desc", "api_key": settings.fdc_api_key or "fixture"})
    foods = data.get("foods", [])
    for f in foods:
        ingest_fdc_food(ctx.conn, f, is_fixture=ctx.is_fixture)
    if foods and page < data.get("totalPages", 0) and page < 50:
        ctx.enqueue("fdc.discover", f"fdc.discover:{q}:{page + 1}", dict(ctx.payload, page=page + 1))


# ------------------------------------------------------------------ Branded Foods full release
DOWNLOAD_PAGE = "https://fdc.nal.usda.gov/download-datasets/"
_RELEASE = re.compile(r"FoodData_Central_branded_food_csv_(\d{4}-\d{2}-\d{2})\.zip")


def _iso(d: str | None) -> str | None:
    """FDC CSV dates are YYYY-MM-DD or M/D/YYYY."""
    if not d:
        return None
    d = d.strip()
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", d)
    return f"{m.group(3)}-{int(m.group(1)):02d}-{int(m.group(2)):02d}" if m else d[:10]


def _rows(z: zipfile.ZipFile, suffix: str):
    name = next((n for n in z.namelist() if n.lower().endswith(suffix)), None)
    if not name:
        raise PermanentError(f"FDC release has no {suffix}")
    with z.open(name) as raw:
        yield from csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8", errors="replace", newline=""))


def ingest_fdc_release(ctx, path: str, *, start_row: int = 0) -> dict:
    """Newest record per GTIN, in the same shape as the API, through ingest_fdc_food:
    stored fields are only filled when empty, labels are versioned per source."""
    csv.field_size_limit(10_000_000)
    with zipfile.ZipFile(path) as z:
        best: dict[str, tuple[str, int]] = {}          # gtin -> (date, fdc_id)
        for r in _rows(z, "branded_food.csv"):
            try:
                g = normalize_gtin(r.get("gtin_upc") or "")
            except InvalidIdentifier:
                continue
            date = _iso(r.get("modified_date") or r.get("available_date")) or ""
            fid = int(r["fdc_id"])
            if g not in best or (date, fid) > best[g]:
                best[g] = (date, fid)
        keep = {fid for _, fid in best.values()}
        ctx.heartbeat({**ctx.checkpoint, "gtins": len(best)})
        desc: dict[int, tuple[str, str]] = {}
        for r in _rows(z, "food.csv"):
            try:
                fid = int(r["fdc_id"])
            except (KeyError, ValueError):
                continue
            if fid in keep:
                desc[fid] = (r.get("description") or "", _iso(r.get("publication_date")) or "")
        stats = {"gtins": len(best), "ingested": 0, "skipped": 0, "bad": 0}
        for i, r in enumerate(_rows(z, "branded_food.csv")):
            if i < start_row:
                continue
            if i % 2000 == 0:
                ctx.heartbeat({**ctx.checkpoint, "row": i, **stats})
            try:
                fid = int(r["fdc_id"])
            except (KeyError, ValueError):
                continue
            if fid not in keep:
                continue
            d, pub = desc.get(fid, ("", ""))
            f = {"fdcId": fid, "gtinUpc": r.get("gtin_upc"), "description": d or r.get("short_description"),
                 "brandOwner": r.get("brand_owner") or None, "brandName": r.get("brand_name") or None,
                 "ingredients": (r.get("ingredients") or "").strip() or None,
                 "brandedFoodCategory": r.get("branded_food_category") or None,
                 "packageWeight": r.get("package_weight") or None,
                 "marketCountry": r.get("market_country") or "United States",
                 "modifiedDate": _iso(r.get("modified_date")), "publishedDate": pub or _iso(r.get("available_date")),
                 "discontinuedDate": _iso(r.get("discontinued_date"))}
            f = {k: v for k, v in f.items() if v not in (None, "")}
            try:
                if ingest_fdc_food(ctx.conn, f, is_fixture=ctx.is_fixture):
                    stats["ingested"] += 1
                else:
                    stats["skipped"] += 1
            except Exception as e:
                stats["bad"] += 1
                store.review(ctx.conn, "bulk_record", f"usda_fdc:{fid}", f"release record not stored: {e!r}"[:300], {})
    return stats


@handler("fdc.bulk")
def h_fdc_bulk(ctx: Ctx):
    """Import the newest Branded Foods release once; later releases are picked up when published."""
    from . import bulkfiles
    page = ctx.get_bytes("usda_fdc", DOWNLOAD_PAGE).decode("utf-8", "replace")
    releases = sorted(set(_RELEASE.findall(page)))
    if not releases:
        raise PermanentError("no Branded Foods CSV release found on the FDC download page")
    rel = ctx.payload.get("release") or releases[-1]
    cur = store.get_cursor(ctx.conn, "usda_fdc", "bulk")
    if cur.get("release") == rel and cur.get("complete"):
        ctx.stats["already_imported"] = rel
        return
    started = ctx.checkpoint.get("started") or ctx.conn.execute("SELECT now()::text AS t").fetchone()["t"]
    ctx.heartbeat({**ctx.checkpoint, "started": started, "release": rel})
    name = f"FoodData_Central_branded_food_csv_{rel}.zip"
    path = bulkfiles.download(ctx, "usda_fdc", f"https://fdc.nal.usda.gov/fdc-datasets/{name}", name)
    stats = ingest_fdc_release(ctx, path, start_row=int(ctx.checkpoint.get("row", 0)))
    with ctx.conn.transaction():
        store.observe(ctx.conn, "usda_fdc", f"release:{rel}", {"release": rel, **stats},
                      url=DOWNLOAD_PAGE, is_fixture=ctx.is_fixture)
        # Single-barcode searches queued before the import ask the same database: settled.
        n = ctx.conn.execute(
            """UPDATE jobs SET status='skipped', finished_at=now(), lease_until=NULL,
                      last_error='answered by FDC Branded Foods release ' || %s
                WHERE kind='fdc.gtin' AND status='queued' AND created_at < %s::timestamptz""",
            (rel, started)).rowcount
        store.mark_fetch(ctx.conn, "usda_fdc", "bulk", ok=True, items=stats["ingested"],
                         cursor={"release": rel, "complete": True, **stats, "lookups_settled": n})
    ctx.stats.update(stats, lookups_settled=n)
    if not ctx.is_fixture:
        bulkfiles.remove(name)
