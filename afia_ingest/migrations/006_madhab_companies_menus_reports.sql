-- Four-school (Hanafi, Maliki, Shafi'i, Hanbali) assessments, company profiles,
-- restaurant menu items, daily reports, worker health.

ALTER TABLE products DROP CONSTRAINT products_product_kind_check;
ALTER TABLE products ADD CONSTRAINT products_product_kind_check CHECK (product_kind IN (
    'food','drink','supplement','produce','cosmetic','personal_care','otc_drug','rx_drug','vaccine',
    'consumer_good','apparel','footwear','accessory','household','pet_food','book','menu_item','unknown'));
ALTER TABLE product_identifiers DROP CONSTRAINT product_identifiers_scheme_check;
ALTER TABLE product_identifiers ADD CONSTRAINT product_identifiers_scheme_check CHECK (scheme IN (
    'gtin','plu','ndc_package','ndc_product','spl_set_id','isbn13','fdc_id','off_code','ol_edition',
    'gbooks_id','traceability_code','style_code','menu_item'));
-- Every product already has its own stable Afia id (products.id, uuid). Add a short public number too.
ALTER TABLE products ADD COLUMN afia_no bigserial UNIQUE;

-- Versioned reference of school positions. A ruleset is 'draft' until an Afia scholar approves it.
CREATE TABLE madhab_rulesets (
    version      integer PRIMARY KEY,
    status       text NOT NULL CHECK (status IN ('draft','approved','retired')),
    approved_by  text,
    approved_at  timestamptz,
    notes        text,
    created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE madhab_rules (
    ruleset_version integer NOT NULL REFERENCES madhab_rulesets(version),
    rule_key        text NOT NULL,          -- e.g. 'pork_ingested', 'shellfish_non_shrimp'
    school          text NOT NULL CHECK (school IN ('hanafi','maliki','shafii','hanbali')),
    position        text NOT NULL CHECK (position IN ('permissible','permissible_conditional','disliked',
                        'disputed','doubtful','caution','impermissible','impermissible_unless_necessity')),
    summary         text NOT NULL,
    references_to_verify text,
    PRIMARY KEY (ruleset_version, rule_key, school)
);
CREATE TABLE product_madhab_assessments (
    product_id      uuid NOT NULL REFERENCES products(id),
    school          text NOT NULL CHECK (school IN ('hanafi','maliki','shafii','hanbali')),
    position        text NOT NULL,          -- worst applicable position, or 'no_issue_found' / 'insufficient_data'
    reasons         jsonb NOT NULL,         -- [{rule_key, position, item, component, summary, evidence}]
    ruleset_version integer NOT NULL REFERENCES madhab_rulesets(version),
    ruleset_status  text NOT NULL,
    updated_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (product_id, school)
);

-- Companies: brand owners, manufacturers, certificate holders, restaurant chains.
CREATE TABLE companies (
    id            bigserial PRIMARY KEY,
    name          text NOT NULL,
    name_key      text NOT NULL UNIQUE,      -- normalized
    company_kind  text,                      -- manufacturer | brand_owner | restaurant_chain | certified_business
    parent        text,
    updated_at    timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE company_profiles (
    company_id              bigint PRIMARY KEY REFERENCES companies(id),
    brands                  text[] NOT NULL DEFAULT '{}',
    products_total          integer NOT NULL DEFAULT 0,
    products_pork_stated    integer NOT NULL DEFAULT 0,   -- current labels
    products_alcohol_stated integer NOT NULL DEFAULT 0,
    pork_history            integer NOT NULL DEFAULT 0,   -- products whose any label version stated pork
    alcohol_history         integer NOT NULL DEFAULT 0,
    first_pork_seen         timestamptz,
    last_pork_seen          timestamptz,
    halal_certs_active      integer NOT NULL DEFAULT 0,
    halal_certs_lapsed      integer NOT NULL DEFAULT 0,
    certifiers              text[] NOT NULL DEFAULT '{}',
    pork_notices            integer NOT NULL DEFAULT 0,
    brand_statements        jsonb NOT NULL DEFAULT '[]'::jsonb,
    example_products        jsonb NOT NULL DEFAULT '[]'::jsonb,   -- evidence examples with source URLs
    updated_at              timestamptz NOT NULL DEFAULT now()
);

-- Restaurants: one row per chain, menu items are products (kind 'menu_item').
CREATE TABLE restaurant_chains (
    id          bigserial PRIMARY KEY,
    name        text NOT NULL UNIQUE,
    website     text,
    halal_note  text,          -- e.g. 'halal only at specific certified locations'
    company_id  bigint REFERENCES companies(id)
);

CREATE TABLE daily_reports (
    report_date  date PRIMARY KEY,
    body         jsonb NOT NULL,
    text         text NOT NULL,
    delivered_to text[] NOT NULL DEFAULT '{}',
    delivery_error text,
    created_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE worker_health (
    worker_id      text PRIMARY KEY,
    last_beat      timestamptz NOT NULL,
    last_job_at    timestamptz,
    jobs_done      bigint NOT NULL DEFAULT 0,
    current_job    bigint,
    current_since  timestamptz
);

CREATE VIEW v_product_madhab AS
SELECT p.id AS product_id, p.afia_no, p.product_kind, p.canonical_name, p.brand,
       jsonb_object_agg(a.school, jsonb_build_object('position', a.position, 'reasons', a.reasons)) AS schools,
       max(a.ruleset_version) AS ruleset_version, max(a.ruleset_status) AS ruleset_status
  FROM products p JOIN product_madhab_assessments a ON a.product_id = p.id
 GROUP BY p.id;

-- Company name normalization used for grouping (mirrors companies.name_key in Python).
CREATE FUNCTION afia_name_key(t text) RETURNS text LANGUAGE sql IMMUTABLE AS $$
  SELECT btrim(regexp_replace(regexp_replace(regexp_replace(lower(coalesce(t,'')),
         '[®™©.,''’&]', ' ', 'g'),
         '\m(inc|llc|ltd|co|corp|corporation|company|the|usa|us|na|brands?|foods?)\M', ' ', 'g'),
         '\s+', ' ', 'g'))
$$;
CREATE INDEX products_company_key ON products (afia_name_key(COALESCE(manufacturer, brand))) WHERE merged_into IS NULL;

-- Recreate so the view includes columns added since (afia_no, merged_into, concerns flags).
DROP VIEW v_product_current;
CREATE VIEW v_product_current AS
SELECT p.*,
       (SELECT jsonb_agg(jsonb_build_object('scheme', i.scheme, 'value', i.value, 'market', i.market))
          FROM product_identifiers i WHERE i.product_id = p.id) AS identifiers,
       (SELECT jsonb_agg(jsonb_build_object(
                 'formulation_id', f.id, 'market', f.market, 'list_kind', f.list_kind,
                 'ingredients_text', f.ingredients_text, 'completeness', f.completeness,
                 'source_id', f.source_id, 'source_url', f.source_url,
                 'first_seen_at', f.first_seen_at, 'label_version', f.label_version)
                 ORDER BY f.first_seen_at DESC)
          FROM formulations f WHERE f.product_id = p.id AND f.is_current) AS current_formulations
  FROM products p;

