"""HTTP access with cross-replica per-source rate limiting and typed errors."""
from __future__ import annotations

import time

import httpx

from .config import settings


class RetryableError(Exception):
    def __init__(self, msg: str, retry_after: float | None = None):
        super().__init__(msg)
        self.retry_after = retry_after


class PermanentError(Exception):
    pass


class NotFound(Exception):
    pass


def acquire_slot(conn, source_id: str) -> None:
    """Block until this source's next request slot. Coordinated via the DB so all
    replicas share one budget per source."""
    row = conn.execute(
        """INSERT INTO source_rate_slots (source_id, next_slot_at)
           VALUES (%s, now())
           ON CONFLICT (source_id) DO UPDATE
             SET next_slot_at = GREATEST(source_rate_slots.next_slot_at, now())
                              + make_interval(secs => 60.0 / (SELECT rate_per_minute FROM sources WHERE id = %s))
           RETURNING EXTRACT(EPOCH FROM (next_slot_at
                     - make_interval(secs => 60.0 / (SELECT rate_per_minute FROM sources WHERE id = %s))
                     - now())) AS wait""",
        (source_id, source_id, source_id)).fetchone()
    wait = float(row["wait"] or 0)
    if wait > 0:
        time.sleep(min(wait, 120))


_client: httpx.Client | None = None


def client() -> httpx.Client:
    global _client
    if _client is None:
        _client = httpx.Client(timeout=60, follow_redirects=True,
                               headers={"User-Agent": settings.contact})
    return _client


def get(conn, source_id: str, url: str, *, params: dict | None = None, accept_json: bool = True):
    acquire_slot(conn, source_id)
    try:
        r = client().get(url, params=params)
    except httpx.TransportError as e:
        raise RetryableError(f"transport error {e!r} for {url}")
    if r.status_code == 404:
        raise NotFound(url)
    if r.status_code == 429 or r.status_code >= 500:
        ra = r.headers.get("Retry-After")
        raise RetryableError(f"HTTP {r.status_code} for {url}",
                             retry_after=float(ra) if ra and ra.isdigit() else None)
    if r.status_code in (401, 403):
        raise PermanentError(f"HTTP {r.status_code} (credentials or access) for {url}")
    if r.status_code >= 400:
        raise PermanentError(f"HTTP {r.status_code} for {url}")
    return r.json() if accept_json else r
