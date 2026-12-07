"""Concern evidence: for each product, which categories of Islamically relevant
evidence exist and how firm it is.

  stated   - the label, document or official notice itself says it
  possible - a commonly animal/alcohol-sourced ingredient whose source is not stated,
             or meat/gelatin with no valid halal certificate on file

Categories describe evidence. They are not rulings: where recognized views differ
the category carries an opinion note, and Afia's reviewers / rule version decide.
"""
from __future__ import annotations

import datetime
import re

from .db import Jsonb
from .registry import Ctx, handler

RULE_VERSION = 1

CATEGORIES = [
    ("pork_porcine", "Pork / pig-derived", "Pork, lard, pigskin, boar bristle or another porcine material is stated.", None, "all"),
    ("alcohol", "Alcohol (ethanol)", "Ethanol or an alcoholic beverage is named as an ingredient or carrier.",
     "Views differ on synthetic/denatured alcohol in cosmetics and on trace alcohol in flavor carriers.", "all"),
    ("alcohol_imitation", "Alcohol flavor or non-alcoholic version", "Non-alcoholic beer/wine or alcohol-named flavor.",
     "Views differ; 'non-alcoholic' drinks may contain up to 0.5% ABV.", "ingestible"),
    ("blood", "Blood", "Blood, plasma or hemoglobin is stated.", None, "ingestible"),
    ("human_derived", "Human-derived", "Human hair, placenta, albumin or other human-derived material is stated.", None, "all"),
    ("prohibited_species", "Commonly prohibited species", "Donkey, dog, reptile/amphibian or similar species is stated.",
     None, "ingestible"),
    ("equine", "Horse-derived", "Horse meat or horse-derived ingredient is stated.", "Schools of law differ on horse.", "ingestible"),
    ("shellfish", "Shellfish (non-fish seafood)", "Crab, lobster, mussels, squid etc.",
     "Hanafi scholars generally avoid seafood other than fish (views on shrimp differ); others permit.", "ingestible"),
    ("insect_derived", "Insect-derived", "Carmine/cochineal, shellac, beeswax etc.", "Views differ, notably on carmine.", "ingestible"),
    ("slaughter_unverified", "Meat / animal ingredient without halal certificate",
     "Meat, poultry, gelatin, rennet or animal fat from a permissible species, with no valid halal certificate on file.",
     None, "ingestible"),
    ("animal_source_unverified", "Animal source not stated",
     "Ingredient or material that is or may be animal-derived, species not stated (gelatin, glycerin, leather...).",
     None, "all"),
    ("intoxicant", "Intoxicant / drug", "Cannabis/THC, kratom, kava or similar stated; CBD/hemp extract as possible.", None, "ingestible"),
    ("tobacco_nicotine", "Tobacco / nicotine", "Tobacco or nicotine is stated.", "Many scholars prohibit; some classify as disliked.", "all"),
    ("cross_contact_pork", "Shared facility with pork", "Label warns of shared facility/equipment with pork.", None, "ingestible"),
    ("pork_related_notice", "Official notice about pork/undeclared species",
     "A recall or alert linked to this product mentions pork, porcine or an undeclared species.", None, "all"),
    ("halal_certificate_lapsed", "Halal certificate expired or revoked",
     "A halal certificate linked to this product has expired, been suspended or revoked.", None, "all"),
    ("book_content", "Book content notes", "Sourced content notes (e.g. sexual content, profanity, substance use).",
     "Suitability depends on age and family judgment.", "book"),
]

INGESTIBLE = {"food", "drink", "supplement", "produce", "otc_drug", "rx_drug", "vaccine", "unknown"}
TOPICAL = {"cosmetic", "personal_care"}

_INTOX_STATED = re.compile(r"(?i)\b(thc|tetrahydrocannabinol|delta[- ]?[89]|cannabis|marijuana|kratom|mitragyn|kava|"
                           r"psilocybin|amanita)\b")
_INTOX_POSSIBLE = re.compile(r"(?i)\b(cbd|cannabidiol|hemp extract|full[- ]spectrum hemp|broad[- ]spectrum hemp)\b")
_NICOTINE = re.compile(r"(?i)\b(nicotine|tobacco)\b")
_ALC_IMIT = re.compile(r"(?i)non[- ]?alcoholic|de-?alcoholi[sz]ed|alcohol[- ]removed|\b(rum|wine|beer|brandy|bourbon|"
                       r"whisk(?:e)?y|liqueur|sherry|champagne)\s+flavou?r")
_VANILLA = re.compile(r"(?i)\bvanilla extract\b")
_PORK_WORDS = re.compile(r"(?i)\b(pork|porcine|swine|pig|lard|bacon|ham)\b")
_ANIMAL_SLAUGHTER_KINDS = {"bovine", "ovine", "caprine", "poultry", "ruminant_other", "cervine"}
_SLAUGHTER_WORDS = re.compile(r"(?i)\b(gelatin|gelatine|collagen|rennet|animal fat|tallow|meat|broth|stock|pepsin|"
                              r"animal shortening)\b")


def seed_categories(conn):
    for code, label, desc, note, applies in CATEGORIES:
        conn.execute(
            """INSERT INTO concern_categories (code, label, description, opinion_note, applies_to)
               VALUES (%s,%s,%s,%s,%s) ON CONFLICT (code) DO UPDATE SET label=EXCLUDED.label,
               description=EXCLUDED.description, opinion_note=EXCLUDED.opinion_note, applies_to=EXCLUDED.applies_to""",
            (code, label, desc, note, applies))


def evaluate(conn, product_id: str) -> dict[str, tuple[str, list]]:
    p = conn.execute("SELECT * FROM products WHERE id=%s", (product_id,)).fetchone()
    kind = p["product_kind"]
    ingestible = kind in INGESTIBLE
    found: dict[str, tuple[str, list]] = {}

    def add(code, level, ev):
        cur = found.get(code)
        if cur is None:
            found[code] = (level, [ev])
        else:
            lvl = "stated" if "stated" in (cur[0], level) else "possible"
            if ev not in cur[1] and len(cur[1]) < 20:
                cur[1].append(ev)
            found[code] = (lvl, cur[1])

    items = conn.execute(
        """SELECT fi.id, fi.label_text, fi.component, f.list_kind, f.source_id, f.source_url,
                  oe.animal_derived, oe.species, oe.material_kind, oe.contains_ethanol, oe.alcohol_carrier,
                  oe.origin_status, oe.origin_value, oe.evidence_excerpt, ing.source_dependent
             FROM formulations f
             JOIN formulation_ingredients fi ON fi.formulation_id = f.id
             LEFT JOIN ingredient_origin_evidence oe ON oe.formulation_ingredient_id = fi.id
             LEFT JOIN ingredients ing ON ing.id = fi.ingredient_id
            WHERE f.product_id = %s AND f.is_current""", (product_id,)).fetchall()
    halal_cert = conn.execute(
        """SELECT 1 FROM certification_links cl JOIN certifications c ON c.id = cl.certification_id
            WHERE cl.subject_type='product' AND cl.subject_id=%s AND c.cert_type='halal'
              AND c.revoked_at IS NULL AND (c.expires_at IS NULL OR c.expires_at >= current_date)
              AND COALESCE(lower(c.status),'') NOT IN ('revoked','suspended','expired','withdrawn')""",
        (str(product_id),)).fetchone()

    for it in items:
        ev = {"item": it["label_text"], "component": it["component"], "source_id": it["source_id"],
              "source_url": it["source_url"], "excerpt": it["evidence_excerpt"]}
        ev = {k: v for k, v in ev.items() if v}
        text = it["label_text"] or ""
        sp = it["species"] or (it["origin_value"] if it["origin_status"] == "resolved" else None)
        materials = it["list_kind"] == "materials"
        if sp == "porcine":
            add("pork_porcine", "stated", ev)
        elif it["species"] == "porcine_possible":
            add("pork_porcine", "possible", dict(ev, basis="brand states this ingredient may be pork-derived"))
        if sp == "human":
            add("human_derived", "stated", ev)
        if it["contains_ethanol"] or it["alcohol_carrier"]:
            add("alcohol", "stated", ev)
        if _NICOTINE.search(text):
            add("tobacco_nicotine", "stated", ev)
        if ingestible and not materials:
            if it["material_kind"] == "blood" or re.search(r"(?i)\bblood\b(?! orange)|\bplasma\b|h(a)?emoglobin", text):
                add("blood", "stated", ev)
            if sp in ("donkey", "canine", "exotic"):
                add("prohibited_species", "stated", ev)
            if sp == "equine":
                add("equine", "stated", ev)
            if sp == "shellfish":
                add("shellfish", "stated", ev)
            if sp == "insect":
                add("insect_derived", "stated", ev)
            if _INTOX_STATED.search(text):
                add("intoxicant", "stated", ev)
            elif _INTOX_POSSIBLE.search(text):
                add("intoxicant", "possible", ev)
            if _ALC_IMIT.search(text):
                add("alcohol_imitation", "possible", ev)
            if _VANILLA.search(text) and not (it["contains_ethanol"] or it["alcohol_carrier"]):
                add("alcohol", "possible", dict(ev, basis="US standard of identity: vanilla extract contains >=35% ethanol"))
            if not halal_cert and (sp in _ANIMAL_SLAUGHTER_KINDS or
                                   (_SLAUGHTER_WORDS.search(text) and sp not in ("porcine", "fish", "insect", "plant",
                                                                                 "synthetic", "microbial", "shellfish"))):
                add("slaughter_unverified", "possible", ev)
        # Unknown source: applies to ingestibles, topicals and leather goods alike.
        if sp is None and it["material_kind"] != "dairy" and (
                it["animal_derived"] or (it["source_dependent"] and (ingestible or kind in TOPICAL))):
            if it["origin_status"] != "resolved":
                add("animal_source_unverified", "possible", ev)

    if ingestible:
        for a in conn.execute(
                """SELECT a.original_text, a.statement_text, f.source_url FROM allergen_statements a
                     JOIN formulations f ON f.id=a.formulation_id
                    WHERE f.product_id=%s AND f.is_current AND a.statement_kind='may_contain'""", (product_id,)):
            if _PORK_WORDS.search(a["original_text"] or ""):
                add("cross_contact_pork", "stated", {"excerpt": a["statement_text"], "source_url": a["source_url"]})

    for n in conn.execute(
            """SELECT n.authority, n.official_id, n.reason, n.source_url FROM notice_product_links l
                 JOIN notices n ON n.id=l.notice_id WHERE l.product_id=%s""", (product_id,)):
        if re.search(r"(?i)pork|porcine|swine|undeclared (?:species|meat)|species substitution", n["reason"] or ""):
            add("pork_related_notice", "stated", {"excerpt": f"{n['authority']} {n['official_id']}: {n['reason']}",
                                                  "source_url": n["source_url"]})

    for c in conn.execute(
            """SELECT c.* FROM certification_links cl JOIN certifications c ON c.id=cl.certification_id
                WHERE cl.subject_type='product' AND cl.subject_id=%s AND c.cert_type='halal'""", (str(product_id),)):
        lapsed = (c["revoked_at"] is not None or
                  (c["status"] or "").lower() in ("revoked", "suspended", "expired", "withdrawn") or
                  (c["expires_at"] is not None and c["expires_at"] < datetime.date.today()))
        if lapsed:
            add("halal_certificate_lapsed", "stated", {"excerpt": f"{c['issuer']} {c['certificate_number']}: "
                                                                   f"status={c['status']}, expires={c['expires_at']}, revoked={c['revoked_at']}",
                                                       "source_url": c["status_source_url"] or c["verification_url"]})

    if kind == "book":
        for n in conn.execute("SELECT * FROM book_content_notes WHERE product_id=%s", (product_id,)):
            add("book_content", "stated", {"item": n["theme"], "excerpt": n["context"], "source_url": n["source_url"],
                                           "frequency": n["frequency"], "intensity": n["intensity"]})
    return found


def refresh_product(conn, product_id: str) -> dict:
    with conn.transaction():
        conn.execute("SELECT 1 FROM products WHERE id=%s FOR UPDATE", (product_id,))
        found = evaluate(conn, product_id)
        conn.execute("DELETE FROM product_concerns WHERE product_id=%s AND NOT (concern_code = ANY(%s))",
                     (product_id, list(found)))
        for code, (level, ev) in found.items():
            conn.execute(
                """INSERT INTO product_concerns (product_id, concern_code, level, evidence, rule_version)
                   VALUES (%s,%s,%s,%s,%s)
                   ON CONFLICT (product_id, concern_code) DO UPDATE SET level=EXCLUDED.level,
                     evidence=EXCLUDED.evidence, rule_version=EXCLUDED.rule_version, updated_at=now()""",
                (product_id, code, level, Jsonb(ev), RULE_VERSION))
        conn.execute("UPDATE products SET concerns_dirty=false, concerns_checked_at=now() WHERE id=%s", (product_id,))
    from .madhab import assess
    assess(conn, product_id)
    return found


@handler("concerns.refresh")
def h_concerns_refresh(ctx: Ctx):
    rows = ctx.conn.execute("SELECT id FROM products WHERE concerns_dirty LIMIT 5000").fetchall()
    for i, r in enumerate(rows):
        refresh_product(ctx.conn, str(r["id"]))
        if i % 200 == 0:
            ctx.heartbeat()
    if len(rows) == 5000:
        ctx.enqueue("concerns.refresh", "concerns.refresh:more", {}, priority="refresh")


@handler("concerns.product")
def h_concerns_product(ctx: Ctx):
    """Re-score one product now (used when a stale assessment is found)."""
    refresh_product(ctx.conn, ctx.payload["product_id"])


@handler("concerns.daily")
def h_concerns_daily(ctx: Ctx):
    """Date-driven changes (certificate expiry) need a daily re-check."""
    ctx.conn.execute(
        """UPDATE products SET concerns_dirty=true WHERE id IN (
             SELECT cl.subject_id::uuid FROM certification_links cl JOIN certifications c ON c.id=cl.certification_id
              WHERE cl.subject_type='product' AND c.expires_at BETWEEN current_date - 2 AND current_date)""")
    ctx.conn.execute("UPDATE products SET concerns_dirty=true WHERE concerns_checked_at IS NULL")
    ctx.enqueue("concerns.refresh", "concerns.refresh", {}, priority="refresh")
