import json
import os
import pathlib

import pytest

# Tests reset the schema, so they only ever use TEST_DATABASE_URL, never DATABASE_URL.
TEST_DB = os.environ.get("TEST_DATABASE_URL", "postgresql://afia:afia@localhost:5432/afia_test")
if not TEST_DB.rsplit("/", 1)[-1].split("?")[0].endswith("_test"):
    raise SystemExit(f"refusing to run tests against non-test database {TEST_DB!r}")
os.environ["DATABASE_URL"] = TEST_DB
os.environ["AFIA_ENV"] = "test"

from afia_ingest.db import connect, migrate  # noqa: E402
from afia_ingest.sources import seed_sources  # noqa: E402
from afia_ingest.fixtures import FixtureFetcher  # noqa: E402

FIX = pathlib.Path(__file__).resolve().parent.parent / "fixtures"


@pytest.fixture(scope="session")
def ids():
    return json.loads((FIX / "ids.json").read_text())


@pytest.fixture()
def conn():
    c = connect(os.environ["DATABASE_URL"])
    c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    migrate(c)
    seed_sources(c)
    from afia_ingest.concerns import seed_categories
    seed_categories(c)
    from afia_ingest.madhab import seed_ruleset
    seed_ruleset(c)
    yield c
    c.close()


@pytest.fixture()
def fx():
    return FixtureFetcher()


def load(name):
    p = FIX / name
    return json.loads(p.read_text()) if p.suffix == ".json" else p.read_text()
