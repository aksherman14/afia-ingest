"""Scheduler and worker runtime.

  scheduler  - enqueues periodic jobs (notices first), sweeps research gaps,
               reaps expired leases. Safe to run on several replicas (dedupe keys).
  worker     - N threads, each claiming jobs with SKIP LOCKED and its own connection.
"""
from __future__ import annotations

import logging
import signal
import threading
import time
import traceback

from . import queue, store
from .config import settings
from .db import connect
from .http import NotFound, PermanentError, RetryableError
from .registry import HANDLERS, Ctx, handler
from .sources import credentials_ok

# Import adapters so their handlers register.
from .adapters import ai, books, bulk, collectors, dailymed, dsld, fdc, identity, notices, openfoodfacts, produce, restaurants, ttb  # noqa: F401
from . import companies  # noqa: F401
from . import concerns  # noqa: F401
from . import coverage  # noqa: F401

log = logging.getLogger("afia.worker")

# kind, dedupe key, payload, priority, interval seconds, required source
PERIODIC = [
    ("fda.enforcement", "fda.enforcement:food", {"category": "food"}, "notice", 1800, "openfda_enforcement"),
    ("fda.enforcement", "fda.enforcement:drug", {"category": "drug"}, "notice", 1800, "openfda_enforcement"),
    ("fda.enforcement", "fda.enforcement:device", {"category": "device"}, "notice", 3600, "openfda_enforcement"),
    ("fsis.recalls", "fsis.recalls", {}, "notice", 1800, "fsis_recalls"),
    ("cpsc.recalls", "cpsc.recalls", {}, "notice", 3600, "cpsc_recalls"),
    ("dm.updates", "dm.updates", {}, "refresh", 3600 * 6, "dailymed"),
    ("off.delta", "off.delta", {}, "refresh", 3600 * 6, "openfoodfacts"),
    ("gap.sweep", "gap.sweep", {}, "gap", 900, None),
    ("discovery.plan", "discovery.plan", {}, "discovery", 3600 * 24, None),
    ("animal.rescan", "animal.rescan", {}, "refresh", 3600 * 6, None),
    ("concerns.refresh", "concerns.refresh", {}, "gap", 300, None),
    ("concerns.daily", "concerns.daily", {}, "refresh", 3600 * 24, None),
    ("companies.refresh", "companies.refresh", {}, "refresh", 3600 * 24, None),
    # Bulk releases: each checks for a newer file and imports it once.
    ("fdc.bulk", "fdc.bulk", {}, "discovery", 3600 * 24 * 7, "usda_fdc"),
    ("ttb.permittees", "ttb.permittees", {}, "refresh", 3600 * 24 * 7, "ttb_permittees"),
]

# Broad discovery seeds; expanded continuously by brand/category coverage.
DISCOVERY_CATEGORIES = ["en:beverages", "en:snacks", "en:candies", "en:breakfast-cereals", "en:dairies",
                        "en:frozen-foods", "en:meats", "en:breads", "en:sauces", "en:dietary-supplements",
                        "en:baby-foods", "en:cheeses", "en:yogurts", "en:chips-and-fries", "en:cookies"]
BOOK_SUBJECTS = ["islam", "muslims", "juvenile_fiction", "children's_stories", "picture_books", "young_adult_fiction",
                 "prophets", "arabic_language", "quran", "ramadan"]


def schedule_once(conn) -> int:
    n = 0
    for kind, key, payload, pr, interval, src in PERIODIC:
        if src:
            row = conn.execute("SELECT enabled FROM sources WHERE id=%s", (src,)).fetchone()
            if not row or not row["enabled"] or not credentials_ok(src):
                continue
        last = conn.execute(
            """SELECT max(COALESCE(finished_at, created_at)) AS t FROM jobs
                WHERE dedupe_key=%s AND status IN ('succeeded','dead')""", (key,)).fetchone()["t"]
        due = conn.execute("SELECT %s::timestamptz IS NULL OR %s::timestamptz < now() - make_interval(secs => %s) AS due",
                           (last, last, interval)).fetchone()["due"]
        if due and queue.enqueue(conn, kind, key, payload, priority=pr):
            n += 1
    from .reports import due_report_date
    d = due_report_date()
    if d and queue.enqueue(conn, "report.daily", f"report.daily:{d}", {"date": d.isoformat()}, priority="maintenance",
                           once=True):
        n += 1
    n += queue.reap_expired_leases(conn)
    return n


@handler("gap.sweep")
def h_gap_sweep(ctx: Ctx):
    """Route open, due research gaps to the sources that could fill them."""
    gaps = ctx.conn.execute(
        """SELECT g.*, (SELECT value FROM product_identifiers i WHERE i.product_id=g.product_id AND i.scheme='gtin' LIMIT 1) AS gtin,
                  (SELECT value FROM product_identifiers i WHERE i.product_id=g.product_id AND i.scheme='isbn13' LIMIT 1) AS isbn
             FROM research_gaps g WHERE status='open' AND next_retry_at <= now()
            ORDER BY priority, next_retry_at LIMIT 500""").fetchall()
    for g in gaps:
        pid, field = str(g["product_id"]), g["field"]
        checked = {c.get("source") for c in g["sources_checked"]}
        routed = False
        if field == "ingredients" and g["gtin"]:
            for site in ("openfoodfacts", "openbeautyfacts", "openproductsfacts"):
                if site not in checked:
                    routed |= bool(ctx.enqueue("off.product", f"off.product:{site}:{g['gtin']}",
                                               {"barcode": g["gtin"], "site": site}, priority="gap"))
                    break
            if credentials_ok("usda_fdc") and "usda_fdc" not in checked:
                routed |= bool(ctx.enqueue("fdc.gtin", f"fdc.gtin:{g['gtin']}", {"gtin": g["gtin"]}, priority="gap"))
        if g["gtin"] and field in ("ingredients", "materials") and not ctx.conn.execute(
                "SELECT 1 FROM claims WHERE subject_type='product' AND subject_id=%s AND field='barcode_db_record'",
                (pid,)).fetchone() and ctx.conn.execute(
                "SELECT 1 FROM products WHERE id=%s AND product_kind IN ('unknown','consumer_good','apparel','footwear','accessory')",
                (pid,)).fetchone():
            routed |= bool(ctx.enqueue("upc.lookup", f"upc.lookup:{g['gtin']}", {"gtin": g["gtin"]}, priority="gap"))
        if field == "age_guidance" and g["isbn"] and (ctx.conn.execute(
                "SELECT enabled FROM sources WHERE id='openlibrary'").fetchone() or {}).get("enabled"):
            routed |= bool(ctx.enqueue("book.isbn", f"book.isbn:{g['isbn']}", {"isbn": g["isbn"]}, priority="gap"))
        if not routed:
            # Nothing automated left to try (e.g. ingredient origin): back off and keep it open.
            store.record_check(ctx.conn, pid, field, "automated_sources",
                               "no further automated source; awaiting manufacturer/certifier evidence",
                               retry_in_hours=24 * 7)
        else:
            ctx.conn.execute("UPDATE research_gaps SET next_retry_at = now() + interval '6 hours' WHERE id=%s", (g["id"],))


@handler("discovery.plan")
def h_discovery_plan(ctx: Ctx):
    """Spread discovery across categories, prioritising where coverage is thinnest."""
    seen = {r["category"]: r["items_seen"] for r in ctx.conn.execute(
        "SELECT category, items_seen FROM coverage WHERE source_id='openfoodfacts'")}
    for cat in sorted(DISCOVERY_CATEGORIES, key=lambda c: seen.get(c, 0)):
        ctx.enqueue("off.discover", f"off.discover:openfoodfacts:{cat}:1",
                    {"site": "openfoodfacts", "categories_tags": cat, "page": 1}, priority="discovery")
    for cat in ("en:dog-food", "en:cat-food", "en:pet-treats"):
        ctx.enqueue("off.discover", f"off.discover:openpetfoodfacts:{cat}:1",
                    {"site": "openpetfoodfacts", "categories_tags": cat, "page": 1}, priority="discovery")
    # Seed lists (config/seeds.json): brand sites weekly, statement and certifier pages daily, bulk files monthly.
    import datetime
    from .adapters.bulk import SEEDS
    today = datetime.date.today()
    week, month = today.strftime("%G-W%V"), today.strftime("%Y-%m")
    for b in SEEDS["brand_sites"]:
        ctx.enqueue("site.crawl", f"site.crawl:{b['site']}:{week}", dict(b, max_pages=b.get("max_pages", 2000)),
                    priority="discovery", once=True)
    for b in SEEDS["brand_statement_pages"]:
        ctx.enqueue("brand.statement_page", f"brand.statement_page:{b['url']}:{today}", b, priority="refresh", once=True)
    for r in SEEDS.get("restaurants", []):
        if r.get("site"):
            ctx.enqueue("site.crawl", f"site.crawl:{r['site']}:{week}",
                        {"site": r["site"], "url_pattern": r.get("url_pattern", "/menu/|/product/|/food/"),
                         "kind": "menu_item", "brand": r["chain"], "max_pages": r.get("max_pages", 500)},
                        priority="discovery", once=True)
        for doc in r.get("documents", []):
            ctx.enqueue("restaurant.document", f"restaurant.document:{doc}:{week}",
                        {"url": doc, "chain": r["chain"], "website": r.get("site")}, priority="refresh", once=True)
    for c in SEEDS.get("certifier_directory_pages", []):
        ctx.enqueue("certifier.directory_page", f"certifier.directory_page:{c['url']}:{today}", c,
                    priority="refresh", once=True)
    for c in SEEDS["certifier_notice_pages"]:
        ctx.enqueue("certifier.notices_page", f"certifier.notices_page:{c['url']}:{today}", c, priority="refresh", once=True)
    bulk_cfg = SEEDS["bulk"]
    for y in range(today.year - 1 - bulk_cfg["pdp_years_back"], today.year):
        ctx.enqueue("pdp.year", f"pdp.year:{y}:{month}", {"year": y}, priority="refresh", once=True)
    for y in range(today.year - 2 - bulk_cfg["cdpr_years_back"], today.year - 1):
        ctx.enqueue("pur.year", f"pur.year:{y}:{month}", {"year": y}, priority="refresh", once=True)
    ctx.enqueue("cdc.excipients", f"cdc.excipients:{month}", {}, priority="refresh", once=True)
    if bulk_cfg.get("usda_oid_export_url"):
        ctx.enqueue("oid.import", f"oid.import:{month}", {"url": bulk_cfg["usda_oid_export_url"]}, priority="refresh", once=True)
    # Ownership for brands we hold but have not looked up.
    for r in ctx.conn.execute(
            """SELECT DISTINCT p.brand FROM products p WHERE p.brand IS NOT NULL AND NOT p.is_fixture
                 AND NOT EXISTS (SELECT 1 FROM brand_ownership b WHERE b.brand = lower(p.brand)) LIMIT 100"""):
        ctx.enqueue("wikidata.brand", f"wikidata.brand:{r['brand'].lower()}", {"brand": r["brand"]}, priority="discovery")
    for cat in ("en:shampoos", "en:toothpastes", "en:body-lotions", "en:soaps"):
        ctx.enqueue("off.discover", f"off.discover:openbeautyfacts:{cat}:1",
                    {"site": "openbeautyfacts", "categories_tags": cat, "page": 1}, priority="discovery")
    books_on = ctx.conn.execute("SELECT enabled FROM sources WHERE id='openlibrary'").fetchone()
    for s in (BOOK_SUBJECTS if books_on and books_on["enabled"] else []):
        ctx.enqueue("book.discover", f"book.discover:{s}:1", {"subject": s, "page": 1}, priority="discovery")
    if credentials_ok("usda_fdc"):
        ctx.enqueue("fdc.discover", "fdc.discover:*:1", {"query": "*", "page": 1}, priority="discovery")
    # Brands seen in catalog with few products -> deepen by brand.
    for r in ctx.conn.execute(
            """SELECT lower(brand) AS b FROM products WHERE brand IS NOT NULL AND NOT is_fixture
                GROUP BY 1 HAVING count(*) < 5 ORDER BY random() LIMIT 50"""):
        tag = r["b"].replace(" ", "-")
        ctx.enqueue("off.discover", f"off.discover:openfoodfacts:brand:{tag}:1",
                    {"site": "openfoodfacts", "brands_tags": tag, "page": 1}, priority="discovery")


@handler("animal.rescan")
def h_animal_rescan(ctx: Ctx):
    """Re-scan stored labels when the animal/ethanol patterns are updated."""
    from .animal import PATTERN_VERSION, scan_formulation
    rows = ctx.conn.execute(
        """SELECT id FROM formulations WHERE is_current
              AND (animal_scan_version IS NULL OR animal_scan_version < %s) ORDER BY id LIMIT 5000""",
        (PATTERN_VERSION,)).fetchall()
    for i, r in enumerate(rows):
        with ctx.conn.transaction():
            scan_formulation(ctx.conn, r["id"])
        if i % 200 == 0:
            ctx.heartbeat()
    if len(rows) == 5000:
        ctx.enqueue("animal.rescan", "animal.rescan:more", {}, priority="refresh")


def run_job(conn, job: dict, *, ctx_factory=None) -> str:
    fn = HANDLERS.get(job["kind"])
    if fn is None:
        queue.fail(conn, job, f"no handler for {job['kind']}", retryable=False)
        return "dead"
    ctx = ctx_factory(conn, job) if ctx_factory else Ctx(conn=conn, job=job)
    try:
        fn(ctx)
        queue.complete(conn, job["id"])
        return "ok"
    except RetryableError as e:
        queue.fail(conn, job, f"retryable: {e}", retry_after=e.retry_after)
    except (PermanentError, KeyError, ValueError) as e:
        queue.fail(conn, job, f"permanent: {e!r}", retryable=False)
    except NotFound as e:
        queue.fail(conn, job, f"not found: {e}", retryable=False)
    except Exception as e:  # unexpected: retry with backoff, then dead-letter
        log.error("job %s failed: %s", job["id"], traceback.format_exc())
        queue.fail(conn, job, f"error: {e!r}")
    return "failed"


def drain(conn, *, ctx_factory=None, max_jobs=10_000, kinds=None) -> dict:
    """Run until no job is ready (used by staging runs and tests)."""
    counts: dict[str, int] = {}
    for _ in range(max_jobs):
        job = queue.claim(conn, kinds, settings.lease_seconds)
        if not job:
            break
        r = run_job(conn, job, ctx_factory=ctx_factory)
        counts[r] = counts.get(r, 0) + 1
    return counts


MAX_JOB_SECONDS = {"off.dump": 36 * 3600, "fdc.bulk": 24 * 3600, "crawl.cleanup": 3 * 3600,
                   "drug.size_repair": 3 * 3600, "pdp.year": 8 * 3600, "pur.year": 8 * 3600, "off.delta_file": 6 * 3600, "animal.rescan": 6 * 3600,
                   "concerns.refresh": 6 * 3600, "companies.refresh": 3 * 3600}
DEFAULT_MAX_JOB_SECONDS = 2 * 3600
DB_BUDGET_GB = float(__import__("os").environ.get("DB_BUDGET_GB", "150"))
GROWTH_KINDS_PRIORITY = 70   # discovery jobs pause when the database is over budget


class Runtime:
    """Worker threads + scheduler + watchdog. Designed never to stop silently:
    every loop catches errors and reconnects; a job stuck past its time limit, or a worker
    thread that stops beating, makes the process exit so Docker restarts it and the job's
    lease returns it to the queue."""

    def __init__(self, concurrency: int, kinds: list[str] | None = None, with_scheduler: bool = True):
        self.concurrency, self.kinds, self.with_scheduler = concurrency, kinds, with_scheduler
        self.stop = threading.Event()
        self.current: dict[int, tuple[str, float]] = {}
        self.beats: dict[int, float] = {}
        self.pause_growth = False
        self.kind_cache: dict[str, tuple[float, list[str]]] = {}
        import socket
        import os
        self.host = f"{socket.gethostname()}:{os.getpid()}"

    def _next_kind(self, conn, lane, turn: int):
        """Round-robin over the kinds that have ready work in this lane (list refreshed each minute)."""
        if not lane:
            return None
        ts, kinds = self.kind_cache.get(lane, (0, []))
        if time.time() - ts > 60:
            kinds = queue.ready_kinds(conn, lane)
            self.kind_cache[lane] = (time.time(), kinds)
        return kinds[turn % len(kinds)] if kinds else None

    def _worker(self, i: int):
        conn = connect()
        idle = 1.0
        turn = i
        lane = queue.lane_for(i, self.concurrency)
        while not self.stop.is_set():
            self.beats[i] = time.time()
            try:
                turn += 1
                job = queue.claim(conn, self.kinds, settings.lease_seconds, lane=lane,
                                  prefer_kind=self._next_kind(conn, lane, turn))
                if job and self.pause_growth and job["priority"] >= GROWTH_KINDS_PRIORITY:
                    queue.fail(conn, job, "paused: database over budget", retry_after=6 * 3600)
                    job = None
                if not job:
                    time.sleep(idle)
                    idle = min(idle * 1.5, 15)
                    continue
                idle = 1.0
                self.current[i] = (job["kind"], time.time())
                log.info("[w%d] %s #%s %s", i, job["kind"], job["id"], job["dedupe_key"])
                run_job(conn, job)
            except Exception:
                log.error("worker loop error: %s", traceback.format_exc())
                time.sleep(5)
                try:
                    conn.close()
                except Exception:
                    pass
                try:
                    conn = connect()
                except Exception:
                    log.error("database unreachable; retrying")
            finally:
                self.current.pop(i, None)

    def _scheduler(self):
        conn = connect()
        while not self.stop.is_set():
            try:
                schedule_once(conn)
                size = conn.execute("SELECT pg_database_size(current_database()) s").fetchone()["s"] / 1e9
                self.pause_growth = size > DB_BUDGET_GB
                for i in range(self.concurrency):
                    kind_since = self.current.get(i)
                    conn.execute(
                        """INSERT INTO worker_health (worker_id, last_beat, current_since) VALUES (%s, now(), %s)
                           ON CONFLICT (worker_id) DO UPDATE SET last_beat=now(), current_since=EXCLUDED.current_since""",
                        (f"{self.host}:w{i}", __import__("datetime").datetime.fromtimestamp(kind_since[1]) if kind_since else None))
            except Exception:
                log.error("scheduler error: %s", traceback.format_exc())
                try:
                    conn = connect()
                except Exception:
                    pass
            self.stop.wait(30)

    def _watchdog(self):
        import os
        while not self.stop.wait(60):
            now = time.time()
            for i, (kind, since) in list(self.current.items()):
                limit = MAX_JOB_SECONDS.get(kind, DEFAULT_MAX_JOB_SECONDS)
                if now - since > limit:
                    log.critical("job %s on worker %d exceeded %ss; restarting process", kind, i, limit)
                    os._exit(3)
            for i in range(self.concurrency):
                if i not in self.current and now - self.beats.get(i, now) > 600:
                    log.critical("worker %d stopped beating; restarting process", i)
                    os._exit(4)

    def run(self):
        signal.signal(signal.SIGTERM, lambda *_: self.stop.set())
        signal.signal(signal.SIGINT, lambda *_: self.stop.set())
        threads = [threading.Thread(target=self._worker, args=(i,), daemon=True) for i in range(self.concurrency)]
        threads.append(threading.Thread(target=self._watchdog, daemon=True))
        if self.with_scheduler:
            threads.append(threading.Thread(target=self._scheduler, daemon=True))
        for t in threads:
            t.start()
        while not self.stop.is_set():
            time.sleep(1)
        log.info("stopping; in-flight jobs will be re-queued when their lease expires if not finished")
        for t in threads:
            t.join(timeout=30)
