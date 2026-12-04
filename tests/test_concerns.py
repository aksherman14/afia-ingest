"""Concern evidence categories and the seven additional collectors."""
import datetime

from afia_ingest import queue, store
from afia_ingest.adapters import collectors, dailymed, imports, notices, openfoodfacts
from afia_ingest.concerns import refresh_product
from afia_ingest.workers import drain


def q1(conn, sql, *a):
    return conn.execute(sql, a).fetchone()


def qa(conn, sql, *a):
    return conn.execute(sql, a).fetchall()


def food(conn, code, text, site="openfoodfacts", brand="Fixture Brand", name=None):
    return openfoodfacts.ingest_off_product(conn, site, {
        "code": code, "product_name": name or f"Item {code} (FIXTURE)", "brands": brand,
        "countries_tags": ["en:united-states"], "ingredients_text_en": text}, is_fixture=True)


def concerns(conn, pid):
    drain(conn) if False else None
    refresh_product(conn, pid)
    return {r["concern_code"]: r["level"] for r in qa(conn, "SELECT * FROM product_concerns WHERE product_id=%s", pid)}


def test_pork_alcohol_blood_and_animal_source(conn):
    pid = food(conn, "195000000096", "Sugar, Gelatin (Pork), Red Wine, Vanilla Extract, Dried Plasma, Glycerin.")
    c = concerns(conn, pid)
    assert c["pork_porcine"] == "stated" and c["alcohol"] == "stated" and c["blood"] == "stated"
    assert c["animal_source_unverified"] == "possible"     # glycerin source not stated
    ev = q1(conn, "SELECT evidence FROM product_concerns WHERE product_id=%s AND concern_code='alcohol'", pid)["evidence"]
    assert {e.get("item") for e in ev} >= {"Red Wine", "Vanilla Extract"}
    assert any("standard of identity" in e.get("basis", "") for e in ev)


def test_madhab_dependent_and_other_categories(conn):
    pid = food(conn, "195000000102", "Shrimp, Rice, Carmine, Horse Meat, Donkey Milk, THC Distillate, Salt.")
    c = concerns(conn, pid)
    assert c["shellfish"] == "stated" and c["insect_derived"] == "stated" and c["equine"] == "stated"
    assert c["prohibited_species"] == "stated" and c["intoxicant"] == "stated"
    notes = {r["concern_code"]: r["opinion_note"] for r in qa(conn, "SELECT * FROM v_product_concerns WHERE product_id=%s", pid)}
    assert "Hanafi" in notes["shellfish"] and notes["equine"]
    pid2 = food(conn, "195000000119", "Water, Broad-Spectrum Hemp Extract, Non-Alcoholic Beer Flavor, Nicotine.")
    c2 = concerns(conn, pid2)
    assert c2["intoxicant"] == "possible" and c2["alcohol_imitation"] == "possible" and c2["tobacco_nicotine"] == "stated"


def test_slaughter_unverified_until_valid_certificate(conn, ids):
    pid = food(conn, "195000000126", "Beef, Water, Salt, Spices.", brand="Fixture Meats")
    assert concerns(conn, pid)["slaughter_unverified"] == "possible"
    gtin = q1(conn, "SELECT value FROM product_identifiers WHERE product_id=%s AND scheme='gtin'", pid)["value"]
    today = datetime.date.today()
    with conn.transaction():
        cert = imports.import_halal_certificate(conn, {
            "issuer": "Fixture Halal Council", "certificate_number": "FHC-9", "exact_wording": "Halal Certified (FIXTURE)",
            "products": [{"gtin": gtin}], "verification_url": "https://fixture.example/c/9", "status": "Active",
            "expires_at": str(today + datetime.timedelta(days=30))}, is_fixture=True)
    assert q1(conn, "SELECT concerns_dirty FROM products WHERE id=%s", pid)["concerns_dirty"]   # trigger fired
    c = concerns(conn, pid)
    assert "slaughter_unverified" not in c and "halal_certificate_lapsed" not in c
    # Certifier revokes it.
    with conn.transaction():
        collectors.apply_certificate_status(conn, {"issuer": "fixture halal council", "certificate_number": "FHC-9",
                                                   "status": "Revoked", "revoked_at": str(today),
                                                   "source_url": "https://fixture.example/revocations"})
    c = concerns(conn, pid)
    assert c["halal_certificate_lapsed"] == "stated" and c["slaughter_unverified"] == "possible"
    # Unknown certificate in a notice goes to review, nothing changes.
    with conn.transaction():
        assert not collectors.apply_certificate_status(conn, {"issuer": "X", "certificate_number": "nope", "status": "Revoked"})


def test_cross_contact_and_pork_notice(conn, ids):
    pid = food(conn, ids["RECALL_UPC"], "Peanuts, Raisins. Made in a facility that also processes pork and milk.")
    rec = dict(__import__("conftest").load("fda_food_enforcement.json")["results"][0],
               reason_for_recall="Product contains undeclared pork (FIXTURE).")
    notices.ingest_fda_enforcement(conn, rec, "food", is_fixture=True)
    c = concerns(conn, pid)
    assert c["cross_contact_pork"] == "stated" and c["pork_related_notice"] == "stated"
    assert "pork_porcine" not in c       # a shared-facility warning is not pork content


def test_reformulation_clears_concern(conn):
    pid = food(conn, "195000000133", "Sugar, Gelatin (Pork), Citric Acid.")
    assert "pork_porcine" in concerns(conn, pid)
    food(conn, "195000000133", "Sugar, Pectin, Citric Acid.")
    queue.enqueue(conn, "concerns.refresh", "concerns.refresh", {})
    drain(conn)
    assert q1(conn, "SELECT count(*) n FROM product_concerns WHERE product_id=%s AND concern_code='pork_porcine'", pid)["n"] == 0
    # History is preserved: the earlier label with pork gelatin is still stored.
    assert q1(conn, "SELECT count(*) n FROM formulations WHERE product_id=%s AND NOT is_current", pid)["n"] == 1


def test_book_content_concern(conn, fx, ids):
    queue.enqueue(conn, "book.isbn", "b", {"isbn": ids["BOOK_A"]})
    drain(conn, ctx_factory=fx.ctx)
    with conn.transaction():
        imports.import_content_note(conn, {"isbn": ids["BOOK_A"], "theme": "violence", "frequency": "occasional",
                                           "intensity": "mild", "context": "A fox is chased by farmers (FIXTURE)",
                                           "source_coverage": "publisher summary", "source_id": "muslim_family_reviews",
                                           "source_url": "https://fixture.example/notes"})
    pid = store.find_product(conn, "isbn13", ids["BOOK_A"])
    assert concerns(conn, pid) == {"book_content": "stated"}


# ---------------------------------------------------------------- brand statements
def test_brand_statement_resolves_origin_only_within_scope(conn):
    a = food(conn, "195000000140", "Sugar, Gelatin, Citric Acid.", brand="Fixture Candy Co")
    b = food(conn, "195000000157", "Sugar, Gelatin, Malic Acid.", brand="Other Brand")
    assert concerns(conn, a)["slaughter_unverified"] == "possible"
    with conn.transaction():
        collectors.store_brand_statement(conn, "Fixture Candy Co", {
            "subject": "gelatin", "stated_value": "bovine", "scope": "all_products",
            "exact_wording": "All gelatin in our candies is beef gelatin (FIXTURE)."}, source_url="https://fixture.example/faq")
    ea = q1(conn, "SELECT * FROM v_halal_evidence WHERE product_id=%s AND canonical_name='gelatin'", a)
    eb = q1(conn, "SELECT * FROM v_halal_evidence WHERE product_id=%s AND canonical_name='gelatin'", b)
    assert ea["origin_status"] == "resolved" and ea["origin_value"] == "bovine"
    assert eb["origin_status"] == "unresolved"
    c = concerns(conn, a)
    assert "animal_source_unverified" not in c and c["slaughter_unverified"] == "possible"   # bovine, no certificate
    assert q1(conn, "SELECT count(*) n FROM research_gaps g JOIN formulation_ingredients fi ON g.field='origin:'||fi.id "
                    "WHERE g.product_id=%s AND fi.normalized_name='gelatin' AND g.status='open'", a)["n"] == 0


def test_brand_statement_page_requires_verbatim(conn, fx):
    food(conn, "195000000164", "Sugar, Glucose Syrup, Gelatin, Malic Acid.", brand="Fixture Candy Co")
    queue.enqueue(conn, "brand.statement_page", "s", {"url": "https://fixture.example/sour-bites", "brand": "Fixture Candy Co",
        "_fixture_model_output": {"statements": [
            {"subject": "gelatin", "stated_value": "porcine", "scope": "all_products",
             "exact_wording": "Our gelatin comes from pork."}]}})
    drain(conn, ctx_factory=fx.ctx)
    assert q1(conn, "SELECT count(*) n FROM brand_statements")["n"] == 0
    assert q1(conn, "SELECT count(*) n FROM review_queue WHERE item_type='brand_statement'")["n"] == 1


# ---------------------------------------------------------------- vaccines
SPL_VACCINE = """<?xml version="1.0"?><document xmlns="urn:hl7-org:v3">
<code code="53404-0"/><effectiveTime value="20260401"/><setId root="fixture-vaccine"/><versionNumber value="2"/>
<author><assignedEntity><representedOrganization><name>Fixture Biologics (FIXTURE)</name></representedOrganization></assignedEntity></author>
<component><structuredBody>
<component><section><text><paragraph>Each dose contains 14.5 mg of hydrolyzed porcine gelatin and albumin (human).</paragraph></text></section></component>
<component><section><subject><manufacturedProduct><manufacturedProduct><name>Fixture Measles Vaccine (FIXTURE)</name>
<formCode displayName="INJECTION, POWDER, LYOPHILIZED"/>
<ingredient classCode="ACTIB"><ingredientSubstance><name>MEASLES VIRUS STRAIN FIXTURE LIVE ANTIGEN</name></ingredientSubstance></ingredient>
<ingredient classCode="IACT"><ingredientSubstance><name>GELATIN, HYDROLYZED PORCINE</name></ingredientSubstance></ingredient>
<ingredient classCode="IACT"><ingredientSubstance><name>ALBUMIN HUMAN</name></ingredientSubstance></ingredient>
<asContent><containerPackagedProduct><code code="55500-333-10"/></containerPackagedProduct></asContent>
</manufacturedProduct></manufacturedProduct></subject></section></component>
</structuredBody></component></document>"""


def test_vaccine_label_and_reference_list(conn):
    [pid] = dailymed.ingest_spl(conn, SPL_VACCINE, is_fixture=True)
    assert q1(conn, "SELECT product_kind FROM products WHERE id=%s", pid)["product_kind"] == "vaccine"
    c = concerns(conn, pid)
    assert c["pork_porcine"] == "stated" and c["human_derived"] == "stated"
    sp = {r["label_text"]: r["species"] for r in qa(conn, "SELECT * FROM v_animal_origin_evidence WHERE product_id=%s", pid)}
    assert sp["ALBUMIN HUMAN"] == "human" and sp["GELATIN, HYDROLYZED PORCINE"] == "porcine"   # no cross-attribution
    with conn.transaction():
        collectors.import_reference_excipients(conn, {"trade_name": "Fixture Measles Vaccine",
                                                      "excipients": "hydrolyzed porcine gelatin, albumin (human)"})
    assert q1(conn, "SELECT count(*) n FROM review_queue WHERE item_type='reference_excipient_match'")["n"] == 1


# ---------------------------------------------------------------- pet food
def test_pet_food_site(conn):
    pid = food(conn, "195000000171", "Chicken, Pork Meal, Rice, Fish Oil.", site="openpetfoodfacts")
    assert q1(conn, "SELECT product_kind FROM products WHERE id=%s", pid)["product_kind"] == "pet_food"
    assert concerns(conn, pid)["pork_porcine"] == "stated"


# ---------------------------------------------------------------- customer photos
def test_customer_photo_needs_review_before_use(conn):
    out = {"ingredients_text": "Water, Sugar, Pork Gelatin.", "gtins_on_page": ["195000000188"]}
    queue.enqueue(conn, "user_photo.submit", "p1", {"scanned_code": "195000000188", "image_url": "https://img.example/1.jpg",
                                                    "submitter_ref": "u_hash_1", "_fixture_model_output": out})
    from afia_ingest.fixtures import FixtureFetcher
    drain(conn, ctx_factory=FixtureFetcher().ctx)
    pid = store.find_product(conn, "gtin", "00195000000188")
    assert q1(conn, "SELECT count(*) n FROM formulations WHERE product_id=%s", pid)["n"] == 0
    sub = q1(conn, "SELECT * FROM label_submissions")
    assert sub["status"] == "transcribed" and sub["submitter_ref"] == "u_hash_1"
    assert q1(conn, "SELECT count(*) n FROM review_queue WHERE item_type='user_label_photo' AND status='open'")["n"] == 1
    collectors.accept_submission(conn, sub["id"], "fixture.reviewer@afia")
    f = q1(conn, "SELECT * FROM formulations WHERE product_id=%s", pid)
    assert f["source_id"] == "user_photo" and "Pork Gelatin" in f["ingredients_text"]
    cl = q1(conn, "SELECT * FROM claims WHERE field='label_photo_transcription'")
    assert cl["extraction_method"] == "ocr" and cl["scope"]["reviewer"] == "fixture.reviewer@afia"
    assert concerns(conn, pid)["pork_porcine"] == "stated"


# ---------------------------------------------------------------- ownership
def _wd(qid, owner=None, parent=None):
    b = {"item": {"value": f"http://www.wikidata.org/entity/{qid}"}}
    if owner:
        b["ownerLabel"] = {"value": owner}
    if parent:
        b["parentLabel"] = {"value": parent}
    return b


def test_brand_ownership_exact_single_match(conn):
    with conn.transaction():
        assert collectors.ingest_ownership(conn, "Fixture Soda", {"results": {"bindings": [
            _wd("Q1", owner="Fixture Beverages Inc", parent="Fixture Holdings")]}}) == 1
        assert collectors.ingest_ownership(conn, "Common Name", {"results": {"bindings": [_wd("Q2"), _wd("Q3")]}}) == 0
    o = q1(conn, "SELECT * FROM brand_ownership")
    assert o["owner"] == "Fixture Beverages Inc" and o["parent"] == "Fixture Holdings" and o["source_url"].endswith("Q1")
    assert q1(conn, "SELECT count(*) n FROM review_queue WHERE item_type='ownership_ambiguous'")["n"] == 1
