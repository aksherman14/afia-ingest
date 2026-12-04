"""USDA FoodData Central Branded Foods: brand-owner-submitted ingredient lists by GTIN."""
from __future__ import annotations

from .. import store
from ..config import settings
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
