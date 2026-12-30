#!/usr/bin/env python3
"""
run_procurement_audit.py — Irish Public Procurement & Spend Anomaly Audit System
Audits official Irish Office of Government Procurement (OGP) eTenders Open Data.

Key Capabilities:
  - Schema-drift guardrails for main eTenders CSV and Q3/Q4 mini-competition files
  - Programmatic deduplication of republished notices across EUS -> ED platform migrations
  - Separation of Framework/DPS Ceilings vs Direct Contract Awards in spend, SQL views, & Benford's Law
  - 0-100 Composite Audit Risk Score combining single-bidder status, value/overrun anomaly, & IsolationForest
  - Prioritized Top-50 Audit Triage Queue + structured auditor disposition log (Precision@K ready)

Outputs:
  SQLite warehouse + views, exception CSVs, 6-tab Excel Audit Workbook, 4 PNG charts,
  audit_disposition_log.csv, audit_findings.md, summary_metrics.json, dashboard/index.html.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.ticker as mtick
import numpy as np
import pandas as pd
from scipy.stats import chisquare
from sklearn.ensemble import IsolationForest
from sklearn.preprocessing import StandardScaler

ROOT = Path(__file__).resolve().parent.parent
RAW_DIR = ROOT / "data" / "raw"
PROC_DIR = ROOT / "data" / "processed"
EXC_DIR = ROOT / "reports" / "exceptions"
FIG_DIR = ROOT / "reports" / "figures"
REP_DIR = ROOT / "reports"
DASH_DIR = ROOT / "dashboard"

for d in (PROC_DIR, EXC_DIR, FIG_DIR, REP_DIR, DASH_DIR):
    d.mkdir(parents=True, exist_ok=True)

FRAMEWORK_COMP_TYPES = {"Framework", "DPS/UQS"}

MAIN_REQUIRED_COLUMNS = [
    "Tender ID",
    "Parent Agreement ID",
    "Contracting Authority",
    "Tender/Contract Name",
    "Notice Published Date / Contract Created Date",
    "Tender Submission Deadline",
    "Award Published",
    "Cancelled Date",
    "Directive",
    "Competition Type",
    "Main Cpv Code",
    "Main Cpv Code Description",
    "Spend Category",
    "Contract Type",
    "Threshold Level",
    "Procedure",
    "Sum of Notice Estimated Value (€)",
    "Sum of Awarded Value (€)",
    "Sum of Contract Duration (Months)",
    "Sum of No of Bids Received",
    "Sum of No of SMEs Bids Received",
    "Awarded Suppliers",
    "Sum of No of Awarded SMEs",
    "TED Notice Link",
    "Platform",
]

MINICOMP_CANONICAL_COLUMNS = [
    "Name of Contracting Authority",
    "Name of Client Contracting Authority",
    "Title of Contract",
    "Suppliers",
    "Contract Award Confirmed Date",
    "Contract Start Date",
    "Contract End Date",
    "Common Procurement Vocabulary (CPV) codes",
]

MINICOMP_COLUMN_ALIASES = {
    "ContractAwardConfirmedDate": "Contract Award Confirmed Date",
    "ContractStartDate": "Contract Start Date",
    "ContractEndDate": "Contract End Date",
    "TitleOfContract": "Title of Contract",
    "NameOfContractingAuthority": "Name of Contracting Authority",
    "NameOfClientContractingAuthority": "Name of Client Contracting Authority",
    "CPV Codes": "Common Procurement Vocabulary (CPV) codes",
}

VALID_DISPOSITIONS = {
    "Pending Review",
    "Process Risk",
    "Expected Framework Ceiling",
    "Data Entry Error",
}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def normalize_text(val: object) -> str:
    if pd.isna(val):
        return ""
    return re.sub(r"\s+", " ", str(val).strip().lower())


def first_digit(x: float) -> int | None:
    if pd.isna(x) or x <= 0:
        return None
    s = f"{float(x):.6e}"
    d = int(s[0])
    return d if 1 <= d <= 9 else None


def classify_award_type(competition_type: object) -> str:
    if pd.isna(competition_type):
        return "Direct Contract Award"
    return "Framework Ceiling" if str(competition_type).strip() in FRAMEWORK_COMP_TYPES else "Direct Contract Award"


def validate_main_schema(df: pd.DataFrame, source_name: str) -> list[dict]:
    """Validate OGP main dataset columns; raise ValueError on missing required fields."""
    events: list[dict] = []
    missing = [c for c in MAIN_REQUIRED_COLUMNS if c not in df.columns]
    if missing:
        raise ValueError(f"[{source_name}] Main dataset schema drift — missing required columns: {missing}")
    extra = [c for c in df.columns if c not in MAIN_REQUIRED_COLUMNS]
    if extra:
        events.append({
            "source": source_name,
            "severity": "INFO",
            "drift_type": "unexpected_extra_columns",
            "details": f"Extra columns ignored: {extra}",
        })
    return events


def harmonize_minicomp_schema(df: pd.DataFrame, source_name: str) -> tuple[pd.DataFrame, list[dict]]:
    """
    Guardrail for OGP quarterly mini-competition schema drift (e.g., Q3 2024
    'ContractAwardConfirmedDate' vs Q4 2024 'Contract Award Confirmed Date').
    Applies explicit alias mapping + normalized whitespace fallback and fails
    loudly if any canonical required column remains missing.
    """
    out = df.copy()
    events: list[dict] = []
    rename_map: dict[str, str] = {}

    # 1. Known explicit aliases
    for col in list(out.columns):
        stripped = col.strip()
        if stripped != col:
            rename_map[col] = stripped
        target = MINICOMP_COLUMN_ALIASES.get(stripped)
        if target and target not in out.columns:
            rename_map[col] = target
            events.append({
                "source": source_name,
                "severity": "WARN",
                "drift_type": "known_alias_remapped",
                "details": f"Renamed '{col}' -> '{target}'",
            })

    if rename_map:
        out = out.rename(columns=rename_map)

    # 2. Fallback: compact alphanumeric lowercase matching for unseen spacing/casing drift
    compact_canonical = {re.sub(r"[^a-z0-9]", "", c.lower()): c for c in MINICOMP_CANONICAL_COLUMNS}
    fallback_renames: dict[str, str] = {}
    for col in list(out.columns):
        if col in MINICOMP_CANONICAL_COLUMNS:
            continue
        key = re.sub(r"[^a-z0-9]", "", col.lower())
        if key in compact_canonical and compact_canonical[key] not in out.columns:
            target = compact_canonical[key]
            fallback_renames[col] = target
            events.append({
                "source": source_name,
                "severity": "WARN",
                "drift_type": "fuzzy_spacing_remapped",
                "details": f"Auto-harmonized '{col}' -> '{target}'",
            })

    if fallback_renames:
        out = out.rename(columns=fallback_renames)

    # 3. Hard guardrail check
    missing = [c for c in MINICOMP_CANONICAL_COLUMNS if c not in out.columns]
    if missing:
        raise ValueError(f"[{source_name}] Mini-competition schema drift — missing required columns: {missing}")

    return out, events


def deduplicate_platform_migrations(df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    Programmatically identify and flag republished notices across legacy
    ('EUS Platform') and new ('ED Platform') migrations before aggregating spend.

    Rule: Within positive-value awards, group by normalized (contracting_authority,
    tender_name, rounded awarded_value_eur). Whenever a group spans >1 distinct
    platform, keep the canonical notice (preferring 'ED Platform', then latest
    award_published_date, then Framework classification) and mark the superseded
    platform notice(s) with is_platform_migration_dup = 1.
    """
    out = df.copy()
    out["is_platform_migration_dup"] = 0
    out["dedup_reason"] = None

    out["_norm_auth"] = out["contracting_authority"].map(normalize_text)
    out["_norm_name"] = out["tender_name"].map(normalize_text)
    out["_val_round"] = out["awarded_value_eur"].round(2)

    pos_mask = (out["awarded_value_eur"].notna()) & (out["awarded_value_eur"] > 0) & (out["_norm_auth"] != "") & (out["_norm_name"] != "")
    pos = out[pos_mask].copy()

    # Platform preference: ED Platform (0) over legacy EUS Platform (1)
    pos["_plat_rank"] = pos["platform"].apply(lambda p: 0 if p == "ED Platform" else 1)
    pos["_fw_rank"] = pos["competition_type"].apply(lambda c: 0 if c in FRAMEWORK_COMP_TYPES else 1)
    pos["_awd_ts"] = pd.to_datetime(pos["award_published_date"], errors="coerce")

    dup_indices: list[int] = []
    dup_records: list[dict] = []

    for (_, _, _), grp in pos.groupby(["_norm_auth", "_norm_name", "_val_round"], sort=False):
        if grp["platform"].nunique(dropna=True) < 2:
            continue
        ordered = grp.sort_values(
            by=["_plat_rank", "_fw_rank", "_awd_ts", "tender_id"],
            ascending=[True, True, False, True],
        )
        canonical = ordered.iloc[0]
        # Ensure canonical inherits Framework Ceiling if either platform tagged it as Framework
        if (grp["competition_type"].isin(FRAMEWORK_COMP_TYPES)).any() and canonical["competition_type"] not in FRAMEWORK_COMP_TYPES:
            out.loc[canonical.name, "award_class"] = "Framework Ceiling"

        for idx, row in ordered.iloc[1:].iterrows():
            reason = f"Republished across platform migration (canonical tender_id={canonical['tender_id']} on {canonical['platform']})"
            dup_indices.append(idx)
            out.loc[idx, "is_platform_migration_dup"] = 1
            out.loc[idx, "dedup_reason"] = reason
            dup_records.append({
                "superseded_tender_id": row["tender_id"],
                "superseded_platform": row["platform"],
                "canonical_tender_id": canonical["tender_id"],
                "canonical_platform": canonical["platform"],
                "contracting_authority": row["contracting_authority"],
                "tender_name": row["tender_name"],
                "award_class": out.loc[canonical.name, "award_class"],
                "awarded_value_eur": float(row["awarded_value_eur"]),
                "dedup_reason": reason,
            })

    out = out.drop(columns=["_norm_auth", "_norm_name", "_val_round"])
    dup_df = pd.DataFrame(dup_records).sort_values("awarded_value_eur", ascending=False) if dup_records else pd.DataFrame(
        columns=[
            "superseded_tender_id", "superseded_platform", "canonical_tender_id", "canonical_platform",
            "contracting_authority", "tender_name", "award_class", "awarded_value_eur", "dedup_reason",
        ]
    )
    return out, dup_df


def compute_benford(values: pd.Series) -> dict:
    """Compute first-digit Benford's Law statistics (MAD, chi-square, Nigrini conformity)."""
    digits = values.map(first_digit).dropna().astype(int)
    n = int(len(digits))
    ds = np.arange(1, 10)
    exp_pct = np.array([math.log10(1 + 1 / d) for d in range(1, 10)])
    if n == 0:
        return {
            "n": 0,
            "mad": 0.0,
            "chi2": 0.0,
            "p_value": 1.0,
            "status": "PASS",
            "conformity": "Insufficient Data",
            "digits": [{"digit": int(d), "obs_pct": 0.0, "exp_pct": round(float(e * 100), 2)} for d, e in zip(ds, exp_pct)],
        }
    obs_counts = np.array([(digits == d).sum() for d in range(1, 10)], dtype=float)
    obs_pct = obs_counts / obs_counts.sum()
    exp_counts = exp_pct * obs_counts.sum()
    chi_stat, chi_p = chisquare(f_obs=obs_counts, f_exp=exp_counts)
    mad = float(np.mean(np.abs(obs_pct - exp_pct)))
    if mad <= 0.006:
        status, conformity = "PASS", "Close Conformity"
    elif mad <= 0.012:
        status, conformity = "PASS", "Acceptable Conformity"
    elif mad <= 0.015:
        status, conformity = "WARN", "Marginally Acceptable"
    else:
        status, conformity = "FAIL", "Nonconformity"

    return {
        "n": n,
        "mad": round(mad, 4),
        "chi2": round(float(chi_stat), 1),
        "p_value": float(chi_p),
        "status": status,
        "conformity": conformity,
        "digits": [
            {"digit": int(d), "obs_pct": round(float(o * 100), 2), "exp_pct": round(float(e * 100), 2)}
            for d, o, e in zip(ds, obs_pct, exp_pct)
        ],
    }


def compute_composite_risk_scores(awarded_df: pd.DataFrame, ml_scores: pd.Series) -> pd.DataFrame:
    """
    Compute a transparent 0-100 Composite Audit Risk Score for every deduplicated
    positive-value award by combining:
      1. Single-Bidder Risk (0-35 pts)
      2. Value / Cost Overrun Anomaly (0-35 pts)
      3. IsolationForest ML Anomaly Score (0-30 pts)
    """
    scored = awarded_df.copy()
    scored["ml_anomaly_score"] = ml_scores.reindex(scored.index)

    # Component 1: Single-Bidder Risk (0-35 pts)
    c1 = np.zeros(len(scored), dtype=float)
    bids = scored["bids_received"]
    val = scored["awarded_value_eur"]
    c1 = np.where((bids == 1) & (val >= 500_000), 35.0, c1)
    c1 = np.where((bids == 1) & (val >= 100_000) & (val < 500_000), 25.0, c1)
    c1 = np.where((bids == 1) & (val < 100_000), 15.0, c1)
    c1 = np.where((bids == 2) & (val >= 500_000), 8.0, c1)

    # Component 2: Value / Cost Overrun Anomaly (0-35 pts)
    est = scored["estimated_value_eur"]
    ratio = np.where((est.notna()) & (est > 0), val / est, np.nan)
    scored["ratio"] = ratio
    c2_ratio = np.zeros(len(scored), dtype=float)
    c2_ratio = np.where(ratio > 2.0, 30.0, c2_ratio)
    c2_ratio = np.where((ratio > 1.50) & (ratio <= 2.0), 22.0, c2_ratio)
    c2_ratio = np.where((ratio > 1.25) & (ratio <= 1.50), 14.0, c2_ratio)
    c2_ratio = np.where((~np.isnan(ratio)) & (ratio < 0.25), 12.0, c2_ratio)

    # Value materiality bonus (0-5 pts, log-scaled from EUR 10k to EUR 1B+)
    log_val = np.log10(np.clip(val.fillna(1.0).values, 1.0, None))
    c2_val = np.clip((log_val - 4.0) * 1.0, 0.0, 5.0)
    c2 = np.clip(c2_ratio + c2_val, 0.0, 35.0)

    # Component 3: IsolationForest ML Anomaly Score (0-30 pts)
    c3 = np.zeros(len(scored), dtype=float)
    valid_ml = scored["ml_anomaly_score"].notna()
    if valid_ml.any():
        raw_ml = scored.loc[valid_ml, "ml_anomaly_score"].values
        lo = float(np.percentile(raw_ml, 1))
        hi = float(np.percentile(raw_ml, 99))
        denom = max(hi - lo, 1e-6)
        norm_ml = np.clip((raw_ml - lo) / denom, 0.0, 1.0)
        c3[valid_ml.values] = norm_ml * 30.0

    total = np.round(np.clip(c1 + c2 + c3, 0.0, 100.0), 1)
    scored["risk_c1_single_bid"] = np.round(c1, 1)
    scored["risk_c2_value_overrun"] = np.round(c2, 1)
    scored["risk_c3_ml_outlier"] = np.round(c3, 1)
    scored["composite_risk_score"] = total
    scored["risk_tier"] = np.select(
        [total >= 75.0, total >= 55.0, total >= 35.0],
        ["Critical", "High", "Medium"],
        default="Low",
    )

    drivers: list[str] = []
    for b, r, v, m3 in zip(bids.values, ratio, val.values, c3):
        tags = []
        if b == 1 and v >= 500_000:
            tags.append("Single-bidder >= €500k")
        elif b == 1 and v >= 100_000:
            tags.append("Single-bidder >= €100k")
        elif b == 1:
            tags.append("Single-bidder")
        if not np.isnan(r):
            if r > 2.0:
                tags.append(f"Overrun {r:.1f}x")
            elif r > 1.25:
                tags.append(f"Overrun {r:.2f}x")
            elif r < 0.25:
                tags.append(f"Under-award {r:.2f}x")
        if m3 >= 22.0:
            tags.append("IsolationForest Outlier")
        if v >= 10_000_000:
            tags.append("High-value materiality")
        drivers.append("; ".join(tags) if tags else "Baseline materiality")
    scored["primary_risk_drivers"] = drivers
    return scored


def compute_precision_at_k(disposition_df: pd.DataFrame, k: int = 50) -> dict:
    """
    Compute Precision@K from an auditor-populated audit_disposition_log.csv.
    Among the top-K rows whose disposition is finalized (not 'Pending Review'),
    'Process Risk' counts as a true positive audit finding.
    """
    top_k = disposition_df.sort_values("triage_rank").head(k)
    reviewed = top_k[top_k["disposition"] != "Pending Review"]
    n_reviewed = int(len(reviewed))
    n_tp = int((reviewed["disposition"] == "Process Risk").sum())
    precision = round(n_tp / n_reviewed, 4) if n_reviewed > 0 else None
    return {
        "k": k,
        "reviewed_count": n_reviewed,
        "process_risk_count": n_tp,
        "precision_at_k": precision,
    }


def build_excel_workbook(
    path: Path,
    recon_df: pd.DataFrame,
    controls_df: pd.DataFrame,
    single_bid_df: pd.DataFrame,
    overruns_df: pd.DataFrame,
    ml_anom_df: pd.DataFrame,
    top50_df: pd.DataFrame,
    dedup_df: pd.DataFrame,
):
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = openpyxl.Workbook()
    navy = PatternFill("solid", fgColor="1E3A5F")
    hdr_font = Font(color="FFFFFF", bold=True, size=10)
    pass_f = PatternFill("solid", fgColor="DCFCE7")
    warn_f = PatternFill("solid", fgColor="FEF3C7")
    fail_f = PatternFill("solid", fgColor="FEE2E2")

    def write_table(ws, df: pd.DataFrame, start_row: int = 1, max_rows: int = 300):
        sub = df.head(max_rows)
        for ci, col in enumerate(sub.columns, 1):
            c = ws.cell(row=start_row, column=ci, value=str(col))
            c.fill = navy
            c.font = hdr_font
            c.alignment = Alignment(horizontal="left", vertical="center")
        for ri, row in enumerate(sub.itertuples(index=False), start_row + 1):
            for ci, val in enumerate(row, 1):
                if isinstance(val, (np.floating, float)) and (math.isnan(val) or math.isinf(val)):
                    val = ""
                elif isinstance(val, (np.integer,)):
                    val = int(val)
                elif isinstance(val, (np.floating,)):
                    val = float(val)
                cell = ws.cell(row=ri, column=ci, value=val if val is not None else "")
                sv = str(val)
                if sv in ("PASS", "Low"):
                    cell.fill = pass_f
                elif sv in ("WARN", "Medium", "High"):
                    cell.fill = warn_f
                elif sv in ("FAIL", "Critical"):
                    cell.fill = fail_f
        for ci in range(1, len(sub.columns) + 1):
            col_l = get_column_letter(ci)
            sample_lens = [len(str(sub.columns[ci - 1]))] + [
                len(str(v)) for v in sub.iloc[:40, ci - 1].astype(object).fillna("")
            ]
            ws.column_dimensions[col_l].width = min(max(max(sample_lens) + 3, 12), 44)
        ws.freeze_panes = f"A{start_row + 1}"

    ws1 = wb.active
    ws1.title = "Executive Summary"
    ws1["A1"] = "Irish Public Procurement & Spend Anomaly Audit System (OGP eTenders)"
    ws1["A1"].font = Font(size=14, bold=True, color="1E3A5F")
    ws1["A2"] = (
        f"Official Irish Open Data (data.gov.ie) | Deduplicated EUS/ED Platform Migrations | "
        f"Screening indicators for human review | {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}"
    )
    ws1["A2"].font = Font(size=9, italic=True, color="64748B")
    write_table(ws1, recon_df, start_row=4, max_rows=50)

    ws2 = wb.create_sheet("Control Matrix (13 Controls)")
    write_table(ws2, controls_df, start_row=1, max_rows=50)

    ws3 = wb.create_sheet("Top-50 Audit Triage Queue")
    write_table(ws3, top50_df, start_row=1, max_rows=60)

    ws4 = wb.create_sheet("Top Single-Bidder Awards")
    write_table(ws4, single_bid_df, start_row=1, max_rows=250)

    ws5 = wb.create_sheet("Cost Overruns (>25%)")
    write_table(ws5, overruns_df, start_row=1, max_rows=250)

    ws6 = wb.create_sheet("ML Anomaly Queue (Top 250)")
    write_table(ws6, ml_anom_df, start_row=1, max_rows=250)

    ws7 = wb.create_sheet("Platform Migration Dedup")
    write_table(ws7, dedup_df, start_row=1, max_rows=100)

    wb.save(path)


def render_dashboard_html(bundle: dict) -> str:
    dj = json.dumps(bundle)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Irish Public Procurement Audit System — OGP eTenders</title>
<style>
  :root {{
    --bg: #f5f5f7;
    --surface: #ffffff;
    --border: rgba(15, 23, 42, 0.08);
    --text: #1d1d1f;
    --muted: #6e6e73;
    --accent: #0066cc;
    --teal: #0f766e;
    --amber: #b45309;
    --coral: #c81e1e;
    --green: #15803d;
    --radius: 14px;
    --shadow: 0 1px 2px rgba(0,0,0,0.04), 0 6px 20px rgba(0,0,0,0.03);
  }}
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Inter", "Segoe UI", Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.45;
    -webkit-font-smoothing: antialiased;
    padding: 28px 20px 48px;
  }}
  .wrap {{ max-width: 1260px; margin: 0 auto; }}
  header {{
    display: flex;
    justify-content: space-between;
    align-items: flex-end;
    flex-wrap: wrap;
    gap: 14px;
    margin-bottom: 24px;
  }}
  .eyebrow {{
    font-size: 0.72rem;
    font-weight: 600;
    letter-spacing: 0.08em;
    text-transform: uppercase;
    color: var(--accent);
    margin-bottom: 4px;
  }}
  h1 {{ font-size: 1.72rem; font-weight: 700; letter-spacing: -0.025em; color: var(--text); }}
  .sub {{ font-size: 0.88rem; color: var(--muted); margin-top: 3px; }}
  .pill {{
    display: inline-flex;
    align-items: center;
    gap: 6px;
    background: var(--surface);
    border: 1px solid var(--border);
    padding: 6px 12px;
    border-radius: 999px;
    font-size: 0.76rem;
    font-weight: 600;
    color: var(--text);
    box-shadow: var(--shadow);
  }}
  .dot {{ width: 7px; height: 7px; border-radius: 50%; background: var(--green); }}
  .kpis {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
    gap: 14px;
    margin-bottom: 20px;
  }}
  .kpi {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 16px 18px;
    box-shadow: var(--shadow);
  }}
  .kpi .lbl {{ font-size: 0.72rem; font-weight: 600; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; }}
  .kpi .val {{ font-size: 1.48rem; font-weight: 700; letter-spacing: -0.02em; margin-top: 6px; font-variant-numeric: tabular-nums; }}
  .kpi .hint {{ font-size: 0.76rem; color: var(--muted); margin-top: 4px; }}
  .kpi.accent .val {{ color: var(--accent); }}
  .kpi.teal .val {{ color: var(--teal); }}
  .kpi.coral .val {{ color: var(--coral); }}
  .kpi.amber .val {{ color: var(--amber); }}

  .grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 16px; margin-bottom: 16px; }}
  @media (max-width: 900px) {{ .grid {{ grid-template-columns: 1fr; }} }}
  .card {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 20px 22px;
    box-shadow: var(--shadow);
  }}
  .full {{ grid-column: 1 / -1; }}
  .card-head {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    flex-wrap: wrap;
    gap: 10px;
    margin-bottom: 14px;
  }}
  h2 {{ font-size: 1.02rem; font-weight: 650; letter-spacing: -0.015em; color: var(--text); }}
  .card-sub {{ font-size: 0.78rem; color: var(--muted); }}

  /* Split Comparison Bars */
  .split-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin-bottom: 14px; }}
  .split-box {{
    background: #fafafa;
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 14px;
  }}
  .split-box .s-lbl {{ font-size: 0.73rem; font-weight: 600; color: var(--muted); text-transform: uppercase; }}
  .split-box .s-val {{ font-size: 1.32rem; font-weight: 700; margin: 4px 0; font-variant-numeric: tabular-nums; }}
  .split-box .s-meta {{ font-size: 0.76rem; color: var(--muted); }}
  .bar-track {{ height: 10px; border-radius: 999px; background: #e5e7eb; overflow: hidden; display: flex; margin: 8px 0 6px; }}
  .bar-direct {{ background: var(--accent); }}
  .bar-fw {{ background: #64748b; }}

  /* Risk Distribution Bars */
  .dist-row {{ display: grid; grid-template-columns: 92px 1fr 90px; align-items: center; gap: 10px; margin-bottom: 10px; font-size: 0.82rem; }}
  .dist-track {{ height: 12px; background: #f1f5f9; border-radius: 999px; overflow: hidden; }}
  .dist-fill {{ height: 100%; border-radius: 999px; }}
  .fill-Critical {{ background: #dc2626; }}
  .fill-High {{ background: #ea580c; }}
  .fill-Medium {{ background: #d97706; }}
  .fill-Low {{ background: #0f766e; }}

  /* Controls & Filters */
  .toolbar {{ display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }}
  .seg {{
    display: inline-flex;
    background: #f1f5f9;
    padding: 3px;
    border-radius: 9px;
    gap: 2px;
  }}
  .seg button {{
    border: none;
    background: transparent;
    padding: 5px 10px;
    font-size: 0.76rem;
    font-weight: 600;
    color: var(--muted);
    border-radius: 7px;
    cursor: pointer;
  }}
  .seg button.active {{ background: #fff; color: var(--text); box-shadow: 0 1px 2px rgba(0,0,0,0.08); }}
  input.search {{
    border: 1px solid var(--border);
    background: #fafafa;
    border-radius: 8px;
    padding: 6px 10px;
    font-size: 0.8rem;
    color: var(--text);
    min-width: 210px;
  }}
  input.search:focus {{ outline: 2px solid rgba(0,102,204,0.25); background: #fff; }}

  /* Tables */
  .tbl-wrap {{ overflow-x: auto; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 0.81rem; }}
  th, td {{ padding: 8px 10px; border-bottom: 1px solid var(--border); text-align: left; vertical-align: top; }}
  th {{ font-size: 0.71rem; font-weight: 600; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; white-space: nowrap; }}
  td.num, th.num {{ text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }}
  tr:hover td {{ background: #f8fafc; }}
  .tag {{
    display: inline-block;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 0.71rem;
    font-weight: 650;
    white-space: nowrap;
  }}
  .tag-Critical, .tag-FAIL {{ background: #fee2e2; color: #b91c1c; }}
  .tag-High, .tag-WARN {{ background: #fef3c7; color: #b45309; }}
  .tag-Medium {{ background: #e0f2fe; color: #0369a1; }}
  .tag-Low, .tag-PASS {{ background: #dcfce7; color: #166534; }}
  .tag-Direct {{ background: #eff6ff; color: #1d4ed8; }}
  .tag-Framework {{ background: #f1f5f9; color: #475569; }}
  .score-pill {{
    display: inline-block;
    min-width: 44px;
    text-align: center;
    padding: 2px 7px;
    border-radius: 6px;
    font-weight: 700;
    font-variant-numeric: tabular-nums;
  }}
  .foot {{ text-align: center; font-size: 0.76rem; color: var(--muted); margin-top: 22px; }}
  code {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.78rem; }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <div class="eyebrow">Office of Government Procurement &middot; Ireland</div>
      <h1>Irish Public Procurement Audit System</h1>
      <div class="sub">Forensic Spend Analytics &middot; Platform Migration Deduplication &middot; Composite Audit Risk Scoring</div>
    </div>
    <div class="pill"><span class="dot"></span> Official data.gov.ie &middot; <span id="spanBadge"></span></div>
  </header>

  <section class="kpis" id="kpis"></section>

  <section class="grid">
    <div class="card">
      <div class="card-head">
        <div>
          <h2>Framework Ceilings vs Direct Contract Awards</h2>
          <div class="card-sub">Deduplicated positive awards (excludes cross-platform EUS &rarr; ED migration duplicates)</div>
        </div>
      </div>
      <div id="splitPanel"></div>
    </div>

    <div class="card">
      <div class="card-head">
        <div>
          <h2>Composite Audit Risk Score Distribution (0&ndash;100)</h2>
          <div class="card-sub">Single-bidder (35) + Value/Overrun (35) + IsolationForest (30)</div>
        </div>
      </div>
      <div id="distPanel"></div>
    </div>

    <div class="card full">
      <div class="card-head">
        <div>
          <h2>Top-50 Prioritized Audit Triage Queue</h2>
          <div class="card-sub">Ranked by Composite Audit Risk Score for human disposition (<code>reports/audit_disposition_log.csv</code>)</div>
        </div>
        <div class="toolbar">
          <div class="seg" id="classFilter">
            <button class="active" data-val="ALL">All (50)</button>
            <button data-val="Direct Contract Award">Direct Awards</button>
            <button data-val="Framework Ceiling">Framework Ceilings</button>
          </div>
          <input class="search" id="triageSearch" type="search" placeholder="Filter authority, tender, driver...">
        </div>
      </div>
      <div class="tbl-wrap"><table id="triageTbl"></table></div>
    </div>

    <div class="card">
      <div class="card-head"><h2>Top 10 Contracting Authorities (Deduplicated)</h2></div>
      <div class="tbl-wrap"><table id="aTbl"></table></div>
    </div>

    <div class="card">
      <div class="card-head"><h2>Highest Single-Bidder Rate Categories</h2></div>
      <div class="tbl-wrap"><table id="sTbl"></table></div>
    </div>

    <div class="card full">
      <div class="card-head">
        <div>
          <h2>Automated Procurement Control Matrix</h2>
          <div class="card-sub">Screening indicators prioritize human audit review &mdash; never proof of error or wrongdoing</div>
        </div>
      </div>
      <div class="tbl-wrap"><table id="cTbl"></table></div>
    </div>
  </section>

  <div class="foot">
    Audit Workbook: <code>reports/irish_procurement_audit.xlsx</code> &middot;
    Disposition Log: <code>reports/audit_disposition_log.csv</code> &middot;
    SQL Views: <code>sql/02_procurement_audit_views.sql</code>
  </div>
</div>

<script>
const D = {dj};
const K = D.kpis;
const fmtB = n => n >= 1e9 ? "€" + (n / 1e9).toFixed(2) + "B" : (n >= 1e6 ? "€" + (n / 1e6).toFixed(1) + "M" : "€" + Math.round(n).toLocaleString("en-IE"));
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}}[c]));

document.getElementById("spanBadge").textContent = K.date_span;

document.getElementById("kpis").innerHTML = [
  ["", "Notices Audited", K.total_tenders.toLocaleString("en-IE"), `${{D.deduplication.removed_rows}} platform dups removed`],
  ["accent", "Direct Contract Awards", fmtB(D.award_class_split.direct_eur), `${{D.award_class_split.direct_count.toLocaleString("en-IE")}} awards · MAD ${{D.benford_direct.mad.toFixed(4)}}`],
  ["teal", "Framework Ceilings", fmtB(D.award_class_split.framework_eur), `${{D.award_class_split.framework_count.toLocaleString("en-IE")}} frameworks · MAD ${{D.benford_framework.mad.toFixed(4)}}`],
  ["coral", "Single-Bidder >= €100k", K.single_bid_100k.toLocaleString("en-IE"), `${{K.single_bid_500k.toLocaleString("en-IE")}} are >= €500k`],
  ["amber", "Cost Overruns (>25%)", K.overruns_cnt.toLocaleString("en-IE"), "Awarded > 1.25x Estimate"],
  ["coral", "Critical / High Risk", (D.risk_score_distribution.Critical + D.risk_score_distribution.High).toLocaleString("en-IE"), `Top-50 max score: ${{D.top50_triage[0]?.composite_risk_score ?? 0}}/100`],
].map(([cls, lbl, val, hint]) => `
  <div class="kpi ${{cls}}">
    <div class="lbl">${{lbl}}</div>
    <div class="val">${{val}}</div>
    <div class="hint">${{hint}}</div>
  </div>`).join("");

// Framework vs Direct Split Panel
const sp = D.award_class_split;
const totEur = sp.direct_eur + sp.framework_eur;
const dirPct = (100 * sp.direct_eur / totEur).toFixed(1);
const fwPct = (100 * sp.framework_eur / totEur).toFixed(1);
document.getElementById("splitPanel").innerHTML = `
  <div class="split-grid">
    <div class="split-box">
      <div class="s-lbl">Direct Contract Awards</div>
      <div class="s-val" style="color:var(--accent)">${{fmtB(sp.direct_eur)}}</div>
      <div class="s-meta">${{sp.direct_count.toLocaleString("en-IE")}} awards (${{dirPct}}% of value)<br>Benford MAD: <strong>${{D.benford_direct.mad.toFixed(4)}}</strong> (${{D.benford_direct.conformity}})</div>
    </div>
    <div class="split-box">
      <div class="s-lbl">Framework / DPS Ceilings</div>
      <div class="s-val" style="color:#475569">${{fmtB(sp.framework_eur)}}</div>
      <div class="s-meta">${{sp.framework_count.toLocaleString("en-IE")}} ceilings (${{fwPct}}% of value)<br>Benford MAD: <strong>${{D.benford_framework.mad.toFixed(4)}}</strong> (${{D.benford_framework.conformity}})</div>
    </div>
  </div>
  <div class="bar-track">
    <div class="bar-direct" style="width:${{dirPct}}%"></div>
    <div class="bar-fw" style="width:${{fwPct}}%"></div>
  </div>
  <div class="card-sub">
    Platform migration dedup removed <strong>${{D.deduplication.removed_rows}}</strong> republished EUS &rarr; ED notices totaling <strong>${{fmtB(D.deduplication.removed_eur)}}</strong> before aggregation.
  </div>`;

// Risk Distribution Panel
const dist = D.risk_score_distribution;
const tiers = [
  ["Critical", "75–100", dist.Critical],
  ["High", "55–74.9", dist.High],
  ["Medium", "35–54.9", dist.Medium],
  ["Low", "0–34.9", dist.Low],
];
const maxCnt = Math.max(...tiers.map(t => t[2]), 1);
const totalScored = tiers.reduce((s, t) => s + t[2], 0);
document.getElementById("distPanel").innerHTML = tiers.map(([name, range, cnt]) => {{
  const pct = (100 * cnt / totalScored).toFixed(1);
  const w = Math.max(2, Math.round(100 * cnt / maxCnt));
  return `<div class="dist-row">
    <div><span class="tag tag-${{name}}">${{name}}</span><div style="font-size:0.7rem;color:var(--muted);margin-top:2px">${{range}}</div></div>
    <div class="dist-track"><div class="dist-fill fill-${{name}}" style="width:${{w}}%"></div></div>
    <div class="num"><strong>${{cnt.toLocaleString("en-IE")}}</strong> <span style="color:var(--muted)">(${{pct}}%)</span></div>
  </div>`;
}}).join("") + `<div class="card-sub" style="margin-top:10px">Total deduplicated positive awards scored: <strong>${{totalScored.toLocaleString("en-IE")}}</strong></div>`;

// Top-50 Triage Queue with Interactive Filter & Search
let activeClass = "ALL";
let searchQuery = "";
function renderTriage() {{
  const rows = D.top50_triage.filter(r => {{
    if (activeClass !== "ALL" && r.award_class !== activeClass) return false;
    if (searchQuery) {{
      const hay = `${{r.tender_id}} ${{r.contracting_authority}} ${{r.tender_name}} ${{r.primary_risk_drivers}}`.toLowerCase();
      if (!hay.includes(searchQuery)) return false;
    }}
    return true;
  }});
  document.getElementById("triageTbl").innerHTML = `
    <tr>
      <th>#</th><th>Score</th><th>Tier</th><th>Class</th><th>Authority &amp; Tender</th>
      <th class="num">Awarded (€)</th><th class="num">Bids</th><th>Primary Risk Drivers</th>
    </tr>` + rows.map(r => `
    <tr>
      <td class="num">${{r.triage_rank}}</td>
      <td><span class="score-pill tag-${{r.risk_tier}}">${{r.composite_risk_score.toFixed(1)}}</span></td>
      <td><span class="tag tag-${{r.risk_tier}}">${{r.risk_tier}}</span></td>
      <td><span class="tag ${{r.award_class === 'Direct Contract Award' ? 'tag-Direct' : 'tag-Framework'}}">${{r.award_class === 'Direct Contract Award' ? 'Direct' : 'Framework'}}</span></td>
      <td><strong>${{esc(r.contracting_authority)}}</strong><br><span style="color:var(--muted)"><code>${{esc(r.tender_id)}}</code> &middot; ${{esc(r.tender_name).slice(0, 82)}}</span></td>
      <td class="num"><strong>${{fmtB(r.awarded_value_eur)}}</strong></td>
      <td class="num">${{r.bids_received ?? "—"}}</td>
      <td>${{esc(r.primary_risk_drivers)}}</td>
    </tr>`).join("");
}}
document.querySelectorAll("#classFilter button").forEach(btn => {{
  btn.addEventListener("click", () => {{
    document.querySelectorAll("#classFilter button").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    activeClass = btn.dataset.val;
    renderTriage();
  }});
}});
document.getElementById("triageSearch").addEventListener("input", e => {{
  searchQuery = e.target.value.trim().toLowerCase();
  renderTriage();
}});
renderTriage();

document.getElementById("aTbl").innerHTML = `<tr><th>Authority</th><th class="num">Deduplicated Awarded</th></tr>` +
  D.top_authorities.map(a => `<tr><td>${{esc(a.contracting_authority)}}</td><td class="num"><strong>${{fmtB(a.awarded_value_eur)}}</strong></td></tr>`).join("");

document.getElementById("sTbl").innerHTML = `<tr><th>Spend Category</th><th class="num">Single-Bid %</th><th class="num">Awards</th></tr>` +
  D.single_bid_cats.map(s => `<tr><td>${{esc(s.spend_category)}}</td><td class="num"><strong>${{s.single_bid_rate_pct.toFixed(1)}}%</strong></td><td class="num">${{s.bids_known.toLocaleString("en-IE")}}</td></tr>`).join("");

document.getElementById("cTbl").innerHTML = `<tr><th>ID</th><th>Dimension</th><th>Control Check</th><th class="num">Finding</th><th>Status</th><th>Audit Note</th></tr>` +
  D.controls.map(c => `<tr><td><code>${{c.control_id}}</code></td><td>${{esc(c.dimension)}}</td><td>${{esc(c.check_name)}}</td><td class="num">${{c.finding_value}}</td><td><span class="tag tag-${{c.status}}">${{c.status}}</span></td><td>${{esc(c.audit_note)}}</td></tr>`).join("");
</script>
</body>
</html>"""


def main():
    main_csv = RAW_DIR / "Public_Procurement_Opendata_Dataset.csv"
    q3_csv = RAW_DIR / "ogp_minicomp_2024_q3.csv"
    q4_csv = RAW_DIR / "ogp_minicomp_2024_q4.csv"
    for p in (main_csv, q3_csv, q4_csv):
        assert p.exists(), f"Missing {p}"

    hashes = {
        p.name: (round(p.stat().st_size / (1024 * 1024), 2), sha256_file(p))
        for p in (main_csv, q3_csv, q4_csv)
    }

    schema_drift_events: list[dict] = []

    raw = pd.read_csv(main_csv, encoding="cp1252", low_memory=False)
    schema_drift_events.extend(validate_main_schema(raw, main_csv.name))

    df = pd.DataFrame({
        "tender_id": raw["Tender ID"].astype(str).str.replace(r"\.0$", "", regex=True).str.strip().replace("nan", None),
        "parent_agreement_id": raw["Parent Agreement ID"].astype(str).str.strip().replace("nan", None),
        "contracting_authority": raw["Contracting Authority"].astype(str).str.strip().replace("nan", None),
        "tender_name": raw["Tender/Contract Name"].astype(str).str.strip().replace("nan", None),
        "published_date": pd.to_datetime(raw["Notice Published Date / Contract Created Date"], format="%d/%m/%Y", errors="coerce"),
        "deadline_date": pd.to_datetime(raw["Tender Submission Deadline"], format="%d/%m/%Y", errors="coerce"),
        "award_published_date": pd.to_datetime(raw["Award Published"], format="%d/%m/%Y", errors="coerce"),
        "cancelled_date": pd.to_datetime(raw["Cancelled Date"], format="%d/%m/%Y", errors="coerce"),
        "directive": raw["Directive"].astype(str).str.strip().replace("nan", None),
        "competition_type": raw["Competition Type"].astype(str).str.strip().replace("nan", None),
        "main_cpv_code": raw["Main Cpv Code"].astype(str).str.replace(r"\.0$", "", regex=True).str.strip().replace("nan", None),
        "main_cpv_desc": raw["Main Cpv Code Description"].astype(str).str.strip().replace("nan", None),
        "spend_category": raw["Spend Category"].astype(str).str.strip().replace("nan", "Unspecified"),
        "contract_type": raw["Contract Type"].astype(str).str.strip().replace("nan", None),
        "threshold_level": raw["Threshold Level"].astype(str).str.strip().replace("nan", None),
        "procedure_type": raw["Procedure"].astype(str).str.strip().replace("nan", None),
        "estimated_value_eur": pd.to_numeric(raw["Sum of Notice Estimated Value (€)"], errors="coerce"),
        "awarded_value_eur": pd.to_numeric(raw["Sum of Awarded Value (€)"], errors="coerce"),
        "duration_months": pd.to_numeric(raw["Sum of Contract Duration (Months)"], errors="coerce"),
        "bids_received": pd.to_numeric(raw["Sum of No of Bids Received"], errors="coerce"),
        "sme_bids_received": pd.to_numeric(raw["Sum of No of SMEs Bids Received"], errors="coerce"),
        "awarded_suppliers": raw["Awarded Suppliers"].astype(str).str.strip().replace("nan", None),
        "awarded_smes": pd.to_numeric(raw["Sum of No of Awarded SMEs"], errors="coerce"),
        "ted_notice_link": raw["TED Notice Link"].astype(str).str.strip().replace("nan", None),
        "platform": raw["Platform"].astype(str).str.strip().replace("nan", None),
    })

    # Classify Framework Ceilings vs Direct Contract Awards
    df["award_class"] = df["competition_type"].map(classify_award_type)

    # Programmatically deduplicate republished frameworks across EUS -> ED platform migrations
    df, dedup_df = deduplicate_platform_migrations(df)
    dedup_removed_rows = int(len(dedup_df))
    dedup_removed_eur = float(dedup_df["awarded_value_eur"].sum()) if len(dedup_df) else 0.0
    dedup_df.to_csv(EXC_DIR / "platform_migration_duplicates.csv", index=False)

    # Harmonize Q3 + Q4 2024 mini-competitions with schema-drift guardrails
    mc_q3_raw = pd.read_csv(q3_csv, encoding="cp1252")
    mc_q3, ev_q3 = harmonize_minicomp_schema(mc_q3_raw, q3_csv.name)
    schema_drift_events.extend(ev_q3)
    mc_q3["quarter_label"] = "2024-Q3"

    mc_q4_raw = pd.read_csv(q4_csv, encoding="cp1252")
    mc_q4, ev_q4 = harmonize_minicomp_schema(mc_q4_raw, q4_csv.name)
    schema_drift_events.extend(ev_q4)
    mc_q4["quarter_label"] = "2024-Q4"

    mc = pd.concat([mc_q3, mc_q4], ignore_index=True)
    mc_clean = pd.DataFrame({
        "quarter_label": mc["quarter_label"],
        "contracting_authority": mc["Name of Contracting Authority"].astype(str).str.strip(),
        "client_authority": mc["Name of Client Contracting Authority"].astype(str).str.strip().replace("nan", None),
        "title": mc["Title of Contract"].astype(str).str.strip(),
        "suppliers": mc["Suppliers"].astype(str).str.strip(),
        "award_confirmed_date": pd.to_datetime(mc["Contract Award Confirmed Date"], format="%d/%m/%Y", errors="coerce").dt.strftime("%Y-%m-%d"),
        "start_date": pd.to_datetime(mc["Contract Start Date"], format="%d/%m/%Y", errors="coerce").dt.strftime("%Y-%m-%d"),
        "end_date": pd.to_datetime(mc["Contract End Date"], format="%d/%m/%Y", errors="coerce").dt.strftime("%Y-%m-%d"),
        "cpv_codes": mc["Common Procurement Vocabulary (CPV) codes"].astype(str).str.strip(),
    })

    # --- Automated Audit Controls (on deduplicated spend) ---
    total_rows = len(df)
    dup_tender_id = int(df["tender_id"].dropna().duplicated().sum())
    miss_auth = int(df["contracting_authority"].isna().sum())
    awd_pub = df[df["award_published_date"].notna()]
    awd_no_val = int(awd_pub["awarded_value_eur"].isna().sum())
    awd_no_sup = int(awd_pub["awarded_suppliers"].isna().sum())

    raw_positive_eur = float(df.loc[df["awarded_value_eur"] > 0, "awarded_value_eur"].sum())
    awarded = df[(df["awarded_value_eur"].notna()) & (df["awarded_value_eur"] > 0) & (df["is_platform_migration_dup"] == 0)].copy()

    direct_awards = awarded[awarded["award_class"] == "Direct Contract Award"].copy()
    framework_awards = awarded[awarded["award_class"] == "Framework Ceiling"].copy()

    single_100k = awarded[(awarded["bids_received"] == 1) & (awarded["awarded_value_eur"] >= 100_000)].copy()
    single_100k = single_100k.sort_values("awarded_value_eur", ascending=False)
    single_500k_cnt = int((single_100k["awarded_value_eur"] >= 500_000).sum())

    both_val = awarded[(awarded["estimated_value_eur"].notna()) & (awarded["estimated_value_eur"] > 0)].copy()
    both_val["ratio"] = both_val["awarded_value_eur"] / both_val["estimated_value_eur"]
    overruns = both_val[both_val["ratio"] > 1.25].copy()
    overruns["overrun_eur"] = (overruns["awarded_value_eur"] - overruns["estimated_value_eur"]).round(2)
    overruns["overrun_pct"] = ((overruns["ratio"] - 1.0) * 100).round(1)
    overruns = overruns.sort_values("overrun_eur", ascending=False)
    under_awards = int((both_val["ratio"] < 0.25).sum())

    df["window_days"] = (df["deadline_date"] - df["published_date"]).dt.days
    short_win = df[(df["threshold_level"] == "OJEU") & (df["window_days"].between(0, 9)) & (df["is_platform_migration_dup"] == 0)]
    bad_dur = int(((df["duration_months"].notna()) & ((df["duration_months"] <= 0) | (df["duration_months"] > 240))).sum())
    cancel_1m = int(((df["cancelled_date"].notna()) & (df["estimated_value_eur"] >= 1_000_000)).sum())

    # P11: Benford's Law — Overall, Direct Contract Awards, and Framework Ceilings
    benford_all = compute_benford(awarded["awarded_value_eur"])
    benford_direct = compute_benford(direct_awards["awarded_value_eur"])
    benford_framework = compute_benford(framework_awards["awarded_value_eur"])

    # P12: IsolationForest Unsupervised Anomaly Detection
    ml_base = both_val.copy()
    ml_base["log_awarded"] = np.log1p(ml_base["awarded_value_eur"])
    ml_base["log_ratio"] = np.log1p(np.clip(ml_base["ratio"], 0, 50))
    ml_base["bids_fill"] = ml_base["bids_received"].fillna(ml_base["bids_received"].median()).clip(0, 100)
    ml_base["dur_fill"] = ml_base["duration_months"].fillna(ml_base["duration_months"].median()).clip(0, 240)
    feat_m = ml_base[["log_awarded", "log_ratio", "bids_fill", "dur_fill"]].values
    Xs = StandardScaler().fit_transform(feat_m)
    iso = IsolationForest(n_estimators=200, contamination=0.02, random_state=42)
    ml_base["anomaly_flag"] = iso.fit_predict(Xs)
    ml_base["anomaly_score"] = (-iso.score_samples(Xs)).round(4)
    ml_anoms = ml_base[ml_base["anomaly_flag"] == -1].sort_values("anomaly_score", ascending=False).copy()

    # Composite Audit Risk Score (0-100) & Top-50 Audit Triage Queue
    scored_awards = compute_composite_risk_scores(awarded, ml_base["anomaly_score"])
    df["ml_anomaly_score"] = scored_awards["ml_anomaly_score"].reindex(df.index)
    df["composite_risk_score"] = scored_awards["composite_risk_score"].reindex(df.index)
    df["risk_tier"] = scored_awards["risk_tier"].reindex(df.index)

    risk_dist = {
        tier: int((scored_awards["risk_tier"] == tier).sum())
        for tier in ("Critical", "High", "Medium", "Low")
    }

    top50 = (
        scored_awards.sort_values(
            by=["composite_risk_score", "awarded_value_eur"],
            ascending=[False, False],
        )
        .head(50)
        .copy()
    )
    top50.insert(0, "triage_rank", range(1, len(top50) + 1))

    top50_cols = [
        "triage_rank", "tender_id", "contracting_authority", "spend_category",
        "award_class", "tender_name", "estimated_value_eur", "awarded_value_eur",
        "ratio", "bids_received", "ml_anomaly_score", "composite_risk_score",
        "risk_tier", "primary_risk_drivers",
    ]
    top50_out = top50[top50_cols].copy()
    top50_out["ratio"] = top50_out["ratio"].round(2)
    top50_out.to_csv(EXC_DIR / "top50_audit_triage_queue.csv", index=False)

    # Auditor Disposition Log (structured for Process Risk / Expected Framework Ceiling / Data Entry Error & Precision@K)
    disp_df = pd.DataFrame({
        "triage_rank": top50_out["triage_rank"],
        "tender_id": top50_out["tender_id"],
        "contracting_authority": top50_out["contracting_authority"],
        "award_class": top50_out["award_class"],
        "awarded_value_eur": top50_out["awarded_value_eur"].round(2),
        "composite_risk_score": top50_out["composite_risk_score"],
        "risk_tier": top50_out["risk_tier"],
        "primary_risk_drivers": top50_out["primary_risk_drivers"],
        "disposition": "Pending Review",
        "reviewer_initials": "",
        "review_date": "",
        "evidence_notes": "",
    })
    disp_df.to_csv(REP_DIR / "audit_disposition_log.csv", index=False)

    # Save SQLite Warehouse + Audit Views
    db_path = PROC_DIR / "irish_procurement_audit.sqlite"
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(db_path)
    df_sql = df.drop(columns=["window_days"]).copy()
    for dc in ["published_date", "deadline_date", "award_published_date", "cancelled_date"]:
        df_sql[dc] = df_sql[dc].dt.strftime("%Y-%m-%d")
    df_sql.to_sql("tenders", conn, index=False)
    mc_clean.to_sql("mini_competitions", conn, index=False)
    disp_df.to_sql("audit_disposition_log", conn, index=False)

    conn.execute("CREATE INDEX idx_tenders_auth ON tenders(contracting_authority)")
    conn.execute("CREATE INDEX idx_tenders_cat ON tenders(spend_category)")
    conn.execute("CREATE INDEX idx_tenders_class_dedup ON tenders(award_class, is_platform_migration_dup)")
    conn.execute("CREATE INDEX idx_tenders_risk ON tenders(composite_risk_score DESC)")

    conn.executescript("""
        CREATE VIEW v_direct_contract_awards AS
        SELECT * FROM tenders
        WHERE awarded_value_eur > 0 AND is_platform_migration_dup = 0 AND award_class = 'Direct Contract Award';

        CREATE VIEW v_framework_ceilings AS
        SELECT * FROM tenders
        WHERE awarded_value_eur > 0 AND is_platform_migration_dup = 0 AND award_class = 'Framework Ceiling';

        CREATE VIEW v_platform_migration_duplicates AS
        SELECT tender_id, platform, competition_type, award_class, contracting_authority,
               tender_name, awarded_value_eur, published_date, award_published_date, dedup_reason
        FROM tenders WHERE is_platform_migration_dup = 1
        ORDER BY awarded_value_eur DESC;

        CREATE VIEW v_top50_audit_triage_queue AS
        SELECT tender_id, contracting_authority, spend_category, award_class, tender_name,
               estimated_value_eur, awarded_value_eur, bids_received, ml_anomaly_score,
               composite_risk_score, risk_tier
        FROM tenders
        WHERE awarded_value_eur > 0 AND is_platform_migration_dup = 0 AND composite_risk_score IS NOT NULL
        ORDER BY composite_risk_score DESC, awarded_value_eur DESC
        LIMIT 50;
    """)
    conn.commit()
    conn.close()

    # Export existing exception CSVs (enhanced with award_class & composite_risk_score)
    sb_cols = ["tender_id", "contracting_authority", "spend_category", "award_class", "procedure_type", "tender_name", "awarded_suppliers", "awarded_value_eur", "bids_received", "award_published_date"]
    single_100k_out = single_100k[sb_cols].copy()
    single_100k_out["award_published_date"] = single_100k_out["award_published_date"].dt.strftime("%Y-%m-%d")
    single_100k_out.to_csv(EXC_DIR / "single_bidder_high_value.csv", index=False)

    ov_cols = ["tender_id", "contracting_authority", "spend_category", "award_class", "tender_name", "estimated_value_eur", "awarded_value_eur", "overrun_eur", "overrun_pct", "bids_received"]
    overruns_out = overruns[ov_cols].copy()
    overruns_out.to_csv(EXC_DIR / "cost_overruns.csv", index=False)

    ml_cols = ["tender_id", "contracting_authority", "spend_category", "award_class", "tender_name", "estimated_value_eur", "awarded_value_eur", "ratio", "bids_received", "duration_months", "anomaly_score"]
    ml_anoms_out = ml_anoms[ml_cols].copy()
    ml_anoms_out["ratio"] = ml_anoms_out["ratio"].round(2)
    ml_anoms_out.to_csv(EXC_DIR / "ml_anomalous_awards.csv", index=False)

    # Controls DataFrame (13 automated controls including P13 platform migration dedup)
    controls = [
        ("P01", "Uniqueness", "Duplicate Tender ID rows (multi-lot/updates)", dup_tender_id, "WARN" if dup_tender_id > 0 else "PASS", "Multiple awards/lots can share a Tender ID"),
        ("P02", "Completeness", "Missing Contracting Authority", miss_auth, "PASS" if miss_auth == 0 else "WARN", "Key accountability field"),
        ("P03", "Completeness", "Award published without Awarded Value (€)", awd_no_val, "FAIL" if awd_no_val > 500 else "WARN", "Disclosure completeness gap"),
        ("P04", "Completeness", "Award published without Supplier name", awd_no_sup, "FAIL" if awd_no_sup > 500 else "WARN", "Beneficiary transparency gap"),
        ("P05", "Competition", "Single-bidder awards >= €100k (bids=1)", len(single_100k), "WARN" if len(single_100k) < 500 else "FAIL", f"{single_500k_cnt:,} are >= €500k"),
        ("P06", "Cost Control", "Awarded > 1.25x Estimated Value", len(overruns), "WARN" if len(overruns) < 300 else "FAIL", "Review estimate accuracy / scope creep"),
        ("P07", "Data Entry", "Awarded < 0.25x Estimated Value", under_awards, "WARN" if under_awards > 0 else "PASS", "Potential unit/lot mismatch or savings"),
        ("P08", "Process", "OJEU notice window < 10 days", len(short_win), "WARN" if len(short_win) > 0 else "PASS", "Urgent/accelerated procedure check"),
        ("P09", "Range Check", "Invalid contract duration (<=0 or >240 mo)", bad_dur, "WARN" if bad_dur > 0 else "PASS", "Data entry hygiene"),
        ("P10", "Cancellation", "Cancelled high-value tenders (>= €1M)", cancel_1m, "WARN" if cancel_1m > 0 else "PASS", "Re-tender / planning risk"),
        ("P11", "Forensic", "Benford's Law first-digit test (Direct Awards €)", benford_direct["mad"], benford_direct["status"], f"Direct MAD={benford_direct['mad']:.4f} ({benford_direct['conformity']}); Framework MAD={benford_framework['mad']:.4f}"),
        ("P12", "ML Outlier", "IsolationForest anomalies (2% flag rate)", len(ml_anoms), "WARN", "Top statistical outliers fed into 0-100 composite risk score"),
        ("P13", "Deduplication", "Cross-platform EUS->ED migration duplicates", dedup_removed_rows, "PASS" if dedup_removed_rows == 0 else "WARN", f"Removed €{dedup_removed_eur/1e9:.2f}B double-counted ceilings before aggregation"),
    ]
    controls_df = pd.DataFrame(controls, columns=["control_id", "dimension", "check_name", "finding_value", "status", "audit_note"])
    controls_df.to_csv(REP_DIR / "control_results.csv", index=False)

    # Executive Summary Recon Table
    total_awarded_eur = float(awarded["awarded_value_eur"].sum())
    direct_eur = float(direct_awards["awarded_value_eur"].sum())
    framework_eur = float(framework_awards["awarded_value_eur"].sum())
    pub_min = df["published_date"].min()
    pub_max = df["published_date"].max()

    recon_df = pd.DataFrame([
        ("Total Tender Notices (OGP Main)", f"{total_rows:,}"),
        ("Date Span (Published)", f"{pub_min.strftime('%Y-%m-%d')} to {pub_max.strftime('%Y-%m-%d')}"),
        ("Mini-Competitions Harmonized (2024 Q3+Q4)", f"{len(mc_clean):,} ({len(schema_drift_events)} schema drift event caught)"),
        ("Platform Migration Duplicates Removed (EUS -> ED)", f"{dedup_removed_rows:,} notices (€{dedup_removed_eur/1e9:.2f}B double-count excluded)"),
        ("Deduplicated Positive-Value Notices", f"{len(awarded):,} (€{total_awarded_eur/1e9:.2f}B total vs €{raw_positive_eur/1e9:.2f}B raw)"),
        ("  — Direct Contract Awards", f"{len(direct_awards):,} awards (€{direct_eur/1e9:.2f}B)"),
        ("  — Framework & DPS Ceilings", f"{len(framework_awards):,} ceilings (€{framework_eur/1e9:.2f}B)"),
        ("Single-Bidder Awards >= €100k", f"{len(single_100k):,} (€{single_100k['awarded_value_eur'].sum()/1e9:.2f}B)"),
        ("Cost Overruns (>25% vs Estimate)", f"{len(overruns):,}"),
        ("Benford's Law MAD — Direct Contract Awards", f"{benford_direct['mad']:.4f} ({benford_direct['conformity']}, n={benford_direct['n']:,})"),
        ("Benford's Law MAD — Framework Ceilings", f"{benford_framework['mad']:.4f} ({benford_framework['conformity']}, n={benford_framework['n']:,})"),
        ("Composite Risk Score Tiers (Critical / High)", f"{risk_dist['Critical']:,} Critical / {risk_dist['High']:,} High (Top-50 queued)"),
    ], columns=["Metric", "Value"])

    # Excel Audit Workbook
    xlsx_path = REP_DIR / "irish_procurement_audit.xlsx"
    build_excel_workbook(xlsx_path, recon_df, controls_df, single_100k_out, overruns_out, ml_anoms_out, top50_out, dedup_df)

    # Aggregations for Charts & Dashboard
    top_auth = awarded.groupby("contracting_authority", as_index=False)["awarded_value_eur"].sum().sort_values("awarded_value_eur", ascending=False).head(10)
    top_cat = awarded.groupby("spend_category", as_index=False).agg(
        awarded_eur=("awarded_value_eur", "sum"),
        awards=("awarded_value_eur", "count"),
        bids_known=("bids_received", lambda s: int(s.notna().sum())),
        single_bids=("bids_received", lambda s: int((s == 1).sum())),
    ).sort_values("awarded_eur", ascending=False)
    top_cat["single_bid_rate_pct"] = (100 * top_cat["single_bids"] / top_cat["bids_known"].replace(0, np.nan)).round(1).fillna(0)

    # --- 4 Publication-Grade Charts ---
    NAVY, TEAL, AMBER, CORAL, SLATE = "#1e3a5f", "#0f766e", "#d97706", "#dc2626", "#64748b"
    plt.rcParams.update({"font.family": "DejaVu Sans", "axes.spines.top": False, "axes.spines.right": False, "axes.edgecolor": "#cbd5e1"})

    # Chart 1: Top 10 Authorities & Top 10 Spend Categories (Deduplicated)
    fig, (axL, axR) = plt.subplots(1, 2, figsize=(12.2, 5.0), dpi=160)
    ta = top_auth.sort_values("awarded_value_eur", ascending=True)
    axL.barh(ta["contracting_authority"].str[:30], ta["awarded_value_eur"] / 1e9, color=NAVY, height=0.62)
    for i, r in enumerate(ta.itertuples()):
        axL.text(r.awarded_value_eur / 1e9 + 0.05, i, f"€{r.awarded_value_eur/1e9:.2f}B" if r.awarded_value_eur >= 1e9 else f"€{r.awarded_value_eur/1e6:.0f}M", va="center", fontsize=7.5)
    axL.set_xlim(0, ta["awarded_value_eur"].max() / 1e9 * 1.28)
    axL.xaxis.set_major_locator(mtick.MaxNLocator(nbins=5))
    axL.xaxis.set_major_formatter(mtick.StrMethodFormatter("€{x:.0f}B"))
    axL.set_title("Top 10 Contracting Authorities — Deduplicated (€B)", color=NAVY, fontsize=10.2)

    tc = top_cat.head(10).sort_values("awarded_eur", ascending=True)
    axR.barh(tc["spend_category"].str[:28], tc["awarded_eur"] / 1e9, color=TEAL, height=0.62)
    for i, r in enumerate(tc.itertuples()):
        axR.text(r.awarded_eur / 1e9 + 0.05, i, f"€{r.awarded_eur/1e9:.2f}B" if r.awarded_eur >= 1e9 else f"€{r.awarded_eur/1e6:.0f}M", va="center", fontsize=7.5)
    axR.set_xlim(0, tc["awarded_eur"].max() / 1e9 * 1.28)
    axR.xaxis.set_major_locator(mtick.MaxNLocator(nbins=5))
    axR.xaxis.set_major_formatter(mtick.StrMethodFormatter("€{x:.0f}B"))
    axR.set_title("Top 10 Spend Categories — Deduplicated (€B)", color=NAVY, fontsize=10.2)
    fig.tight_layout(pad=1.6)
    fig.savefig(FIG_DIR / "01_top_authorities_and_categories.png", bbox_inches="tight")
    plt.close(fig)

    # Chart 2: Single-Bidder Rate % by Spend Category
    sb_cat = top_cat[top_cat["bids_known"] >= 50].sort_values("single_bid_rate_pct", ascending=False).head(12).sort_values("single_bid_rate_pct", ascending=True)
    fig, ax = plt.subplots(figsize=(10.0, 5.0), dpi=160)
    scols = [CORAL if v >= 35 else (AMBER if v >= 20 else NAVY) for v in sb_cat["single_bid_rate_pct"]]
    ax.barh(sb_cat["spend_category"].str[:32], sb_cat["single_bid_rate_pct"], color=scols, height=0.62)
    for i, r in enumerate(sb_cat.itertuples()):
        ax.text(r.single_bid_rate_pct + 0.6, i, f"{r.single_bid_rate_pct:.1f}% (n={r.bids_known:,})", va="center", fontsize=7.8)
    ax.set_xlim(0, sb_cat["single_bid_rate_pct"].max() * 1.32)
    ax.xaxis.set_major_formatter(mtick.PercentFormatter(decimals=0))
    ax.set_title("Single-Bidder Award Rate % by Spend Category (Min 50 Awards w/ Bid Count)", color=NAVY, pad=12, fontsize=10.5)
    fig.tight_layout()
    fig.savefig(FIG_DIR / "02_single_bidder_risk_by_category.png", bbox_inches="tight")
    plt.close(fig)

    # Chart 3: Benford's Law — Direct Contract Awards vs Framework Ceilings
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(12.0, 4.6), dpi=160, sharey=True)
    ds = np.arange(1, 10)
    for ax, bstat, title, col in [
        (ax1, benford_direct, f"Direct Contract Awards (n={benford_direct['n']:,}, MAD={benford_direct['mad']:.4f})", NAVY),
        (ax2, benford_framework, f"Framework / DPS Ceilings (n={benford_framework['n']:,}, MAD={benford_framework['mad']:.4f})", SLATE),
    ]:
        obs_v = [d["obs_pct"] for d in bstat["digits"]]
        exp_v = [d["exp_pct"] for d in bstat["digits"]]
        ax.bar(ds, obs_v, color=col, width=0.58, alpha=0.88, label="Observed (%)")
        ax.plot(ds, exp_v, color=CORAL, marker="o", linewidth=2.0, label="Benford Expected")
        ax.set_xticks(ds)
        ax.yaxis.set_major_formatter(mtick.PercentFormatter(decimals=0))
        ax.set_xlabel("First Significant Digit (1–9)", fontweight="bold")
        ax.grid(axis="y", linestyle="--", alpha=0.35)
        ax.set_title(title, color=NAVY, fontsize=9.8)
        ax.legend(frameon=False, fontsize=8.5)
    ax1.set_ylabel("Share of Notices (%)", fontweight="bold")
    fig.suptitle("Benford's Law First-Digit Separation: Direct Contract Awards vs Framework Ceilings", color=NAVY, fontsize=11, fontweight="bold", y=1.02)
    fig.tight_layout()
    fig.savefig(FIG_DIR / "03_benford_law_award_values.png", bbox_inches="tight")
    plt.close(fig)

    # Chart 4: Estimated vs Awarded Log-Log Scatter (Overruns + IsolationForest Outliers)
    fig, ax = plt.subplots(figsize=(9.4, 5.2), dpi=160)
    normal = ml_base[(ml_base["anomaly_flag"] == 1) & (ml_base["ratio"] <= 1.25)]
    ov_only = ml_base[(ml_base["anomaly_flag"] == 1) & (ml_base["ratio"] > 1.25)]
    anom = ml_base[ml_base["anomaly_flag"] == -1]
    ax.scatter(normal["estimated_value_eur"], normal["awarded_value_eur"], s=6, alpha=0.22, color=SLATE, label=f"Normal ({len(normal):,})")
    ax.scatter(ov_only["estimated_value_eur"], ov_only["awarded_value_eur"], s=10, alpha=0.55, color=AMBER, label=f"Overrun >1.25x ({len(ov_only):,})")
    ax.scatter(anom["estimated_value_eur"], anom["awarded_value_eur"], s=16, alpha=0.80, color=CORAL, label=f"ML Anomaly ({len(anom):,})")
    lim_lo, lim_hi = 1e3, 1e9
    ax.plot([lim_lo, lim_hi], [lim_lo, lim_hi], linestyle="--", color=NAVY, linewidth=1.2, label="1:1 Estimate = Award")
    ax.set_xscale("log")
    ax.set_yscale("log")
    ax.set_xlim(lim_lo, lim_hi)
    ax.set_ylim(lim_lo, lim_hi)
    ax.set_xlabel("Notice Estimated Value (€, log scale)", fontweight="bold")
    ax.set_ylabel("Awarded Value (€, log scale)", fontweight="bold")
    ax.legend(frameon=False, fontsize=8.5, loc="upper left")
    ax.grid(True, linestyle="--", alpha=0.25)
    ax.set_title("Estimated vs Awarded Contract Values — Overruns & IsolationForest Outliers", color=NAVY, pad=12, fontsize=10.5)
    fig.tight_layout()
    fig.savefig(FIG_DIR / "04_estimated_vs_awarded_anomalies.png", bbox_inches="tight")
    plt.close(fig)

    # Save DATA_SOURCE.md
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    hash_rows = "\n".join(f"| `{k}` | {sz} MB | `{h}` |" for k, (sz, h) in hashes.items())
    (ROOT / "DATA_SOURCE.md").write_text(f"""# Data Source & Provenance

- **Publisher:** Office of Government Procurement (OGP), Ireland (`data.gov.ie` / `assets.gov.ie`)
- **License:** Irish Public Sector Information (Open Data, attribution required)
- **Last Verified Run:** {now_utc}
- **Encoding:** Windows-1252 (`cp1252`) decoded cleanly to preserve `€` and Irish fadas.

| File | Size | SHA-256 |
|---|---:|---|
{hash_rows}
""", encoding="utf-8")

    # Save audit_findings.md
    ctrl_md = "\n".join(
        f"| `{r.control_id}` | {r.dimension} | {r.check_name} | {r.finding_value} | **{r.status}** | {r.audit_note} |"
        for r in controls_df.itertuples()
    )
    (REP_DIR / "audit_findings.md").write_text(f"""# Irish Public Procurement Audit Findings — OGP eTenders

> **Audit Disclaimer:** Single-bidder awards, cost overruns, Benford deviations, `IsolationForest` outliers, and composite risk scores are **risk-based screening indicators for human review** — never proof of error, bias, or wrongdoing.

## Headline Verified Metrics

- **Total Notices Audited:** {total_rows:,} (`{pub_min.strftime('%Y-%m-%d')}` to `{pub_max.strftime('%Y-%m-%d')}`)
- **Platform Migration Deduplication (`EUS -> ED`):** Removed **{dedup_removed_rows:,}** republished notices totaling **€{dedup_removed_eur/1e9:.2f}B** before spend aggregation (e.g., Uisce Éireann `21/050` €3.524B and `22/012` €700M).
- **Deduplicated Positive-Value Notices:** {len(awarded):,} (**€{total_awarded_eur/1e9:.2f}B** total vs €{raw_positive_eur/1e9:.2f}B raw):
  - **Direct Contract Awards:** {len(direct_awards):,} awards (**€{direct_eur/1e9:.2f}B**)
  - **Framework & DPS Ceilings:** {len(framework_awards):,} ceilings (**€{framework_eur/1e9:.2f}B**)
- **Benford's Law First-Digit Separation:**
  - **Direct Contract Awards:** `MAD = {benford_direct['mad']:.4f}` (**{benford_direct['conformity']}**, `n = {benford_direct['n']:,}`)
  - **Framework / DPS Ceilings:** `MAD = {benford_framework['mad']:.4f}` (**{benford_framework['conformity']}**, `n = {benford_framework['n']:,}`)
- **Single-Bidder Awards `>= €100k`:** {len(single_100k):,} (`{single_500k_cnt:,}` are `>= €500k`)
- **Cost Overruns (`> 1.25x` estimate):** {len(overruns):,}
- **Composite Audit Risk Score (0–100):** `{risk_dist['Critical']:,}` Critical (75–100), `{risk_dist['High']:,}` High (55–74.9), `{risk_dist['Medium']:,}` Medium (35–54.9), `{risk_dist['Low']:,}` Low (0–34.9).
- **Schema-Drift Guardrails:** Harmonized `{len(mc_clean):,}` 2024 Q3/Q4 mini-competitions; automatically caught and logged `{len(schema_drift_events)}` schema drift event(s).

## Auditor Disposition Rubric & Precision@K

The Top-50 prioritized queue is exported to `reports/audit_disposition_log.csv`. Auditors assign one of three final dispositions to each reviewed item:
- **`Process Risk`** *(True Positive for Precision@K)*: Confirmed competition restriction, unapproved scope expansion, or procedural control gap requiring management follow-up.
- **`Expected Framework Ceiling`**: Multi-year multi-supplier framework ceiling or legitimate sole-source statutory exemption (not a process failure).
- **`Data Entry Error`**: Unit/decimal entry mistake, lot-level vs parent-level estimate mismatch, or eTenders portal publication error.

`Precision@K = (# Process Risk in top-K reviewed) / (# reviewed in top-K)`.

## 13-Control Audit Matrix

| ID | Dimension | Check | Finding | Status | Note |
|---|---|---|---:|---|---|
{ctrl_md}
""", encoding="utf-8")

    # Build JSON bundle
    top50_json = top50_out.replace({np.nan: None}).to_dict(orient="records")
    bundle = {
        "kpis": {
            "total_tenders": total_rows,
            "awarded_count": int(len(awarded)),
            "raw_awarded_eur": round(raw_positive_eur, 2),
            "total_awarded_eur": round(total_awarded_eur, 2),
            "single_bid_100k": int(len(single_100k)),
            "single_bid_500k": single_500k_cnt,
            "overruns_cnt": int(len(overruns)),
            "benford_mad": benford_all["mad"],
            "benford_status": benford_all["status"],
            "ml_anomalies": int(len(ml_anoms)),
            "date_span": f"{pub_min.strftime('%Y-%m')} to {pub_max.strftime('%Y-%m')}",
        },
        "deduplication": {
            "removed_rows": dedup_removed_rows,
            "removed_eur": round(dedup_removed_eur, 2),
        },
        "award_class_split": {
            "direct_count": int(len(direct_awards)),
            "direct_eur": round(direct_eur, 2),
            "framework_count": int(len(framework_awards)),
            "framework_eur": round(framework_eur, 2),
        },
        "risk_score_distribution": risk_dist,
        "top50_triage": top50_json,
        "top_authorities": top_auth.to_dict(orient="records"),
        "single_bid_cats": sb_cat.sort_values("single_bid_rate_pct", ascending=False).head(10).to_dict(orient="records"),
        "controls": controls_df.to_dict(orient="records"),
        "benford": benford_all["digits"],
        "benford_direct": benford_direct,
        "benford_framework": benford_framework,
        "schema_drift_events": schema_drift_events,
    }
    (REP_DIR / "summary_metrics.json").write_text(json.dumps(bundle, indent=2), encoding="utf-8")
    (DASH_DIR / "index.html").write_text(render_dashboard_html(bundle), encoding="utf-8")

    print(
        f"AUDIT PIPELINE DONE: {total_rows:,} tenders | Dedup removed: {dedup_removed_rows} (€{dedup_removed_eur/1e9:.2f}B) | "
        f"Direct: {len(direct_awards):,} (€{direct_eur/1e9:.2f}B, MAD={benford_direct['mad']:.4f}) | "
        f"Framework: {len(framework_awards):,} (€{framework_eur/1e9:.2f}B, MAD={benford_framework['mad']:.4f}) | "
        f"Critical/High Risk: {risk_dist['Critical']:,}/{risk_dist['High']:,} | Top-50 queued"
    )


if __name__ == "__main__":
    main()
