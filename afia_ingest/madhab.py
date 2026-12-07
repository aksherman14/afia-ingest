"""Four-school (Hanafi, Maliki, Shafi'i, Hanbali) assessments for every product.

How it works:
  1. madhab_rules holds a versioned reference: for each rule_key (pork eaten, pigskin worn,
     shellfish, horse, carmine, alcohol traces...) the commonly reported position of each school,
     a one-line summary, and references a scholar should verify.
  2. Each product's stored evidence (ingredients/materials with species, alcohol, concerns,
     halal certificates) is mapped to rule_keys deterministically.
  3. The product's position per school = the most restrictive applicable position, with reasons.

The reference ruleset ships as DRAFT. These are summaries of well-known positions, written for
review, not fatwas. Afia's scholar approves (python -m afia_ingest madhab approve --by NAME) before
the scanner shows them as Afia's position. Medicines carry 'impermissible_unless_necessity' where
scholars allow necessity (darura).
"""
from __future__ import annotations

import re

from .db import Jsonb
from .registry import Ctx, handler

RULESET_VERSION = 1
SCHOOLS = ("hanafi", "maliki", "shafii", "hanbali")

P, PC, DL, DS, DB, CA, IM, IN = ("permissible", "permissible_conditional", "disliked", "disputed", "doubtful",
                                 "caution", "impermissible", "impermissible_unless_necessity")
SEVERITY = {P: 0, PC: 1, CA: 2, DL: 3, DS: 4, DB: 4, IN: 5, IM: 6}

REFS = "Al-Mawsu'a al-Fiqhiyya al-Kuwaitiyya (At'ima, Najasa, Ashriba); each school's standard manuals"

# rule_key: ({school: (position, summary)}, references)
RULES: dict[str, tuple[dict[str, tuple[str, str]], str]] = {
    "pork_ingested": ({s: (IM, "Pork and its parts are prohibited by text (Qur'an 2:173) in all four schools.")
                       for s in SCHOOLS}, "Qur'an 2:173, 5:3, 6:145"),
    "pork_transformed": ({  # e.g. pork gelatin, pork-derived glycerin: the istihala question
        "hanafi": (DS, "Istihala (complete transformation) can purify in principle; many contemporary Hanafi scholars "
                       "hold gelatin is not fully transformed, so prohibited."),
        "maliki": (DS, "Maliki school accepts istihala more broadly; whether gelatin qualifies is disputed."),
        "shafii": (IM, "Istihala is limited (e.g. wine to vinegar); pork-derived gelatin remains prohibited."),
        "hanbali": (IM, "Dominant view: prohibited; Ibn Taymiyya's wider istihala view is a minority position."),
    }, REFS + "; Islamic Fiqh Academy resolutions on gelatin"),
    "pork_material_use": ({  # pigskin leather/suede worn or carried
        "hanafi": (IM, "Pig is najis al-'ayn; tanning does not purify its skin."),
        "maliki": (IM, "Mashhur view: pig skin is not purified by tanning."),
        "shafii": (IM, "Tanning purifies hides except dog and pig."),
        "hanbali": (IM, "Pig skin is impure and not purified by tanning."),
    }, REFS),
    "pork_bristle_use": ({  # boar-bristle brushes
        "hanafi": (DS, "Classical texts allowed pig hair for cobblers out of need; otherwise avoided as impure."),
        "maliki": (PC, "Hair is considered pure in the Maliki school when shorn, including from pig."),
        "shafii": (IM, "Pig hair is impure."),
        "hanbali": (IM, "Pig hair is impure."),
    }, REFS),
    "alcohol_beverage": ({s: (IM, "Wine, beer and other intoxicating drinks (khamr) are prohibited, including as an "
                                  "ingredient, in all four schools.") for s in SCHOOLS}, "Qur'an 5:90; hadith 'every intoxicant is khamr'"),
    "alcohol_trace_food": ({
        "hanafi": (PC, "Abu Hanifa and Abu Yusuf distinguish non-grape/date alcohol; contemporary Hanafi scholars "
                       "permit non-khamr ethanol traces that cannot intoxicate."),
        "maliki": (DS, "All intoxicants are khamr; contemporary scholars differ on negligible, dissolved traces."),
        "shafii": (DS, "All intoxicants are khamr; contemporary scholars differ on negligible, dissolved traces."),
        "hanbali": (DS, "All intoxicants are khamr; contemporary scholars differ on negligible, dissolved traces."),
    }, REFS + "; Islamic Fiqh Academy (Jeddah) resolutions on alcohol in food and medicine"),
    "alcohol_topical": ({
        "hanafi": (PC, "Synthetic/non-khamr alcohol is not considered najis; use in cosmetics generally allowed."),
        "maliki": (DS, "Khamr is impure; whether synthetic denatured alcohol counts as khamr is disputed."),
        "shafii": (DS, "Khamr is impure; whether synthetic denatured alcohol counts as khamr is disputed."),
        "hanbali": (DS, "Khamr is impure; whether synthetic denatured alcohol counts as khamr is disputed."),
    }, REFS),
    "alcohol_imitation": ({s: (DS, "Non-alcoholic beer/wine or alcohol-named flavor: views differ (trace alcohol, "
                                   "resemblance to khamr).") for s in SCHOOLS}, REFS),
    "blood": ({s: (IM, "Flowing blood is prohibited by text in all four schools.") for s in SCHOOLS}, "Qur'an 6:145"),
    "human_derived": ({s: (IM, "Using human parts is prohibited out of human dignity.") for s in SCHOOLS}, REFS),
    "prohibited_species": ({
        "hanafi": (IM, "Domestic donkey, dog, predators and reptiles are prohibited."),
        "maliki": (IM, "Domestic donkey prohibited (mashhur); dog and predators prohibited or strongly disliked."),
        "shafii": (IM, "Domestic donkey, dog, predators and reptiles are prohibited."),
        "hanbali": (IM, "Domestic donkey, dog, predators and reptiles are prohibited."),
    }, REFS),
    "equine": ({
        "hanafi": (DL, "Abu Hanifa disliked horse meat; his two companions permitted it."),
        "maliki": (DS, "Reported as disliked or prohibited within the school."),
        "shafii": (P, "Permitted (hadith of Jabir)."),
        "hanbali": (P, "Permitted (hadith of Jabir)."),
    }, REFS),
    "shellfish_shrimp": ({
        "hanafi": (DS, "Only fish is permitted from the sea; scholars differ whether shrimp counts as fish."),
        "maliki": (P, "All sea creatures are permitted."),
        "shafii": (P, "Sea creatures are permitted."),
        "hanbali": (P, "Sea creatures are permitted (except a few that also live on land)."),
    }, REFS),
    "shellfish_other": ({
        "hanafi": (IM, "Only fish is permitted from the sea; crab, lobster, mussels, squid are not."),
        "maliki": (P, "All sea creatures are permitted."),
        "shafii": (P, "Sea creatures are permitted."),
        "hanbali": (P, "Sea creatures are permitted (crab disputed as amphibious)."),
    }, REFS),
    "insect_carmine": ({
        "hanafi": (IM, "Insects other than locusts are not eaten."),
        "maliki": (PC, "Insects without flowing blood may be eaten with intention of slaughter; carmine is "
                       "commonly allowed by Maliki-leaning authorities."),
        "shafii": (IM, "Insects other than locusts are not eaten."),
        "hanbali": (IM, "Insects other than locusts are not eaten."),
    }, REFS),
    "insect_secretion": ({s: (DS, "Shellac (insect resin): contemporary scholars differ; many treat it like other "
                                  "secretions and allow it.") for s in SCHOOLS}, REFS),
    "slaughter_unverified": ({s: (DB, "Meat, poultry or animal-derived ingredient (gelatin, rennet, fat) from a permitted "
                                      "species without a valid halal certificate: slaughter not verified.")
                              for s in SCHOOLS}, REFS),
    "animal_source_unknown": ({s: (DB, "Ingredient or material may be animal-derived and the source is not stated.")
                               for s in SCHOOLS}, REFS),
    "leather_unknown_species": ({s: (DB, "Leather/suede with species not stated; could be pig.") for s in SCHOOLS}, REFS),
    "leather_permitted_species": ({
        "hanafi": (P, "Tanning purifies hides of all animals except pig (and human)."),
        "maliki": (PC, "Tanned hide may be used, with limits on wet use in the mashhur view."),
        "shafii": (P, "Tanning purifies hides except dog and pig."),
        "hanbali": (DS, "Dominant narration: tanning does not purify carrion hide; another narration allows it."),
    }, REFS),
    "intoxicant": ({s: (IM, "Intoxicating substances are prohibited in all four schools.") for s in SCHOOLS}, REFS),
    "intoxicant_possible": ({s: (DS, "CBD/hemp extract may contain THC; non-intoxicating use is disputed.")
                             for s in SCHOOLS}, REFS),
    "tobacco_nicotine": ({s: (DS, "Contemporary scholars differ: many prohibit, some consider it strongly disliked.")
                          for s in SCHOOLS}, REFS),
    "cross_contact_pork": ({s: (CA, "Shared facility/equipment with pork: contamination risk, not an ingredient.")
                            for s in SCHOOLS}, REFS),
    "pork_notice": ({s: (DB, "An official notice reported undeclared pork or species in this product (check lot).")
                     for s in SCHOOLS}, REFS),
}

MEDICINE = {"otc_drug", "rx_drug", "vaccine"}
_INGESTIBLE = {"food", "drink", "supplement", "produce", "otc_drug", "rx_drug", "vaccine", "pet_food", "menu_item", "unknown"}
_TOPICAL = {"cosmetic", "personal_care"}


def seed_ruleset(conn) -> None:
    conn.execute("""INSERT INTO madhab_rulesets (version, status, notes) VALUES (%s,'draft',%s)
                    ON CONFLICT (version) DO NOTHING""",
                 (RULESET_VERSION, "Draft summaries of commonly reported positions; requires scholar approval."))
    for key, (by_school, refs) in RULES.items():
        for school, (pos, summary) in by_school.items():
            conn.execute(
                """INSERT INTO madhab_rules (ruleset_version, rule_key, school, position, summary, references_to_verify)
                   VALUES (%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (ruleset_version, rule_key, school) DO UPDATE SET position=EXCLUDED.position,
                     summary=EXCLUDED.summary, references_to_verify=EXCLUDED.references_to_verify
                   WHERE (SELECT status FROM madhab_rulesets WHERE version=%s) = 'draft'""",
                (RULESET_VERSION, key, school, pos, summary, refs, RULESET_VERSION))


def approve(conn, by: str) -> None:
    conn.execute("UPDATE madhab_rulesets SET status='approved', approved_by=%s, approved_at=now() WHERE version=%s",
                 (by, RULESET_VERSION))
    conn.execute("UPDATE products SET concerns_dirty=true")


def _item_rules(kind: str, it: dict, halal_cert: bool) -> list[str]:
    text = (it["label_text"] or "").lower()
    sp = it["species"] or (it["origin_value"] if it["origin_status"] == "resolved" else None)
    materials = it["list_kind"] == "materials"
    mk = it["material_kind"]
    keys: list[str] = []
    if sp == "porcine":
        if materials or kind in ("footwear", "apparel", "accessory", "consumer_good", "household"):
            keys.append("pork_bristle_use" if mk == "bristle" else "pork_material_use")
        elif re.search(r"gelatin|gelatine|collagen|glycer|stearate|stearic|lardate|emulsifier", text):
            keys.append("pork_transformed" if kind not in _TOPICAL else "pork_material_use")
        else:
            keys.append("pork_ingested" if kind not in _TOPICAL else "pork_material_use")
    elif it["species"] == "porcine_possible":
        keys.append("animal_source_unknown")
    if materials:
        if mk == "leather" and sp is None and it["animal_derived"]:
            keys.append("leather_unknown_species")
        elif mk == "leather" and sp not in (None, "porcine"):
            keys.append("leather_permitted_species")
        return keys
    if it["contains_ethanol"] or it["alcohol_carrier"]:
        if re.search(r"\b(wine|beer|ale|lager|rum|brandy|cognac|bourbon|whisk|vodka|gin|tequila|sake|mirin|liqueur|sherry|champagne)\b", text):
            keys.append("alcohol_beverage")
        elif kind in _TOPICAL:
            keys.append("alcohol_topical")
        else:
            keys.append("alcohol_trace_food")
    elif re.search(r"\bvanilla extract\b", text) and kind not in _TOPICAL:
        keys.append("alcohol_trace_food")
    if re.search(r"non[- ]?alcoholic|de-?alcoholi[sz]ed|\b(rum|wine|beer|brandy|bourbon|whisk(?:e)?y|liqueur)\s+flavou?r", text):
        keys.append("alcohol_imitation")
    if kind in _INGESTIBLE:
        if mk == "blood" or re.search(r"\bblood\b(?! orange)|\bplasma\b|h(a)?emoglobin", text):
            keys.append("blood")
        if sp in ("donkey", "canine", "exotic"):
            keys.append("prohibited_species")
        if sp == "equine":
            keys.append("equine")
        if sp == "shellfish":
            keys.append("shellfish_shrimp" if re.search(r"shrimp|prawn", text) else "shellfish_other")
        if sp == "insect":
            if re.search(r"carmine|cochineal", text):
                keys.append("insect_carmine")
            elif re.search(r"shellac|confectioner", text):
                keys.append("insect_secretion")
        if re.search(r"\b(thc|tetrahydrocannabinol|cannabis|marijuana|kratom|kava)\b", text):
            keys.append("intoxicant")
        elif re.search(r"\b(cbd|cannabidiol|hemp extract)\b", text):
            keys.append("intoxicant_possible")
        if not halal_cert and (sp in ("bovine", "ovine", "caprine", "poultry", "ruminant_other", "cervine") or
                               (re.search(r"\b(gelatin|gelatine|collagen|rennet|animal fat|tallow|meat|broth|stock)\b", text)
                                and sp not in ("porcine", "porcine_possible", "fish", "insect", "plant", "synthetic",
                                               "microbial", "shellfish"))):
            keys.append("slaughter_unverified")
    if sp == "human":
        keys.append("human_derived")
    if re.search(r"\b(nicotine|tobacco)\b", text):
        keys.append("tobacco_nicotine")
    if (sp is None and it["origin_status"] == "unresolved" and it["material_kind"] != "dairy"
            and (it["animal_derived"] or it["source_dependent"]) and "slaughter_unverified" not in keys):
        keys.append("animal_source_unknown")
    return keys


def assess(conn, product_id: str) -> dict[str, dict]:
    p = conn.execute("SELECT product_kind FROM products WHERE id=%s", (product_id,)).fetchone()
    kind = p["product_kind"]
    rs = conn.execute("SELECT status FROM madhab_rulesets WHERE version=%s", (RULESET_VERSION,)).fetchone()
    rules = {(r["rule_key"], r["school"]): r for r in conn.execute(
        "SELECT * FROM madhab_rules WHERE ruleset_version=%s", (RULESET_VERSION,))}
    halal_cert = bool(conn.execute(
        """SELECT 1 FROM certification_links cl JOIN certifications c ON c.id=cl.certification_id
            WHERE cl.subject_type='product' AND cl.subject_id=%s AND c.cert_type='halal' AND c.revoked_at IS NULL
              AND (c.expires_at IS NULL OR c.expires_at >= current_date)
              AND COALESCE(lower(c.status),'') NOT IN ('revoked','suspended','expired','withdrawn')""",
        (str(product_id),)).fetchone())
    items = conn.execute(
        """SELECT fi.id, fi.label_text, fi.component, f.list_kind, f.source_url, f.completeness,
                  oe.animal_derived, oe.species, oe.material_kind, oe.contains_ethanol, oe.alcohol_carrier,
                  oe.origin_status, oe.origin_value, oe.evidence_excerpt, COALESCE(ing.source_dependent,false) AS source_dependent
             FROM formulations f JOIN formulation_ingredients fi ON fi.formulation_id=f.id
             LEFT JOIN ingredient_origin_evidence oe ON oe.formulation_ingredient_id=fi.id
             LEFT JOIN ingredients ing ON ing.id=fi.ingredient_id
            WHERE f.product_id=%s AND f.is_current""", (product_id,)).fetchall()
    has_complete = bool(conn.execute(
        "SELECT 1 FROM formulations WHERE product_id=%s AND is_current AND completeness='complete'", (product_id,)).fetchone())
    reasons: dict[str, list] = {s: [] for s in SCHOOLS}

    def apply(key, ev):
        for s in SCHOOLS:
            r = rules.get((key, s))
            if not r:
                continue
            pos = r["position"]
            if kind in MEDICINE and pos == IM and key not in ("alcohol_beverage",):
                pos = IN
            reasons[s].append(dict(ev, rule_key=key, position=pos, summary=r["summary"]))

    for it in items:
        ev = {k: v for k, v in {"item": it["label_text"], "component": it["component"],
                                "evidence": it["evidence_excerpt"], "source_url": it["source_url"]}.items() if v}
        for key in dict.fromkeys(_item_rules(kind, dict(it), halal_cert)):
            apply(key, ev)
    for a in conn.execute(
            """SELECT a.original_text, a.statement_text FROM allergen_statements a JOIN formulations f ON f.id=a.formulation_id
                WHERE f.product_id=%s AND f.is_current AND a.statement_kind='may_contain'""", (product_id,)):
        if re.search(r"(?i)\b(pork|porcine|swine|lard|bacon|ham)\b", a["original_text"] or ""):
            apply("cross_contact_pork", {"item": a["original_text"], "evidence": a["statement_text"]})
    for n in conn.execute(
            """SELECT n.authority, n.official_id, n.reason FROM notice_product_links l JOIN notices n ON n.id=l.notice_id
                WHERE l.product_id=%s""", (product_id,)):
        if re.search(r"(?i)pork|porcine|swine|undeclared (?:species|meat)", n["reason"] or ""):
            apply("pork_notice", {"item": f"{n['authority']} {n['official_id']}", "evidence": n["reason"]})

    out = {}
    for s in SCHOOLS:
        rs_list = reasons[s]
        if rs_list:
            worst = max(rs_list, key=lambda r: SEVERITY[r["position"]])["position"]
            if worst == P and not has_complete:
                worst = "insufficient_data"
            elif worst == P:
                worst = "no_issue_found"
        else:
            worst = "no_issue_found" if has_complete or halal_cert else "insufficient_data"
        if halal_cert and worst in ("no_issue_found", DB, CA) and not any(
                r["position"] in (IM, IN) for r in rs_list):
            worst = "certified_halal" if not rs_list else worst
        out[s] = {"position": worst, "reasons": rs_list[:30]}
    inputs = assessment_inputs(conn, product_id)
    with conn.transaction():
        for s, v in out.items():
            conn.execute(
                """INSERT INTO product_madhab_assessments (product_id, school, position, reasons, ruleset_version, ruleset_status,
                                                         input_revision, assessed_inputs)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (product_id, school) DO UPDATE SET position=EXCLUDED.position, reasons=EXCLUDED.reasons,
                     ruleset_version=EXCLUDED.ruleset_version, ruleset_status=EXCLUDED.ruleset_status,
                     input_revision=EXCLUDED.input_revision, assessed_inputs=EXCLUDED.assessed_inputs, updated_at=now()""",
                (product_id, s, v["position"], Jsonb(v["reasons"]), RULESET_VERSION, rs["status"],
                 inputs["revision"], Jsonb(inputs)))
    return out


def assessment_inputs(conn, product_id: str) -> dict:
    """The exact evidence an assessment reads, summarized so a later check can tell whether the stored
    result still matches the live inputs (label versions, origin findings, certificates, recalls)."""
    import hashlib
    import json
    labels = [dict(r) for r in conn.execute(
        """SELECT id, source_id, label_version, content_hash FROM formulations
            WHERE product_id=%s AND is_current ORDER BY id""", (product_id,))]
    origin = conn.execute(
        """SELECT count(*) n, max(oe.updated_at)::text latest,
                  count(*) FILTER (WHERE oe.origin_status='unresolved') unresolved
             FROM ingredient_origin_evidence oe JOIN formulation_ingredients fi ON fi.id=oe.formulation_ingredient_id
             JOIN formulations f ON f.id=fi.formulation_id WHERE f.product_id=%s AND f.is_current""",
        (product_id,)).fetchone()
    certs = [r["certification_id"] for r in conn.execute(
        "SELECT certification_id FROM certification_links WHERE subject_type='product' AND subject_id=%s ORDER BY 1",
        (str(product_id),))]
    notices = [r["notice_id"] for r in conn.execute(
        "SELECT DISTINCT notice_id FROM notice_product_links WHERE product_id=%s ORDER BY 1", (product_id,))]
    body = {"ruleset_version": RULESET_VERSION, "labels": labels, "origin": dict(origin),
            "certifications": certs, "notices": notices}
    body["revision"] = hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()[:16]
    return body
