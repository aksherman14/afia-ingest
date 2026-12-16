"""Dec 16: full exports (Open Food Facts, USDA Branded Foods), NIH DSLD, TTB permits, crawl hygiene.
The rule under test throughout: imports fill what is missing, never overwrite, never duplicate."""
import csv
import gzip
import io
import json
import zipfile

from afia_ingest import queue, store
from afia_ingest.adapters import ai, dsld, fdc, openfoodfacts, ttb
from afia_ingest.registry import Ctx

GTIN_A = "00012345678905"     # valid GTIN-14 of UPC 012345678905
UPC_A = "012345678905"
UPC_B = "036000291452"


def n(conn, sql, *a):
    return conn.execute(sql, a).fetchone()["n"]


def ctx(conn, payload=None):
    return Ctx(conn=conn, job={"id": None, "payload": payload or {}}, is_fixture=True,
               get_json=lambda *a, **k: {}, get_bytes=lambda *a, **k: b"")


def seed_existing(conn):
    """A product Afia already has from USDA: name set, brand missing."""
    fdc.ingest_fdc_food(conn, {"fdcId": 1, "gtinUpc": UPC_A, "description": "Afia Original Name",
                               "brandOwner": None, "ingredients": "SUGAR, GELATIN, CITRIC ACID",
                               "publishedDate": "2026-01-01"}, is_fixture=True)
    return store.find_product(conn, "gtin", GTIN_A)


def write_dump(tmp_path, records):
    p = tmp_path / "dump.jsonl.gz"
    with gzip.open(p, "wt") as fh:
        for r in records:
            fh.write(json.dumps(r) + "\n")
    return str(p)


def test_off_export_fills_gaps_without_overwrite_or_duplicates(conn, tmp_path):
    pid = seed_existing(conn)
    before = n(conn, "SELECT count(*) n FROM products")
    queue.enqueue(conn, "off.product", f"off.product:{UPC_A}", {"barcode": UPC_A})
    path = write_dump(tmp_path, [
        # Known barcode (sold outside the US only): kept because Afia holds it; name differs.
        {"code": UPC_A, "product_name": "Different Name", "brands": "Fixture Brand",
         "countries_tags": ["en:canada"], "ingredients_text": "sugar, gelatin (pork), citric acid",
         "nutriments": {"energy": 1}, "images": {"x": 1}},
        # New US product.
        {"code": UPC_B, "product_name": "New US Snack", "brands": "Snack Co",
         "countries_tags": ["en:united-states"], "ingredients_text": "corn, oil, salt"},
        # Unknown barcode, not sold in the US: ignored.
        {"code": "4006381333931", "product_name": "German Only", "countries_tags": ["en:germany"]},
        "not json",
    ])
    st = openfoodfacts.ingest_dump_file(ctx(conn), "openfoodfacts", path)
    assert st["ingested"] == 2 and st["known"] == 1 and st["us"] == 1
    assert n(conn, "SELECT count(*) n FROM products") == before + 1
    p = conn.execute("SELECT * FROM products WHERE id=%s", (pid,)).fetchone()
    assert p["canonical_name"] == "Afia Original Name"          # not overwritten
    assert p["brand"] == "Fixture Brand"                        # missing field filled
    assert n(conn, """SELECT count(*) n FROM claims WHERE subject_id=%s AND field='canonical_name'
                       AND verification_state='conflict'""", str(pid)) == 1
    # Both labels kept, each under its own source and market (the export's is the Canadian label).
    assert {(r["source_id"], r["market"]) for r in conn.execute(
        "SELECT source_id, market FROM formulations WHERE product_id=%s AND is_current", (pid,))} == {
        ("usda_fdc", "US"), ("openfoodfacts", "INTL")}
    # Only the fields Afia uses are stored from the export.
    payload = conn.execute("""SELECT payload FROM source_observations WHERE source_id='openfoodfacts'
                               AND source_record_id=%s""", (UPC_A,)).fetchone()["payload"]
    assert "nutriments" not in payload and "images" not in payload
    assert store.find_product(conn, "gtin", "04006381333931") is None
    # Same export again: nothing new.
    counts = [n(conn, f"SELECT count(*) n FROM {t}") for t in ("products", "formulations", "product_identifiers")]
    openfoodfacts.ingest_dump_file(ctx(conn), "openfoodfacts", path)
    assert counts == [n(conn, f"SELECT count(*) n FROM {t}") for t in ("products", "formulations", "product_identifiers")]


def test_off_dump_job_settles_queued_lookups_and_chains(conn, tmp_path):
    seed_existing(conn)
    queue.enqueue(conn, "off.product", f"off.product:{UPC_A}", {"barcode": UPC_A})
    queue.enqueue(conn, "off.product", "off.product:openbeautyfacts:x", {"barcode": UPC_B, "site": "openbeautyfacts"})
    path = write_dump(tmp_path, [{"code": UPC_A, "product_name": "x", "countries_tags": ["en:united-states"]}])
    c = Ctx(conn=conn, job={"id": None, "payload": {"site": "openfoodfacts"}}, is_fixture=True,
            download=lambda source, url: path)
    conn.execute("UPDATE jobs SET created_at = now() - interval '1 minute'")
    openfoodfacts.h_off_dump(c)
    rows = {r["dedupe_key"]: r["status"] for r in conn.execute("SELECT dedupe_key, status FROM jobs")}
    assert rows[f"off.product:{UPC_A}"] == "skipped"
    assert rows["off.product:openbeautyfacts:x"] == "queued"        # other site: its own export settles it
    assert rows["off.dump:openbeautyfacts:v1"] == "queued"          # next export queued


def make_fdc_zip(tmp_path, branded_rows, food_rows):
    p = tmp_path / "fdc.zip"
    with zipfile.ZipFile(p, "w") as z:
        for name, rows in (("FoodData_Central_branded_food_csv/branded_food.csv", branded_rows),
                           ("FoodData_Central_branded_food_csv/food.csv", food_rows)):
            buf = io.StringIO()
            w = csv.DictWriter(buf, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
            z.writestr(name, buf.getvalue())
    return str(p)


def test_fdc_release_newest_record_fills_only_gaps(conn, tmp_path):
    pid = seed_existing(conn)
    queue.enqueue(conn, "fdc.gtin", f"fdc.gtin:{GTIN_A}", {"gtin": GTIN_A})
    conn.execute("UPDATE jobs SET created_at = now() - interval '1 minute'")
    base = {"brand_name": "", "subbrand_name": "", "branded_food_category": "Candy", "package_weight": "5 oz",
            "available_date": "", "market_country": "United States", "discontinued_date": "", "short_description": ""}
    path = make_fdc_zip(tmp_path, [
        dict(base, fdc_id="10", brand_owner="Old Owner", gtin_upc=UPC_A, ingredients="SUGAR, GELATIN",
             modified_date="2024-01-01"),
        dict(base, fdc_id="11", brand_owner="Fixture Owner", gtin_upc=UPC_A,
             ingredients="SUGAR, BEEF GELATIN, CITRIC ACID", modified_date="2026-06-01"),
        dict(base, fdc_id="12", brand_owner="Other Co", gtin_upc=UPC_B, ingredients="CORN, SALT",
             modified_date="2026-06-01"),
    ], [
        {"fdc_id": "10", "data_type": "branded_food", "description": "OLD NAME", "publication_date": "2024-01-02"},
        {"fdc_id": "11", "data_type": "branded_food", "description": "NEW NAME", "publication_date": "2026-06-02"},
        {"fdc_id": "12", "data_type": "branded_food", "description": "CORN CHIPS", "publication_date": "2026-06-02"},
    ])
    c = Ctx(conn=conn, job={"id": None, "payload": {"release": "2026-10-29"}}, is_fixture=True,
            get_bytes=lambda *a, **k: b"FoodData_Central_branded_food_csv_2026-10-29.zip",
            download=lambda source, url: path)
    fdc.h_fdc_bulk(c)
    assert c.stats["gtins"] == 2 and c.stats["ingested"] == 2
    p = conn.execute("SELECT * FROM products WHERE id=%s", (pid,)).fetchone()
    assert p["canonical_name"] == "Afia Original Name" and p["manufacturer"] == "Fixture Owner"
    # Newer USDA label is a new version of the USDA label; the old one is kept as history.
    vers = conn.execute("""SELECT ingredients_text, is_current FROM formulations WHERE product_id=%s
                            AND source_id='usda_fdc' ORDER BY id""", (pid,)).fetchall()
    assert [v["is_current"] for v in vers] == [False, True] and "BEEF" in vers[-1]["ingredients_text"]
    assert store.find_product(conn, "gtin", "00" + UPC_B)
    assert n(conn, "SELECT count(*) n FROM jobs WHERE kind='fdc.gtin' AND status='skipped'") == 1
    # Same release again: skipped as already imported.
    c2 = Ctx(conn=conn, job={"id": None, "payload": {}}, is_fixture=True,
             get_bytes=lambda *a, **k: b"FoodData_Central_branded_food_csv_2026-10-29.zip",
             download=lambda source, url: path)
    fdc.h_fdc_bulk(c2)
    assert c2.stats.get("already_imported") == "2026-10-29"


LABEL = {"id": 1000, "fullName": "Coral Calcium", "brandName": "GNC", "upcSku": "0 48107 05843 2",
         "netContents": [{"display": "60 Capsule(s)"}], "physicalState": {"langualCodeDescription": "Capsule"},
         "ingredientRows": [{"name": "Vitamin D", "forms": [{"name": "Cholecalciferol"}], "nestedRows": []},
                            {"name": "Calcium", "forms": [], "nestedRows": []}],
         "otheringredients": {"text": None, "ingredients": [{"name": "Gelatin"}, {"name": "Titanium Dioxide"}]},
         "statements": [{"type": "Precautions re: Children", "notes": "KEEP OUT OF REACH OF CHILDREN."}],
         "offMarket": 1, "entryDate": "2011-10-26", "pdf": "x", "thumbnail": "y"}


def test_dsld_label_adds_supplement_with_other_ingredients(conn):
    pid = dsld.ingest_dsld_label(conn, LABEL, is_fixture=True)
    assert store.find_product(conn, "gtin", "00048107058432") == pid
    assert store.find_product(conn, "dsld_id", "1000") == pid
    f = conn.execute("SELECT ingredients_text FROM formulations WHERE product_id=%s", (pid,)).fetchone()
    assert f["ingredients_text"] == ("Vitamin D (as Cholecalciferol), Calcium; "
                                     "Other ingredients: Gelatin, Titanium Dioxide")
    # Gelatin's animal source is unknown: an origin gap is opened, not guessed.
    assert n(conn, "SELECT count(*) n FROM research_gaps WHERE product_id=%s AND field LIKE 'origin%%'", pid) >= 1
    counts = [n(conn, f"SELECT count(*) n FROM {t}") for t in ("products", "formulations", "claims")]
    dsld.ingest_dsld_label(conn, dict(LABEL), is_fixture=True)
    assert counts == [n(conn, f"SELECT count(*) n FROM {t}") for t in ("products", "formulations", "claims")]
    # No usable barcode: kept under the DSLD label id, never as a made-up GTIN.
    pid2 = dsld.ingest_dsld_label(conn, dict(LABEL, id=1001, upcSku="N/A"), is_fixture=True)
    assert pid2 != pid and store.find_product(conn, "dsld_id", "1001") == pid2


def test_ttb_permits_are_idempotent_company_records(conn):
    rows = [{"Permit_Number": "AK-S-15000", "Owner_Name": "GLACIER CREEK DISTILLERY LLC", "Operating_Name": "",
             "State": "AK", "Industry_Type": "Distilled Spirits Plant"},
            {"Permit_Number": "CA-W-1", "Owner_Name": "Smith Family Holdings", "Operating_Name": "Hill Winery",
             "State": "CA", "Industry_Type": "Wine Producer"}]
    ttb.ingest_permits(conn, rows, "https://www.ttb.gov/system/files/x/FRL_All_Permits.json", is_fixture=True)
    ttb.ingest_permits(conn, rows, "https://www.ttb.gov/system/files/x/FRL_All_Permits.json", is_fixture=True)
    assert n(conn, "SELECT count(*) n FROM company_alcohol_permits") == 2
    assert n(conn, "SELECT count(*) n FROM companies") == 3
    r = conn.execute("""SELECT c.name, p.permit_type FROM company_alcohol_permits p JOIN companies c
                         ON c.id=p.company_id WHERE permit_number='CA-W-1'""").fetchone()
    assert r["name"] == "Hill Winery" and r["permit_type"] == "Wine Producer"


def test_non_us_pages_and_refusing_hosts_are_skipped(conn):
    assert ai.non_us_page("https://www.drmartens.com/ca/fr_ca/buzz-hi-gloss")
    assert not ai.non_us_page("https://www.drmartens.com/us/en/buzz-hi-gloss")
    for i in range(3):
        queue.enqueue(conn, "ai.extract_page", f"p{i}", {"url": f"https://refuser.example/p/{i}"})
    for _ in range(ai.REFUSALS_TO_BLOCK - 1):
        assert not ai.note_host(conn, "refuser.example", 403, ok=False)
    assert ai.note_host(conn, "refuser.example", 403, ok=False)
    assert ai.host_blocked(conn, "refuser.example")
    assert n(conn, "SELECT count(*) n FROM jobs WHERE status='skipped'") == 3
    # A site that serves pages is never blocked for some refusals.
    ai.note_host(conn, "mixed.example", 200, ok=True)
    for _ in range(ai.REFUSALS_TO_BLOCK + 2):
        ai.note_host(conn, "mixed.example", 403, ok=False)
    assert not ai.host_blocked(conn, "mixed.example")


def test_drug_size_is_amount_not_package_type():
    from afia_ingest.adapters.dailymed import parse_spl
    import pathlib
    xml = (pathlib.Path(__file__).resolve().parent.parent / "fixtures" / "dailymed_spl.xml").read_text()
    sizes = [p["size_text"] for prod in parse_spl(xml)["products"] for p in prod["packages"]]
    assert sizes == ["100 TABLET in 1 BOTTLE", "24 TABLET in 1 BOTTLE"]


def test_ttb_file_rows_are_lists_in_definition_order():
    data = {"Definitions": ["Permit_Number - Primary identifier", "Owner_Name - Owner", "Operating_Name - DBA",
                            "Street - x", "City - x", "State - x", "Prem_Zip - x", "Prem_County - x",
                            "Industry_Type - x", "New_Permit_Flag - x"],
            "Permit Data": [["AK-I-15000", "ROGER ROM WINE IMPORTS LLC", "", "7721 X", "ANCHORAGE", "AK", "99507",
                             "ANCHORAGE", "Importer (Alcohol)", 0]]}
    r = ttb.permit_rows(data)[0]
    assert r["Permit_Number"] == "AK-I-15000" and r["Industry_Type"] == "Importer (Alcohol)" and r["State"] == "AK"
