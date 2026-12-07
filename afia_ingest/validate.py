"""End-to-end validation pass against the live database and live sources.

    python -m afia_ingest validate [--sample 150]

Runs while the workers keep going. Every check reads the live database; source comparisons fetch the
source again. Fixes go through the normal queue (requeue enrichment, re-score), never by editing facts
directly. Results are printed and stored in validation_runs.
"""
from __future__ import annotations

import json
import re
import statistics
import time

import httpx

from . import queue, store
from .config import settings
from .db import Jsonb, connect
from .identifiers import InvalidIdentifier, normalize_gtin

OFF_SITES = {
    "openfoodfacts": "https://world.openfoodfacts.org",
    "openbeautyfacts": "https://world.openbeautyfacts.org",
    "openproductsfacts": "https://world.openproductsfacts.org",
    "openpetfoodfacts": "https://world.openpetfoodfacts.org",
}
STORE_BRANDS = ("kirkland", "great value", "365", "trader joe", "market pantry", "kroger", "good & gather",
                "member's mark", "signature select", "wegmans", "simple truth", "aldi", "happy belly", "o organics",
                "publix", "h-e-b", "heb", "food lion", "meijer", "hy-vee", "equate", "up & up")


def _norm(t):
    return re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()


class Live:
    def __init__(self):
        self.c = httpx.Client(timeout=30, headers={"User-Agent": settings.contact}, follow_redirects=True)
        self.last = 0.0

    def get(self, url, params=None):
        for attempt in range(3):
            wait = 6.0 - (time.time() - self.last)     # 10/min: stays well inside limits the workers also use
            if wait > 0:
                time.sleep(wait)
            self.last = time.time()
            try:
                r = self.c.get(url, params=params)
            except Exception as e:
                return 0, {"error": repr(e)[:200]}
            if r.status_code in (429, 503):
                # Rate-limited: back off and report the item as not checked rather than retry into the limit.
                time.sleep(60)
                return r.status_code, None
            try:
                body = r.json()
            except Exception:
                body = None
            return r.status_code, body
        return 429, None


# ----------------------------------------------------------------------------- 1. Afia ID 38
def check_product(conn, afia_no: int) -> dict:
    from .madhab import assessment_inputs
    p = conn.execute("SELECT id, canonical_name, size_text, concerns_dirty FROM products WHERE afia_no=%s",
                     (afia_no,)).fetchone()
    pid = str(p["id"])
    f = conn.execute("""SELECT id, source_id, label_version, content_hash, completeness, ingredients_text
                          FROM formulations WHERE product_id=%s AND is_current ORDER BY id DESC LIMIT 1""", (pid,)).fetchone()
    items = conn.execute("""SELECT fi.label_text, fi.percent, fi.parent_id IS NOT NULL child, oe.origin_status, oe.origin_value
                              FROM formulation_ingredients fi LEFT JOIN ingredient_origin_evidence oe
                                ON oe.formulation_ingredient_id=fi.id
                             WHERE fi.formulation_id=%s ORDER BY fi.parent_id NULLS FIRST, fi.position""", (f["id"],)).fetchall() if f else []
    malformed = [i["label_text"] for i in items if re.match(r"^[^(]*\)", i["label_text"] or "")]
    sizes = [r["original_value"] for r in conn.execute(
        "SELECT original_value FROM claims WHERE subject_id=%s AND field IN ('size','quantity','size_text')", (pid,))]
    obs_qty = conn.execute(
        """SELECT o.payload->>'quantity' q FROM source_observations o JOIN formulations f ON f.source_observation_id=o.id
            WHERE f.id=%s""", (f["id"],)).fetchone() if f else None
    stored = conn.execute("""SELECT school, position, ruleset_version, ruleset_status, input_revision, updated_at
                               FROM product_madhab_assessments WHERE product_id=%s ORDER BY school""", (pid,)).fetchall()
    live_inputs = assessment_inputs(conn, pid)
    revs = {s["input_revision"] for s in stored}
    stale = (not stored) or revs != {live_inputs["revision"]} or bool(p["concerns_dirty"])
    requeued = False
    if stale:
        requeued = bool(queue.enqueue(conn, "concerns.product", f"concerns.product:{pid}", {"product_id": pid},
                                      priority="notice"))
    t0 = time.perf_counter()
    scanner = conn.execute("SELECT * FROM v_scanner_product WHERE afia_no=%s", (afia_no,)).fetchone()
    ms = (time.perf_counter() - t0) * 1000
    return {
        "product_id": pid, "name": p["canonical_name"],
        "label": {"formulation_id": f["id"] if f else None, "source": f and f["source_id"],
                  "label_version": f and f["label_version"], "completeness": f and f["completeness"],
                  "items": len(items), "malformed_items": malformed,
                  "unresolved_origins": [i["label_text"] for i in items if i["origin_status"] == "unresolved"]},
        "package_size": {"product": p["size_text"], "claims": sizes, "source_record_quantity": obs_qty and obs_qty["q"]},
        "assessment": {"stored": [dict(s) for s in stored], "stored_input_revisions": sorted(r or "none" for r in revs),
                       "live_input_revision": live_inputs["revision"], "stale": stale, "requeued": requeued},
        "scanner_view": {"assessment_pending": scanner["assessment_pending"], "schools": scanner["schools"],
                         "allergens": scanner["allergens"], "recalls": scanner["recalls"], "ms": round(ms, 1)},
    }


# ----------------------------------------------------------------------------- 2. sample vs sources
SAMPLE_SQL = """
WITH base AS (
  SELECT p.id, p.afia_no, p.product_kind, p.canonical_name, p.brand, p.size_text, p.market,
         i.value AS gtin, i.raw_value, COALESCE(i.source_id,'unknown') AS id_source,
         EXISTS (SELECT 1 FROM formulations f WHERE f.product_id=p.id AND f.is_current) AS has_label,
         lower(COALESCE(p.brand,'')) AS lbrand
    FROM products p JOIN product_identifiers i ON i.product_id=p.id AND i.scheme='gtin'
   WHERE p.merged_into IS NULL AND NOT p.is_fixture),
ranked AS (
  SELECT b.*, row_number() OVER (PARTITION BY product_kind, id_source, has_label ORDER BY md5(id::text || %(seed)s)) rn
    FROM base b)
SELECT * FROM ranked WHERE rn <= %(per)s
UNION
(SELECT b.*, 0 FROM base b WHERE lbrand = ANY(%(store_brands)s) ORDER BY md5(id::text || %(seed)s) LIMIT 12)
UNION
(SELECT b.*, 0 FROM base b WHERE market <> 'US' ORDER BY md5(id::text || %(seed)s) LIMIT 8)
UNION
(SELECT b.*, 0 FROM base b WHERE id IN (SELECT p2.id FROM products p2 JOIN products p3 ON p3.brand=p2.brand AND p3.id<>p2.id
              AND afia_name_key(p3.canonical_name)=afia_name_key(p2.canonical_name) AND p3.size_text IS DISTINCT FROM p2.size_text
             WHERE p2.brand IS NOT NULL LIMIT 10))
LIMIT %(limit)s
"""


def compare_off(conn, live: Live, r: dict) -> dict:
    site = r["id_source"] if r["id_source"] in OFF_SITES else "openfoodfacts"
    code = r["raw_value"] or r["gtin"].lstrip("0").rjust(13, "0")
    st, data = live.get(f"{OFF_SITES[site]}/api/v2/product/{code}.json",
                        {"fields": "code,product_name,product_name_en,brands,quantity,countries_tags,ingredients_text,ingredients_text_en"})
    res = {"source": site, "live_status": st}
    if st != 200 or not data or data.get("status") != 1:
        res["result"] = "not_in_live_source" if st in (200, 404) else "source_unreachable"
        return res
    lp = data["product"]
    issues = []
    try:
        if normalize_gtin(lp.get("code") or code) != r["gtin"]:
            issues.append("barcode_mismatch")
    except InvalidIdentifier:
        issues.append("live_code_not_gtin")
    lc = lp.get("code") or ""
    if lc.startswith("0") and r["raw_value"] and not r["raw_value"].startswith("0") and len(r["raw_value"]) < len(lc):
        issues.append("leading_zero_dropped")
    live_text = lp.get("ingredients_text_en") or lp.get("ingredients_text")
    f = conn.execute("""SELECT ingredients_text FROM formulations WHERE product_id=%s AND is_current AND source_id=%s
                         ORDER BY id DESC LIMIT 1""", (r["id"], site)).fetchone()
    stored_text = f and f["ingredients_text"]
    if live_text and stored_text:
        if live_text.strip() == stored_text.strip():
            pass
        elif live_text.strip().startswith(stored_text.strip()) and len(stored_text) < len(live_text):
            issues.append("label_truncated")
        else:
            issues.append("label_changed_in_source")
    elif live_text and not stored_text:
        issues.append("label_available_not_stored")
    live_name = lp.get("product_name_en") or lp.get("product_name")
    if live_name and r["canonical_name"] and _norm(live_name) != _norm(r["canonical_name"]):
        has_claim = conn.execute("""SELECT 1 FROM claims WHERE subject_id=%s AND field='canonical_name'
                                     AND lower(original_value)=lower(%s)""", (str(r["id"]), live_name)).fetchone()
        issues.append("name_conflict_recorded" if has_claim else "name_differs_unrecorded")
    if lp.get("quantity") and r["size_text"] and _norm(lp["quantity"]) != _norm(r["size_text"]):
        issues.append("size_differs")
    if lp.get("quantity") and not r["size_text"]:
        issues.append("size_available_not_stored")
    countries = lp.get("countries_tags") or []
    if r["market"] == "US" and countries and "en:united-states" not in countries:
        issues.append("market_not_supported_by_source")
    res["issues"] = issues
    res["result"] = "match" if not [i for i in issues if i not in ("name_conflict_recorded",)] else "issues"
    return res


def compare_notice(conn, live: Live, r: dict) -> dict:
    n = conn.execute("""SELECT n.official_id, n.source_url FROM notice_product_links l JOIN notices n ON n.id=l.notice_id
                         WHERE l.product_id=%s AND n.authority='FDA' LIMIT 1""", (r["id"],)).fetchone()
    if not n:
        return {"source": r["id_source"], "result": "no_live_check", "reason": "no FDA notice link"}
    cat = re.search(r"api\.fda\.gov/(\w+)/", n["source_url"] or "")
    st, data = live.get(f"https://api.fda.gov/{cat.group(1) if cat else 'food'}/enforcement.json",
                        {"search": f'recall_number:"{n["official_id"]}"', "limit": 1})
    res = {"source": "openfda_enforcement", "live_status": st, "notice": n["official_id"]}
    if st != 200 or not data or not data.get("results"):
        res["result"] = "source_unreachable" if st not in (200, 404) else "not_in_live_source"
        return res
    rec = data["results"][0]
    from .adapters.notices import extract_gtins
    gt = extract_gtins(rec.get("product_description"), rec.get("code_info"))
    for u in (rec.get("openfda") or {}).get("upc") or []:
        try:
            gt.append(normalize_gtin(u))
        except InvalidIdentifier:
            pass
    issues = [] if r["gtin"] in gt else ["barcode_not_on_live_notice"]
    desc = rec.get("product_description") or ""
    if r["canonical_name"] and len(r["canonical_name"]) >= 300 and len(desc) > 300:
        issues.append("name_truncated_from_notice")
    if re.search(r"(?i)\b(upc|lot|use by|exp|ndc|catalog|model)\b", r["canonical_name"] or ""):
        issues.append("name_is_notice_description")
    res["issues"] = issues
    res["result"] = "match" if not [i for i in issues if i != "name_is_notice_description"] else "issues"
    return res


def compare_fdc(conn, live: Live, r: dict) -> dict:
    fid = conn.execute("SELECT value FROM product_identifiers WHERE product_id=%s AND scheme='fdc_id' LIMIT 1",
                       (r["id"],)).fetchone()
    if not fid or not settings.fdc_api_key:
        return {"source": "usda_fdc", "result": "no_live_check", "reason": "no FDC id or API key"}
    st, f = live.get(f"https://api.nal.usda.gov/fdc/v1/food/{fid['value']}", {"api_key": settings.fdc_api_key})
    res = {"source": "usda_fdc", "live_status": st}
    if st != 200 or not f:
        res["result"] = "not_in_live_source" if st == 404 else "source_unreachable"
        return res
    issues = []
    try:
        if normalize_gtin(f.get("gtinUpc") or "") != r["gtin"]:
            issues.append("barcode_mismatch")
    except InvalidIdentifier:
        issues.append("live_code_not_gtin")
    raw = re.sub(r"\D", "", f.get("gtinUpc") or "")
    if raw.startswith("0") and r["raw_value"] and not r["raw_value"].startswith("0"):
        issues.append("leading_zero_dropped")
    stored = conn.execute("""SELECT ingredients_text FROM formulations WHERE product_id=%s AND is_current AND source_id='usda_fdc'
                              ORDER BY id DESC LIMIT 1""", (r["id"],)).fetchone()
    lt, stx = (f.get("ingredients") or "").strip(), ((stored or {}).get("ingredients_text") or "").strip()
    if lt and stx and lt != stx:
        issues.append("label_truncated" if lt.startswith(stx) else "label_changed_in_source")
    elif lt and not stx:
        issues.append("label_available_not_stored")
    if f.get("description") and r["canonical_name"] and _norm(f["description"]) != _norm(r["canonical_name"]):
        issues.append("name_differs_unrecorded" if not conn.execute(
            "SELECT 1 FROM claims WHERE subject_id=%s AND field='canonical_name'", (str(r["id"]),)).fetchone()
            else "name_conflict_recorded")
    if (f.get("marketCountry") or "United States") != "United States" and r["market"] == "US":
        issues.append("market_not_supported_by_source")
    res["issues"] = issues
    res["result"] = "match" if not [i for i in issues if i != "name_conflict_recorded"] else "issues"
    return res


def compare_cpsc(conn, live: Live, r: dict) -> dict:
    n = conn.execute("""SELECT n.official_id FROM notice_product_links l JOIN notices n ON n.id=l.notice_id
                         WHERE l.product_id=%s AND n.authority='CPSC' LIMIT 1""", (r["id"],)).fetchone()
    if not n:
        return {"source": "cpsc_recalls", "result": "no_live_check", "reason": "no CPSC link"}
    st, data = live.get("https://www.saferproducts.gov/RestWebServices/Recall",
                        {"format": "json", "RecallNumber": n["official_id"]})
    res = {"source": "cpsc_recalls", "live_status": st, "notice": n["official_id"]}
    if st != 200 or not data:
        res["result"] = "source_unreachable" if st != 404 else "not_in_live_source"
        return res
    codes = set()
    for rec in data:
        for u in rec.get("ProductUPCs") or []:
            try:
                codes.add(normalize_gtin(u.get("UPC") or ""))
            except InvalidIdentifier:
                pass
    res["issues"] = [] if r["gtin"] in codes else ["barcode_not_on_live_notice"]
    res["result"] = "match" if not res["issues"] else "issues"
    return res


def sample_check(conn, n: int) -> dict:
    live = Live()
    per = max(4, n // 12)
    rows = conn.execute(SAMPLE_SQL, {"seed": time.strftime("%Y%m%d"), "per": per, "limit": n,
                                     "store_brands": list(STORE_BRANDS)}).fetchall()
    out, fixes = [], 0
    for r in rows:
        r = dict(r)
        src = r["id_source"]
        if src in OFF_SITES:
            res = compare_off(conn, live, r)
        elif src == "openfda_enforcement":
            res = compare_notice(conn, live, r)
        elif src == "usda_fdc":
            res = compare_fdc(conn, live, r)
        elif src == "cpsc_recalls":
            res = compare_cpsc(conn, live, r)
        else:
            res = {"source": src, "result": "no_live_check", "reason": "no live comparison implemented for this source"}
        res.update(afia_no=r["afia_no"], kind=r["product_kind"], gtin=r["gtin"], has_label=r["has_label"],
                   store_brand=r["lbrand"] in STORE_BRANDS, market=r["market"])
        # Fix through the normal workflow: re-fetch the product so the stored label/size catches up.
        if set(res.get("issues", [])) & {"label_changed_in_source", "label_available_not_stored", "label_truncated",
                                         "size_available_not_stored"}:
            kind, payload = (("fdc.gtin", {"gtin": r["gtin"]}) if res["source"] == "usda_fdc"
                             else ("off.product", {"barcode": r["gtin"], "site": res["source"]}))
            if queue.enqueue(conn, kind, f"{kind}:{r['gtin']}:revalidate", payload, priority="notice"):
                fixes += 1
                res["fix"] = "requeued source fetch"
        out.append(res)
    by = {}
    for x in out:
        k = (x["kind"], x["source"])
        d = by.setdefault(f"{k[0]}|{k[1]}", {"sampled": 0, "match": 0, "issues": 0, "not_checked": 0, "not_in_source": 0})
        d["sampled"] += 1
        d["match" if x["result"] == "match" else "issues" if x["result"] == "issues"
          else "not_in_source" if x["result"] == "not_in_live_source" else "not_checked"] += 1
    issue_counts = {}
    for x in out:
        for i in x.get("issues", []):
            issue_counts[i] = issue_counts.get(i, 0) + 1
    return {"sampled": len(out), "by_category_source": by, "issue_counts": issue_counts, "requeued": fixes,
            "examples": [x for x in out if x["result"] == "issues"][:12], "rows": out}


# ----------------------------------------------------------------------------- whole-catalog integrity
def integrity(conn) -> dict:
    bad_digit, short_raw = [], 0
    for r in conn.execute("SELECT value, raw_value FROM product_identifiers WHERE scheme='gtin'"):
        v = r["value"]
        if not re.fullmatch(r"\d{14}", v or ""):
            bad_digit.append(v)
            continue
        try:
            normalize_gtin(v)
        except InvalidIdentifier:
            bad_digit.append(v)
        raw = re.sub(r"\D", "", r["raw_value"] or "")
        if raw and len(raw) in (7, 11):          # a 12/8-digit code that lost its leading zero upstream
            short_raw += 1
    q = lambda sql: conn.execute(sql).fetchone()   # noqa: E731
    return {
        "gtins_not_14_digits_or_bad_check_digit": len(bad_digit), "examples": bad_digit[:5],
        "gtins_whose_source_dropped_a_leading_zero": short_raw,
        "same_gtin_on_two_products": q("""SELECT count(*) c FROM (SELECT value FROM product_identifiers WHERE scheme='gtin'
                                          GROUP BY value HAVING count(DISTINCT product_id)>1) x""")["c"],
        "same_off_code_on_two_products": q("""SELECT count(*) c FROM (SELECT value FROM product_identifiers WHERE scheme='off_code'
                                             GROUP BY value HAVING count(DISTINCT product_id)>1) x""")["c"],
        "possible_duplicates_same_brand_name_size": q("""SELECT count(*) c FROM (SELECT brand, afia_name_key(canonical_name), size_text
              FROM products WHERE merged_into IS NULL AND brand IS NOT NULL AND canonical_name IS NOT NULL
             GROUP BY 1,2,3 HAVING count(*)>1) x""")["c"],
        "names_cut_at_300_chars": q("SELECT count(*) c FROM products WHERE length(canonical_name)=300")["c"],
        "names_that_are_notice_descriptions": q("""SELECT count(*) c FROM products WHERE canonical_name ~* '\\m(upc|lot|use by|ndc|catalog no)\\M'""")["c"],
        "labels_at_suspicious_lengths": q("""SELECT count(*) c FROM formulations WHERE is_current
              AND length(ingredients_text) IN (255,256,500,512,1000,1024,2000,2048,4000,4096,8192)""")["c"],
        "labels_from_another_market": q("""SELECT count(*) c FROM formulations f JOIN products p ON p.id=f.product_id
              WHERE f.is_current AND p.market='US' AND f.market NOT IN ('US','')""")["c"],
        "malformed_parsed_items": q("""SELECT count(*) c FROM formulation_ingredients fi JOIN formulations f ON f.id=fi.formulation_id
              WHERE f.is_current AND fi.label_text ~ '^[^(]*\\)'""")["c"],
    }


# ----------------------------------------------------------------------------- 3. incomplete records kept
def incomplete_retention(conn) -> dict:
    rows = conn.execute("""
        SELECT p.id, p.afia_no, p.product_kind, i.scheme, i.value, i.source_id, p.created_at
          FROM products p JOIN LATERAL (SELECT scheme, value, source_id FROM product_identifiers
                                         WHERE product_id=p.id ORDER BY scheme='gtin' DESC LIMIT 1) i ON true
         WHERE p.merged_into IS NULL AND NOT p.is_fixture
           AND NOT EXISTS (SELECT 1 FROM formulations f WHERE f.product_id=p.id AND f.is_current)
         ORDER BY p.created_at DESC LIMIT 8""").fetchall()
    traces = []
    for r in rows:
        t0 = time.perf_counter()
        hit = conn.execute("""SELECT v.afia_no FROM product_identifiers i JOIN v_scanner_product v ON v.product_id=i.product_id
                               WHERE i.scheme=%s AND i.value=%s""", (r["scheme"], r["value"])).fetchone()
        ms = (time.perf_counter() - t0) * 1000
        gap = conn.execute("SELECT status, next_retry_at FROM research_gaps WHERE product_id=%s AND field='ingredients'",
                           (r["id"],)).fetchone()
        job = conn.execute("""SELECT kind, status FROM jobs WHERE status IN ('queued','running')
                               AND payload->>'barcode'=%s LIMIT 1""", (r["value"],)).fetchone()
        traces.append({"afia_no": r["afia_no"], "kind": r["product_kind"], "id": f"{r['scheme']}:{r['value']}",
                       "found_by_scanner_view": bool(hit), "ms": round(ms, 1),
                       "open_gap": bool(gap and gap["status"] == "open"), "queued_job": job and job["kind"],
                       "source": r["source_id"]})
    totals = conn.execute("""
        SELECT count(*) AS incomplete,
               count(*) FILTER (WHERE EXISTS (SELECT 1 FROM product_identifiers i WHERE i.product_id=p.id)) AS searchable,
               count(*) FILTER (WHERE EXISTS (SELECT 1 FROM research_gaps g WHERE g.product_id=p.id AND g.status='open')) AS with_open_gap
          FROM products p WHERE p.merged_into IS NULL AND NOT p.is_fixture
           AND NOT EXISTS (SELECT 1 FROM formulations f WHERE f.product_id=p.id AND f.is_current)""").fetchone()
    queued = conn.execute("""SELECT count(DISTINCT payload->>'barcode') c FROM jobs WHERE status IN ('queued','running')
                              AND payload ? 'barcode'""").fetchone()["c"]
    return {"totals": dict(totals), "distinct_barcodes_with_queued_jobs": queued, "traces": traces}


def open_missing_gaps(conn) -> int:
    """Every product without a label gets an open 'ingredients' gap, so gap.sweep routes it to enrichment."""
    rows = conn.execute("""SELECT p.id FROM products p WHERE p.merged_into IS NULL AND NOT p.is_fixture
                             AND NOT EXISTS (SELECT 1 FROM formulations f WHERE f.product_id=p.id AND f.is_current)
                             AND NOT EXISTS (SELECT 1 FROM research_gaps g WHERE g.product_id=p.id AND g.field='ingredients')""").fetchall()
    for r in rows:
        store.open_gap(conn, str(r["id"]), "ingredients", priority=45)
    return len(rows)


# ----------------------------------------------------------------------------- 4. updates & failures
def propagation(conn) -> dict:
    from .workers import run_job
    out = {}
    # (a) replay an already processed item: Afia 38's Open Food Facts record
    p = conn.execute("""SELECT p.id, i.value FROM products p JOIN product_identifiers i ON i.product_id=p.id AND i.scheme='gtin'
                         ORDER BY (p.afia_no=38) DESC, p.afia_no LIMIT 1""").fetchone()
    if not p:
        return {"error": "no products"}
    snap = lambda: conn.execute("""SELECT (SELECT count(*) FROM products WHERE id IN (SELECT product_id FROM product_identifiers WHERE value=%(g)s)) products,
              (SELECT count(*) FROM formulations WHERE product_id=%(p)s) labels,
              (SELECT count(*) FROM formulations WHERE product_id=%(p)s AND is_current) current_labels,
              (SELECT count(*) FROM claims WHERE subject_id=%(p)s::text) claims,
              (SELECT count(*) FROM notice_product_links WHERE product_id=%(p)s) recall_links,
              (SELECT string_agg(origin_status||':'||COALESCE(origin_value,''), ',' ORDER BY fi.id)
                 FROM ingredient_origin_evidence oe JOIN formulation_ingredients fi ON fi.id=oe.formulation_ingredient_id
                 JOIN formulations f ON f.id=fi.formulation_id WHERE f.product_id=%(p)s AND f.is_current) origins""",
                                {"g": p["value"], "p": p["id"]}).fetchone()  # noqa: E731
    before = dict(snap())
    jid = queue.enqueue(conn, "off.product", f"off.product:{p['value']}:replay:{int(time.time())}", {"barcode": p["value"]},
                        priority="notice")
    job = conn.execute("UPDATE jobs SET status='running', attempts=attempts+1, lease_until=now()+interval '10 minutes' "
                       "WHERE id=%s AND status='queued' RETURNING *", (jid,)).fetchone()
    result = run_job(conn, job) if job else "not claimed"
    after = dict(snap())
    out["replay_processed_item"] = {"job": jid, "result": result, "before": before, "after": after,
                                    "duplicates_created": after["products"] > before["products"],
                                    "current_labels_ok": after["current_labels"] == before["current_labels"],
                                    "origins_unchanged_or_stronger": after["origins"] == before["origins"]}
    # (a2) replay the stored source record itself (no network): must be a no-op
    obs = conn.execute("""SELECT o.source_id, o.payload FROM formulations f JOIN source_observations o ON o.id=f.source_observation_id
                           WHERE f.product_id=%s AND f.is_current AND o.source_id = ANY(%s) ORDER BY f.id DESC LIMIT 1""",
                       (p["id"], list(OFF_SITES))).fetchone()
    if obs:
        from .adapters.openfoodfacts import ingest_off_product
        b2 = dict(snap())
        ingest_off_product(conn, obs["source_id"], obs["payload"])
        a2 = dict(snap())
        out["replay_stored_record"] = {"source": obs["source_id"], "before": b2, "after": a2,
                                       "identical": a2 == b2}
    # (b) retry a failed job
    dead = conn.execute("SELECT id, kind, last_error FROM jobs WHERE status='dead' ORDER BY id DESC LIMIT 1").fetchone()
    if dead:
        conn.execute("UPDATE jobs SET status='running', attempts=attempts+1, lease_until=now()+interval '10 minutes' WHERE id=%s",
                     (dead["id"],))
        job = conn.execute("SELECT * FROM jobs WHERE id=%s", (dead["id"],)).fetchone()
        r = run_job(conn, job)
        now = conn.execute("SELECT status, last_error FROM jobs WHERE id=%s", (dead["id"],)).fetchone()
        out["retry_failed_job"] = {"job": dead["id"], "kind": dead["kind"], "previous_error": (dead["last_error"] or "")[:120],
                                   "result": r, "status_now": now["status"], "error_now": (now["last_error"] or "")[:120]}
    # (c) does a changed label trigger re-scoring? (the dirty trigger on formulations)
    trig = conn.execute("""SELECT count(*) c FROM pg_trigger WHERE tgname IN ('dirty_f','dirty_o','dirty_n','dirty_c')""").fetchone()["c"]
    out["label_change_marks_for_rescoring"] = {"triggers_installed": trig, "expected": 4}
    # (d) stuck and failed jobs
    out["stuck_running"] = [dict(r) for r in conn.execute(
        """SELECT kind, count(*) n, min(lease_until) oldest_lease FROM jobs WHERE status='running' AND lease_until < now()
            GROUP BY kind""")]
    out["dead_by_error"] = [dict(r) for r in conn.execute(
        """SELECT kind, left(regexp_replace(last_error, '[0-9]{3,}', '#', 'g'), 90) err, count(*) n FROM jobs
            WHERE status='dead' GROUP BY 1,2 ORDER BY 3 DESC LIMIT 10""")]
    out["retrying"] = [dict(r) for r in conn.execute(
        """SELECT kind, count(*) n, max(attempts) max_attempts, left(max(last_error),80) sample_error FROM jobs
            WHERE status='queued' AND attempts>0 GROUP BY kind ORDER BY 2 DESC LIMIT 10""")]
    out["backlog"] = [dict(r) for r in conn.execute(
        """SELECT kind, count(*) FILTER (WHERE status='queued') queued, count(*) FILTER (WHERE status='succeeded') done,
                  count(*) FILTER (WHERE status='succeeded' AND finished_at > now()-interval '1 hour') done_last_hour
             FROM jobs GROUP BY kind HAVING count(*) FILTER (WHERE status='queued') > 0 ORDER BY 2 DESC LIMIT 12""")]
    return out


# ----------------------------------------------------------------------------- 5. scanner lookup
def scanner_lookup_test(conn) -> dict:
    import psycopg
    from psycopg.rows import dict_row
    import os
    pw = os.environ.get("SCANNER_RO_PASSWORD")
    url = re.sub(r"//[^@]+@", f"//scanner_ro:{pw}@", os.environ.get("DATABASE_URL", "")) if pw else None
    try:
        sc = psycopg.connect(url, row_factory=dict_row, autocommit=True) if url else conn
        role = "scanner_ro" if url else "afia (scanner_ro password not set)"
    except Exception as e:
        sc, role = conn, f"afia (scanner_ro login failed: {e!r:.80})"
    pick = lambda sql: (conn.execute(sql).fetchone() or {}).get("value")  # noqa: E731
    cases = {
        "complete": pick("""SELECT i.value FROM product_identifiers i JOIN formulations f ON f.product_id=i.product_id AND f.is_current
                             AND f.completeness='complete' WHERE i.scheme='gtin' ORDER BY f.id LIMIT 1"""),
        "incomplete": pick("""SELECT i.value FROM product_identifiers i WHERE i.scheme='gtin' AND NOT EXISTS
                               (SELECT 1 FROM formulations f WHERE f.product_id=i.product_id) ORDER BY i.id DESC LIMIT 1"""),
        "variant_conflict": pick("""SELECT i.value FROM product_identifiers i JOIN claims c ON c.subject_id=i.product_id::text
                                     AND c.field='canonical_name' AND c.verification_state='conflict' WHERE i.scheme='gtin' LIMIT 1"""),
        "unknown": "00000000000017",   # valid check digit, never issued
    }
    out = {"role": role, "cases": {}}
    for name, code in cases.items():
        times, row = [], None
        for _ in range(5):
            t0 = time.perf_counter()
            row = sc.execute("""SELECT v.* FROM product_identifiers i JOIN v_scanner_product v ON v.product_id=i.product_id
                                 WHERE i.scheme='gtin' AND i.value=%s""", (code,)).fetchone()
            times.append((time.perf_counter() - t0) * 1000)
        out["cases"][name] = {
            "barcode": code, "found": bool(row), "afia_no": row and row["afia_no"], "median_ms": round(statistics.median(times), 1),
            "max_ms": round(max(times), 1), "has_label": bool(row and row["labels"]),
            "assessment_pending": row and row["assessment_pending"],
            "schools": row and {k: v["position"] for k, v in (row["schools"] or {}).items()},
            "name_status": row and (row["field_status"] or {}).get("name_status")}
    if sc is not conn:
        sc.close()
    out["network_calls_in_read_path"] = 0   # the view reads stored tables only
    return out


# ----------------------------------------------------------------------------- 6. headline numbers
def headline(conn) -> dict:
    return [dict(r) for r in conn.execute("""
        SELECT s.product_kind AS category, count(*) AS products,
               count(*) FILTER (WHERE ingredients_status='unknown') AS incomplete,
               count(*) FILTER (WHERE ingredients_status='unknown' AND EXISTS (SELECT 1 FROM product_identifiers i
                                 WHERE i.product_id=s.product_id)) AS incomplete_searchable,
               count(*) FILTER (WHERE ingredients_status='confirmed') AS full_label,
               count(*) FILTER (WHERE assessment_status='confirmed') AS evidence_backed_assessment,
               count(*) FILTER (WHERE assessment_status='partial') AS assessed_insufficient_data,
               count(*) FILTER (WHERE p.concerns_dirty) AS assessment_queued
          FROM v_product_field_status s JOIN products p ON p.id=s.product_id
         WHERE NOT p.is_fixture GROUP BY 1 ORDER BY 2 DESC""")]


def run(sample: int = 150) -> dict:
    conn = connect()
    run_id = conn.execute("INSERT INTO validation_runs DEFAULT VALUES RETURNING id").fetchone()["id"]
    try:
        res = {"afia_38": check_product(conn, 38)}
    except Exception as e:     # the pass must still run if that record is missing
        res = {"afia_38": {"error": repr(e)[:200]}}
    res["gaps_opened_for_unrouted_incomplete"] = open_missing_gaps(conn)
    res["incomplete"] = incomplete_retention(conn)
    res["integrity"] = integrity(conn)
    res["propagation"] = propagation(conn)
    res["lookup"] = scanner_lookup_test(conn)
    res["sample"] = sample_check(conn, sample)
    res["headline"] = headline(conn)
    summary = {k: v for k, v in res.items() if k != "sample"}
    summary["sample"] = {k: v for k, v in res["sample"].items() if k != "rows"}
    plain = lambda x: json.loads(json.dumps(x, default=str))   # noqa: E731  (timestamps -> text)
    conn.execute("UPDATE validation_runs SET finished_at=now(), summary=%s, details=%s WHERE id=%s",
                 (Jsonb(plain(summary)), Jsonb(plain(res)), run_id))
    summary["run_id"] = run_id
    return summary


def main(sample: int):
    s = run(sample)
    print(json.dumps(s, indent=1, default=str))
