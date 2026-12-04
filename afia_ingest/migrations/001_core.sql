-- Afia product research & ingestion: core schema.
-- Conventions:
--   * source_observations is append-only raw evidence; nothing deletes it.
--   * "current" tables hold the resolved record; history is kept via
--     versioned rows (formulations) or observations (notices).
--   * Agents store evidence. They never write rulings, scores or ages of their own.

CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- ---------------------------------------------------------------- sources
CREATE TABLE sources (
    id                   text PRIMARY KEY,           -- e.g. 'openfoodfacts'
    name                 text NOT NULL,
    publisher            text NOT NULL,
    source_kind          text NOT NULL,              -- feed | api | bulk | registry | manual | ai
    base_url             text,
    license              text,
    reuse_terms          text,
    attribution          text,
    requires_credentials boolean NOT NULL DEFAULT false,
    enabled              boolean NOT NULL DEFAULT true,
    rate_per_minute      integer NOT NULL DEFAULT 30,
    notes                text
);

CREATE TABLE source_fetch_state (
    source_id        text NOT NULL REFERENCES sources(id),
    scope            text NOT NULL DEFAULT 'default',   -- e.g. 'food', 'drug', 'delta'
    last_success_at  timestamptz,
    last_attempt_at  timestamptz,
    cursor           jsonb NOT NULL DEFAULT '{}'::jsonb,
    last_error       text,
    items_last_run   integer,
    PRIMARY KEY (source_id, scope)
);

-- Cross-replica rate limiting: one row per source, slots handed out atomically.
CREATE TABLE source_rate_slots (
    source_id     text PRIMARY KEY REFERENCES sources(id),
    next_slot_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE source_observations (
    id                bigserial PRIMARY KEY,
    source_id         text NOT NULL REFERENCES sources(id),
    source_record_id  text NOT NULL,          -- id within the source (barcode, recall no, setid...)
    source_url        text,
    retrieved_at      timestamptz NOT NULL DEFAULT now(),
    published_at      timestamptz,
    content_hash      text NOT NULL,
    payload           jsonb,
    is_fixture        boolean NOT NULL DEFAULT false,
    UNIQUE (source_id, source_record_id, content_hash)
);
CREATE INDEX ON source_observations (source_id, source_record_id);

-- ---------------------------------------------------------------- products
CREATE TABLE products (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    product_kind    text NOT NULL CHECK (product_kind IN (
                       'food','drink','supplement','produce','cosmetic','personal_care',
                       'otc_drug','rx_drug','consumer_good','book','unknown')),
    canonical_name  text,
    brand           text,
    manufacturer    text,
    variant         text,             -- flavor / scent / shade
    size_value      numeric,
    size_unit       text,
    size_text       text,             -- original quantity string
    strength        text,             -- drugs
    dosage_form     text,             -- drugs
    market          text NOT NULL DEFAULT 'US',   -- ISO country of the record
    language        text,
    jurisdiction    text,
    attributes      jsonb NOT NULL DEFAULT '{}'::jsonb,
    is_fixture      boolean NOT NULL DEFAULT false,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ON products (product_kind);
CREATE INDEX ON products (lower(brand));

CREATE TABLE product_identifiers (
    id          bigserial PRIMARY KEY,
    product_id  uuid NOT NULL REFERENCES products(id),
    scheme      text NOT NULL CHECK (scheme IN (
                   'gtin','plu','ndc_package','ndc_product','spl_set_id','isbn13',
                   'fdc_id','off_code','ol_edition','gbooks_id','traceability_code')),
    value       text NOT NULL,       -- normalized (GTIN-14, ISBN-13, NDC 5-4-2 hyphenated...)
    raw_value   text,
    market      text NOT NULL DEFAULT '',   -- '' when globally unique (GTIN, ISBN)
    source_id   text REFERENCES sources(id),
    created_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (scheme, value, market)
);
CREATE INDEX ON product_identifiers (product_id);

-- ---------------------------------------------------------------- evidence ledger
-- Every material claim, with scope, provenance, license and review state.
CREATE TABLE claims (
    id                     bigserial PRIMARY KEY,
    subject_type           text NOT NULL,       -- product | formulation | notice | certification | edition | work | operation | ingredient
    subject_id             text NOT NULL,
    field                  text NOT NULL,       -- e.g. 'halal_statement', 'ingredients_text', 'organic_label'
    original_value         text,                -- exact published value / allowed excerpt
    normalized_value       jsonb,
    scope                  jsonb NOT NULL DEFAULT '{}'::jsonb,  -- exact entity/market/lot the source supports
    source_id              text NOT NULL REFERENCES sources(id),
    source_observation_id  bigint REFERENCES source_observations(id),
    source_url             text,
    publisher              text,
    published_at           timestamptz,
    effective_at           timestamptz,
    retrieved_at           timestamptz NOT NULL DEFAULT now(),
    verification_state     text NOT NULL DEFAULT 'unverified' CHECK (verification_state IN (
                              'verified','unverified','conflict','needs_review','rejected')),
    identity_issue         text,
    extraction_method      text NOT NULL DEFAULT 'deterministic' CHECK (extraction_method IN (
                              'deterministic','ocr','ai','manual')),
    license                text,
    attribution            text,
    claim_hash             text NOT NULL,
    created_at             timestamptz NOT NULL DEFAULT now(),
    UNIQUE (subject_type, subject_id, field, source_id, claim_hash)
);
CREATE INDEX ON claims (subject_type, subject_id, field);

-- ---------------------------------------------------------------- ingredients
CREATE TABLE ingredients (
    id               bigserial PRIMARY KEY,
    canonical_name   text NOT NULL UNIQUE,
    ingredient_kind  text NOT NULL DEFAULT 'food' CHECK (ingredient_kind IN (
                        'food','additive','inci','excipient','active','material')),
    e_number         text,
    inci_name        text,
    unii             text,
    -- Reference flag: the ingredient's origin varies by supplier (gelatin, natural
    -- flavors, enzymes, glycerin, mono-/diglycerides...). Not a ruling.
    source_dependent boolean NOT NULL DEFAULT false
);

CREATE TABLE ingredient_aliases (
    alias          text NOT NULL,          -- normalized lower-case
    ingredient_id  bigint NOT NULL REFERENCES ingredients(id),
    alias_scheme   text NOT NULL DEFAULT 'name',   -- name | e_number | inci | unii | off_tag
    PRIMARY KEY (alias, alias_scheme)
);

-- A formulation is one version of a product's label in one market.
CREATE TABLE formulations (
    id                      bigserial PRIMARY KEY,
    product_id              uuid NOT NULL REFERENCES products(id),
    market                  text NOT NULL DEFAULT 'US',
    list_kind               text NOT NULL DEFAULT 'ingredients' CHECK (list_kind IN (
                               'ingredients','drug_label','inci','materials')),
    ingredients_text        text,            -- original label text, verbatim
    label_language          text,
    completeness            text NOT NULL CHECK (completeness IN ('complete','partial','unavailable')),
    label_version           text,            -- e.g. SPL version, OFF revision
    content_hash            text NOT NULL,
    first_seen_at           timestamptz NOT NULL DEFAULT now(),
    last_seen_at            timestamptz NOT NULL DEFAULT now(),
    effective_from          timestamptz,
    superseded_at           timestamptz,
    superseded_by           bigint REFERENCES formulations(id),
    is_current              boolean NOT NULL DEFAULT true,
    source_id               text NOT NULL REFERENCES sources(id),
    source_observation_id   bigint REFERENCES source_observations(id),
    source_url              text,
    UNIQUE (product_id, market, list_kind, source_id, content_hash)
);
CREATE INDEX ON formulations (product_id) WHERE is_current;

CREATE TABLE formulation_ingredients (
    id                bigserial PRIMARY KEY,
    formulation_id    bigint NOT NULL REFERENCES formulations(id),
    position          integer NOT NULL,        -- label order (1-based), within parent
    parent_id         bigint REFERENCES formulation_ingredients(id),
    label_text        text NOT NULL,           -- as printed
    normalized_name   text,
    ingredient_id     bigint REFERENCES ingredients(id),
    role              text NOT NULL DEFAULT 'ingredient' CHECK (role IN (
                         'ingredient','active','inactive','material')),
    quantity          numeric,                 -- NULL = not published (never 0 by default)
    unit              text,
    percent           numeric,
    declared_function text,                    -- e.g. 'preservative', 'emulsifier'
    declared_origin   text,                    -- only what the label says, e.g. 'from beef'
    strength_text     text                     -- drugs: '500 mg'
);
CREATE INDEX ON formulation_ingredients (formulation_id);

CREATE TABLE allergen_statements (
    id              bigserial PRIMARY KEY,
    formulation_id  bigint NOT NULL REFERENCES formulations(id),
    statement_kind  text NOT NULL CHECK (statement_kind IN ('contains','may_contain','free_from')),
    allergen        text,             -- normalized tag, e.g. 'milk'
    original_text   text NOT NULL,    -- the item as published, e.g. 'peanuts'
    statement_text  text,             -- full published statement, e.g. 'May contain peanuts and tree nuts.'
    UNIQUE (formulation_id, statement_kind, original_text)
);

-- Origin research for source-dependent ingredients (gelatin, flavors, enzymes...)
CREATE TABLE ingredient_origin_evidence (
    id                       bigserial PRIMARY KEY,
    formulation_ingredient_id bigint NOT NULL REFERENCES formulation_ingredients(id),
    origin_status            text NOT NULL CHECK (origin_status IN ('resolved','unresolved','conflict')),
    origin_value             text,          -- e.g. 'bovine','porcine','plant','microbial','synthetic'
    alcohol_carrier          boolean,       -- NULL = unknown
    label_wording            text,          -- exact wording, e.g. 'natural flavors'
    claim_id                 bigint REFERENCES claims(id),
    checked_sources          jsonb NOT NULL DEFAULT '[]'::jsonb,
    updated_at               timestamptz NOT NULL DEFAULT now(),
    UNIQUE (formulation_ingredient_id)
);

-- ---------------------------------------------------------------- certifications & decisions
CREATE TABLE operations (     -- farms, packers, certified handlers, manufacturers
    id              bigserial PRIMARY KEY,
    name            text NOT NULL,
    operation_kind  text,             -- grower | packer | distributor | handler | manufacturer
    country         text,
    state           text,
    city            text,
    external_ids    jsonb NOT NULL DEFAULT '{}'::jsonb,   -- {'oid_op_id': '...'}
    is_fixture      boolean NOT NULL DEFAULT false,
    UNIQUE NULLS NOT DISTINCT (name, country, state, city)
);

CREATE TABLE certifications (
    id                   bigserial PRIMARY KEY,
    cert_type            text NOT NULL CHECK (cert_type IN ('halal','organic','kosher','other')),
    issuer               text NOT NULL,
    certificate_number   text,
    exact_wording        text,
    scope_text           text,
    scope                jsonb NOT NULL DEFAULT '{}'::jsonb,   -- products / ingredients / operations covered
    market               text,
    status               text,           -- as published: 'Certified', 'Surrendered', 'Suspended'...
    effective_from       date,
    expires_at           date,
    verification_url     text,
    source_id            text NOT NULL REFERENCES sources(id),
    claim_id             bigint REFERENCES claims(id),
    is_fixture           boolean NOT NULL DEFAULT false,
    UNIQUE NULLS NOT DISTINCT (cert_type, issuer, certificate_number)
);

CREATE TABLE certification_links (
    certification_id  bigint NOT NULL REFERENCES certifications(id),
    subject_type      text NOT NULL CHECK (subject_type IN ('product','operation','ingredient')),
    subject_id        text NOT NULL,
    match_basis       text NOT NULL,       -- exact_gtin | certificate_product_list | operation_id ...
    verification_state text NOT NULL DEFAULT 'needs_review',
    PRIMARY KEY (certification_id, subject_type, subject_id)
);

-- Label claims seen on packaging (e.g. 'USDA Organic', a halal logo) - distinct from
-- the certification record that may or may not back them.
CREATE TABLE label_claims (
    id                bigserial PRIMARY KEY,
    product_id        uuid NOT NULL REFERENCES products(id),
    claim_type        text NOT NULL,           -- organic | halal | kosher | non_gmo | ...
    label_wording     text NOT NULL,           -- exact wording or tag
    label_category    text,                    -- organic: '100_percent_organic'|'organic'|'made_with_organic'
    regulatory_min_pct numeric,                -- e.g. 95 for 'organic' (from 7 CFR 205.301)
    exact_pct         numeric,                 -- only when a reliable source publishes it
    certification_id  bigint REFERENCES certifications(id),
    claim_id          bigint REFERENCES claims(id),
    UNIQUE (product_id, claim_type, label_wording)
);

-- Decisions supplied by authorized Afia reviewers. Only imported, never generated.
CREATE TABLE reviewer_decisions (
    id              bigserial PRIMARY KEY,
    subject_type    text NOT NULL,      -- product | formulation | edition | work
    subject_id      text NOT NULL,
    decision_type   text NOT NULL,      -- halal_assessment | book_suitability ...
    decision_value  text NOT NULL,
    reviewer        text NOT NULL,
    decided_at      timestamptz NOT NULL,
    scope           jsonb NOT NULL DEFAULT '{}'::jsonb,
    rule_version    text,
    reasoning       text,
    origin          text NOT NULL DEFAULT 'afia_reviewer' CHECK (origin = 'afia_reviewer'),
    UNIQUE (subject_type, subject_id, decision_type, reviewer, decided_at)
);

-- ---------------------------------------------------------------- notices
CREATE TABLE notices (
    id                    bigserial PRIMARY KEY,
    notice_type           text NOT NULL CHECK (notice_type IN (
                             'recall','market_withdrawal','safety_alert','public_health_alert',
                             'investigation')),
    authority             text NOT NULL,        -- 'FDA','USDA FSIS','CPSC'
    official_id           text NOT NULL,
    source_id             text NOT NULL REFERENCES sources(id),
    source_url            text,
    jurisdiction          text NOT NULL DEFAULT 'US',
    classification        text,
    status                text,                 -- as published: Ongoing / Completed / Terminated / Active / Closed
    is_open               boolean,
    reason                text,
    consumer_instructions text,
    affected_companies    text[],
    published_at          timestamptz,
    source_updated_at     timestamptz,
    closed_at             timestamptz,
    current_observation_id bigint REFERENCES source_observations(id),
    is_fixture            boolean NOT NULL DEFAULT false,
    updated_at            timestamptz NOT NULL DEFAULT now(),
    UNIQUE (authority, official_id)
);

CREATE TABLE notice_affected_items (
    id                 bigserial PRIMARY KEY,
    notice_id          bigint NOT NULL REFERENCES notices(id),
    item_index         integer NOT NULL,
    product_description text,
    brand              text,
    gtins              text[] NOT NULL DEFAULT '{}',
    ndcs               text[] NOT NULL DEFAULT '{}',
    sizes              text[] NOT NULL DEFAULT '{}',
    lots               text[] NOT NULL DEFAULT '{}',   -- empty = not lot-limited per source text
    lot_text           text,                          -- original code info
    expiry_text        text,
    distribution_area  text,
    UNIQUE (notice_id, item_index)
);

CREATE TABLE notice_product_links (
    notice_id          bigint NOT NULL REFERENCES notices(id),
    affected_item_id   bigint NOT NULL REFERENCES notice_affected_items(id),
    product_id         uuid NOT NULL REFERENCES products(id),
    match_basis        text NOT NULL,        -- exact_gtin | exact_ndc_package | exact_ndc_product
    lot_constraints    text[] NOT NULL DEFAULT '{}',   -- applies ONLY to these lots when non-empty
    expiry_text        text,
    verification_state text NOT NULL CHECK (verification_state IN ('verified','needs_review')),
    PRIMARY KEY (notice_id, affected_item_id, product_id)
);

-- ---------------------------------------------------------------- produce & pesticides
CREATE TABLE produce_origins (
    id                   bigserial PRIMARY KEY,
    product_id           uuid NOT NULL REFERENCES products(id),
    commodity            text,
    variety              text,
    grower_operation_id  bigint REFERENCES operations(id),
    packer_operation_id  bigint REFERENCES operations(id),
    distributor_operation_id bigint REFERENCES operations(id),
    country_of_origin    text,
    growing_region       text,
    lot                  text,
    harvest_date         date,
    pack_date            date,
    link_basis           text NOT NULL,   -- packaging | traceability_record | ... (never 'plu_only')
    claim_id             bigint REFERENCES claims(id),
    CHECK (link_basis <> 'plu_only')
);

CREATE TABLE pesticide_evidence (
    id                bigserial PRIMARY KEY,
    evidence_type     text NOT NULL CHECK (evidence_type IN (
                         'application_record','residue_test','crop_monitoring','official_finding')),
    chemical          text NOT NULL,
    chemical_code     text,             -- CAS / EPA PC code / CDPR chem code
    crop              text,
    country           text,
    state             text,
    county            text,
    place_detail      text,             -- e.g. PLSS section, site id
    period_start      date,
    period_end        date,
    match_scope       text NOT NULL CHECK (match_scope IN (
                         'sample','lot','farm','region','crop_national')),
    operation_id      bigint REFERENCES operations(id),
    product_id        uuid REFERENCES products(id),
    sample_id         text,
    lot               text,
    concentration     numeric,
    unit              text,
    detection_limit   numeric,
    tolerance         numeric,
    amount_applied    numeric,
    amount_unit       text,
    source_id         text NOT NULL REFERENCES sources(id),
    source_record_id  text NOT NULL,
    source_url        text,
    claim_id          bigint REFERENCES claims(id),
    is_fixture        boolean NOT NULL DEFAULT false,
    UNIQUE (source_id, source_record_id),
    -- An application record says what was sprayed, not what is on an item.
    CHECK (evidence_type <> 'application_record' OR (product_id IS NULL AND concentration IS NULL
                                                    AND match_scope IN ('farm','region'))),
    CHECK (evidence_type <> 'crop_monitoring' OR match_scope IN ('region','crop_national','sample'))
);

CREATE TABLE pesticide_health_findings (
    id               bigserial PRIMARY KEY,
    chemical         text NOT NULL,
    chemical_code    text,
    authority        text NOT NULL,
    finding_text     text NOT NULL,     -- as published / allowed excerpt
    exposure_route   text,
    dose_conditions  text,
    assessment_date  date,
    source_id        text NOT NULL REFERENCES sources(id),
    source_url       text NOT NULL,
    UNIQUE (chemical, authority, source_url)
);

-- ---------------------------------------------------------------- books
CREATE TABLE book_works (
    id             bigserial PRIMARY KEY,
    title          text NOT NULL,
    authors        text[] NOT NULL DEFAULT '{}',
    ol_work_key    text UNIQUE,
    original_language text
);

CREATE TABLE book_editions (
    product_id        uuid PRIMARY KEY REFERENCES products(id),
    work_id           bigint REFERENCES book_works(id),
    work_link_verified boolean NOT NULL DEFAULT false,
    isbn13            text NOT NULL UNIQUE,
    isbn10            text,
    title             text NOT NULL,
    subtitle          text,
    authors           text[] NOT NULL DEFAULT '{}',
    contributors      jsonb NOT NULL DEFAULT '[]'::jsonb,   -- illustrator, translator...
    publisher         text,
    edition_statement text,
    language          text,
    publication_date  text,           -- as published ('Oct 01, 1988')
    format            text,           -- hardcover / paperback / ebook / audio
    page_count        integer,
    series            text,
    edition_type      text NOT NULL DEFAULT 'standard' CHECK (edition_type IN (
                         'standard','translation','abridged','adaptation','unknown')),
    cover_url         text,           -- only where permitted
    cover_license     text
);

CREATE TABLE book_ratings (
    id            bigserial PRIMARY KEY,
    product_id    uuid REFERENCES products(id),
    work_id       bigint REFERENCES book_works(id),
    applies_to    text NOT NULL CHECK (applies_to IN ('edition','work')),
    source_id     text NOT NULL REFERENCES sources(id),
    source_url    text,
    rating        numeric,
    scale_max     numeric,
    review_count  integer,
    retrieved_at  timestamptz NOT NULL DEFAULT now(),
    published_at  timestamptz,
    UNIQUE NULLS NOT DISTINCT (source_id, applies_to, product_id, work_id)
);

CREATE TABLE book_reviews (
    id              bigserial PRIMARY KEY,
    product_id      uuid REFERENCES products(id),
    work_id         bigint REFERENCES book_works(id),
    applies_to      text NOT NULL CHECK (applies_to IN ('edition','work')),
    review_kind     text NOT NULL,     -- professional | library | muslim_family | publisher
    author          text,
    source_id       text NOT NULL REFERENCES sources(id),
    source_url      text NOT NULL,
    published_at    timestamptz,
    review_text     text,              -- only when license allows; else NULL
    excerpt         text,
    rating          numeric,
    scale_max       numeric,
    age_range_text  text,
    reasoning       text,
    license         text,
    UNIQUE (source_id, source_url)
);

CREATE TABLE book_age_guidance (
    id              bigserial PRIMARY KEY,
    product_id      uuid REFERENCES products(id),
    work_id         bigint REFERENCES book_works(id),
    applies_to      text NOT NULL CHECK (applies_to IN ('edition','work')),
    guidance_type   text NOT NULL CHECK (guidance_type IN (
                       'reading_level','publisher_age_range','content_suitability','maturity_rating')),
    purpose         text NOT NULL CHECK (purpose IN (
                       'independent_reading','read_aloud','content_suitability','unspecified')),
    min_age         integer,
    max_age         integer,
    grade_min       text,
    grade_max       text,
    level_system    text,           -- Lexile, Guided Reading, ...
    level_value     text,
    original_value  text NOT NULL,
    recommender     text NOT NULL,  -- who said it
    source_id       text NOT NULL REFERENCES sources(id),
    source_url      text,
    retrieved_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE NULLS NOT DISTINCT (source_id, guidance_type, original_value, product_id, work_id)
);

CREATE TABLE book_content_notes (
    id           bigserial PRIMARY KEY,
    product_id   uuid REFERENCES products(id),
    work_id      bigint REFERENCES book_works(id),
    applies_to   text NOT NULL CHECK (applies_to IN ('edition','work')),
    theme        text NOT NULL CHECK (theme IN (
                    'profanity','sexual_content','violence','frightening','substance_use',
                    'religious_topics','other')),
    frequency    text,
    intensity    text,
    context      text,
    source_coverage text,          -- e.g. 'full text review', 'publisher summary', 'preview chapters'
    source_id    text NOT NULL REFERENCES sources(id),
    source_url   text NOT NULL,
    UNIQUE (source_id, source_url, theme)
);

-- ---------------------------------------------------------------- research ops
CREATE TABLE review_queue (
    id          bigserial PRIMARY KEY,
    item_type   text NOT NULL,     -- weak_match | identity_conflict | notice_match | ai_extraction ...
    dedupe_key  text NOT NULL,
    reason      text NOT NULL,
    details     jsonb NOT NULL DEFAULT '{}'::jsonb,
    status      text NOT NULL DEFAULT 'open' CHECK (status IN ('open','resolved','rejected')),
    created_at  timestamptz NOT NULL DEFAULT now(),
    resolved_at timestamptz,
    UNIQUE (item_type, dedupe_key)
);

CREATE TABLE research_gaps (
    id              bigserial PRIMARY KEY,
    product_id      uuid NOT NULL REFERENCES products(id),
    field           text NOT NULL,     -- ingredients | origin:<formulation_ingredient_id> | age_guidance ...
    status          text NOT NULL DEFAULT 'open' CHECK (status IN ('open','closed')),
    sources_checked jsonb NOT NULL DEFAULT '[]'::jsonb,   -- [{source, at, result}]
    attempts        integer NOT NULL DEFAULT 0,
    next_retry_at   timestamptz NOT NULL DEFAULT now(),
    priority        integer NOT NULL DEFAULT 50,
    updated_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (product_id, field)
);

-- ---------------------------------------------------------------- jobs
CREATE TABLE jobs (
    id            bigserial PRIMARY KEY,
    kind          text NOT NULL,
    dedupe_key    text NOT NULL,
    payload       jsonb NOT NULL DEFAULT '{}'::jsonb,
    priority      integer NOT NULL,       -- lower runs first
    status        text NOT NULL DEFAULT 'queued' CHECK (status IN (
                     'queued','running','succeeded','failed','dead')),
    run_at        timestamptz NOT NULL DEFAULT now(),
    attempts      integer NOT NULL DEFAULT 0,
    max_attempts  integer NOT NULL DEFAULT 8,
    lease_until   timestamptz,
    worker_id     text,
    checkpoint    jsonb,
    last_error    text,
    will_retry    boolean,
    created_at    timestamptz NOT NULL DEFAULT now(),
    finished_at   timestamptz
);
-- Only one live (queued/running) job per dedupe key.
CREATE UNIQUE INDEX jobs_live_dedupe ON jobs (dedupe_key) WHERE status IN ('queued','running');
CREATE INDEX jobs_claim ON jobs (priority, run_at) WHERE status = 'queued';

CREATE TABLE model_usage (
    id          bigserial PRIMARY KEY,
    day         date NOT NULL DEFAULT current_date,
    model       text NOT NULL,
    input_tokens integer NOT NULL,
    output_tokens integer NOT NULL,
    usd_estimate numeric NOT NULL,
    job_id      bigint,
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE coverage (
    source_id   text NOT NULL REFERENCES sources(id),
    category    text NOT NULL,
    market      text NOT NULL DEFAULT 'US',
    items_seen  bigint NOT NULL DEFAULT 0,
    items_with_ingredients bigint NOT NULL DEFAULT 0,
    last_run_at timestamptz,
    PRIMARY KEY (source_id, category, market)
);
