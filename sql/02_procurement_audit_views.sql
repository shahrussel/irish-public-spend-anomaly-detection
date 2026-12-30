-- ============================================================================
-- 02_procurement_audit_views.sql
-- Internal Audit SQL Screening Views (OGP eTenders Ireland)
-- All spend & risk views exclude cross-platform migration duplicates
-- (is_platform_migration_dup = FALSE) and separate Framework Ceilings
-- from Direct Contract Awards.
-- Note: Screening flags highlight items for human review, NOT wrongdoing.
-- ============================================================================

-- 1. Deduplicated Direct Contract Awards (excludes Framework/DPS Ceilings)
CREATE OR REPLACE VIEW ogp_audit.v_direct_contract_awards AS
SELECT
    tender_id,
    contracting_authority,
    spend_category,
    competition_type,
    procedure_type,
    tender_name,
    awarded_suppliers,
    estimated_value_eur,
    awarded_value_eur,
    bids_received,
    award_published_date,
    platform,
    composite_risk_score,
    risk_tier
FROM ogp_audit.tenders
WHERE awarded_value_eur > 0
  AND is_platform_migration_dup = FALSE
  AND award_class = 'Direct Contract Award';

-- 2. Deduplicated Framework & DPS Ceilings (multi-year maximum ceilings)
CREATE OR REPLACE VIEW ogp_audit.v_framework_ceilings AS
SELECT
    tender_id,
    contracting_authority,
    spend_category,
    competition_type,
    procedure_type,
    tender_name,
    awarded_suppliers,
    estimated_value_eur,
    awarded_value_eur,
    bids_received,
    award_published_date,
    platform,
    composite_risk_score,
    risk_tier
FROM ogp_audit.tenders
WHERE awarded_value_eur > 0
  AND is_platform_migration_dup = FALSE
  AND award_class = 'Framework Ceiling';

-- 3. Platform Migration Duplicates (Legacy EUS -> ED Platform republished notices)
CREATE OR REPLACE VIEW ogp_audit.v_platform_migration_duplicates AS
SELECT
    tender_id,
    platform,
    competition_type,
    award_class,
    contracting_authority,
    tender_name,
    awarded_value_eur,
    published_date,
    award_published_date,
    dedup_reason
FROM ogp_audit.tenders
WHERE is_platform_migration_dup = TRUE
ORDER BY awarded_value_eur DESC NULLS LAST;

-- 4. Top-50 Prioritized Audit Triage Queue (0-100 Composite Risk Score)
CREATE OR REPLACE VIEW ogp_audit.v_top50_audit_triage_queue AS
SELECT
    ROW_NUMBER() OVER (ORDER BY composite_risk_score DESC, awarded_value_eur DESC) AS triage_rank,
    tender_id,
    contracting_authority,
    spend_category,
    award_class,
    tender_name,
    estimated_value_eur,
    awarded_value_eur,
    bids_received,
    ml_anomaly_score,
    composite_risk_score,
    risk_tier
FROM ogp_audit.tenders
WHERE awarded_value_eur > 0
  AND is_platform_migration_dup = FALSE
  AND composite_risk_score IS NOT NULL
ORDER BY composite_risk_score DESC, awarded_value_eur DESC
LIMIT 50;

-- 5. Single-Bidder High-Value Awards (>= EUR 250,000, exactly 1 bid, deduplicated)
CREATE OR REPLACE VIEW ogp_audit.v_single_bidder_high_value AS
SELECT
    tender_id,
    contracting_authority,
    spend_category,
    award_class,
    procedure_type,
    tender_name,
    awarded_suppliers,
    awarded_value_eur,
    bids_received,
    award_published_date,
    composite_risk_score
FROM ogp_audit.tenders
WHERE bids_received = 1
  AND awarded_value_eur >= 250000
  AND is_platform_migration_dup = FALSE
ORDER BY awarded_value_eur DESC;

-- 6. Cost Overruns (Awarded > 1.25x Estimated Value, deduplicated)
CREATE OR REPLACE VIEW ogp_audit.v_cost_overruns AS
SELECT
    tender_id,
    contracting_authority,
    spend_category,
    award_class,
    tender_name,
    estimated_value_eur,
    awarded_value_eur,
    ROUND(awarded_value_eur - estimated_value_eur, 2) AS overrun_eur,
    ROUND(100.0 * (awarded_value_eur - estimated_value_eur) / NULLIF(estimated_value_eur, 0), 1) AS overrun_pct,
    composite_risk_score
FROM ogp_audit.tenders
WHERE estimated_value_eur > 0
  AND awarded_value_eur > estimated_value_eur * 1.25
  AND is_platform_migration_dup = FALSE
ORDER BY overrun_eur DESC;

-- 7. Supplier Spend Concentration (HHI) by Contracting Authority — Direct Awards Only
CREATE OR REPLACE VIEW ogp_audit.v_supplier_concentration_direct AS
WITH auth_sup AS (
    SELECT
        contracting_authority,
        awarded_suppliers,
        SUM(awarded_value_eur) AS sup_spend
    FROM ogp_audit.v_direct_contract_awards
    WHERE awarded_suppliers IS NOT NULL
    GROUP BY contracting_authority, awarded_suppliers
),
auth_tot AS (
    SELECT contracting_authority, SUM(sup_spend) AS total_spend
    FROM auth_sup
    GROUP BY contracting_authority
)
SELECT
    a.contracting_authority,
    ROUND(t.total_spend, 2) AS total_direct_awarded_eur,
    COUNT(*) AS unique_supplier_entries,
    ROUND(SUM(POWER(100.0 * a.sup_spend / NULLIF(t.total_spend, 0), 2)), 0) AS hhi_score
FROM auth_sup a
JOIN auth_tot t ON a.contracting_authority = t.contracting_authority
WHERE t.total_spend >= 10000000
GROUP BY a.contracting_authority, t.total_spend
ORDER BY hhi_score DESC;

-- 8. Short Tender Submission Windows (< 10 days on Open / OJEU)
CREATE OR REPLACE VIEW ogp_audit.v_short_submission_windows AS
SELECT
    tender_id,
    contracting_authority,
    award_class,
    threshold_level,
    procedure_type,
    published_date,
    deadline_date,
    (deadline_date - published_date) AS window_days,
    estimated_value_eur
FROM ogp_audit.tenders
WHERE threshold_level = 'OJEU'
  AND is_platform_migration_dup = FALSE
  AND published_date IS NOT NULL
  AND deadline_date IS NOT NULL
  AND (deadline_date - published_date) BETWEEN 0 AND 9
ORDER BY estimated_value_eur DESC NULLS LAST;
