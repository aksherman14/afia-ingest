"""Pork / animal-origin / ethanol evidence across non-food and food products."""
from afia_ingest import queue, store
from afia_ingest.adapters import dailymed, imports, openfoodfacts
from afia_ingest.workers import drain
from conftest import load


def q1(conn, sql, *a):
    return conn.execute(sql, a).fetchone()


def qa(conn, sql, *a):
    return conn.execute(sql, a).fetchall()


SHOE_OUT = {"product_name": "Fixture Court Classic Sneaker (FIXTURE)", "gtins_on_page": ["195000000010"],
            "materials_text": "Upper: Pig suede, textile. Lining: pigskin. Outsole: Rubber."}


def test_shoe_discovered_from_sitemap_shows_pigskin_by_component(conn, fx, ids):
    queue.enqueue(conn, "site.crawl", "crawl", {"sitemap_url": "https://fixture.example/sitemap.xml",
                                                "url_pattern": r"/p/", "kind": "footwear", "brand": "Fixture"})
    drain(conn, ctx_factory=fx.ctx)
    # robots.txt: /private/ skipped; /about skipped by pattern; one product page queued
    jobs = qa(conn, "SELECT payload FROM jobs WHERE kind='ai.extract_page'")
    assert [j["payload"]["url"] for j in jobs] == ["https://fixture.example/p/court-classic"]
    conn.execute("UPDATE jobs SET status='queued', payload = payload || %s WHERE kind='ai.extract_page'",
                 (store.Jsonb({"_fixture_model_output": SHOE_OUT}),))
    drain(conn, ctx_factory=fx.ctx)
    pid = store.find_product(conn, "gtin", "00" + ids["SHOE_UPC"])
    assert q1(conn, "SELECT product_kind FROM products WHERE id=%s", pid)["product_kind"] == "footwear"
    s = q1(conn, "SELECT * FROM v_product_porcine_evidence WHERE product_id=%s", pid)
    assert s["porcine_stated"] and not s["animal_species_unknown"]
    assert set(s["porcine_items"]) == {"Pig suede", "pigskin"}
    comps = {(r["component"], r["label_text"], r["species"]) for r in qa(conn,
             "SELECT * FROM v_animal_origin_evidence WHERE product_id=%s", pid)}
    assert ("upper", "Pig suede", "porcine") in comps and ("lining", "pigskin", "porcine") in comps
    c = q1(conn, "SELECT * FROM claims WHERE field='materials_text'")
    assert c["source_url"] == "https://fixture.example/p/court-classic" and c["extraction_method"] == "ai"


def test_page_text_not_matching_extraction_is_not_stored(conn, fx):
    bad = dict(SHOE_OUT, materials_text="Upper: Cowhide leather.")
    queue.enqueue(conn, "ai.extract_page", "x", {"url": "https://fixture.example/p/court-classic", "kind": "footwear",
                                                 "_fixture_model_output": bad})
    drain(conn, ctx_factory=fx.ctx)
    assert q1(conn, "SELECT count(*) n FROM formulations")["n"] == 0
    assert q1(conn, "SELECT count(*) n FROM review_queue WHERE item_type='ai_extraction'")["n"] == 1


def _opf(conn, code, text, site="openproductsfacts"):
    return openfoodfacts.ingest_off_product(conn, site, {"code": code, "product_name": f"Item {code} (FIXTURE)",
                                                         "countries_tags": ["en:united-states"],
                                                         "ingredients_text_en": text}, is_fixture=True)


def test_leather_without_species_stays_unknown_and_opens_research(conn):
    pid = _opf(conn, "195000000027", "Shell: 100% genuine leather. Lining: polyester.")
    s = q1(conn, "SELECT * FROM v_product_porcine_evidence WHERE product_id=%s", pid)
    assert s["animal_species_unknown"] and not s["porcine_stated"]
    e = q1(conn, "SELECT * FROM v_animal_origin_evidence WHERE product_id=%s AND component='shell'", pid)
    assert e["origin_status"] == "unresolved" and e["species"] is None and e["material_kind"] == "leather"
    assert q1(conn, "SELECT count(*) n FROM research_gaps WHERE product_id=%s AND field LIKE 'origin:%%' AND status='open'", pid)["n"] == 1


def test_synthetic_leather_and_brushes(conn):
    bag = _opf(conn, "195000000034", "Body: PU leather. Lining: polyester.")
    s = q1(conn, "SELECT * FROM v_product_porcine_evidence WHERE product_id=%s", bag)
    assert not s["porcine_stated"] and not s["animal_species_unknown"]
    assert q1(conn, "SELECT animal_derived FROM v_animal_origin_evidence WHERE product_id=%s", bag)["animal_derived"] is False
    brush = _opf(conn, "195000000041", "Bristles: 100% boar bristle. Handle: beechwood.")
    assert q1(conn, "SELECT porcine_stated FROM v_product_porcine_evidence WHERE product_id=%s", brush)["porcine_stated"]


def test_cosmetic_lard_soap_and_ethanol(conn):
    pid = _opf(conn, "195000000058", "Sodium Lardate, Aqua, Glycerin, Cetearyl Alcohol, Alcohol Denat., Parfum.",
               site="openbeautyfacts")
    s = q1(conn, "SELECT * FROM v_product_porcine_evidence WHERE product_id=%s", pid)
    assert s["porcine_stated"] and s["ethanol_stated"]
    eth = {r["label_text"] for r in qa(conn, "SELECT * FROM v_animal_origin_evidence WHERE product_id=%s AND contains_ethanol", pid)}
    assert eth == {"Alcohol Denat"}
    assert s["source_dependent_unknown"]     # glycerin origin not stated


def test_food_flavor_analogues_are_not_called_pork(conn):
    pid = openfoodfacts.ingest_off_product(conn, "openfoodfacts", {
        "code": "195000000065", "countries_tags": ["en:united-states"],
        "ingredients_text_en": "Textured Soy Flour, Canola Oil, Salt, Natural Smoke Flavor, Imitation Bacon Flavor."},
        is_fixture=True)
    assert not q1(conn, "SELECT porcine_stated FROM v_product_porcine_evidence WHERE product_id=%s", pid)["porcine_stated"]
    pid2 = openfoodfacts.ingest_off_product(conn, "openfoodfacts", {
        "code": "195000000072", "countries_tags": ["en:united-states"],
        "ingredients_text_en": "Potatoes, Bacon (cured with water, salt, sugar), Cheese."}, is_fixture=True)
    assert q1(conn, "SELECT porcine_stated FROM v_product_porcine_evidence WHERE product_id=%s", pid2)["porcine_stated"]


SPL_HEPARIN = """<?xml version="1.0"?><document xmlns="urn:hl7-org:v3">
<code code="34391-3"/><effectiveTime value="20260301"/><setId root="fixture-heparin"/><versionNumber value="1"/>
<author><assignedEntity><representedOrganization><name>Fixture Sterile (FIXTURE)</name></representedOrganization></assignedEntity></author>
<component><structuredBody>
<component><section><text><paragraph>Heparin Sodium Injection, USP is a sterile solution of heparin sodium derived from
porcine intestinal mucosa. Each mL contains benzyl alcohol 9.45 mg as a preservative.</paragraph></text></section></component>
<component><section><subject><manufacturedProduct><manufacturedProduct><name>Heparin Sodium (FIXTURE)</name>
<formCode displayName="INJECTION, SOLUTION"/>
<ingredient classCode="ACTIM"><quantity><numerator value="5000" unit="[USP'U]"/><denominator value="1" unit="mL"/></quantity>
<ingredientSubstance><code code="ZZ45AB24CA"/><name>HEPARIN SODIUM</name></ingredientSubstance></ingredient>
<ingredient classCode="IACT"><ingredientSubstance><name>BENZYL ALCOHOL</name></ingredientSubstance></ingredient>
<asContent><containerPackagedProduct><code code="55500-222-01"/><formCode displayName="VIAL"/></containerPackagedProduct></asContent>
</manufacturedProduct></manufacturedProduct></subject></section></component>
</structuredBody></component></document>"""


def test_drug_label_text_establishes_porcine_source(conn):
    [pid] = dailymed.ingest_spl(conn, SPL_HEPARIN, is_fixture=True)
    e = q1(conn, "SELECT * FROM v_animal_origin_evidence WHERE product_id=%s AND label_text='HEPARIN SODIUM'", pid)
    assert e["species"] == "porcine" and "porcine intestinal mucosa" in e["evidence_excerpt"]
    assert e["claim_id"] is not None
    # benzyl alcohol is not ethanol
    assert not q1(conn, "SELECT ethanol_stated FROM v_product_porcine_evidence WHERE product_id=%s", pid)["ethanol_stated"]
    # The acetaminophen fixture lists GELATIN without a source: animal-derived, species unknown.
    pids = dailymed.ingest_spl(conn, load("dailymed_spl.xml"), is_fixture=True)
    g = q1(conn, "SELECT * FROM v_animal_origin_evidence WHERE product_id=%s AND label_text='GELATIN'", pids[0])
    assert g["animal_derived"] and g["species"] is None and g["origin_status"] == "unresolved"


def test_rescan_keeps_stronger_evidence(conn):
    pid = _opf(conn, "195000000089", "Upper: leather. Sole: rubber.")
    fi = q1(conn, "SELECT formulation_ingredient_id FROM v_animal_origin_evidence WHERE product_id=%s", pid)["formulation_ingredient_id"]
    with conn.transaction():
        cid = imports.import_manufacturer_statement(conn, {"product_id": pid, "source_url": "https://fixture.example/faq",
                                                           "exact_wording": "Our uppers are cowhide (FIXTURE)."})
        imports.resolve_origin(conn, fi, "bovine", cid, "manufacturer_web")
    conn.execute("UPDATE formulations SET animal_scan_version=NULL")
    queue.enqueue(conn, "animal.rescan", "animal.rescan", {})
    drain(conn)
    e = q1(conn, "SELECT * FROM ingredient_origin_evidence WHERE formulation_ingredient_id=%s", fi)
    assert e["origin_status"] == "resolved" and e["origin_value"] == "bovine"
    assert q1(conn, "SELECT animal_scan_version FROM formulations WHERE product_id=%s", pid)["animal_scan_version"] == 1
