"""TTB list of permittees (public, CC0): companies holding a federal permit to produce,
import or wholesale wine or distilled spirits. Used for the company record only: a permit is
evidence about the company, never about a particular product. Brewers are not published by TTB."""
from __future__ import annotations

import re
from urllib.parse import urljoin

from .. import store
from ..companies import upsert_company
from ..registry import Ctx, handler

PAGE = "https://www.ttb.gov/public-information/foia/list-of-permittees"
_JSON = re.compile(r"(?:https?://www\.ttb\.gov)?/system/files/[^\s\"'<>]+?FRL_All_Permits\.json", re.I)


def _col(row: dict, *names: str) -> str | None:
    norm = {re.sub(r"[^A-Z]", "", (k or "").upper()): v for k, v in row.items()}
    for n in names:
        v = norm.get(re.sub(r"[^A-Z]", "", n.upper()))
        if v and str(v).strip():
            return str(v).strip()
    return None


def permit_type(file_name: str, permit: str) -> str:
    f = file_name.lower()
    for key, label in (("import", "importer"), ("wholesal", "wholesaler"), ("spirit", "distilled spirits plant"),
                       ("dsp", "distilled spirits plant"), ("wine", "wine producer")):
        if key in f:
            return label
    p = permit.upper()
    return ("distilled spirits plant" if "DSP" in p else "wine producer" if re.search(r"(^|-)BW", p) else
            "importer" if re.search(r"(^|-)I-", p) else "wholesaler" if re.search(r"(^|-)W-", p) else "other")


def ingest_permits(conn, rows: list[dict], file_url: str, *, is_fixture=False) -> int:
    n = 0
    fname = file_url.rsplit("/", 1)[-1]
    with conn.transaction():
        obs = store.observe(conn, "ttb_permittees", fname, {"file": file_url, "rows": len(rows)},
                            url=file_url, is_fixture=is_fixture)
        for r in rows:
            if not isinstance(r, dict):
                continue
            permit = _col(r, "Permit_Number", "PERMIT_NUMBER")
            owner = _col(r, "Owner_Name", "OWNER_NAME")
            operating = _col(r, "Operating_Name", "OPERATING_NAME")
            if not permit or not (owner or operating):
                continue
            cid = upsert_company(conn, operating or owner)
            if owner and operating and owner.lower() != operating.lower():
                upsert_company(conn, owner)
            conn.execute(
                """INSERT INTO company_alcohol_permits (permit_number, company_id, owner_name, operating_name,
                       permit_type, state, source_id, source_url, observation_id)
                   VALUES (%s,%s,%s,%s,%s,%s,'ttb_permittees',%s,%s)
                   ON CONFLICT (permit_number) DO UPDATE SET last_seen=now(),
                       company_id=COALESCE(company_alcohol_permits.company_id, EXCLUDED.company_id),
                       owner_name=COALESCE(company_alcohol_permits.owner_name, EXCLUDED.owner_name),
                       operating_name=COALESCE(company_alcohol_permits.operating_name, EXCLUDED.operating_name),
                       permit_type=COALESCE(company_alcohol_permits.permit_type, EXCLUDED.permit_type),
                       state=COALESCE(company_alcohol_permits.state, EXCLUDED.state)""",
                (permit, cid, owner, operating, _col(r, "Industry_Type", "INDUSTRY_TYPE") or permit_type(fname, permit),
                 _col(r, "State", "STATE"), file_url, obs))
            n += 1
    return n


def permit_rows(data) -> list[dict]:
    """The file is {"Definitions": ["Permit_Number - ...", ...], "Permit Data": [[...], ...]}:
    rows are lists in the order of the definitions."""
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    rows = data.get("Permit Data") or []
    if rows and isinstance(rows[0], dict):
        return rows
    cols = [str(d).split(" - ")[0].strip() for d in data.get("Definitions") or []]
    if not cols:
        cols = ["Permit_Number", "Owner_Name", "Operating_Name", "Street", "City", "State", "Prem_Zip",
                "Prem_County", "Industry_Type", "New_Permit_Flag"]
    return [dict(zip(cols, r)) for r in rows if isinstance(r, list)]


@handler("ttb.permittees")
def h_ttb_permittees(ctx: Ctx):
    import json
    page = ctx.get_bytes("ttb_permittees", PAGE).decode("utf-8", "replace")
    m = _JSON.search(page)
    if not m:
        from ..http import PermanentError
        raise PermanentError("TTB page lists no FRL_All_Permits.json file")
    url = urljoin(PAGE, m.group(0))
    data = json.loads(ctx.get_bytes("ttb_permittees", url).decode("utf-8-sig", "replace"))
    rows = permit_rows(data)
    total = 0
    for i in range(0, len(rows), 2000):
        total += ingest_permits(ctx.conn, rows[i:i + 2000], url, is_fixture=ctx.is_fixture)
        ctx.heartbeat({"rows": i})
    ctx.conn.execute(
        """UPDATE company_profiles cp SET alcohol_permits = x.n
             FROM (SELECT company_id, count(*) n FROM company_alcohol_permits GROUP BY 1) x
            WHERE cp.company_id = x.company_id""")
    store.mark_fetch(ctx.conn, "ttb_permittees", "list", ok=True, items=total, cursor={"file": url})
    ctx.stats.update(permits=total)
