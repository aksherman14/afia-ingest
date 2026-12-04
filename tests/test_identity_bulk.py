"""Style-code identity, barcode merge, certifier notices, brand 'may be pork', bulk files."""
import io
import zipfile

from afia_ingest import queue, store
from afia_ingest.adapters import bulk, collectors, imports, openfoodfacts
from afia_ingest.concerns import refresh_product
from afia_ingest.identifiers import normalize_gtin
from afia_ingest.workers import drain


def q1(conn, sql, *a):
    return conn.execute(sql, a).fetchone()


def concerns(conn, pid):
    refresh_product(conn, pid)
    return {r["concern_code"]: r["level"] for r in conn.execute(
        "SELECT * FROM product_concerns WHERE product_id=%s", (pid,)).fetchall()}


def test_style_page_then_scanned_barcode_merges_by_exact_keys(conn, fx, ids):
    queue.enqueue(conn, "site.crawl", "c", {"site": "https://shoes.fixture.example", "url_pattern": r"/[A-Z0-9]{6}\.html$",
                                            "kind": "footwear", "brand": "Fixture Sport"})
    drain(conn, ctx_factory=fx.ctx)
    style_pid = store.find_product(conn, "style_code", "fixture sport:FX7633")
    assert style_pid, "page without barcode is kept under brand + style code"
    assert concerns(conn, style_pid)["pork_porcine"] == "stated"
    assert q1(conn, "SELECT count(*) n FROM jobs WHERE payload->>'url' LIKE '%%checkout%%'")["n"] == 0   # robots.txt
    # A shopper scans the barcode; nothing known yet -> gap -> barcode lookup -> merge on brand+model.
    gtin = normalize_gtin(ids["SCANNED_SHOE"])
    with conn.transaction():
        scanned, _ = store.get_or_create_product(conn, "gtin", gtin, kind="unknown", source_id="user_photo", is_fixture=True)
        store.open_gap(conn, scanned, "materials")
    queue.enqueue(conn, "gap.sweep", "gap.sweep", {})
    drain(conn, ctx_factory=fx.ctx)
    assert store.find_product(conn, "style_code", "fixture sport:FX7633") == scanned
    assert q1(conn, "SELECT merged_into FROM products WHERE id=%s", style_pid)["merged_into"] is not None
    c = concerns(conn, scanned)
    assert c["pork_porcine"] == "stated"
    m = q1(conn, "SELECT * FROM claims WHERE field='merged_product'")
    assert "UPCitemdb" in m["scope"]["basis"]


def test_upc_lookup_respects_daily_limit(conn, fx):
    import datetime
    store.mark_fetch(conn, "upcitemdb", "daily", ok=True, cursor={"day": datetime.date.today().isoformat(), "count": 100})
    queue.enqueue(conn, "upc.lookup", "u", {"gtin": "00195000000096"})
    drain(conn, ctx_factory=fx.ctx)
    j = q1(conn, "SELECT * FROM jobs")
    assert j["status"] == "queued" and j["will_retry"] and "daily limit" in j["last_error"]


def test_certifier_notice_before_and_after_certificate(conn):
    with conn.transaction():
        collectors.apply_certificate_status(conn, {"issuer": "Fixture HMS", "company": "Fixture Grill LLC",
                                                   "status": "Revoked", "revoked_at": "2026-11-01",
                                                   "exact_wording": "Fixture HMS has revoked Fixture Grill LLC",
                                                   "source_url": "https://fixture.example/hms"})
    assert q1(conn, "SELECT count(*) n FROM certifier_status_notices")["n"] == 1
    assert q1(conn, "SELECT count(*) n FROM review_queue")["n"] == 0      # not spammed with unrelated businesses
    with conn.transaction():
        cert = imports.import_halal_certificate(conn, {"issuer": "Fixture HMS", "certificate_number": "H-1",
                                                       "holder": "Fixture Grill LLC", "status": "Active",
                                                       "effective_from": "2026-01-01", "products": []}, is_fixture=True)
    c = q1(conn, "SELECT * FROM certifications WHERE id=%s", cert)
    assert c["status"] == "Revoked" and str(c["revoked_at"]) == "2026-11-01"
    with conn.transaction():
        cert2 = imports.import_halal_certificate(conn, {"issuer": "Fixture HMS", "certificate_number": "H-2",
                                                        "holder": "Other Foods Inc", "status": "Active", "products": []},
                                                 is_fixture=True)
        assert collectors.apply_certificate_status(conn, {"issuer": "fixture hms", "company": "other foods inc",
                                                          "status": "Suspended", "source_url": "https://fixture.example/s"})
    assert q1(conn, "SELECT status FROM certifications WHERE id=%s", cert2)["status"] == "Suspended"


def test_brand_says_may_be_pork_or_beef(conn):
    pid = openfoodfacts.ingest_off_product(conn, "openfoodfacts", {
        "code": "195000000195", "brands": "Fixture Snacks", "countries_tags": ["en:united-states"],
        "ingredients_text_en": "Fruit Puree, Corn Syrup, Sugar, Modified Corn Starch, Gelatin, Citric Acid."}, is_fixture=True)
    with conn.transaction():
        collectors.store_brand_statement(conn, "Fixture Snacks", {
            "subject": "gelatin", "stated_value": "porcine_or_bovine", "scope": "all_products",
            "exact_wording": "Based on availability, the gelatin used may be pork or beef based (FIXTURE)."},
            source_url="https://fixture.example/faqs")
    c = concerns(conn, pid)
    assert c["pork_porcine"] == "possible"
    ev = q1(conn, "SELECT evidence FROM product_concerns WHERE product_id=%s AND concern_code='pork_porcine'", pid)["evidence"]
    assert "may be pork or beef" in ev[0]["excerpt"]
    assert q1(conn, "SELECT origin_status FROM v_halal_evidence WHERE product_id=%s AND canonical_name='gelatin'", pid)["origin_status"] == "unresolved"


def _zip(tmp_path, files):
    path = tmp_path / "f.zip"
    with zipfile.ZipFile(path, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
    return str(path)


def test_pur_zip_keeps_produce_sites_only(conn, tmp_path):
    path = _zip(tmp_path, {
        "chemical.txt": "chem_code,chemname\n253,FIXTURE-CIDE\n",
        "site.txt": "site_code,site_name\n4131,APPLE\n9999,RIGHTS OF WAY\n",
        "county.txt": "county_cd,couty_name\n10,FRESNO\n",
        "udc23_10.txt": "use_no,chem_code,lbs_chm_used,applic_dt,county_cd,base_ln_mer,township,tship_dir,range,range_dir,section,site_code\n"
                        "1,253,4.5,05/01/2023,10,M,14,S,22,E,07,4131\n2,253,9,05/02/2023,10,M,14,S,22,E,07,9999\n"})
    assert bulk.ingest_pur_zip(conn, None, path, 2023, is_fixture=True) == 1
    r = q1(conn, "SELECT * FROM pesticide_evidence")
    assert r["chemical"] == "FIXTURE-CIDE" and r["crop"] == "APPLE" and r["county"] == "FRESNO"
    assert r["evidence_type"] == "application_record" and r["match_scope"] == "region" and r["product_id"] is None


def test_pdp_zip_joins_samples_and_results(conn, tmp_path):
    path = _zip(tmp_path, {
        "2024PDPSamples.txt": "SAMPLE_PK|STATE|YEAR|MONTH|DAY|COMMOD|ORIGIN|COUNTRY\nS1|WA|24|10|02|AP|1|US\n",
        "2024PDPResults.txt": "SAMPLE_PK|COMMOD|PESTCODE|TESTCLASS|CONCEN|LOD|CONUNIT\nS1|AP|B03|A|0.012|0.003|ppm\n"})
    assert bulk.ingest_pdp_zip(conn, path, 2024, is_fixture=True) == 1
    r = q1(conn, "SELECT * FROM pesticide_evidence")
    assert r["evidence_type"] == "residue_test" and r["state"] == "WA" and float(r["concentration"]) == 0.012
    assert str(r["period_start"]) == "2024-10-02"


def test_cdc_excipient_text_parser():
    text = ("Vaccine Excipient Table\nVaccine (Trade Name) Package Insert Date Contains(a)\n"
            "Adenovirus 10/2019 monosodium glutamate, sucrose, D-mannose, human serum\nalbumin, potassium phosphate\n"
            "Fixture MMR 1/2026* hydrolyzed porcine gelatin, sorbitol\n")
    rows = bulk.parse_excipient_text(text)
    assert [r["trade_name"] for r in rows] == ["Adenovirus", "Fixture MMR"]
    assert rows[0]["excipients"].endswith("albumin, potassium phosphate")
