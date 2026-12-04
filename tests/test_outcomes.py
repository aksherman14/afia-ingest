"""The database outcomes required by the spec, plus idempotency and safety checks."""
import csv
import threading

import pytest

from afia_ingest import queue, store
from afia_ingest.adapters import books, dailymed, imports, notices, openfoodfacts, produce
from afia_ingest.identifiers import normalize_gtin
from afia_ingest.workers import drain, run_job
from conftest import FIX, load

from afia_ingest.db import connect
import os


def q1(conn, sql, *a):
    return conn.execute(sql, a).fetchone()


def qa(conn, sql, *a):
    return conn.execute(sql, a).fetchall()


def ingest_off(conn, name):
    return openfoodfacts.ingest_off_product(conn, "openfoodfacts", load(name)["product"], is_fixture=True)


# 1 ---------------------------------------------------------------------------
def test_poppi_record_readable_with_ingredient_evidence(conn, ids):
    pid = ingest_off(conn, "off_poppi_v1.json")
    rec = q1(conn, "SELECT * FROM v_product_current WHERE id=%s", pid)
    assert rec["brand"] == "poppi"
    assert {"scheme": "gtin", "value": "00" + ids["POPPI"], "market": ""} in rec["identifiers"]
    f = rec["current_formulations"][0]
    assert f["completeness"] == "complete" and f["source_id"] == "openfoodfacts"
    items = qa(conn, "SELECT label_text, position FROM formulation_ingredients WHERE formulation_id=%s AND parent_id IS NULL ORDER BY position", f["formulation_id"])
    assert items[0]["label_text"] == "Carbonated Water" and len(items) == 7
    claim = q1(conn, "SELECT * FROM claims WHERE subject_type='formulation' AND subject_id=%s AND field='ingredients_text'", str(f["formulation_id"]))
    assert claim["source_url"].endswith(ids["POPPI"]) and claim["license"].startswith("ODbL")
    assert claim["retrieved_at"] is not None
    # Scanner-style read by any barcode form resolves the same record.
    assert store.find_product(conn, "gtin", normalize_gtin("0" + ids["POPPI"])) == pid


# 2 ---------------------------------------------------------------------------
def test_similar_products_different_variant_or_market_stay_distinct(conn):
    a = ingest_off(conn, "off_poppi_v1.json")
    b = ingest_off(conn, "off_poppi_variant.json")
    c = ingest_off(conn, "off_poppi_uk.json")
    assert len({a, b, c}) == 3
    assert q1(conn, "SELECT market FROM products WHERE id=%s", c)["market"] == "INTL"
    assert q1(conn, "SELECT market FROM formulations WHERE product_id=%s", c)["market"] == "INTL"
    assert q1(conn, "SELECT count(*) n FROM review_queue WHERE item_type='identity_conflict'")["n"] == 0


# 3 ---------------------------------------------------------------------------
def test_reformulation_preserves_earlier_label_and_dates(conn):
    pid = ingest_off(conn, "off_poppi_v1.json")
    pid2 = ingest_off(conn, "off_poppi_v2.json")
    assert pid == pid2
    rows = qa(conn, "SELECT * FROM formulations WHERE product_id=%s ORDER BY id", pid)
    assert len(rows) == 2
    old, new = rows
    assert not old["is_current"] and old["superseded_by"] == new["id"] and old["superseded_at"] is not None
    assert old["first_seen_at"] <= new["first_seen_at"]
    assert "Agave Inulin" not in old["ingredients_text"] and "Agave Inulin" in new["ingredients_text"]
    assert old["label_version"] == "11" and new["label_version"] == "14"
    # Re-seeing the current label is a no-op.
    ingest_off(conn, "off_poppi_v2.json")
    assert q1(conn, "SELECT count(*) n FROM formulations WHERE product_id=%s", pid)["n"] == 2


# 4 ---------------------------------------------------------------------------
def test_unknown_natural_flavor_origin_stays_unresolved_after_research(conn, fx):
    pid = ingest_off(conn, "off_gummy.json")
    ev = {r["canonical_name"]: r for r in qa(conn, "SELECT * FROM v_halal_evidence WHERE product_id=%s", pid)}
    assert ev["natural flavors"]["origin_status"] == "unresolved"
    assert ev["gelatin"]["origin_status"] == "unresolved" and ev["gelatin"]["origin_value"] is None
    assert ev["natural flavors"]["label_wording"] == "Natural Flavors"
    # Research runs; no automated source resolves it -> stays open, checks recorded.
    conn.execute("UPDATE research_gaps SET next_retry_at = now() - interval '1 minute'")
    queue.enqueue(conn, "gap.sweep", "gap.sweep", {}, priority="gap")
    drain(conn, ctx_factory=fx.ctx)
    ev = {r["canonical_name"]: r for r in qa(conn, "SELECT * FROM v_halal_evidence WHERE product_id=%s", pid)}
    assert ev["natural flavors"]["origin_status"] == "unresolved" and ev["natural flavors"]["origin_value"] is None
    gaps = qa(conn, "SELECT * FROM research_gaps WHERE product_id=%s AND field LIKE 'origin:%%'", pid)
    assert gaps and all(g["status"] == "open" and g["sources_checked"] for g in gaps)
    # Label halal tag is kept as an unverified label claim, not a certification or ruling.
    lc = q1(conn, "SELECT * FROM label_claims WHERE product_id=%s AND claim_type='halal'", pid)
    assert lc["certification_id"] is None
    assert q1(conn, "SELECT count(*) n FROM certifications")["n"] == 0
    # Allergens exactly as published.
    al = {(r["statement_kind"], r["original_text"]) for r in qa(conn,
          "SELECT a.* FROM allergen_statements a JOIN formulations f ON f.id=a.formulation_id WHERE f.product_id=%s", pid)}
    assert ("contains", "Milk") in al and ("may_contain", "peanuts") in al and ("may_contain", "tree nuts") in al


def test_declared_origin_and_manufacturer_statement_resolve(conn):
    pid = openfoodfacts.ingest_off_product(conn, "openfoodfacts", load("off_search_candies.json")["products"][0], is_fixture=True)
    ev = q1(conn, "SELECT * FROM v_halal_evidence WHERE product_id=%s AND canonical_name='gelatin'", pid)
    assert ev["origin_status"] == "resolved" and ev["origin_value"] == "bovine"   # 'Beef Gelatin' on label
    gpid = ingest_off(conn, "off_gummy.json")
    fi = q1(conn, "SELECT formulation_ingredient_id FROM v_halal_evidence WHERE product_id=%s AND canonical_name='gelatin'", gpid)
    with conn.transaction():
        cid = imports.import_manufacturer_statement(conn, {
            "product_id": gpid, "exact_wording": "Our gelatin is sourced from pork (FIXTURE).",
            "source_url": "https://fixture.example/faq", "field": "ingredient_origin_statement"})
        imports.resolve_origin(conn, fi["formulation_ingredient_id"], "porcine", cid, "manufacturer_web")
        imports.resolve_origin(conn, fi["formulation_ingredient_id"], "bovine", cid, "other_source")
    ev = q1(conn, "SELECT * FROM ingredient_origin_evidence WHERE formulation_ingredient_id=%s", fi["formulation_ingredient_id"])
    assert ev["origin_status"] == "conflict" and ev["origin_value"] == "porcine"


def test_additive_count_and_unknown_amounts(conn):
    pid = ingest_off(conn, "off_gummy.json")
    r = q1(conn, "SELECT * FROM v_formulation_additives WHERE product_id=%s", pid)
    assert r["additive_count"] == 4          # gelatin, citric acid, pectin, red 40
    assert r["additives_without_published_amount"] == 4
    assert q1(conn, "SELECT count(*) n FROM formulation_ingredients WHERE quantity = 0")["n"] == 0


# 5 ---------------------------------------------------------------------------
def test_medication_has_active_and_inactive_ingredients(conn, ids):
    pids = dailymed.ingest_spl(conn, load("dailymed_spl.xml"), is_fixture=True)
    assert len(pids) == 2   # two package NDCs, same formulation
    p = q1(conn, "SELECT * FROM products WHERE id=%s", pids[0])
    assert p["product_kind"] == "otc_drug" and p["manufacturer"] == "Fixture Pharma Inc"
    assert "500 mg" in p["strength"] and p["dosage_form"] == "TABLET, FILM COATED"
    assert store.find_product(conn, "ndc_package", "55500-0111-14") == pids[0]
    # Drug barcode derived from the 10-digit NDC as printed.
    assert store.find_product(conn, "gtin", "00355500111146") == pids[0]
    roles = {(r["role"], r["label_text"]) for r in qa(conn,
             "SELECT fi.* FROM formulation_ingredients fi JOIN formulations f ON f.id=fi.formulation_id WHERE f.product_id=%s", pids[0])}
    assert ("active", "ACETAMINOPHEN") in roles and ("inactive", "MAGNESIUM STEARATE") in roles
    f = q1(conn, "SELECT * FROM formulations WHERE product_id=%s", pids[0])
    assert f["label_version"].endswith("v3") and f["list_kind"] == "drug_label"


# 6 ---------------------------------------------------------------------------
def test_lot_specific_recall_linked_only_within_scope(conn, ids):
    pid = openfoodfacts.ingest_off_product(conn, "openfoodfacts", {
        "code": ids["RECALL_UPC"], "product_name": "Fixture Trail Mix (FIXTURE)", "brands": "Fixture Snacks",
        "countries_tags": ["en:united-states"], "ingredients_text_en": "Peanuts, Raisins, Almonds."}, is_fixture=True)
    data = load("fda_food_enforcement.json")
    for rec in data["results"]:
        notices.ingest_fda_enforcement(conn, rec, "food", is_fixture=True)
    link = q1(conn, "SELECT * FROM notice_product_links WHERE product_id=%s", pid)
    assert link["match_basis"] == "exact_gtin" and link["verification_state"] == "verified"
    assert link["lot_constraints"] == ["24A117", "24A118"]
    assert "Best By 06/30/2027" in link["expiry_text"]
    n = q1(conn, "SELECT * FROM notices WHERE official_id='F-0001-2027'")
    assert n["is_open"] and n["classification"] == "Class II" and n["reason"].startswith("Undeclared peanuts")
    # The bakery notice has no identifiers: review item, no link.
    nb = q1(conn, "SELECT id, is_open, closed_at FROM notices WHERE official_id='F-0002-2027'")
    assert nb["is_open"] is False and nb["closed_at"] is not None
    assert q1(conn, "SELECT count(*) n FROM notice_product_links WHERE notice_id=%s", nb["id"])["n"] == 0
    assert q1(conn, "SELECT count(*) n FROM review_queue WHERE item_type='notice_match'")["n"] == 1
    # Status update on re-fetch updates the notice, keeps both observations.
    rec = dict(data["results"][0], status="Terminated", termination_date="20261201")
    notices.ingest_fda_enforcement(conn, rec, "food", is_fixture=True)
    n2 = q1(conn, "SELECT * FROM notices WHERE official_id='F-0001-2027'")
    assert n2["is_open"] is False and n2["id"] == n["id"]
    assert q1(conn, "SELECT count(*) n FROM source_observations WHERE source_record_id='F-0001-2027'")["n"] == 2


def test_drug_recall_links_by_ndc_even_if_label_arrives_later(conn):
    notices.ingest_fda_enforcement(conn, load("fda_drug_enforcement.json")["results"][0], "drug", is_fixture=True)
    assert q1(conn, "SELECT count(*) n FROM notice_product_links")["n"] == 0
    pids = dailymed.ingest_spl(conn, load("dailymed_spl.xml"), is_fixture=True)
    links = qa(conn, "SELECT * FROM notice_product_links")
    assert [str(l["product_id"]) for l in links] == [pids[0]]      # only the 100-count package
    assert links[0]["lot_constraints"] == ["FX2401"]


def test_fsis_and_cpsc_notices(conn):
    for rec in load("fsis_recalls.json"):
        notices.ingest_fsis(conn, rec, is_fixture=True)
    rows = {r["official_id"]: r for r in qa(conn, "SELECT * FROM notices WHERE authority='USDA FSIS'")}
    assert set(rows) == {"099-2026", "PHA-11222026-01"}
    assert rows["PHA-11222026-01"]["notice_type"] == "public_health_alert"
    assert "urged not to consume" in rows["099-2026"]["consumer_instructions"]
    item = q1(conn, "SELECT * FROM notice_affected_items WHERE notice_id=%s", rows["099-2026"]["id"])
    assert item["lots"] == ["3301"] and "use-by date 12/15/2026" in item["expiry_text"]
    for rec in load("cpsc_recalls.json"):
        notices.ingest_cpsc(conn, rec, is_fixture=True)
    c = q1(conn, "SELECT * FROM notices WHERE authority='CPSC'")
    assert c["consumer_instructions"] == "Refund"
    # CPSC UPC creates a product to be enriched, linked to the notice.
    assert q1(conn, "SELECT count(*) n FROM notice_product_links WHERE notice_id=%s", c["id"])["n"] == 1


# 7 ---------------------------------------------------------------------------
def test_plu_alone_does_not_create_farm_link(conn):
    rows = list(csv.DictReader(open(FIX / "plu.csv")))
    for r in rows:
        produce.ingest_plu_row(conn, r, is_fixture=True)
    pid = store.find_product(conn, "plu", "4131")
    assert pid and q1(conn, "SELECT count(*) n FROM produce_origins")["n"] == 0
    org = store.find_product(conn, "plu", "94131")
    assert org != pid
    c = q1(conn, "SELECT * FROM claims WHERE subject_id=%s AND field='plu_organic_prefix'", org)
    assert c["verification_state"] == "unverified"
    with pytest.raises(ValueError):
        produce.ingest_traceability(conn, {"plu": "4131", "link_basis": "plu_only", "grower": {"name": "X"}},
                                    source_id="manufacturer_web")
    for rec in load("trace.json"):
        produce.ingest_traceability(conn, rec, source_id="manufacturer_web", is_fixture=True)
    o = q1(conn, "SELECT * FROM produce_origins")
    assert o["link_basis"] == "packaging" and o["lot"] == "24-1017" and o["grower_operation_id"] is not None


# 8 ---------------------------------------------------------------------------
def test_organic_claim_keeps_wording_and_certification_evidence(conn):
    for r in csv.DictReader(open(FIX / "oid.csv")):
        produce.ingest_oid_row(conn, r, is_fixture=True)
    cert = q1(conn, "SELECT * FROM certifications WHERE certificate_number='FX-0001'")
    assert cert["status"] == "Certified" and cert["issuer"] == "Fixture Organic Certifiers"
    pid = produce.ingest_plu_row(conn, {"plu": "94131", "commodity": "Apples", "variety": "Fuji"}, is_fixture=True)
    with conn.transaction():
        produce.record_organic_label(conn, pid, "USDA Organic", source_id="manufacturer_web",
                                     evidence_url="https://fixture.example/sticker", certifier_named="Fixture Organic Certifiers",
                                     operation_named="Fixture Orchards LLC")
    lc = q1(conn, "SELECT * FROM label_claims WHERE product_id=%s", pid)
    assert lc["label_wording"] == "USDA Organic" and lc["certification_id"] == cert["id"]
    assert lc["label_category"] is None and lc["exact_pct"] is None   # seal alone: category not inferred
    # Packaged product: category + regulatory minimum from exact wording.
    p2 = openfoodfacts.ingest_off_product(conn, "openfoodfacts", load("off_search_candies.json")["products"][1], is_fixture=True)
    with conn.transaction():
        produce.record_organic_label(conn, p2, "Made with Organic Fruit", source_id="manufacturer_web", evidence_url=None)
    r = q1(conn, "SELECT * FROM label_claims WHERE product_id=%s AND label_wording='Made with Organic Fruit'", p2)
    assert r["label_category"] == "made_with_organic" and float(r["regulatory_min_pct"]) == 70 and r["exact_pct"] is None
    # No claim located is distinct from a conventional designation: nothing is written.
    assert q1(conn, "SELECT count(*) n FROM label_claims WHERE product_id=%s",
              produce.ingest_plu_row(conn, {"plu": "4011", "commodity": "Bananas"}, is_fixture=True))["n"] == 0


# 9 ---------------------------------------------------------------------------
def test_application_monitoring_and_residue_records_stay_distinct(conn):
    for r in csv.DictReader(open(FIX / "pdp.csv")):
        produce.ingest_pdp_result(conn, r, commodity_names={"AP": "Apples"}, pest_names={"B03": "Fixture-cide"}, is_fixture=True)
    for r in csv.DictReader(open(FIX / "pur.csv")):
        produce.ingest_pur_record(conn, r, is_fixture=True)
    conn.execute("""INSERT INTO pesticide_evidence (evidence_type, chemical, crop, country, match_scope, source_id,
                    source_record_id, is_fixture) VALUES ('crop_monitoring','Fixture-cide','Apples','US','crop_national',
                    'usda_pdp','summary:2024:AP:B03', true)""")
    types = {(r["evidence_type"], r["match_scope"]) for r in qa(conn, "SELECT * FROM pesticide_evidence")}
    assert types == {("residue_test", "sample"), ("application_record", "region"), ("crop_monitoring", "crop_national")}
    nd = q1(conn, "SELECT * FROM pesticide_evidence WHERE sample_id='FIX-S-0002'")
    assert nd["concentration"] is None and float(nd["detection_limit"]) == 0.003   # not detected != 0
    # The schema refuses to turn an application record into product residue.
    pid = produce.ingest_plu_row(conn, {"plu": "4131", "commodity": "Apples"}, is_fixture=True)
    import psycopg
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("""INSERT INTO pesticide_evidence (evidence_type, chemical, match_scope, product_id, source_id,
                        source_record_id) VALUES ('application_record','x','farm',%s,'cdpr_pur','bad')""", (pid,))
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("""INSERT INTO pesticide_evidence (evidence_type, chemical, match_scope, source_id, source_record_id)
                        VALUES ('application_record','x','lot','cdpr_pur','bad2')""")


# 10 --------------------------------------------------------------------------
def test_book_editions_keep_identity_and_sourced_guidance(conn, fx, ids):
    for isbn in (ids["BOOK_A"], ids["BOOK_B"]):
        queue.enqueue(conn, "book.isbn", f"book.isbn:{isbn}", {"isbn": isbn})
    drain(conn, ctx_factory=fx.ctx)
    a = store.find_product(conn, "isbn13", ids["BOOK_A"])
    b = store.find_product(conn, "isbn13", ids["BOOK_B"])
    assert a and b and a != b
    ea, eb = (q1(conn, "SELECT * FROM book_editions WHERE product_id=%s", p) for p in (a, b))
    assert ea["work_id"] == eb["work_id"] and ea["work_link_verified"]
    assert ea["edition_type"] == "standard" and eb["edition_type"] == "abridged"
    assert ea["authors"] == ["Fixture Author"] and eb["page_count"] == 96
    g = qa(conn, "SELECT * FROM book_age_guidance")
    assert len(g) == 1 and str(g[0]["product_id"]) == a and g[0]["original_value"] == "NOT_MATURE"
    assert g[0]["min_age"] is None    # no age invented
    # Google result for B was a different ISBN: not attached.
    assert q1(conn, "SELECT count(*) n FROM product_identifiers WHERE product_id=%s AND scheme='gbooks_id'", b)["n"] == 0
    r = {(x["applies_to"], x["source_id"]) for x in qa(conn, "SELECT * FROM book_ratings")}
    assert r == {("work", "openlibrary"), ("edition", "googlebooks")}
    with conn.transaction():
        imports.import_book_review(conn, {"isbn": ids["BOOK_B"], "applies_to": "edition", "review_kind": "muslim_family",
                                          "author": "Fixture Reviewer", "source_url": "https://fixture.example/review",
                                          "review_text": "Long text...", "license_allows_text": False,
                                          "excerpt": "Gentle story", "age_range_text": "8-12", "reasoning": "No romance"})
        imports.import_age_guidance(conn, {"isbn": ids["BOOK_B"], "guidance_type": "publisher_age_range",
                                           "purpose": "independent_reading", "min_age": 8, "max_age": 12,
                                           "original_value": "Ages 8-12", "recommender": "Fixture Junior (publisher)",
                                           "source_id": "openlibrary", "source_url": "https://fixture.example/pub"})
    rv = q1(conn, "SELECT * FROM book_reviews")
    assert rv["review_text"] is None and rv["excerpt"] == "Gentle story"
    assert {(x["guidance_type"], str(x["product_id"])) for x in qa(conn, "SELECT * FROM book_age_guidance")} == {
        ("maturity_rating", a), ("publisher_age_range", b)}


# 11 --------------------------------------------------------------------------
def test_restarts_and_duplicate_jobs_do_not_duplicate(conn, fx, ids):
    for _ in range(3):
        queue.enqueue(conn, "fda.enforcement", "fda.enforcement:food", {"category": "food"}, priority="notice")
    assert q1(conn, "SELECT count(*) n FROM jobs")["n"] == 1
    drain(conn, ctx_factory=fx.ctx)
    # Same feed again after success (new job), plus a crashed worker's job re-queued by lease expiry.
    queue.enqueue(conn, "fda.enforcement", "fda.enforcement:food", {"category": "food"}, priority="notice")
    job = queue.claim(conn, lease_seconds=1)
    conn.execute("UPDATE jobs SET lease_until = now() - interval '1 second' WHERE id=%s", (job["id"],))
    assert queue.reap_expired_leases(conn) == 1
    drain(conn, ctx_factory=fx.ctx)
    assert q1(conn, "SELECT count(*) n FROM notices")["n"] == 2
    assert q1(conn, "SELECT count(*) n FROM notice_affected_items")["n"] == 2
    assert q1(conn, "SELECT count(*) n FROM products")["n"] == 1
    assert q1(conn, "SELECT count(*) n FROM notice_product_links")["n"] == 1
    assert q1(conn, "SELECT count(*) n FROM source_observations")["n"] == 2


def test_competing_workers_create_one_product(conn, ids):
    url = os.environ["DATABASE_URL"]
    prod = load("off_poppi_v1.json")["product"]
    errs = []

    def go():
        c = connect(url)
        try:
            openfoodfacts.ingest_off_product(c, "openfoodfacts", prod, is_fixture=True)
        except Exception as e:  # pragma: no cover
            errs.append(e)
        finally:
            c.close()
    ts = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errs
    assert q1(conn, "SELECT count(*) n FROM products")["n"] == 1
    assert q1(conn, "SELECT count(*) n FROM formulations")["n"] == 1
    assert q1(conn, "SELECT count(*) n FROM formulation_ingredients")["n"] == 7


def test_conflicting_sources_are_preserved_and_reviewed(conn):
    pid = ingest_off(conn, "off_poppi_v1.json")
    from afia_ingest.adapters import fdc
    fdc.ingest_fdc_food(conn, {"fdcId": 1, "gtinUpc": "850027880006", "brandOwner": "Fixture Owner",
                               "description": "STRAWBERRY LEMON SODA", "ingredients": "CARBONATED WATER, APPLE CIDER VINEGAR, SUGAR.",
                               "publishedDate": "2026-05-01"}, is_fixture=True)
    assert q1(conn, "SELECT count(*) n FROM formulations WHERE product_id=%s AND is_current", pid)["n"] == 2
    assert q1(conn, "SELECT count(*) n FROM review_queue WHERE item_type='label_conflict'")["n"] == 1
    # Brand mismatch kept as a conflict claim, stored value untouched.
    assert q1(conn, "SELECT manufacturer FROM products WHERE id=%s", pid)["manufacturer"] == "Fixture Owner"


def test_ai_extraction_validated_against_source(conn, fx, ids):
    pid = openfoodfacts.ingest_off_product(conn, "openfoodfacts", {"code": "040000000020", "product_name": "Sour Bites (FIXTURE)",
                                            "countries_tags": ["en:united-states"]}, is_fixture=True)
    good = {"ingredients_text": "Sugar, Glucose Syrup, Beef Gelatin, Malic Acid.", "gtins_on_page": ["040000000020"]}
    bad = {"ingredients_text": "Sugar, Halal Gelatin, Malic Acid.", "gtins_on_page": ["040000000020"]}
    queue.enqueue(conn, "ai.extract_page", "a1", {"product_id": pid, "url": "https://fixture.example/sour-bites",
                                                  "_fixture_model_output": bad})
    drain(conn, ctx_factory=fx.ctx)
    assert q1(conn, "SELECT count(*) n FROM formulations WHERE product_id=%s AND source_id='manufacturer_web'", pid)["n"] == 0
    assert q1(conn, "SELECT count(*) n FROM review_queue WHERE item_type='ai_extraction'")["n"] == 1
    queue.enqueue(conn, "ai.extract_page", "a2", {"product_id": pid, "url": "https://fixture.example/sour-bites",
                                                  "_fixture_model_output": good})
    drain(conn, ctx_factory=fx.ctx)
    f = q1(conn, "SELECT * FROM formulations WHERE product_id=%s AND source_id='manufacturer_web'", pid)
    assert f and "Beef Gelatin" in f["ingredients_text"]


def test_reviewer_decision_and_halal_certificate_are_attributed(conn, ids):
    pid = ingest_off(conn, "off_gummy.json")
    with conn.transaction():
        cert = imports.import_halal_certificate(conn, {
            "issuer": "Fixture Halal Council", "certificate_number": "FHC-1", "exact_wording": "Certified Halal (FIXTURE)",
            "products": [{"gtin": ids["GUMMY"]}, {"gtin": ids["POPPI"]}], "market": "US", "effective_from": "2026-01-01",
            "expires_at": "2027-01-01", "verification_url": "https://fixture.example/cert/FHC-1", "status": "Active"}, is_fixture=True)
        imports.import_reviewer_decision(conn, {"subject_type": "product", "subject_id": pid, "decision_type": "halal_assessment",
                                                "decision_value": "doubtful", "reviewer": "fixture.reviewer@afia",
                                                "decided_at": "2026-12-01T10:00:00Z", "rule_version": "r1",
                                                "scope": {"formulation": "current"}})
    assert q1(conn, "SELECT count(*) n FROM certification_links WHERE certification_id=%s", cert)["n"] == 1
    assert q1(conn, "SELECT count(*) n FROM review_queue WHERE item_type='certificate_product_match'")["n"] == 1
    d = q1(conn, "SELECT * FROM reviewer_decisions")
    assert d["origin"] == "afia_reviewer" and d["rule_version"] == "r1"


def test_delta_export_filters_us_and_checkpoints(conn, fx):
    queue.enqueue(conn, "off.delta", "off.delta", {})
    drain(conn, ctx_factory=fx.ctx)
    names = [r["canonical_name"] for r in qa(conn, "SELECT canonical_name FROM products")]
    assert names == ["Delta Granola (FIXTURE)"]
    queue.enqueue(conn, "off.delta", "off.delta", {})
    drain(conn, ctx_factory=fx.ctx)
    assert q1(conn, "SELECT count(*) n FROM jobs WHERE kind='off.delta_file'")["n"] == 1   # file not re-queued


def test_unknown_barcode_cascades_and_records_checks(conn, fx):
    with conn.transaction():
        pid, _ = store.get_or_create_product(conn, "gtin", normalize_gtin("070000000027"), kind="unknown",
                                             source_id="cpsc_recalls", is_fixture=True)
        store.open_gap(conn, pid, "ingredients")
    queue.enqueue(conn, "gap.sweep", "gap.sweep", {})
    for _ in range(4):
        drain(conn, ctx_factory=fx.ctx)
        conn.execute("UPDATE research_gaps SET next_retry_at = now() - interval '1 second'")
        queue.enqueue(conn, "gap.sweep", "gap.sweep", {})
    g = q1(conn, "SELECT * FROM research_gaps WHERE product_id=%s", pid)
    srcs = {c["source"] for c in g["sources_checked"]}
    assert {"openfoodfacts", "openbeautyfacts", "openproductsfacts"} <= srcs and g["status"] == "open"


def test_dead_letter_after_permanent_failure(conn):
    queue.enqueue(conn, "book.isbn", "bad", {"isbn": "not-an-isbn"})
    drain(conn)
    j = q1(conn, "SELECT * FROM jobs")
    assert j["status"] == "dead" and j["will_retry"] is False and "not an ISBN" in j["last_error"]
