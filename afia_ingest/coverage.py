"""Coverage reporting (operator instructions, section 7) and one-off evidence backfills.

Queued work and completed work are reported separately; nothing here estimates.
"""
from __future__ import annotations

from .registry import Ctx, handler
from . import store


@handler("allergens.derive")
def h_allergens_derive(ctx: Ctx):
    """Backfill 'listed in ingredients' allergen evidence for labels stored before it existed."""
    last = ctx.checkpoint.get("last_id", 0)
    n = 0
    while True:
        rows = ctx.conn.execute(
            "SELECT id FROM formulations WHERE id > %s ORDER BY id LIMIT 500", (last,)).fetchall()
        if not rows:
            break
        for r in rows:
            n += store.derive_listed_allergens(ctx.conn, r["id"])
            last = r["id"]
        ctx.conn.execute("UPDATE products SET concerns_dirty=true WHERE id IN "
                         "(SELECT product_id FROM formulations WHERE id <= %s AND id > %s)",
                         (last, ctx.checkpoint.get("last_id", 0)))
        ctx.heartbeat({"last_id": last})
    ctx.stats["listed_allergens_added"] = n


SECTIONS = {
    "catalog": """
        SELECT p.product_kind AS category, COALESCE(NULLIF(p.market,''),'unknown') AS market,
               count(*) AS products,
               count(*) FILTER (WHERE EXISTS (SELECT 1 FROM product_identifiers i WHERE i.product_id=p.id
                                AND i.scheme IN ('gtin','isbn13','ndc_package','plu'))) AS with_verified_identifier,
               count(*) FILTER (WHERE NOT EXISTS (SELECT 1 FROM product_identifiers i WHERE i.product_id=p.id
                                AND i.scheme IN ('gtin','isbn13','ndc_package','plu'))) AS provisional_identity,
               count(*) FILTER (WHERE p.created_at > now() - interval '1 day') AS added_24h
          FROM products p WHERE p.merged_into IS NULL AND NOT p.is_fixture
         GROUP BY 1,2 ORDER BY 3 DESC""",
    "fields": """
        SELECT s.product_kind AS category,
               count(*) FILTER (WHERE ingredients_status='confirmed') AS full_label,
               count(*) FILTER (WHERE ingredients_status='partial') AS partial_label,
               count(*) FILTER (WHERE ingredients_status='unknown') AS no_label,
               count(*) FILTER (WHERE allergens_status<>'unknown') AS allergen_evidence,
               count(*) FILTER (WHERE name_status='conflicting') AS name_conflicts,
               count(*) FILTER (WHERE ingredient_origin_status='needs_verification') AS origin_needs_verification,
               count(*) FILTER (WHERE halal_certificate_status='confirmed') AS halal_certificate,
               count(*) FILTER (WHERE assessment_status='confirmed') AS assessed_supported,
               count(*) FILTER (WHERE assessment_status='partial') AS assessed_insufficient_data,
               count(*) FILTER (WHERE assessment_status='unknown') AS not_yet_assessed
          FROM v_product_field_status s GROUP BY 1 ORDER BY 1""",
    "recalls": """
        SELECT n.authority, count(DISTINCT n.id) AS notices,
               count(DISTINCT n.id) FILTER (WHERE n.is_open) AS open_notices,
               count(l.*) FILTER (WHERE l.match_level='possible_product') AS possible_matches,
               count(l.*) FILTER (WHERE l.match_level='confirmed_product') AS confirmed_product_matches,
               count(l.*) FILTER (WHERE l.match_level='confirmed_lot') AS confirmed_lot_matches,
               count(l.*) FILTER (WHERE l.lot_scope='listed_lots') AS lot_limited_links,
               max(n.status_checked_at) AS last_status_check
          FROM notices n LEFT JOIN notice_product_links l ON l.notice_id=n.id
         WHERE NOT n.is_fixture GROUP BY 1 ORDER BY 2 DESC""",
    "recall_syncs": "SELECT source_id, scope, synced_at, notices_seen FROM recall_source_syncs ORDER BY 1,2",
    "sources": """
        SELECT source_id, scope, last_success_at, items_last_run, left(last_error,80) AS last_error
          FROM source_fetch_state ORDER BY last_success_at DESC NULLS LAST""",
    "quality": """
        SELECT (SELECT count(*) FROM review_queue WHERE status='open') AS open_reviews,
               (SELECT count(*) FROM claims WHERE verification_state='conflict') AS conflicting_claims,
               (SELECT count(*) FROM products WHERE merged_into IS NOT NULL) AS merged_duplicates,
               (SELECT count(*) FROM research_gaps WHERE status='open') AS open_research_gaps,
               (SELECT count(*) FROM jobs WHERE status='dead') AS failed_jobs""",
    "queue": """
        SELECT kind,
               count(*) FILTER (WHERE status='queued') AS queued,
               count(*) FILTER (WHERE status='running') AS running,
               count(*) FILTER (WHERE status='succeeded') AS completed,
               count(*) FILTER (WHERE status='dead') AS failed
          FROM jobs GROUP BY kind
        HAVING count(*) FILTER (WHERE status IN ('queued','running','dead')) > 0
         ORDER BY 2 DESC""",
}


def coverage_report(conn) -> dict[str, list[dict]]:
    out = {}
    for name, sql in SECTIONS.items():
        try:
            with conn.transaction():
                out[name] = conn.execute(sql).fetchall()
        except Exception as e:  # a missing table must not hide the rest of the report
            out[name] = [{"error": repr(e)[:200]}]
    return out


@handler("formulations.reparse_malformed")
def h_reparse_malformed(ctx: Ctx):
    """Re-parse labels whose stored items came from the old '(milk) (17%)' parsing bug. The verbatim
    ingredient text is kept; only the derived item rows are rebuilt. Research gaps opened for the
    malformed rows are closed with a note, and fresh ones open for the corrected rows."""
    from psycopg.types.json import Jsonb
    from .animal import scan_formulation
    from .ingredients import parse_label
    rows = ctx.conn.execute(
        """SELECT DISTINCT f.id, f.product_id, f.ingredients_text FROM formulations f
             JOIN formulation_ingredients fi ON fi.formulation_id=f.id
            WHERE f.ingredients_text IS NOT NULL AND fi.label_text ~ '^[^(]*\\)'""").fetchall()
    for f in rows:
        with ctx.conn.transaction():
            ids = [r["id"] for r in ctx.conn.execute(
                "SELECT id FROM formulation_ingredients WHERE formulation_id=%s", (f["id"],))]
            ctx.conn.execute(
                """UPDATE research_gaps SET status='closed', updated_at=now(),
                          sources_checked = sources_checked || %s
                    WHERE product_id=%s AND field = ANY(%s)""",
                (Jsonb([{"source": "parser", "result": "superseded: label re-parsed after parser fix"}]),
                 f["product_id"], [f"origin:{i}" for i in ids]))
            ctx.conn.execute("DELETE FROM ingredient_origin_evidence WHERE formulation_ingredient_id = ANY(%s)", (ids,))
            ctx.conn.execute("DELETE FROM allergen_statements WHERE formulation_id=%s AND statement_kind='listed_in_ingredients'",
                             (f["id"],))
            ctx.conn.execute("UPDATE formulation_ingredients SET parent_id=NULL WHERE formulation_id=%s", (f["id"],))
            ctx.conn.execute("DELETE FROM formulation_ingredients WHERE formulation_id=%s", (f["id"],))
            store._store_items(ctx.conn, f["id"], parse_label(f["ingredients_text"]).ingredients, None, "ingredient")
            scan_formulation(ctx.conn, f["id"])
            store.open_origin_gaps(ctx.conn, f["id"], str(f["product_id"]))
            store.derive_listed_allergens(ctx.conn, f["id"])
            ctx.conn.execute("UPDATE products SET concerns_dirty=true WHERE id=%s", (f["product_id"],))
    ctx.stats["reparsed"] = len(rows)


@handler("gaps.reopen_orphans")
def h_reopen_orphans(ctx: Ctx):
    """Every unresolved origin on a current label must have an open research gap."""
    n = 0
    for f in ctx.conn.execute("SELECT id, product_id FROM formulations WHERE is_current").fetchall():
        n += store.open_origin_gaps(ctx.conn, f["id"], str(f["product_id"]))
    ctx.stats["gaps_checked"] = n


@handler("crawl.cleanup")
def h_crawl_cleanup(ctx: Ctx):
    """One-off: skip queued page reads that are for other countries, and block hosts that have
    only ever refused Afia (their queued pages are skipped, not retried one by one)."""
    import re
    from .adapters.ai import non_us_page, skip_host_pages, REFUSALS_TO_BLOCK, BLOCK_DAYS
    last, skipped = ctx.checkpoint.get("last_id", 0), 0
    while True:
        rows = ctx.conn.execute(
            """SELECT id, payload->>'url' AS url FROM jobs WHERE kind='ai.extract_page' AND status='queued'
                 AND payload->>'product_id' IS NULL AND id > %s ORDER BY id LIMIT 5000""", (last,)).fetchall()
        if not rows:
            break
        ids = [r["id"] for r in rows if r["url"] and non_us_page(r["url"])]
        if ids:
            skipped += ctx.conn.execute(
                """UPDATE jobs SET status='skipped', finished_at=now(), last_error='page for a market outside the US'
                    WHERE id = ANY(%s) AND status='queued'""", (ids,)).rowcount
        last = rows[-1]["id"]
        ctx.heartbeat({"last_id": last})
    hosts = ctx.conn.execute(
        """WITH r AS (SELECT substring(payload->>'url' from '^https?://([^/]+)') AS host,
                             (status='dead' AND last_error ~ 'HTTP (401|403)') AS refused,
                             status='succeeded' AS ok
                        FROM jobs WHERE kind='ai.extract_page' AND status IN ('dead','succeeded'))
           SELECT lower(host) AS host, count(*) FILTER (WHERE refused) AS refused, count(*) FILTER (WHERE ok) AS ok
             FROM r WHERE host IS NOT NULL GROUP BY 1""").fetchall()
    blocked = 0
    for h in hosts:
        ctx.conn.execute(
            """INSERT INTO host_access (host, refused, ok) VALUES (%s,%s,%s)
               ON CONFLICT (host) DO UPDATE SET refused=GREATEST(host_access.refused, EXCLUDED.refused),
                   ok=GREATEST(host_access.ok, EXCLUDED.ok), updated_at=now()""", (h["host"], h["refused"], h["ok"]))
        if h["refused"] >= REFUSALS_TO_BLOCK and h["ok"] == 0:
            ctx.conn.execute("UPDATE host_access SET blocked_until=now()+make_interval(days => %s) WHERE host=%s",
                             (BLOCK_DAYS, h["host"]))
            skipped += skip_host_pages(ctx.conn, h["host"], "site refuses automated access")
            blocked += 1
    ctx.stats.update(pages_skipped=skipped, hosts_blocked=blocked)


@handler("drug.size_repair")
def h_drug_size_repair(ctx: Ctx):
    """One-off: drug products whose size held the package type (BOX, BOTTLE) from DailyMed.
    The package type is kept as a claim, the size is cleared, and the label is re-read so the
    real amount ('30 TABLET in 1 BOTTLE') fills it."""
    rows = ctx.conn.execute(
        """SELECT p.id, p.size_text,
                  (SELECT c.original_value FROM claims c WHERE c.subject_type='product' AND c.subject_id=p.id::text
                      AND c.field='spl_set_id' ORDER BY c.id DESC LIMIT 1) AS setid
             FROM products p
            WHERE p.size_text ~ '^[A-Za-z][A-Za-z ,/()-]*$'
              AND EXISTS (SELECT 1 FROM product_identifiers i WHERE i.product_id=p.id AND i.scheme='ndc_package')""").fetchall()
    n = q = 0
    for r in rows:
        with ctx.conn.transaction():
            store.add_claim(ctx.conn, "product", r["id"], "package_type", r["size_text"], source_id="dailymed",
                            verification_state="verified", identity_issue="moved from size by repair")
            ctx.conn.execute("UPDATE products SET size_text=NULL, updated_at=now() WHERE id=%s AND size_text=%s",
                             (r["id"], r["size_text"]))
            n += 1
            if r["setid"] and ctx.enqueue("dm.spl", f"dm.spl:{r['setid']}:resize", {"setid": r["setid"]},
                                          priority="refresh"):
                q += 1
        if n % 1000 == 0:
            ctx.heartbeat({"done": n})
    ctx.stats.update(sizes_cleared=n, labels_requeued=q)
