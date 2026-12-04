"""Produce: PLU listings, traceability, organic certification (USDA OID),
pesticide applications (CDPR PUR), residue tests (USDA PDP) and regulator findings.

Scope rules enforced here and by table CHECK constraints:
  * A PLU alone creates a produce listing, never a farm link.
  * Application records stay at farm/region scope and never attach to a product.
  * Residue tests attach to their sample; crop monitoring stays crop/region wide.
"""
from __future__ import annotations

import csv
import io
import re

from .. import store
from ..identifiers import InvalidIdentifier, normalize_gtin, normalize_plu, plu_is_organic
from ..registry import Ctx, handler


# ------------------------------------------------------------------ PLU listings
def ingest_plu_row(conn, row: dict, *, source_id="ifps_plu", is_fixture=False) -> str | None:
    try:
        plu = normalize_plu(row.get("plu") or row.get("PLU") or "")
    except InvalidIdentifier:
        return None
    commodity = row.get("commodity") or row.get("Commodity")
    variety = row.get("variety") or row.get("Variety")
    size = row.get("size") or row.get("Size")
    with conn.transaction():
        obs = store.observe(conn, source_id, plu, row, is_fixture=is_fixture)
        pid, _ = store.get_or_create_product(
            conn, "plu", plu, kind="produce", fields={
                "canonical_name": " ".join(filter(None, [variety, commodity])) or commodity,
                "variant": variety, "size_text": size}, source_id=source_id, is_fixture=is_fixture)
        conn.execute("UPDATE products SET attributes = attributes || %s WHERE id=%s",
                     (store.Jsonb({"commodity": commodity, "plu_organic_prefix": plu_is_organic(plu)}), pid))
        if plu_is_organic(plu):
            # The '9' prefix is a code convention, not certification evidence.
            store.add_claim(conn, "product", pid, "plu_organic_prefix", plu, source_id=source_id,
                            observation_id=obs, verification_state="unverified",
                            identity_issue="PLU prefix only; no certification evidence")
    return pid


# ------------------------------------------------------------------ operations
def upsert_operation(conn, name: str, *, kind=None, country=None, state=None, city=None,
                     external_ids: dict | None = None, is_fixture=False) -> int:
    return conn.execute(
        """INSERT INTO operations (name, operation_kind, country, state, city, external_ids, is_fixture)
           VALUES (%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (name, country, state, city) DO UPDATE SET
             external_ids = operations.external_ids || EXCLUDED.external_ids,
             operation_kind = COALESCE(operations.operation_kind, EXCLUDED.operation_kind)
           RETURNING id""",
        (name.strip(), kind, country, state, city, store.Jsonb(external_ids or {}), is_fixture)).fetchone()["id"]


# ------------------------------------------------------------------ traceability
LINK_BASES = {"packaging", "traceability_record", "grower_statement", "packer_record", "retailer_record"}


def ingest_traceability(conn, rec: dict, *, source_id: str, is_fixture=False) -> int:
    """rec: {gtin|plu, link_basis, evidence_url, commodity, variety, grower{name,country,state,city},
    packer{...}, distributor{...}, country_of_origin, growing_region, lot, harvest_date, pack_date}"""
    basis = rec.get("link_basis")
    if basis not in LINK_BASES:
        raise ValueError(f"traceability link requires explicit evidence basis, got {basis!r}")
    if rec.get("gtin"):
        scheme, value = "gtin", normalize_gtin(rec["gtin"])
    else:
        scheme, value = "plu", normalize_plu(rec["plu"])
    with conn.transaction():
        obs = store.observe(conn, source_id, f"trace:{value}:{rec.get('lot')}", rec, url=rec.get("evidence_url"),
                            is_fixture=is_fixture)
        pid, _ = store.get_or_create_product(conn, scheme, value, kind="produce", source_id=source_id,
                                             fields={"canonical_name": rec.get("commodity")}, is_fixture=is_fixture)
        ops = {}
        for role in ("grower", "packer", "distributor"):
            o = rec.get(role)
            if o and o.get("name"):
                ops[role] = upsert_operation(conn, o["name"], kind=role, country=o.get("country"),
                                             state=o.get("state"), city=o.get("city"), is_fixture=is_fixture)
        cid = store.add_claim(conn, "product", pid, "produce_origin", rec.get("evidence_excerpt"),
                              source_id=source_id, observation_id=obs, source_url=rec.get("evidence_url"),
                              scope={"lot": rec.get("lot"), "basis": basis}, verification_state="verified")
        exists = conn.execute(
            """SELECT id FROM produce_origins WHERE product_id=%s AND claim_id=%s""", (pid, cid)).fetchone()
        if exists:
            return exists["id"]
        return conn.execute(
            """INSERT INTO produce_origins (product_id, commodity, variety, grower_operation_id, packer_operation_id,
                   distributor_operation_id, country_of_origin, growing_region, lot, harvest_date, pack_date,
                   link_basis, claim_id)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
            (pid, rec.get("commodity"), rec.get("variety"), ops.get("grower"), ops.get("packer"),
             ops.get("distributor"), rec.get("country_of_origin"), rec.get("growing_region"), rec.get("lot"),
             rec.get("harvest_date"), rec.get("pack_date"), basis, cid)).fetchone()["id"]


# ------------------------------------------------------------------ organic (USDA OID)
OID_COLUMNS = {
    "name": ("Operation Name", "operation_name", "Name"),
    "op_id": ("Operation ID", "NOP ID", "op_id", "Operation Id"),
    "certifier": ("Certifier Name", "Certifying Agent", "certifier"),
    "status": ("Operation Certification Status", "Operation Status", "Status", "status"),
    "effective": ("Effective Date", "Status Effective Date", "effective_date"),
    "country": ("Country", "Physical Address: Country", "country"),
    "state": ("State/Province", "Physical Address: State/Province", "state"),
    "city": ("City", "Physical Address: City", "city"),
    "crops": ("Crops Certified Products", "Certified Products: Crops", "crops"),
    "handling": ("Handling Certified Products", "Certified Products: Handling", "handling"),
    "scopes": ("Scopes", "Certification Scopes", "scopes"),
}


def _col(row: dict, key: str):
    for c in OID_COLUMNS[key]:
        if row.get(c) not in (None, ""):
            return row[c].strip()
    return None


def ingest_oid_row(conn, row: dict, *, is_fixture=False) -> int | None:
    name, op_id, certifier = _col(row, "name"), _col(row, "op_id"), _col(row, "certifier")
    if not (name and op_id and certifier):
        return None
    with conn.transaction():
        obs = store.observe(conn, "usda_oid", op_id, row, url="https://organic.ams.usda.gov/integrity/",
                            is_fixture=is_fixture)
        oid = upsert_operation(conn, name, kind="certified_operation", country=_col(row, "country"),
                               state=_col(row, "state"), city=_col(row, "city"),
                               external_ids={"oid_op_id": op_id}, is_fixture=is_fixture)
        scope = {k: _col(row, k) for k in ("crops", "handling", "scopes") if _col(row, k)}
        cid = store.add_claim(conn, "operation", oid, "organic_certification", _col(row, "status"),
                              source_id="usda_oid", observation_id=obs, scope=scope,
                              verification_state="verified")
        cert = conn.execute(
            """INSERT INTO certifications (cert_type, issuer, certificate_number, exact_wording, scope_text, scope,
                   market, status, effective_from, verification_url, source_id, claim_id, is_fixture)
               VALUES ('organic',%s,%s,%s,%s,%s,'US',%s,%s,%s,'usda_oid',%s,%s)
               ON CONFLICT (cert_type, issuer, certificate_number) DO UPDATE SET
                 status=EXCLUDED.status, scope=EXCLUDED.scope, scope_text=EXCLUDED.scope_text,
                 effective_from=EXCLUDED.effective_from, claim_id=EXCLUDED.claim_id
               RETURNING id""",
            (certifier, op_id, f"Certified organic by {certifier}", "; ".join(f"{k}: {v}" for k, v in scope.items()),
             store.Jsonb(scope), _col(row, "status"), _parse_date(_col(row, "effective")),
             "https://organic.ams.usda.gov/integrity/", cid, is_fixture)).fetchone()["id"]
        conn.execute(
            """INSERT INTO certification_links (certification_id, subject_type, subject_id, match_basis, verification_state)
               VALUES (%s,'operation',%s,'oid_operation_id','verified') ON CONFLICT DO NOTHING""", (cert, str(oid)))
        return cert


def _parse_date(s):
    if not s:
        return None
    m = re.match(r"(\d{1,2})/(\d{1,2})/(\d{4})", s)
    if m:
        return f"{m.group(3)}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
    m = re.match(r"(\d{4}-\d{2}-\d{2})", s)
    return m.group(1) if m else None


def record_organic_label(conn, product_id: str, wording: str, *, source_id: str, evidence_url: str | None,
                         certifier_named: str | None = None, operation_named: str | None = None,
                         exact_pct: float | None = None) -> int:
    """Store the label claim exactly; attach an OID certification only when the label
    (or another reliable source) names an operation whose certificate we hold."""
    from .openfoodfacts import _organic_category
    cat, minpct = _organic_category(wording)
    cid = store.add_claim(conn, "product", product_id, "label_organic", wording, source_id=source_id,
                          source_url=evidence_url, verification_state="verified" if evidence_url else "unverified",
                          scope={"certifier_named": certifier_named, "operation_named": operation_named})
    cert_id = None
    if operation_named:
        row = conn.execute(
            """SELECT c.id FROM certifications c
                 JOIN certification_links l ON l.certification_id=c.id AND l.subject_type='operation'
                 JOIN operations o ON o.id::text = l.subject_id
                WHERE c.cert_type='organic' AND lower(o.name)=lower(%s)
                  AND (%s::text IS NULL OR lower(c.issuer)=lower(%s))""",
            (operation_named, certifier_named, certifier_named)).fetchall()
        if len(row) == 1:
            cert_id = row[0]["id"]
            conn.execute(
                """INSERT INTO certification_links (certification_id, subject_type, subject_id, match_basis, verification_state)
                   VALUES (%s,'product',%s,'label_names_certified_operation','verified') ON CONFLICT DO NOTHING""",
                (cert_id, product_id))
        else:
            store.review(conn, "organic_operation_match", f"{product_id}:{operation_named}",
                         "Label names an operation that does not match exactly one certified operation",
                         {"candidates": [r["id"] for r in row]})
    return conn.execute(
        """INSERT INTO label_claims (product_id, claim_type, label_wording, label_category, regulatory_min_pct,
                                     exact_pct, certification_id, claim_id)
           VALUES (%s,'organic',%s,%s,%s,%s,%s,%s)
           ON CONFLICT (product_id, claim_type, label_wording) DO UPDATE SET
             certification_id = COALESCE(EXCLUDED.certification_id, label_claims.certification_id),
             exact_pct = COALESCE(EXCLUDED.exact_pct, label_claims.exact_pct)
           RETURNING id""", (product_id, wording, cat, minpct, exact_pct, cert_id, cid)).fetchone()["id"]


# ------------------------------------------------------------------ pesticides
def ingest_pdp_result(conn, r: dict, *, commodity_names: dict | None = None, pest_names: dict | None = None,
                      is_fixture=False, observe: bool = True) -> int:
    """USDA PDP result row joined with its sample row (anonymized market sample)."""
    commodity = (commodity_names or {}).get(r.get("COMMOD"), r.get("COMMOD"))
    pest = (pest_names or {}).get(r.get("PESTCODE"), r.get("PESTCODE"))
    rid = f"{r['SAMPLE_PK']}:{r['PESTCODE']}:{r.get('TESTCLASS', '')}"
    if observe:
        store.observe(conn, "usda_pdp", rid, r, url="https://www.ams.usda.gov/datasets/pdp", is_fixture=is_fixture)

    def num(x):
        try:
            return float(x)
        except (TypeError, ValueError):
            return None
    return conn.execute(
        """INSERT INTO pesticide_evidence (evidence_type, chemical, chemical_code, crop, country, state, period_start,
               period_end, match_scope, sample_id, concentration, unit, detection_limit, source_id, source_record_id,
               source_url, is_fixture)
           VALUES ('residue_test',%s,%s,%s,%s,%s,%s,%s,'sample',%s,%s,%s,%s,'usda_pdp',%s,%s,%s)
           ON CONFLICT (source_id, source_record_id) DO UPDATE SET concentration=EXCLUDED.concentration
           RETURNING id""",
        (pest, r.get("PESTCODE"), commodity, r.get("COUNTRY") or ("US" if r.get("ORIGIN") == "1" else None),
         r.get("STATE"), _ymd(r), _ymd(r), r["SAMPLE_PK"], num(r.get("CONCEN")), r.get("CONUNIT"),
         num(r.get("LOD")), rid, "https://www.ams.usda.gov/datasets/pdp", is_fixture)).fetchone()["id"]


def _ymd(r):
    y, m, d = r.get("YEAR"), r.get("MONTH"), r.get("DAY")
    if y and m and d:
        y = int(y); y = y + 2000 if y < 100 else y
        return f"{y:04d}-{int(m):02d}-{int(d):02d}"
    return None


def ingest_pur_record(conn, r: dict, *, chem_names: dict | None = None, site_names: dict | None = None,
                      county_names: dict | None = None, is_fixture=False, observe: bool = True) -> int:
    """CDPR Pesticide Use Report record. Grower IDs are anonymized in public files,
    so records stay at PLSS-section (region) scope unless a named farm is proven."""
    rid = f"{r.get('year', '')}:{r['use_no']}"
    if observe:
        store.observe(conn, "cdpr_pur", rid, r, url="https://www.cdpr.ca.gov/pesticide-use-in-california/",
                      is_fixture=is_fixture)
    section = "-".join(filter(None, [r.get("base_ln_mer"), r.get("township"), r.get("tship_dir"),
                                     r.get("range"), r.get("range_dir"), r.get("section")]))

    def num(x):
        try:
            return float(x)
        except (TypeError, ValueError):
            return None
    applic = r.get("applic_dt")
    if applic and re.match(r"\d{2}/\d{2}/\d{4}", applic):
        applic = _parse_date(applic)
    return conn.execute(
        """INSERT INTO pesticide_evidence (evidence_type, chemical, chemical_code, crop, country, state, county,
               place_detail, period_start, period_end, match_scope, amount_applied, amount_unit,
               source_id, source_record_id, source_url, is_fixture)
           VALUES ('application_record',%s,%s,%s,'US','CA',%s,%s,%s,%s,'region',%s,'lbs active ingredient',
                   'cdpr_pur',%s,%s,%s)
           ON CONFLICT (source_id, source_record_id) DO NOTHING RETURNING id""",
        ((chem_names or {}).get(r.get("chem_code"), r.get("chem_code")), r.get("chem_code"),
         (site_names or {}).get(r.get("site_code"), r.get("site_code")),
         (county_names or {}).get(r.get("county_cd"), r.get("county_cd")), section or None, applic, applic,
         num(r.get("lbs_chm_used")), rid, "https://www.cdpr.ca.gov/pesticide-use-in-california/",
         is_fixture)).fetchone() or {"id": None}


def store_health_finding(conn, f: dict) -> int:
    return conn.execute(
        """INSERT INTO pesticide_health_findings (chemical, chemical_code, authority, finding_text, exposure_route,
               dose_conditions, assessment_date, source_id, source_url)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (chemical, authority, source_url) DO UPDATE SET finding_text=EXCLUDED.finding_text
           RETURNING id""",
        (f["chemical"], f.get("chemical_code"), f["authority"], f["finding_text"], f.get("exposure_route"),
         f.get("dose_conditions"), f.get("assessment_date"), f.get("source_id", "epa_pesticides"),
         f["source_url"])).fetchone()["id"]


# ------------------------------------------------------------------ bulk file handlers
def read_csv_bytes(b: bytes, delimiter=",") -> list[dict]:
    text = b.decode("utf-8-sig", errors="replace")
    return list(csv.DictReader(io.StringIO(text), delimiter=delimiter))


@handler("oid.import")
def h_oid_import(ctx: Ctx):
    rows = read_csv_bytes(ctx.get_bytes("usda_oid", ctx.payload["url"]))
    start = ctx.checkpoint.get("row", 0)
    for i, row in enumerate(rows[start:], start):
        ingest_oid_row(ctx.conn, row, is_fixture=ctx.is_fixture)
        if i % 500 == 0:
            ctx.heartbeat({"row": i})
    store.mark_fetch(ctx.conn, "usda_oid", ok=True, items=len(rows))
