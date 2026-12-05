"""Four-school assessments, company profiles, menu items, certifier directory, daily report."""
import datetime as dt

from afia_ingest import queue, store
from afia_ingest.adapters import dailymed, imports, openfoodfacts, restaurants
from afia_ingest.companies import refresh_companies
from afia_ingest.concerns import refresh_product
from afia_ingest.workers import drain


def q1(conn, sql, *a):
    return conn.execute(sql, a).fetchone()


def schools(conn, pid):
    refresh_product(conn, pid)
    return {r["school"]: r["position"] for r in conn.execute(
        "SELECT school, position FROM product_madhab_assessments WHERE product_id=%s", (pid,)).fetchall()}


def food(conn, code, text, brand="Fixture Co", site="openfoodfacts", name=None):
    return openfoodfacts.ingest_off_product(conn, site, {
        "code": code, "product_name": name or f"Item {code} (FIXTURE)", "brands": brand,
        "countries_tags": ["en:united-states"], "ingredients_text_en": text}, is_fixture=True)


def test_fish_crab_shrimp_differ_by_school(conn):
    fish = food(conn, "195000000201", "Salmon, Salt.")
    crab = food(conn, "195000000218", "Crab Meat, Salt.")
    shrimp = food(conn, "195000000225", "Shrimp, Salt.")
    assert set(schools(conn, fish).values()) == {"no_issue_found"}
    c = schools(conn, crab)
    assert c["hanafi"] == "impermissible" and c["maliki"] == c["shafii"] == c["hanbali"] == "no_issue_found"
    s = schools(conn, shrimp)
    assert s["hanafi"] == "disputed" and s["shafii"] == "no_issue_found"
    r = q1(conn, "SELECT reasons FROM product_madhab_assessments WHERE product_id=%s AND school='hanafi'", crab)["reasons"]
    assert r[0]["rule_key"] == "shellfish_other" and r[0]["item"] == "Crab Meat"
    assert q1(conn, "SELECT ruleset_status FROM product_madhab_assessments WHERE product_id=%s LIMIT 1", crab)["ruleset_status"] == "draft"


def test_pork_gelatin_istihala_and_pigskin_shoe(conn):
    g = schools(conn, food(conn, "195000000232", "Sugar, Pork Gelatin, Citric Acid."))
    assert g["shafii"] == g["hanbali"] == "impermissible" and g["hanafi"] == g["maliki"] == "disputed"
    shoe = food(conn, "195000000249", "Upper: Pig suede, textile. Sole: Rubber.", site="openproductsfacts")
    assert set(schools(conn, shoe).values()) == {"impermissible"}
    leather = food(conn, "195000000256", "Upper: Cowhide leather. Sole: Rubber.", site="openproductsfacts")
    l = schools(conn, leather)
    assert l["hanafi"] == "no_issue_found" and l["hanbali"] == "disputed"


def test_alcohol_horse_carmine_and_medicine_necessity(conn):
    a = schools(conn, food(conn, "195000000263", "Water, Sugar, Vanilla Extract."))
    assert a["hanafi"] == "permissible_conditional" and a["shafii"] == "disputed"
    w = schools(conn, food(conn, "195000000270", "Beef Broth, Red Wine, Salt."))
    assert set(w.values()) == {"impermissible"}
    hp = food(conn, "195000000287", "Horse Meat, Salt.")
    h = schools(conn, hp)
    assert h["hanafi"] == h["shafii"] == "doubtful"        # slaughter unverified outranks 'disliked'
    hr = q1(conn, "SELECT reasons FROM product_madhab_assessments WHERE product_id=%s AND school='hanafi'", hp)["reasons"]
    assert {(r["rule_key"], r["position"]) for r in hr} == {("equine", "disliked"), ("slaughter_unverified", "doubtful")}
    c = schools(conn, food(conn, "195000000294", "Sugar, Carmine, Pectin."))
    assert c["maliki"] == "permissible_conditional" and c["hanafi"] == "impermissible"
    from test_concerns import SPL_VACCINE
    [vac] = dailymed.ingest_spl(conn, SPL_VACCINE, is_fixture=True)
    v = schools(conn, vac)
    assert set(v.values()) <= {"impermissible_unless_necessity", "disputed"}


def test_halal_certificate_clears_slaughter_doubt(conn):
    pid = food(conn, "195000000300", "Chicken, Water, Salt.", brand="Fixture Halal Meats")
    assert set(schools(conn, pid).values()) == {"doubtful"}
    gtin = q1(conn, "SELECT value FROM product_identifiers WHERE product_id=%s AND scheme='gtin'", pid)["value"]
    with conn.transaction():
        imports.import_halal_certificate(conn, {"issuer": "Fixture Certifier", "certificate_number": "FC-1",
                                                "holder": "Fixture Halal Meats LLC", "status": "Active",
                                                "verification_url": "https://fixture.example/c", "products": [{"gtin": gtin}],
                                                "expires_at": str(dt.date.today() + dt.timedelta(days=60))}, is_fixture=True)
    assert set(schools(conn, pid).values()) == {"certified_halal"}


def test_approve_ruleset(conn):
    from afia_ingest.madhab import approve
    pid = food(conn, "195000000317", "Salmon, Salt.")
    approve(conn, "Fixture Scholar")
    assert q1(conn, "SELECT concerns_dirty FROM products WHERE id=%s", pid)["concerns_dirty"]
    schools(conn, pid)
    assert q1(conn, "SELECT ruleset_status FROM product_madhab_assessments WHERE product_id=%s LIMIT 1", pid)["ruleset_status"] == "approved"


def test_company_profiles_pork_history_and_certs(conn):
    p1 = food(conn, "195000000324", "Sugar, Gelatin (Pork).", brand="Fixture Candy Co")
    food(conn, "195000000324", "Sugar, Pectin.", brand="Fixture Candy Co")          # reformulated: pork is history only
    food(conn, "195000000331", "Water, Rum, Sugar.", brand="Fixture Candy Co")
    with conn.transaction():
        imports.import_halal_certificate(conn, {"issuer": "Fixture HMS", "certificate_number": "X1", "holder": "Fixture Grill LLC",
                                                "status": "Certified", "products": []}, is_fixture=True)
    for pid in [r["id"] for r in conn.execute("SELECT id FROM products").fetchall()]:
        refresh_product(conn, str(pid))
    refresh_companies(conn)
    cp = q1(conn, """SELECT cp.* FROM company_profiles cp JOIN companies c ON c.id=cp.company_id
                     WHERE c.name_key='fixture candy'""")
    assert cp["pork_history"] == 1 and cp["products_pork_stated"] == 0 and cp["alcohol_history"] == 1
    assert cp["products_total"] == 2 and cp["first_pork_seen"] is not None
    g = q1(conn, """SELECT cp.* FROM company_profiles cp JOIN companies c ON c.id=cp.company_id
                    WHERE c.name_key='fixture grill'""")
    assert g["halal_certs_active"] == 1 and g["certifiers"] == ["Fixture HMS"]


def test_menu_document_and_page(conn, fx):
    text = ("Signature Burger (Double)\nINGREDIENTS: Burger (beef, salt, sugar, natural flavors)\n\n"
            "Bacon Burger\nINGREDIENTS: Beef, salt, Bacon (cured with water, salt), sugar.\n")
    with conn.transaction():
        obs = store.observe(conn, "restaurant_menus", "doc", {"t": 1}, is_fixture=True)
        for item, ing in restaurants.split_document(text):
            restaurants.store_menu_item(conn, "Fixture Chicken", item, ing, source_url="https://fixture.example/doc.pdf",
                                        observation_id=obs, is_fixture=True)
    bacon = store.find_product(conn, "menu_item", "fixture-chicken:bacon-burger", "US")
    burger = store.find_product(conn, "menu_item", "fixture-chicken:signature-burger-double", "US")
    assert bacon and burger and bacon != burger
    assert q1(conn, "SELECT product_kind FROM products WHERE id=%s", bacon)["product_kind"] == "menu_item"
    b = schools(conn, bacon)
    assert set(b.values()) == {"impermissible"}
    assert set(schools(conn, burger).values()) == {"doubtful"}     # beef, no certificate
    assert q1(conn, "SELECT count(*) n FROM restaurant_chains WHERE name='Fixture Chicken'")["n"] == 1


def test_certifier_directory_creates_halal_companies(conn, fx, tmp_path):
    page = ("Certified\nRestaurants\nHalal Express Fixture\n17W731 Roosevelt Rd. Oakbrook, Terrace, IL - 60181\n"
            "City Oakbrook Terrace\nState Illinois\nExpire at Dec 31, 2026\nProducts: Chicken Lamb Goat Beef\nCertified\n")
    fx.routes[r"https://fixture.example/certified"] = "dir.html"
    (tmp_path / "x").write_text("")
    import pathlib
    (pathlib.Path(fx.root) / "dir.html").write_text(f"<html><body><pre>{page}</pre></body></html>")
    try:
        queue.enqueue(conn, "certifier.directory_page", "d", {"url": "https://fixture.example/certified", "issuer": "Fixture HMS"})
        drain(conn, ctx_factory=fx.ctx)
    finally:
        (pathlib.Path(fx.root) / "dir.html").unlink()
    c = q1(conn, "SELECT * FROM certifications WHERE holder='Halal Express Fixture'")
    assert c and str(c["expires_at"]) == "2026-12-31" and c["scope_text"] == "Chicken Lamb Goat Beef"
    refresh_companies(conn)
    assert q1(conn, """SELECT halal_certs_active FROM company_profiles cp JOIN companies c ON c.id=cp.company_id
                       WHERE c.name='Halal Express Fixture'""")["halal_certs_active"] == (1 if dt.date.today() <= dt.date(2026, 12, 31) else 0)


def test_daily_report_counts_and_first_last(conn):
    from afia_ingest.reports import build_report, render_text
    a = food(conn, "195000000348", "Sugar, Gelatin (Pork).", name="First Fixture")
    b = food(conn, "195000000355", "Water, Salt.", name="Last Fixture")
    conn.execute("UPDATE products SET is_fixture=false")       # report ignores fixtures; simulate real rows
    for pid in (a, b):
        refresh_product(conn, pid)
    today = dt.datetime.now(__import__("afia_ingest.reports", fromlist=["TZ"]).TZ).date()
    body = build_report(conn, today)
    assert body["products_new_total"] == 2
    assert body["first_product"]["name"] == "First Fixture" and body["last_product"]["name"] == "Last Fixture"
    assert body["first_product"]["four_schools"]["shafii"] == "impermissible"
    text = render_text(body)
    assert "FIRST product of the day" in text and "Gelatin (Pork)" in text
    queue.enqueue(conn, "report.daily", "r", {"date": today.isoformat()})
    from afia_ingest.fixtures import FixtureFetcher
    drain(conn, ctx_factory=FixtureFetcher().ctx)
    assert q1(conn, "SELECT delivered_to FROM daily_reports")["delivered_to"] == ["fixture"]
