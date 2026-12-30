# Irish Public Procurement Audit Findings — OGP eTenders

> **Audit Disclaimer:** Single-bidder awards, cost overruns, Benford deviations, `IsolationForest` outliers, and composite risk scores are **risk-based screening indicators for human review** — never proof of error, bias, or wrongdoing.

## Headline Verified Metrics

- **Total Notices Audited:** 89,734 (`2013-01-02` to `2026-09-30`)
- **Platform Migration Deduplication (`EUS -> ED`):** Removed **11** republished notices totaling **€4.28B** before spend aggregation (e.g., Uisce Éireann `21/050` €3.524B and `22/012` €700M).
- **Deduplicated Positive-Value Notices:** 31,242 (**€212.85B** total vs €217.13B raw):
  - **Direct Contract Awards:** 25,970 awards (**€80.92B**)
  - **Framework & DPS Ceilings:** 5,272 ceilings (**€131.93B**)
- **Benford's Law First-Digit Separation:**
  - **Direct Contract Awards:** `MAD = 0.0019` (**Close Conformity**, `n = 25,970`)
  - **Framework / DPS Ceilings:** `MAD = 0.0122` (**Marginally Acceptable**, `n = 5,272`)
- **Single-Bidder Awards `>= €100k`:** 3,046 (`1,133` are `>= €500k`)
- **Cost Overruns (`> 1.25x` estimate):** 1,864
- **Composite Audit Risk Score (0–100):** `85` Critical (75–100), `453` High (55–74.9), `1,810` Medium (35–54.9), `28,894` Low (0–34.9).
- **Schema-Drift Guardrails:** Harmonized `750` 2024 Q3/Q4 mini-competitions; automatically caught and logged `2` schema drift event(s).

## Auditor Disposition Rubric & Precision@K

The Top-50 prioritized queue is exported to `reports/audit_disposition_log.csv`. Auditors assign one of three final dispositions to each reviewed item:
- **`Process Risk`** *(True Positive for Precision@K)*: Confirmed competition restriction, unapproved scope expansion, or procedural control gap requiring management follow-up.
- **`Expected Framework Ceiling`**: Multi-year multi-supplier framework ceiling or legitimate sole-source statutory exemption (not a process failure).
- **`Data Entry Error`**: Unit/decimal entry mistake, lot-level vs parent-level estimate mismatch, or eTenders portal publication error.

`Precision@K = (# Process Risk in top-K reviewed) / (# reviewed in top-K)`.

## 13-Control Audit Matrix

| ID | Dimension | Check | Finding | Status | Note |
|---|---|---|---:|---|---|
| `P01` | Uniqueness | Duplicate Tender ID rows (multi-lot/updates) | 244.0 | **WARN** | Multiple awards/lots can share a Tender ID |
| `P02` | Completeness | Missing Contracting Authority | 33.0 | **WARN** | Key accountability field |
| `P03` | Completeness | Award published without Awarded Value (€) | 16443.0 | **FAIL** | Disclosure completeness gap |
| `P04` | Completeness | Award published without Supplier name | 7789.0 | **FAIL** | Beneficiary transparency gap |
| `P05` | Competition | Single-bidder awards >= €100k (bids=1) | 3046.0 | **FAIL** | 1,133 are >= €500k |
| `P06` | Cost Control | Awarded > 1.25x Estimated Value | 1864.0 | **FAIL** | Review estimate accuracy / scope creep |
| `P07` | Data Entry | Awarded < 0.25x Estimated Value | 1078.0 | **WARN** | Potential unit/lot mismatch or savings |
| `P08` | Process | OJEU notice window < 10 days | 69.0 | **WARN** | Urgent/accelerated procedure check |
| `P09` | Range Check | Invalid contract duration (<=0 or >240 mo) | 6685.0 | **WARN** | Data entry hygiene |
| `P10` | Cancellation | Cancelled high-value tenders (>= €1M) | 787.0 | **WARN** | Re-tender / planning risk |
| `P11` | Forensic | Benford's Law first-digit test (Direct Awards €) | 0.0019 | **PASS** | Direct MAD=0.0019 (Close Conformity); Framework MAD=0.0122 |
| `P12` | ML Outlier | IsolationForest anomalies (2% flag rate) | 330.0 | **WARN** | Top statistical outliers fed into 0-100 composite risk score |
| `P13` | Deduplication | Cross-platform EUS->ED migration duplicates | 11.0 | **WARN** | Removed €4.28B double-counted ceilings before aggregation |
