"""Unit tests for the interactive terminal crawler & CLI (`crawl_cli.py`)."""

import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

import crawl_cli  # noqa: E402
from ivf_db.saturation_logger import (  # noqa: E402
    ensure_saturation_spreadsheet_initialized,
    log_crawl_run_to_spreadsheet,
)


class TestCrawlCLI(unittest.TestCase):
    def test_parse_duration_to_seconds(self):
        self.assertEqual(crawl_cli.parse_duration_to_seconds("90s"), 90)
        self.assertEqual(crawl_cli.parse_duration_to_seconds("15m"), 900)
        self.assertEqual(crawl_cli.parse_duration_to_seconds("1.5h"), 5400)
        self.assertEqual(crawl_cli.parse_duration_to_seconds("1h 30m"), 5400)
        self.assertEqual(crawl_cli.parse_duration_to_seconds("20"), 1200)
        with self.assertRaises(ValueError):
            crawl_cli.parse_duration_to_seconds("")
        with self.assertRaises(ValueError):
            crawl_cli.parse_duration_to_seconds("abc")
        with self.assertRaises(ValueError):
            crawl_cli.parse_duration_to_seconds("0m")

    def test_select_waves(self):
        all_waves = crawl_cli.select_waves("all")
        self.assertEqual(len(all_waves), len(crawl_cli.WAVES))

        by_idx = crawl_cli.select_waves("2,3")
        self.assertEqual([i for i, _ in by_idx], [2, 3])

        by_kw = crawl_cli.select_waves("dor")
        self.assertTrue(any("dor" in w["name"] for _, w in by_kw))

        with self.assertRaises(ValueError):
            crawl_cli.select_waves("nonexistent_wave_xyz")

    def test_parse_single_target(self):
        p1 = crawl_cli.parse_single_target(
            "https://www.reddit.com/r/IVF/comments/1vux8ua/first_time_embyro_freezing_journey/"
        )
        self.assertEqual(p1["kind"], "reddit_post")
        self.assertEqual(p1["subreddit"], "IVF")
        self.assertEqual(p1["post_id"], "1vux8ua")

        p2 = crawl_cli.parse_single_target("u/vintageintrovert")
        self.assertEqual(p2["kind"], "reddit_user")
        self.assertEqual(p2["author"], "vintageintrovert")

        p3 = crawl_cli.parse_single_target("https://www.reddit.com/user/Lady-Anne5/")
        self.assertEqual(p3["kind"], "reddit_user")
        self.assertEqual(p3["author"], "Lady-Anne5")

        p4 = crawl_cli.parse_single_target("https://community.babycenter.com/post/a12345/ivf-journal")
        self.assertEqual(p4["kind"], "web_url")

    def test_status_and_extract_dry_run_subcommands(self):
        snap = crawl_cli.gather_system_snapshot(min_score=20)
        self.assertTrue(snap["db"]["exists"])
        self.assertGreaterEqual(snap["db"]["total_cases"], 120)

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc_status = crawl_cli.main(["status"])
            rc_dry = crawl_cli.main(["extract", "--dry-run", "--limit", "5"])
            rc_sat = crawl_cli.main(["saturation", "--tail", "5"])
        self.assertEqual(rc_status, 0)
        self.assertEqual(rc_dry, 0)
        self.assertEqual(rc_sat, 0)

    def test_saturation_excel_workbook_and_incremental_logging(self):
        # 1. Verify production spreadsheet has both sheets + 2 embedded charts
        csv_p, xlsx_p, rows = ensure_saturation_spreadsheet_initialized()
        self.assertTrue(csv_p.exists())
        self.assertTrue(xlsx_p.exists())
        self.assertGreaterEqual(len(rows), 30)

        wb = load_workbook(xlsx_p)
        self.assertEqual(wb.sheetnames, ["Crawl_Log", "Saturation_Dashboard"])
        self.assertEqual(len(wb["Saturation_Dashboard"]._charts), 2)

        # 2. Verify incremental run logging & saturation detection in an isolated temp dir
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            (tdir / "raw").mkdir()
            r1 = log_crawl_run_to_spreadsheet(
                started_ts=1000.0,
                finished_ts=2800.0,  # 0.5 hr
                crawl_mode="timed_wave",
                wave_or_query="p1_w01_general",
                new_raw_timelines=20,
                new_all4_candidates=12,
                search_hits_checked=50,
                already_seen_skipped=5,
                data_dir=tdir,
            )
            self.assertAlmostEqual(r1["crawl_hours"], 0.5, places=3)
            self.assertEqual(r1["seen_overlap_pct"], 10.0)
            self.assertEqual(r1["saturation_status"], "Healthy Discovery")

            r2 = log_crawl_run_to_spreadsheet(
                started_ts=2800.0,
                finished_ts=4600.0,  # +0.5 hr -> 1.0 cumulative hr, 0 new timelines
                crawl_mode="timed_wave",
                wave_or_query="p2_w08_pgta",
                new_raw_timelines=0,
                new_all4_candidates=0,
                search_hits_checked=60,
                already_seen_skipped=60,
                data_dir=tdir,
            )
            self.assertAlmostEqual(r2["cumulative_crawl_hours"], 1.0, places=3)
            self.assertEqual(r2["seen_overlap_pct"], 100.0)
            self.assertTrue(r2["saturation_status"].startswith("Saturated"))
            self.assertTrue((tdir / "crawl_saturation_log.xlsx").exists())
            self.assertTrue((tdir / "crawl_saturation_log.csv").exists())


if __name__ == "__main__":
    unittest.main()
