"""afia-ingest command line.

  python -m afia_ingest migrate                 # schema + source registry
  python -m afia_ingest run [--concurrency 8]   # workers + scheduler, runs until stopped
  python -m afia_ingest run --no-scheduler --kinds fda.enforcement,fsis.recalls
  python -m afia_ingest schedule                # enqueue due periodic jobs once
  python -m afia_ingest enqueue off.product '{"barcode":"00850027880003"}' --priority gap
  python -m afia_ingest drain [--fixtures]      # run until queue empty (staging)
  python -m afia_ingest status                  # freshness, queues, coverage, review backlog
  python -m afia_ingest lookup <gtin|isbn|ndc>  # show stored record + evidence
  python -m afia_ingest import <type> <file>    # halal-cert | decision | statement | review | age | note
                                                # | plu-csv | oid-csv | pdp-csv | pur-csv | trace | finding
  python -m afia_ingest retry-dead [kind]
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import sys

from . import queue, store
from .config import settings
from .db import connect, migrate
from .sources import seed_sources


def cmd_status(conn):
    def show(title, rows):
        print(f"\n== {title}")
        for r in rows:
            print("  " + " | ".join(f"{k}={v}" for k, v in r.items()))
    show("source freshness", conn.execute(
        "SELECT source_id, scope, last_success_at, age, items_last_run, left(last_error,80) AS err FROM v_source_freshness WHERE scope IS NOT NULL ORDER BY source_id"))
    show("queues", conn.execute("SELECT * FROM v_queue_health ORDER BY kind, status"))
    show("catalog coverage", conn.execute("SELECT * FROM v_catalog_coverage"))
    show("notices", conn.execute(
        "SELECT authority, notice_type, count(*) n, count(*) FILTER (WHERE is_open) open FROM notices GROUP BY 1,2"))
    show("exact-match rate (notice items)", conn.execute(
        """SELECT count(*) items, count(*) FILTER (WHERE EXISTS (SELECT 1 FROM notice_product_links l WHERE l.affected_item_id=i.id)) linked
             FROM notice_affected_items i"""))
    show("open research gaps", conn.execute(
        "SELECT split_part(field, ':', 1) AS field, count(*) FROM research_gaps WHERE status='open' GROUP BY 1"))
    show("review queue", conn.execute("SELECT item_type, count(*) FROM review_queue WHERE status='open' GROUP BY 1"))
    show("dead letters", conn.execute(
        "SELECT kind, count(*), max(left(last_error,100)) AS sample FROM jobs WHERE status='dead' GROUP BY 1"))
    show("AI spend today", conn.execute("SELECT COALESCE(sum(usd_estimate),0) AS usd FROM model_usage WHERE day=current_date"))


def cmd_lookup(conn, ident):
    from .identifiers import InvalidIdentifier, normalize_gtin, normalize_isbn, normalize_ndc, normalize_plu
    cands = []
    for scheme, fn in (("isbn13", normalize_isbn), ("gtin", normalize_gtin), ("plu", normalize_plu)):
        try:
            cands.append((scheme, fn(ident)))
        except InvalidIdentifier:
            pass
    try:
        cands.append(normalize_ndc(ident))
    except InvalidIdentifier:
        pass
    for scheme, value in cands:
        pid = store.find_product(conn, scheme, value)
        if pid:
            rec = conn.execute("SELECT * FROM v_product_current WHERE id=%s", (pid,)).fetchone()
            out = {"product": rec,
                   "allergens": conn.execute("""SELECT a.statement_kind, a.original_text, a.statement_text FROM allergen_statements a
                       JOIN formulations f ON f.id=a.formulation_id WHERE f.product_id=%s AND f.is_current""", (pid,)).fetchall(),
                   "halal_evidence": conn.execute("SELECT * FROM v_halal_evidence WHERE product_id=%s AND origin_status IS NOT NULL", (pid,)).fetchall(),
                   "notices": conn.execute("""SELECT n.authority, n.official_id, n.status, n.reason, l.lot_constraints, l.verification_state
                       FROM notice_product_links l JOIN notices n ON n.id=l.notice_id WHERE l.product_id=%s""", (pid,)).fetchall(),
                   "label_claims": conn.execute("SELECT claim_type, label_wording, label_category, certification_id FROM label_claims WHERE product_id=%s", (pid,)).fetchall(),
                   "claims": conn.execute("SELECT field, left(original_value,120) v, source_id, verification_state FROM claims WHERE subject_id=%s", (pid,)).fetchall(),
                   "madhab": conn.execute("SELECT school, position, reasons FROM product_madhab_assessments WHERE product_id=%s ORDER BY school", (pid,)).fetchall(),
                   "concerns": conn.execute("SELECT concern_code, level, opinion_note, evidence FROM v_product_concerns WHERE product_id=%s", (pid,)).fetchall(),
                   "gaps": conn.execute("SELECT field, status, attempts, next_retry_at FROM research_gaps WHERE product_id=%s", (pid,)).fetchall()}
            print(json.dumps(out, indent=2, default=str))
            return
    print("not found:", cands)


def cmd_import(conn, typ, path):
    from .adapters import collectors, imports, produce
    fx = settings.env != "production" and "fixture" in path
    if typ.endswith("-csv"):
        rows = list(csv.DictReader(open(path, encoding="utf-8-sig")))
        fn = {"plu-csv": lambda r: produce.ingest_plu_row(conn, r, is_fixture=fx),
              "oid-csv": lambda r: produce.ingest_oid_row(conn, r, is_fixture=fx),
              "pdp-csv": lambda r: produce.ingest_pdp_result(conn, r, is_fixture=fx),
              "pur-csv": lambda r: produce.ingest_pur_record(conn, r, is_fixture=fx),
              "vaccine-excipients-csv": lambda r: collectors.import_reference_excipients(conn, r)}[typ]
        for r in rows:
            fn(r)
        print(f"imported {len(rows)} rows")
        return
    items = json.load(open(path))
    items = items if isinstance(items, list) else [items]
    fn = {"halal-cert": lambda d: imports.import_halal_certificate(conn, d, is_fixture=fx),
          "decision": lambda d: imports.import_reviewer_decision(conn, d),
          "statement": lambda d: imports.import_manufacturer_statement(conn, d),
          "review": lambda d: imports.import_book_review(conn, d),
          "age": lambda d: imports.import_age_guidance(conn, d),
          "note": lambda d: imports.import_content_note(conn, d),
          "trace": lambda d: produce.ingest_traceability(conn, d, source_id=d.get("source_id", "manufacturer_web"), is_fixture=fx),
          "finding": lambda d: produce.store_health_finding(conn, d),
          "brand-statement": lambda d: collectors.store_brand_statement(conn, d["brand"], d, source_url=d["source_url"],
                                                                        published_at=d.get("published_at"),
                                                                        extraction_method="manual"),
          "halal-status": lambda d: collectors.apply_certificate_status(conn, d)}[typ]
    for d in items:
        with conn.transaction():
            fn(d)
    print(f"imported {len(items)} records")


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    ap = argparse.ArgumentParser(prog="afia_ingest")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("migrate")
    r = sub.add_parser("run")
    r.add_argument("--concurrency", type=int, default=settings.worker_concurrency)
    r.add_argument("--kinds")
    r.add_argument("--no-scheduler", action="store_true")
    sub.add_parser("schedule")
    sub.add_parser("coverage")
    va = sub.add_parser("validate"); va.add_argument("--sample", type=int, default=150)
    e = sub.add_parser("enqueue")
    e.add_argument("kind"); e.add_argument("payload", nargs="?", default="{}")
    e.add_argument("--priority", default="gap"); e.add_argument("--key")
    d = sub.add_parser("drain")
    d.add_argument("--fixtures", action="store_true"); d.add_argument("--kinds")
    sub.add_parser("status")
    sub.add_parser("health")
    rp = sub.add_parser("report"); rp.add_argument("date", nargs="?")
    lk = sub.add_parser("lookup"); lk.add_argument("ident")
    im = sub.add_parser("import"); im.add_argument("type"); im.add_argument("file")
    rd = sub.add_parser("retry-dead"); rd.add_argument("kind", nargs="?")
    md = sub.add_parser("madhab"); md.add_argument("action", choices=["approve", "show"]); md.add_argument("--by")
    ph = sub.add_parser("photo"); ph.add_argument("action", choices=["accept", "reject", "list"])
    ph.add_argument("submission_id", nargs="?", type=int); ph.add_argument("--reviewer")
    a = ap.parse_args(argv)

    conn = connect()
    if a.cmd == "migrate":
        from .concerns import seed_categories
        from .madhab import seed_ruleset
        print("applied:", migrate(conn)); seed_sources(conn); seed_categories(conn); seed_ruleset(conn)
        print("sources, categories and madhab ruleset seeded")
        from . import queue as _q
        if _q.enqueue(conn, "allergens.derive", "allergens.derive:v1", {}, priority="gap", once=True):
            print("queued: allergens named in ingredients (backfill)")
        if _q.enqueue(conn, "notice.lots", "notice.lots:v2", {}, priority="notice", once=True):
            print("queued: re-read recall lot codes")
        if _q.enqueue(conn, "formulations.reparse_malformed", "formulations.reparse:v1", {}, priority="gap", once=True):
            print("queued: re-parse labels affected by the percentage parsing bug")
        _q.enqueue(conn, "gaps.reopen_orphans", "gaps.reopen_orphans:v1", {}, priority="gap", once=True)
        _q.enqueue(conn, "notice.names", "notice.names:v1", {}, priority="gap", once=True)
        _q.enqueue(conn, "formulations.reparse_malformed", "formulations.reparse:v2", {}, priority="gap", once=True)
        if _q.enqueue(conn, "allergens.derive", "allergens.derive:v2", {}, priority="gap", once=True):
            print("queued: re-derive listed allergens after parser fix")
        # Dec 16: bulk sources and crawl hygiene (each runs once; later releases come from the schedule).
        if _q.enqueue(conn, "crawl.cleanup", "crawl.cleanup:v1", {}, priority="gap", once=True):
            print("queued: skip non-US pages, block hosts that refuse access")
        if _q.enqueue(conn, "drug.size_repair", "drug.size_repair:v1", {}, priority="gap", once=True):
            print("queued: move drug package types out of the size field")
        # The four exports run one after another (each queues the next when it finishes).
        if _q.enqueue(conn, "off.dump", "off.dump:openfoodfacts:v1", {"site": "openfoodfacts"},
                      priority="discovery", once=True):
            print("queued: full export imports (Open Food Facts, then Beauty, Pet Food, Products)")
        if _q.enqueue(conn, "fdc.bulk", "fdc.bulk", {}, priority="discovery"):
            print("queued: USDA Branded Foods release import")
        if _q.enqueue(conn, "dsld.scan", "dsld.scan:1", {"start": 1}, priority="discovery", once=True):
            print("queued: NIH supplement label scan")
        if _q.enqueue(conn, "ttb.permittees", "ttb.permittees", {}, priority="refresh"):
            print("queued: TTB alcohol permit holders")
    elif a.cmd == "run":
        from .workers import Runtime
        Runtime(a.concurrency, a.kinds.split(",") if a.kinds else None, not a.no_scheduler).run()
    elif a.cmd == "schedule":
        from .workers import schedule_once
        print("enqueued:", schedule_once(conn))
    elif a.cmd == "enqueue":
        payload = json.loads(a.payload)
        key = a.key or f"{a.kind}:{json.dumps(payload, sort_keys=True)}"
        print(queue.enqueue(conn, a.kind, key, payload, priority=a.priority))
    elif a.cmd == "drain":
        from .workers import drain
        factory = None
        if a.fixtures:
            from .fixtures import FixtureFetcher
            factory = FixtureFetcher().ctx
        print(drain(conn, ctx_factory=factory, kinds=a.kinds.split(",") if a.kinds else None))
    elif a.cmd == "health":
        ok = conn.execute("SELECT count(*) n FROM worker_health WHERE last_beat > now() - interval '5 minutes'").fetchone()["n"]
        sys.exit(0 if ok else 1)
    elif a.cmd == "report":
        import datetime as _dt
        from .reports import build_report, render_text
        d = _dt.date.fromisoformat(a.date) if a.date else _dt.date.today() - _dt.timedelta(days=1)
        print(render_text(build_report(conn, d)))
    elif a.cmd == "status":
        cmd_status(conn)
    elif a.cmd == "validate":
        from .validate import main as vmain
        vmain(a.sample)
    elif a.cmd == "coverage":
        from .coverage import coverage_report
        for name, rows in coverage_report(conn).items():
            print(f"== {name}")
            for r in rows:
                print("  " + " | ".join(f"{k}={v}" for k, v in r.items()))
    elif a.cmd == "lookup":
        cmd_lookup(conn, a.ident)
    elif a.cmd == "import":
        cmd_import(conn, a.type, a.file)
    elif a.cmd == "madhab":
        from .madhab import approve
        if a.action == "approve":
            if not a.by:
                sys.exit("--by NAME is required (the approving scholar)")
            approve(conn, a.by); print("ruleset approved by", a.by)
        else:
            for r in conn.execute("SELECT rule_key, school, position, summary FROM madhab_rules ORDER BY rule_key, school"):
                print(f"{r['rule_key']:28} {r['school']:8} {r['position']:32} {r['summary']}")
    elif a.cmd == "photo":
        from .adapters import collectors
        if a.action == "list":
            for r in conn.execute("SELECT id, scanned_code, image_url, status, transcription FROM label_submissions WHERE status IN ('pending','transcribed') ORDER BY id"):
                print(json.dumps(r, default=str))
        elif not a.reviewer:
            sys.exit("--reviewer is required")
        elif a.action == "accept":
            print("formulation:", collectors.accept_submission(conn, a.submission_id, a.reviewer))
        else:
            collectors.reject_submission(conn, a.submission_id, a.reviewer); print("rejected")
    elif a.cmd == "retry-dead":
        print("requeued:", queue.retry_dead(conn, a.kind))


if __name__ == "__main__":
    sys.exit(main())
