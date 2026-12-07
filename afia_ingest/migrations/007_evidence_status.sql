-- Updated operator instructions (Dec 2026): allergens named in ingredients, recall match levels,
-- status-check dates, per-field evidence status. Additive only; existing rows keep their meaning.

-- "Casein hydrolysate (milk)" is evidence that milk is listed in ingredients, separate from a
-- manufacturer "Contains" statement.
ALTER TABLE allergen_statements DROP CONSTRAINT IF EXISTS allergen_statements_statement_kind_check;
ALTER TABLE allergen_statements ADD CONSTRAINT allergen_statements_statement_kind_check
  CHECK (statement_kind IN ('contains','may_contain','free_from','listed_in_ingredients'));

-- When the agency status was last confirmed (separate from when the notice changed).
ALTER TABLE notices ADD COLUMN IF NOT EXISTS status_checked_at timestamptz DEFAULT now();
UPDATE notices SET status_checked_at = updated_at WHERE status_checked_at IS NULL;

-- possible_product: name/brand candidate only. confirmed_product: exact barcode/NDC on the notice.
-- confirmed_lot: a specific package's lot/date verified against the notice (never inferred from a barcode).
ALTER TABLE notice_product_links ADD COLUMN IF NOT EXISTS match_level text NOT NULL DEFAULT 'confirmed_product'
  CHECK (match_level IN ('possible_product','confirmed_product','confirmed_lot'));
ALTER TABLE notice_product_links ADD COLUMN IF NOT EXISTS lot_scope text NOT NULL DEFAULT 'unknown'
  CHECK (lot_scope IN ('all_lots','listed_lots','unknown'));
UPDATE notice_product_links l SET lot_scope = CASE
    WHEN cardinality(l.lot_constraints) > 0 THEN 'listed_lots'
    WHEN i.lot_text IS NULL OR i.lot_text !~* '(lot|batch|use by|exp|best by|code)' THEN 'all_lots'
    ELSE 'unknown' END
  FROM notice_affected_items i WHERE i.id = l.affected_item_id;

-- Each source sync that compared the whole catalog against a regulator feed. A product with
-- identifiers and no matching notice was "checked, nothing found" as of synced_at.
CREATE TABLE IF NOT EXISTS recall_source_syncs (
    source_id   text NOT NULL REFERENCES sources(id),
    scope       text NOT NULL DEFAULT 'default',   -- e.g. enforcement:food, enforcement:drug
    synced_at   timestamptz NOT NULL,
    notices_seen integer,
    PRIMARY KEY (source_id, scope)
);
INSERT INTO recall_source_syncs (source_id, scope, synced_at, notices_seen)
SELECT source_id, scope, last_success_at, items_last_run FROM source_fetch_state
 WHERE source_id IN ('openfda_enforcement','fsis_recalls','cpsc_recalls') AND last_success_at IS NOT NULL
ON CONFLICT DO NOTHING;

-- Per-field status, derived from the evidence tables so it can never drift from them.
-- confirmed | partial | unknown | conflicting | needs_verification | not_applicable
CREATE OR REPLACE VIEW v_product_field_status AS
WITH f AS (
  SELECT DISTINCT ON (product_id) product_id, id, completeness FROM formulations
   WHERE is_current ORDER BY product_id, completeness = 'complete' DESC, id DESC)
SELECT p.id AS product_id, p.afia_no, p.product_kind,
  CASE WHEN EXISTS (SELECT 1 FROM claims c WHERE c.subject_id = p.id::text AND c.field = 'canonical_name'
                     AND c.verification_state = 'conflict') THEN 'conflicting'
       WHEN p.canonical_name IS NOT NULL THEN 'confirmed' ELSE 'unknown' END AS name_status,
  CASE WHEN p.brand IS NOT NULL THEN 'confirmed' ELSE 'unknown' END AS brand_status,
  CASE WHEN f.id IS NULL THEN 'unknown' WHEN f.completeness = 'complete' THEN 'confirmed' ELSE 'partial' END AS ingredients_status,
  CASE WHEN f.id IS NULL THEN 'unknown'
       WHEN EXISTS (SELECT 1 FROM allergen_statements a WHERE a.formulation_id = f.id AND a.statement_kind = 'contains') THEN 'confirmed'
       WHEN EXISTS (SELECT 1 FROM allergen_statements a WHERE a.formulation_id = f.id) THEN 'partial'
       ELSE 'unknown' END AS allergens_status,
  CASE WHEN f.id IS NULL THEN 'unknown'
       WHEN EXISTS (SELECT 1 FROM formulation_ingredients fi JOIN ingredient_origin_evidence oe ON oe.formulation_ingredient_id = fi.id
                     WHERE fi.formulation_id = f.id AND oe.origin_status = 'unresolved') THEN 'needs_verification'
       ELSE 'confirmed' END AS ingredient_origin_status,
  CASE WHEN EXISTS (SELECT 1 FROM certification_links cl JOIN certifications c ON c.id = cl.certification_id
                     WHERE cl.subject_type = 'product' AND cl.subject_id = p.id::text AND c.cert_type = 'halal')
       THEN 'confirmed' ELSE 'unknown' END AS halal_certificate_status,
  CASE WHEN NOT EXISTS (SELECT 1 FROM product_madhab_assessments m WHERE m.product_id = p.id) THEN 'unknown'
       WHEN EXISTS (SELECT 1 FROM product_madhab_assessments m WHERE m.product_id = p.id AND m.position = 'insufficient_data') THEN 'partial'
       ELSE 'confirmed' END AS assessment_status,
  CASE WHEN EXISTS (SELECT 1 FROM notice_product_links l WHERE l.product_id = p.id) THEN 'confirmed'
       WHEN EXISTS (SELECT 1 FROM product_identifiers i WHERE i.product_id = p.id AND i.scheme IN ('gtin','ndc_package','ndc_product'))
            AND EXISTS (SELECT 1 FROM recall_source_syncs) THEN 'confirmed'
       ELSE 'unknown' END AS recall_check_status
FROM products p LEFT JOIN f ON f.product_id = p.id
WHERE p.merged_into IS NULL;
