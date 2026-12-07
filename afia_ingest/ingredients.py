"""Deterministic ingredient-label parsing and normalization.

The parser keeps label order and nesting, extracts declared percentages, and pulls
'Contains' / 'May contain' statements out verbatim. It never invents origins:
an origin is only 'declared' when the label text itself states it.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# ------------------------------------------------------------------ reference data
# Additive aliases -> (canonical name, E-number). Reference normalization only.
ADDITIVES: dict[str, tuple[str, str]] = {
    "citric acid": ("citric acid", "E330"), "e330": ("citric acid", "E330"),
    "ascorbic acid": ("ascorbic acid", "E300"), "e300": ("ascorbic acid", "E300"),
    "sodium benzoate": ("sodium benzoate", "E211"), "e211": ("sodium benzoate", "E211"),
    "potassium sorbate": ("potassium sorbate", "E202"), "e202": ("potassium sorbate", "E202"),
    "sorbic acid": ("sorbic acid", "E200"),
    "xanthan gum": ("xanthan gum", "E415"), "e415": ("xanthan gum", "E415"),
    "guar gum": ("guar gum", "E412"), "gum arabic": ("gum arabic", "E414"),
    "acacia gum": ("gum arabic", "E414"), "gum acacia": ("gum arabic", "E414"),
    "carrageenan": ("carrageenan", "E407"), "pectin": ("pectin", "E440"),
    "soy lecithin": ("soy lecithin", "E322"), "sunflower lecithin": ("sunflower lecithin", "E322"),
    "lecithin": ("lecithin", "E322"),
    "mono- and diglycerides": ("mono- and diglycerides of fatty acids", "E471"),
    "mono and diglycerides": ("mono- and diglycerides of fatty acids", "E471"),
    "monoglycerides": ("mono- and diglycerides of fatty acids", "E471"),
    "e471": ("mono- and diglycerides of fatty acids", "E471"),
    "glycerin": ("glycerol", "E422"), "glycerine": ("glycerol", "E422"), "glycerol": ("glycerol", "E422"),
    "e422": ("glycerol", "E422"),
    "carmine": ("carmine", "E120"), "cochineal": ("carmine", "E120"), "e120": ("carmine", "E120"),
    "gelatin": ("gelatin", "E441"), "gelatine": ("gelatin", "E441"),
    "magnesium stearate": ("magnesium stearate", "E470b"),
    "stearic acid": ("stearic acid", "E570"),
    "l-cysteine": ("L-cysteine", "E920"), "e920": ("L-cysteine", "E920"),
    "shellac": ("shellac", "E904"), "confectioner's glaze": ("shellac", "E904"),
    "sucralose": ("sucralose", "E955"), "stevia leaf extract": ("steviol glycosides", "E960"),
    "steviol glycosides": ("steviol glycosides", "E960"), "reb a": ("steviol glycosides", "E960"),
    "aspartame": ("aspartame", "E951"), "acesulfame potassium": ("acesulfame K", "E950"),
    "caramel color": ("caramel color", "E150"), "red 40": ("Allura Red AC", "E129"),
    "fd&c red no. 40": ("Allura Red AC", "E129"), "yellow 5": ("tartrazine", "E102"),
    "yellow 6": ("sunset yellow FCF", "E110"), "blue 1": ("brilliant blue FCF", "E133"),
    "titanium dioxide": ("titanium dioxide", "E171"), "sodium bicarbonate": ("sodium bicarbonate", "E500"),
    "baking soda": ("sodium bicarbonate", "E500"), "malic acid": ("malic acid", "E296"),
    "sodium citrate": ("sodium citrate", "E331"), "calcium chloride": ("calcium chloride", "E509"),
    "tocopherols": ("tocopherols", "E306"), "mixed tocopherols": ("tocopherols", "E306"),
    "disodium phosphate": ("disodium phosphate", "E339"), "phosphoric acid": ("phosphoric acid", "E338"),
    "polysorbate 80": ("polysorbate 80", "E433"), "monosodium glutamate": ("monosodium glutamate", "E621"),
    "msg": ("monosodium glutamate", "E621"), "lactic acid": ("lactic acid", "E270"),
    "tartaric acid": ("tartaric acid", "E334"), "sodium nitrite": ("sodium nitrite", "E250"),
    "erythritol": ("erythritol", "E968"), "cellulose gum": ("carboxymethylcellulose", "E466"),
    "gellan gum": ("gellan gum", "E418"), "locust bean gum": ("locust bean gum", "E410"),
    "calcium carbonate": ("calcium carbonate", "E170"), "silicon dioxide": ("silicon dioxide", "E551"),
}

# Ingredients whose origin varies by supplier; flagged so research targets them.
SOURCE_DEPENDENT = {
    "gelatin", "natural flavors", "natural flavor", "artificial flavors", "flavors", "flavor",
    "natural flavoring", "enzymes", "enzyme", "rennet", "glycerol", "mono- and diglycerides of fatty acids",
    "L-cysteine", "magnesium stearate", "stearic acid", "carmine", "shellac", "whey", "cheese cultures",
    "lipase", "pepsin", "collagen", "lecithin", "polysorbate 80", "vitamin d3",
    "omega-3", "fish oil", "emulsifier", "emulsifiers", "shortening", "animal fat", "tallow", "lard",
    "bone char", "keratin", "lanolin", "squalene", "tocopherols",
}

# Wording that itself declares an origin on the label.
DECLARED_ORIGIN_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\b(pork|porcine|swine|lard|bacon|ham)\b", re.I), "porcine"),
    (re.compile(r"\b(beef|bovine)\b", re.I), "bovine"),
    (re.compile(r"\b(fish|marine)\b", re.I), "fish"),
    (re.compile(r"\b(chicken|poultry)\b", re.I), "poultry"),
    (re.compile(r"\b(plant[- ]based|vegetable|soy|sunflower|palm|coconut|plant)\b", re.I), "plant"),
    (re.compile(r"\bmicrobial\b", re.I), "microbial"),
]

ALLERGEN_WORDS = {
    "milk": "milk", "dairy": "milk", "egg": "eggs", "eggs": "eggs", "fish": "fish",
    "shellfish": "crustacean shellfish", "crustacean": "crustacean shellfish", "shrimp": "crustacean shellfish",
    "tree nut": "tree nuts", "tree nuts": "tree nuts", "almond": "tree nuts", "almonds": "tree nuts",
    "cashew": "tree nuts", "walnut": "tree nuts", "walnuts": "tree nuts", "pecan": "tree nuts",
    "coconut": "tree nuts", "hazelnut": "tree nuts", "hazelnuts": "tree nuts",
    "peanut": "peanuts", "peanuts": "peanuts", "wheat": "wheat", "gluten": "gluten",
    "soy": "soy", "soybean": "soy", "soybeans": "soy", "sesame": "sesame",
}

# ------------------------------------------------------------------ parsing
_PCT = re.compile(r"\(?\s*(\d+(?:[.,]\d+)?)\s*%\s*\)?")
_CONTAINS = re.compile(r"(?:^|[.;\n]\s*)(contains|allergens?)\s*:?\s*(.+?)(?:[.;\n]|$)", re.I)
_MAY_CONTAIN = re.compile(
    r"((?:may contain|may also contain|made (?:in|on) (?:a )?(?:facility|equipment|shared)[^.;\n]*?"
    r"(?:that|which) (?:also )?(?:processes|handles)|processed in a facility[^.;\n]*?)[^.;\n]*)", re.I)
_LESS_THAN = re.compile(r"^(?:and\s+)?(?:contains\s+)?(?:\d+(?:\.\d+)?\s*%\s*or\s+less\s+of|less\s+than\s+\d+(?:\.\d+)?\s*%\s*of)\s*:?\s*", re.I)
_INGREDIENT_PREFIX = re.compile(r"^\s*(?:ingredients?|inactive ingredients?|active ingredients?)\s*:\s*", re.I)


@dataclass
class ParsedIngredient:
    label_text: str
    normalized: str
    percent: float | None = None
    declared_origin: str | None = None
    declared_function: str | None = None
    alcohol_declared: bool = False
    children: list["ParsedIngredient"] = field(default_factory=list)


@dataclass
class ParsedLabel:
    ingredients: list[ParsedIngredient]
    contains: list[tuple[str, str | None, str]]     # (item text, normalized allergen, full statement)
    may_contain: list[tuple[str, str | None, str]]
    complete: bool


def _split_top(text: str, seps: str = ",;") -> list[str]:
    out, depth, cur = [], 0, []
    for ch in text:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        if ch in seps and depth == 0:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur))
    return [p.strip() for p in out if p.strip()]


def normalize_name(text: str) -> str:
    t = _PCT.sub(" ", text)
    t = re.sub(r"[*†‡]+", "", t)
    t = re.sub(r"\s+", " ", t).strip(" .:-").lower()
    t = re.sub(r"^organic\s+", "", t)
    return t


_ANALOGUE = re.compile(r"(?i)\b(bacon|ham|pork|beef|chicken)\s+flavou?r|\b(imitation|artificial|vegan|plant[- ]based|"
                       r"meatless|soy|turkey)\s+(bacon|ham|pork)\b|\b(bacon|ham|beef|chicken)[- ]flavou?red\b")


def _declared_origin(text: str) -> str | None:
    if _ANALOGUE.search(text):
        return None   # 'imitation bacon flavor' states no animal source
    for pat, origin in DECLARED_ORIGIN_PATTERNS:
        if pat.search(text):
            return origin
    return None


_FUNCTION_WORDS = ("preservative", "emulsifier", "thickener", "stabilizer", "color", "colour",
                   "antioxidant", "acidulant", "sweetener", "to preserve freshness", "for color",
                   "leavening", "firming agent", "anti-caking agent")


def _parse_item(raw: str) -> ParsedIngredient | None:
    raw = raw.strip().strip(".")
    raw = _LESS_THAN.sub("", raw)
    if not raw:
        return None
    # "Casein hydrolysate (milk) (17%)": a trailing percentage group after another group is the
    # item's own percentage, not part of the first group.
    trailing_pct, verbatim = None, raw
    tp = re.search(r"\s*[(\[]\s*(\d+(?:[.,]\d+)?)\s*%\s*[)\]]\s*$", raw)
    if tp and re.search(r"[(\[]", raw[:tp.start()]):
        trailing_pct = float(tp.group(1).replace(",", "."))
        raw = raw[:tp.start()].strip()
    m = re.match(r"^([^(\[]*?)\s*[(\[](.*)[)\]]\s*(.*)$", raw, re.S)
    children: list[ParsedIngredient] = []
    origin_from_inner = None
    head, inner, tail = raw, "", ""
    if m:
        head, inner, tail = m.group(1), m.group(2), m.group(3)
    pct = None
    inner_is_pct = bool(re.fullmatch(r"\s*\d+(?:[.,]\d+)?\s*%\s*", inner or ""))
    pm = _PCT.search(inner if inner_is_pct else head)
    if pm:
        pct = float(pm.group(1).replace(",", "."))
    if trailing_pct is not None:
        pct = trailing_pct
    func = None
    if inner and not inner_is_pct:
        low = inner.lower().strip()
        if low in ALLERGEN_WORDS:
            pass   # "(milk)", "(soy)": allergen qualifier of the item, not a separate sub-ingredient
        elif "," not in inner and len(low.split()) <= 3 and _declared_origin(inner) and \
                re.fullmatch(r"(from\s+)?[a-z\- ]+?(\s+source[d]?)?", low):
            # 'Gelatin (Pork)', 'Mono- and diglycerides (from vegetable oil)'
            origin_from_inner = _declared_origin(inner)
        elif re.search(r"\b(alcohol|ethanol|ethyl alcohol)\b", low) and "," not in inner:
            func = None  # qualifier, not a sub-ingredient
        elif any(low.startswith(w) or low == w for w in _FUNCTION_WORDS):
            func = inner.strip()
        else:
            for part in _split_top(inner):
                child = _parse_item(part)
                if child:
                    children.append(child)
    elif not inner and ":" in head:
        # "Sweeteners: sugar, stevia" style group (rare at item level)
        pass
    name = normalize_name(head if head.strip() else raw)
    if not name:
        return None
    return ParsedIngredient(label_text=verbatim, normalized=name, percent=pct,
                            declared_origin=origin_from_inner or _declared_origin(head), declared_function=func,
                            alcohol_declared=bool(re.search(r"\b(alcohol|ethanol)\b", raw, re.I)),
                            children=children)


def _allergen(text: str) -> str | None:
    t = text.lower()
    for word, tag in ALLERGEN_WORDS.items():
        if re.search(rf"\b{re.escape(word)}\b", t):
            return tag
    return None


def parse_label(text: str | None) -> ParsedLabel:
    if not text or not text.strip():
        return ParsedLabel([], [], [], complete=False)
    body = text.replace("\r", "")
    contains, may = [], []
    for m in _MAY_CONTAIN.finditer(body):
        phrase = m.group(1).strip()
        tail_txt = re.split(r"(?i)contain[s]?|process(?:es)?|handles", phrase)[-1]
        for piece in re.split(r"(?i),|;|&|\band\b|\bor\b", tail_txt) or [phrase]:
            piece = piece.strip(" .:")
            if piece:
                may.append((piece, _allergen(piece), phrase))
    body_wo_may = _MAY_CONTAIN.sub("", body)
    for m in _CONTAINS.finditer(body_wo_may):
        if re.match(r"\s*\d", m.group(2)) or "or less" in m.group(2).lower():
            continue  # 'contains 2% or less of' is part of the ingredient list
        for piece in _split_top(m.group(2), ",;&"):
            piece = re.sub(r"^(and|or)\s+", "", piece.strip(" ."), flags=re.I)
            if piece:
                contains.append((piece, _allergen(piece), m.group(0).strip(" .;\n")))
    # Ingredient list = text before a standalone Contains/May contain statement.
    list_text = re.split(r"(?i)(?:^|[.\n]\s*)(?:contains\s*:|allergens?\s*:|may (?:also )?contain)", body_wo_may)[0]
    list_text = _INGREDIENT_PREFIX.sub("", list_text.strip())
    # '2% or less of:' groups flatten into the main list, order preserved.
    list_text = re.sub(r"(?i)\b(?:contains\s+)?\d+(?:\.\d+)?\s*%\s*or\s+less\s+of\s*:?", ",", list_text)
    items = [it for it in (_parse_item(p) for p in _split_top(list_text)) if it]
    complete = bool(items) and not re.search(r"\.\.\.|…|\bpartial\b", text)
    # dedupe statement lists while keeping order
    contains = list(dict.fromkeys(contains))
    may = list(dict.fromkeys(may))
    return ParsedLabel(items, contains, may, complete)


def classify(normalized: str) -> tuple[str, str, str | None, bool]:
    """Return (canonical_name, kind, e_number, source_dependent) for a normalized name."""
    key = normalized.lower().strip()
    if key in ADDITIVES:
        canon, e = ADDITIVES[key]
        return canon, "additive", e, canon in SOURCE_DEPENDENT or key in SOURCE_DEPENDENT
    m = re.fullmatch(r"e\s?(\d{3}[a-z]?)", key)
    if m:
        e = "E" + m.group(1)
        for canon, en in ADDITIVES.values():
            if en == e:
                return canon, "additive", e, canon in SOURCE_DEPENDENT
        return e, "additive", e, False
    base = re.sub(r"\b(pork|porcine|beef|bovine|fish|plant[- ]based|vegetable)\s+", "", key)
    sd = key in SOURCE_DEPENDENT or base in SOURCE_DEPENDENT or any(
        key.endswith(" " + s) for s in ("flavors", "flavor", "flavoring", "enzymes", "gelatin"))
    if base in ADDITIVES:
        canon, e = ADDITIVES[base]
        return canon, "additive", e, sd
    return key, "food", None, sd
