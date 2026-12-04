"""Imports of human-supplied evidence: halal certificates, Afia reviewer decisions,
manufacturer statements, published reviews, age guidance and content notes.

These are stored as attributed records. Nothing here derives a ruling.
"""
from __future__ import annotations

from .. import store
from ..identifiers import normalize_gtin, normalize_isbn


def _product(conn, ref: dict) -> str:
    if ref.get("product_id"):
        return ref["product_id"]
    if ref.get("gtin"):
        pid = store.find_product(conn, "gtin", normalize_gtin(ref["gtin"]))
    elif ref.get("isbn"):
        pid = store.find_product(conn, "isbn13", normalize_isbn(ref["isbn"]))
    elif ref.get("ndc"):
        pid = store.find_product(conn, "ndc_package", ref["ndc"])
    else:
        pid = None
    if not pid:
        raise LookupError(f"no product with exact identifier {ref}")
    return pid


def import_halal_certificate(conn, c: dict, *, is_fixture=False) -> int:
    """c: issuer, certificate_number, exact_wording, scope_text, products[{gtin|...}], ingredients[],
    market, effective_from, expires_at, verification_url, status"""
    with conn.transaction():
        obs = store.observe(conn, "halal_certifier", f"{c['issuer']}:{c.get('certificate_number')}", c,
                            url=c.get("verification_url"), is_fixture=is_fixture)
        cid = store.add_claim(conn, "certification", f"{c['issuer']}:{c.get('certificate_number')}",
                              "halal_certificate", c.get("exact_wording"), source_id="halal_certifier",
                              observation_id=obs, source_url=c.get("verification_url"), publisher=c["issuer"],
                              scope={"products": c.get("products"), "ingredients": c.get("ingredients"),
                                     "market": c.get("market")},
                              verification_state="verified" if c.get("verification_url") else "needs_review")
        cert = conn.execute(
            """INSERT INTO certifications (cert_type, issuer, certificate_number, exact_wording, scope_text, scope,
                   market, status, effective_from, expires_at, verification_url, source_id, claim_id, is_fixture, holder)
               VALUES ('halal',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'halal_certifier',%s,%s,%s)
               ON CONFLICT (cert_type, issuer, certificate_number) DO UPDATE SET
                 exact_wording=EXCLUDED.exact_wording, scope=EXCLUDED.scope, status=EXCLUDED.status,
                 expires_at=EXCLUDED.expires_at, claim_id=EXCLUDED.claim_id
               RETURNING id""",
            (c["issuer"], c.get("certificate_number"), c.get("exact_wording"), c.get("scope_text"),
             store.Jsonb({"products": c.get("products"), "ingredients": c.get("ingredients")}), c.get("market"),
             c.get("status"), c.get("effective_from"), c.get("expires_at"), c.get("verification_url"), cid,
             is_fixture, c.get("holder"))).fetchone()["id"]
        # A notice published before we imported the certificate still applies.
        for n in conn.execute(
                """SELECT * FROM certifier_status_notices WHERE lower(issuer)=lower(%s)
                     AND (certificate_number=%s OR (%s::text IS NOT NULL AND lower(company)=lower(%s)))
                     AND (effective_date IS NULL OR %s::date IS NULL OR effective_date >= %s::date)""",
                (c["issuer"], c.get("certificate_number"), c.get("holder"), c.get("holder"),
                 c.get("effective_from"), c.get("effective_from"))).fetchall():
            conn.execute("UPDATE certifications SET status=%s, revoked_at=%s, status_source_url=%s WHERE id=%s",
                         (n["status"], n["effective_date"], n["source_url"], cert))
        for ref in c.get("products") or []:
            try:
                pid = _product(conn, ref)
            except LookupError:
                store.review(conn, "certificate_product_match", f"{cert}:{ref}",
                             "Certificate lists a product we cannot match exactly", {"ref": ref})
                continue
            conn.execute(
                """INSERT INTO certification_links (certification_id, subject_type, subject_id, match_basis, verification_state)
                   VALUES (%s,'product',%s,'certificate_product_list',%s) ON CONFLICT DO NOTHING""",
                (cert, pid, "verified" if c.get("verification_url") else "needs_review"))
        return cert


def import_manufacturer_statement(conn, s: dict) -> int:
    """A manufacturer's published statement (e.g. 'our gelatin is bovine'), scoped exactly."""
    pid = _product(conn, s)
    return store.add_claim(conn, "product", pid, s.get("field", "manufacturer_statement"), s["exact_wording"],
                           source_id=s.get("source_id", "manufacturer_web"), source_url=s["source_url"],
                           publisher=s.get("publisher"), published_at=s.get("published_at"),
                           scope=s.get("scope") or {}, verification_state="verified",
                           extraction_method=s.get("extraction_method", "manual"))


def resolve_origin(conn, formulation_ingredient_id: int, origin_value: str, claim_id: int, source: str) -> None:
    """Resolve an ingredient origin from a product-specific claim (manufacturer statement,
    certificate scope). Conflicting evidence becomes 'conflict', never overwritten."""
    cur = conn.execute("SELECT * FROM ingredient_origin_evidence WHERE formulation_ingredient_id=%s",
                       (formulation_ingredient_id,)).fetchone()
    if cur and cur["origin_status"] == "resolved" and cur["origin_value"] != origin_value:
        status = "conflict"
    else:
        status = "resolved"
    conn.execute(
        """INSERT INTO ingredient_origin_evidence (formulation_ingredient_id, origin_status, origin_value, claim_id,
               checked_sources)
           VALUES (%s,%s,%s,%s,%s)
           ON CONFLICT (formulation_ingredient_id) DO UPDATE SET origin_status=EXCLUDED.origin_status,
             origin_value=CASE WHEN EXCLUDED.origin_status='conflict' THEN ingredient_origin_evidence.origin_value
                               ELSE EXCLUDED.origin_value END,
             claim_id=EXCLUDED.claim_id,
             checked_sources=ingredient_origin_evidence.checked_sources || EXCLUDED.checked_sources,
             updated_at=now()""",
        (formulation_ingredient_id, status, origin_value, claim_id,
         store.Jsonb([{"source": source, "result": origin_value}])))
    if status == "conflict":
        store.review(conn, "origin_conflict", str(formulation_ingredient_id),
                     "Sources disagree on ingredient origin", {"new": origin_value, "claim_id": claim_id})


def import_reviewer_decision(conn, d: dict) -> int:
    """Only records a decision an authorized Afia reviewer already made."""
    for k in ("subject_type", "subject_id", "decision_type", "decision_value", "reviewer", "decided_at"):
        if not d.get(k):
            raise ValueError(f"reviewer decision missing {k}")
    return conn.execute(
        """INSERT INTO reviewer_decisions (subject_type, subject_id, decision_type, decision_value, reviewer,
               decided_at, scope, rule_version, reasoning)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (subject_type, subject_id, decision_type, reviewer, decided_at) DO UPDATE SET
             decision_value=EXCLUDED.decision_value, reasoning=EXCLUDED.reasoning
           RETURNING id""",
        (d["subject_type"], d["subject_id"], d["decision_type"], d["decision_value"], d["reviewer"],
         d["decided_at"], store.Jsonb(d.get("scope") or {}), d.get("rule_version"), d.get("reasoning"))).fetchone()["id"]


def import_book_review(conn, r: dict) -> int:
    """r: isbn (edition-specific) or work_id, review_kind, author, source_id, source_url, published_at,
    review_text (only if licensed), excerpt, rating, scale_max, age_range_text, reasoning, license"""
    pid = _product(conn, r) if r.get("isbn") or r.get("product_id") else None
    work_id = r.get("work_id")
    if pid and not work_id and r.get("applies_to") == "work":
        row = conn.execute("SELECT work_id FROM book_editions WHERE product_id=%s", (pid,)).fetchone()
        work_id = row and row["work_id"]
    text = r.get("review_text") if r.get("license_allows_text") else None
    return conn.execute(
        """INSERT INTO book_reviews (product_id, work_id, applies_to, review_kind, author, source_id, source_url,
               published_at, review_text, excerpt, rating, scale_max, age_range_text, reasoning, license)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (source_id, source_url) DO UPDATE SET rating=EXCLUDED.rating, excerpt=EXCLUDED.excerpt
           RETURNING id""",
        (pid if r.get("applies_to", "edition") == "edition" else None, work_id, r.get("applies_to", "edition"),
         r["review_kind"], r.get("author"), r.get("source_id", "muslim_family_reviews"), r["source_url"],
         r.get("published_at"), text, r.get("excerpt"), r.get("rating"), r.get("scale_max"),
         r.get("age_range_text"), r.get("reasoning"), r.get("license"))).fetchone()["id"]


def import_age_guidance(conn, g: dict) -> int:
    pid = _product(conn, g)
    return conn.execute(
        """INSERT INTO book_age_guidance (product_id, applies_to, guidance_type, purpose, min_age, max_age, grade_min,
               grade_max, level_system, level_value, original_value, recommender, source_id, source_url)
           VALUES (%s,'edition',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT DO NOTHING RETURNING id""",
        (pid, g["guidance_type"], g.get("purpose", "unspecified"), g.get("min_age"), g.get("max_age"),
         g.get("grade_min"), g.get("grade_max"), g.get("level_system"), g.get("level_value"), g["original_value"],
         g["recommender"], g["source_id"], g.get("source_url"))).fetchone() or {"id": None}


def import_content_note(conn, n: dict) -> int:
    pid = _product(conn, n)
    return conn.execute(
        """INSERT INTO book_content_notes (product_id, applies_to, theme, frequency, intensity, context,
               source_coverage, source_id, source_url)
           VALUES (%s,'edition',%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (source_id, source_url, theme) DO UPDATE SET context=EXCLUDED.context
           RETURNING id""",
        (pid, n["theme"], n.get("frequency"), n.get("intensity"), n.get("context"), n.get("source_coverage"),
         n["source_id"], n["source_url"])).fetchone()["id"]
