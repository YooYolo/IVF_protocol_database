"""Unit tests for LLM extraction normalization, timeline filtering, and completeness gate."""

import json
import sqlite3
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ivf_db.extractor import (  # noqa: E402
    filter_reddit_timeline_for_prompt,
    normalize_extracted_cycle,
    parse_llm_json,
)
from ivf_db.pipeline import init_database, upsert_cycle_record  # noqa: E402


class TestLLMExtractor(unittest.TestCase):
    def test_parse_markdown_fenced_json(self) -> None:
        fenced = '```json\n{"cycles": [{"cycle_label": "c1"}]}\n```'
        parsed = parse_llm_json(fenced)
        self.assertEqual(len(parsed["cycles"]), 1)
        self.assertEqual(parsed["cycles"][0]["cycle_label"], "c1")

    def test_timeline_prunes_non_clinical_comments(self) -> None:
        stitched = {
            "author": "test_user",
            "timeline": [
                {
                    "type": "post",
                    "created_utc": 1700000000,
                    "url": "https://reddit.com/1",
                    "title": "Cycle start",
                    "text": "Starting tonight!",
                },
                {
                    "type": "comment",
                    "created_utc": 1700003600,
                    "url": "https://reddit.com/2",
                    "title": "",
                    "text": "Congrats, cute dog and awesome kitchen!",
                },
                {
                    "type": "comment",
                    "created_utc": 1700086400,
                    "url": "https://reddit.com/3",
                    "title": "",
                    "text": "Stim day 6: Gonal 225, Menopur 150, E2 980, R: 14mm, 13mm",
                },
            ],
        }
        prompt, urls = filter_reddit_timeline_for_prompt(stitched)
        self.assertIn("Starting tonight!", prompt)
        self.assertIn("Stim day 6: Gonal 225", prompt)
        self.assertNotIn("cute dog", prompt)
        self.assertEqual(urls, ["https://reddit.com/1", "https://reddit.com/3"])

    def test_normalize_and_sqlite_upsert_roundtrip(self) -> None:
        raw_llm_cycle = {
            "cycle_label": "c2",
            "poster_handle": "SamplePatient",
            "cycle_date_approx": "2026-09",
            "patient_baseline": {
                "age": "34",
                "amh_ng_ml": "2.4",
                "afc_right": 12,
                "afc_left": 11,
            },
            "protocol": {
                "cycle_number": 2,
                "protocol_type": "GnRH-Antagonist",
                "priming": {"type": "Luteal Estradiol", "duration_days": "10"},
                "starting_gonadotropin_total_iu": "300 IU",
                "total_stim_days": 10,
                "trigger": {
                    "stim_day": 10,
                    "trigger_category": "Dual Trigger",
                    "medications": [
                        {"drug": "Lupron", "dose": 40, "unit": "units"},
                        {"drug": "Novarel", "dose": 1500, "unit": "IU"},
                    ],
                },
                "fertilization_method": "icsi",
            },
            "daily_monitoring": [
                {
                    "stim_day": 6,
                    "medications": [
                        {"drug": "Gonal-F", "dose": "225 IU", "unit": "IU"},
                        {"drug": "Menopur", "dose": "75 IU", "unit": "IU"},
                    ],
                    "hormones": {"e2_pg_ml": "940 pg/mL"},
                    "ultrasound": {
                        "right_follicles_mm": [13.5, 14.5, 12.0],
                        "left_follicles_mm": [13.0, 12.5],
                    },
                },
                {
                    "stim_day": 10,
                    "medications": [
                        {"drug": "Gonal-F", "dose": 175, "unit": "IU"},
                        {"drug": "Menopur", "dose": 75, "unit": "IU"},
                    ],
                    "hormones": {"e2_pg_ml": 2650},
                    "ultrasound": {
                        "right_follicles_mm": [19.0, 18.0, 17.5, 16.0],
                        "left_follicles_mm": [18.5, 17.0, 15.5],
                    },
                },
            ],
            "outcomes": {
                "eggs_retrieved": "19",
                "mature_mii": "16",
                "fertilized_2pn": "14",
                "blastocysts_total": "9",
                "euploid_blasts": "6",
            },
        }

        record = normalize_extracted_cycle(
            raw_cycle=raw_llm_cycle,
            default_platform="reddit",
            default_subforum="r/IVF",
            default_author="SamplePatient",
            fallback_urls=["https://reddit.com/r/IVF/comments/xyz"],
            stitched_count=4,
            cycle_idx=1,
        )

        self.assertEqual(record["case_id"], "reddit_SamplePatient_c2")
        self.assertEqual(record["patient_baseline"]["afc_total"], 23)
        self.assertEqual(record["protocol"]["trigger"]["trigger_category"], "dual_trigger")
        self.assertEqual(record["protocol"]["fertilization_method"], "ICSI")
        self.assertTrue(record["completeness_gate"]["passed"])
        self.assertEqual(record["outcomes"]["maturity_rate_pct"], 84.2)

        # Verify in-memory SQLite roundtrip
        conn = sqlite3.connect(":memory:")
        conn.executescript((ROOT / "schema" / "init_db.sql").read_text(encoding="utf-8"))
        ok, gate = upsert_cycle_record(conn, record, require_gate_pass=True)
        self.assertTrue(ok)
        self.assertTrue(gate["passed"])

        row = conn.execute(
            "SELECT afc_total, trigger_category, maturity_rate_pct, peak_e2_pg_ml FROM cases WHERE case_id = ?",
            ("reddit_SamplePatient_c2",),
        ).fetchone()
        self.assertEqual(row, (23, "dual_trigger", 84.2, 2650.0))


if __name__ == "__main__":
    unittest.main()
