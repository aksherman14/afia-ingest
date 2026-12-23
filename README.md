![AFIA Product Finder](.github/assets/banner.webp)

# AFIA Product Finder

[![tests](https://github.com/aksherman14/afia-ingest/actions/workflows/tests.yml/badge.svg)](https://github.com/aksherman14/afia-ingest/actions/workflows/tests.yml) ![MCP](https://img.shields.io/badge/MCP-server-2E3B2A) ![Python](https://img.shields.io/badge/Python-2E3B2A?logo=python&logoColor=white) ![PostgreSQL](https://img.shields.io/badge/PostgreSQL-2E3B2A?logo=postgresql&logoColor=white) ![Docker](https://img.shields.io/badge/Docker-2E3B2A?logo=docker&logoColor=white)

The continuous product finder behind the [AFIA Halal Ingredient Scanner](docs/scanner.md). Its workers never wait for a shopper to ask: they keep searching for products, find their ingredients and recalls, verify exactly which product, edition, formulation, package or lot it belongs to, and store it in Postgres with its evidence. Afia's product scanner reads from this database.

## At a glance

| | |
|---|---|
| **The problem** | Shoppers can't tell from a label where an ingredient comes from. |
| **What this does** | Collects products, ingredients, recalls and halal certificates, and stores each fact with its source. |
| **The team** | 15 workers that collect and read, 4 agents that maintain the system |
| **What keeps it safe** | Rules run first, and Claude reads only what they can't. Unclear records go to a person. |
| **Who decides** | A human reviewer. No agent gives a halal ruling. |
| **Proof** | [Published accuracy tests](#accuracy-tests), with the misses listed |

![Agents in three groups: collect, understand and maintain](.github/assets/agents.webp)

## The production run

Workers run day and night. Every fact passes an identity check and a source check before it is stored.

```mermaid
flowchart TD
    S[Scheduler] --> Q[(Job queue)]
    Q --> C[Collectors<br/>recalls, catalogs, certificates]
    C --> I{{Exact barcode,<br/>ISBN or NDC?}}
    I -->|no| RV[Human review]
    I -->|yes| E[(Evidence ledger)]
    E --> R[Label reader]
    R --> V{{Text on the page and<br/>barcode matches?}}
    V -->|no| RV
    V -->|yes| E
    E --> A[Concern scanner and<br/>four-school assessor]
    E --> G[Gap researcher]
    G -->|try the next source| Q
    A --> O[Scanner, reports,<br/>MCP server]
    RV --> E
```

[Both workflows, step by step, with failures and recovery](docs/workflow.md)

## Where AI fits

The workers below are autonomous agents in the operational sense: each one owns a job, runs on a schedule and recovers by itself. Most are deterministic code. A language model (Claude, through the Anthropic API) is used only where structured sources run out.

| AI job | What it does | Guardrail |
|---|---|---|
| Page extraction | Reads ingredients and materials from brand pages | The text must appear word for word on the page, and the barcode must match |
| Label photo reading | Transcribes ingredient labels from images | Always goes to a human reviewer |
| Brand statements | Reads brand FAQ pages about ingredient sources | Checked word for word against the page |

- **Prompt-injection defense:** page content is treated as untrusted data, and output must be strict JSON.
- **Cost control:** a daily budget caps model spend across all workers, and every call is logged.

**Principles**

- **Evidence only.** Agents never issue halal rulings, health scores, medical advice, book ratings or recommended ages. Reviewer decisions are imported as attributed records.
- **Exact identity.** Products are created only from an exact identifier. Similar names never merge.
- **Nothing is overwritten.** A changed label creates a new version, and disagreeing sources are both kept and flagged.

The shopper-facing scanner is a separate, private plugin. See [how it looks and works](docs/scanner.md), or [try it live](https://afiaon.com/halal-scanner/).

**Contents:** [Where AI fits](#where-ai-fits) · [Maintenance agents](#the-agents-that-maintain-it) · [Accuracy tests](#accuracy-tests) · [MCP server](#ask-claude-about-a-product-mcp) · [Layout](#layout) · [Worker agents](#the-15-worker-agents) · [Four schools](#four-schools) · [Reliability](#reliability) · [Deploy](#deploy) · [Run](#run) · [How it runs](#how-it-runs) · [Source status](#source-status)

## The agents that maintain it

These four run in Claude Code when asked. They were added on December 22, 2026.

| Agent | Role | Not allowed to |
|---|---|---|
| [Source builder](.claude/agents/source-builder.md) | Adds or repairs a data source, test first | Go around a block, or guess a missing value |
| [Evidence auditor](.claude/agents/evidence-auditor.md) | Looks for any fact stated more strongly than its proof | Change data, or judge what is halal |
| [Eval runner](.claude/agents/eval-runner.md) | Shows whether a change made label reading better or worse | Edit an expected answer to match the output |
| [Operations watcher](.claude/agents/operations-watcher.md) | Finds stale sources, stuck jobs and rising costs | Restart, requeue or delete anything |

```mermaid
flowchart TD
    W[Operations watcher<br/>finds a problem] --> B[Source builder]
    N[New source] --> B
    B --> T{{Tests}}
    T -->|fail| B
    T -->|pass| P{{Label reading<br/>changed?}}
    P -->|yes| V[Eval runner<br/>before and after]
    P -->|no| U[Evidence auditor]
    V --> U
    U -->|problem| B
    U -->|clean| O{{Owner merges}}
    O --> D[Owner updates<br/>the server]
    D --> W
```

## Accuracy tests

A labeled set of 60 label phrases and 24 invented product pages measures what the pipeline gets right and what slips past its guards. The rules find pork every time it is stated (7 of 7) and get 14 of 24 deliberately hard pages right. Five of the others leave a gap open, and five return text that is not the label. The same page set can score Claude, with cost per page. Method, results and known weak spots: [`evals/`](evals/README.md).

## Ask Claude about a product (MCP)

A small [MCP](https://modelcontextprotocol.io) server lets Claude read the evidence database.

| Tool | Answers |
|---|---|
| `lookup_product` | What is this barcode, ISBN, NDC or PLU, and what does its label say? |
| `halal_evidence` | Which ingredient origins are stated, which concerns and certificates are on file, and what is unknown? |
| `product_recalls` | Which official recalls name it, and for which lots? |
| `search_products` | Which products match this name? |

- **It cannot write.** Every session is opened read-only, and it is meant to run with the read-only login from `deploy/readonly.sql`.
- **It gives no ruling.** Answers carry evidence and unknowns, and every evidence reply says so.

```bash
pip install -r requirements.txt -r requirements-mcp.txt
claude mcp add afia -e PYTHONPATH="$PWD" -e DATABASE_URL=postgresql://scanner_ro:PASSWORD@localhost/afia -- python -m afia_ingest.mcp_server
```

## Layout

```
afia_ingest/
  migrations/001_core.sql   schema (evidence ledger, products, formulations, notices, produce, books, jobs)
  migrations/002_views.sql  read views: v_product_current, v_halal_evidence, v_formulation_additives,
                            v_source_freshness, v_queue_health, v_catalog_coverage
  identifiers.py            GTIN/UPC/EAN (+UPC-E, check digits), ISBN-10/13, NDC layouts, PLU
  ingredients.py            label parser: order, nesting, %, declared origin/alcohol, Contains / May contain
  store.py                  idempotent writes, advisory locks, versioned formulations, claims, gaps, review
  queue.py                  Postgres job queue: SKIP LOCKED, leases, backoff, dead letters
  workers.py                scheduler (periodic jobs, gap sweep, discovery planning) + threaded runtime
  adapters/
    openfoodfacts.py        OFF / Open Beauty Facts / Open Products Facts: barcode, US delta exports, discovery
    notices.py              openFDA enforcement (food/drug/device), USDA FSIS, CPSC; exact-ID linking with lots
    dailymed.py             SPL labels: package NDCs, active/inactive ingredients, strength, form, drug UPC
    fdc.py                  USDA FoodData Central branded foods (needs FDC_API_KEY)
    books.py                Open Library + Google Books: editions, works, ratings, maturity rating
    produce.py              PLU, traceability, USDA Organic Integrity DB, PDP residue, CDPR PUR, EPA findings
    imports.py              halal certificates, reviewer decisions, manufacturer statements, book reviews/age/notes
    ai.py                   optional model extraction (page text validated verbatim; OCR always reviewed)
  concerns.py               concern categories + per-product concern evidence (product_concerns)
  adapters/collectors.py    brand statements, certificate status, vaccines reference, customer photos, ownership
  animal.py                 pork / animal-origin / ethanol evidence for every product type (leather,
                            suede, bristles, fur, down, wool, lard soaps, gelatin, heparin, alcohol)
fixtures/                   clearly marked test data (all names end in "(FIXTURE)")
tests/                      pytest suite
```

## The 15 worker agents

Together they run 47 kinds of job.

| Agent | What it does | How often |
|---|---|---|
| Recalls & safety notices | FDA (food, drug, device), USDA FSIS, CPSC; links by exact barcode/NDC and lot | 30-60 min |
| Food & drink catalog | Open Food Facts (US daily changes + discovery), USDA FoodData Central | 6 h / daily |
| Cosmetics, pet food, goods | Open Beauty / Pet Food / Products Facts | daily |
| Medicines & vaccines | DailyMed labels: active/inactive ingredients, package NDCs, animal-source sentences | 6 h |
| Shoes, clothing, leather | Brand sitemaps -> materials by component; barcode <-> style code via UPCitemdb | weekly |
| Fast-food menus | 21 chains' ingredient pages/documents -> one product per menu item | weekly |
| Books | Open Library + Google Books editions, ratings, maturity | daily |
| Produce & pesticides | PLU, USDA organic registry, USDA residue tests, California spray records | monthly |
| Halal certificates | Certifier directories (certified businesses), revocations/suspensions, expiry | daily |
| Brand statements | Brand FAQ pages on gelatin/enzyme/leather sources | daily |
| Concern scanner | Pork, alcohol, blood, species, insects, intoxicants... on every label | on change |
| Four-school assessor | Hanafi / Maliki / Shafi'i / Hanbali position per product with reasons | on change |
| Company profiler | Halal certificates held, pork/alcohol history, owner/parent | daily |
| Gap researcher | Retries missing ingredients/origins/materials across sources | 15 min |
| Daily reporter & watchdog | 07:00 report (Telegram/email); restarts stuck workers | daily / always |

## Four schools

`product_madhab_assessments` holds, per product id and school, the most restrictive applicable
position (`impermissible`, `impermissible_unless_necessity`, `doubtful`, `disputed`, `disliked`,
`caution`, `permissible_conditional`, `no_issue_found`, `certified_halal`, `insufficient_data`)
with every reason (rule, item, label section, evidence, source URL). Positions come from the
versioned reference in `madhab_rules` (`python -m afia_ingest madhab show`), which ships as
**draft** and is marked approved only by Afia's scholar:
`python -m afia_ingest madhab approve --by "Name"`.

## Reliability

Containers restart on failure and reboot; every loop catches errors and reconnects; a job past its
time limit or a silent worker restarts the process and the job resumes from its checkpoint; a
health check runs every 2 minutes; discovery pauses if the database exceeds `DB_BUDGET_GB`;
memory limits protect the database; logs rotate; failing sources back off without blocking others;
report delivery failures never stop collection.

## Deploy

`deploy/install.sh` sets up a fresh Ubuntu server in one command (Docker, database, workers,
read-only `scanner_ro` login, nightly backups). See `deploy/README.md`.

## Seeds and automatic bulk downloads

`config/seeds.json` holds the starting lists the scheduler works from: brand sites crawled weekly
through their robots.txt sitemaps (adidas, PUMA, New Balance, Vans, Nike, Converse, Reebok,
Dr. Martens, Timberland, Clarks, UGG, Skechers), brand gelatin-source FAQ pages, halal certifier
revocation/suspension/delisting pages (HMS, AHF, ISA), and bulk files downloaded monthly
(USDA PDP yearly zips, California PUR yearly zips filtered to produce crops, CDC vaccine
excipient table). Edit the file to add more; no code change needed.

Shoe and clothing pages rarely print barcodes. Pages are stored under brand + style code, and a
scanned barcode is joined to them only when a barcode database (UPCitemdb, 100 free lookups/day)
returns the same brand and model number. Product pages are read with rules first; the AI model is
used only when rules find nothing on a relevant page.

## Run

```bash
# Local / staging
export DATABASE_URL=postgresql://afia:afia@localhost:5432/afia_staging
python -m afia_ingest migrate                 # schema + source registry (idempotent)
python -m afia_ingest run --concurrency 6     # workers + scheduler; runs until SIGTERM
python -m afia_ingest status                  # freshness, queues, coverage, gaps, review, dead letters
python -m afia_ingest lookup 850027880006     # any GTIN / ISBN / NDC / PLU

# Docker (single host)
cp .env.example .env && docker compose up -d --build
docker compose up -d --scale worker=3          # more replicas; all share one per-source rate budget
docker compose exec worker python -m afia_ingest status

# Staging with fixtures (never production: refused when AFIA_ENV=production)
python -m afia_ingest schedule && python -m afia_ingest drain --fixtures
python -m afia_ingest import oid-csv fixtures/oid.csv

# Tests (use a separate *_test database; the suite resets its schema)
pip install -r requirements-mcp.txt
TEST_DATABASE_URL=postgresql://afia:afia@localhost:5432/afia_test pytest -q
```

Bulk and manual imports: `python -m afia_ingest import <type> <file>` with
`halal-cert | decision | statement | review | age | note | trace | finding` (JSON) or
`plu-csv | oid-csv | pdp-csv | pur-csv` (CSV).

## How it runs

- Priorities: official notices (10) → known data gaps (30) → scheduled refreshes (50) → discovery (70).
- Schedule: FDA food/drug every 30 min, device hourly; FSIS 30 min; CPSC hourly; DailyMed and
  OFF delta every 6 h; gap sweep every 15 min; discovery planning daily (thinnest categories first,
  then brands with few products). No catalog ceiling.
- Durability: one live job per dedupe key; leases are reaped and re-queued with their checkpoint;
  exponential backoff; dead-letter after max attempts with the reason and `will_retry` recorded.
- Rate limits: per source, coordinated in the database across all replicas.
- Identity: products are created only from an exact normalized identifier under an advisory lock.
  Similar names never merge. Identifier clashes go to `review_queue`.
- Evidence: raw `source_observations` are append-only; every material fact is a `claims` row with
  scope, source URL, publisher, dates, license, attribution, verification state and extraction method.
- Labels: a changed label creates a new `formulations` row; the old one is kept with
  `superseded_at`/`superseded_by`. Disagreeing sources are both kept and flagged.
- Gaps: missing fields stay explicitly open in `research_gaps` with every source checked and the next retry.

## Animal origin and pork monitoring

Every stored label, materials list or drug label is scanned for animal-derived
materials and ethanol, item by item and component by component (upper, lining,
sole, bristles...):

- Stated species is recorded: `pig suede`, `pigskin`, `boar bristle`, `sodium lardate`,
  `porcine gelatin`, heparin "derived from porcine intestinal mucosa" → `porcine`;
  cowhide → bovine; lambskin → ovine; and so on.
- `Leather`, `suede`, `gelatin`, `collagen`, `fur`, `natural bristle` with no species →
  animal-derived, species unknown, research gap opened.
- `PU leather`, `vegan leather`, `faux fur`, `synthetic bristles` → not animal.
- `Imitation bacon flavor`, `turkey bacon` → no pork claim either way.
- Ethanol (`Alcohol`, `Alcohol Denat.`, `SD Alcohol`) is flagged; fatty alcohols
  (cetearyl, stearyl, benzyl...) are not.
- Sources for non-food goods: Open Products/Beauty Facts and brand/retailer product
  pages discovered from sitemaps (`site.crawl`, robots.txt respected). Page extraction
  is accepted only if the text appears verbatim on the page and the page shows exactly
  one valid barcode.
- `animal.rescan` re-checks all stored labels whenever the patterns are improved.

Scanner reads: `v_product_porcine_evidence` (per product: porcine_stated,
animal_species_unknown, source_dependent_unknown, ethanol_stated, pork_related_notice,
halal_certificate_on_file, excerpts) and `v_animal_origin_evidence` (per item/component).
These are evidence categories, not halal rulings.

Example: `python -m afia_ingest enqueue site.crawl '{"sitemap_url":"https://brand.example/sitemap.xml","url_pattern":"/p/","kind":"footwear","brand":"Brand"}' --priority discovery`

## Concern evidence (things not permissible or doubtful)

`product_concerns` / `v_product_concerns` holds, per product, each concern category with
its level and evidence (item, component, excerpt, source URL):

| code | stated when | possible when |
|---|---|---|
| pork_porcine | pork, lard, pigskin, boar bristle, porcine gelatin/heparin... | - |
| alcohol | ethanol, wine, beer, rum... named; alcohol carrier declared | vanilla extract (US identity standard) |
| alcohol_imitation | - | non-alcoholic beer/wine, rum/wine flavor |
| blood, human_derived, prohibited_species, equine, shellfish, insect_derived | stated on label/document | - |
| slaughter_unverified | - | meat, poultry, gelatin, rennet, animal fat with no valid halal certificate |
| animal_source_unverified | - | gelatin, glycerin, natural flavors, leather... species not stated |
| intoxicant | THC, cannabis, kratom, kava | CBD / hemp extract |
| tobacco_nicotine | nicotine, tobacco | - |
| cross_contact_pork | label warns of shared facility/equipment with pork | - |
| pork_related_notice | linked recall/alert mentions pork or undeclared species | - |
| halal_certificate_lapsed | linked certificate expired, suspended or revoked | - |
| book_content | sourced content notes | - |

Categories carry an `opinion_note` where recognized views differ (shellfish, horse,
insects, alcohol in cosmetics, tobacco). Concerns are evidence, not rulings; triggers mark a
product for re-evaluation whenever its labels, notices, certificates or notes change.

## Additional collectors

- Brand statements: `brand.statement_page` (AI, verbatim check) or `import brand-statement`.
  Resolves ingredient origins only for that brand, only when the statement covers all
  products or names the barcode.
- Certificate lifecycle: `certifier.notices_page` / `import halal-status`; expiry checked daily.
- Vaccines: DailyMed vaccine labels (kind `vaccine`); CDC excipient table via
  `import vaccine-excipients-csv` (matched to products only through review).
- Pet food: Open Pet Food Facts (kind `pet_food`).
- Customer label photos: the app enqueues `user_photo.submit` with `scanned_code`, `image_url`,
  opaque `submitter_ref`. Transcribed, then reviewed: `python -m afia_ingest photo list`,
  `photo accept <id> --reviewer you@afia`, `photo reject <id> --reviewer ...`.
- Brand ownership: Wikidata owner/parent/manufacturer, exact single match only.

## Source status

No source could be reached live from the build sandbox (its network allowlist blocks them).
Every adapter was verified against fixtures built from the sources' documented formats. Run
the first live staging pass on the deployment host before any large backfill.

| Source | Adapter | Access needed |
|---|---|---|
| openFDA enforcement | live-ready | none (optional free key raises limit to 120k/day) |
| USDA FSIS recalls | live-ready | none |
| CPSC recalls | live-ready | none |
| DailyMed SPL | live-ready | none |
| Open Food / Beauty / Products Facts | live-ready | none; ODbL share-alike applies to derived DB |
| Open Library | live-ready | none |
| Google Books | live-ready | free API key recommended; ToS limits caching |
| USDA FoodData Central | live-ready | free api.data.gov key (`FDC_API_KEY`) |
| USDA Organic Integrity DB | importer | download export CSV from the OID site; confirm column names |
| USDA PDP residue | importer | annual files + code lookup tables from AMS |
| CDPR pesticide use | importer | annual county files + chemical/site code tables |
| AI page/label extraction | live-ready | `ANTHROPIC_API_KEY`; capped by `AI_DAILY_BUDGET_USD` |
| Halal certificates | importer | no public U.S. certifier feeds; partner agreements or manual import |
| IFPS PLU list | importer | confirm IFPS reuse terms |
| Open Pet Food Facts | live-ready | none |
| Wikidata ownership | live-ready | none |
| Brand statement pages / certifier notices | live-ready | `ANTHROPIC_API_KEY`; list of brand FAQ and certifier notice URLs |
| CDC vaccine excipients | importer | convert the CDC PDF table to CSV |
| Customer photos | live-ready | app enqueues jobs; reviewers accept/reject |
| Book reviews / age guidance | importer | licensed providers (e.g. professional review services) or Muslim family review publishers |
