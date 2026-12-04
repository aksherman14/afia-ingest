-- Read views for downstream consumers (scanner) and operations.

-- Current resolved product record with identifiers and current formulation(s).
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

-- Additive count per formulation. Amount NULL means "not published", never zero.
CREATE VIEW v_formulation_additives AS
SELECT f.id AS formulation_id, f.product_id,
       count(fi.id) FILTER (WHERE ing.ingredient_kind = 'additive') AS additive_count,
       count(fi.id) FILTER (WHERE ing.ingredient_kind = 'additive' AND fi.quantity IS NULL AND fi.percent IS NULL)
            AS additives_without_published_amount,
       f.completeness
  FROM formulations f
  LEFT JOIN formulation_ingredients fi ON fi.formulation_id = f.id
  LEFT JOIN ingredients ing ON ing.id = fi.ingredient_id
 GROUP BY f.id;

-- Evidence a halal assessor can use. No ruling column, by design.
CREATE VIEW v_halal_evidence AS
SELECT f.product_id, f.id AS formulation_id, fi.id AS formulation_ingredient_id,
       fi.label_text, ing.canonical_name, ing.source_dependent,
       oe.origin_status, oe.origin_value, oe.alcohol_carrier, oe.label_wording,
       oe.checked_sources
  FROM formulations f
  JOIN formulation_ingredients fi ON fi.formulation_id = f.id
  LEFT JOIN ingredients ing ON ing.id = fi.ingredient_id
  LEFT JOIN ingredient_origin_evidence oe ON oe.formulation_ingredient_id = fi.id
 WHERE f.is_current;

CREATE VIEW v_source_freshness AS
SELECT s.id AS source_id, s.enabled, fs.scope, fs.last_success_at, fs.last_attempt_at,
       now() - fs.last_success_at AS age, fs.last_error, fs.items_last_run
  FROM sources s LEFT JOIN source_fetch_state fs ON fs.source_id = s.id;

CREATE VIEW v_queue_health AS
SELECT kind, status, count(*) AS jobs,
       max(now() - run_at) FILTER (WHERE status = 'queued' AND run_at <= now()) AS oldest_ready_age,
       sum(CASE WHEN status = 'failed' AND will_retry THEN 1 ELSE 0 END) AS retrying
  FROM jobs GROUP BY kind, status;

CREATE VIEW v_catalog_coverage AS
SELECT p.product_kind,
       count(*) AS products,
       count(*) FILTER (WHERE EXISTS (SELECT 1 FROM product_identifiers i WHERE i.product_id = p.id
                                       AND i.scheme IN ('gtin','ndc_package','isbn13','plu'))) AS with_exact_id,
       count(*) FILTER (WHERE EXISTS (SELECT 1 FROM formulations f WHERE f.product_id = p.id
                                       AND f.is_current AND f.completeness = 'complete')) AS with_complete_ingredients,
       count(*) FILTER (WHERE EXISTS (SELECT 1 FROM research_gaps g WHERE g.product_id = p.id
                                       AND g.status = 'open')) AS with_open_gaps
  FROM products p WHERE NOT p.is_fixture GROUP BY p.product_kind;
