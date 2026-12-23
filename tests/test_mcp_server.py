"""The MCP server answers from evidence, cannot write, and never gives a ruling."""
import asyncio
import json

import psycopg
import pytest

pytest.importorskip("mcp")
from mcp.client import Client  # noqa: E402

from afia_ingest import mcp_server as m  # noqa: E402
from afia_ingest import store  # noqa: E402
from afia_ingest.ingredients import parse_label  # noqa: E402

CODE = "850000000018"


@pytest.fixture()
def product(conn):
    pid = conn.execute("""INSERT INTO products (product_kind, canonical_name, brand, market, is_fixture)
        VALUES ('food', 'Test Gummies', 'Sample Brand', 'US', true) RETURNING id""").fetchone()["id"]
    conn.execute("INSERT INTO product_identifiers (product_id, scheme, value, market, source_id) VALUES (%s,'gtin',%s,'US','manufacturer_web')",
                 (pid, m.normalize_gtin(CODE)))
    text = "Sugar, gelatin, citric acid. Contains: milk."
    fid, _ = store.store_formulation(conn, pid, market="US", source_id="manufacturer_web",
                                     observation_id=None, source_url="https://example.com/gummies",
                                     ingredients_text=text, parsed=parse_label(text))
    store.open_origin_gaps(conn, fid, pid)
    return pid


def call(name, **args):
    async def go():
        async with Client(m.server) as c:
            r = await c.call_tool(name, args)
            assert not r.is_error, r.content
            return json.loads(r.content[0].text)
    return asyncio.run(go())


def test_lookup_returns_label_and_source(product):
    r = call("lookup_product", code=CODE)
    assert r["product"]["name"] == "Test Gummies"
    assert r["labels"][0]["ingredients_text"].startswith("Sugar, gelatin")
    assert r["labels"][0]["source_url"] == "https://example.com/gummies"
    assert r["allergens"][0]["original_text"] == "milk"


def test_evidence_reports_unknown_origin_and_no_ruling(product):
    r = call("halal_evidence", code=CODE)
    assert any(o["label_text"] == "gelatin" and o["origin_status"] == "unresolved" for o in r["ingredient_origins"])
    assert r["still_unknown"] and r["note"] == m.NOTE
    assert not {"ruling", "verdict", "is_halal", "halal", "madhab"} & set(r)


def test_bad_and_unknown_codes_are_told_apart(product):
    assert "not a valid" in call("lookup_product", code="850000000012")["reason"]
    assert "no product" in call("product_recalls", code="850000000025")["reason"]


def test_search_is_safe_with_odd_input(product):
    assert call("search_products", text="gummies sample")["results"][0]["codes"]
    assert call("search_products", text="'; DROP TABLE products; --")["results"] == []
    assert call("search_products", text="%%")["results"] == []


def test_sessions_cannot_write(product):
    with m._open() as c, pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        c.execute("DELETE FROM products")


def test_every_tool_is_marked_read_only():
    async def go():
        async with Client(m.server) as c:
            return (await c.list_tools()).tools
    tools = asyncio.run(go())
    assert {t.name for t in tools} == {"lookup_product", "halal_evidence", "product_recalls", "search_products"}
    assert all(t.annotations.read_only_hint for t in tools)
