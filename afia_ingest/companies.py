"""Company profiles: halal certificates held, and history of pork / alcohol use.

Built daily from stored evidence only: product labels (current and past versions), brand
statements, official notices, certificates and certifier notices. Every count links back to
example products with source URLs, so a profile can always be checked.
"""
from __future__ import annotations

import re

from .registry import Ctx, handler


def name_key(name: str) -> str:
    n = (name or "").lower()
    n = re.sub(r"[®™©.,'’&]", " ", n)
    n = re.sub(r"\b(inc|llc|ltd|co|corp|corporation|company|the|usa|us|na|brands?|foods?)\b", " ", n)
    return re.sub(r"\s+", " ", n).strip()


def upsert_company(conn, name: str, kind: str | None = None, parent: str | None = None) -> int | None:
    k = name_key(name)
    if not k:
        return None
    return conn.execute(
        """INSERT INTO companies (name, name_key, company_kind, parent) VALUES (%s,%s,%s,%s)
           ON CONFLICT (name_key) DO UPDATE SET company_kind=COALESCE(companies.company_kind, EXCLUDED.company_kind),
             parent=COALESCE(EXCLUDED.parent, companies.parent), updated_at=now()
           RETURNING id""", (name.strip(), k, kind, parent)).fetchone()["id"]


def refresh_companies(conn) -> int:
    """Set-based: a few grouped queries regardless of catalog size."""
    with conn.transaction():
        conn.execute("""
            INSERT INTO companies (name, name_key, company_kind)
            SELECT DISTINCT ON (k) n, k, kind FROM (
                SELECT COALESCE(manufacturer, brand) n, afia_name_key(COALESCE(manufacturer, brand)) k, 'manufacturer' kind
                  FROM products WHERE merged_into IS NULL AND COALESCE(manufacturer, brand) IS NOT NULL
                UNION ALL SELECT holder, afia_name_key(holder), 'certified_business' FROM certifications WHERE holder IS NOT NULL
                UNION ALL SELECT split_part(owner, ';', 1), afia_name_key(split_part(owner, ';', 1)), 'brand_owner'
                  FROM brand_ownership WHERE owner IS NOT NULL
                UNION ALL SELECT name, afia_name_key(name), 'restaurant_chain' FROM restaurant_chains) x
             WHERE k <> ''
            ON CONFLICT (name_key) DO NOTHING""")
        conn.execute("""
            WITH pc AS (   -- product -> company key (own name, or brand owner)
                SELECT p.id, p.brand, afia_name_key(COALESCE(p.manufacturer, p.brand)) k FROM products p
                 WHERE p.merged_into IS NULL AND COALESCE(p.manufacturer, p.brand) IS NOT NULL
                UNION
                SELECT p.id, p.brand, afia_name_key(split_part(b.owner, ';', 1)) FROM products p
                  JOIN brand_ownership b ON b.brand = lower(p.brand) WHERE p.merged_into IS NULL AND b.owner IS NOT NULL),
            fe AS (
                SELECT f.product_id, f.is_current, f.first_seen_at,
                       bool_or(oe.species = 'porcine') pork, bool_or(oe.contains_ethanol OR oe.alcohol_carrier) alc
                  FROM formulations f JOIN formulation_ingredients fi ON fi.formulation_id=f.id
                  JOIN ingredient_origin_evidence oe ON oe.formulation_ingredient_id=fi.id GROUP BY f.id),
            stats AS (
                SELECT pc.k, array_agg(DISTINCT pc.brand) FILTER (WHERE pc.brand IS NOT NULL) brands,
                       count(DISTINCT pc.id) total,
                       count(DISTINCT fe.product_id) FILTER (WHERE fe.pork AND fe.is_current) pc_,
                       count(DISTINCT fe.product_id) FILTER (WHERE fe.alc AND fe.is_current) ac_,
                       count(DISTINCT fe.product_id) FILTER (WHERE fe.pork) ph,
                       count(DISTINCT fe.product_id) FILTER (WHERE fe.alc) ah,
                       min(fe.first_seen_at) FILTER (WHERE fe.pork) fp, max(fe.first_seen_at) FILTER (WHERE fe.pork) lp
                  FROM pc LEFT JOIN fe ON fe.product_id = pc.id GROUP BY pc.k),
            cert AS (
                SELECT afia_name_key(holder) k,
                       count(*) FILTER (WHERE revoked_at IS NULL AND (expires_at IS NULL OR expires_at >= current_date)
                           AND COALESCE(lower(status),'') NOT IN ('revoked','suspended','expired','withdrawn',
                               'no longer certified','cancelled','delisted')) act,
                       count(*) lapsed_all, array_agg(DISTINCT issuer) issuers
                  FROM certifications WHERE cert_type='halal' AND holder IS NOT NULL GROUP BY 1),
            notc AS (
                SELECT afia_name_key(a) k, count(DISTINCT n.id) n FROM notices n, unnest(n.affected_companies) a
                 WHERE n.reason ~* '(pork|porcine|swine|undeclared (species|meat))' GROUP BY 1),
            ex AS (
                SELECT pc.k, jsonb_agg(jsonb_build_object('afia_no', p.afia_no, 'product', p.canonical_name,
                         'concern', c.concern_code, 'source_url', c.evidence->0->>'source_url')) ex
                  FROM (SELECT DISTINCT ON (pc.k, c.concern_code) pc.k, pc.id, c.concern_code
                          FROM pc JOIN product_concerns c ON c.product_id=pc.id
                         WHERE c.concern_code IN ('pork_porcine','alcohol') AND c.level='stated') pc
                  JOIN products p ON p.id=pc.id JOIN product_concerns c ON c.product_id=pc.id AND c.concern_code=pc.concern_code
                 GROUP BY pc.k),
            st AS (
                SELECT pc.k, jsonb_agg(DISTINCT jsonb_build_object('subject', bs.subject, 'value', bs.stated_value,
                         'wording', bs.exact_wording, 'source_url', bs.source_url)) s
                  FROM (SELECT DISTINCT k, lower(brand) b FROM pc WHERE brand IS NOT NULL) pc
                  JOIN brand_statements bs ON bs.brand = pc.b GROUP BY pc.k)
            INSERT INTO company_profiles (company_id, brands, products_total, products_pork_stated, products_alcohol_stated,
                pork_history, alcohol_history, first_pork_seen, last_pork_seen, halal_certs_active, halal_certs_lapsed,
                certifiers, pork_notices, brand_statements, example_products, updated_at)
            SELECT c.id, COALESCE(stats.brands[1:50], '{}'), COALESCE(stats.total,0), COALESCE(stats.pc_,0),
                   COALESCE(stats.ac_,0), COALESCE(stats.ph,0), COALESCE(stats.ah,0), stats.fp, stats.lp,
                   COALESCE(cert.act,0), COALESCE(cert.lapsed_all - cert.act,0), COALESCE(cert.issuers,'{}'),
                   COALESCE(notc.n,0), COALESCE(st.s,'[]'::jsonb), COALESCE(ex.ex,'[]'::jsonb), now()
              FROM companies c LEFT JOIN stats ON stats.k=c.name_key LEFT JOIN cert ON cert.k=c.name_key
              LEFT JOIN notc ON notc.k=c.name_key LEFT JOIN ex ON ex.k=c.name_key LEFT JOIN st ON st.k=c.name_key
            ON CONFLICT (company_id) DO UPDATE SET brands=EXCLUDED.brands, products_total=EXCLUDED.products_total,
              products_pork_stated=EXCLUDED.products_pork_stated, products_alcohol_stated=EXCLUDED.products_alcohol_stated,
              pork_history=EXCLUDED.pork_history, alcohol_history=EXCLUDED.alcohol_history,
              first_pork_seen=EXCLUDED.first_pork_seen, last_pork_seen=EXCLUDED.last_pork_seen,
              halal_certs_active=EXCLUDED.halal_certs_active, halal_certs_lapsed=EXCLUDED.halal_certs_lapsed,
              certifiers=EXCLUDED.certifiers, pork_notices=EXCLUDED.pork_notices,
              brand_statements=EXCLUDED.brand_statements, example_products=EXCLUDED.example_products, updated_at=now()""")
    return conn.execute("SELECT count(*) n FROM companies").fetchone()["n"]


@handler("companies.refresh")
def h_companies_refresh(ctx: Ctx):
    n = refresh_companies(ctx.conn)
    ctx.stats["companies"] = n
