# Irish Public Procurement Audit System (OGP eTenders)

An automated forensic analytics and internal-audit triage system for Ireland's **Office of Government Procurement (OGP)** eTenders open dataset (`data.gov.ie`), covering **89,734 public procurement notices** (`2013–2026`) and **750 harmonized 2024 Q3/Q4 mini-competitions**.

> **Audit Disclaimer:** Single-bidder awards, cost overruns, Benford deviations, `IsolationForest` outliers, and composite risk scores are **risk-based screening indicators for human review** — never proof of error, bias, or wrongdoing.

---

## Executive Summary & Verified Findings

| Metric | Verified Value |
|---|---:|
| Total eTenders Notices Audited | **89,734** (`2013-01-02` to `2026-09-30`) |
| Cross-Platform Migration Duplicates Removed (`EUS -> ED`) | **11 notices** (**€4.28B** double-count excluded) |
| Deduplicated Positive-Value Notices | **31,242** (**€212.85B** total vs €217.13B raw) |
| — **Direct Contract Awards** | **25,970 awards** (**€80.92B**) |
| — **Framework & DPS Ceilings** | **5,272 ceilings** (**€131.93B**) |
| **Benford's Law MAD — Direct Contract Awards** | **`0.0019`** (**Close Conformity**, `n = 25,970`) |
| **Benford's Law MAD — Framework / DPS Ceilings** | **`0.0122`** (**Marginally Acceptable**, `n = 5,272`) |
| Single-Bidder Awards `>= €100k` | **3,046** *(**1,133** are `>= €500k`)* |
| Cost Overruns (`Awarded > 1.25× Estimate`) | **1,864** |
| Composite Audit Risk Score Tiers (`0–100`) | **85 Critical** (`75–100`) · **453 High** (`55–74.9`) · **Top-50 queued** |
| Mini-Competition Schema-Drift Events Caught | **2** (`Q3 2024` `ContractAwardConfirmedDate` auto-harmonized) |

---

## Key Methodological Safeguards

1. **Programmatic Platform-Migration Deduplication (`EUS -> ED`):** Republished notices spanning Ireland's legacy `EUS Platform` and new `ED Platform` are automatically detected by normalized `(contracting_authority, tender_name, awarded_value_eur)` across distinct platforms. The canonical `ED Platform` record is retained and superseded notices are flagged (`is_platform_migration_dup = 1`) before spend aggregation — eliminating **€4.28B** of double-counted framework ceilings (including Uisce Éireann `21/050` €3.524B and `22/012` €700M).
2. **Framework Ceiling vs. Direct Contract Award Separation:** Multi-supplier **Framework Agreements** and **DPS/UQS** notices report multi-year maximum ceilings (**€131.93B**) rather than annual cash outlays. Separating them from **Direct Contract Awards** (**€80.92B**) across SQL views and Benford's Law analysis reveals textbook Benford conformity on direct awards (`MAD = 0.0019`) versus round-number ceiling clustering on frameworks (`MAD = 0.0122`).
3. **0–100 Composite Audit Risk Score & Top-50 Triage Queue:** Combines single-bidder concentration (`0–35 pts`), value materiality & cost-overrun severity (`0–35 pts`), and normalized `IsolationForest` outlier score (`0–30 pts`) to rank all 31,242 deduplicated awards and export a prioritized Top-50 queue.
4. **Auditor Disposition Workflow (`Precision@K`):** The Top-50 queue populates [reports/audit_disposition_log.csv](reports/audit_disposition_log.csv) with a standardized rubric (`Process Risk`, `Expected Framework Ceiling`, `Data Entry Error`) so audit teams can log evidence and measure screening `Precision@K`.
5. **Schema-Drift Guardrails & Scheduled Refresh:** Ingestion validates required columns and harmonizes known OGP quarterly header drift (`ContractAwardConfirmedDate` vs `Contract Award Confirmed Date`), backed by a monthly GitHub Actions workflow ([.github/workflows/refresh_etenders.yml](.github/workflows/refresh_etenders.yml)) and [DATA_CHANGELOG.md](DATA_CHANGELOG.md).

---

## Visual Showcase

| Top Authorities & Spend Categories (Deduplicated) | Single-Bidder Rate by Category |
|---|---|
| ![Top Authorities & Categories](reports/figures/01_top_authorities_and_categories.png) | ![Single Bidder Risk](reports/figures/02_single_bidder_risk_by_category.png) |

| Benford's Law: Direct Awards vs. Framework Ceilings | Estimated vs. Awarded Outliers |
|---|---|
| ![Benford's Law](reports/figures/03_benford_law_award_values.png) | ![Estimated vs Awarded](reports/figures/04_estimated_vs_awarded_anomalies.png) |

---

## Audit Deliverables & Architecture

- **Interactive Executive Dashboard:** [dashboard/index.html](dashboard/index.html) *(Top-50 filterable triage queue, risk score distribution, Framework vs. Direct split, 13-control matrix)*
- **7-Tab Excel Audit Workbook:** [reports/irish_procurement_audit.xlsx](reports/irish_procurement_audit.xlsx)
- **Prioritized Top-50 Triage Queue & Disposition Log:** [reports/exceptions/top50_audit_triage_queue.csv](reports/exceptions/top50_audit_triage_queue.csv) · [reports/audit_disposition_log.csv](reports/audit_disposition_log.csv)
- **Platform Migration Duplicates Log:** [reports/exceptions/platform_migration_duplicates.csv](reports/exceptions/platform_migration_duplicates.csv)
- **Full Audit Findings Memo:** [reports/audit_findings.md](reports/audit_findings.md)
- **PostgreSQL Schema & Audit Views:** [sql/01_schema_postgresql.sql](sql/01_schema_postgresql.sql) · [sql/02_procurement_audit_views.sql](sql/02_procurement_audit_views.sql)
- **Provenance & Change Log:** [DATA_SOURCE.md](DATA_SOURCE.md) · [DATA_CHANGELOG.md](DATA_CHANGELOG.md)

---

## Reproduction & Verification

```bash
uv run --python 3.12 --with pandas --with numpy --with scikit-learn --with scipy --with matplotlib --with openpyxl \
  python3 scripts/run_procurement_audit.py

python3 tests/test_project5.py
```
