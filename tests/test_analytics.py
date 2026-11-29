"""Unit tests for dashboard analytics: dosing trajectories, daily med arrows, cohort growth, and comparison."""

import ast
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ivf_db.analytics import (  # noqa: E402
    classify_dosing_pattern,
    compute_cohort_growth_summary,
    compute_cohort_sizes_and_growth_tables,
    compute_scan_cohort_series,
    compute_tertile_growth_summary,
    expand_daily_medication_lanes,
    extract_estimated_scan_logs,
    split_into_fixed_ranks,
    split_into_size_bands,
    split_into_tertiles,
    summarize_cycle_for_comparison,
)


def _make_synthetic_cycle() -> dict:
    """Deterministic synthetic longitudinal cycle fixture (no personal data)."""
    return {
        "case_id": "synthetic_fixture_c1",
        "source": {"platform": "synthetic"},
        "patient_baseline": {
            "age": 34,
            "amh_ng_ml": 2.4,
            "afc_total": 18,
            "diagnoses": ["Unexplained"],
        },
        "protocol": {
            "priming": {"type": "OCP", "duration_days": 14},
            "starting_gonadotropin_total_iu": 300,
            "total_stim_days": 9,
            "trigger": {"category": "dual_trigger", "medications": "Lupron + hCG"},
        },
        "outcomes": {
            "eggs_retrieved": 15,
            "mature_mii": 12,
            "maturity_rate_pct": 80.0,
            "blastocysts_total": 5,
            "euploid_blasts": 3,
        },
        "daily_monitoring": [
            {
                "stim_day": 1,
                "medications": [
                    {"drug": "Gonal-F", "dose": 225, "unit": "IU"},
                    {"drug": "Menopur", "dose": 75, "unit": "IU"},
                ],
            },
            {
                "stim_day": 5,
                "medications": [
                    {"drug": "Gonal-F", "dose": 225, "unit": "IU"},
                    {"drug": "Menopur", "dose": 75, "unit": "IU"},
                    {"drug": "Cetrotide", "dose": 0.25, "unit": "mg"},
                ],
            },
            {
                "stim_day": 6,
                "hormones": {"e2_pg_ml": 680.0, "lh_miu_ml": 1.8},
                "ultrasound": {
                    "left_follicles_mm": [13.0, 12.0, 11.0, 10.0, 9.0, 8.0],
                    "right_follicles_mm": [14.0, 12.5, 11.5, 10.5, 9.5, 8.5],
                },
                "medications": [
                    {"drug": "Gonal-F", "dose": 225, "unit": "IU"},
                    {"drug": "Menopur", "dose": 75, "unit": "IU"},
                    {"drug": "Cetrotide", "dose": 0.25, "unit": "mg"},
                ],
            },
            {
                "stim_day": 8,
                "hormones": {"e2_pg_ml": 1650.0, "lh_miu_ml": 1.2},
                "ultrasound": {
                    "left_follicles_mm": [16.5, 15.5, 14.5, 13.0, 12.0, 11.0, 9.5],
                    "right_follicles_mm": [17.5, 16.0, 15.0, 13.5, 12.5, 11.5, 10.0, 9.0],
                },
                "medications": [
                    {"drug": "Gonal-F", "dose": 225, "unit": "IU"},
                    {"drug": "Menopur", "dose": 75, "unit": "IU"},
                    {"drug": "Cetrotide", "dose": 0.25, "unit": "mg"},
                ],
            },
            {
                "stim_day": 9,
                "hormones": {"e2_pg_ml": 2450.0, "lh_miu_ml": 0.9},
                "ultrasound": {
                    "left_follicles_mm": [19.0, 18.0, 17.0, 16.0, 15.0, 14.0, 12.0, 11.0, 10.0],
                    "right_follicles_mm": [20.0, 18.5, 17.0, 17.0, 17.0, 15.5, 15.0, 13.0, 11.5, 10.5],
                },
                "medications": [
                    {"drug": "Gonal-F", "dose": 225, "unit": "IU"},
                    {"drug": "Menopur", "dose": 75, "unit": "IU"},
                    {"drug": "Cetrotide", "dose": 0.25, "unit": "mg"},
                    {"drug": "Lupron + hCG trigger", "dose": None, "unit": None},
                ],
            },
        ],
    }


class TestDashboardAnalytics(unittest.TestCase):
    def test_steady_dosing_and_tertile_growth(self) -> None:
        c1 = _make_synthetic_cycle()
        self.assertEqual(classify_dosing_pattern(c1), "steady")

        cols, rows = compute_tertile_growth_summary(c1)
        self.assertEqual(
            cols,
            [
                "Cohort",
                "Scan 1 (Day 6) Sizes",
                "Day 6 → Day 8 Growth",
                "Scan 2 (Day 8) Sizes",
                "Day 8 → Day 9 Growth",
                "Scan 3 (Day 9) Sizes",
            ],
        )
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0]["Cohort"], "Lead Cohort (Top 1/3)")
        self.assertEqual(rows[3]["Cohort"], "Total Measured Follicles")
        self.assertIn("mm/d", rows[0]["Day 6 → Day 8 Growth"])
        self.assertIn("mm/d", rows[1]["Day 8 → Day 9 Growth"])

        lanes = expand_daily_medication_lanes(c1)
        cats = {e["category"] for e in lanes}
        self.assertEqual(cats, {"rfsh", "menopur", "antagonist", "trigger"})

    def test_fixed_rank_isolates_newly_recruited_follicles(self) -> None:
        c1 = _make_synthetic_cycle()
        cols, rows = compute_cohort_growth_summary(c1, mode="fixed_rank", include_overall=True)
        self.assertIn("Overall (Day 6 → Day 9)", cols)
        # Scan 1 has 12 follicles -> Ranks #1-4, #5-8, #9-12, Newly Recruited #13+, plus Total row
        self.assertEqual(len(rows), 5)
        self.assertEqual(rows[0]["Cohort"], "Lead Cohort (Ranks #1–4)")
        self.assertEqual(rows[2]["Cohort"], "Trailing Cohort (Ranks #9–12)")
        self.assertEqual(rows[3]["Cohort"], "Newly Recruited (Ranks #13+)")
        self.assertEqual(rows[4]["Cohort"], "Total Measured Follicles")
        self.assertIn("mm/d", rows[2]["Day 8 → Day 9 Growth"])
        self.assertEqual(rows[3]["Scan 1 (Day 6) Sizes"], "—")
        self.assertEqual(rows[3]["Day 6 → Day 8 Growth"], "+3 recruited")

        series = compute_scan_cohort_series(c1, mode="fixed_rank")
        keys = [s["key"] for s in series]
        self.assertEqual(keys, ["lead", "intermediate", "trailing", "recruited"])
        dash_by_key = {s["key"]: s["dash"] for s in series}
        self.assertEqual(dash_by_key["lead"], "dash")
        self.assertEqual(dash_by_key["intermediate"], "solid")
        self.assertEqual(dash_by_key["trailing"], "dash")

    def test_size_band_cohort_mode(self) -> None:
        c1 = _make_synthetic_cycle()
        cols, rows = compute_cohort_growth_summary(c1, mode="size_band", include_overall=True)
        self.assertEqual(len(rows), 4)
        self.assertIn("Day 6 → Day 8 Count Shift", cols)
        # On Day 6, 0 follicles >= 16mm; by Day 9, 9 follicles >= 16mm listed explicitly with cohort count n=9
        self.assertEqual(rows[0]["Scan 1 (Day 6) Sizes"], "n=0")
        self.assertEqual(
            rows[0]["Scan 3 (Day 9) Sizes"],
            "n=9: 20, 19, 18.5, 18, 17, 17, 17, 17, 16 mm",
        )

    def test_aligned_sizes_and_growth_tables(self) -> None:
        c1 = _make_synthetic_cycle()
        s_cols, s_rows, g_cols, g_rows = compute_cohort_sizes_and_growth_tables(
            c1, mode="tertile", include_overall=True
        )
        # Both tables must have the exact same column count so Scan 1 -> 2 aligns with Scan 2's column
        self.assertEqual(len(s_cols), len(g_cols))
        self.assertEqual(
            s_cols,
            [
                "Cohort",
                "Scan 1 (Day 6)",
                "Scan 2 (Day 8)",
                "Scan 3 (Day 9)",
                "Overall (Day 6 → Day 9)",
            ],
        )
        self.assertEqual(
            g_cols,
            [
                "Cohort",
                "Scan 1 (Day 6)",
                "Scan 1 → 2 (Day 6→8)",
                "Scan 2 → 3 (Day 8→9)",
                "Overall (Day 6 → Day 9)",
            ],
        )
        # Cohort count + actual measured sizes listed in top table, plus Total row at bottom
        self.assertEqual(s_rows[0]["Scan 1 (Day 6)"], "n=4: 14, 13, 12.5, 12 mm")
        self.assertEqual(s_rows[-1]["Cohort"], "Total Measured Follicles")
        self.assertEqual(s_rows[-1]["Scan 3 (Day 9)"], "n=19 (10–20 mm)")
        # Scan 1 column in growth table is blank placeholder ("—"), Scan 1->2 sits at col index 2 (aligned with Scan 2)
        self.assertEqual(g_rows[0]["Scan 1 (Day 6)"], "—")
        self.assertIn("mm/d", g_rows[0]["Scan 1 → 2 (Day 6→8)"])
        self.assertEqual(extract_estimated_scan_logs(c1), [])

    def test_vintageintrovert_estimated_distribution_and_logged_text(self) -> None:
        vint = json.loads(
            (ROOT / "data" / "extracted" / "reddit_vintageintrovert_c1.json").read_text(
                encoding="utf-8"
            )
        )
        s_cols, s_rows, g_cols, g_rows = compute_cohort_sizes_and_growth_tables(
            vint, mode="tertile", include_overall=True
        )
        # All 3 post-baseline scans (SD5 n=5, SD9 n=19, SD11 n=27) are marked [Est.]
        self.assertEqual(
            s_cols,
            [
                "Cohort",
                "Scan 1 (Day 5) [Est.]",
                "Scan 2 (Day 9) [Est.]",
                "Scan 3 (Day 11) [Est.]",
                "Overall (Day 5 → Day 11)",
            ],
        )
        # Total measured follicles row captures 5 -> 19 -> 27 (exact total from August 19 Final Scan)
        self.assertEqual(s_rows[-1]["Scan 1 (Day 5) [Est.]"], "[Est.] n=5 (10–11 mm)")
        self.assertEqual(s_rows[-1]["Scan 2 (Day 9) [Est.]"], "[Est.] n=19 (10.1–19.1 mm)")
        self.assertEqual(s_rows[-1]["Scan 3 (Day 11) [Est.]"], "[Est.] n=27 (8.7–24.4 mm)")
        self.assertEqual(g_rows[-1]["Scan 2 → 3 (Day 9→11) [Est.]"], "[Est.] n: 19 → 27 (+8)")
        # Cohort cells explicitly carry [Est.] and cohort count n=9 on the 27-follicle final scan
        self.assertTrue(s_rows[0]["Scan 3 (Day 11) [Est.]"].startswith("[Est.] n=9:"))

        est_logs = extract_estimated_scan_logs(vint)
        self.assertEqual(len(est_logs), 3)
        self.assertEqual(est_logs[2]["count"], 27)
        self.assertIn("for a total of 27 measured follicles", est_logs[2]["source_text"])

    def test_sparse_lane_forward_fill_and_dose_change_markers(self) -> None:
        skincare = json.loads(
            (ROOT / "data" / "extracted" / "reddit_Skincarehelp1313_c1.json").read_text(
                encoding="utf-8"
            )
        )
        lanes = expand_daily_medication_lanes(skincare)
        # Menopur started Day 1 and should carry cleanly across Days 1..6 without holes on Day 4 or Day 6
        menopur_days = [e["stim_day"] for e in lanes if e["category"] == "menopur"]
        self.assertEqual(menopur_days, [1, 2, 3, 4, 5, 6])

        # Gonal-F steps up on Day 4 (75 -> 150) and Day 6 (150 -> 300)
        rfsh_by_day = {e["stim_day"]: e for e in lanes if e["category"] == "rfsh"}
        self.assertEqual(rfsh_by_day[1]["change_type"], "start")
        self.assertEqual(rfsh_by_day[4]["change_type"], "step_up")
        self.assertEqual(rfsh_by_day[4]["prev_dose"], 75.0)
        self.assertEqual(rfsh_by_day[4]["dose"], 150.0)
        self.assertEqual(rfsh_by_day[6]["change_type"], "step_up")
        self.assertEqual(rfsh_by_day[6]["prev_dose"], 150.0)
        self.assertEqual(rfsh_by_day[6]["dose"], 300.0)

        # Dual trigger with heterogeneous units (units + IU) should not sum numeric doses
        queso = json.loads(
            (ROOT / "data" / "extracted" / "reddit_justaquesodilla_c1.json").read_text(
                encoding="utf-8"
            )
        )
        q_trig = [e for e in expand_daily_medication_lanes(queso) if e["category"] == "trigger"]
        self.assertEqual(len(q_trig), 1)
        self.assertIsNone(q_trig[0]["dose"])
        self.assertIn("80 units", q_trig[0]["drug"])
        self.assertIn("2500 IU", q_trig[0]["drug"])

    def test_step_up_and_step_down_classification(self) -> None:
        step_up_rec = json.loads(
            (ROOT / "data" / "extracted" / "reddit_ThatTechnician2502_c1.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(classify_dosing_pattern(step_up_rec), "step_up")

        step_down_rec = {
            "protocol": {"total_stim_days": 9},
            "daily_monitoring": [
                {"stim_day": 1, "medications": [{"drug": "Gonal-F", "dose": 300}]},
                {"stim_day": 6, "medications": [{"drug": "Gonal-F", "dose": 150}]},
            ],
        }
        self.assertEqual(classify_dosing_pattern(step_down_rec), "step_down")

    def test_splitting_and_comparison_summary(self) -> None:
        t = split_into_tertiles([20.0, 18.0, 17.0, 15.0, 14.0, 11.0])
        self.assertEqual(t["lead"], [20.0, 18.0])
        self.assertEqual(t["intermediate"], [17.0, 15.0])
        self.assertEqual(t["trailing"], [14.0, 11.0])

        fr = split_into_fixed_ranks([20.0, 18.0, 16.0, 14.0, 11.0], anchor_n=3)
        self.assertEqual(fr["lead"], [20.0])
        self.assertEqual(fr["intermediate"], [18.0])
        self.assertEqual(fr["trailing"], [16.0])
        self.assertEqual(fr["recruited"], [14.0, 11.0])

        sb = split_into_size_bands([20.0, 16.0, 14.5, 11.0])
        self.assertEqual(sb["lead"], [20.0, 16.0])
        self.assertEqual(sb["intermediate"], [14.5])
        self.assertEqual(sb["trailing"], [11.0])

        c1 = _make_synthetic_cycle()
        summary = summarize_cycle_for_comparison(c1)
        self.assertEqual(summary["Age"], "34")
        self.assertEqual(summary["Starting Dose (IU)"], "300 IU")
        self.assertIn("12 (80.0%)", summary["Mature MII (%)"])

    def test_app_py_compiles_cleanly(self) -> None:
        streamlit_files = [
            ROOT / "app.py",
            ROOT / "src" / "ivf_db" / "dashboard_utils.py",
            *sorted((ROOT / "app_pages").glob("*.py")),
        ]
        self.assertGreaterEqual(len(streamlit_files), 5)
        for path in streamlit_files:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path))
            self.assertIsNotNone(tree)
            self.assertNotIn(
                "use_container_width",
                source,
                f"Deprecated use_container_width found in {path.name}",
            )


if __name__ == "__main__":
    unittest.main()
