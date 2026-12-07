"""Idempotent writes for products, evidence, formulations, gaps and review items.

Rules enforced here:
  * Products are created/found only by an exact normalized identifier, under an
    advisory lock, so competing workers cannot create duplicates.
  * Existing non-null product fields are never overwritten by a different value;
    the disagreement is recorded as a claim and sent to review.
  * A changed label creates a new formulation version; the old one is kept.
"""
from __future__ import annotations

import re

import hashlib
import json
from typing import Any

from .db import Jsonb
from .ingredients import ParsedIngredient, ParsedLabel, classify


def h(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()


def lock(conn, *key: Any) -> None:
    """Transaction-scoped advisory lock on an arbitrary key."""
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (h(*key),))


# ------------------------------------------------------------------ observations
def observe(conn, source_id: str, record_id: str, payload: Any, *, url: str | None = None,
            published_at=None, is_fixture: bool = False) -> int:
    ch = h(payload)
    row = conn.execute(
        """INSERT INTO source_observations (source_id, source_record_id, source_url, published_at,
                                            content_hash, payload, is_fixture)
           VALUES (%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (source_id, source_record_id, content_hash)
           DO UPDATE SET retrieved_at = now()
           RETURNING id""",
        (source_id, str(record_id), url, published_at, ch, Jsonb(payload), is_fixture)).fetchone()
    return row["id"]


# ------------------------------------------------------------------ products
PRODUCT_FIELDS = ("canonical_name", "brand", "manufacturer", "variant", "size_value", "size_unit",
                  "size_text", "strength", "dosage_form", "language", "jurisdiction")


def find_product(conn, scheme: str, value: str, market: str = "") -> str | None:
    row = conn.execute("SELECT product_id FROM product_identifiers WHERE scheme=%s AND value=%s AND market=%s",
                       (scheme, value, market)).fetchone()
    return str(row["product_id"]) if row else None


def get_or_create_product(conn, scheme: str, value: str, *, kind: str, market: str = "US",
                          id_market: str = "", fields: dict | None = None, source_id: str,
                          raw_value: str | None = None, is_fixture: bool = False) -> tuple[str, bool]:
    """Must be called inside a transaction."""
    lock(conn, "identifier", scheme, value, id_market)
    pid = find_product(conn, scheme, value, id_market)
    created = False
    if pid is None:
        f = {k: v for k, v in (fields or {}).items() if k in PRODUCT_FIELDS}
        cols = ["product_kind", "market", "is_fixture"] + list(f)
        row = conn.execute(
            f"INSERT INTO products ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) RETURNING id",
            [kind, market, is_fixture] + list(f.values())).fetchone()
        pid = str(row["id"])
        conn.execute(
            """INSERT INTO product_identifiers (product_id, scheme, value, raw_value, market, source_id)
               VALUES (%s,%s,%s,%s,%s,%s)""", (pid, scheme, value, raw_value, id_market, source_id))
        created = True
    else:
        merge_product_fields(conn, pid, fields or {}, source_id=source_id, kind=kind)
    return pid, created


def add_identifier(conn, product_id: str, scheme: str, value: str, *, market: str = "",
                   source_id: str, raw_value: str | None = None) -> bool:
    """Attach another exact identifier. If it already belongs to a different product,
    nothing is merged: the clash goes to review."""
    lock(conn, "identifier", scheme, value, market)
    other = find_product(conn, scheme, value, market)
    if other and other != str(product_id):
        review(conn, "identity_conflict", f"{scheme}:{value}:{market}",
               f"{scheme} {value} already attached to another product",
               {"existing_product": other, "candidate_product": str(product_id), "source": source_id})
        return False
    if not other:
        conn.execute(
            """INSERT INTO product_identifiers (product_id, scheme, value, raw_value, market, source_id)
               VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
            (product_id, scheme, value, raw_value, market, source_id))
    return True


def merge_product_fields(conn, pid: str, fields: dict, *, source_id: str, kind: str | None = None):
    cur = conn.execute("SELECT * FROM products WHERE id=%s", (pid,)).fetchone()
    sets, vals = [], []
    if kind and cur["product_kind"] == "unknown" and kind != "unknown":
        sets.append("product_kind=%s"); vals.append(kind)
    for k, v in fields.items():
        if k not in PRODUCT_FIELDS or v in (None, ""):
            continue
        if cur[k] in (None, ""):
            sets.append(f"{k}=%s"); vals.append(v)
        elif str(cur[k]).strip().lower() != str(v).strip().lower():
            add_claim(conn, "product", pid, k, str(v), source_id=source_id,
                      verification_state="conflict",
                      identity_issue=f"differs from stored value {cur[k]!r}")
    if sets:
        conn.execute(f"UPDATE products SET {', '.join(sets)}, updated_at=now() WHERE id=%s", vals + [pid])


# ------------------------------------------------------------------ claims
def add_claim(conn, subject_type: str, subject_id: Any, field: str, original_value: str | None, *,
              source_id: str, normalized_value: Any = None, scope: dict | None = None,
              observation_id: int | None = None, source_url: str | None = None,
              publisher: str | None = None, published_at=None, effective_at=None,
              verification_state: str = "unverified", identity_issue: str | None = None,
              extraction_method: str = "deterministic", license: str | None = None,
              attribution: str | None = None) -> int:
    ch = h(original_value, normalized_value, scope, published_at)
    if license is None or attribution is None or publisher is None:
        src = conn.execute("SELECT publisher, license, attribution FROM sources WHERE id=%s",
                           (source_id,)).fetchone()
        if src:
            publisher = publisher or src["publisher"]
            license = license or src["license"]
            attribution = attribution or src["attribution"]
    row = conn.execute(
        """INSERT INTO claims (subject_type, subject_id, field, original_value, normalized_value, scope,
                               source_id, source_observation_id, source_url, publisher, published_at,
                               effective_at, verification_state, identity_issue, extraction_method,
                               license, attribution, claim_hash)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (subject_type, subject_id, field, source_id, claim_hash)
           DO UPDATE SET retrieved_at = now(),
                         source_observation_id = COALESCE(EXCLUDED.source_observation_id, claims.source_observation_id)
           RETURNING id""",
        (subject_type, str(subject_id), field, original_value,
         Jsonb(normalized_value) if normalized_value is not None else None, Jsonb(scope or {}),
         source_id, observation_id, source_url, publisher, published_at, effective_at,
         verification_state, identity_issue, extraction_method, license, attribution, ch)).fetchone()
    return row["id"]


# ------------------------------------------------------------------ review & gaps
def review(conn, item_type: str, dedupe_key: str, reason: str, details: dict | None = None) -> None:
    conn.execute(
        """INSERT INTO review_queue (item_type, dedupe_key, reason, details) VALUES (%s,%s,%s,%s)
           ON CONFLICT (item_type, dedupe_key) DO UPDATE SET details = review_queue.details || EXCLUDED.details""",
        (item_type, dedupe_key, reason, Jsonb(details or {})))


def open_gap(conn, product_id: str, field: str, *, priority: int = 50, retry_in_hours: float = 0) -> None:
    conn.execute(
        """INSERT INTO research_gaps (product_id, field, priority, next_retry_at)
           VALUES (%s,%s,%s, now() + %s::float8 * interval '1 hour')
           ON CONFLICT (product_id, field) DO NOTHING""",
        (product_id, field, priority, retry_in_hours))


def record_check(conn, product_id: str, field: str, source_id: str, result: str,
                 *, retry_in_hours: float | None = 24) -> None:
    """Note that a source was checked for a gap; schedule the next retry with backoff."""
    conn.execute(
        """UPDATE research_gaps
              SET sources_checked = sources_checked || %s,
                  attempts = attempts + 1,
                  next_retry_at = now() + (%s::float8 * LEAST(power(2, attempts), 64)) * interval '1 hour',
                  updated_at = now()
            WHERE product_id=%s AND field=%s AND status='open'""",
        (Jsonb([{"source": source_id, "result": result}]), retry_in_hours or 24, product_id, field))


def close_gap(conn, product_id: str, field: str, source_id: str) -> None:
    conn.execute(
        """UPDATE research_gaps SET status='closed', updated_at=now(),
                  sources_checked = sources_checked || %s
            WHERE product_id=%s AND field=%s""",
        (Jsonb([{"source": source_id, "result": "found"}]), product_id, field))


# ------------------------------------------------------------------ fetch state
def mark_fetch(conn, source_id: str, scope: str = "default", *, ok: bool, cursor: dict | None = None,
               error: str | None = None, items: int | None = None) -> None:
    conn.execute(
        """INSERT INTO source_fetch_state (source_id, scope, last_attempt_at, last_success_at, cursor, last_error, items_last_run)
           VALUES (%s,%s, now(), CASE WHEN %s THEN now() END, COALESCE(%s, '{}'::jsonb), %s, %s)
           ON CONFLICT (source_id, scope) DO UPDATE SET
             last_attempt_at = now(),
             last_success_at = CASE WHEN %s THEN now() ELSE source_fetch_state.last_success_at END,
             cursor = COALESCE(%s, source_fetch_state.cursor),
             last_error = %s,
             items_last_run = COALESCE(%s, source_fetch_state.items_last_run)""",
        (source_id, scope, ok, Jsonb(cursor) if cursor else None, error, items,
         ok, Jsonb(cursor) if cursor else None, error, items))
    if ok and source_id in RECALL_SOURCES:
        # The whole catalog was compared against this regulator feed as of now (links are made per notice),
        # so products without a link were checked with nothing found.
        conn.execute(
            """INSERT INTO recall_source_syncs (source_id, scope, synced_at, notices_seen) VALUES (%s, %s, now(), %s)
               ON CONFLICT (source_id, scope) DO UPDATE SET synced_at=now(), notices_seen=EXCLUDED.notices_seen""",
            (source_id, scope, items))


RECALL_SOURCES = {"openfda_enforcement", "fsis_recalls", "cpsc_recalls"}


def get_cursor(conn, source_id: str, scope: str = "default") -> dict:
    row = conn.execute("SELECT cursor FROM source_fetch_state WHERE source_id=%s AND scope=%s",
                       (source_id, scope)).fetchone()
    return row["cursor"] if row else {}


def bump_coverage(conn, source_id: str, category: str, market: str, *, with_ingredients: bool):
    conn.execute(
        """INSERT INTO coverage (source_id, category, market, items_seen, items_with_ingredients, last_run_at)
           VALUES (%s,%s,%s,1,%s,now())
           ON CONFLICT (source_id, category, market) DO UPDATE SET
             items_seen = coverage.items_seen + 1,
             items_with_ingredients = coverage.items_with_ingredients + EXCLUDED.items_with_ingredients,
             last_run_at = now()""",
        (source_id, category, market, 1 if with_ingredients else 0))


# ------------------------------------------------------------------ ingredients
def ingredient_id(conn, normalized: str) -> int:
    canon, kind, e_number, sd = classify(normalized)
    row = conn.execute(
        """INSERT INTO ingredients (canonical_name, ingredient_kind, e_number, source_dependent)
           VALUES (%s,%s,%s,%s)
           ON CONFLICT (canonical_name) DO UPDATE SET
             source_dependent = ingredients.source_dependent OR EXCLUDED.source_dependent
           RETURNING id""", (canon, kind, e_number, sd)).fetchone()
    conn.execute("INSERT INTO ingredient_aliases (alias, ingredient_id) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                 (normalized, row["id"]))
    return row["id"]


def store_formulation(conn, product_id: str, *, market: str, source_id: str, observation_id: int | None,
                      source_url: str | None, ingredients_text: str | None, parsed: ParsedLabel | None,
                      list_kind: str = "ingredients", label_language: str | None = None,
                      label_version: str | None = None, effective_from=None,
                      completeness: str | None = None, structured_items: list[dict] | None = None) -> tuple[int, bool]:
    """Insert or touch a formulation. Returns (formulation_id, is_new_version).

    structured_items: for drug labels - [{'name','role','strength_text','unii'}] from SPL.
    """
    lock(conn, "formulation", product_id, market, list_kind, source_id)
    norm_text = " ".join((ingredients_text or "").split()).lower()
    content_hash = h(norm_text, structured_items)
    if completeness is None:
        completeness = "unavailable" if not norm_text and not structured_items else (
            "complete" if (parsed and parsed.complete) or structured_items else "partial")
    existing = conn.execute(
        """SELECT id FROM formulations WHERE product_id=%s AND market=%s AND list_kind=%s
               AND source_id=%s AND content_hash=%s""",
        (product_id, market, list_kind, source_id, content_hash)).fetchone()
    if existing:
        conn.execute("UPDATE formulations SET last_seen_at=now() WHERE id=%s", (existing["id"],))
        return existing["id"], False
    prev = conn.execute(
        """SELECT id FROM formulations WHERE product_id=%s AND market=%s AND list_kind=%s
               AND source_id=%s AND is_current""", (product_id, market, list_kind, source_id)).fetchone()
    fid = conn.execute(
        """INSERT INTO formulations (product_id, market, list_kind, ingredients_text, label_language,
                                     completeness, label_version, content_hash, effective_from,
                                     source_id, source_observation_id, source_url)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
        (product_id, market, list_kind, ingredients_text, label_language, completeness, label_version,
         content_hash, effective_from, source_id, observation_id, source_url)).fetchone()["id"]
    if prev:
        # Reformulation / label change: keep the old version, close it.
        conn.execute(
            """UPDATE formulations SET is_current=false, superseded_at=now(), superseded_by=%s
                WHERE id=%s""", (fid, prev["id"]))
    if list_kind == "materials" and ingredients_text:
        from .animal import parse_materials
        for pos, (component, material) in enumerate(parse_materials(ingredients_text), 1):
            conn.execute(
                """INSERT INTO formulation_ingredients (formulation_id, position, label_text, normalized_name,
                       role, component) VALUES (%s,%s,%s,%s,'material',%s)""",
                (fid, pos, material, material.lower(), component))
    elif parsed:
        _store_items(conn, fid, parsed.ingredients, None, "ingredient")
        for kind, items in (("contains", parsed.contains), ("may_contain", parsed.may_contain)):
            for text, allergen, statement in items:
                conn.execute(
                    """INSERT INTO allergen_statements (formulation_id, statement_kind, allergen, original_text, statement_text)
                       VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                    (fid, kind, allergen, text, statement))
    for pos, it in enumerate(structured_items or [], 1):
        iid = ingredient_id(conn, it["name"].lower())
        if it.get("role") == "active":
            conn.execute("UPDATE ingredients SET ingredient_kind='active', unii=COALESCE(unii,%s) WHERE id=%s AND ingredient_kind='food'",
                         (it.get("unii"), iid))
        elif it.get("role") == "inactive":
            conn.execute("UPDATE ingredients SET ingredient_kind='excipient', unii=COALESCE(unii,%s) WHERE id=%s AND ingredient_kind='food'",
                         (it.get("unii"), iid))
        conn.execute(
            """INSERT INTO formulation_ingredients (formulation_id, position, label_text, normalized_name,
                   ingredient_id, role, strength_text, quantity, unit)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (fid, pos, it["name"], it["name"].lower(), iid, it.get("role", "ingredient"),
             it.get("strength_text"), it.get("quantity"), it.get("unit")))
    from .animal import scan_formulation
    scan_formulation(conn, fid)
    derive_listed_allergens(conn, fid)
    # Conflict detection against other sources' current label for the same product/market.
    others = conn.execute(
        """SELECT id, source_id, ingredients_text FROM formulations
            WHERE product_id=%s AND market=%s AND list_kind=%s AND is_current AND source_id<>%s""",
        (product_id, market, list_kind, source_id)).fetchall()
    for o in others:
        if o["ingredients_text"] and norm_text and " ".join(o["ingredients_text"].split()).lower() != norm_text:
            review(conn, "label_conflict", f"{product_id}:{market}:{list_kind}",
                   "Sources disagree on the current label text",
                   {"formulations": sorted([fid, o["id"]]), "sources": sorted([source_id, o["source_id"]])})
    return fid, True


def _store_items(conn, fid: int, items: list[ParsedIngredient], parent: int | None, role: str):
    for pos, it in enumerate(items, 1):
        iid = ingredient_id(conn, it.normalized)
        row = conn.execute(
            """INSERT INTO formulation_ingredients (formulation_id, position, parent_id, label_text,
                   normalized_name, ingredient_id, role, percent, declared_function, declared_origin)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
            (fid, pos, parent, it.label_text, it.normalized, iid, role, it.percent,
             it.declared_function, it.declared_origin)).fetchone()
        sd = conn.execute("SELECT source_dependent FROM ingredients WHERE id=%s", (iid,)).fetchone()["source_dependent"]
        if it.declared_origin or sd or it.alcohol_declared:
            conn.execute(
                """INSERT INTO ingredient_origin_evidence (formulation_ingredient_id, origin_status, origin_value,
                       alcohol_carrier, label_wording, checked_sources)
                   VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                (row["id"], "resolved" if it.declared_origin else "unresolved", it.declared_origin,
                 True if it.alcohol_declared else None, it.label_text,
                 Jsonb([{"source": "label", "result": "origin declared on label" if it.declared_origin
                         else "label does not state origin"}])))
        if it.children:
            _store_items(conn, fid, it.children, row["id"], role)


def open_origin_gaps(conn, formulation_id: int, product_id: str) -> int:
    """Open a research gap for every unresolved source-dependent ingredient."""
    rows = conn.execute(
        """SELECT fi.id FROM formulation_ingredients fi
             JOIN ingredient_origin_evidence oe ON oe.formulation_ingredient_id = fi.id
            WHERE fi.formulation_id=%s AND oe.origin_status='unresolved'""", (formulation_id,)).fetchall()
    for r in rows:
        open_gap(conn, product_id, f"origin:{r['id']}", priority=40)
    return len(rows)


# Allergens named in the ingredient list are evidence on their own ("casein hydrolysate (milk)"),
# kept separate from a manufacturer "Contains" statement. Coconut is left out: FDA no longer lists
# it as a tree nut (2025 guidance), so its presence is not evidence of a tree-nut allergen.
_LISTED_SKIP = {"coconut"}


def derive_listed_allergens(conn, fid: int) -> int:
    from .ingredients import ALLERGEN_WORDS
    n, seen = 0, set(r["allergen"] for r in conn.execute(
        "SELECT allergen FROM allergen_statements WHERE formulation_id=%s AND statement_kind='listed_in_ingredients'", (fid,)))
    # One row per allergen, citing the top-level ingredient that names it ("whey (milk)", not its "milk" child).
    for it in conn.execute("""SELECT label_text FROM formulation_ingredients WHERE formulation_id=%s
                               ORDER BY parent_id NULLS FIRST, position, id""", (fid,)).fetchall():
        t = (it["label_text"] or "").lower()
        for word, tag in ALLERGEN_WORDS.items():
            if word in _LISTED_SKIP or tag in seen or not re.search(rf"\b{re.escape(word)}\b", t):
                continue
            seen.add(tag)
            r = conn.execute(
                """INSERT INTO allergen_statements (formulation_id, statement_kind, allergen, original_text, statement_text)
                   VALUES (%s,'listed_in_ingredients',%s,%s,%s) ON CONFLICT DO NOTHING""",
                (fid, tag, it["label_text"], f"{tag} named in the ingredient list"))
            n += r.rowcount
    return n
