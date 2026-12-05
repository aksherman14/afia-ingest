"""Daily report: what was collected yesterday, full details of the first and last product,
and anything that needs attention (failing sources, dead jobs, review backlog, disk).

Delivered by Telegram (TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID) and/or email (SMTP_*), and
always stored in daily_reports so nothing is lost if delivery fails.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import smtplib
from email.message import EmailMessage
from zoneinfo import ZoneInfo

import httpx

from .db import Jsonb
from .registry import Ctx, handler

TZ = ZoneInfo(os.environ.get("REPORT_TZ", "America/New_York"))
REPORT_HOUR = int(os.environ.get("REPORT_HOUR", "7"))


def product_details(conn, pid) -> dict:
    p = conn.execute("SELECT * FROM v_product_current WHERE id=%s", (pid,)).fetchone()
    if not p:
        return {}
    return {
        "afia_no": p["afia_no"], "afia_id": str(p["id"]), "kind": p["product_kind"], "name": p["canonical_name"],
        "brand": p["brand"], "manufacturer": p["manufacturer"], "size": p["size_text"], "market": p["market"],
        "identifiers": p["identifiers"], "created_at": str(p["created_at"]),
        "labels": [{k: f.get(k) for k in ("list_kind", "ingredients_text", "completeness", "source_id", "source_url")}
                   for f in (p["current_formulations"] or [])],
        "allergens": [dict(r) for r in conn.execute(
            """SELECT a.statement_kind, a.original_text FROM allergen_statements a JOIN formulations f ON f.id=a.formulation_id
                WHERE f.product_id=%s AND f.is_current""", (pid,))],
        "concerns": [dict(r) for r in conn.execute(
            "SELECT concern_code, level FROM product_concerns WHERE product_id=%s ORDER BY concern_code", (pid,))],
        "four_schools": {r["school"]: r["position"] for r in conn.execute(
            "SELECT school, position FROM product_madhab_assessments WHERE product_id=%s", (pid,))},
        "notices": [dict(r) for r in conn.execute(
            """SELECT n.authority, n.official_id, n.status, l.lot_constraints FROM notice_product_links l
                 JOIN notices n ON n.id=l.notice_id WHERE l.product_id=%s""", (pid,))],
        "open_research": [r["field"] for r in conn.execute(
            "SELECT field FROM research_gaps WHERE product_id=%s AND status='open'", (pid,))],
    }


def build_report(conn, day: dt.date) -> dict:
    start = dt.datetime.combine(day, dt.time(0), TZ)
    end = start + dt.timedelta(days=1)
    q = lambda sql, *a: conn.execute(sql, a).fetchall()  # noqa: E731
    new = q("""SELECT product_kind, count(*) n FROM products WHERE created_at >= %s AND created_at < %s
                AND NOT is_fixture GROUP BY 1 ORDER BY 2 DESC""", start, end)
    first = conn.execute("""SELECT id FROM products WHERE created_at >= %s AND created_at < %s AND NOT is_fixture
                             ORDER BY created_at, afia_no LIMIT 1""", (start, end)).fetchone()
    last = conn.execute("""SELECT id FROM products WHERE created_at >= %s AND created_at < %s AND NOT is_fixture
                            ORDER BY created_at DESC, afia_no DESC LIMIT 1""", (start, end)).fetchone()
    body = {
        "date": day.isoformat(),
        "products_new_total": sum(r["n"] for r in new),
        "products_new_by_kind": {r["product_kind"]: r["n"] for r in new},
        "products_total": conn.execute("SELECT count(*) n FROM products WHERE NOT is_fixture AND merged_into IS NULL").fetchone()["n"],
        "labels_new_or_changed": conn.execute(
            "SELECT count(*) n FROM formulations WHERE first_seen_at >= %s AND first_seen_at < %s", (start, end)).fetchone()["n"],
        "notices_new": [dict(r) for r in q(
            """SELECT authority, official_id, notice_type, left(reason, 140) reason FROM notices
                WHERE published_at >= %s AND published_at < %s AND NOT is_fixture ORDER BY published_at""",
            start - dt.timedelta(days=3), end)][:20],
        "concerns_found": {r["concern_code"]: r["n"] for r in q(
            """SELECT concern_code, count(*) n FROM product_concerns WHERE updated_at >= %s AND updated_at < %s
                GROUP BY 1 ORDER BY 2 DESC""", start, end)},
        "companies_with_halal_cert": conn.execute(
            "SELECT count(*) n FROM company_profiles WHERE halal_certs_active > 0").fetchone()["n"],
        "first_product": product_details(conn, first["id"]) if first else None,
        "last_product": product_details(conn, last["id"]) if last else None,
        "attention": {
            "sources_failing": [dict(r) for r in q(
                """SELECT source_id, scope, left(last_error, 120) err, last_success_at FROM source_fetch_state
                    WHERE last_error IS NOT NULL AND (last_success_at IS NULL OR last_success_at < now() - interval '2 days')""")],
            "dead_jobs_24h": {r["kind"]: r["n"] for r in q(
                "SELECT kind, count(*) n FROM jobs WHERE status='dead' AND finished_at >= %s GROUP BY 1", start)},
            "queue_ready": conn.execute(
                "SELECT count(*) n FROM jobs WHERE status='queued' AND run_at <= now()").fetchone()["n"],
            "review_open": conn.execute("SELECT count(*) n FROM review_queue WHERE status='open'").fetchone()["n"],
            "database_gb": round(conn.execute("SELECT pg_database_size(current_database()) s").fetchone()["s"] / 1e9, 2),
            "ai_spend_usd": float(conn.execute(
                "SELECT COALESCE(sum(usd_estimate),0) s FROM model_usage WHERE day=%s", (day,)).fetchone()["s"]),
            "workers_alive": conn.execute(
                "SELECT count(*) n FROM worker_health WHERE last_beat > now() - interval '10 minutes'").fetchone()["n"],
        },
    }
    return body


def render_text(b: dict) -> str:
    def prod(title, p):
        if not p:
            return f"{title}: none\n"
        lines = [f"{title}: #{p['afia_no']} {p['name'] or '(no name)'} - {p['brand'] or ''} [{p['kind']}]",
                 f"  ids: {', '.join(i['scheme'] + ' ' + i['value'] for i in (p['identifiers'] or []))}"]
        for l in p["labels"]:
            lines.append(f"  {l['list_kind']} ({l['completeness']}, {l['source_id']}): {(l['ingredients_text'] or '')[:600]}")
            lines.append(f"  source: {l['source_url']}")
        if p["allergens"]:
            lines.append("  allergens: " + "; ".join(f"{a['statement_kind']} {a['original_text']}" for a in p["allergens"]))
        lines.append("  concerns: " + (", ".join(f"{c['concern_code']} ({c['level']})" for c in p["concerns"]) or "none"))
        lines.append("  4 schools: " + ", ".join(f"{k}={v}" for k, v in sorted(p["four_schools"].items())))
        if p["open_research"]:
            lines.append(f"  still researching: {', '.join(p['open_research'][:5])}")
        return "\n".join(lines) + "\n"
    a = b["attention"]
    t = [f"Afia daily report - {b['date']}",
         f"New products: {b['products_new_total']}  ({', '.join(f'{k} {v}' for k, v in b['products_new_by_kind'].items()) or '-'})",
         f"Total products: {b['products_total']}   New/changed labels: {b['labels_new_or_changed']}",
         f"Concerns found: {', '.join(f'{k} {v}' for k, v in b['concerns_found'].items()) or '-'}",
         f"Companies with active halal certificate: {b['companies_with_halal_cert']}",
         f"New official notices: {len(b['notices_new'])}", ""]
    for n in b["notices_new"][:5]:
        t.append(f"  {n['authority']} {n['official_id']}: {n['reason']}")
    t += ["", prod("FIRST product of the day", b["first_product"]), prod("LAST product of the day", b["last_product"]),
          "Health: " + f"workers alive {a['workers_alive']}, queue {a['queue_ready']}, review {a['review_open']}, "
          f"db {a['database_gb']} GB, AI ${a['ai_spend_usd']:.2f}"]
    if a["sources_failing"]:
        t.append("Sources failing 2+ days: " + "; ".join(f"{s['source_id']}/{s['scope']}: {s['err']}" for s in a["sources_failing"][:8]))
    if a["dead_jobs_24h"]:
        t.append("Dead jobs: " + ", ".join(f"{k} {v}" for k, v in a["dead_jobs_24h"].items()))
    return "\n".join(t)


def deliver(text: str, body: dict) -> tuple[list[str], str | None]:
    sent, errors = [], []
    topic = os.environ.get("NTFY_TOPIC")
    if topic:
        # ntfy: phone/desktop push with no account; the Email header also sends it by email.
        server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
        headers = {"Title": f"Afia daily report {body['date']}: {body['products_new_total']} new products",
                   "Tags": "bar_chart"}
        if os.environ.get("NTFY_EMAIL"):
            headers["Email"] = os.environ["NTFY_EMAIL"]
        try:
            httpx.post(f"{server}/{topic}", content=text.encode(), headers=headers, timeout=30).raise_for_status()
            httpx.put(f"{server}/{topic}", content=json.dumps(body, indent=2, default=str).encode(),
                      headers={"Filename": f"afia-report-{body['date']}.json", "Title": "Full report (JSON)"},
                      timeout=60).raise_for_status()
            sent.append("ntfy+email" if os.environ.get("NTFY_EMAIL") else "ntfy")
        except Exception as e:
            errors.append(f"ntfy: {e!r}")
    tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if tok and chat:
        try:
            base = f"https://api.telegram.org/bot{tok}"
            httpx.post(f"{base}/sendMessage", data={"chat_id": chat, "text": text[:4000]}, timeout=30).raise_for_status()
            httpx.post(f"{base}/sendDocument", data={"chat_id": chat},
                       files={"document": (f"afia-report-{body['date']}.json",
                                           json.dumps(body, indent=2, default=str).encode())}, timeout=60).raise_for_status()
            sent.append("telegram")
        except Exception as e:  # never let delivery failure stop the system
            errors.append(f"telegram: {e!r}")
    to = os.environ.get("REPORT_EMAIL_TO")
    if to and os.environ.get("SMTP_HOST"):
        try:
            msg = EmailMessage()
            msg["Subject"] = f"Afia daily report {body['date']}: {body['products_new_total']} new products"
            msg["From"] = os.environ.get("SMTP_FROM", os.environ.get("SMTP_USER", "afia@localhost"))
            msg["To"] = to
            msg.set_content(text)
            msg.add_attachment(json.dumps(body, indent=2, default=str).encode(), maintype="application",
                               subtype="json", filename=f"afia-report-{body['date']}.json")
            with smtplib.SMTP(os.environ["SMTP_HOST"], int(os.environ.get("SMTP_PORT", "587")), timeout=60) as s:
                s.starttls()
                if os.environ.get("SMTP_USER"):
                    s.login(os.environ["SMTP_USER"], os.environ.get("SMTP_PASSWORD", ""))
                s.send_message(msg)
            sent.append("email")
        except Exception as e:
            errors.append(f"email: {e!r}")
    return sent, "; ".join(errors) or None


@handler("report.daily")
def h_report_daily(ctx: Ctx):
    day = dt.date.fromisoformat(ctx.payload["date"])
    body = build_report(ctx.conn, day)
    text = render_text(body)
    sent, err = (["fixture"], None) if ctx.is_fixture else deliver(text, body)
    ctx.conn.execute(
        """INSERT INTO daily_reports (report_date, body, text, delivered_to, delivery_error) VALUES (%s,%s,%s,%s,%s)
           ON CONFLICT (report_date) DO UPDATE SET body=EXCLUDED.body, text=EXCLUDED.text,
             delivered_to=EXCLUDED.delivered_to, delivery_error=EXCLUDED.delivery_error, created_at=now()""",
        (day, Jsonb(body), text, sent, err))


def due_report_date(now: dt.datetime | None = None) -> dt.date | None:
    now = (now or dt.datetime.now(TZ)).astimezone(TZ)
    if now.hour < REPORT_HOUR:
        return None
    return (now - dt.timedelta(days=1)).date()
