"""Open Food Facts / Open Beauty Facts / Open Products Facts.

Exact barcode lookups, US-filtered daily delta exports, and brand/category
discovery. Label text is contributor-entered: stored verbatim with its source,
never treated as a certification.
"""
from __future__ import annotations

import gzip
import io
import json
import re

from .. import queue, store
from ..identifiers import InvalidIdentifier, normalize_gtin
from ..ingredients import parse_label
from ..http import NotFound
from ..registry import Ctx, handler
from .notices import relink_identifier

SITES = {
    "openfoodfacts": "https://world.openfoodfacts.org",
    "openbeautyfacts": "https://world.openbeautyfacts.org",
    "openproductsfacts": "https://world.openproductsfacts.org",
    "openpetfoodfacts": "https://world.openpetfoodfacts.org",
}
FIELDS = ("code,product_name,product_name_en,generic_name,brands,brand_owner,quantity,product_quantity,"
          "product_quantity_unit,countries_tags,lang,ingredients_text,ingredients_text_en,allergens_tags,"
          "traces_tags,additives_tags,labels_tags,labels,categories_tags,last_modified_t,rev,"
          "image_ingredients_url,manufacturing_places,origins,emb_codes")

_SIZE = re.compile(r"^\s*(\d+(?:[.,]\d+)?)\s*(fl\.?\s*oz|oz|lb|g|kg|ml|l|cl|ct|count)\b", re.I)


def _kind(site: str, cats: list[str]) -> str:
    if site == "openbeautyfacts":
        return "personal_care" if any(c in cats for c in ("en:shampoos", "en:toothpastes", "en:deodorants",
                                                            "en:hair-care", "en:oral-care")) else "cosmetic"
    if site == "openproductsfacts":
        return "consumer_good"
    if site == "openpetfoodfacts":
        return "pet_food"
    if any("dietary-supplements" in c or c == "en:supplements" for c in cats):
        return "supplement"
    if "en:beverages" in cats or "en:drinks" in cats:
        return "drink"
    return "food"


def _market(countries: list[str]) -> str:
    return "US" if "en:united-states" in countries else "INTL"


def _organic_category(wording: str) -> tuple[str | None, int | None]:
    w = wording.lower()
    if re.search(r"100\s*%\s*organic|100 percent organic", w):
        return "100_percent_organic", 100
    if "made with organic" in w:
        return "made_with_organic", 70
    if re.fullmatch(r"(en:)?organic|certified organic", w.strip()):
        return "organic", 95
    return None, None   # e.g. 'en:usda-organic' seal alone does not say which category


def ingest_off_product(conn, site: str, p: dict, *, is_fixture=False) -> str | None:
    raw_code = str(p.get("code") or "").strip()
    if not raw_code:
        return None
    try:
        gtin = normalize_gtin(raw_code)
        scheme, value = "gtin", gtin
    except InvalidIdentifier:
        # Store-internal / malformed codes: keep under the OFF code scheme, never as a GTIN.
        scheme, value = "off_code", raw_code
    url = f"{SITES[site]}/product/{raw_code}"
    countries = p.get("countries_tags") or []
    market = _market(countries)
    cats = p.get("categories_tags") or []
    name = p.get("product_name_en") or p.get("product_name") or p.get("generic_name")
    brand = (p.get("brands") or "").split(",")[0].strip() or None
    qty = p.get("quantity")
    sv = su = None
    m = _SIZE.match(qty or "")
    if m:
        sv, su = float(m.group(1).replace(",", ".")), m.group(2).lower().replace(" ", "")
    with conn.transaction():
        obs = store.observe(conn, site, raw_code, p, url=url, is_fixture=is_fixture)
        pid, created = store.get_or_create_product(
            conn, scheme, value, kind=_kind(site, cats), market="US" if market == "US" else "INTL",
            fields={"canonical_name": name, "brand": brand, "manufacturer": p.get("brand_owner"),
                    "size_text": qty, "size_value": sv, "size_unit": su, "language": p.get("lang")},
            source_id=site, raw_value=raw_code, is_fixture=is_fixture)
        if created and scheme == "gtin":
            relink_identifier(conn, "gtin", value)
        store.add_identifier(conn, pid, "off_code", raw_code, source_id=site, raw_value=raw_code) \
            if scheme == "gtin" else None
        if countries:
            store.add_claim(conn, "product", pid, "countries_sold", ", ".join(countries), source_id=site,
                            observation_id=obs, source_url=url, normalized_value=countries)
        text = p.get("ingredients_text_en") or p.get("ingredients_text")
        lang = "en" if p.get("ingredients_text_en") else p.get("lang")
        list_kind = "inci" if site == "openbeautyfacts" else (
            "materials" if site == "openproductsfacts" else "ingredients")
        parsed = parse_label(text) if text else None
        fid, new_version = store.store_formulation(
            conn, pid, market=market, source_id=site, observation_id=obs, source_url=url,
            ingredients_text=text, parsed=parsed, list_kind=list_kind, label_language=lang,
            label_version=str(p.get("rev")) if p.get("rev") else None)
        if text:
            store.add_claim(conn, "formulation", fid, "ingredients_text", text, source_id=site,
                            observation_id=obs, source_url=url, scope={"product_id": pid, "market": market},
                            verification_state="unverified")
            store.close_gap(conn, pid, "ingredients", site)
            if new_version:
                store.open_origin_gaps(conn, fid, pid)
        else:
            store.open_gap(conn, pid, "ingredients", priority=30)
            store.record_check(conn, pid, "ingredients", site, "no ingredient text published")
            if p.get("image_ingredients_url"):
                queue.enqueue(conn, "ai.ocr_label", f"ai.ocr_label:{pid}",
                              {"product_id": pid, "image_url": p["image_ingredients_url"], "source": site},
                              priority="gap")
        # Published tags kept as claims for cross-checking (not as label text).
        for fld in ("allergens_tags", "traces_tags", "additives_tags"):
            if p.get(fld):
                store.add_claim(conn, "formulation", fid, fld, ", ".join(p[fld]), source_id=site,
                                observation_id=obs, source_url=url, normalized_value=p[fld])
        for tag in p.get("labels_tags") or []:
            ctype = ("halal" if "halal" in tag else "organic" if "organic" in tag else
                     "kosher" if "kosher" in tag else None)
            if not ctype:
                continue
            cid = store.add_claim(conn, "product", pid, f"label_{ctype}", tag, source_id=site,
                                  observation_id=obs, source_url=url, verification_state="unverified",
                                  identity_issue="contributor-entered label tag; certificate not verified")
            cat, minpct = _organic_category(tag) if ctype == "organic" else (None, None)
            conn.execute(
                """INSERT INTO label_claims (product_id, claim_type, label_wording, label_category,
                                             regulatory_min_pct, claim_id)
                   VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                (pid, ctype, tag, cat, minpct, cid))
        store.bump_coverage(conn, site, (cats[0] if cats else "uncategorized"), market,
                            with_ingredients=bool(text))
    return pid


@handler("off.product")
def h_off_product(ctx: Ctx):
    code = ctx.payload["barcode"]
    site = ctx.payload.get("site", "openfoodfacts")
    pid = store.find_product(ctx.conn, "gtin", code)
    try:
        data = ctx.get_json(site, f"{SITES[site]}/api/v2/product/{code}.json", {"fields": FIELDS})
    except Exception as e:
        if type(e).__name__ == "NotFound":
            data = {"status": 0}
        else:
            raise
    if data.get("status") == 1 and data.get("product"):
        prod = dict(data["product"])
        prod.setdefault("code", code)
        ingest_off_product(ctx.conn, site, prod, is_fixture=ctx.is_fixture)
    else:
        if pid:
            store.open_gap(ctx.conn, pid, "ingredients", priority=30)
            store.record_check(ctx.conn, pid, "ingredients", site, "barcode not found")
        # Try the sibling databases for non-food goods.
        nxt = {"openfoodfacts": "openbeautyfacts", "openbeautyfacts": "openproductsfacts"}.get(site)
        if nxt:
            ctx.enqueue("off.product", f"off.product:{nxt}:{code}", {"barcode": code, "site": nxt},
                        priority="gap")


@handler("off.discover")
def h_off_discover(ctx: Ctx):
    """Search US products by brand or category, page by page."""
    site = ctx.payload.get("site", "openfoodfacts")
    page = ctx.payload.get("page", 1)
    params = {"countries_tags_en": "united-states", "page": page, "page_size": 100, "fields": FIELDS,
              "sort_by": "last_modified_t"}
    for k in ("brands_tags", "categories_tags"):
        if ctx.payload.get(k):
            params[k] = ctx.payload[k]
    try:
        data = ctx.get_json(site, f"{SITES[site]}/api/v2/search", params)
    except NotFound:
        data = {}   # past the last page
    prods = data.get("products", [])
    for p in prods:
        ingest_off_product(ctx.conn, site, p, is_fixture=ctx.is_fixture)
    key = ctx.payload.get("brands_tags") or ctx.payload.get("categories_tags") or "all"
    if len(prods) == params["page_size"] and page < 1000:
        nxt = dict(ctx.payload, page=page + 1)
        ctx.enqueue("off.discover", f"off.discover:{site}:{key}:{page + 1}", nxt, priority="discovery")
    store.mark_fetch(ctx.conn, site, f"discover:{key}", ok=True, cursor={"page": page}, items=len(prods))


DELTA_INDEX = "https://static.openfoodfacts.org/data/delta/index.txt"


@handler("off.delta")
def h_off_delta(ctx: Ctx):
    """Daily delta exports: enqueue each new file once."""
    cursor = store.get_cursor(ctx.conn, "openfoodfacts", "delta")
    done = set(cursor.get("files", []))
    raw = ctx.get_bytes("openfoodfacts", DELTA_INDEX).decode()
    files = [f.strip() for f in raw.splitlines() if f.strip().endswith(".json.gz")]
    for f in sorted(files):
        if f not in done:
            ctx.enqueue("off.delta_file", f"off.delta_file:{f}", {"file": f}, priority="refresh")
    store.mark_fetch(ctx.conn, "openfoodfacts", "delta", ok=True,
                     cursor={"files": sorted(done | set(files))[-60:]}, items=len(files) - len(done & set(files)))


@handler("off.delta_file")
def h_off_delta_file(ctx: Ctx):
    f = ctx.payload["file"]
    start = ctx.checkpoint.get("line", 0)
    blob = ctx.get_bytes("openfoodfacts", f"https://static.openfoodfacts.org/data/delta/{f}")
    n = 0
    with gzip.open(io.BytesIO(blob), "rt", encoding="utf-8") as fh:
        for i, line in enumerate(fh):
            if i < start:
                continue
            try:
                p = json.loads(line)
            except json.JSONDecodeError:
                continue
            if "en:united-states" in (p.get("countries_tags") or []):
                ingest_off_product(ctx.conn, "openfoodfacts", p, is_fixture=ctx.is_fixture)
                n += 1
            if i % 500 == 0:
                ctx.heartbeat({"line": i})
    ctx.stats["ingested"] = n
