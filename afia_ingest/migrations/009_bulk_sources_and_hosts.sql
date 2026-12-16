-- Bulk imports (Open Food Facts exports, USDA Branded Foods, NIH DSLD, TTB permittees),
-- host refusal tracking, and a 'skipped' job status for work that is no longer needed.

ALTER TABLE jobs DROP CONSTRAINT IF EXISTS jobs_status_check;
ALTER TABLE jobs ADD CONSTRAINT jobs_status_check
    CHECK (status IN ('queued','running','succeeded','failed','dead','skipped'));

-- Sites that refuse automated access: pages on a blocked host are skipped, not retried.
CREATE TABLE IF NOT EXISTS host_access (
    host           text PRIMARY KEY,
    refused        integer NOT NULL DEFAULT 0,
    ok             integer NOT NULL DEFAULT 0,
    last_status    integer,
    blocked_until  timestamptz,
    updated_at     timestamptz NOT NULL DEFAULT now()
);

-- Federal alcohol permits (TTB list of permittees). A permit says the company produces,
-- imports or wholesales alcohol; it says nothing about any one product.
CREATE TABLE IF NOT EXISTS company_alcohol_permits (
    permit_number   text PRIMARY KEY,
    company_id      bigint REFERENCES companies(id),
    owner_name      text,
    operating_name  text,
    permit_type     text,
    state           text,
    source_id       text NOT NULL,
    source_url      text,
    observation_id  bigint,
    first_seen      timestamptz NOT NULL DEFAULT now(),
    last_seen       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS company_alcohol_permits_company ON company_alcohol_permits (company_id);

ALTER TABLE company_profiles ADD COLUMN IF NOT EXISTS alcohol_permits integer NOT NULL DEFAULT 0;

ALTER TABLE product_identifiers DROP CONSTRAINT product_identifiers_scheme_check;
ALTER TABLE product_identifiers ADD CONSTRAINT product_identifiers_scheme_check CHECK (scheme IN (
    'gtin','plu','ndc_package','ndc_product','spl_set_id','isbn13','fdc_id','off_code','ol_edition',
    'gbooks_id','traceability_code','style_code','menu_item','dsld_id'));
