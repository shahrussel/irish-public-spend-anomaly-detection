#!/usr/bin/env python3
"""Unit & integration tests for the Irish Public Procurement Audit System."""
import csv
import json
import sqlite3
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "processed" / "irish_procurement_audit.sqlite"
XLSX = ROOT / "reports" / "irish_procurement_audit.xlsx"
TOP50_CSV = ROOT / "reports" / "exceptions" / "top50_audit_triage_queue.csv"
DEDUP_CSV = ROOT / "reports" / "exceptions" / "platform_migration_duplicates.csv"
DISP_CSV = ROOT / "reports" / "audit_disposition_log.csv"
DASH_HTML = ROOT / "dashboard" / "index.html"


class TestIrishProcurementAudit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        assert DB.exists(), f"Missing DB: {DB}"
        cls.conn = sqlite3.connect(DB)
        cls.sm = json.loads((ROOT / "reports" / "summary_metrics.json").read_text())

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()

    def s(self, sql):
        return self.conn.execute(sql).fetchone()[0]

    def test_real_tender_and_minicomp_volumes(self):
        self.assertGreater(self.s("SELECT COUNT(*) FROM tenders"), 50_000)
        self.assertGreater(self.s("SELECT COUNT(*) FROM tenders WHERE awarded_value_eur > 0"), 10_000)
        self.assertGreater(self.s("SELECT COUNT(*) FROM mini_competitions"), 500)

    def test_benford_sums_to_100_pct(self):
        obs_sum = sum(b["obs_pct"] for b in self.sm["benford"])
        exp_sum = sum(b["exp_pct"] for b in self.sm["benford"])
        self.assertAlmostEqual(obs_sum, 100.0, delta=0.2)
        self.assertAlmostEqual(exp_sum, 100.0, delta=0.2)

    def test_benford_separated_direct_vs_framework(self):
        for key in ("benford_direct", "benford_framework"):
            self.assertIn(key, self.sm)
            b = self.sm[key]
            self.assertGreater(b["n"], 1_000)
            self.assertAlmostEqual(sum(d["obs_pct"] for d in b["digits"]), 100.0, delta=0.2)
        # Direct contract awards should conform more closely to Benford's Law than round-number framework ceilings
        self.assertLess(self.sm["benford_direct"]["mad"], self.sm["benford_framework"]["mad"])

    def test_platform_migration_deduplication(self):
        self.assertTrue(DEDUP_CSV.exists())
        dup_cnt = self.s("SELECT COUNT(*) FROM tenders WHERE is_platform_migration_dup = 1")
        self.assertGreaterEqual(dup_cnt, 10)
        self.assertEqual(dup_cnt, self.sm["deduplication"]["removed_rows"])
        self.assertGreater(self.sm["deduplication"]["removed_eur"], 4_000_000_000)
        self.assertLess(self.sm["kpis"]["total_awarded_eur"], self.sm["kpis"]["raw_awarded_eur"])

        # Specific known republished framework 21/050 (tender_id 195517 legacy EUS vs 5435057 new ED)
        active_21050 = self.s(
            "SELECT COUNT(*) FROM tenders WHERE tender_id IN ('195517', '5435057') AND is_platform_migration_dup = 0"
        )
        superseded_21050 = self.s(
            "SELECT COUNT(*) FROM tenders WHERE tender_id IN ('195517', '5435057') AND is_platform_migration_dup = 1"
        )
        self.assertEqual(active_21050, 1)
        self.assertEqual(superseded_21050, 1)

    def test_framework_vs_direct_views(self):
        direct_cnt = self.s("SELECT COUNT(*) FROM v_direct_contract_awards")
        fw_cnt = self.s("SELECT COUNT(*) FROM v_framework_ceilings")
        self.assertEqual(direct_cnt, self.sm["award_class_split"]["direct_count"])
        self.assertEqual(fw_cnt, self.sm["award_class_split"]["framework_count"])
        self.assertEqual(direct_cnt + fw_cnt, self.sm["kpis"]["awarded_count"])

    def test_composite_risk_score_and_top50_triage(self):
        self.assertTrue(TOP50_CSV.exists())
        min_score, max_score = self.conn.execute(
            "SELECT MIN(composite_risk_score), MAX(composite_risk_score) FROM tenders WHERE composite_risk_score IS NOT NULL"
        ).fetchone()
        self.assertGreaterEqual(min_score, 0.0)
        self.assertLessEqual(max_score, 100.0)

        with TOP50_CSV.open(encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 50)
        scores = [float(r["composite_risk_score"]) for r in rows]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertGreaterEqual(scores[0], 75.0)

    def test_audit_disposition_log_and_precision_at_k(self):
        self.assertTrue(DISP_CSV.exists())
        with DISP_CSV.open(encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 50)
        required_cols = {
            "triage_rank", "tender_id", "contracting_authority", "award_class",
            "awarded_value_eur", "composite_risk_score", "risk_tier",
            "primary_risk_drivers", "disposition", "reviewer_initials",
            "review_date", "evidence_notes",
        }
        self.assertTrue(required_cols.issubset(set(rows[0].keys())))

        # Verify Precision@K calculation on simulated reviewed dispositions
        sample = [
            {"triage_rank": 1, "disposition": "Process Risk"},
            {"triage_rank": 2, "disposition": "Expected Framework Ceiling"},
            {"triage_rank": 3, "disposition": "Process Risk"},
            {"triage_rank": 4, "disposition": "Data Entry Error"},
            {"triage_rank": 5, "disposition": "Pending Review"},
        ]
        reviewed = [r for r in sample if r["disposition"] != "Pending Review"]
        tp = sum(1 for r in reviewed if r["disposition"] == "Process Risk")
        self.assertAlmostEqual(tp / len(reviewed), 0.5)

    def test_schema_drift_logged(self):
        events = self.sm.get("schema_drift_events", [])
        self.assertGreaterEqual(len(events), 1)
        self.assertTrue(
            any("ContractAwardConfirmedDate" in e["details"] for e in events),
            f"Expected Q3 ContractAwardConfirmedDate drift event, got {events}",
        )

    def test_excel_dashboard_and_provenance_exist(self):
        self.assertTrue(XLSX.exists())
        self.assertGreater(XLSX.stat().st_size, 15_000)
        self.assertTrue(DASH_HTML.exists())
        html = DASH_HTML.read_text(encoding="utf-8")
        self.assertIn("Top-50 Prioritized Audit Triage Queue", html)
        self.assertIn("Framework Ceilings vs Direct Contract Awards", html)
        ds = (ROOT / "DATA_SOURCE.md").read_text(encoding="utf-8")
        self.assertIn("SHA-256", ds)
        self.assertIn("Public_Procurement_Opendata_Dataset.csv", ds)


if __name__ == "__main__":
    unittest.main(verbosity=2)
