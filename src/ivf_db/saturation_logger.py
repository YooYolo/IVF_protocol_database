"""Crawl Saturation Logger: tracks Crawled Hours vs. New Entries in CSV + Excel (.xlsx with charts).

Maintains two synchronized files inside `data/`:
  * `data/crawl_saturation_log.csv`  — Flat chronological log for CLI/Pandas/Git inspection.
  * `data/crawl_saturation_log.xlsx` — Multi-sheet Excel workbook (`Crawl_Log` + `Saturation_Dashboard`)
                                       with styled KPIs, per-wave yield breakdown, and embedded
                                       OpenPyXL saturation curves (`Cumulative Hours vs. Entries` and
                                       `Marginal Discovery Velocity per Hour`).
"""

from __future__ import annotations

import csv
import json
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from openpyxl import Workbook
from openpyxl.chart import LineChart, Reference, ScatterChart, Series
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATA_DIR = ROOT / "data"
DEFAULT_CSV_PATH = DEFAULT_DATA_DIR / "crawl_saturation_log.csv"
DEFAULT_XLSX_PATH = DEFAULT_DATA_DIR / "crawl_saturation_log.xlsx"

LOG_COLUMNS: List[str] = [
    "run_id",
    "started_at_utc",
    "finished_at_utc",
    "crawl_mode",
    "wave_or_query",
    "raw_file",
    "crawl_hours",
    "crawl_minutes",
    "cumulative_crawl_hours",
    "search_hits_checked",
    "already_seen_skipped",
    "seen_overlap_pct",
    "new_raw_timelines",
    "cumulative_raw_timelines",
    "new_all4_candidates",
    "cumulative_all4_candidates",
    "new_db_entries",
    "cumulative_db_entries",
    "raw_per_hour",
    "all4_per_hour",
    "db_entries_per_hour",
    "rolling_3run_all4_per_hour",
    "rolling_3run_db_per_hour",
    "saturation_status",
]


def _parse_iso_utc(ts_str: Optional[str]) -> Optional[float]:
    if not ts_str:
        return None
    s = str(ts_str).strip()
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


def _fmt_utc(epoch_sec: float) -> str:
    return datetime.fromtimestamp(epoch_sec, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def classify_saturation_status(
    *,
    crawl_hours: float,
    new_raw_timelines: int,
    rolling_all4_per_hr: float,
    baseline_all4_per_hr: float,
    seen_overlap_pct: Optional[float] = None,
) -> str:
    """Classify marginal crawl yield relative to initial discovery velocity & duplicate hit rate."""
    if crawl_hours >= 0.03 and new_raw_timelines == 0:
        return "Saturated (0 new)"
    if seen_overlap_pct is not None and seen_overlap_pct >= 92.0 and rolling_all4_per_hr < 4.0:
        return "Saturated (>92% seen)"

    ref = max(baseline_all4_per_hr, 12.0)
    ratio = rolling_all4_per_hr / ref if ref > 0 else 1.0

    if rolling_all4_per_hr < 2.5 or ratio < 0.20:
        return "Saturated"
    if rolling_all4_per_hr < 6.0 or ratio < 0.45 or (seen_overlap_pct is not None and seen_overlap_pct >= 80.0):
        return "Approaching Saturation"
    if ratio < 0.75 or (seen_overlap_pct is not None and seen_overlap_pct >= 60.0):
        return "Slowing / Mid-Pool"
    return "Healthy Discovery"


def _map_db_entries_to_raw_files(data_dir: Path) -> Tuple[Dict[str, int], int]:
    """Attribute each external gate-passing DB cycle to the earliest raw JSON file that captured its author/URL."""
    raw_dir = data_dir / "raw"
    db_path = data_dir / "ivf_cycles.db"
    counts_by_raw: Dict[str, int] = {}
    if not db_path.exists() or not raw_dir.exists():
        return counts_by_raw, 0

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        db_rows = conn.execute(
            """
            SELECT case_id, platform, author_handle, primary_url
            FROM cases
            WHERE completeness_passed = 1
              AND LOWER(COALESCE(platform, '')) != 'self'
            """
        ).fetchall()
    finally:
        conn.close()

    total_external_db = len(db_rows)

    # Index earliest raw file per Reddit author (case-insensitive) and per blog URL
    raw_files = sorted(
        [
            p
            for p in raw_dir.glob("*.json")
            if p.name not in ("continuous_crawl_status.json", "outcome_backfill_report.json")
        ],
        key=lambda p: (
            _parse_iso_utc(_safe_read_json(p).get("fetched_at")) or p.stat().st_mtime,
            p.name,
        ),
    )

    author_to_raw: Dict[str, str] = {}
    url_to_raw: Dict[str, str] = {}

    for rf in raw_files:
        payload = _safe_read_json(rf)
        for entry in (payload.get("reddit_stitched") or payload.get("reddit_stitched_top") or []):
            auth = str(entry.get("author") or "").strip().lower()
            if auth and auth not in author_to_raw:
                author_to_raw[auth] = rf.name
        for b in (payload.get("blogs") or payload.get("blog_candidates") or []):
            u = str(b.get("url") or "").strip()
            if u and u not in url_to_raw:
                url_to_raw[u] = rf.name

    unmatched = 0
    for _, plat, auth, purl in db_rows:
        matched_file: Optional[str] = None
        if auth and str(auth).strip().lower() in author_to_raw:
            matched_file = author_to_raw[str(auth).strip().lower()]
        elif purl:
            u_clean = str(purl).strip()
            if u_clean in url_to_raw:
                matched_file = url_to_raw[u_clean]
            else:
                for ku, kfile in url_to_raw.items():
                    if ku[:45] and ku[:45] in u_clean:
                        matched_file = kfile
                        break
        if matched_file:
            counts_by_raw[matched_file] = counts_by_raw.get(matched_file, 0) + 1
        else:
            unmatched += 1

    # Attribute any early manual/forum captures without a raw cache hit to pilot_candidates.json if present
    if unmatched > 0 and raw_files:
        anchor = "pilot_candidates.json" if (raw_dir / "pilot_candidates.json").exists() else raw_files[0].name
        counts_by_raw[anchor] = counts_by_raw.get(anchor, 0) + unmatched

    return counts_by_raw, total_external_db


def _safe_read_json(path: Path) -> Dict[str, Any]:
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _recompute_derived_columns(rows: List[Dict[str, Any]], db_by_raw: Dict[str, int]) -> List[Dict[str, Any]]:
    """Recompute cumulative hours/entries, DB attributions, rolling rates, and saturation labels."""
    cum_hrs = 0.0
    cum_raw = 0
    cum_all4 = 0
    cum_db = 0

    # Baseline all-4 discovery rate over the first ~1.0 hour of crawling
    early_hrs = 0.0
    early_all4 = 0
    for r in rows:
        h = max(1e-4, float(r.get("crawl_hours") or 0.0))
        early_hrs += h
        early_all4 += int(r.get("new_all4_candidates") or 0)
        if early_hrs >= 1.0:
            break
    baseline_all4_rate = (early_all4 / early_hrs) if early_hrs > 0 else 20.0

    # Track which raw_files have already had their DB entries attributed so duplicate references don't double count
    attributed_files = set()
    recomputed: List[Dict[str, Any]] = []

    for idx, r in enumerate(rows, start=1):
        hrs = max(0.0005, float(r.get("crawl_hours") or 0.0))
        mins = hrs * 60.0
        cum_hrs += hrs

        n_raw = int(r.get("new_raw_timelines") or 0)
        n_all4 = int(r.get("new_all4_candidates") or 0)

        raw_files_field = str(r.get("raw_file") or "").strip()
        rf_names = [x.strip() for x in raw_files_field.split(";") if x.strip()]
        if rf_names:
            db_count = 0
            for rfn in rf_names:
                if rfn not in attributed_files:
                    db_count += db_by_raw.get(rfn, 0)
                    attributed_files.add(rfn)
        else:
            db_count = int(r.get("new_db_entries") or 0)

        cum_raw += n_raw
        cum_all4 += n_all4
        cum_db += db_count

        checked_val = r.get("search_hits_checked")
        skipped_val = r.get("already_seen_skipped")
        checked = int(checked_val) if checked_val not in (None, "", "None") else None
        skipped = int(skipped_val) if skipped_val not in (None, "", "None") else None
        overlap_pct = round((skipped / checked) * 100.0, 1) if (checked and checked > 0 and skipped is not None) else None

        raw_hr = n_raw / hrs
        all4_hr = n_all4 / hrs
        db_hr = db_count / hrs

        window = recomputed[-2:] + [{
            "crawl_hours": hrs,
            "new_all4_candidates": n_all4,
            "new_db_entries": db_count,
        }]
        w_hrs = sum(float(x["crawl_hours"]) for x in window)
        roll_all4_hr = sum(int(x["new_all4_candidates"]) for x in window) / max(1e-4, w_hrs)
        roll_db_hr = sum(int(x["new_db_entries"]) for x in window) / max(1e-4, w_hrs)

        status = classify_saturation_status(
            crawl_hours=hrs,
            new_raw_timelines=n_raw,
            rolling_all4_per_hr=roll_all4_hr,
            baseline_all4_per_hr=baseline_all4_rate,
            seen_overlap_pct=overlap_pct,
        )

        recomputed.append({
            "run_id": idx,
            "started_at_utc": str(r.get("started_at_utc") or ""),
            "finished_at_utc": str(r.get("finished_at_utc") or ""),
            "crawl_mode": str(r.get("crawl_mode") or "crawl"),
            "wave_or_query": str(r.get("wave_or_query") or "-"),
            "raw_file": raw_files_field,
            "crawl_hours": round(hrs, 4),
            "crawl_minutes": round(mins, 2),
            "cumulative_crawl_hours": round(cum_hrs, 4),
            "search_hits_checked": checked if checked is not None else "",
            "already_seen_skipped": skipped if skipped is not None else "",
            "seen_overlap_pct": overlap_pct if overlap_pct is not None else "",
            "new_raw_timelines": n_raw,
            "cumulative_raw_timelines": cum_raw,
            "new_all4_candidates": n_all4,
            "cumulative_all4_candidates": cum_all4,
            "new_db_entries": db_count,
            "cumulative_db_entries": cum_db,
            "raw_per_hour": round(raw_hr, 2),
            "all4_per_hour": round(all4_hr, 2),
            "db_entries_per_hour": round(db_hr, 2),
            "rolling_3run_all4_per_hour": round(roll_all4_hr, 2),
            "rolling_3run_db_per_hour": round(roll_db_hr, 2),
            "saturation_status": status,
        })

    return recomputed


def bootstrap_historical_runs_from_raw(data_dir: Path = DEFAULT_DATA_DIR) -> List[Dict[str, Any]]:
    """Reconstruct chronological crawl log rows from existing `data/raw/*.json` checkpoints."""
    raw_dir = data_dir / "raw"
    if not raw_dir.exists():
        return []

    status_meta = _safe_read_json(raw_dir / "continuous_crawl_status.json")
    cont_start_epoch = _parse_iso_utc(status_meta.get("started_at"))

    candidates = [
        p
        for p in raw_dir.glob("*.json")
        if p.name not in ("continuous_crawl_status.json", "outcome_backfill_report.json")
    ]

    parsed_files: List[Tuple[float, Path, Dict[str, Any]]] = []
    for p in candidates:
        d = _safe_read_json(p)
        ts = _parse_iso_utc(d.get("fetched_at")) or p.stat().st_mtime
        parsed_files.append((ts, p, d))
    parsed_files.sort(key=lambda x: (x[0], x[1].name))

    seen_authors: set = set()
    seen_urls: set = set()
    rows: List[Dict[str, Any]] = []
    prev_cont_ts: Optional[float] = cont_start_epoch

    for fin_ts, p, d in parsed_files:
        r_list = d.get("reddit_stitched") or d.get("reddit_stitched_top") or []
        b_list = d.get("blogs") or d.get("blog_candidates") or []

        new_r = 0
        new_all4 = 0
        dup_in_file = 0
        for entry in r_list:
            auth = str(entry.get("author") or "").strip()
            if not auth:
                continue
            if auth.lower() in seen_authors:
                dup_in_file += 1
                continue
            seen_authors.add(auth.lower())
            new_r += 1
            pm = entry.get("post_stitch") or entry.get("post_stitch_metrics") or {}
            if pm.get("all_four_axes"):
                new_all4 += 1

        new_b = 0
        for b in b_list:
            u = str(b.get("url") or "").strip()
            if not u:
                continue
            if u in seen_urls:
                dup_in_file += 1
                continue
            seen_urls.add(u)
            new_b += 1
            if (b.get("metrics") or {}).get("all_four_axes"):
                new_all4 += 1

        new_total = new_r + new_b

        if p.name.startswith("continuous_"):
            mode = "continuous_wave"
            wave_lbl = str(d.get("preset") or p.stem.replace("continuous_", "").replace("_candidates", ""))
            if prev_cont_ts is not None and 15.0 <= (fin_ts - prev_cont_ts) <= 3600.0:
                dur_sec = fin_ts - prev_cont_ts
                start_ts = prev_cont_ts
            else:
                dur_sec = max(60.0, new_total * 24.0)
                start_ts = fin_ts - dur_sec
            prev_cont_ts = fin_ts
        else:
            mode = "pilot" if "pilot" in p.name else "preset"
            wave_lbl = str(d.get("preset") or p.stem.replace("_candidates", ""))
            # Estimate active crawl time from stitched items & API sleep (~24s per author + seed search overhead)
            dur_sec = max(90.0, new_total * 24.0 + 90.0)
            start_ts = fin_ts - dur_sec

        rows.append({
            "started_at_utc": _fmt_utc(start_ts),
            "finished_at_utc": _fmt_utc(fin_ts),
            "crawl_mode": mode,
            "wave_or_query": wave_lbl,
            "raw_file": p.name,
            "crawl_hours": round(dur_sec / 3600.0, 4),
            "search_hits_checked": d.get("reddit_seed_total") or "",
            "already_seen_skipped": dup_in_file if dup_in_file > 0 else "",
            "new_raw_timelines": new_total,
            "new_all4_candidates": new_all4,
            "new_db_entries": 0,
        })

    db_by_raw, _ = _map_db_entries_to_raw_files(data_dir)
    return _recompute_derived_columns(rows, db_by_raw)


def load_existing_log_rows(csv_path: Path = DEFAULT_CSV_PATH) -> List[Dict[str, Any]]:
    if not csv_path.exists():
        return []
    with open(csv_path, "r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        return list(reader)


def _write_csv(rows: Sequence[Dict[str, Any]], csv_path: Path) -> None:
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with open(csv_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=LOG_COLUMNS)
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r.get(k, "") for k in LOG_COLUMNS})


def _extract_wave_topic(wave_or_query: str) -> str:
    m = re.match(r"^p\d+_w(\d{2}_.+)$", wave_or_query)
    if m:
        return f"w{m.group(1)}"
    return wave_or_query


def _write_excel_workbook(rows: Sequence[Dict[str, Any]], xlsx_path: Path) -> None:
    xlsx_path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()

    # ------------------------------------------------------------------
    # Sheet 1: Crawl_Log (chronological run-by-run spreadsheet)
    # ------------------------------------------------------------------
    ws_log = wb.active
    ws_log.title = "Crawl_Log"
    ws_log.views.sheetView[0].showGridLines = True

    header_fill = PatternFill("solid", fgColor="1E3A8A")
    header_font = Font(bold=True, color="FFFFFF", size=10)
    thin_border = Border(
        bottom=Side(style="thin", color="E2E8F0"),
        right=Side(style="thin", color="F1F5F9"),
    )

    status_fills = {
        "Healthy Discovery": PatternFill("solid", fgColor="DCFCE7"),
        "Slowing / Mid-Pool": PatternFill("solid", fgColor="FEF9C3"),
        "Approaching Saturation": PatternFill("solid", fgColor="FFEDD5"),
        "Saturated": PatternFill("solid", fgColor="FEE2E2"),
    }

    pretty_headers = [
        "Run #",
        "Started (UTC)",
        "Finished (UTC)",
        "Mode",
        "Wave / Search Query",
        "Raw Checkpoint File",
        "Crawl Hours",
        "Crawl Minutes",
        "Cumulative Hours",
        "Seeds Checked",
        "Already-Seen Skipped",
        "Seen Overlap (%)",
        "New Raw Timelines",
        "Cumulative Raw Timelines",
        "New All-4 Candidates",
        "Cumulative All-4 Candidates",
        "New DB Entries",
        "Cumulative DB Entries",
        "Raw / Hour",
        "All-4 / Hour",
        "DB Entries / Hour",
        "Rolling 3-Run All-4 / Hr",
        "Rolling 3-Run DB / Hr",
        "Saturation Status",
    ]
    ws_log.append(pretty_headers)
    for col_idx in range(1, len(pretty_headers) + 1):
        cell = ws_log.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    ws_log.row_dimensions[1].height = 28
    ws_log.freeze_panes = "A2"

    float_2_cols = {8, 12, 19, 20, 21, 22, 23}
    float_4_cols = {7, 9}

    for r_idx, r in enumerate(rows, start=2):
        vals = [r.get(k, "") for k in LOG_COLUMNS]
        ws_log.append(vals)
        for c_idx in range(1, len(LOG_COLUMNS) + 1):
            c = ws_log.cell(row=r_idx, column=c_idx)
            c.border = thin_border
            if c_idx in float_4_cols and isinstance(c.value, (int, float)):
                c.number_format = "0.000"
            elif c_idx in float_2_cols and isinstance(c.value, (int, float)):
                c.number_format = "0.00"
            if c_idx == 24:
                st_val = str(c.value or "")
                for key_st, pfill in status_fills.items():
                    if st_val.startswith(key_st):
                        c.fill = pfill
                        break

    col_widths = [7, 21, 21, 16, 36, 42, 12, 13, 16, 13, 16, 15, 16, 20, 18, 22, 14, 19, 12, 12, 15, 19, 18, 22]
    for idx, w in enumerate(col_widths, start=1):
        ws_log.column_dimensions[get_column_letter(idx)].width = w

    # ------------------------------------------------------------------
    # Sheet 2: Saturation_Dashboard (KPIs, Per-Wave Yield, & Charts)
    # ------------------------------------------------------------------
    ws_dash = wb.create_sheet(title="Saturation_Dashboard")
    ws_dash["A1"] = "IVF Web Crawler — Crawled Hours vs. New Entries & Saturation Dashboard"
    ws_dash["A1"].font = Font(bold=True, size=14, color="1E3A8A")

    summary = compute_saturation_kpis(rows)
    kpi_rows = [
        ("Metric", "Value", "Interpretation"),
        ("Total Logged Crawl Runs / Waves", summary["total_runs"], "Chronological sessions & wave checkpoints"),
        ("Total Crawled Hours", round(summary["total_hours"], 2), "Cumulative active crawl wall-clock hours"),
        ("Total Unique Raw Stitched Timelines", summary["total_raw"], "Cached Reddit author timelines + forum/blog journals"),
        ("Total All-4-Axes Candidates", summary["total_all4"], "Regex pre-screened longitudinal complete logs"),
        ("Total External DB Entries (ivf_cycles.db)", summary["total_db"], "LLM-extracted & completeness-gate passing cycles"),
        ("Overall Avg All-4 Candidates / Hour", round(summary["overall_all4_per_hr"], 2), "Lifetime average discovery velocity"),
        ("Early First-Hour All-4 / Hour", round(summary["early_all4_per_hr"], 2), "Initial untapped pool discovery rate"),
        ("Recent Last-Hour All-4 / Hour", round(summary["recent_all4_per_hr"], 2), "Current marginal discovery rate"),
        ("Marginal Yield Retention (%)", round(summary["retention_pct"], 1), "Recent rate ÷ Initial rate (<25% indicates saturation)"),
        ("Current Saturation Diagnosis", summary["overall_verdict"], "Overall recommendation on continuing vs. changing queries"),
    ]

    for offset, kr in enumerate(kpi_rows, start=3):
        for c_i, val in enumerate(kr, start=1):
            cell = ws_dash.cell(row=offset, column=c_i, value=val)
            if offset == 3:
                cell.fill = header_fill
                cell.font = header_font
            else:
                cell.border = thin_border
                if c_i == 1:
                    cell.font = Font(bold=True)

    # Per-Wave Topic Yield Table starting at row 16
    ws_dash["A16"] = "Per-Wave / Topic Yield & Saturation Breakdown"
    ws_dash["A16"].font = Font(bold=True, size=12, color="1E3A8A")
    wave_headers = ["Wave / Topic", "Passes Run", "Hours Spent", "Raw Timelines", "All-4 Candidates", "DB Entries", "All-4 / Hour", "Latest Pass Raw Count"]
    for c_i, wh in enumerate(wave_headers, start=1):
        cell = ws_dash.cell(row=17, column=c_i, value=wh)
        cell.fill = header_fill
        cell.font = header_font

    topic_stats: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        topic = _extract_wave_topic(str(r["wave_or_query"]))
        bucket = topic_stats.setdefault(
            topic,
            {"passes": 0, "hrs": 0.0, "raw": 0, "all4": 0, "db": 0, "latest_raw": 0},
        )
        bucket["passes"] += 1
        bucket["hrs"] += float(r["crawl_hours"])
        bucket["raw"] += int(r["new_raw_timelines"])
        bucket["all4"] += int(r["new_all4_candidates"])
        bucket["db"] += int(r["new_db_entries"])
        bucket["latest_raw"] = int(r["new_raw_timelines"])

    sorted_topics = sorted(topic_stats.items(), key=lambda kv: kv[1]["all4"] / max(1e-4, kv[1]["hrs"]), reverse=True)
    for idx_t, (t_name, st) in enumerate(sorted_topics, start=18):
        vals = [
            t_name,
            st["passes"],
            round(st["hrs"], 3),
            st["raw"],
            st["all4"],
            st["db"],
            round(st["all4"] / max(1e-4, st["hrs"]), 2),
            st["latest_raw"],
        ]
        for c_i, v in enumerate(vals, start=1):
            c = ws_dash.cell(row=idx_t, column=c_i, value=v)
            c.border = thin_border

    dash_widths = [44, 16, 46, 16, 18, 14, 15, 22]
    for idx, w in enumerate(dash_widths, start=1):
        ws_dash.column_dimensions[get_column_letter(idx)].width = w

    # Embed Native Excel Charts when >= 2 rows exist
    n_rows = len(rows)
    if n_rows >= 2:
        max_r = n_rows + 1
        # Chart 1: Cumulative Crawled Hours (col 9) vs Cumulative Entries (cols 14, 16, 18)
        chart_cum = ScatterChart()
        chart_cum.title = "Cumulative Crawled Hours vs. Cumulative Entries (Saturation Curve)"
        chart_cum.style = 13
        chart_cum.x_axis.title = "Cumulative Crawled Hours"
        chart_cum.y_axis.title = "Cumulative Entries Discovered"
        chart_cum.width = 18
        chart_cum.height = 11

        x_ref = Reference(ws_log, min_col=9, min_row=2, max_row=max_r)
        for col_y, title_y, hex_c in [
            (14, "Cumulative Raw Timelines", "2563EB"),
            (18, "Cumulative Gate-Passing DB Entries", "059669"),
            (16, "Cumulative All-4 Candidates", "D97706"),
        ]:
            y_ref = Reference(ws_log, min_col=col_y, min_row=2, max_row=max_r)
            ser = Series(y_ref, x_ref, title=title_y)
            ser.graphicalProperties.line.solidFill = hex_c
            ser.graphicalProperties.line.width = 25000
            chart_cum.series.append(ser)
        ws_dash.add_chart(chart_cum, "E3")

        # Chart 2: Marginal Discovery Velocity per Hour across Runs (cols 22 & 23)
        chart_vel = LineChart()
        chart_vel.title = "Marginal Discovery Velocity (Rolling 3-Run Entries / Hour)"
        chart_vel.style = 12
        chart_vel.x_axis.title = "Crawl Run #"
        chart_vel.y_axis.title = "New Entries per Crawl Hour"
        chart_vel.width = 18
        chart_vel.height = 11

        data_vel = Reference(ws_log, min_col=22, max_col=23, min_row=1, max_row=max_r)
        cats_vel = Reference(ws_log, min_col=1, min_row=2, max_row=max_r)
        chart_vel.add_data(data_vel, titles_from_data=True)
        chart_vel.set_categories(cats_vel)
        ws_dash.add_chart(chart_vel, "E25")

    wb.save(xlsx_path)


def compute_saturation_kpis(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    if not rows:
        return {
            "total_runs": 0,
            "total_hours": 0.0,
            "total_raw": 0,
            "total_all4": 0,
            "total_db": 0,
            "overall_all4_per_hr": 0.0,
            "early_all4_per_hr": 0.0,
            "recent_all4_per_hr": 0.0,
            "retention_pct": 100.0,
            "overall_verdict": "No runs logged yet",
        }

    total_hours = sum(float(r["crawl_hours"]) for r in rows)
    total_raw = sum(int(r["new_raw_timelines"]) for r in rows)
    total_all4 = sum(int(r["new_all4_candidates"]) for r in rows)
    total_db = sum(int(r["new_db_entries"]) for r in rows)

    early_h, early_a = 0.0, 0
    for r in rows:
        early_h += float(r["crawl_hours"])
        early_a += int(r["new_all4_candidates"])
        if early_h >= 1.0:
            break
    early_rate = early_a / max(1e-4, early_h)

    recent_h, recent_a = 0.0, 0
    for r in reversed(rows):
        recent_h += float(r["crawl_hours"])
        recent_a += int(r["new_all4_candidates"])
        if recent_h >= 0.75:
            break
    recent_rate = recent_a / max(1e-4, recent_h)

    retention = (recent_rate / early_rate * 100.0) if early_rate > 0 else 100.0
    if retention < 22.0 or recent_rate < 2.5:
        verdict = "Saturated on current queries — add fresh keywords/subforums or wait for new posts"
    elif retention < 50.0 or recent_rate < 6.0:
        verdict = "Approaching saturation — diminishing returns visible; prioritize high-yield waves"
    elif retention < 80.0:
        verdict = "Moderate yield — pool slowing slightly but still productive"
    else:
        verdict = "Healthy discovery — linear growth, far from saturated"

    return {
        "total_runs": len(rows),
        "total_hours": total_hours,
        "total_raw": total_raw,
        "total_all4": total_all4,
        "total_db": total_db,
        "overall_all4_per_hr": total_all4 / max(1e-4, total_hours),
        "early_all4_per_hr": early_rate,
        "recent_all4_per_hr": recent_rate,
        "retention_pct": retention,
        "overall_verdict": verdict,
    }


def ensure_saturation_spreadsheet_initialized(
    data_dir: Path = DEFAULT_DATA_DIR,
) -> Tuple[Path, Path, List[Dict[str, Any]]]:
    """Ensure `crawl_saturation_log.csv` & `.xlsx` exist (backfilling historical raw checkpoints on first run)
    and refresh DB cycle attributions so extracted counts stay current."""
    csv_path = data_dir / "crawl_saturation_log.csv"
    xlsx_path = data_dir / "crawl_saturation_log.xlsx"

    existing = load_existing_log_rows(csv_path)
    if not existing:
        rows = bootstrap_historical_runs_from_raw(data_dir=data_dir)
    else:
        db_by_raw, _ = _map_db_entries_to_raw_files(data_dir)
        rows = _recompute_derived_columns(existing, db_by_raw)

    _write_csv(rows, csv_path)
    _write_excel_workbook(rows, xlsx_path)
    return csv_path, xlsx_path, rows


def log_crawl_run_to_spreadsheet(
    *,
    started_ts: float,
    finished_ts: Optional[float] = None,
    crawl_mode: str,
    wave_or_query: str,
    raw_files: Optional[Sequence[Path]] = None,
    new_raw_timelines: int = 0,
    new_all4_candidates: int = 0,
    new_db_entries: int = 0,
    search_hits_checked: Optional[int] = None,
    already_seen_skipped: Optional[int] = None,
    data_dir: Path = DEFAULT_DATA_DIR,
) -> Dict[str, Any]:
    """Append a completed crawl session/wave to `crawl_saturation_log.csv` + `.xlsx` and return the logged row."""
    fin_ts = finished_ts if finished_ts is not None else time.time()
    dur_hrs = max(0.0005, (fin_ts - started_ts) / 3600.0)

    csv_path = data_dir / "crawl_saturation_log.csv"
    xlsx_path = data_dir / "crawl_saturation_log.xlsx"

    rows = load_existing_log_rows(csv_path)
    if not rows:
        rows = bootstrap_historical_runs_from_raw(data_dir=data_dir)

    rf_str = ";".join(p.name for p in (raw_files or []))
    rows.append({
        "started_at_utc": _fmt_utc(started_ts),
        "finished_at_utc": _fmt_utc(fin_ts),
        "crawl_mode": crawl_mode,
        "wave_or_query": wave_or_query,
        "raw_file": rf_str,
        "crawl_hours": round(dur_hrs, 4),
        "search_hits_checked": search_hits_checked if search_hits_checked is not None else "",
        "already_seen_skipped": already_seen_skipped if already_seen_skipped is not None else "",
        "new_raw_timelines": int(new_raw_timelines),
        "new_all4_candidates": int(new_all4_candidates),
        "new_db_entries": int(new_db_entries),
    })

    db_by_raw, _ = _map_db_entries_to_raw_files(data_dir)
    updated = _recompute_derived_columns(rows, db_by_raw)
    _write_csv(updated, csv_path)
    _write_excel_workbook(updated, xlsx_path)
    return updated[-1]
