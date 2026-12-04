"""Database connection and migrations."""
from __future__ import annotations

import contextlib
import pathlib

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb  # re-export

from .config import settings

MIGRATIONS = pathlib.Path(__file__).parent / "migrations"

__all__ = ["connect", "tx", "migrate", "Jsonb"]


def connect(url: str | None = None) -> psycopg.Connection:
    return psycopg.connect(url or settings.database_url, row_factory=dict_row, autocommit=True)


@contextlib.contextmanager
def tx(conn: psycopg.Connection):
    """Transaction block on an autocommit connection."""
    with conn.transaction():
        yield conn


def migrate(conn: psycopg.Connection) -> list[str]:
    conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (name text PRIMARY KEY, applied_at timestamptz DEFAULT now())")
    # Serialize concurrent migrators.
    applied = []
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(727001)")
        done = {r["name"] for r in conn.execute("SELECT name FROM schema_migrations")}
        for path in sorted(MIGRATIONS.glob("*.sql")):
            if path.name in done:
                continue
            conn.execute(path.read_text())
            conn.execute("INSERT INTO schema_migrations(name) VALUES (%s)", (path.name,))
            applied.append(path.name)
    return applied
