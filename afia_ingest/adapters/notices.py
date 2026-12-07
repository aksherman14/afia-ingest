"""Official recalls, alerts and withdrawals: FDA (openFDA), USDA FSIS, CPSC.

Linking rule: a notice is attached to a product only by an exact identifier
(GTIN or NDC) that the notice itself publishes. Lot / expiry limits travel with
the link. Anything else becomes a review item, never a link.
"""
from __future__ import annotations

import datetime as dt
import re

from .. import store
from ..identifiers import InvalidIdentifier, normalize_gtin, normalize_ndc, ndc_product_of
from ..registry import Ctx, handler

# ------------------------------------------------------------------ text extraction
_UPC_CANDIDATE = re.compile(r"(?<!\d)(\d[\d\s-]{6,20}\d)(?!\d)")
_UPC_CONTEXT = re.compile(r"(?i)\b(upc|gtin|ean|barcode|item\s*code)\b")
_LOT = re.compile(r"(?i)\b(?:lot|batch)\s*(?:#|no\.?|numbers?|codes?|code)?\s*[:#]?\s*((?:[A-Z0-9][A-Z0-9\-/]{2,}(?:\s*(?:,|;|and|&)\s*)?)+)")
_EXPIRY = re.compile(r"(?i)\b(?:best\s*by|best\s*before|use[\s-]*by|exp(?:iration|iry)?\.?(?:\s*date)?|sell[\s-]*by|bb)\b[^.;]*")


def extract_gtins(*texts: str | None) -> list[str]:
    out = []
    for t in texts:
        if not t:
            continue
        for m in _UPC_CANDIDATE.finditer(t):
            digits = re.sub(r"\D", "", m.group(1))
            if len(digits) not in (8, 12, 13, 14):
                continue
            window = t[max(0, m.start() - 40):m.start()]
            # Require a UPC/GTIN label nearby, or a full 12-14 digit run.
            if not _UPC_CONTEXT.search(window) and len(digits) < 12:
                continue
            try:
                g = normalize_gtin(digits)
            except InvalidIdentifier:
                continue
            if g not in out:
                out.append(g)
    return out


_CODE_TOKEN = re.compile(r"(?<![A-Za-z0-9\-])(?=[A-Z0-9\-]*[A-Z])(?=[A-Z0-9\-]*\d)[A-Z0-9][A-Z0-9\-]{3,14}(?![A-Za-z0-9\-])")
_NOT_LOT_CONTEXT = re.compile(r"(?i)\b(model|udi|serial|catalog|cat\.?\s*no|ref|part\s*(no|number)|sku|item\s*(no|number))\b")
_UNIT = re.compile(r"(?i)^\d+(?:\.\d+)?(OZ|LB|LBS|G|KG|ML|L|CT|PK|FL|MG|MCG)$")


def extract_lots(text: str | None) -> list[str]:
    if not text:
        return []
    lots: list[str] = []
    for m in _LOT.finditer(text):
        for tok in re.split(r"\s*(?:,|;|\band\b|&)\s*", m.group(1)):
            tok = tok.strip(" .")
            if len(tok) >= 3 and re.search(r"\d", tok) and tok.upper() not in ("UPC",):
                if tok not in lots:
                    lots.append(tok)
    if lots or _NOT_LOT_CONTEXT.search(text):
        return lots
    # Code lists without a "lot" label, e.g. FDA code_info "ZL3FHG (12.6 oz cans) ZL3FMH (12.6 oz cans)".
    # Only taken when at least two letter+digit codes are present and none looks like a size or barcode.
    cands = [t for t in _CODE_TOKEN.findall(text) if not _UNIT.match(t)]
    return list(dict.fromkeys(cands)) if len(set(cands)) >= 2 else []


_NAME_STOP = re.compile(r"(?i)[,;]?\s*\b(upc|gtin|ean|lot|lots|batch|use[\s-]*by|best[\s-]*by|exp(?:iration)?|ndc|"
                        r"catalog|cat\.?\s*no|model|ref|sku|item\s*(?:no|number|#)|serial|udi|product\s*code|code)\b")


def notice_display_name(desc: str | None, limit: int = 160) -> str | None:
    """A product name from a recall description: the text before identifiers and codes, cut at a word
    boundary. The full description stays on the product as the 'created_from_notice' claim."""
    if not desc:
        return None
    t = re.sub(r"\s+", " ", desc).strip()
    m = _NAME_STOP.search(t)
    if m and m.start() >= 12:
        t = t[:m.start()]
    t = t.strip(" ,;:-.")
    if len(t) > limit:
        t = t[:limit].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"
    return t or None


def lot_scope(lots: list[str], lot_text: str | None) -> str:
    """listed_lots: the notice names its codes. all_lots: it says so explicitly. Otherwise unknown,
    because a notice without parsed codes may still be limited to some packages."""
    if lots:
        return "listed_lots"
    if lot_text and re.search(r"(?i)\ball (lots|codes|product|expiration|best[- ]by|sizes)\b", lot_text):
        return "all_lots"
    return "unknown"


def extract_expiry(text: str | None) -> str | None:
    if not text:
        return None
    hits = [m.group(0).strip() for m in _EXPIRY.finditer(text)]
    return "; ".join(hits) if hits else None


def _date(s) -> dt.datetime | None:
    if not s:
        return None
    s = str(s).strip()
    for fmt in ("%Y%m%d", "%Y-%m-%d", "%m/%d/%Y", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%SZ",
                "%a, %m/%d/%Y - %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return dt.datetime.strptime(s, fmt).replace(tzinfo=dt.timezone.utc)
        except ValueError:
            continue
    m = re.match(r"(\d{4}-\d{2}-\d{2})", s)
    if m:
        return dt.datetime.fromisoformat(m.group(1)).replace(tzinfo=dt.timezone.utc)
    return None


# ------------------------------------------------------------------ persistence
def upsert_notice(conn, *, notice_type, authority, official_id, source_id, source_url, observation_id,
                  classification=None, status=None, is_open=None, reason=None, consumer_instructions=None,
                  affected_companies=None, published_at=None, source_updated_at=None, closed_at=None,
                  jurisdiction="US", is_fixture=False) -> tuple[int, bool]:
    row = conn.execute(
        """INSERT INTO notices (notice_type, authority, official_id, source_id, source_url, jurisdiction,
                                classification, status, is_open, reason, consumer_instructions,
                                affected_companies, published_at, source_updated_at, closed_at,
                                current_observation_id, is_fixture)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (authority, official_id) DO UPDATE SET
             notice_type = EXCLUDED.notice_type,
             classification = EXCLUDED.classification, status = EXCLUDED.status, is_open = EXCLUDED.is_open,
             reason = EXCLUDED.reason, consumer_instructions = COALESCE(EXCLUDED.consumer_instructions, notices.consumer_instructions),
             affected_companies = EXCLUDED.affected_companies,
             published_at = COALESCE(notices.published_at, EXCLUDED.published_at),
             source_updated_at = EXCLUDED.source_updated_at, closed_at = EXCLUDED.closed_at,
             current_observation_id = EXCLUDED.current_observation_id, status_checked_at = now(),
             updated_at = CASE WHEN notices.status IS DISTINCT FROM EXCLUDED.status THEN now() ELSE notices.updated_at END
           RETURNING id, (xmax = 0) AS inserted""",
        (notice_type, authority, official_id, source_id, source_url, jurisdiction, classification, status,
         is_open, reason, consumer_instructions, affected_companies, published_at, source_updated_at,
         closed_at, observation_id, is_fixture)).fetchone()
    return row["id"], row["inserted"]


def upsert_affected_item(conn, notice_id: int, idx: int, *, description=None, brand=None, gtins=(),
                         ndcs=(), sizes=(), lots=(), lot_text=None, expiry_text=None,
                         distribution_area=None) -> int:
    return conn.execute(
        """INSERT INTO notice_affected_items (notice_id, item_index, product_description, brand, gtins, ndcs,
                                              sizes, lots, lot_text, expiry_text, distribution_area)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (notice_id, item_index) DO UPDATE SET
             product_description=EXCLUDED.product_description, brand=EXCLUDED.brand, gtins=EXCLUDED.gtins,
             ndcs=EXCLUDED.ndcs, sizes=EXCLUDED.sizes, lots=EXCLUDED.lots, lot_text=EXCLUDED.lot_text,
             expiry_text=EXCLUDED.expiry_text, distribution_area=EXCLUDED.distribution_area
           RETURNING id""",
        (notice_id, idx, description, brand, list(gtins), list(ndcs), list(sizes), list(lots), lot_text,
         expiry_text, distribution_area)).fetchone()["id"]


def link_item(conn, notice_id: int, item: dict, *, create_kind: str | None, source_id: str,
              is_fixture: bool = False) -> int:
    """Link an affected item to products by exact identifiers. Returns links made."""
    links = 0
    lot_limited = bool(item["lots"]) or bool(item["lot_text"] and re.search(r"(?i)\b(lot|batch)\b", item["lot_text"]))
    lots_parsed = bool(item["lots"])
    ids: list[tuple[str, str, str]] = [("gtin", g, "exact_gtin") for g in item["gtins"]]
    for n in item["ndcs"]:
        scheme = "ndc_package" if n.count("-") == 2 else "ndc_product"
        ids.append((scheme, n, f"exact_{scheme}"))
    for scheme, value, basis in ids:
        pid = store.find_product(conn, scheme, value, "")
        if pid is None and scheme == "ndc_product":
            # A product-level NDC covers all its packages.
            rows = conn.execute("SELECT DISTINCT product_id FROM product_identifiers WHERE scheme='ndc_package' AND value LIKE %s",
                                (value + "-%",)).fetchall()
            pids = [str(r["product_id"]) for r in rows]
        else:
            pids = [pid] if pid else []
        if not pids and create_kind and scheme == "gtin":
            # Notice names an exact GTIN we have not seen: create the product so it can be enriched.
            pid, _ = store.get_or_create_product(conn, "gtin", value, kind=create_kind, fields={
                "canonical_name": notice_display_name(item.get("product_description")),
                "brand": item.get("brand")}, source_id=source_id, is_fixture=is_fixture)
            store.add_claim(conn, "product", pid, "created_from_notice", item.get("product_description"),
                            source_id=source_id, scope={"notice_id": notice_id})
            from .. import queue as q
            q.enqueue(conn, "off.product", f"off.product:{value}", {"barcode": value}, priority="gap")
            pids = [pid]
        for p in pids:
            state = "verified" if (not lot_limited or lots_parsed) else "needs_review"
            conn.execute(
                """INSERT INTO notice_product_links (notice_id, affected_item_id, product_id, match_basis,
                                                     lot_constraints, expiry_text, verification_state, match_level, lot_scope)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,'confirmed_product',%s)
                   ON CONFLICT (notice_id, affected_item_id, product_id) DO UPDATE SET
                     lot_constraints=EXCLUDED.lot_constraints, expiry_text=EXCLUDED.expiry_text,
                     verification_state=EXCLUDED.verification_state, lot_scope=EXCLUDED.lot_scope""",
                (notice_id, item["id"], p, basis, item["lots"], item["expiry_text"], state,
                 lot_scope(item["lots"], item.get("lot_text"))))
            if state == "needs_review":
                store.review(conn, "notice_lot_scope", f"{notice_id}:{item['id']}:{p}",
                             "Notice is lot-limited but lots could not be parsed exactly",
                             {"lot_text": item["lot_text"]})
            links += 1
    if not ids:
        store.review(conn, "notice_match", f"{notice_id}:{item['id']}",
                     "Notice item has no exact GTIN/NDC; candidate matching needs review",
                     {"description": item.get("product_description"), "brand": item.get("brand"),
                      "lot_text": item.get("lot_text")})
    return links


def relink_identifier(conn, scheme: str, value: str) -> int:
    """When a product gains an identifier, attach any existing notices naming it."""
    col = "gtins" if scheme == "gtin" else "ndcs"
    items = conn.execute(f"SELECT * FROM notice_affected_items WHERE %s = ANY({col})", (value,)).fetchall()
    n = 0
    for it in items:
        n += link_item(conn, it["notice_id"], dict(it), create_kind=None, source_id="openfda_enforcement")
    return n


def _items_and_links(conn, notice_id, items: list[dict], *, create_kind, source_id, is_fixture):
    for idx, it in enumerate(items):
        item_id = upsert_affected_item(conn, notice_id, idx, **{k: v for k, v in it.items()})
        row = conn.execute("SELECT * FROM notice_affected_items WHERE id=%s", (item_id,)).fetchone()
        link_item(conn, notice_id, dict(row), create_kind=create_kind, source_id=source_id, is_fixture=is_fixture)


# ------------------------------------------------------------------ openFDA
FDA_KIND = {"food": "food", "drug": "otc_drug", "device": "consumer_good"}


def ingest_fda_enforcement(conn, rec: dict, category: str, *, is_fixture=False) -> int:
    with conn.transaction():
        url = (f"https://api.fda.gov/{category}/enforcement.json?search=recall_number:%22{rec['recall_number']}%22")
        obs = store.observe(conn, "openfda_enforcement", rec["recall_number"], rec, url=url,
                            published_at=_date(rec.get("report_date")), is_fixture=is_fixture)
        status = rec.get("status")
        nid, _ = upsert_notice(
            conn, notice_type="recall", authority="FDA", official_id=rec["recall_number"],
            source_id="openfda_enforcement", source_url=url, observation_id=obs,
            classification=rec.get("classification"), status=status,
            is_open=None if status is None else status == "Ongoing",
            reason=rec.get("reason_for_recall"), consumer_instructions=None,
            affected_companies=[rec["recalling_firm"]] if rec.get("recalling_firm") else [],
            published_at=_date(rec.get("report_date")),
            source_updated_at=_date(rec.get("report_date")),
            closed_at=_date(rec.get("termination_date")), is_fixture=is_fixture)
        store.add_claim(conn, "notice", nid, "recall_initiation_date", rec.get("recall_initiation_date"),
                        source_id="openfda_enforcement", observation_id=obs, source_url=url,
                        verification_state="verified")
        desc, code = rec.get("product_description"), rec.get("code_info")
        of = rec.get("openfda") or {}
        gtins = extract_gtins(desc, code)
        for u in of.get("upc") or []:
            try:
                g = normalize_gtin(u)
                if g not in gtins:
                    gtins.append(g)
            except InvalidIdentifier:
                pass
        ndcs = []
        for n in of.get("package_ndc") or []:
            try:
                ndcs.append(normalize_ndc(n)[1])
            except InvalidIdentifier:
                pass
        if not ndcs:
            for n in of.get("product_ndc") or []:
                try:
                    ndcs.append(normalize_ndc(n)[1])
                except InvalidIdentifier:
                    pass
        lots = extract_lots(code)
        item = dict(description=desc, brand=None, gtins=gtins, ndcs=ndcs,
                    sizes=[rec["product_quantity"]] if rec.get("product_quantity") else [],
                    lots=lots, lot_text=code, expiry_text=extract_expiry(code),
                    distribution_area=rec.get("distribution_pattern"))
        _items_and_links(conn, nid, [item], create_kind=FDA_KIND.get(category, "unknown"),
                         source_id="openfda_enforcement", is_fixture=is_fixture)
        return nid


@handler("fda.enforcement")
def h_fda_enforcement(ctx: Ctx):
    cat = ctx.payload.get("category", "food")
    scope = f"enforcement:{cat}"
    cursor = store.get_cursor(ctx.conn, "openfda_enforcement", scope)
    since = cursor.get("report_date", ctx.payload.get("since", "20240101"))
    skip = ctx.checkpoint.get("skip", 0)
    today = dt.date.today().strftime("%Y%m%d")
    newest, n = since, 0
    try:
        while True:
            params = {"search": f"report_date:[{since} TO {today}]", "sort": "report_date:asc",
                      "limit": 100, "skip": skip}
            from ..config import settings
            if settings.openfda_api_key:
                params["api_key"] = settings.openfda_api_key
            try:
                data = ctx.get_json("openfda_enforcement", f"https://api.fda.gov/{cat}/enforcement.json", params)
            except Exception as e:
                if type(e).__name__ == "NotFound":   # openFDA returns 404 for "no matches"
                    break
                raise
            results = data.get("results", [])
            for rec in results:
                ingest_fda_enforcement(ctx.conn, rec, cat, is_fixture=ctx.is_fixture)
                newest = max(newest, rec.get("report_date") or newest)
                n += 1
            skip += len(results)
            ctx.heartbeat({"skip": skip})
            total = (data.get("meta") or {}).get("results", {}).get("total", 0)
            if not results or skip >= total or skip >= 25000:
                break
        # Re-read the newest day next time (records for a day may arrive late); upserts are idempotent.
        store.mark_fetch(ctx.conn, "openfda_enforcement", scope, ok=True, cursor={"report_date": newest}, items=n)
    except Exception as e:
        store.mark_fetch(ctx.conn, "openfda_enforcement", scope, ok=False, error=repr(e)[:500])
        raise
    ctx.stats["notices"] = n


# ------------------------------------------------------------------ USDA FSIS
def _strip_html(s: str | None) -> str | None:
    if not s:
        return s
    s = re.sub(r"(?i)<br\s*/?>|</p>|</li>", "\n", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"&nbsp;", " ", s).replace("&amp;", "&")
    return re.sub(r"[ \t]+", " ", s).strip()


def ingest_fsis(conn, rec: dict, *, is_fixture=False) -> int | None:
    rid = rec.get("field_recall_number") or rec.get("field_title")
    if not rid:
        return None
    if rec.get("langcode") and rec["langcode"] != "en":
        return None   # Spanish duplicates of the same notice
    with conn.transaction():
        url = rec.get("field_recall_url") or "https://www.fsis.usda.gov/recalls"
        obs = store.observe(conn, "fsis_recalls", rid, rec, url=url,
                            published_at=_date(rec.get("field_recall_date")), is_fixture=is_fixture)
        rtype = (rec.get("field_recall_type") or "").lower()
        ntype = "public_health_alert" if "public health alert" in rtype else "recall"
        is_open = None
        if "closed" in rtype or rec.get("field_closed_date"):
            is_open = False
        elif "active" in rtype or ntype == "public_health_alert":
            is_open = "closed" not in rtype
        items_text = _strip_html(rec.get("field_product_items"))
        summary = _strip_html(rec.get("field_summary"))
        instructions = None
        if summary:
            m = re.search(r"(?is)(consumers who have[^.]*?(?:are urged|should)[^.]*\.(?:[^.]*\.)?)", summary)
            instructions = m.group(1).strip() if m else None
        nid, _ = upsert_notice(
            conn, notice_type=ntype, authority="USDA FSIS", official_id=rid, source_id="fsis_recalls",
            source_url=url, observation_id=obs, classification=rec.get("field_recall_classification"),
            status=rec.get("field_recall_type"), is_open=is_open, reason=rec.get("field_recall_reason"),
            consumer_instructions=instructions,
            affected_companies=[rec["field_establishment"]] if rec.get("field_establishment") else [],
            published_at=_date(rec.get("field_recall_date")),
            source_updated_at=_date(rec.get("field_last_modified_date")),
            closed_at=_date(rec.get("field_closed_date")), is_fixture=is_fixture)
        lines = [l.strip(" •-") for l in (items_text or "").split("\n") if l.strip(" •-")]
        items = []
        for line in lines or [items_text or rec.get("field_title")]:
            items.append(dict(description=line, brand=None, gtins=extract_gtins(line), ndcs=[],
                              sizes=[], lots=extract_lots(line), lot_text=line if extract_lots(line) else None,
                              expiry_text=extract_expiry(line), distribution_area=rec.get("field_states")))
        _items_and_links(conn, nid, items, create_kind="food", source_id="fsis_recalls", is_fixture=is_fixture)
        return nid


@handler("fsis.recalls")
def h_fsis(ctx: Ctx):
    try:
        data = ctx.get_json("fsis_recalls", "https://www.fsis.usda.gov/fsis/api/recall/v/1")
        n = 0
        for rec in data if isinstance(data, list) else data.get("results", []):
            if ingest_fsis(ctx.conn, rec, is_fixture=ctx.is_fixture):
                n += 1
        store.mark_fetch(ctx.conn, "fsis_recalls", ok=True, items=n)
    except Exception as e:
        store.mark_fetch(ctx.conn, "fsis_recalls", ok=False, error=repr(e)[:500])
        raise


# ------------------------------------------------------------------ CPSC
def ingest_cpsc(conn, rec: dict, *, is_fixture=False) -> int:
    rid = str(rec.get("RecallNumber") or rec.get("RecallID"))
    with conn.transaction():
        url = rec.get("URL")
        obs = store.observe(conn, "cpsc_recalls", rid, rec, url=url, published_at=_date(rec.get("RecallDate")),
                            is_fixture=is_fixture)
        remedies = "; ".join(r.get("Name", "") for r in rec.get("Remedies") or [] if r.get("Name"))
        nid, _ = upsert_notice(
            conn, notice_type="recall", authority="CPSC", official_id=rid, source_id="cpsc_recalls",
            source_url=url, observation_id=obs, status=None, is_open=None,
            reason="; ".join(h.get("Name", "") for h in rec.get("Hazards") or []) or rec.get("Description"),
            consumer_instructions=remedies or None,
            affected_companies=[m.get("Name") for m in rec.get("Manufacturers") or [] if m.get("Name")],
            published_at=_date(rec.get("RecallDate")), source_updated_at=_date(rec.get("LastPublishDate")),
            is_fixture=is_fixture)
        gtins = []
        for u in rec.get("ProductUPCs") or []:
            try:
                g = normalize_gtin(u.get("UPC", ""))
                if g not in gtins:
                    gtins.append(g)
            except InvalidIdentifier:
                pass
        items = []
        for p in rec.get("Products") or [{}]:
            text = " ".join(filter(None, [p.get("Name"), p.get("Description"), p.get("Model")]))
            items.append(dict(description=p.get("Name") or rec.get("Title"), brand=None,
                              gtins=gtins + [g for g in extract_gtins(text) if g not in gtins], ndcs=[],
                              sizes=[], lots=extract_lots(text), lot_text=p.get("Model"),
                              expiry_text=None, distribution_area=None))
        _items_and_links(conn, nid, items, create_kind="consumer_good", source_id="cpsc_recalls",
                         is_fixture=is_fixture)
        return nid


@handler("cpsc.recalls")
def h_cpsc(ctx: Ctx):
    cursor = store.get_cursor(ctx.conn, "cpsc_recalls")
    since = cursor.get("since", ctx.payload.get("since", "2024-01-01"))
    try:
        data = ctx.get_json("cpsc_recalls", "https://www.saferproducts.gov/RestWebServices/Recall",
                            {"format": "json", "LastPublishDateStart": since})
        newest = since
        for rec in data:
            ingest_cpsc(ctx.conn, rec, is_fixture=ctx.is_fixture)
            lp = (rec.get("LastPublishDate") or "")[:10]
            newest = max(newest, lp) if lp else newest
        store.mark_fetch(ctx.conn, "cpsc_recalls", ok=True, cursor={"since": newest}, items=len(data))
    except Exception as e:
        store.mark_fetch(ctx.conn, "cpsc_recalls", ok=False, error=repr(e)[:500])
        raise


@handler("notice.lots")
def h_notice_lots(ctx: Ctx):
    """Re-read lot codes for notices stored before code lists without a 'lot' label were understood."""
    n = 0
    for it in ctx.conn.execute(
            "SELECT id, lot_text FROM notice_affected_items WHERE lot_text IS NOT NULL").fetchall():
        lots = extract_lots(it["lot_text"])
        scope = lot_scope(lots, it["lot_text"])
        with ctx.conn.transaction():
            ctx.conn.execute("UPDATE notice_affected_items SET lots=%s WHERE id=%s AND lots IS DISTINCT FROM %s",
                             (lots, it["id"], lots))
            r = ctx.conn.execute(
                """UPDATE notice_product_links SET lot_constraints=%s, lot_scope=%s
                    WHERE affected_item_id=%s AND (lot_constraints IS DISTINCT FROM %s OR lot_scope IS DISTINCT FROM %s)""",
                (lots, scope, it["id"], lots, scope))
            n += r.rowcount
    ctx.stats["links_updated"] = n


@handler("notice.names")
def h_notice_names(ctx: Ctx):
    """Repair names that were copied from recall descriptions (cut at 300 characters, or full of codes).
    Only names Afia itself derived from a notice are changed; the full description stays as a claim."""
    n = 0
    rows = ctx.conn.execute(
        """SELECT p.id, p.canonical_name, c.original_value FROM products p
             JOIN claims c ON c.subject_id=p.id::text AND c.field='created_from_notice'
            WHERE p.canonical_name IS NOT NULL AND c.original_value IS NOT NULL
              AND left(c.original_value, 300) = p.canonical_name""").fetchall()
    for r in rows:
        name = notice_display_name(r["original_value"])
        if name and name != r["canonical_name"]:
            with ctx.conn.transaction():
                ctx.conn.execute("UPDATE products SET canonical_name=%s, updated_at=now() WHERE id=%s", (name, r["id"]))
                store.add_claim(ctx.conn, "product", str(r["id"]), "canonical_name_from_notice", name,
                                source_id="openfda_enforcement", verification_state="unverified",
                                scope={"derived_from": "created_from_notice", "previous_name": r["canonical_name"][:300]})
            n += 1
        if n and n % 1000 == 0:
            ctx.heartbeat()
    ctx.stats["renamed"] = n
