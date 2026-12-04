"""Fixture fetcher: serves recorded/representative responses instead of the network.

Used by tests and by staging runs where a source is unreachable or unlicensed.
Every row written through it is flagged is_fixture=true. Refuses to run when
AFIA_ENV=production.
"""
from __future__ import annotations

import json
import pathlib
import re

from .config import settings
from .http import NotFound
from .registry import Ctx

ROOT = pathlib.Path(__file__).resolve().parent.parent / "fixtures"


class FixtureFetcher:
    def __init__(self, root: pathlib.Path = ROOT):
        if not settings.allow_fixtures:
            raise RuntimeError("fixtures are disabled in production")
        self.root = root
        self.routes = json.loads((root / "routes.json").read_text())

    def _match(self, url: str, params: dict | None) -> pathlib.Path:
        key = url + ("?" + "&".join(f"{k}={v}" for k, v in sorted((params or {}).items()) if k not in ("api_key", "key"))
                     if params else "")
        for pattern, file in self.routes.items():
            if re.fullmatch(pattern, key) or re.fullmatch(pattern, url):
                if file is None:
                    raise NotFound(url)
                return self.root / file
        raise NotFound(f"no fixture for {key}")

    def get_json(self, source, url, params=None):
        return json.loads(self._match(url, params).read_text())

    def get_bytes(self, source, url, params=None):
        return self._match(url, params).read_bytes()

    def download(self, source, url):
        return str(self._match(url, None))

    def ctx(self, conn, job):
        return Ctx(conn=conn, job=job, get_json=self.get_json, get_bytes=self.get_bytes, download=self.download,
                   is_fixture=True)
