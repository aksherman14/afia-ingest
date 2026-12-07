-- Validation pass (Dec 2026): record exactly which inputs an assessment used, and give the scanner
-- one read path that never waits on research.

ALTER TABLE product_madhab_assessments ADD COLUMN IF NOT EXISTS input_revision text;
ALTER TABLE product_madhab_assessments ADD COLUMN IF NOT EXISTS assessed_inputs jsonb;

-- The scanner's read path: one row per product, everything already stored. assessment_pending is
-- true while a newer label, origin finding, certificate or recall is waiting to be re-scored, so the
-- scanner can show the stored result as "being updated" instead of presenting it as current.
CREATE OR REPLACE VIEW v_scanner_product AS
SELECT p.id AS product_id, p.afia_no, p.product_kind, p.canonical_name, p.brand, p.manufacturer,
       p.size_text, p.market,
       (SELECT jsonb_agg(jsonb_build_object('scheme', i.scheme, 'value', i.value)) FROM product_identifiers i
         WHERE i.product_id = p.id) AS identifiers,
       (SELECT jsonb_agg(jsonb_build_object('text', f.ingredients_text, 'completeness', f.completeness,
                 'source', f.source_id, 'url', f.source_url, 'label_version', f.label_version, 'market', f.market)
                 ORDER BY f.first_seen_at DESC)
          FROM formulations f WHERE f.product_id = p.id AND f.is_current) AS labels,
       (SELECT jsonb_agg(DISTINCT jsonb_build_object('kind', a.statement_kind, 'allergen', a.allergen, 'text', a.original_text))
          FROM allergen_statements a JOIN formulations f ON f.id = a.formulation_id
         WHERE f.product_id = p.id AND f.is_current) AS allergens,
       (SELECT jsonb_object_agg(m.school, jsonb_build_object('position', m.position, 'ruleset', m.ruleset_version,
                 'ruleset_status', m.ruleset_status, 'assessed_at', m.updated_at, 'input_revision', m.input_revision))
          FROM product_madhab_assessments m WHERE m.product_id = p.id) AS schools,
       p.concerns_dirty AS assessment_pending,
       (SELECT jsonb_agg(jsonb_build_object('authority', n.authority, 'id', n.official_id, 'status', n.status,
                 'open', n.is_open, 'reason', n.reason, 'match_level', l.match_level, 'lot_scope', l.lot_scope,
                 'lots', l.lot_constraints, 'status_checked_at', n.status_checked_at))
          FROM notice_product_links l JOIN notices n ON n.id = l.notice_id WHERE l.product_id = p.id) AS recalls,
       (SELECT jsonb_agg(jsonb_build_object('code', c.concern_code, 'level', c.level))
          FROM product_concerns c WHERE c.product_id = p.id) AS concerns,
       (SELECT row_to_json(s)::jsonb - 'product_id' FROM v_product_field_status s WHERE s.product_id = p.id) AS field_status
  FROM products p WHERE p.merged_into IS NULL;

DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'scanner_ro') THEN
    GRANT SELECT ON v_scanner_product TO scanner_ro;
  END IF;
END $$;

-- Each end-to-end validation pass, kept for comparison over time.
CREATE TABLE IF NOT EXISTS validation_runs (
    id          bigserial PRIMARY KEY,
    started_at  timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    summary     jsonb,
    details     jsonb
);
