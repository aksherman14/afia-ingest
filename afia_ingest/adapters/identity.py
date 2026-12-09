"""Barcode -> brand/model lookup (UPCitemdb) and exact-key product merging.

Brand pages for shoes and clothing rarely print barcodes; they print style codes.
A scanned barcode is tied to a style page only through two exact keys:
barcode -> model number (from a barcode database) and brand + model number (from the page).
"""
from __future__ import annotations

import datetime

from .. import store
from ..http import RetryableError
from ..registry import Ctx, handler

UPCITEMDB = "https://api.upcitemdb.com/prod/trial/lookup"
DAILY_LIMIT = 100   # free plan; raise if you buy a paid plan


def merge_products(conn, keep: str, drop: str, basis: str) -> None:
    """Move evidence from `drop` into `keep`. Nothing is deleted except derived concern rows."""
    if keep == drop:
        return
    store.lock(conn, "merge", *sorted([keep, drop]))
    conn.execute("""UPDATE product_identifiers SET product_id=%s WHERE product_id=%s
                    AND NOT EXISTS (SELECT 1 FROM product_identifiers x WHERE x.product_id=%s
                                    AND x.scheme=product_identifiers.scheme AND x.value=product_identifiers.value
                                    AND x.market=product_identifiers.market)""", (keep, drop, keep))
    conn.execute("""UPDATE formulations f SET product_id=%s WHERE product_id=%s AND NOT EXISTS (
                      SELECT 1 FROM formulations x WHERE x.product_id=%s AND x.market=f.market AND x.list_kind=f.list_kind
                        AND x.source_id=f.source_id AND x.content_hash=f.content_hash)""", (keep, drop, keep))
    conn.execute("UPDATE claims SET subject_id=%s WHERE subject_type='product' AND subject_id=%s", (keep, drop))
    conn.execute("""UPDATE label_claims l SET product_id=%s WHERE product_id=%s AND NOT EXISTS (
                      SELECT 1 FROM label_claims x WHERE x.product_id=%s AND x.claim_type=l.claim_type
                        AND x.label_wording=l.label_wording)""", (keep, drop, keep))
    conn.execute("""UPDATE research_gaps g SET product_id=%s WHERE product_id=%s AND NOT EXISTS (
                      SELECT 1 FROM research_gaps x WHERE x.product_id=%s AND x.field=g.field)""", (keep, drop, keep))
    conn.execute("UPDATE notice_product_links SET product_id=%s WHERE product_id=%s", (keep, drop))
    conn.execute("DELETE FROM product_concerns WHERE product_id=%s", (drop,))
    conn.execute("UPDATE products SET merged_into=%s, concerns_dirty=false WHERE id=%s", (keep, drop))
    conn.execute("UPDATE products SET concerns_dirty=true WHERE id=%s", (keep,))
    store.add_claim(conn, "product", keep, "merged_product", drop, source_id="upcitemdb", scope={"basis": basis},
                    verification_state="verified")


def ingest_upc_item(conn, gtin: str, item: dict) -> str | None:
    pid = store.find_product(conn, "gtin", gtin)
    if not pid:
        return None
    store.add_claim(conn, "product", pid, "barcode_db_record",
                    f"{item.get('brand')} | {item.get('title')} | model {item.get('model')}", source_id="upcitemdb",
                    normalized_value={k: item.get(k) for k in ("brand", "title", "model", "category", "ean", "upc")},
                    verification_state="unverified")
    store.merge_product_fields(conn, pid, {"brand": item.get("brand"), "canonical_name": item.get("title")},
                               source_id="upcitemdb")
    brand, model = (item.get("brand") or "").strip(), (item.get("model") or "").strip().upper()
    if not (brand and model and len(model) >= 5):
        return pid
    key = f"{brand.lower()}:{model}"
    style_pid = store.find_product(conn, "style_code", key)
    if style_pid and style_pid != pid:
        merge_products(conn, pid, style_pid, basis=f"barcode {gtin} -> model {model} (UPCitemdb) = page style code")
    elif not style_pid:
        store.add_identifier(conn, pid, "style_code", key, source_id="upcitemdb", raw_value=model)
    return pid


@handler("upc.lookup")
def h_upc_lookup(ctx: Ctx):
    gtin = ctx.payload["gtin"]
    today = datetime.date.today().isoformat()
    cur = store.get_cursor(ctx.conn, "upcitemdb", "daily")
    used = cur.get("count", 0) if cur.get("day") == today else 0
    if used >= DAILY_LIMIT:
        raise RetryableError("UPCitemdb daily limit reached", retry_after=6 * 3600)
    # Count the attempt before calling: a refused (429) call still uses the free plan's daily allowance,
    # and counting only successes let refused calls repeat all day.
    store.mark_fetch(ctx.conn, "upcitemdb", "daily", ok=True, cursor={"day": today, "count": used + 1})
    try:
        data = ctx.get_json("upcitemdb", UPCITEMDB, {"upc": gtin.lstrip("0").zfill(12)})
    except Exception as e:
        if "429" in str(e):   # the provider says today's allowance is gone: stop for the day
            store.mark_fetch(ctx.conn, "upcitemdb", "daily", ok=True, cursor={"day": today, "count": DAILY_LIMIT})
            raise RetryableError("UPCitemdb daily allowance used up", retry_after=6 * 3600)
        raise
    with ctx.conn.transaction():
        for item in data.get("items") or []:
            from ..identifiers import try_gtin
            if try_gtin(item.get("ean") or item.get("upc") or "") == gtin:
                ingest_upc_item(ctx.conn, gtin, item)
                break
