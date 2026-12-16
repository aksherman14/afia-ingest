"""NIH Dietary Supplement Label Database (DSLD): full supplement labels, including the
"other ingredients" that say what a capsule or tablet is made of (gelatin, its source, etc.).

Labels are read one by one through the public API (dsldapi.od.nih.gov), in label-ID order,
within the source's rate budget. The scan resumes from its cursor after a restart.
"""
from __future__ import annotations

from .. import store
from ..http import NotFound
from ..identifiers import InvalidIdentifier, normalize_gtin
from ..ingredients import parse_label
from ..registry import Ctx, handler
from .notices import relink_identifier

API = __import__("os").environ.get("DSLD_API", "https://api.ods.od.nih.gov/dsld/v9")
PAGE = "https://dsld.od.nih.gov/label/{id}"
BATCH = 100              # labels per job
# Label IDs are sparse (about 215,000 labels spread over IDs up to ~340,000, with long unused
# stretches), so the scan never stops early: it covers every ID up to MIN_SCAN_END, then keeps
# going until STOP_AFTER_MISSES consecutive IDs are unused.
MIN_SCAN_END = int(__import__("os").environ.get("DSLD_MIN_SCAN_END", "400000"))
STOP_AFTER_MISSES = 5000


def _row_text(r: dict) -> str:
    name = (r.get("name") or "").strip()
    forms = [f.get("name", "").strip() for f in (r.get("forms") or []) if isinstance(f, dict) and f.get("name")]
    if forms and not any(f.lower() == name.lower() for f in forms):
        name += f" (as {', '.join(forms)})"
    nested = [_row_text(n) for n in (r.get("nestedRows") or []) if isinstance(n, dict)]
    nested = [n for n in nested if n]
    if nested:
        name += f" [{', '.join(nested)}]"
    return name


def label_text(lab: dict) -> tuple[str | None, str | None]:
    """(dietary ingredients, other ingredients) as one label-style string each."""
    rows = [_row_text(r) for r in (lab.get("ingredientRows") or []) if isinstance(r, dict)]
    rows = [r for r in rows if r]
    other = lab.get("otheringredients") or {}
    other_text = (other.get("text") or "").strip() if isinstance(other, dict) else ""
    if not other_text and isinstance(other, dict):
        names = [i.get("name", "").strip() for i in (other.get("ingredients") or []) if isinstance(i, dict)]
        other_text = ", ".join(n for n in names if n)
    return (", ".join(rows) or None), (other_text or None)


_KEEP = ("id", "fullName", "brandName", "upcSku", "netContents", "physicalState", "ingredientRows",
         "otheringredients", "statements", "offMarket", "entryDate", "contacts", "productType", "events")


def ingest_dsld_label(conn, lab: dict, *, is_fixture=False) -> str | None:
    lab = {k: lab[k] for k in _KEEP if k in lab}
    dsld_id = str(lab.get("id") or "").strip()
    if not dsld_id:
        return None
    url = PAGE.format(id=dsld_id)
    raw_upc = str(lab.get("upcSku") or "").strip()
    digits = "".join(ch for ch in raw_upc if ch.isdigit())
    try:
        gtin = normalize_gtin(digits) if digits else None
    except InvalidIdentifier:
        gtin = None
    net = lab.get("netContents") or []
    size = ", ".join(n.get("display", "") for n in net if isinstance(n, dict) and n.get("display")) or None
    form = (lab.get("physicalState") or {}).get("langualCodeDescription") if isinstance(lab.get("physicalState"), dict) else None
    fields = {"canonical_name": lab.get("fullName"), "brand": lab.get("brandName"),
              "size_text": size, "dosage_form": form}
    contact = next((c for c in (lab.get("contacts") or []) if isinstance(c, dict)), None)
    if contact and isinstance(contact.get("contactDetails"), dict):
        fields["manufacturer"] = contact["contactDetails"].get("name")
    dietary, other = label_text(lab)
    text = "; ".join(filter(None, [dietary, f"Other ingredients: {other}" if other else None])) or None
    with conn.transaction():
        obs = store.observe(conn, "nih_dsld", dsld_id, lab, url=url, is_fixture=is_fixture)
        if gtin:
            pid, created = store.get_or_create_product(
                conn, "gtin", gtin, kind="supplement", market="US", fields=fields, source_id="nih_dsld",
                raw_value=raw_upc, is_fixture=is_fixture)
            if created:
                relink_identifier(conn, "gtin", gtin)
            store.add_identifier(conn, pid, "dsld_id", dsld_id, source_id="nih_dsld")
        else:
            # No usable barcode on the label: kept under its DSLD label ID until a barcode is found.
            pid, created = store.get_or_create_product(
                conn, "dsld_id", dsld_id, kind="supplement", market="US", fields=fields, source_id="nih_dsld",
                is_fixture=is_fixture)
        fid, new = store.store_formulation(
            conn, pid, market="US", source_id="nih_dsld", observation_id=obs, source_url=url,
            ingredients_text=text, parsed=parse_label(text) if text else None,
            label_version=str(lab.get("entryDate") or dsld_id))
        if text:
            store.add_claim(conn, "formulation", fid, "ingredients_text", text, source_id="nih_dsld",
                            observation_id=obs, source_url=url, scope={"product_id": pid, "dsld_id": dsld_id},
                            verification_state="verified")
            store.close_gap(conn, pid, "ingredients", "nih_dsld")
            if new:
                store.open_origin_gaps(conn, fid, pid)
        if lab.get("offMarket"):
            store.add_claim(conn, "product", pid, "market_status", "off market", source_id="nih_dsld",
                            observation_id=obs, source_url=url, normalized_value="off_market")
        for st in lab.get("statements") or []:
            if isinstance(st, dict) and st.get("notes"):
                store.add_claim(conn, "product", pid, "label_statement", st["notes"][:2000], source_id="nih_dsld",
                                observation_id=obs, source_url=url, normalized_value=st.get("type"),
                                verification_state="unverified")
        store.bump_coverage(conn, "nih_dsld", "supplement", "US", with_ingredients=bool(text))
    return pid


@handler("dsld.scan")
def h_dsld_scan(ctx: Ctx):
    """payload: start (label ID). Reads BATCH labels, then queues the next batch."""
    start = int(ctx.payload.get("start", 1))
    cur = store.get_cursor(ctx.conn, "nih_dsld", "scan")
    misses = int(cur.get("misses", 0)) if int(cur.get("next", 1)) == start else 0
    found = 0
    for i in range(start + int(ctx.checkpoint.get("done", 0)), start + BATCH):
        try:
            lab = ctx.get_json("nih_dsld", f"{API}/label/{i}")
        except NotFound:
            lab = None
        if isinstance(lab, dict) and lab.get("id"):
            ingest_dsld_label(ctx.conn, lab, is_fixture=ctx.is_fixture)
            found += 1
            misses = 0
        else:
            misses += 1
        ctx.heartbeat({"done": i - start + 1})
    nxt = start + BATCH
    finished = nxt > MIN_SCAN_END and misses >= STOP_AFTER_MISSES
    store.mark_fetch(ctx.conn, "nih_dsld", "scan", ok=True, items=found,
                     cursor={"next": 1 if finished else nxt, "misses": 0 if finished else misses,
                             "last_full_pass_end": nxt if finished else cur.get("last_full_pass_end")})
    ctx.stats.update(found=found, misses=misses)
    if not finished:
        ctx.enqueue("dsld.scan", f"dsld.scan:{nxt}", {"start": nxt}, priority="discovery")
