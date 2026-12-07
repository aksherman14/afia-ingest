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


def test_unlabeled_lot_codes_and_trailing_percent(conn):
    from afia_ingest.adapters.notices import extract_lots, lot_scope
    t = "ZL3FHG (12.6 oz cans) ZL3FMH (12.6 oz cans) ZL3FRW (19.8 oz cans)"
    assert extract_lots(t) == ["ZL3FHG", "ZL3FMH", "ZL3FRW"] and lot_scope(extract_lots(t), t) == "listed_lots"
    assert lot_scope([], "Model 12AB34, Serial 99XY88") == "unknown"      # never assume every lot
    from afia_ingest.ingredients import parse_label
    it = parse_label("Casein hydrolysate (milk) (17%), Sugar.").ingredients[0]
    assert it.label_text == "Casein hydrolysate (milk) (17%)" and it.percent == 17.0 and not it.children


def test_reparse_malformed_rows(conn):
    pid = food(conn, "195000000331", "Casein hydrolysate (milk) (17%), Sugar.")
    fid = q1(conn, "SELECT id FROM formulations WHERE product_id=%s AND is_current", pid)["id"]
    # simulate a row stored by the old parser
    conn.execute("""INSERT INTO formulation_ingredients (formulation_id, position, label_text, normalized_name, role)
                    VALUES (%s, 9, 'MILK) (17%%', 'milk) (17%%', 'ingredient')""", (fid,))
    queue.enqueue(conn, "formulations.reparse_malformed", "formulations.reparse:t", {}, priority="gap")
    drain(conn, kinds=["formulations.reparse_malformed"])
    labels = [r["label_text"] for r in conn.execute(
        "SELECT label_text FROM formulation_ingredients WHERE formulation_id=%s ORDER BY position", (fid,))]
    assert labels == ["Casein hydrolysate (milk) (17%)", "Sugar"]
    open_gaps = q1(conn, "SELECT count(*) c FROM research_gaps WHERE product_id=%s AND status='open'", pid)["c"]
    unresolved = q1(conn, """SELECT count(*) c FROM ingredient_origin_evidence oe JOIN formulation_ingredients fi
                              ON fi.id=oe.formulation_ingredient_id WHERE fi.formulation_id=%s AND oe.origin_status='unresolved'""", fid)["c"]
    assert open_gaps >= unresolved
    assert q1(conn, "SELECT ingredients_text FROM formulations WHERE id=%s", fid)["ingredients_text"].startswith("Casein")


def test_declared_plant_origin_is_not_animal(conn):
    pid = food(conn, "195000000348", "Vegetable oil (palm olein, coconut oil, soy oil), Sugar.")
    rows = conn.execute(
        """SELECT fi.label_text, oe.animal_derived FROM formulations f JOIN formulation_ingredients fi ON fi.formulation_id=f.id
             JOIN ingredient_origin_evidence oe ON oe.formulation_ingredient_id=fi.id WHERE f.product_id=%s""", (pid,)).fetchall()
    assert rows and not any(r["animal_derived"] for r in rows)
    # a label scanned under the old pattern version is corrected by the rescan
    conn.execute("""UPDATE ingredient_origin_evidence SET animal_derived=true, material_kind='derivative'
                     WHERE formulation_ingredient_id IN (SELECT fi.id FROM formulations f JOIN formulation_ingredients fi
                       ON fi.formulation_id=f.id WHERE f.product_id=%s)""", (pid,))
    conn.execute("UPDATE formulations SET animal_scan_version=1 WHERE product_id=%s", (pid,))
    queue.enqueue(conn, "animal.rescan", "animal.rescan:t", {}, priority="refresh")
    drain(conn, kinds=["animal.rescan"])
    rows = conn.execute(
        """SELECT oe.animal_derived, oe.origin_value FROM formulations f JOIN formulation_ingredients fi ON fi.formulation_id=f.id
             JOIN ingredient_origin_evidence oe ON oe.formulation_ingredient_id=fi.id WHERE f.product_id=%s""", (pid,)).fetchall()
    assert not any(r["animal_derived"] for r in rows) and {r["origin_value"] for r in rows} == {"plant"}


def test_validation_pass_runs_offline(conn, monkeypatch):
    """Smoke test: the pass completes and records a run even when sources are unreachable."""
    import afia_ingest.validate as v
    monkeypatch.setattr(v, "connect", lambda: conn)
    monkeypatch.setattr(v.Live, "get", lambda self, url, params=None: (0, {"error": "offline"}))
    food(conn, "195000000355", "Sugar, Whey (milk).")
    out = v.run(sample=5)
    assert out["run_id"] and "lookup" in out and out["lookup"]["cases"]["unknown"]["found"] is False
    assert out["propagation"]["replay_processed_item"]["duplicates_created"] is False
    assert q1(conn, "SELECT summary FROM validation_runs WHERE id=%s", out["run_id"])["summary"]


def test_rotation_reaches_a_starved_kind(conn):
    for i in range(50):
        queue.enqueue(conn, "off.product", f"off.product:rot{i}", {"barcode": "x"}, priority="gap")
    queue.enqueue(conn, "dm.spl", "dm.spl:rot", {"setid": "x"}, priority="refresh")
    kinds = queue.ready_kinds(conn, "enrich")
    assert "dm.spl" in kinds and "off.product" in kinds
    job = queue.claim(conn, lane="enrich", prefer_kind="dm.spl")
    assert job["kind"] == "dm.spl"


def test_notice_names_are_clean_and_repairable(conn):
    from afia_ingest.adapters.notices import notice_display_name
    assert notice_display_name("Acme Oats 12 oz. UPC 0 12345 67890 5, Lot 24A1") == "Acme Oats 12 oz"
    rec = {"recall_number": "F-9998-2026", "status": "Ongoing", "classification": "Class II", "reason_for_recall": "x",
           "recalling_firm": "Acme", "report_date": "20261201",
           "product_description": "Acme Oats 12 oz UPC 0 12345 67890 5 " + "detail " * 60, "code_info": ""}
    nid = notices.ingest_fda_enforcement(conn, rec, "food", is_fixture=True)
    pid = q1(conn, "SELECT product_id FROM notice_product_links WHERE notice_id=%s", nid)["product_id"]
    assert q1(conn, "SELECT canonical_name FROM products WHERE id=%s", pid)["canonical_name"] == "Acme Oats 12 oz"
    # an old-style name (first 300 characters of the description) is repaired by the job
    conn.execute("UPDATE products SET canonical_name=left(%s,300) WHERE id=%s", (rec["product_description"], pid))
    queue.enqueue(conn, "notice.names", "notice.names:t", {}, priority="gap")
    drain(conn, kinds=["notice.names"])
    assert q1(conn, "SELECT canonical_name FROM products WHERE id=%s", pid)["canonical_name"] == "Acme Oats 12 oz"
