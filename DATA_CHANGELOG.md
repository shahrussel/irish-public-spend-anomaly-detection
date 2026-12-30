# Data Freshness & Schema-Drift Changelog

Tracks OGP eTenders dataset refreshes, cryptographic checksums, cross-platform migration deduplication impact, and automated schema-drift catches.

---

## 2026-12-30 — Pipeline v2.0 (Deduplication, Framework Split, Composite Risk Scoring & Guardrails)

### Data Freshness Snapshot
| Source File | Coverage | Size | SHA-256 |
|---|---|---:|---|
| `Public_Procurement_Opendata_Dataset.csv` | `2013-01-02` to `2026-09-30` (`89,734` notices) | 34.13 MB | `96bcbeefc84342b08adea13b6778a24cbde19a8a43d0c5502a8772072112aa9d` |
| `ogp_minicomp_2024_q3.csv` | `2024-Q3` mini-competitions | 0.12 MB | `7c3d6478ec155db84f31a4811719328f44300e8ca917f907aa5d0b50cc70ba96` |
| `ogp_minicomp_2024_q4.csv` | `2024-Q4` mini-competitions | 0.08 MB | `c2407719efd8e2c4518b05a1d3efcd2ca273085ee9b711b40b06e55e3e7f59f9` |

### Schema-Drift Guardrail Catches
1. **`ogp_minicomp_2024_q3.csv` (`WARN` — `known_alias_remapped`):**
   - Detected unspaced header `ContractAwardConfirmedDate` (whereas `2024-Q4` uses `Contract Award Confirmed Date`).
   - Automatically remapped via `MINICOMP_COLUMN_ALIASES` in `harmonize_minicomp_schema()` and logged to `reports/summary_metrics.json`.
   - Added hard `ValueError` failure if any canonical required column is missing in future quarterly drops.

### Platform Migration Deduplication (`EUS Platform` -> `ED Platform`)
- **Removed:** `11` cross-platform republished notices totaling **€4.28B** before spend aggregation (exported to `reports/exceptions/platform_migration_duplicates.csv`).
- **Largest Deduplicated Frameworks:**
  - Uisce Éireann `21/050` Water & Wastewater Network Services (`€3.524B`): retained `ED Platform` `tender_id 5435057`, superseded legacy `EUS Platform` `tender_id 195517`.
  - Uisce Éireann `22/012` Capital Works PMO Services (`€700.0M`): retained `ED Platform` `tender_id 4307714`, superseded legacy `EUS Platform` `tender_id 220286`.
  - National Transport Authority ICT Resources 6-Lot Framework (`€16.8M`): retained `ED Platform` `tender_id 1959696`, superseded legacy `EUS Platform` `tender_id 196510`.

### Analytical Impact
- **Deduplicated Positive-Value Spend:** `€212.85B` (`31,242` notices) vs `€217.13B` (`31,253` notices) raw.
- **Direct Contract Awards vs. Framework Ceilings:** `€80.92B` (`25,970` awards, Benford `MAD = 0.0019` Close Conformity) vs. `€131.93B` (`5,272` ceilings, Benford `MAD = 0.0122` Marginally Acceptable).
- **Composite Audit Risk Score (0–100):** `85` Critical, `453` High, `1,810` Medium, `28,894` Low; Top-50 exported to `reports/exceptions/top50_audit_triage_queue.csv` and `reports/audit_disposition_log.csv`.

---

## 2026-12-25 — Pipeline v1.0 (Initial Baseline Audit)
- Ingested 89,734 OGP eTenders notices (`cp1252`) and 750 Q3/Q4 2024 mini-competitions.
- Built 12 automated controls, SQLite warehouse, 5-tab Excel workbook, Benford's Law test, and `IsolationForest` anomaly queue.
