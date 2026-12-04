"""Animal-origin and ethanol evidence across all product types.

Covers food, cosmetics, medicines and non-food goods: leather and suede (shoes,
clothing, bags, belts, wallets, watch straps), bristles (hair, makeup and paint
brushes), fur, down, wool, and animal-derived cosmetic and drug ingredients.

Rules:
  * Only wording on the label, page or document is used. 'Leather' without a
    species stays animal-derived with the species unresolved, so a research gap opens.
  * Synthetic wording ('PU leather', 'vegan leather', 'faux suede') is recognized
    first so it is never read as animal leather.
  * Results are evidence categories for Afia's assessment, never a halal ruling.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .db import Jsonb

PATTERN_VERSION = 1

# ---------------------------------------------------------------- reference patterns
SYNTHETIC = re.compile(
    r"\b(faux|vegan|synthetic|imitation|artificial|man[- ]made|pu|polyurethane|pvc|plant[- ]based|"
    r"microfib(?:er|re)|recycled polyester|apple|cactus|mushroom|mycelium)\s+(leather|suede|nubuck|fur|bristles?)\b|"
    r"\b(leatherette|pleather|vegan leather|faux fur|synthetic bristles?|nylon bristles?|taklon)\b", re.I)

# (pattern, species, material kind). Checked in order; first match wins.
SPECIES_PATTERNS: list[tuple[str, str, str]] = [
    # --- porcine (pig, hog, boar, swine)
    (r"pig\s?skin|pig\s?suede|pig\s?leather|pig\s?split|pig\s?nubuck|hog\s?skin|hog\s?leather|"
     r"porcine\s+leather|pigsuede", "porcine", "leather"),
    (r"(?:boar|hog|pig)\s*(?:hair\s*)?bristles?|bristles?\s*\((?:boar|hog|pig)\)", "porcine", "bristle"),
    (r"sodium\s+lardate|potassium\s+lardate|\blard\b|\blardate\b", "porcine", "fat"),
    (r"porcine|\bswine\b|\bpork\b|\bpig\b|\bhog\b|\bboar\b|\bbacon\b|\bham\b", "porcine", "derivative"),
    # --- other species (recorded so a scan can say what it IS, not only what it is not)
    (r"cow\s?hide|cow\s?leather|calf\s?skin|calf\s?leather|\bbovine\b|\bbeef\b|steer\s?hide|"
     r"buffalo\s+leather|water\s+buffalo", "bovine", "leather"),
    (r"lamb\s?skin|sheep\s?skin|sheep\s?leather|shearling|\blanolin\b|\bovine\b|\bmutton\b", "ovine", "leather"),
    (r"goat\s?skin|goat\s?leather|kid\s?skin|kid\s?leather|\bcashmere\b|\bmohair\b", "caprine", "leather"),
    (r"deer\s?skin|deer\s?leather|elk\s?skin|\bcervine\b", "cervine", "leather"),
    (r"horse\s?hide|horse\s?hair|shell\s+cordovan|\bequine\b", "equine", "leather"),
    (r"ostrich|kangaroo|snake\s?skin|python|crocodile|alligator|lizard|stingray|eel\s?skin",
     "exotic", "leather"),
    (r"fish\s+(?:gelatin|collagen|leather|skin)|marine\s+collagen|\bfish\b", "fish", "derivative"),
    (r"\bcarmine\b|cochineal|\bshellac\b|confectioner'?s glaze|\bbeeswax\b|cera alba|\bsilk\b", "insect", "derivative"),
    (r"goose\s+down|duck\s+down|\bdown\b(?=.*(?:fill|feather|insulation))|\bfeathers?\b", "avian", "fill"),
    (r"\bwool\b|merino|alpaca|angora|camel\s?hair", "other_mammal_fiber", "fiber"),
]
# Animal-derived, species not stated.
ANIMAL_UNKNOWN_SPECIES = re.compile(
    r"\b(genuine leather|real leather|leather|suede|nubuck|full[- ]grain|top[- ]grain|split leather|patent leather|"
    r"bonded leather|natural bristles?|\bfur\b|gelatin|gelatine|collagen|keratin|tallow|bone char|bone meal|"
    r"\bhorn\b|elastin|placenta|chondroitin|glucosamine(?= .*shellfish)|rennet|pepsin|heparin|pancrelipase|"
    r"pancreatin|lactose|whey|casein|milk)\b", re.I)
# Dairy is animal-derived but not a slaughter-origin question: kept but categorized.
DAIRY = re.compile(r"\b(lactose|whey|casein|milk)\b", re.I)

ETHANOL = re.compile(r"\b(alcohol denat\.?|denatured alcohol|dehydrated alcohol|sd alcohol(?:\s*[\d-]+[a-z]?)?|"
                     r"ethanol|ethyl alcohol|grain alcohol|alcohol)\b", re.I)
NOT_ETHANOL_PREFIX = re.compile(
    r"\b(cetyl|cetearyl|stearyl|behenyl|benzyl|isopropyl|lanolin|myristyl|oleyl|phenethyl|polyvinyl|sugar|"
    r"lauryl|arachidyl|isostearyl|propyl|butyl|amyl|wool wax|lanolin)\s+$", re.I)
ALCOHOL_FREE = re.compile(r"\b(alcohol[- ]free|without alcohol|0\.0\s*%\s*alcohol)\b", re.I)


@dataclass
class AnimalFinding:
    animal_derived: bool | None     # True / False (synthetic) / None (unknown)
    species: str | None             # porcine, bovine, ... ; None = not stated
    material_kind: str | None
    matched: str | None
    contains_ethanol: bool | None


def classify(text: str) -> AnimalFinding:
    t = text or ""
    ethanol = None
    for m in ETHANOL.finditer(t):
        if not NOT_ETHANOL_PREFIX.search(t[:m.start()]) and not ALCOHOL_FREE.search(t):
            ethanol = True
            break
    syn = SYNTHETIC.search(t)
    if syn and not re.search(r"(?i)\b(pig|hog|boar|cow|calf|lamb|sheep|goat|deer|genuine|real)\b", t):
        return AnimalFinding(False, None, "synthetic", syn.group(0), ethanol)
    flav = re.search(r"(?i)\b(bacon|ham|pork)\s+flavou?r|\b(imitation|artificial|vegan|plant[- ]based|meatless|"
                     r"soy|turkey|beef|chicken)\s+(bacon|ham|pork)\b|\b(bacon|ham)[- ]flavou?red\b", t)
    if flav:
        # 'Bacon flavor', 'imitation bacon', 'turkey bacon': pork content is not stated either way.
        return AnimalFinding(None, None, "flavor_or_analogue", flav.group(0), ethanol)
    for pat, species, kind in SPECIES_PATTERNS:
        m = re.search(pat, t, re.I)
        if m:
            return AnimalFinding(True, species, kind, m.group(0), ethanol)
    m = ANIMAL_UNKNOWN_SPECIES.search(t)
    if m:
        kind = "dairy" if DAIRY.search(m.group(0)) else (
            "leather" if re.search(r"(?i)leather|suede|nubuck|grain", m.group(0)) else
            "bristle" if "bristle" in m.group(0).lower() else "derivative")
        return AnimalFinding(True, None, kind, m.group(0), ethanol)
    return AnimalFinding(None, None, None, None, ethanol)


# ---------------------------------------------------------------- materials lists
_COMPONENT = re.compile(
    r"(?i)\b(upper|lining|linings|sock ?liner|insole|footbed|outsole|sole|midsole|heel|shell|body|outer|"
    r"fabric|trim|collar|tongue|strap|band|handle|bristles?|filling|fill|insulation|material|materials|"
    r"composition|exterior|interior|main material|lining material)\s*[:\-–]\s*")


def parse_materials(text: str) -> list[tuple[str | None, str]]:
    """Split 'Upper: pig suede, textile. Lining: synthetic. Sole: rubber.' into
    [(component, material), ...]. Order preserved; component None if unlabeled."""
    if not text:
        return []
    parts = _COMPONENT.split(text)
    out: list[tuple[str | None, str]] = []
    # split() yields [prefix, comp1, body1, comp2, body2, ...]
    pairs = [(None, parts[0])] + [(parts[i].lower(), parts[i + 1]) for i in range(1, len(parts) - 1, 2)]
    for comp, body in pairs:
        for piece in re.split(r"(?i)\s*(?:,|;|/|\+|\band\b|&|\.\s)\s*", body or ""):
            piece = piece.strip(" .")
            piece = re.sub(r"^\d+(?:\.\d+)?\s*%\s*", "", piece)   # '60% leather' -> 'leather'
            if piece and len(piece) > 1:
                out.append((comp, piece))
    return out


# ---------------------------------------------------------------- persistence
def _upsert_finding(conn, fi_id: int, label_text: str, f: AnimalFinding, excerpt: str | None = None,
                    source: str = "label") -> None:
    if f.animal_derived is None and not f.contains_ethanol:
        return
    status = "resolved" if (f.species or f.animal_derived is False) else "unresolved"
    origin_value = f.species if f.species else ("synthetic" if f.animal_derived is False else None)
    cur = conn.execute("SELECT * FROM ingredient_origin_evidence WHERE formulation_ingredient_id=%s",
                       (fi_id,)).fetchone()
    note = {"source": source, "result": (f"label states {f.matched!r}" if f.matched else "ethanol named on label"),
            "pattern_version": PATTERN_VERSION}
    if cur is None:
        conn.execute(
            """INSERT INTO ingredient_origin_evidence (formulation_ingredient_id, origin_status, origin_value, label_wording,
                   animal_derived, species, material_kind, contains_ethanol, alcohol_carrier, evidence_excerpt,
                   pattern_version, checked_sources)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (fi_id, status, origin_value, label_text, f.animal_derived, f.species, f.material_kind,
             f.contains_ethanol, f.contains_ethanol, excerpt, PATTERN_VERSION, Jsonb([note])))
        return
    # Never overwrite evidence from a stronger source (manufacturer statement, certificate) or a conflict.
    keep_origin = cur["origin_status"] in ("resolved", "conflict") and cur["claim_id"] is not None
    upd_status = cur["origin_status"] if keep_origin or (cur["origin_status"] == "resolved" and status == "unresolved") else status
    upd_value = cur["origin_value"] if keep_origin or (cur["origin_status"] == "resolved" and not origin_value) else origin_value
    conn.execute(
        """UPDATE ingredient_origin_evidence SET origin_status=%s, origin_value=%s,
                  animal_derived=COALESCE(%s, animal_derived), species=COALESCE(%s, species),
                  material_kind=COALESCE(%s, material_kind),
                  contains_ethanol=COALESCE(%s, contains_ethanol),
                  alcohol_carrier=COALESCE(alcohol_carrier, %s),
                  evidence_excerpt=COALESCE(%s, evidence_excerpt), pattern_version=%s,
                  checked_sources = checked_sources || %s, updated_at=now()
            WHERE formulation_ingredient_id=%s""",
        (upd_status, upd_value, f.animal_derived, f.species, f.material_kind,
         f.contains_ethanol, f.contains_ethanol, excerpt, PATTERN_VERSION,
         Jsonb([note]), fi_id))


_SENTENCE = re.compile(r"[^.;\n]+[.;\n]?")


def scan_formulation(conn, formulation_id: int, *, document_text: str | None = None,
                     source_url: str | None = None, source_id: str | None = None) -> dict:
    """Classify every item of a formulation. document_text (e.g. a drug label's
    description section) is searched for sentences that name both an ingredient
    and a species, e.g. 'derived from porcine intestinal mucosa'."""
    from . import store
    f = conn.execute("SELECT * FROM formulations WHERE id=%s", (formulation_id,)).fetchone()
    items = conn.execute("SELECT * FROM formulation_ingredients WHERE formulation_id=%s ORDER BY id",
                         (formulation_id,)).fetchall()
    counts = {"porcine": 0, "animal_unknown_species": 0, "ethanol": 0}
    for it in items:
        finding = classify(it["label_text"] + (f" ({it['declared_origin']})" if it["declared_origin"] else ""))
        if finding.animal_derived is None and it["declared_origin"]:
            finding = AnimalFinding(True, it["declared_origin"], "derivative", it["declared_origin"], finding.contains_ethanol)
        _upsert_finding(conn, it["id"], it["label_text"], finding)
        if finding.species == "porcine":
            counts["porcine"] += 1
        elif finding.animal_derived and not finding.species and finding.material_kind != "dairy":
            counts["animal_unknown_species"] += 1
            store.open_gap(conn, str(f["product_id"]), f"origin:{it['id']}", priority=35)
        if finding.contains_ethanol:
            counts["ethanol"] += 1
    if document_text:
        for sent in _SENTENCE.findall(document_text):
            sf = classify(sent)
            if not sf.species:
                continue
            for it in items:
                name_words = [w for w in re.findall(r"[a-z]{4,}", it["label_text"].lower())
                              if w not in ("sodium", "hydrochloride", "acid", "injection", "tablets")]
                if name_words and any(w in sent.lower() for w in name_words):
                    excerpt = sent.strip()[:300]
                    cid = store.add_claim(conn, "formulation", formulation_id, "species_statement", excerpt,
                                          source_id=source_id or f["source_id"], source_url=source_url or f["source_url"],
                                          scope={"formulation_ingredient_id": it["id"]}, verification_state="verified")
                    _upsert_finding(conn, it["id"], it["label_text"], sf, excerpt=excerpt, source="document_text")
                    conn.execute("UPDATE ingredient_origin_evidence SET claim_id=COALESCE(claim_id,%s) WHERE formulation_ingredient_id=%s",
                                 (cid, it["id"]))
                    conn.execute("""UPDATE research_gaps SET status='closed', updated_at=now()
                                     WHERE product_id=%s AND field=%s""", (f["product_id"], f"origin:{it['id']}"))
                    if sf.species == "porcine":
                        counts["porcine"] += 1
    conn.execute("UPDATE formulations SET animal_scan_version=%s WHERE id=%s", (PATTERN_VERSION, formulation_id))
    return counts
