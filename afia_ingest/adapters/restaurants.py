"""Fast-food and restaurant chains: menu items with published ingredient statements, and
halal-certified business directories published by certifiers.

Menu items have no barcode. Each gets its own Afia product id, identified by chain + item name
(scheme 'menu_item', market US). Ingredient text is stored verbatim and versioned like labels,
so the scanner/app can answer "is the McChicken halal / what's in it" from evidence + the
four-school assessment.
"""
from __future__ import annotations

import re

from .. import store
from ..ingredients import parse_label
from ..registry import Ctx, handler
from .ai import _norm, call_model, html_to_text


def slug(s: str) -> str:
    s = re.sub(r"[®™©*]", "", s.lower())
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:120]


def chain_id(conn, chain: str, website: str | None = None) -> int:
    return conn.execute(
        """INSERT INTO restaurant_chains (name, website) VALUES (%s,%s)
           ON CONFLICT (name) DO UPDATE SET website=COALESCE(EXCLUDED.website, restaurant_chains.website) RETURNING id""",
        (chain, website)).fetchone()["id"]


def menu_item_product(conn, chain: str, item: str, *, is_fixture=False) -> str:
    chain_id(conn, chain)
    item = re.sub(r"\s+", " ", item).strip()
    pid, _ = store.get_or_create_product(conn, "menu_item", f"{slug(chain)}:{slug(item)}", kind="menu_item",
                                         id_market="US", fields={"canonical_name": item, "brand": chain},
                                         source_id="restaurant_menus", raw_value=item, is_fixture=is_fixture)
    return pid


def store_menu_item(conn, chain: str, item: str, ingredients: str, *, source_url: str, observation_id: int,
                    method: str = "deterministic", is_fixture=False) -> str:
    pid = menu_item_product(conn, chain, item, is_fixture=is_fixture)
    fid, new = store.store_formulation(conn, pid, market="US", source_id="restaurant_menus", observation_id=observation_id,
                                       source_url=source_url, ingredients_text=ingredients, parsed=parse_label(ingredients))
    store.add_claim(conn, "formulation", fid, "ingredients_text", ingredients, source_id="restaurant_menus",
                    observation_id=observation_id, source_url=source_url, verification_state="verified",
                    extraction_method=method, scope={"chain": chain, "item": item})
    if new:
        store.open_origin_gaps(conn, fid, pid)
    return pid


_ING_LINE = re.compile(r"(?i)^\s*ingredients?\s*:\s*(.*)$")


def split_document(text: str) -> list[tuple[str, str]]:
    """'Item name' line followed by 'INGREDIENTS: ...' (possibly wrapped). Returns [(item, ingredients)]."""
    lines = [l.rstrip() for l in text.splitlines()]
    out, i = [], 0
    while i < len(lines):
        m = _ING_LINE.match(lines[i])
        if m:
            j = i - 1
            while j >= 0 and not lines[j].strip():
                j -= 1
            name = lines[j].strip().rstrip(":") if j >= 0 else ""
            body = [m.group(1).strip()]
            k = i + 1
            while k < len(lines) and lines[k].strip() and not _ING_LINE.match(lines[k]) and not (
                    k + 1 < len(lines) and _ING_LINE.match(lines[k + 1])):
                body.append(lines[k].strip())
                k += 1
            ing = re.sub(r"\s+", " ", " ".join(body)).strip()
            if name and len(name) < 120 and len(ing) > 3 and not _ING_LINE.match(name):
                out.append((name, ing))
            i = k
        else:
            i += 1
    return out


@handler("restaurant.document")
def h_restaurant_document(ctx: Ctx):
    """A chain's ingredient statement (PDF or HTML) covering many menu items."""
    url, chain = ctx.payload["url"], ctx.payload["chain"]
    if url.lower().split("?")[0].endswith(".pdf"):
        from pypdf import PdfReader
        path = ctx.fetch_to_file("restaurant_menus", url)
        text = "\n".join(pg.extract_text() or "" for pg in PdfReader(path).pages)
    else:
        text = html_to_text(ctx.get_bytes("restaurant_menus", url).decode("utf-8", "replace"))
    items = split_document(text)
    method = "deterministic"
    if not items:
        fixture = ctx.payload.get("_fixture_model_output") if ctx.is_fixture else None
        out = fixture or call_model(ctx.conn, [{"type": "text", "text":
            "List every menu item and its ingredient statement exactly as written. JSON: {\"items\": [{\"item\", "
            f"\"ingredients\"}}]}}.\n<document url='{url}'>\n{text[:120000]}\n</document>"}], ctx.job.get("id"))
        items = [(x["item"], x["ingredients"]) for x in out.get("items") or [] if x.get("item") and x.get("ingredients")]
        method = "ai"
    norm_doc = _norm(text)
    n = 0
    with ctx.conn.transaction():
        obs = store.observe(ctx.conn, "restaurant_menus", url, {"items": len(items), "method": method}, url=url,
                            is_fixture=ctx.is_fixture)
        chain_id(ctx.conn, chain, ctx.payload.get("website"))
        for item, ing in items:
            if _norm(ing) not in norm_doc or _norm(item) not in norm_doc:
                store.review(ctx.conn, "menu_extraction", f"{url}:{item[:60]}", "Item text not found verbatim", {"item": item})
                continue
            store_menu_item(ctx.conn, chain, item, ing, source_url=url, observation_id=obs, method=method,
                            is_fixture=ctx.is_fixture)
            n += 1
    store.mark_fetch(ctx.conn, "restaurant_menus", f"doc:{chain}", ok=True, items=n)


# ------------------------------------------------------------------ certified business directories
_HMS_BLOCK = re.compile(
    r"(?m)^(?P<name>[^\n]{2,100})\n(?P<addr>[^\n]*\b\d{5}\b[^\n]*)\n(?:[^\n]*\n){0,8}?Expire at (?P<exp>[A-Za-z]{3,9} \d{1,2}, \d{4})"
    r"\s*\n\s*Products:\s*(?P<products>[^\n]*)")


@handler("certifier.directory_page")
def h_certifier_directory(ctx: Ctx):
    """Certifier's public list of currently certified businesses -> certificates with holder names."""
    import datetime
    from .imports import import_halal_certificate
    url, issuer = ctx.payload["url"], ctx.payload["issuer"]
    page = html_to_text(ctx.get_bytes("certifier_notices", url).decode("utf-8", "replace"))
    rows = [m.groupdict() for m in _HMS_BLOCK.finditer(page)]
    if not rows:
        fixture = ctx.payload.get("_fixture_model_output") if ctx.is_fixture else None
        out = fixture or call_model(ctx.conn, [{"type": "text", "text":
            "List certified businesses exactly as written. JSON: {\"rows\": [{\"name\", \"addr\", \"exp\" (as written), "
            f"\"products\"}}]}}.\n<page url='{url}'>\n{page[:120000]}\n</page>"}], ctx.job.get("id"))
        rows = [r for r in out.get("rows") or [] if r.get("name") and _norm(r["name"]) in _norm(page)]
    n = 0
    with ctx.conn.transaction():
        store.observe(ctx.conn, "certifier_notices", url, {"rows": len(rows)}, url=url, is_fixture=ctx.is_fixture)
        for r in rows:
            exp = None
            try:
                exp = datetime.datetime.strptime(r["exp"].strip(), "%b %d, %Y").date().isoformat() if r.get("exp") else None
            except ValueError:
                pass
            from ..companies import name_key
            import_halal_certificate(ctx.conn, {
                "issuer": issuer, "certificate_number": f"{issuer}:{name_key(r['name'])}:{name_key(r.get('addr') or '')[:40]}",
                "holder": r["name"].strip(), "exact_wording": f"Certified (listed by {issuer})",
                "scope_text": r.get("products"), "status": "Certified", "expires_at": exp,
                "verification_url": url, "products": []}, is_fixture=ctx.is_fixture)
            n += 1
    store.mark_fetch(ctx.conn, "certifier_notices", f"directory:{url}", ok=True, items=n)
