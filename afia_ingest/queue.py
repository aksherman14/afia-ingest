"""Durable Postgres job queue: leases, SKIP LOCKED claiming, retries, dead letters.

Safe with many worker replicas: a job is claimed by exactly one worker at a time;
a crashed worker's lease expires and the job is re-queued with its checkpoint.
"""
from __future__ import annotations

import datetime as dt
import random
import socket
import os

from .db import Jsonb

# Lower number = higher priority.
PRIORITY = {
    "notice": 10,       # official recalls / alerts
    "gap": 30,          # known data gaps for existing records
    "refresh": 50,      # scheduled refreshes
    "discovery": 70,    # broad catalog discovery
    "maintenance": 5,
}

WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"


def enqueue(conn, kind: str, dedupe_key: str, payload: dict | None = None, *,
            priority: int | str = "discovery", run_at: dt.datetime | None = None,
            max_attempts: int = 8, once: bool = False) -> int | None:
    """Insert a job unless a live job with the same dedupe key exists (or, with once=True,
    any job with that key ever ran). Returns id or None."""
    pr = PRIORITY[priority] if isinstance(priority, str) else priority
    if once and conn.execute("SELECT 1 FROM jobs WHERE dedupe_key=%s LIMIT 1", (dedupe_key,)).fetchone():
        return None
    row = conn.execute(
        """INSERT INTO jobs (kind, dedupe_key, payload, priority, run_at, max_attempts)
           VALUES (%s, %s, %s, %s, COALESCE(%s, now()), %s)
           ON CONFLICT (dedupe_key) WHERE status IN ('queued','running') DO NOTHING
           RETURNING id""",
        (kind, dedupe_key, Jsonb(payload or {}), pr, run_at, max_attempts),
    ).fetchone()
    return row["id"] if row else None


def claim(conn, kinds: list[str] | None = None, lease_seconds: int = 300, worker_id: str = WORKER_ID):
    with conn.transaction():
        row = conn.execute(
            f"""SELECT id FROM jobs
                 WHERE status = 'queued' AND run_at <= now()
                 {"AND kind = ANY(%(kinds)s)" if kinds else ""}
                 ORDER BY priority, run_at
                 LIMIT 1 FOR UPDATE SKIP LOCKED""",
            {"kinds": kinds},
        ).fetchone()
        if not row:
            return None
        return conn.execute(
            """UPDATE jobs SET status='running', attempts = attempts + 1,
                      lease_until = now() + make_interval(secs => %s), worker_id = %s
                WHERE id = %s RETURNING *""",
            (lease_seconds, worker_id, row["id"]),
        ).fetchone()


def heartbeat(conn, job_id: int, lease_seconds: int = 300, checkpoint: dict | None = None):
    conn.execute(
        """UPDATE jobs SET lease_until = now() + make_interval(secs => %s),
                  checkpoint = COALESCE(%s, checkpoint)
            WHERE id = %s AND status = 'running'""",
        (lease_seconds, Jsonb(checkpoint) if checkpoint is not None else None, job_id),
    )


def complete(conn, job_id: int):
    conn.execute(
        "UPDATE jobs SET status='succeeded', finished_at=now(), lease_until=NULL, will_retry=false WHERE id=%s",
        (job_id,))


def backoff_seconds(attempts: int) -> float:
    base = min(3600 * 6, 30 * (2 ** (attempts - 1)))
    return base * (0.75 + random.random() / 2)


def fail(conn, job: dict, error: str, *, retryable: bool = True, retry_after: float | None = None):
    """Record failure. Retry with exponential backoff, or dead-letter after max attempts."""
    attempts = job["attempts"]
    if retryable and attempts < job["max_attempts"]:
        delay = retry_after if retry_after is not None else backoff_seconds(attempts)
        # Re-queue in place (keeps the live-dedupe slot and checkpoint).
        conn.execute(
            """UPDATE jobs SET status='queued', run_at = now() + make_interval(secs => %s),
                      lease_until=NULL, last_error=%s, will_retry=true
                WHERE id=%s""",
            (delay, error[:4000], job["id"]))
    else:
        conn.execute(
            """UPDATE jobs SET status='dead', finished_at=now(), lease_until=NULL,
                      last_error=%s, will_retry=false WHERE id=%s""",
            (error[:4000], job["id"]))


def reap_expired_leases(conn) -> int:
    """Return running jobs whose worker died back to the queue."""
    cur = conn.execute(
        """UPDATE jobs SET status = CASE WHEN attempts >= max_attempts THEN 'dead' ELSE 'queued' END,
                  lease_until = NULL, will_retry = attempts < max_attempts,
                  last_error = COALESCE(last_error, '') || ' [lease expired on ' || coalesce(worker_id,'?') || ']',
                  finished_at = CASE WHEN attempts >= max_attempts THEN now() END
            WHERE status = 'running' AND lease_until < now()""")
    return cur.rowcount


def retry_dead(conn, kind: str | None = None) -> int:
    cur = conn.execute(
        """UPDATE jobs SET status='queued', attempts=0, run_at=now(), will_retry=true
            WHERE status='dead' AND (%s::text IS NULL OR kind=%s)
              AND NOT EXISTS (SELECT 1 FROM jobs j2 WHERE j2.dedupe_key = jobs.dedupe_key
                              AND j2.status IN ('queued','running'))""",
        (kind, kind))
    return cur.rowcount
