"""Automatic bulk downloads: USDA PDP residue data, California PUR application data,
CDC vaccine excipient table. Files are streamed to disk, parsed in batches, and
checkpointed so a restart resumes where it stopped."""
from __future__ import annotations

import csv
import io
import json
import pathlib
import re
import zipfile

from .. import store
from ..http import PermanentError
from ..registry import Ctx, handler
from .produce import _parse_date

SEEDS = json.loads((pathlib.Path(__file__).resolve().parents[2] / "config" / "seeds.json").read_text())


def _sniff_rows(text: str) -> list[dict]:
    sample = text[:20000]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters="|,\t^")
    except csv.Error:
        dialect = csv.excel
    return list(csv.DictReader(io.StringIO(text), dialect=dialect))


# ------------------------------------------------------------------ USDA PDP
def ingest_pdp_zip(conn, path: str, year: int, *, is_fixture=False) -> int:
    with zipfile.ZipFile(path) as z:
        tables = {}
        for name in z.namelist():
            if name.lower().endswith((".txt", ".csv")):
                rows = _sniff_rows(z.read(name).decode("latin-1"))
                if rows:
                    tables[name] = rows
    samples = results = None
    for name, rows in tables.items():
        cols = {c.strip().upper() for c in rows[0]}
        if "PESTCODE" in cols and "SAMPLE_PK" in cols:
            results = rows
        elif "SAMPLE_PK" in cols and "COMMOD" in cols:
            samples = rows
    if results is None:
        raise PermanentError("PDP zip: no result file with a header row (SAMPLE_PK, PESTCODE) found")
    by_pk = {r["SAMPLE_PK"]: r for r in samples or []}
    n = 0
    with conn.transaction():
        store.observe(conn, "usda_pdp", f"pdp:{year}", {"files": sorted(tables), "results": len(results)},
                      url=SEEDS["bulk"]["pdp_zip"].format(year=year), is_fixture=is_fixture)
    from .produce import ingest_pdp_result
    batch = 0
    for r in results:
        row = {k.strip().upper(): (v or "").strip() for k, v in r.items() if k}
        row.update({k.strip().upper(): (v or "").strip() for k, v in by_pk.get(row["SAMPLE_PK"], {}).items() if k})
        if batch == 0:
            conn.execute("BEGIN")
        ingest_pdp_result(conn, row, is_fixture=is_fixture, observe=False)
        batch += 1
        n += 1
        if batch >= 5000:
            conn.execute("COMMIT"); batch = 0
    if batch:
        conn.execute("COMMIT")
    return n


@handler("pdp.year")
def h_pdp_year(ctx: Ctx):
    year = int(ctx.payload["year"])
    path = ctx.fetch_to_file("usda_pdp", SEEDS["bulk"]["pdp_zip"].format(year=year))
    n = ingest_pdp_zip(ctx.conn, path, year, is_fixture=ctx.is_fixture)
    store.mark_fetch(ctx.conn, "usda_pdp", f"year:{year}", ok=True, items=n)


# ------------------------------------------------------------------ California PUR
PRODUCE_SITE_HINT = re.compile(
    r"(?i)apple|pear|peach|plum|cherr|grape|berr|citrus|orange|lemon|lime|grapefruit|mandarin|tangerine|avocado|"
    r"tomato|lettuce|spinach|kale|cabbage|broccoli|cauliflower|celery|carrot|onion|garlic|potato|pepper|cucumber|"
    r"melon|squash|pumpkin|bean|pea\b|corn|date|fig|kiwi|pomegranate|olive|almond|walnut|pistachio|apricot|nectarine|"
    r"artichoke|asparagus|herb|cilantro|parsley|mushroom")


def ingest_pur_zip(conn, ctx: Ctx | None, path: str, year: int, *, is_fixture=False, start_file: str | None = None) -> int:
    from .produce import ingest_pur_record
    n = 0
    with zipfile.ZipFile(path) as z:
        names = z.namelist()

        def table(stem):
            for nm in names:
                if pathlib.Path(nm).name.lower().startswith(stem):
                    return _sniff_rows(z.read(nm).decode("latin-1"))
            return []
        chem = {r.get("chem_code", "").strip(): (r.get("chemname") or "").strip() for r in table("chemical")}
        site = {r.get("site_code", "").strip(): (r.get("site_name") or "").strip() for r in table("site")}
        county = {r.get("county_cd", "").strip(): (r.get("couty_name") or r.get("county_name") or "").strip()
                  for r in table("county")}
        files = sorted(nm for nm in names if re.match(r"udc\d{2}_\d{2}\.txt$", pathlib.Path(nm).name.lower()))
        for nm in files:
            if start_file and nm <= start_file:
                continue
            rows = _sniff_rows(z.read(nm).decode("latin-1"))
            conn.execute("BEGIN")
            k = 0
            for r in rows:
                r = {a.strip(): (b or "").strip() for a, b in r.items() if a}
                if not PRODUCE_SITE_HINT.search(site.get(r.get("site_code", ""), "")):
                    continue
                r["year"] = str(year)
                ingest_pur_record(conn, r, chem_names=chem, site_names=site, county_names=county,
                                  is_fixture=is_fixture, observe=False)
                k += 1
                if k % 5000 == 0:
                    conn.execute("COMMIT"); conn.execute("BEGIN")
            conn.execute("COMMIT")
            n += k
            if ctx:
                ctx.heartbeat({"file": nm})
    return n


@handler("pur.year")
def h_pur_year(ctx: Ctx):
    year = int(ctx.payload["year"])
    url = SEEDS["bulk"]["cdpr_pur_zip"].format(year=year)
    path = ctx.fetch_to_file("cdpr_pur", url)
    with ctx.conn.transaction():
        store.observe(ctx.conn, "cdpr_pur", f"pur:{year}", {"url": url}, url=url, is_fixture=ctx.is_fixture)
    n = ingest_pur_zip(ctx.conn, ctx, path, year, is_fixture=ctx.is_fixture, start_file=ctx.checkpoint.get("file"))
    store.mark_fetch(ctx.conn, "cdpr_pur", f"year:{year}", ok=True, items=n)


# ------------------------------------------------------------------ CDC vaccine excipients
_ROW = re.compile(r"^(?P<name>[A-Z][^\n]{1,80}?)\s+(?P<date>\d{1,2}/\d{4}\*?)\s+(?P<contains>.+)$")


def parse_excipient_text(text: str) -> list[dict]:
    """Rows look like 'Adenovirus 10/2019 monosodium glutamate, sucrose, ...' with wrapped continuation lines."""
    rows: list[dict] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or re.match(r"(?i)^(appendix|vaccine (?:excipient|\(trade)|page|\(a\)|continued)", line):
            continue
        m = _ROW.match(line)
        if m:
            rows.append({"trade_name": m.group("name").strip(), "published": m.group("date"),
                         "excipients": m.group("contains").strip()})
        elif rows and (line[0].islower() or line.startswith(("(", ","))):
            rows[-1]["excipients"] += " " + line
    return rows


@handler("cdc.excipients")
def h_cdc_excipients(ctx: Ctx):
    from pypdf import PdfReader
    from .collectors import import_reference_excipients
    url = SEEDS["bulk"]["cdc_vaccine_excipients_pdf"]
    path = ctx.fetch_to_file("cdc_vaccine_excipients", url)
    text = "\n".join(page.extract_text() or "" for page in PdfReader(path).pages)
    rows = parse_excipient_text(text)
    with ctx.conn.transaction():
        store.observe(ctx.conn, "cdc_vaccine_excipients", url, {"rows": rows}, url=url, is_fixture=ctx.is_fixture)
        for r in rows:
            import_reference_excipients(ctx.conn, dict(r, source_url=url))
    store.mark_fetch(ctx.conn, "cdc_vaccine_excipients", ok=True, items=len(rows))
