-- Animal-origin and ethanol evidence for every product type (food, cosmetics,
-- medicines, leather goods, brushes, apparel). Evidence categories only, no rulings.

ALTER TABLE products DROP CONSTRAINT products_product_kind_check;
ALTER TABLE products ADD CONSTRAINT products_product_kind_check CHECK (product_kind IN (
    'food','drink','supplement','produce','cosmetic','personal_care','otc_drug','rx_drug','consumer_good',
    'apparel','footwear','accessory','household','pet_food','book','unknown'));

ALTER TABLE formulation_ingredients ADD COLUMN component text;     -- upper, lining, sole, bristles...
ALTER TABLE formulations ADD COLUMN animal_scan_version integer;

ALTER TABLE ingredient_origin_evidence
    ADD COLUMN animal_derived   boolean,   -- true / false (synthetic stated) / NULL unknown
    ADD COLUMN species          text,      -- porcine, bovine, ovine, caprine, fish, insect, ... NULL = not stated
    ADD COLUMN material_kind    text,      -- leather, bristle, fat, derivative, fiber, fill, dairy, synthetic
    ADD COLUMN contains_ethanol boolean,   -- ethanol named on label (not fatty alcohols)
    ADD COLUMN evidence_excerpt text,
    ADD COLUMN pattern_version  integer;

-- Item-level evidence the scanner can show.
CREATE VIEW v_animal_origin_evidence AS
SELECT f.product_id, p.product_kind, f.id AS formulation_id, f.list_kind, fi.id AS formulation_ingredient_id,
       fi.component, fi.label_text, oe.animal_derived, oe.species, oe.material_kind, oe.origin_status,
       oe.contains_ethanol, oe.evidence_excerpt, oe.claim_id, f.source_id, f.source_url
  FROM formulations f
  JOIN products p ON p.id = f.product_id
  JOIN formulation_ingredients fi ON fi.formulation_id = f.id
  JOIN ingredient_origin_evidence oe ON oe.formulation_ingredient_id = fi.id
 WHERE f.is_current;

-- Product-level summary. 'porcine_stated' etc. are evidence categories, not halal rulings.
CREATE VIEW v_product_porcine_evidence AS
SELECT p.id AS product_id, p.product_kind,
       COALESCE(bool_or(e.species = 'porcine'), false) AS porcine_stated,
       COALESCE(bool_or(e.animal_derived AND e.species IS NULL AND e.material_kind <> 'dairy'), false) AS animal_species_unknown,
       COALESCE(bool_or(e.animal_derived IS NULL AND ing.source_dependent), false) AS source_dependent_unknown,
       COALESCE(bool_or(e.contains_ethanol), false) AS ethanol_stated,
       EXISTS (SELECT 1 FROM notice_product_links l JOIN notices n ON n.id = l.notice_id
                WHERE l.product_id = p.id AND n.reason ~* '(pork|porcine|swine|undeclared species)') AS pork_related_notice,
       EXISTS (SELECT 1 FROM certification_links cl JOIN certifications c ON c.id = cl.certification_id
                WHERE cl.subject_type = 'product' AND cl.subject_id = p.id::text AND c.cert_type = 'halal'
                  AND (c.expires_at IS NULL OR c.expires_at >= current_date)) AS halal_certificate_on_file,
       EXISTS (SELECT 1 FROM formulations f WHERE f.product_id = p.id AND f.is_current
                AND f.completeness = 'complete') AS has_complete_list,
       array_agg(DISTINCT e.evidence_excerpt) FILTER (WHERE e.species = 'porcine' AND e.evidence_excerpt IS NOT NULL) AS porcine_excerpts,
       array_agg(DISTINCT fi.label_text) FILTER (WHERE e.species = 'porcine') AS porcine_items
  FROM products p
  LEFT JOIN formulations f ON f.product_id = p.id AND f.is_current
  LEFT JOIN formulation_ingredients fi ON fi.formulation_id = f.id
  LEFT JOIN ingredient_origin_evidence e ON e.formulation_ingredient_id = fi.id
  LEFT JOIN ingredients ing ON ing.id = fi.ingredient_id
 GROUP BY p.id;
