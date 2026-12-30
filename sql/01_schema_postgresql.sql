-- ============================================================================
-- 01_schema_postgresql.sql
-- Irish Public Procurement & Spend Anomaly Audit System (PostgreSQL 14+)
-- Source: Office of Government Procurement (OGP) eTenders Open Data
-- ============================================================================

CREATE SCHEMA IF NOT EXISTS ogp_audit;

CREATE TABLE IF NOT EXISTS ogp_audit.tenders (
    tender_id                 VARCHAR(40),
    parent_agreement_id       VARCHAR(40),
    contracting_authority     TEXT,
    tender_name               TEXT,
    published_date            DATE,
    deadline_date             DATE,
    award_published_date      DATE,
    cancelled_date            DATE,
    directive                 VARCHAR(40),
    competition_type          VARCHAR(60),
    award_class               VARCHAR(32) NOT NULL DEFAULT 'Direct Contract Award',
    main_cpv_code             VARCHAR(20),
    main_cpv_desc             TEXT,
    spend_category            VARCHAR(120),
    contract_type             VARCHAR(40),
    threshold_level           VARCHAR(40),
    procedure_type            VARCHAR(80),
    estimated_value_eur       NUMERIC(16,2),
    awarded_value_eur         NUMERIC(16,2),
    duration_months           NUMERIC(8,2),
    bids_received             INTEGER,
    sme_bids_received         INTEGER,
    awarded_suppliers         TEXT,
    awarded_smes              INTEGER,
    ted_notice_link           TEXT,
    platform                  VARCHAR(60),
    is_platform_migration_dup BOOLEAN NOT NULL DEFAULT FALSE,
    dedup_reason              TEXT,
    ml_anomaly_score          NUMERIC(8,4),
    composite_risk_score      NUMERIC(5,1),
    risk_tier                 VARCHAR(16)
);

CREATE INDEX IF NOT EXISTS idx_tenders_auth ON ogp_audit.tenders (contracting_authority);
CREATE INDEX IF NOT EXISTS idx_tenders_cat ON ogp_audit.tenders (spend_category);
CREATE INDEX IF NOT EXISTS idx_tenders_class_dedup ON ogp_audit.tenders (award_class, is_platform_migration_dup);
CREATE INDEX IF NOT EXISTS idx_tenders_risk ON ogp_audit.tenders (composite_risk_score DESC);

CREATE TABLE IF NOT EXISTS ogp_audit.mini_competitions (
    quarter_label         VARCHAR(10),
    contracting_authority TEXT,
    client_authority      TEXT,
    title                 TEXT,
    suppliers             TEXT,
    award_confirmed_date  DATE,
    start_date            DATE,
    end_date              DATE,
    cpv_codes             TEXT
);

CREATE TABLE IF NOT EXISTS ogp_audit.audit_disposition_log (
    triage_rank           INTEGER PRIMARY KEY,
    tender_id             VARCHAR(40) NOT NULL,
    contracting_authority TEXT,
    award_class           VARCHAR(32),
    awarded_value_eur     NUMERIC(16,2),
    composite_risk_score  NUMERIC(5,1),
    risk_tier             VARCHAR(16),
    primary_risk_drivers  TEXT,
    disposition           VARCHAR(40) NOT NULL DEFAULT 'Pending Review'
                          CHECK (disposition IN (
                              'Pending Review',
                              'Process Risk',
                              'Expected Framework Ceiling',
                              'Data Entry Error'
                          )),
    reviewer_initials     VARCHAR(16),
    review_date           DATE,
    evidence_notes        TEXT
);
