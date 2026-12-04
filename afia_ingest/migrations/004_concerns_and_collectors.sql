-- Concern evidence (things Muslims commonly need to know about) and new collectors.
-- A concern row says WHAT evidence exists and HOW firm it is ('stated' on the label/
-- document vs 'possible'). It is never a halal ruling; Afia's rule version decides.

ALTER TABLE products DROP CONSTRAINT products_product_kind_check;
ALTER TABLE products ADD CONSTRAINT products_product_kind_check CHECK (product_kind IN (
    'food','drink','supplement','produce','cosmetic','personal_care','otc_drug','rx_drug','vaccine',
    'consumer_good','apparel','footwear','accessory','household','pet_food','book','unknown'));
ALTER TABLE products ADD COLUMN concerns_dirty boolean NOT NULL DEFAULT true,
                     ADD COLUMN concerns_checked_at timestamptz;
CREATE INDEX products_concerns_dirty ON products (id) WHERE concerns_dirty;

CREATE TABLE concern_categories (
    code         text PRIMARY KEY,
    label        text NOT NULL,
    description  text NOT NULL,
    opinion_note text,              -- where recognized scholarly views differ
    applies_to   text NOT NULL      -- 'ingestible' | 'all' | 'book'
);

CREATE TABLE product_concerns (
    product_id    uuid NOT NULL REFERENCES products(id),
    concern_code  text NOT NULL REFERENCES concern_categories(code),
    level         text NOT NULL CHECK (level IN ('stated','possible')),
    evidence      jsonb NOT NULL,   -- [{item, component, excerpt, source_id, source_url, basis}]
    rule_version  integer NOT NULL,
    updated_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (product_id, concern_code)
);

-- Mark products for concern re-evaluation whenever their evidence changes.
CREATE FUNCTION mark_product_dirty() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE pid uuid;
BEGIN
  IF TG_TABLE_NAME = 'formulations' THEN pid := NEW.product_id;
  ELSIF TG_TABLE_NAME = 'notice_product_links' THEN pid := NEW.product_id;
  ELSIF TG_TABLE_NAME = 'ingredient_origin_evidence' THEN
    SELECT f.product_id INTO pid FROM formulation_ingredients fi JOIN formulations f ON f.id = fi.formulation_id
     WHERE fi.id = NEW.formulation_ingredient_id;
  ELSIF TG_TABLE_NAME = 'certification_links' THEN
    IF NEW.subject_type = 'product' THEN pid := NEW.subject_id::uuid; END IF;
  ELSIF TG_TABLE_NAME = 'book_content_notes' THEN pid := NEW.product_id;
  END IF;
  IF pid IS NOT NULL THEN UPDATE products SET concerns_dirty = true WHERE id = pid AND NOT concerns_dirty; END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER dirty_f AFTER INSERT OR UPDATE ON formulations FOR EACH ROW EXECUTE FUNCTION mark_product_dirty();
CREATE TRIGGER dirty_n AFTER INSERT OR UPDATE ON notice_product_links FOR EACH ROW EXECUTE FUNCTION mark_product_dirty();
CREATE TRIGGER dirty_o AFTER INSERT OR UPDATE ON ingredient_origin_evidence FOR EACH ROW EXECUTE FUNCTION mark_product_dirty();
CREATE TRIGGER dirty_c AFTER INSERT OR UPDATE ON certification_links FOR EACH ROW EXECUTE FUNCTION mark_product_dirty();
CREATE TRIGGER dirty_b AFTER INSERT OR UPDATE ON book_content_notes FOR EACH ROW EXECUTE FUNCTION mark_product_dirty();

CREATE FUNCTION mark_cert_products_dirty() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  UPDATE products SET concerns_dirty = true
   WHERE id IN (SELECT subject_id::uuid FROM certification_links WHERE certification_id = NEW.id AND subject_type = 'product');
  RETURN NEW;
END $$;
CREATE TRIGGER dirty_cert AFTER UPDATE ON certifications FOR EACH ROW EXECUTE FUNCTION mark_cert_products_dirty();

-- Certificate lifecycle.
ALTER TABLE certifications ADD COLUMN revoked_at date, ADD COLUMN status_source_url text,
                           ADD COLUMN status_checked_at timestamptz;

-- Brand-published ingredient/material source statements (FAQ pages, policies).
CREATE TABLE brand_statements (
    id              bigserial PRIMARY KEY,
    brand           text NOT NULL,           -- normalized lower-case brand
    subject         text NOT NULL,           -- 'gelatin', 'leather', 'enzymes', 'alcohol', 'all ingredients'...
    stated_value    text NOT NULL,           -- normalized: 'bovine', 'porcine', 'plant', 'no_pork', 'no_alcohol'...
    exact_wording   text NOT NULL,
    scope           text NOT NULL CHECK (scope IN ('all_products','named_products','product_line')),
    scope_products  jsonb NOT NULL DEFAULT '[]'::jsonb,   -- gtins or names as published
    market          text NOT NULL DEFAULT 'US',
    published_at    date,
    source_url      text NOT NULL,
    claim_id        bigint REFERENCES claims(id),
    retrieved_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (brand, subject, source_url, exact_wording)
);

-- Ownership: brand -> owner -> parent (neutral facts with source).
CREATE TABLE brand_ownership (
    id           bigserial PRIMARY KEY,
    brand        text NOT NULL,
    owner        text,
    parent       text,
    manufacturer text,
    source_id    text NOT NULL REFERENCES sources(id),
    source_ref   text NOT NULL,          -- e.g. Wikidata QID
    source_url   text,
    retrieved_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (brand, source_id, source_ref)
);

-- Customer label photos submitted from the app (written by the app as jobs; reviewed by humans).
CREATE TABLE label_submissions (
    id             bigserial PRIMARY KEY,
    scanned_code   text NOT NULL,
    product_id     uuid REFERENCES products(id),
    image_url      text NOT NULL,
    submitter_ref  text,                 -- opaque/hashed id from the app, never PII
    status         text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','transcribed','accepted','rejected')),
    transcription  jsonb,
    reviewer       text,
    reviewed_at    timestamptz,
    created_at     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (scanned_code, image_url)
);

-- Reference excipient lists (e.g. CDC vaccine excipient summary), matched to products only via review.
CREATE TABLE reference_excipients (
    id          bigserial PRIMARY KEY,
    source_id   text NOT NULL REFERENCES sources(id),
    trade_name  text NOT NULL,
    vaccine     text,
    excipients  text NOT NULL,          -- as published
    source_url  text,
    published   text,
    UNIQUE (source_id, trade_name)
);

CREATE VIEW v_product_concerns AS
SELECT pc.product_id, p.product_kind, p.canonical_name, pc.concern_code, cc.label, pc.level, cc.opinion_note,
       pc.evidence, pc.rule_version, pc.updated_at
  FROM product_concerns pc JOIN concern_categories cc ON cc.code = pc.concern_code
  JOIN products p ON p.id = pc.product_id;
