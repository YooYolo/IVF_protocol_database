"""Streamlit UI tests via `st.testing.v1.AppTest` for all 3 dashboard pages."""

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

try:
    from streamlit.testing.v1 import AppTest

    HAS_STREAMLIT = True
except ImportError:
    HAS_STREAMLIT = False


@unittest.skipUnless(HAS_STREAMLIT, "Streamlit is installed in Conda env IVF_protocol_database")
class TestStreamlitDashboardUI(unittest.TestCase):
    def test_overview_page_and_filters(self) -> None:
        at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=15).run()
        self.assertFalse(at.exception, f"Unexpected exception on overview: {at.exception}")
        self.assertGreaterEqual(len(at.dataframe), 1)

        df_shown = at.dataframe[0].value
        expected_cols = {
            "Case",
            "Age",
            "AMH",
            "AFC",
            "Priming",
            "Start IU",
            "Dosing type",
            "Stim days",
            "Trigger",
            "Peak E2",
            "ER → MII (%)",
            "Blasts",
            "Euploids",
            "Scans",
            "Live births",
            "Reason for IVF",
            "Platform",
            "Post link",
        }
        self.assertTrue(expected_cols.issubset(set(df_shown.columns)))
        total_rows = len(df_shown)
        self.assertGreaterEqual(total_rows, 9)
        # Personal cycle must not be shown in default public mode
        self.assertFalse(any(str(v).lower() == "self" for v in df_shown["Platform"]))

        # Reset filters button runs cleanly and preserves full cohort
        at.button(key="btn_reset_filters").click().run()
        self.assertFalse(at.exception)
        self.assertEqual(len(at.dataframe[0].value), total_rows)

    def test_cycle_detail_page_and_cohort_modes(self) -> None:
        at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=15).run()
        at.switch_page("app_pages/cycle_detail.py").run()
        self.assertFalse(at.exception, f"Unexpected exception on cycle_detail: {at.exception}")

        # Verify synchronized 3-panel Plotly chart + stacked sizes & growth dataframes rendered
        plotly_charts = at.get("plotly_chart")
        self.assertEqual(len(plotly_charts), 1)
        self.assertGreaterEqual(len(at.dataframe), 2)

        sizes_df = at.dataframe[0].value
        growth_df = at.dataframe[1].value
        self.assertEqual(len(sizes_df.columns), len(growth_df.columns))
        self.assertIn("Cohort", sizes_df.columns)
        self.assertTrue(any("Lead Cohort" in str(v) for v in sizes_df["Cohort"]))
        # Scan 1 -> 2 growth column aligns with Scan 2 column index (index 2)
        self.assertIn("Scan 2", sizes_df.columns[2])
        self.assertIn("Scan 1 → 2", growth_df.columns[2])
        self.assertTrue(all(str(v) == "—" for v in growth_df.iloc[:, 1]))

        # Switch cohort mode from Dynamic tertiles -> Fixed-rank -> Size bands
        at.selectbox(key="detail_cohort_mode").select("fixed_rank").run()
        self.assertFalse(at.exception)
        fixed_df = at.dataframe[0].value
        self.assertTrue(any("Ranks #" in str(v) for v in fixed_df["Cohort"]))
        self.assertEqual(len(at.dataframe[0].value.columns), len(at.dataframe[1].value.columns))

        at.selectbox(key="detail_cohort_mode").select("size_band").run()
        self.assertFalse(at.exception)
        self.assertEqual(len(at.dataframe[0].value.columns), len(at.dataframe[1].value.columns))

        # Select `reddit_vintageintrovert_c1` and verify estimated size distribution + logged actual text notice
        at.selectbox(key="detail_case_picker").select("reddit_vintageintrovert_c1").run()
        self.assertFalse(at.exception)
        v_sizes = at.dataframe[0].value
        self.assertEqual(v_sizes.iloc[-1]["Cohort"], "Total Measured Follicles")
        self.assertIn("n=27", str(v_sizes.iloc[-1]["Scan 3 (Day 11) [Est.]"]))
        self.assertGreaterEqual(len(at.warning), 1)
        self.assertIn("for a total of 27 measured follicles", at.warning[0].value)

    def test_cycle_detail_per_plot_right_legends_and_unified_symbols(self) -> None:
        import sys as _sys

        _sys.path.insert(0, str(ROOT / "src"))
        _sys.path.insert(0, str(ROOT / "tests"))
        from ivf_db.dashboard_utils import build_longitudinal_figure
        from test_analytics import _make_synthetic_cycle

        c1 = _make_synthetic_cycle()
        fig = build_longitudinal_figure(c1, cohort_mode="tertile", show_lh_curve=True)
        layout_json = fig.to_plotly_json()["layout"]

        # 1. Three separate vertical legends placed to the right of each subplot
        for leg_key in ("legend", "legend2", "legend3"):
            self.assertIn(leg_key, layout_json)
            self.assertEqual(layout_json[leg_key]["orientation"], "v")
            self.assertGreater(layout_json[leg_key]["x"], 1.0)

        # 2. Left and right ovaries are combined (never separated), and shapes are strictly circle or triangle-up
        trace_names = [t.name for t in fig.data if t.showlegend is not False]
        for name in trace_names:
            self.assertNotIn("Right ovary", name)
            self.assertNotIn("Left ovary", name)
        self.assertIn("Follicles (mm)", trace_names)

        legends_used = {getattr(t, "legend", "legend") for t in fig.data if t.showlegend is not False}
        self.assertEqual(legends_used, {"legend", "legend2", "legend3"})

        for t in fig.data:
            if t.showlegend is False:
                continue
            sym = getattr(t.marker, "symbol", None) if t.marker else None
            if sym is not None:
                self.assertIn(sym, ("circle", "triangle-up"))

        # 3. Intermediate uses solid line, Lead and Trailing use dashed lines
        cohort_traces = {
            t.name: t.line.dash
            for t in fig.data
            if getattr(t, "legend", None) == "legend" and t.mode == "lines"
        }
        self.assertEqual(cohort_traces["Lead (top 1/3)"], "dash")
        self.assertEqual(cohort_traces["Intermediate (mid 1/3)"], "solid")
        self.assertEqual(cohort_traces["Trailing (bottom 1/3)"], "dash")

        # 4. Swarm plot separates overlapping / near-equal follicle diameters on the same day
        fol_trace = next(t for t in fig.data if t.name == "Follicles (mm)")
        day9_pts = [
            (x, y)
            for x, y in zip(fol_trace.x, fol_trace.y)
            if abs(float(x) - 9.0) <= 0.45
        ]
        # Synthetic fixture has four 17.0 mm follicles on Day 9 -> all 4 must have distinct X coordinates
        day9_17mm_xs = [round(float(x), 4) for x, y in day9_pts if abs(float(y) - 17.0) < 1e-6]
        self.assertEqual(len(day9_17mm_xs), 4)
        self.assertEqual(len(set(day9_17mm_xs)), 4)
        # Near-neighbor sizes (15.5 mm and two 15.0 mm on Day 9) also separate horizontally in beeswarm
        day9_15_band_xs = [
            round(float(x), 4) for x, y in day9_pts if 14.6 <= float(y) <= 15.6
        ]
        self.assertEqual(len(day9_15_band_xs), 3)
        self.assertEqual(len(set(day9_15_band_xs)), 3)

    def test_compare_cycles_page(self) -> None:
        at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=15).run()
        at.switch_page("app_pages/compare_cycles.py").run()
        self.assertFalse(at.exception, f"Unexpected exception on compare_cycles: {at.exception}")

        self.assertEqual(len(at.get("plotly_chart")), 1)
        self.assertEqual(len(at.dataframe), 1)
        comp_df = at.dataframe[0].value
        self.assertIn("Parameter", comp_df.columns)


if __name__ == "__main__":
    unittest.main()
