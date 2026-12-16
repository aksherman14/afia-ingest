"""Large export files: downloaded once into the persistent bulk folder, resumed after a
restart with an HTTP Range request, and removed when the import that needed them is done."""
from __future__ import annotations

import os
import pathlib
import re

from .. import http

BULK_DIR = pathlib.Path(os.environ.get("BULK_DIR", "/data"))


def _dir() -> pathlib.Path:
    d = BULK_DIR if BULK_DIR.exists() and os.access(BULK_DIR, os.W_OK) else pathlib.Path("/tmp/afia-bulk")
    d.mkdir(parents=True, exist_ok=True)
    return d


def local_path(name: str) -> pathlib.Path:
    return _dir() / re.sub(r"[^A-Za-z0-9._-]", "_", name)


def download(ctx, source: str, url: str, name: str) -> str:
    """Return the path of a complete local copy of url, downloading or resuming as needed.
    One request slot from the source's rate budget per call."""
    if ctx.download:                      # tests and staging fixtures
        return ctx.download(source, url)
    dest = local_path(name)
    if dest.exists():
        return str(dest)
    part = dest.with_suffix(dest.suffix + ".part")
    have = part.stat().st_size if part.exists() else 0
    http.acquire_slot(ctx.conn, source)
    headers = {"Range": f"bytes={have}-"} if have else {}
    with http.client().stream("GET", url, headers=headers, timeout=600) as r:
        if r.status_code == 404:
            raise http.NotFound(url)
        if r.status_code == 416:          # already complete
            part.rename(dest)
            return str(dest)
        if r.status_code in (429,) or r.status_code >= 500:
            raise http.RetryableError(f"HTTP {r.status_code} for {url}")
        if r.status_code >= 400:
            raise http.PermanentError(f"HTTP {r.status_code} for {url}")
        mode = "ab" if (have and r.status_code == 206) else "wb"
        expected = r.headers.get("Content-Length")
        expected = int(expected) + (have if mode == "ab" else 0) if expected and expected.isdigit() else None
        n = 0
        with open(part, mode) as fh:
            for chunk in r.iter_bytes(1 << 20):
                fh.write(chunk)
                n += 1
                if n % 16 == 0:
                    ctx.heartbeat()
    size = part.stat().st_size
    if expected is not None and size != expected:
        raise http.RetryableError(f"download of {url} incomplete ({size} of {expected} bytes); will resume")
    part.rename(dest)
    return str(dest)


def remove(name: str) -> None:
    for p in (local_path(name), local_path(name).with_suffix(local_path(name).suffix + ".part")):
        try:
            p.unlink()
        except FileNotFoundError:
            pass
