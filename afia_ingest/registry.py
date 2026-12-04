"""Job handler registry and the context passed to handlers."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from . import http, queue
from .config import settings

HANDLERS: dict[str, Callable] = {}


def handler(kind: str):
    def deco(fn):
        HANDLERS[kind] = fn
        return fn
    return deco


@dataclass
class Ctx:
    conn: Any
    job: dict
    # Pluggable fetchers so tests and staging can run on fixtures.
    get_json: Callable[..., Any] = None
    get_bytes: Callable[..., bytes] = None
    is_fixture: bool = False
    stats: dict = field(default_factory=dict)

    def __post_init__(self):
        if self.get_json is None:
            self.get_json = lambda source, url, params=None: http.get(self.conn, source, url, params=params)
        if self.get_bytes is None:
            self.get_bytes = lambda source, url, params=None: http.get(
                self.conn, source, url, params=params, accept_json=False).content

    download: Callable[..., str] = None

    def fetch_to_file(self, source: str, url: str) -> str:
        """Large files (bulk zips): stream to a temp file and return its path."""
        if self.download:
            return self.download(source, url)
        import tempfile
        http.acquire_slot(self.conn, source)
        fd, path = tempfile.mkstemp(prefix="afia_", suffix="_" + url.rsplit("/", 1)[-1][:60])
        with http.client().stream("GET", url, timeout=600) as r:
            if r.status_code == 404:
                raise http.NotFound(url)
            if r.status_code >= 400:
                raise http.RetryableError(f"HTTP {r.status_code} for {url}") if r.status_code >= 500 \
                    else http.PermanentError(f"HTTP {r.status_code} for {url}")
            with open(fd, "wb") as fh:
                for chunk in r.iter_bytes(1 << 20):
                    fh.write(chunk)
                    self.heartbeat()
        return path

    def heartbeat(self, checkpoint: dict | None = None):
        if self.job.get("id"):
            queue.heartbeat(self.conn, self.job["id"], settings.lease_seconds, checkpoint)

    @property
    def payload(self) -> dict:
        return self.job.get("payload") or {}

    @property
    def checkpoint(self) -> dict:
        return self.job.get("checkpoint") or {}

    def enqueue(self, kind, key, payload=None, **kw):
        return queue.enqueue(self.conn, kind, key, payload, **kw)
