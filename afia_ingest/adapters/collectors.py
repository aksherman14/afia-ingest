"""Additional collectors:

  brand statements      brand FAQ/policy pages stating ingredient or material sources
  certificate lifecycle certifier revocation/suspension notices; expiry handled in concerns
  vaccines              CDC excipient summary as a reference list (matching via review)
  customer label photos photos from the app -> OCR transcription -> human review -> evidence
  brand ownership       owner / parent / manufacturer from Wikidata (CC0), exact label match only
"""
from __future__ import annotations

import base64
import json
import re

from .. import store
from ..config import settings
from ..identifiers import InvalidIdentifier, normalize_gtin
from ..ingredients import parse_label
from ..registry import Ctx, handler
from .ai import _norm, call_model, html_to_text

# ------------------------------------------------------------------ brand statements
STATEMENT_PROMPT = (
    "From this brand page, list statements about the SOURCE of ingredients or materials (gelatin, enzymes, "
    "glycerin, flavors, leather, bristles, alcohol, pork, animal products). Return JSON: {\"statements\": "
    "[{\"subject\": str, \"stated_value\": one of porcine|bovine|porcine_or_bovine|fish|poultry|plant|synthetic|microbial|"
    "no_pork|no_alcohol|contains_alcohol|no_animal|halal_certified, \"exact_wording\": verbatim sentence, "
    "\"scope\": all_products|named_products|product_line, \"scope_products\": [names or barcodes as written]}]}. "
    "Only include statements written on the page. Never infer.")

_SUBJECT_TO_INGREDIENTS = {
    "gelatin": ("gelatin",), "gelatine": ("gelatin",), "enzymes": ("enzymes", "enzyme", "rennet", "lipase"),
    "glycerin": ("glycerol",), "glycerine": ("glycerol",), "flavors": ("natural flavors", "natural flavor", "flavors"),
    "natural flavors": ("natural flavors", "natural flavor"), "mono- and diglycerides": ("mono- and diglycerides of fatty acids",),
    "emulsifiers": ("mono- and diglycerides of fatty acids", "emulsifier", "emulsifiers"),
    "leather": ("leather",), "suede": ("suede",), "bristles": ("bristle", "bristles", "natural bristles"),
    "collagen": ("collagen",), "l-cysteine": ("L-cysteine",), "stearic acid": ("stearic acid",),
}
_SPECIES_VALUES = {"porcine", "bovine", "fish", "poultry", "plant", "synthetic", "microbial"}


def store_brand_statement(conn, brand: str, st: dict, *, source_url: str, published_at=None,
                          extraction_method="ai") -> int | None:
    brand_n = brand.strip().lower()
    cid = store.add_claim(conn, "brand", brand_n, "brand_statement", st["exact_wording"], source_id="manufacturer_web",
                          source_url=source_url, normalized_value={"subject": st["subject"], "value": st["stated_value"]},
                          scope={"scope": st["scope"], "products": st.get("scope_products") or []},
                          verification_state="verified", extraction_method=extraction_method, published_at=published_at)
    row = conn.execute(
        """INSERT INTO brand_statements (brand, subject, stated_value, exact_wording, scope, scope_products,
               published_at, source_url, claim_id)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id""",
        (brand_n, st["subject"].lower(), st["stated_value"], st["exact_wording"], st["scope"],
         store.Jsonb(st.get("scope_products") or []), published_at, source_url, cid)).fetchone()
    apply_brand_statements(conn, brand_n)
    return row and row["id"]


def apply_brand_statements(conn, brand_n: str) -> int:
    """Resolve unresolved origins for this brand's current labels, only where the
    statement covers all products or names the product by exact barcode."""
    from .imports import resolve_origin
    n = 0
    stmts = conn.execute("SELECT * FROM brand_statements WHERE brand=%s", (brand_n,)).fetchall()
    for st in stmts:
        if st["stated_value"] not in _SPECIES_VALUES and st["stated_value"] != "porcine_or_bovine":
            continue   # 'no_pork' etc. kept as brand-level claims, not item origins
        names = _SUBJECT_TO_INGREDIENTS.get(st["subject"], (st["subject"],))
        gtins = set()
        for x in st["scope_products"] or []:
            try:
                gtins.add(normalize_gtin(x))
            except InvalidIdentifier:
                pass
        if st["scope"] != "all_products" and not gtins:
            continue   # product names alone are not exact identity
        rows = conn.execute(
            """SELECT fi.id, f.product_id, fi.normalized_name, fi.label_text,
                      (SELECT value FROM product_identifiers i WHERE i.product_id=p.id AND i.scheme='gtin' LIMIT 1) AS gtin
                 FROM products p JOIN formulations f ON f.product_id=p.id AND f.is_current
                 JOIN formulation_ingredients fi ON fi.formulation_id=f.id
                 LEFT JOIN ingredients ing ON ing.id = fi.ingredient_id
                 JOIN ingredient_origin_evidence oe ON oe.formulation_ingredient_id=fi.id
                WHERE lower(p.brand)=%s AND oe.origin_status='unresolved'
                  AND (ing.canonical_name = ANY(%s) OR fi.normalized_name = ANY(%s)
                       OR fi.normalized_name ~* %s)""",
            (brand_n, list(names), list(names), r"\m(" + "|".join(re.escape(x) for x in names) + r")\M")).fetchall()
        for r in rows:
            if st["scope"] != "all_products" and r["gtin"] not in gtins:
                continue
            if st["stated_value"] == "porcine_or_bovine":
                # 'may be pork or beef': not resolved, but pork is now a stated possibility.
                conn.execute("""UPDATE ingredient_origin_evidence SET species='porcine_possible', evidence_excerpt=%s,
                                       claim_id=COALESCE(claim_id,%s), updated_at=now()
                                 WHERE formulation_ingredient_id=%s AND origin_status='unresolved'""",
                             (st["exact_wording"][:300], st["claim_id"], r["id"]))
                n += 1
                continue
            resolve_origin(conn, r["id"], st["stated_value"], st["claim_id"], "brand_statement")
            conn.execute("UPDATE ingredient_origin_evidence SET species=%s, evidence_excerpt=%s WHERE formulation_ingredient_id=%s",
                         (st["stated_value"] if st["stated_value"] not in ("plant", "synthetic", "microbial") else None,
                          st["exact_wording"][:300], r["id"]))
            if st["stated_value"] in ("plant", "synthetic", "microbial"):
                conn.execute("UPDATE ingredient_origin_evidence SET animal_derived=false WHERE formulation_ingredient_id=%s", (r["id"],))
            conn.execute("UPDATE research_gaps SET status='closed', updated_at=now() WHERE product_id=%s AND field=%s",
                         (r["product_id"], f"origin:{r['id']}"))
            n += 1
    return n


@handler("brand.statement_page")
def h_brand_statement_page(ctx: Ctx):
    url, brand = ctx.payload["url"], ctx.payload["brand"]
    page = html_to_text(ctx.get_bytes("manufacturer_web", url).decode("utf-8", "replace"))[:60000]
    out = (ctx.payload.get("_fixture_model_output") if ctx.is_fixture else None) or call_model(
        ctx.conn, [{"type": "text", "text": STATEMENT_PROMPT + f"\n<page url='{url}'>\n{page}\n</page>"}], ctx.job.get("id"))
    with ctx.conn.transaction():
        store.observe(ctx.conn, "manufacturer_web", url, {"model_output": out}, url=url, is_fixture=ctx.is_fixture)
        for st in out.get("statements") or []:
            if not st.get("exact_wording") or _norm(st["exact_wording"]) not in _norm(page):
                store.review(ctx.conn, "brand_statement", f"{url}:{st.get('exact_wording', '')[:80]}",
                             "Statement not found verbatim on page", {"candidate": st})
                continue
            store_brand_statement(ctx.conn, brand, st, source_url=url)


# ------------------------------------------------------------------ certificate lifecycle
def record_status_notice(conn, n: dict) -> None:
    conn.execute(
        """INSERT INTO certifier_status_notices (issuer, company, certificate_number, status, effective_date,
               exact_wording, source_url) VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
        (n["issuer"], n.get("company"), n.get("certificate_number"), n["status"], n.get("revoked_at"),
         n.get("exact_wording"), n.get("source_url") or ""))


def apply_certificate_status(conn, n: dict) -> bool:
    """n: issuer, certificate_number and/or company, status ('Revoked'|'Suspended'|'Delisted'|'Active'...),
    revoked_at, source_url. Matches only an exact certificate number, or the exact holder name, within the issuer."""
    record_status_notice(conn, n)
    row = None
    if n.get("certificate_number"):
        row = conn.execute(
            "SELECT id FROM certifications WHERE cert_type='halal' AND lower(issuer)=lower(%s) AND certificate_number=%s",
            (n["issuer"], n["certificate_number"])).fetchone()
    if row is None and n.get("company"):
        rows = conn.execute(
            """SELECT id FROM certifications WHERE cert_type='halal' AND lower(issuer)=lower(%s)
                 AND lower(holder)=lower(%s)""", (n["issuer"], n["company"].strip())).fetchall()
        row = rows[0] if len(rows) == 1 else None
    if not row:
        return False
    revoked = n.get("revoked_at") if n["status"].lower() in ("revoked", "suspended", "withdrawn") else None
    conn.execute(
        """UPDATE certifications SET status=%s, revoked_at=COALESCE(%s, CASE WHEN %s THEN NULL ELSE revoked_at END),
                  status_source_url=%s, status_checked_at=now() WHERE id=%s""",
        (n["status"], revoked, n["status"].lower() == "active", n.get("source_url"), row["id"]))
    store.add_claim(conn, "certification", row["id"], "certificate_status", n.get("exact_wording") or n["status"],
                    source_id="certifier_notices", source_url=n.get("source_url"), verification_state="verified",
                    published_at=n.get("revoked_at"))
    return True


@handler("certifier.notices_page")
def h_certifier_notices(ctx: Ctx):
    url, issuer = ctx.payload["url"], ctx.payload["issuer"]
    page = html_to_text(ctx.get_bytes("certifier_notices", url).decode("utf-8", "replace"))[:60000]
    out = (ctx.payload.get("_fixture_model_output") if ctx.is_fixture else None) or call_model(ctx.conn, [{
        "type": "text", "text": "List certificate status notices (revoked, suspended, delisted, cancelled, no longer "
        "certified). JSON: {\"notices\": [{\"certificate_number\" (or null), \"company\" (as written), \"status\", "
        "\"revoked_at\" (YYYY-MM-DD or null), \"exact_wording\"}]}. Only what is written.\n"
        f"<page url='{url}'>\n{page}\n</page>"}], ctx.job.get("id"))
    with ctx.conn.transaction():
        for n in out.get("notices") or []:
            key = n.get("certificate_number") or n.get("company")
            if not key or _norm(key) not in _norm(page):
                continue   # not on the page: model output ignored
            n.setdefault("status", ctx.payload.get("status") or "Revoked")
            apply_certificate_status(ctx.conn, dict(n, issuer=issuer, source_url=url))
    store.mark_fetch(ctx.conn, "certifier_notices", f"page:{url}", ok=True)


# ------------------------------------------------------------------ vaccines reference list
def import_reference_excipients(conn, row: dict, source_id="cdc_vaccine_excipients") -> None:
    trade = (row.get("trade_name") or row.get("Vaccine (Trade Name)") or "").strip()
    exc = (row.get("excipients") or row.get("Contains") or "").strip()
    if not trade or not exc:
        return
    conn.execute(
        """INSERT INTO reference_excipients (source_id, trade_name, vaccine, excipients, source_url, published)
           VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (source_id, trade_name) DO UPDATE SET excipients=EXCLUDED.excipients""",
        (source_id, trade, row.get("vaccine"), exc, row.get("source_url"), row.get("published")))
    # Name match is not identity: suggest links for human review only.
    for p in conn.execute("SELECT id FROM products WHERE product_kind='vaccine' AND lower(canonical_name) LIKE %s",
                          (f"%{trade.lower()}%",)):
        store.review(conn, "reference_excipient_match", f"{source_id}:{trade}:{p['id']}",
                     "Reference excipient list may describe this vaccine; confirm before use",
                     {"trade_name": trade, "excipients": exc})


# ------------------------------------------------------------------ customer label photos
@handler("user_photo.submit")
def h_user_photo(ctx: Ctx):
    """Payload from the app: scanned_code, image_url, submitter_ref (opaque). Transcribe, then queue
    for human review. Nothing becomes product evidence until a reviewer accepts it."""
    pl = ctx.payload
    try:
        gtin = normalize_gtin(pl["scanned_code"])
    except InvalidIdentifier:
        gtin = None
    with ctx.conn.transaction():
        pid = None
        if gtin:
            pid, _ = store.get_or_create_product(ctx.conn, "gtin", gtin, kind="unknown", source_id="user_photo",
                                                 is_fixture=ctx.is_fixture)
        sub = ctx.conn.execute(
            """INSERT INTO label_submissions (scanned_code, product_id, image_url, submitter_ref)
               VALUES (%s,%s,%s,%s) ON CONFLICT (scanned_code, image_url) DO UPDATE SET product_id=EXCLUDED.product_id
               RETURNING *""", (pl["scanned_code"], pid, pl["image_url"], pl.get("submitter_ref"))).fetchone()
    if sub["status"] != "pending":
        return
    if not settings.anthropic_api_key and not ctx.is_fixture:
        out = None
    else:
        out = (pl.get("_fixture_model_output") if ctx.is_fixture else None)
        if out is None:
            blob = ctx.get_bytes("user_photo", pl["image_url"])
            out = call_model(ctx.conn, [
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                             "data": base64.b64encode(blob).decode()}},
                {"type": "text", "text": "Transcribe exactly: ingredients_text, contains_statement, may_contain_statement, "
                                         "materials_text, gtins_on_page, product_name. JSON only; null if not visible."}],
                ctx.job.get("id"))
    with ctx.conn.transaction():
        ctx.conn.execute("UPDATE label_submissions SET status=%s, transcription=%s WHERE id=%s",
                         ("transcribed" if out else "pending", store.Jsonb(out) if out else None, sub["id"]))
        store.review(ctx.conn, "user_label_photo", str(sub["id"]),
                     "Customer label photo: confirm the photo matches the scanned barcode and the transcription",
                     {"submission_id": sub["id"], "product_id": pid, "image_url": pl["image_url"], "transcription": out})


def accept_submission(conn, submission_id: int, reviewer: str, *, corrected: dict | None = None) -> int:
    """Reviewer confirmed photo = scanned product and transcription matches the photo."""
    with conn.transaction():
        sub = conn.execute("SELECT * FROM label_submissions WHERE id=%s FOR UPDATE", (submission_id,)).fetchone()
        if not sub or not sub["product_id"]:
            raise ValueError("submission not found or has no exact product")
        t = corrected or sub["transcription"] or {}
        obs = store.observe(conn, "user_photo", f"submission:{submission_id}", {"transcription": t, "reviewer": reviewer},
                            url=sub["image_url"])
        fid = None
        if t.get("ingredients_text"):
            full = " ".join(filter(None, [t["ingredients_text"], t.get("contains_statement"), t.get("may_contain_statement")]))
            fid, new = store.store_formulation(conn, str(sub["product_id"]), market="US", source_id="user_photo",
                                               observation_id=obs, source_url=sub["image_url"], ingredients_text=full,
                                               parsed=parse_label(full))
            if new:
                store.open_origin_gaps(conn, fid, str(sub["product_id"]))
        if t.get("materials_text"):
            fid, _ = store.store_formulation(conn, str(sub["product_id"]), market="US", source_id="user_photo",
                                             observation_id=obs, source_url=sub["image_url"],
                                             ingredients_text=t["materials_text"], parsed=None, list_kind="materials")
        if fid:
            store.add_claim(conn, "formulation", fid, "label_photo_transcription", json.dumps(t)[:2000],
                            source_id="user_photo", observation_id=obs, source_url=sub["image_url"],
                            verification_state="verified", extraction_method="ocr",
                            scope={"reviewer": reviewer, "submission_id": submission_id})
            store.close_gap(conn, str(sub["product_id"]), "ingredients", "user_photo")
        conn.execute("UPDATE label_submissions SET status='accepted', reviewer=%s, reviewed_at=now() WHERE id=%s",
                     (reviewer, submission_id))
        conn.execute("UPDATE review_queue SET status='resolved', resolved_at=now() WHERE item_type='user_label_photo' AND dedupe_key=%s",
                     (str(submission_id),))
        return fid


def reject_submission(conn, submission_id: int, reviewer: str) -> None:
    with conn.transaction():
        conn.execute("UPDATE label_submissions SET status='rejected', reviewer=%s, reviewed_at=now() WHERE id=%s",
                     (reviewer, submission_id))
        conn.execute("UPDATE review_queue SET status='rejected', resolved_at=now() WHERE item_type='user_label_photo' AND dedupe_key=%s",
                     (str(submission_id),))


# ------------------------------------------------------------------ brand ownership (Wikidata)
WIKIDATA = "https://query.wikidata.org/sparql"


def ownership_query(brand: str) -> str:
    b = brand.replace('"', '\\"')
    return f"""SELECT ?item ?ownerLabel ?parentLabel ?mfrLabel WHERE {{
  ?item rdfs:label "{b}"@en .
  VALUES ?type {{ wd:Q431289 wd:Q4830453 wd:Q2088357 wd:Q167270 }}
  ?item wdt:P31/wdt:P279* ?type .
  OPTIONAL {{ ?item wdt:P127 ?owner . }} OPTIONAL {{ ?item wdt:P749 ?parent . }} OPTIONAL {{ ?item wdt:P176 ?mfr . }}
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "en". }} }} LIMIT 20"""


def ingest_ownership(conn, brand: str, data: dict) -> int:
    rows = data.get("results", {}).get("bindings", [])
    items = {}
    for r in rows:
        q = r["item"]["value"].rsplit("/", 1)[-1]
        d = items.setdefault(q, {"owner": set(), "parent": set(), "mfr": set()})
        for k, src in (("owner", "ownerLabel"), ("parent", "parentLabel"), ("mfr", "mfrLabel")):
            if r.get(src):
                d[k].add(r[src]["value"])
    if len(items) != 1:
        if items:
            store.review(conn, "ownership_ambiguous", brand.lower(), "Several Wikidata items share this brand name",
                         {"qids": sorted(items)})
        return 0
    q, d = next(iter(items.items()))
    conn.execute(
        """INSERT INTO brand_ownership (brand, owner, parent, manufacturer, source_id, source_ref, source_url)
           VALUES (%s,%s,%s,%s,'wikidata',%s,%s)
           ON CONFLICT (brand, source_id, source_ref) DO UPDATE SET owner=EXCLUDED.owner, parent=EXCLUDED.parent,
             manufacturer=EXCLUDED.manufacturer, retrieved_at=now()""",
        (brand.lower(), "; ".join(sorted(d["owner"])) or None, "; ".join(sorted(d["parent"])) or None,
         "; ".join(sorted(d["mfr"])) or None, q, f"https://www.wikidata.org/wiki/{q}"))
    return 1


@handler("wikidata.brand")
def h_wikidata_brand(ctx: Ctx):
    brand = ctx.payload["brand"]
    data = ctx.get_json("wikidata", WIKIDATA, {"format": "json", "query": ownership_query(brand)})
    with ctx.conn.transaction():
        ingest_ownership(ctx.conn, brand, data)
