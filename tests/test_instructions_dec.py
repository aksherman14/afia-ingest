"""Operator instructions (Dec 2026): allergens named in ingredients, recall match levels, field status,
work lanes, coverage report."""
from afia_ingest import queue
from afia_ingest.adapters import notices, openfoodfacts
from afia_ingest.coverage import coverage_report
from afia_ingest.workers import drain


def q1(conn, sql, *a):
    return conn.execute(sql, a).fetchone()


def food(conn, code, text):
    return openfoodfacts.ingest_off_product(conn, "openfoodfacts", {
        "code": code, "product_name": f"Formula {code} (FIXTURE)", "brands": "Fixture Co",
        "countries_tags": ["en:united-states"], "ingredients_text_en": text}, is_fixture=True)


def test_milk_listed_in_ingredients_without_contains_statement(conn):
    pid = food(conn, "195000000300",
               "Corn syrup solids (47%), Vegetable oil (palm olein, coconut oil, soy oil), "
               "Casein hydrolysate (milk) (17%), Modified corn starch.")
    rows = conn.execute(
        """SELECT a.statement_kind, a.allergen, a.original_text FROM allergen_statements a
             JOIN formulations f ON f.id=a.formulation_id WHERE f.product_id=%s""", (pid,)).fetchall()
    listed = {(r["allergen"]) for r in rows if r["statement_kind"] == "listed_in_ingredients"}
    assert "milk" in listed and "soy" in listed
    assert "tree nuts" not in listed            # coconut is not evidence of a tree-nut allergen
    assert not [r for r in rows if r["statement_kind"] == "contains"]   # no invented "Contains" statement
    st = q1(conn, "SELECT allergens_status, ingredients_status FROM v_product_field_status WHERE product_id=%s", pid)
    assert st["allergens_status"] == "partial"


def test_backfill_is_idempotent(conn):
    pid = food(conn, "195000000317", "Whey (milk), Sugar, Wheat flour.")
    conn.execute("DELETE FROM allergen_statements WHERE statement_kind='listed_in_ingredients'")
    queue.enqueue(conn, "allergens.derive", "allergens.derive:t", {}, priority="gap")
    drain(conn, kinds=["allergens.derive"])
    queue.enqueue(conn, "allergens.derive", "allergens.derive:t2", {}, priority="gap")
    drain(conn, kinds=["allergens.derive"])
    n = q1(conn, """SELECT count(*) c FROM allergen_statements a JOIN formulations f ON f.id=a.formulation_id
                     WHERE f.product_id=%s AND statement_kind='listed_in_ingredients'""", pid)["c"]
    assert n == 2      # milk (whey), wheat — once each


def test_recall_match_level_and_lot_scope(conn):
    rec = {"recall_number": "F-9999-2026", "status": "Ongoing", "classification": "Class II",
           "reason_for_recall": "Fixture recall", "recalling_firm": "Fixture Co", "report_date": "20261201",
           "product_description": "Fixture Cereal 12 oz UPC 0 12345 67890 5",
           "code_info": "Lot 24A1, 24A2 Best By 01/2027"}
    nid = notices.ingest_fda_enforcement(conn, rec, "food", is_fixture=True)
    link = q1(conn, "SELECT match_level, lot_scope, lot_constraints FROM notice_product_links WHERE notice_id=%s", nid)
    assert link["match_level"] == "confirmed_product"           # barcode identifies the product, not the package
    assert link["lot_scope"] == "listed_lots" and "24A1" in link["lot_constraints"]
    assert q1(conn, "SELECT status_checked_at FROM notices WHERE id=%s", nid)["status_checked_at"] is not None


def test_lanes_do_not_starve_scoring(conn):
    for i in range(30):
        queue.enqueue(conn, "off.product", f"off.product:lane{i}", {"barcode": "x"}, priority="gap")
    queue.enqueue(conn, "concerns.refresh", "concerns.refresh:lane", {}, priority="gap")
    job = queue.claim(conn, lane="assess")
    assert job["kind"] == "concerns.refresh"
    assert queue.lane_for(0, 6) == "assess" and queue.lane_for(1, 6) == "notice"
    assert {queue.lane_for(i, 6) for i in range(2, 6)} == {"enrich", "discover"}
    assert queue.lane_for(0, 1) is None


def test_coverage_report_sections(conn):
    food(conn, "195000000324", "Sugar, Salt.")
    rep = coverage_report(conn)
    assert set(rep) >= {"catalog", "fields", "recalls", "queue", "quality"}
    assert not any("error" in (rows[0] if rows else {}) for rows in rep.values())
