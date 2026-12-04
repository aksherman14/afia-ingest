-- Style codes (brand + model/style number) as an exact identifier for apparel and footwear pages,
-- certificate holder names for certifier notices, and product merge bookkeeping.
ALTER TABLE product_identifiers DROP CONSTRAINT product_identifiers_scheme_check;
ALTER TABLE product_identifiers ADD CONSTRAINT product_identifiers_scheme_check CHECK (scheme IN (
    'gtin','plu','ndc_package','ndc_product','spl_set_id','isbn13','fdc_id','off_code','ol_edition',
    'gbooks_id','traceability_code','style_code'));
ALTER TABLE certifications ADD COLUMN holder text;          -- certified company as named on the certificate
ALTER TABLE products ADD COLUMN merged_into uuid REFERENCES products(id);
CREATE INDEX certifications_holder ON certifications (lower(issuer), lower(holder));

-- Every status notice a certifier publishes (revoked, suspended, delisted...), kept as facts.
-- Applied to a certificate only on exact certificate number or exact holder name within the issuer.
CREATE TABLE certifier_status_notices (
    id             bigserial PRIMARY KEY,
    issuer         text NOT NULL,
    company        text,
    certificate_number text,
    status         text NOT NULL,
    effective_date date,
    exact_wording  text,
    source_url     text NOT NULL,
    retrieved_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE NULLS NOT DISTINCT (issuer, company, certificate_number, status, effective_date)
);
