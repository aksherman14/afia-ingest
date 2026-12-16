"""Source registry: access, reuse terms, attribution and rate limits.

Confirm terms before enabling in production; notes record what was checked.
"""
from __future__ import annotations

from .config import settings
from .db import Jsonb  # noqa: F401

SOURCES = [
    dict(id="openfoodfacts", name="Open Food Facts", publisher="Open Food Facts", source_kind="api",
         base_url="https://world.openfoodfacts.org", license="ODbL 1.0 (database), DbCL (contents), CC BY-SA (images)",
         reuse_terms="Share-alike for derived databases; attribute Open Food Facts.",
         attribution="Data from Open Food Facts (openfoodfacts.org), ODbL", rate_per_minute=15,
         notes="Crowdsourced; label text is contributor-entered. Prefer manufacturer label when they disagree. "
               "Daily delta exports at static.openfoodfacts.org/data/delta/."),
    dict(id="openbeautyfacts", name="Open Beauty Facts", publisher="Open Food Facts", source_kind="api",
         base_url="https://world.openbeautyfacts.org", license="ODbL 1.0 / DbCL / CC BY-SA images",
         reuse_terms="Share-alike; attribute Open Beauty Facts.",
         attribution="Data from Open Beauty Facts, ODbL", rate_per_minute=30),
    dict(id="openproductsfacts", name="Open Products Facts", publisher="Open Food Facts", source_kind="api",
         base_url="https://world.openproductsfacts.org", license="ODbL 1.0 / DbCL",
         reuse_terms="Share-alike; attribute Open Products Facts.",
         attribution="Data from Open Products Facts, ODbL", rate_per_minute=30),
    dict(id="openfda_enforcement", name="openFDA Enforcement Reports", publisher="U.S. FDA",
         source_kind="api", base_url="https://api.fda.gov", license="Public domain (CC0)",
         reuse_terms="No restrictions; openFDA asks not to imply FDA endorsement.",
         attribution="Source: U.S. Food and Drug Administration, openFDA", rate_per_minute=40,
         notes="Without an API key: 1,000 requests/day/IP. Set OPENFDA_API_KEY for 120,000/day."),
    dict(id="fsis_recalls", name="USDA FSIS Recall API", publisher="USDA Food Safety and Inspection Service",
         source_kind="api", base_url="https://www.fsis.usda.gov/fsis/api/recall/v/1",
         license="Public domain (U.S. Government work)", reuse_terms="No restrictions.",
         attribution="Source: USDA FSIS", rate_per_minute=6),
    dict(id="cpsc_recalls", name="CPSC Recalls API", publisher="U.S. Consumer Product Safety Commission",
         source_kind="api", base_url="https://www.saferproducts.gov/RestWebServices/Recall",
         license="Public domain (U.S. Government work)", reuse_terms="No restrictions.",
         attribution="Source: U.S. CPSC", rate_per_minute=10),
    dict(id="dailymed", name="DailyMed SPL", publisher="U.S. National Library of Medicine",
         source_kind="api", base_url="https://dailymed.nlm.nih.gov/dailymed/services/v2",
         license="Public domain (U.S. Government work)", reuse_terms="No restrictions; cite DailyMed.",
         attribution="Source: DailyMed, U.S. National Library of Medicine", rate_per_minute=60),
    dict(id="usda_fdc", name="USDA FoodData Central (Branded Foods)", publisher="USDA Agricultural Research Service",
         source_kind="api", base_url="https://api.nal.usda.gov/fdc/v1", license="CC0 1.0",
         reuse_terms="No restrictions; citation requested.",
         attribution="U.S. Department of Agriculture, FoodData Central", rate_per_minute=15,
         requires_credentials=True,
         notes="Requires a free api.data.gov key (FDC_API_KEY); 1,000 requests/hour."),
    dict(id="usda_oid", name="USDA Organic Integrity Database", publisher="USDA Agricultural Marketing Service",
         source_kind="registry", base_url="https://organic.ams.usda.gov/integrity/",
         license="Public (U.S. Government work)", reuse_terms="No restrictions.",
         attribution="Source: USDA Organic Integrity Database", rate_per_minute=6,
         notes="Bulk export of certified operations (CSV/XLSX) via the site's data history download."),
    dict(id="usda_pdp", name="USDA Pesticide Data Program", publisher="USDA Agricultural Marketing Service",
         source_kind="bulk", base_url="https://www.ams.usda.gov/datasets/pdp",
         license="Public (U.S. Government work)", reuse_terms="No restrictions.",
         attribution="Source: USDA AMS Pesticide Data Program", rate_per_minute=6,
         notes="Annual database files; residue results per sample. Samples are anonymized market samples."),
    dict(id="cdpr_pur", name="California DPR Pesticide Use Reporting", publisher="California Department of Pesticide Regulation",
         source_kind="bulk", base_url="https://www.cdpr.ca.gov/pesticide-use-in-california/",
         license="Public (State of California)", reuse_terms="Attribute CDPR.",
         attribution="Source: California Department of Pesticide Regulation, PUR", rate_per_minute=6,
         notes="Annual county files; application records by section/site, with grower ID anonymized in public files."),
    dict(id="epa_pesticides", name="EPA pesticide assessments", publisher="U.S. EPA", source_kind="manual",
         base_url="https://www.epa.gov/pesticide-science-and-assessing-pesticide-risks",
         license="Public (U.S. Government work)", reuse_terms="No restrictions.",
         attribution="Source: U.S. EPA", rate_per_minute=6),
    dict(id="openlibrary", name="Open Library", publisher="Internet Archive", source_kind="api",
         base_url="https://openlibrary.org", license="Bibliographic data CC0; covers have usage limits",
         reuse_terms="Data free to reuse; cover API is rate limited and for display, attribute Open Library.",
         attribution="Data from Open Library (openlibrary.org)", rate_per_minute=60,
         enabled=False),   # books paused (owner decision 2026-12-04); set True to resume
    dict(id="googlebooks", name="Google Books API", publisher="Google", source_kind="api",
         base_url="https://www.googleapis.com/books/v1", license="Google APIs Terms of Service",
         reuse_terms="Limited caching; attribute Google Books; do not store review text.",
         attribution="Powered by Google Books", rate_per_minute=60, requires_credentials=True,
         notes="Works without a key at low quota; set GOOGLE_BOOKS_API_KEY. Review ToS caching limits before bulk storage.",
         enabled=False),   # books paused
    dict(id="afia_reviewer", name="Afia reviewer decisions", publisher="Afia Marketplace", source_kind="manual",
         license="Internal", reuse_terms="Internal", attribution="Afia reviewer", rate_per_minute=1000),
    dict(id="halal_certifier", name="Halal certificates (imported documents)", publisher="Various certifiers",
         source_kind="manual", license="Per certifier", reuse_terms="Store certificate facts; images only with permission.",
         attribution="Certificate issuer", rate_per_minute=1000,
         notes="No public bulk feeds found for U.S. halal certifiers (IFANCA, HFSAA, ISNA, AHF...). "
               "Requires partner data agreements or manual certificate import."),
    dict(id="manufacturer_web", name="Manufacturer pages (AI-assisted extraction)", publisher="Manufacturer",
         source_kind="ai", license="Per site", reuse_terms="Store facts and short excerpts only; respect robots.txt.",
         attribution="Manufacturer website", rate_per_minute=20, requires_credentials=True,
         notes="Uses ANTHROPIC_API_KEY; every extracted ingredient must appear verbatim in the fetched text."),
    dict(id="ifps_plu", name="IFPS PLU codes", publisher="International Federation for Produce Standards",
         source_kind="manual", license="Check IFPS terms before bulk reuse", reuse_terms="Unconfirmed",
         attribution="IFPS PLU codes", rate_per_minute=1000, notes="Import from licensed CSV."),
    dict(id="muslim_family_reviews", name="Published Muslim family book reviews", publisher="Various",
         source_kind="manual", license="Per publisher", reuse_terms="Metadata + link unless licensed",
         attribution="Review publisher", rate_per_minute=1000),
    dict(id="openpetfoodfacts", name="Open Pet Food Facts", publisher="Open Food Facts", source_kind="api",
         base_url="https://world.openpetfoodfacts.org", license="ODbL 1.0 / DbCL / CC BY-SA images",
         reuse_terms="Share-alike; attribute Open Pet Food Facts.", attribution="Data from Open Pet Food Facts, ODbL",
         rate_per_minute=30),
    dict(id="wikidata", name="Wikidata", publisher="Wikimedia Foundation", source_kind="api",
         base_url="https://query.wikidata.org/sparql", license="CC0 1.0", reuse_terms="No restrictions.",
         attribution="Wikidata", rate_per_minute=20,
         notes="Brand ownership (P127 owned by, P749 parent organization, P176 manufacturer); exact label match only."),
    dict(id="cdc_vaccine_excipients", name="CDC Vaccine Excipient Summary", publisher="U.S. CDC", source_kind="bulk",
         base_url="https://www.cdc.gov/vaccines/", license="Public domain (U.S. Government work)",
         reuse_terms="No restrictions.", attribution="Source: U.S. CDC", rate_per_minute=6,
         notes="Published as a PDF table; convert to CSV (trade_name, vaccine, excipients) and import. "
               "Vaccine labels themselves come from DailyMed."),
    dict(id="user_photo", name="Customer label photos", publisher="Afia app users", source_kind="manual",
         license="Afia terms of service", reuse_terms="Internal evidence after human review",
         attribution="Afia community photo (reviewed)", rate_per_minute=1000),
    dict(id="certifier_notices", name="Halal certifier status notices", publisher="Various certifiers", source_kind="ai",
         license="Per certifier", reuse_terms="Store status facts and short excerpts.", attribution="Certifier notice",
         rate_per_minute=6, notes="Revocation/suspension pages per certifier; configure URLs per certifier."),
    dict(id="upcitemdb", name="UPCitemdb", publisher="UPCitemdb", source_kind="api",
         base_url="https://api.upcitemdb.com/prod/trial/lookup", license="UPCitemdb API terms",
         reuse_terms="Facts (brand, title, model) used for identity matching.", attribution="UPCitemdb",
         rate_per_minute=6, notes="Free plan: 100 lookups/day, no key. Paid plans raise the limit."),
    dict(id="restaurant_menus", name="Restaurant ingredient statements", publisher="Restaurant chains",
         source_kind="feed", license="Per chain website terms", reuse_terms="Store ingredient facts with source link.",
         attribution="Restaurant chain website", rate_per_minute=10,
         notes="Chains are not required to publish full ingredients; some publish allergens only."),
    dict(id="nih_dsld", name="NIH Dietary Supplement Label Database", publisher="NIH Office of Dietary Supplements",
         source_kind="api", base_url="https://dsld.od.nih.gov", license="U.S. government work (public domain)",
         reuse_terms="Free public database; cite DSLD. Label content is as printed by the manufacturer.",
         attribution="Source: Dietary Supplement Label Database, NIH Office of Dietary Supplements",
         rate_per_minute=60, notes="Full labels incl. other ingredients; read by label ID through the public API."),
    dict(id="ttb_permittees", name="TTB List of Permittees", publisher="U.S. Alcohol and Tobacco Tax and Trade Bureau",
         source_kind="bulk", base_url="https://www.ttb.gov/public-information/foia/list-of-permittees",
         license="Public domain (CC0)", reuse_terms="No restrictions.",
         attribution="Source: TTB List of Permittees", rate_per_minute=6,
         notes="Wine producers, distilled spirits plants, importers, wholesalers. Brewers are not published."),
    dict(id="fixture", name="Test fixtures", publisher="Afia (test data)", source_kind="manual",
         license="Test", reuse_terms="Never production", attribution="fixture", rate_per_minute=1000,
         enabled=False),
]


def credentials_ok(source_id: str) -> bool:
    need = {"usda_fdc": settings.fdc_api_key, "manufacturer_web": settings.anthropic_api_key}
    return need.get(source_id, "ok") is not None


def seed_sources(conn) -> None:
    for s in SOURCES:
        cols = ["id", "name", "publisher", "source_kind", "base_url", "license", "reuse_terms",
                "attribution", "requires_credentials", "enabled", "rate_per_minute", "notes"]
        vals = [s.get(c, None) for c in cols]
        vals[cols.index("requires_credentials")] = s.get("requires_credentials", False)
        vals[cols.index("enabled")] = s.get("enabled", True)
        conn.execute(
            f"""INSERT INTO sources ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})
                ON CONFLICT (id) DO UPDATE SET {', '.join(f'{c}=EXCLUDED.{c}' for c in cols[1:] if c != 'enabled')}""",
            vals)
