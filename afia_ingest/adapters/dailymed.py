"""DailyMed SPL labels: package NDCs, active/inactive ingredients, strength, form,
labeler, label version. Each package NDC is its own product (that is what a
shopper scans); its drug barcode (UPC '3' + 10-digit NDC) is derived exactly."""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET

from .. import store
from ..identifiers import InvalidIdentifier, gtin_check_digit, normalize_ndc
from ..registry import Ctx, handler
from .notices import relink_identifier

NS = {"v3": "urn:hl7-org:v3"}
BASE = "https://dailymed.nlm.nih.gov/dailymed/services/v2"
DOC_KIND = {"34391-3": "rx_drug", "34390-5": "otc_drug", "53452-5": "otc_drug", "53404-0": "vaccine"}  # Rx, OTC, OTC (alt)
ACTIVE = {"ACTIB", "ACTIM", "ACTIR"}
INACTIVE = {"IACT"}


def ndc10_digits(raw: str) -> str | None:
    """10-digit NDC as printed (4-4-2, 5-3-2, 5-4-1), digits only."""
    parts = raw.split("-")
    if len(parts) == 3 and sum(len(p) for p in parts) == 10:
        return "".join(parts)
    return None


def drug_upc(raw_ndc: str) -> str | None:
    d = ndc10_digits(raw_ndc)
    if not d:
        return None
    body = "3" + d
    return (body + str(gtin_check_digit(body))).zfill(14)


def package_size(num, unit_name: str | None, package_form: str | None) -> str | None:
    """'30 TABLET in 1 BOTTLE' from the package quantity. None when the SPL states no amount:
    the package type alone (BOX, BOTTLE) is not a size."""
    if num is None or not num.get("value"):
        return None
    v = num.get("value")
    try:
        v = f"{float(v):g}"
    except ValueError:
        pass
    unit = num.get("unit")
    unit = unit_name if unit in (None, "", "1") else unit
    out = f"{v} {unit}".strip() if unit else v
    return f"{out} in 1 {package_form}" if package_form else out


def parse_spl(xml_text: str) -> dict:
    root = ET.fromstring(xml_text)
    doc_code = root.find("v3:code", NS).get("code")
    setid = root.find("v3:setId", NS).get("root")
    version = root.find("v3:versionNumber", NS).get("value")
    eff = root.find("v3:effectiveTime", NS).get("value")
    labeler = root.findtext(".//v3:author//v3:representedOrganization/v3:name", default=None, namespaces=NS)
    products = []
    for mp in root.iter("{urn:hl7-org:v3}manufacturedProduct"):
        inner = mp.find("v3:manufacturedProduct", NS)
        if inner is None:
            inner = mp.find("v3:manufacturedMedicinalProduct", NS)
        if inner is None:
            continue
        name = inner.findtext("v3:name", default="", namespaces=NS).strip()
        form = (inner.find("v3:formCode", NS).get("displayName") if inner.find("v3:formCode", NS) is not None else None)
        prod_ndc = inner.find("v3:code", NS).get("code") if inner.find("v3:code", NS) is not None else None
        ings = []
        for ing in inner.findall("v3:ingredient", NS):
            cls = ing.get("classCode")
            sub = ing.find("v3:ingredientSubstance", NS)
            if sub is None:
                continue
            sname = sub.findtext("v3:name", default="", namespaces=NS).strip()
            unii = sub.find("v3:code", NS).get("code") if sub.find("v3:code", NS) is not None else None
            strength = None
            num = ing.find("v3:quantity/v3:numerator", NS)
            den = ing.find("v3:quantity/v3:denominator", NS)
            if num is not None and num.get("value"):
                strength = f"{num.get('value')} {num.get('unit', '')}".strip()
                if den is not None and den.get("value") and den.get("unit") not in (None, "1"):
                    strength += f" per {den.get('value')} {den.get('unit')}"
                elif den is not None and den.get("value") not in (None, "1"):
                    strength += f" per {den.get('value')}"
            role = "active" if cls in ACTIVE else "inactive" if cls in INACTIVE else None
            if role:
                ings.append({"name": sname, "role": role, "unii": unii, "strength_text": strength,
                             "quantity": float(num.get("value")) if role == "active" and num is not None and num.get("value") else None,
                             "unit": num.get("unit") if role == "active" and num is not None else None})
        packages = []
        unit_name = (form or "").split(",")[0].strip() or None
        for ac in inner.iter("{urn:hl7-org:v3}asContent"):
            pkg = ac.find("v3:containerPackagedProduct", NS)
            if pkg is None:
                continue
            c = pkg.find("v3:code", NS)
            if c is not None and c.get("code"):
                desc = pkg.find("v3:formCode", NS)
                pform = desc.get("displayName") if desc is not None else None
                # An outer package holds inner packages (1 BOTTLE in 1 CARTON), not doses.
                inner_pkg = pkg.find("v3:asContent/v3:containerPackagedProduct/v3:formCode", NS)
                unit = inner_pkg.get("displayName") if inner_pkg is not None else unit_name
                packages.append({"ndc": c.get("code"), "package_form": pform,
                                 "size_text": package_size(ac.find("v3:quantity/v3:numerator", NS), unit, pform)})
        # Keep only outermost-and-inner unique package NDCs.
        seen, uniq = set(), []
        for p in packages:
            if p["ndc"] not in seen:
                seen.add(p["ndc"]); uniq.append(p)
        if name or ings:
            products.append({"name": name, "dosage_form": form, "product_ndc": prod_ndc,
                             "ingredients": ings, "packages": uniq})
    # Narrative sections (description etc.) often state a substance's animal source.
    text = "\n".join(" ".join("".join(t.itertext()).split()) for t in root.iter("{urn:hl7-org:v3}text"))
    return {"text": text, "setid": setid, "version": version, "effective": eff, "doc_code": doc_code,
            "kind": DOC_KIND.get(doc_code, "otc_drug"), "labeler": labeler, "products": products}


def ingest_spl(conn, xml_text: str, *, is_fixture=False) -> list[str]:
    spl = parse_spl(xml_text)
    url = f"https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid={spl['setid']}"
    pids = []
    with conn.transaction():
        # Full label text is not kept (large); sentences naming an animal source are saved as claims below.
        obs = store.observe(conn, "dailymed", f"{spl['setid']}:v{spl['version']}",
                            {"spl": {k: v for k, v in spl.items() if k != "text"}}, url=url, is_fixture=is_fixture)
        for prod in spl["products"]:
            actives = [i for i in prod["ingredients"] if i["role"] == "active"]
            strength = "; ".join(f"{a['name']} {a['strength_text']}" for a in actives if a["strength_text"]) or None
            for pkg in prod["packages"]:
                try:
                    scheme, ndc = normalize_ndc(pkg["ndc"])
                except InvalidIdentifier:
                    store.review(conn, "bad_identifier", f"ndc:{pkg['ndc']}", "Unparseable NDC in SPL",
                                 {"setid": spl["setid"]})
                    continue
                if scheme != "ndc_package":
                    continue
                pid, created = store.get_or_create_product(
                    conn, "ndc_package", ndc, kind=spl["kind"], fields={
                        "canonical_name": prod["name"], "manufacturer": spl["labeler"], "brand": prod["name"],
                        "strength": strength, "dosage_form": prod["dosage_form"],
                        "size_text": pkg.get("size_text")},
                    source_id="dailymed", raw_value=pkg["ndc"], is_fixture=is_fixture)
                # The set id is shared by several packages, so it is kept as a claim, not an identifier.
                upc = drug_upc(pkg["ndc"])
                if upc:
                    store.add_identifier(conn, pid, "gtin", upc, source_id="dailymed", raw_value=pkg["ndc"])
                    relink_identifier(conn, "gtin", upc)
                if created:
                    relink_identifier(conn, "ndc_package", ndc)
                    relink_identifier(conn, "ndc_product", ndc.rsplit("-", 1)[0])
                text = "; ".join(f"{i['role'].upper()}: {i['name']}" + (f" {i['strength_text']}" if i["strength_text"] else "")
                                 for i in prod["ingredients"])
                fid, _ = store.store_formulation(
                    conn, pid, market="US", source_id="dailymed", observation_id=obs, source_url=url,
                    ingredients_text=text or None, parsed=None, list_kind="drug_label",
                    label_version=f"setid {spl['setid']} v{spl['version']}",
                    effective_from=spl["effective"][:8] if spl.get("effective") else None,
                    structured_items=prod["ingredients"],
                    completeness="complete" if prod["ingredients"] else "unavailable")
                from ..animal import scan_formulation
                scan_formulation(conn, fid, document_text=spl.get("text"), source_url=url, source_id="dailymed")
                if pkg.get("package_form"):
                    store.add_claim(conn, "product", pid, "package_type", pkg["package_form"], source_id="dailymed",
                                    observation_id=obs, source_url=url, verification_state="verified",
                                    scope={"ndc_package": ndc})
                store.add_claim(conn, "product", pid, "spl_set_id", spl["setid"], source_id="dailymed",
                                observation_id=obs, source_url=url, verification_state="verified",
                                scope={"ndc_package": ndc, "version": spl["version"]})
                pids.append(pid)
    return pids


@handler("dm.updates")
def h_dm_updates(ctx: Ctx):
    cursor = store.get_cursor(ctx.conn, "dailymed", "updates")
    since = cursor.get("since", ctx.payload.get("since", "2026-01-01"))
    page = ctx.checkpoint.get("page", 1)
    newest = since
    while True:
        data = ctx.get_json("dailymed", f"{BASE}/spls.json",
                            {"published_date": since, "published_date_comparison": "gte",
                             "pagesize": 100, "page": page})
        for d in data.get("data", []):
            ctx.enqueue("dm.spl", f"dm.spl:{d['setid']}:{d.get('spl_version')}", {"setid": d["setid"]},
                        priority="refresh")
            pd = d.get("published_date")
            if pd:
                from .notices import _date
                dd = _date(pd)
                if dd:
                    newest = max(newest, dd.strftime("%Y-%m-%d"))
        meta = data.get("metadata", {})
        ctx.heartbeat({"page": page})
        if not meta.get("next_page") or page >= int(meta.get("total_pages", page)):
            break
        page += 1
    store.mark_fetch(ctx.conn, "dailymed", "updates", ok=True, cursor={"since": newest})


@handler("dm.spl")
def h_dm_spl(ctx: Ctx):
    setid = ctx.payload["setid"]
    xml = ctx.get_bytes("dailymed", f"{BASE}/spls/{setid}.xml").decode("utf-8")
    ingest_spl(ctx.conn, xml, is_fixture=ctx.is_fixture)


@handler("dm.ndc")
def h_dm_ndc(ctx: Ctx):
    """Exact lookup of one package NDC (e.g. from a recall) -> its SPL."""
    ndc = ctx.payload["ndc"]
    data = ctx.get_json("dailymed", f"{BASE}/spls.json", {"ndc": ndc})
    for d in data.get("data", []):
        ctx.enqueue("dm.spl", f"dm.spl:{d['setid']}:{d.get('spl_version')}", {"setid": d["setid"]}, priority="gap")
