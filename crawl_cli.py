#!/usr/bin/env python3
"""Interactive Terminal Application & CLI for IVF Longitudinal Data Crawling & Extraction.

Launch interactively (menu-driven terminal UI):
    ./crawl

Or run direct non-interactive CLI subcommands anytime:
    ./crawl status
    ./crawl run --duration 30m
    ./crawl run --duration 2h --wave dor --extract
    ./crawl custom --subreddits IVF,DOR --query "dual trigger" --max-stitch 10
    ./crawl preset --name cycle2_levers --max-stitch 15
    ./crawl fetch https://www.reddit.com/r/IVF/comments/...
    ./crawl fetch u/SomeRedditAuthor --extract
    ./crawl backfill --limit 30
    ./crawl extract --dry-run
    ./crawl extract --provider auto --min-score 20 --limit 25
    ./crawl sync-db
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from rich import box
from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.progress import BarColumn, Progress, SpinnerColumn, TextColumn, TimeElapsedColumn
from rich.prompt import Confirm, IntPrompt, Prompt
from rich.table import Table
from rich.text import Text

from continuous_crawl import (
    WAVES,
    crawl_wave_blogs,
    load_seen_authors_and_urls,
    unrestricted_rank_score,
    write_status,
)
from extract_with_llm import (
    collect_raw_candidates,
    load_manifest,
    save_manifest,
    write_cycle_file,
)
from ivf_db.extractor import (
    LLMClient,
    filter_reddit_timeline_for_prompt,
    load_dotenv_if_present,
    normalize_extracted_cycle,
    prepare_blog_for_prompt,
)
from ivf_db.pipeline import init_database, upsert_cycle_record
from ivf_db.saturation_logger import (
    compute_saturation_kpis,
    ensure_saturation_spreadsheet_initialized,
    log_crawl_run_to_spreadsheet,
)
from pilot_crawl import (
    ARCTIC_BASE,
    EXTRACTED_DIR,
    RAW_DIR,
    curl_get_json_with_retry,
    fetch_author_outcome_followups,
    fetch_multipage_forum_text,
    iso_date_to_epoch,
    load_existing_stitched_authors,
    score_granularity,
    search_arctic_shift_seeds,
    search_ddg_lite_blogs,
    stitch_author_window,
)

console = Console()


# ============================================================================
# Helpers: Duration Parsing, Wave Selection, Target Parsing & Status Inspection
# ============================================================================
def parse_duration_to_seconds(spec: str) -> int:
    """Parse flexible human duration strings ('30m', '1.5h', '90s', '2h30m', or plain minutes '45') to seconds."""
    s = str(spec or "").strip().lower()
    if not s:
        raise ValueError("Duration cannot be empty.")

    # Pure number -> interpret as minutes by default for interactive convenience
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        secs = int(round(float(s) * 60.0))
        if secs <= 0:
            raise ValueError("Duration must be > 0.")
        return secs

    pattern = re.compile(r"(\d+(?:\.\d+)?)\s*(h|hr|hrs|hour|hours|m|min|mins|minute|minutes|s|sec|secs|second|seconds)")
    pos = 0
    total_sec = 0.0
    matched_any = False
    for m in pattern.finditer(s):
        if s[pos : m.start()].strip():
            raise ValueError(f"Unrecognized duration segment in '{spec}'.")
        matched_any = True
        pos = m.end()
        val = float(m.group(1))
        unit = m.group(2)[0]
        if unit == "h":
            total_sec += val * 3600.0
        elif unit == "m":
            total_sec += val * 60.0
        else:
            total_sec += val

    if not matched_any or s[pos:].strip():
        raise ValueError(f"Invalid duration '{spec}'. Examples: 15m, 1.5h, 90s, 2h30m.")
    if total_sec <= 0:
        raise ValueError("Duration must be positive.")
    return int(round(total_sec))


def format_seconds_hms(seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}h {m:02d}m {s:02d}s"
    if m > 0:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def select_waves(wave_filter: Optional[str]) -> List[Tuple[int, Dict[str, Any]]]:
    """Filter `WAVES` by 1-based index, comma-separated indices, or substring keyword."""
    indexed = list(enumerate(WAVES, start=1))
    if not wave_filter or wave_filter.strip().lower() in ("all", "*"):
        return indexed

    tokens = [t.strip().lower() for t in wave_filter.split(",") if t.strip()]
    selected: List[Tuple[int, Dict[str, Any]]] = []
    seen = set()
    for tok in tokens:
        if tok.isdigit():
            idx = int(tok)
            if 1 <= idx <= len(WAVES) and idx not in seen:
                selected.append((idx, WAVES[idx - 1]))
                seen.add(idx)
        else:
            for idx, w in indexed:
                if tok in w["name"].lower() and idx not in seen:
                    selected.append((idx, w))
                    seen.add(idx)
    if not selected:
        valid_names = ", ".join(f"{i}:{w['name']}" for i, w in indexed)
        raise ValueError(f"No crawl waves matched '{wave_filter}'. Available waves: {valid_names}")
    return selected


def parse_single_target(target: str) -> Dict[str, str]:
    """Classify a single fetch target into ('reddit_post', id), ('reddit_user', username), or ('web_url', url)."""
    raw = target.strip()
    if not raw:
        raise ValueError("Target cannot be empty.")

    # Reddit post/comment URL: https://www.reddit.com/r/<subr>/comments/<post_id>/...
    m_post = re.search(r"reddit\.com/r/([^/]+)/comments/([a-z0-9]+)", raw, flags=re.I)
    if m_post:
        return {"kind": "reddit_post", "subreddit": m_post.group(1), "post_id": m_post.group(2), "url": raw}

    # Reddit user URL: https://www.reddit.com/user/<handle> or /u/<handle>
    m_user_url = re.search(r"reddit\.com/(?:user|u)/([A-Za-z0-9_\-]+)", raw, flags=re.I)
    if m_user_url:
        return {"kind": "reddit_user", "author": m_user_url.group(1)}

    # Generic web URL (BabyCenter, Inspire, WhatToExpect, personal IVF blog, etc.)
    if raw.startswith("http://") or raw.startswith("https://"):
        return {"kind": "web_url", "url": raw}

    # Plain u/username or username
    handle = raw[2:] if raw.lower().startswith("u/") else raw.lstrip("@")
    if re.fullmatch(r"[A-Za-z0-9_\-]{2,40}", handle):
        return {"kind": "reddit_user", "author": handle}

    raise ValueError(f"Could not parse target '{target}' as a Reddit URL, u/username, or web URL.")


def detect_configured_llm_providers() -> List[str]:
    load_dotenv_if_present(ROOT / ".env")
    found = []
    if os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"):
        found.append("gemini")
    if os.environ.get("OPENAI_API_KEY"):
        found.append("openai")
    if os.environ.get("ANTHROPIC_API_KEY"):
        found.append("anthropic")
    return found


def gather_system_snapshot(min_score: int = 20) -> Dict[str, Any]:
    """Collect a read-only snapshot of SQLite database stats, raw timelines, and pending LLM queue."""
    db_path = ROOT / "data" / "ivf_cycles.db"
    db_stats: Dict[str, Any] = {
        "exists": db_path.exists(),
        "total_cases": 0,
        "external_cases": 0,
        "with_mii": 0,
        "with_euploid": 0,
        "with_live_birth": 0,
        "by_platform": {},
        "by_trigger": {},
        "recent_cases": [],
    }
    if db_path.exists():
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            db_stats["total_cases"] = conn.execute("SELECT COUNT(*) FROM cases").fetchone()[0]
            db_stats["external_cases"] = conn.execute(
                "SELECT COUNT(*) FROM cases WHERE LOWER(COALESCE(platform,'')) != 'self'"
            ).fetchone()[0]
            db_stats["with_mii"] = conn.execute("SELECT COUNT(*) FROM cases WHERE mature_mii IS NOT NULL").fetchone()[0]
            db_stats["with_euploid"] = conn.execute("SELECT COUNT(*) FROM cases WHERE euploid_blasts IS NOT NULL").fetchone()[0]
            db_stats["with_live_birth"] = conn.execute("SELECT COUNT(*) FROM cases WHERE live_births IS NOT NULL").fetchone()[0]
            db_stats["by_platform"] = dict(
                conn.execute("SELECT platform, COUNT(*) FROM cases GROUP BY platform ORDER BY COUNT(*) DESC").fetchall()
            )
            db_stats["by_trigger"] = dict(
                conn.execute(
                    "SELECT COALESCE(trigger_category, 'unspecified'), COUNT(*) FROM cases GROUP BY COALESCE(trigger_category, 'unspecified') ORDER BY COUNT(*) DESC"
                ).fetchall()
            )
            db_stats["recent_cases"] = conn.execute(
                """
                SELECT case_id, platform, age, amh_ng_ml, afc_total, protocol_type,
                       trigger_category, eggs_retrieved, mature_mii, blastocysts_total, euploid_blasts, created_at
                FROM cases
                ORDER BY created_at DESC, rowid DESC
                LIMIT 10
                """
            ).fetchall()
        finally:
            conn.close()

    seen_authors, seen_urls = load_seen_authors_and_urls(RAW_DIR)
    raw_json_files = [p for p in RAW_DIR.glob("*.json") if p.name not in ("continuous_crawl_status.json", "outcome_backfill_report.json")] if RAW_DIR.exists() else []

    manifest_path = EXTRACTED_DIR / "_extraction_manifest.json"
    manifest = load_manifest(manifest_path)
    candidates = collect_raw_candidates(RAW_DIR, min_score=min_score, require_all4=False) if RAW_DIR.exists() else []
    pending = [c for c in candidates if c["key"] not in manifest["processed"]]
    pending_all4 = [c for c in pending if c.get("all4_hint")]

    extracted_files = [p for p in EXTRACTED_DIR.glob("*.json") if not p.name.startswith("_")] if EXTRACTED_DIR.exists() else []
    rejected_files = list((EXTRACTED_DIR / "rejected").glob("*.json")) if (EXTRACTED_DIR / "rejected").exists() else []

    last_crawl_status = None
    status_file = RAW_DIR / "continuous_crawl_status.json"
    if status_file.exists():
        try:
            last_crawl_status = json.loads(status_file.read_text(encoding="utf-8"))
        except Exception:
            pass

    return {
        "db": db_stats,
        "raw_files_count": len(raw_json_files),
        "raw_unique_authors": len(seen_authors),
        "raw_unique_urls": len(seen_urls),
        "extracted_json_count": len(extracted_files),
        "rejected_json_count": len(rejected_files),
        "candidates_ge_min_score": len(candidates),
        "pending_extraction": len(pending),
        "pending_all4": len(pending_all4),
        "llm_keys_detected": detect_configured_llm_providers(),
        "last_crawl_status": last_crawl_status,
    }


def render_status_dashboard(min_score: int = 20, show_recent: bool = True) -> None:
    snap = gather_system_snapshot(min_score=min_score)
    db = snap["db"]

    summary_grid = Table.grid(expand=True, padding=(0, 3))
    summary_grid.add_column(ratio=1)
    summary_grid.add_column(ratio=1)

    left = Table(title="SQLite Database (data/ivf_cycles.db)", box=box.ROUNDED, expand=True, show_header=False)
    left.add_column("Metric", style="cyan")
    left.add_column("Value", justify="right", style="bold white")
    left.add_row("Total Gate-Passing Cycles", f"{db['total_cases']} ({db['external_cases']} external)")
    left.add_row("With Explicit Mature MII", str(db["with_mii"]))
    left.add_row("With PGT-A Euploid Outcome", str(db["with_euploid"]))
    left.add_row("With Live-Birth Outcome", str(db["with_live_birth"]))
    plat_str = ", ".join(f"{k}:{v}" for k, v in db["by_platform"].items()) or "-"
    trig_str = ", ".join(f"{k}:{v}" for k, v in db["by_trigger"].items()) or "-"
    left.add_row("Platforms", plat_str)
    left.add_row("Triggers", trig_str)

    right = Table(title="Raw Crawl Pool & LLM Extraction Queue", box=box.ROUNDED, expand=True, show_header=False)
    right.add_column("Metric", style="magenta")
    right.add_column("Value", justify="right", style="bold white")
    right.add_row("Raw Checkpoint Files (data/raw/)", str(snap["raw_files_count"]))
    right.add_row("Stitched Reddit Authors Cached", str(snap["raw_unique_authors"]))
    right.add_row("Forum / Blog Pages Cached", str(snap["raw_unique_urls"]))
    right.add_row("Extracted JSONs (Pass / Rejected)", f"{snap['extracted_json_count']} / {snap['rejected_json_count']}")
    right.add_row(
        f"Pending LLM Extraction (score ≥ {min_score})",
        f"[bold yellow]{snap['pending_extraction']}[/bold yellow] ({snap['pending_all4']} all-4-axes)",
    )
    keys_lbl = ", ".join(snap["llm_keys_detected"]) if snap["llm_keys_detected"] else "none (.env / ollama available)"
    right.add_row("Detected Cloud API Keys", keys_lbl)

    summary_grid.add_row(left, right)
    console.print(
        Panel(
            summary_grid,
            title="[bold bright_cyan]IVF Longitudinal Protocol Crawler & Pipeline[/bold bright_cyan]",
            border_style="bright_blue",
        )
    )

    if show_recent and db["recent_cases"]:
        rec_tbl = Table(title="Most Recently Ingested Cycles", box=box.SIMPLE_HEAD, expand=True)
        rec_tbl.add_column("Case ID", style="bold cyan", no_wrap=True)
        rec_tbl.add_column("Src", style="dim")
        rec_tbl.add_column("Age", justify="right")
        rec_tbl.add_column("AMH", justify="right")
        rec_tbl.add_column("AFC", justify="right")
        rec_tbl.add_column("Protocol", overflow="fold")
        rec_tbl.add_column("Trigger")
        rec_tbl.add_column("ER -> MII", justify="right", style="green")
        rec_tbl.add_column("Blasts (Eupl)", justify="right")
        for r in db["recent_cases"]:
            cid, plat, age, amh, afc, proto, trig, er, mii, bl, eu, _ = r
            bl_str = f"{bl if bl is not None else '-'} ({eu if eu is not None else '-'})"
            rec_tbl.add_row(
                str(cid),
                str(plat),
                f"{age:.0f}" if age is not None else "-",
                f"{amh:.2f}" if amh is not None else "-",
                str(afc) if afc is not None else "-",
                str(proto or "-")[:28],
                str(trig or "-"),
                f"{er if er is not None else '?'} -> {mii if mii is not None else '?'}",
                bl_str,
            )
        console.print(rec_tbl)


# ============================================================================
# Action 1: Live Continuous Multi-Wave Crawl (Graceful Ctrl+C + Live UI)
# ============================================================================
def _build_live_crawl_panel(
    *,
    started_ts: float,
    deadline_ts: float,
    wave_label: str,
    activity: str,
    total_seeds: int,
    total_stitched: int,
    total_all4: int,
    total_euploid: int,
    total_live_birth: int,
    total_blogs: int,
    recent_rows: Sequence[Dict[str, Any]],
) -> Panel:
    now = time.time()
    elapsed = now - started_ts
    budget = max(1.0, deadline_ts - started_ts)
    pct = min(100.0, (elapsed / budget) * 100.0)
    rem = max(0.0, deadline_ts - now)

    bar_width = 32
    filled = int(round((pct / 100.0) * bar_width))
    bar = "[bright_green]" + ("█" * filled) + "[/bright_green][dim]" + ("░" * (bar_width - filled)) + "[/dim]"

    stats_tbl = Table.grid(expand=True, padding=(0, 2))
    stats_tbl.add_column(ratio=2)
    stats_tbl.add_column(ratio=3)
    stats_tbl.add_row(
        f"[bold]Progress:[/bold] {bar} [bold]{pct:5.1f}%[/bold]",
        f"[cyan]Elapsed:[/cyan] {format_seconds_hms(elapsed)}  |  [yellow]Remaining:[/yellow] {format_seconds_hms(rem)}  ([dim]Press Ctrl+C anytime to stop & save[/dim])",
    )
    stats_tbl.add_row(
        f"[bold]Active Wave:[/bold] [magenta]{wave_label}[/magenta]",
        f"[bold]Status:[/bold] {activity}",
    )
    stats_tbl.add_row(
        f"[green]Stitched Authors:[/green] [bold]{total_stitched}[/bold] (Seeds queued: {total_seeds})",
        f"[bright_green]All-4-Axes:[/bright_green] [bold]{total_all4}[/bold]  |  [cyan]Euploid:[/cyan] {total_euploid}  |  [yellow]Live Birth:[/yellow] {total_live_birth}  |  [blue]Blogs/Forums:[/blue] {total_blogs}",
    )

    log_tbl = Table(box=box.SIMPLE_HEAD, expand=True)
    log_tbl.add_column("Source / Author", style="bold white", no_wrap=True)
    log_tbl.add_column("Subforum", style="dim")
    log_tbl.add_column("Items (+F/U)", justify="right")
    log_tbl.add_column("Score", justify="right", style="cyan")
    log_tbl.add_column("All-4", justify="center")
    log_tbl.add_column("Euploid", justify="center")
    log_tbl.add_column("Live Birth", justify="center")

    for r in recent_rows[-8:]:
        log_tbl.add_row(
            r["label"],
            r["sub"],
            r["items"],
            str(r["score"]),
            "[bold green]YES[/bold green]" if r["all4"] else "[dim]no[/dim]",
            "[cyan]yes[/cyan]" if r["euploid"] else "[dim]-[/dim]",
            "[yellow]yes[/yellow]" if r["lb"] else "[dim]-[/dim]",
        )
    if not recent_rows:
        log_tbl.add_row("[dim]Searching seed posts & comments...[/dim]", "-", "-", "-", "-", "-", "-")

    return Panel(
        Group(stats_tbl, log_tbl),
        title="[bold bright_green]Live IVF Longitudinal Web Crawler[/bold bright_green]",
        border_style="green",
    )


def run_continuous_crawl_session(
    duration_seconds: int,
    wave_filter: Optional[str] = None,
    authors_per_wave: int = 10,
    followup_days: int = 600,
    sleep_sec: float = 1.6,
) -> List[Path]:
    """Run timed multi-wave crawl with live Rich UI and safe Ctrl+C checkpointing."""
    selected_waves = select_waves(wave_filter)
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    status_path = RAW_DIR / "continuous_crawl_status.json"

    seen_authors, seen_urls = load_seen_authors_and_urls(RAW_DIR)
    started_ts = time.time()
    deadline_ts = started_ts + duration_seconds

    total_seeds = 0
    total_stitched = 0
    total_all4 = 0
    total_euploid = 0
    total_live_birth = 0
    total_blogs = 0
    recent_rows: List[Dict[str, Any]] = []
    written_files: List[Path] = []

    console.print(
        f"[bold cyan]Starting crawl session[/bold cyan] ({format_seconds_hms(duration_seconds)} budget across "
        f"{len(selected_waves)} wave(s); skipping {len(seen_authors)} cached Reddit authors & {len(seen_urls)} URLs)."
    )

    interrupted = False
    pass_num = 0
    current_wave_tag = "initializing"
    current_wave_idx = 0

    try:
        with Live(
            _build_live_crawl_panel(
                started_ts=started_ts,
                deadline_ts=deadline_ts,
                wave_label="Initializing...",
                activity="Loading seen authors & URLs",
                total_seeds=0,
                total_stitched=0,
                total_all4=0,
                total_euploid=0,
                total_live_birth=0,
                total_blogs=0,
                recent_rows=recent_rows,
            ),
            console=console,
            refresh_per_second=4,
        ) as live:
            while time.time() < deadline_ts:
                pass_num += 1
                effective_per_wave = authors_per_wave * pass_num
                progressed_in_pass = False

                for w_idx, wave in selected_waves:
                    if time.time() >= deadline_ts:
                        break

                    current_wave_idx = w_idx
                    current_wave_tag = f"p{pass_num}_w{w_idx:02d}_{wave['name']}"
                    ts_slug = time.strftime("%Y%m%d_%H%M%S")
                    out_file = RAW_DIR / f"crawl_{ts_slug}_{current_wave_tag}.json"
                    wave_display = f"#{w_idx}/{len(WAVES)} {wave['name']} (Pass {pass_num})"
                    wave_start_ts = time.time()
                    wave_checked_hits = 0
                    wave_seen_skips = 0

                    write_status(
                        status_path, started_ts, deadline_ts, w_idx, current_wave_tag,
                        total_stitched, total_all4, total_blogs, "running",
                    )

                    # Discover Reddit seeds across wave queries with live status updates
                    seeds: List[Dict[str, Any]] = []
                    seen_ids = set()

                    for sub, phrase in wave.get("reddit_posts", []):
                        if time.time() >= deadline_ts:
                            break
                        live.update(
                            _build_live_crawl_panel(
                                started_ts=started_ts, deadline_ts=deadline_ts, wave_label=wave_display,
                                activity=f"Searching Reddit posts: r/{sub} '{phrase}'",
                                total_seeds=total_seeds, total_stitched=total_stitched, total_all4=total_all4,
                                total_euploid=total_euploid, total_live_birth=total_live_birth,
                                total_blogs=total_blogs, recent_rows=recent_rows,
                            )
                        )
                        is_title = phrase.startswith("title:")
                        clean = phrase[6:] if is_title else phrase
                        q: Dict[str, Any] = {"subreddit": sub, "limit": 100, "sort": "desc"}
                        q["title" if is_title else "selftext"] = clean
                        url = f"{ARCTIC_BASE}/api/posts/search?{urllib.parse.urlencode(q)}"
                        resp = curl_get_json_with_retry(url, timeout=25)
                        items = (resp or {}).get("data") or [] if isinstance(resp, dict) else []
                        for d in items:
                            author = d.get("author")
                            pid = d.get("id")
                            selftext = d.get("selftext") or ""
                            title = d.get("title") or ""
                            if not author or author in ("[deleted]", "AutoModerator") or not pid or pid in seen_ids or len(selftext) < 180:
                                continue
                            wave_checked_hits += 1
                            if author in seen_authors:
                                wave_seen_skips += 1
                                continue
                            seen_ids.add(pid)
                            m = score_granularity(f"{title}\n\n{selftext}")
                            m["unrestricted_score"] = unrestricted_rank_score(m)
                            min_g = 9 if sub.lower() in ("dor", "eggfreezing", "infertilitybabies", "whatworkedforme", "ivfaftersuccess", "ivfpositivity") else 12
                            if m["granularity_score"] >= min_g:
                                permalink = d.get("permalink") or f"/r/{sub}/comments/{pid}/"
                                seeds.append({
                                    "id": pid, "kind": "post", "subreddit": d.get("subreddit", sub),
                                    "author": author, "created_utc": d.get("created_utc") or 0,
                                    "title": title, "body": selftext,
                                    "url": f"https://www.reddit.com{permalink}", "metrics": m,
                                })
                        time.sleep(sleep_sec)

                    for sub, phrase in wave.get("reddit_comments", []):
                        if time.time() >= deadline_ts:
                            break
                        live.update(
                            _build_live_crawl_panel(
                                started_ts=started_ts, deadline_ts=deadline_ts, wave_label=wave_display,
                                activity=f"Searching Reddit comments: r/{sub} '{phrase}'",
                                total_seeds=total_seeds, total_stitched=total_stitched, total_all4=total_all4,
                                total_euploid=total_euploid, total_live_birth=total_live_birth,
                                total_blogs=total_blogs, recent_rows=recent_rows,
                            )
                        )
                        q = {"subreddit": sub, "body": phrase, "limit": 100, "sort": "desc"}
                        url = f"{ARCTIC_BASE}/api/comments/search?{urllib.parse.urlencode(q)}"
                        resp = curl_get_json_with_retry(url, timeout=25)
                        items = (resp or {}).get("data") or [] if isinstance(resp, dict) else []
                        for d in items:
                            author = d.get("author")
                            cid = d.get("id")
                            body = d.get("body") or ""
                            if not author or author in ("[deleted]", "AutoModerator") or not cid or cid in seen_ids or len(body) < 150:
                                continue
                            wave_checked_hits += 1
                            if author in seen_authors:
                                wave_seen_skips += 1
                                continue
                            seen_ids.add(cid)
                            m = score_granularity(body)
                            m["unrestricted_score"] = unrestricted_rank_score(m)
                            if m["granularity_score"] >= 11:
                                link_id = (d.get("link_id") or "").replace("t3_", "")
                                permalink = d.get("permalink") or f"/r/{sub}/comments/{link_id}/_/{cid}/"
                                seeds.append({
                                    "id": cid, "kind": "comment", "subreddit": d.get("subreddit", sub),
                                    "author": author, "created_utc": d.get("created_utc") or 0,
                                    "title": "", "body": body,
                                    "url": f"https://www.reddit.com{permalink}", "metrics": m,
                                })
                        time.sleep(sleep_sec)

                    seeds.sort(
                        key=lambda x: (
                            1 if (x["metrics"]["has_follicle_tracking"] or x["metrics"]["mm_mentions"] >= 2 or x["metrics"]["size_lists"] >= 1) else 0,
                            x["metrics"]["unrestricted_score"],
                        ),
                        reverse=True,
                    )
                    total_seeds += len(seeds)

                    wave_stitched: List[Dict[str, Any]] = []
                    for s in seeds:
                        if time.time() >= deadline_ts:
                            break
                        author = s["author"]
                        if author in seen_authors:
                            continue
                        seen_authors.add(author)
                        progressed_in_pass = True

                        live.update(
                            _build_live_crawl_panel(
                                started_ts=started_ts, deadline_ts=deadline_ts, wave_label=wave_display,
                                activity=f"Stitching timeline + {followup_days}d follow-ups for u/{author}...",
                                total_seeds=total_seeds, total_stitched=total_stitched, total_all4=total_all4,
                                total_euploid=total_euploid, total_live_birth=total_live_birth,
                                total_blogs=total_blogs, recent_rows=recent_rows,
                            )
                        )
                        stitched = stitch_author_window(
                            s, window_days=40, followup_days=followup_days, sleep_sec=sleep_sec
                        )
                        pm = stitched["post_stitch"]
                        pm["unrestricted_score"] = unrestricted_rank_score(pm)
                        wave_stitched.append(stitched)
                        total_stitched += 1
                        if pm.get("all_four_axes"):
                            total_all4 += 1
                        if pm.get("has_euploid"):
                            total_euploid += 1
                        if pm.get("has_live_birth"):
                            total_live_birth += 1

                        recent_rows.append({
                            "label": f"u/{author}",
                            "sub": f"r/{s['subreddit']}",
                            "items": f"{stitched['stitched_count']} (+{stitched['outcome_followup_count']})",
                            "score": pm.get("score", 0),
                            "all4": bool(pm.get("all_four_axes")),
                            "euploid": bool(pm.get("has_euploid")),
                            "lb": bool(pm.get("has_live_birth")),
                        })

                        checkpoint = {
                            "preset": current_wave_tag,
                            "unrestricted": True,
                            "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                            "stitched_authors_tested": len(wave_stitched),
                            "stitched_all4_count": sum(1 for r in wave_stitched if r["post_stitch"]["all_four_axes"]),
                            "reddit_stitched": wave_stitched,
                            "blogs": [],
                        }
                        out_file.write_text(json.dumps(checkpoint, indent=2), encoding="utf-8")
                        if out_file not in written_files:
                            written_files.append(out_file)

                        write_status(
                            status_path, started_ts, deadline_ts, w_idx, current_wave_tag,
                            total_stitched, total_all4, total_blogs, "running",
                        )
                        live.update(
                            _build_live_crawl_panel(
                                started_ts=started_ts, deadline_ts=deadline_ts, wave_label=wave_display,
                                activity=f"Saved checkpoint ({out_file.name})",
                                total_seeds=total_seeds, total_stitched=total_stitched, total_all4=total_all4,
                                total_euploid=total_euploid, total_live_birth=total_live_birth,
                                total_blogs=total_blogs, recent_rows=recent_rows,
                            )
                        )

                        if len(wave_stitched) >= effective_per_wave:
                            break

                    wave_blogs: List[Dict[str, Any]] = []
                    if pass_num == 1 and time.time() < deadline_ts and wave.get("web_queries"):
                        live.update(
                            _build_live_crawl_panel(
                                started_ts=started_ts, deadline_ts=deadline_ts, wave_label=wave_display,
                                activity="Searching open-web IVF forums & blogs...",
                                total_seeds=total_seeds, total_stitched=total_stitched, total_all4=total_all4,
                                total_euploid=total_euploid, total_live_birth=total_live_birth,
                                total_blogs=total_blogs, recent_rows=recent_rows,
                            )
                        )
                        wave_blogs = crawl_wave_blogs(wave["web_queries"], seen_urls, deadline_ts)
                        total_blogs += len(wave_blogs)
                        for b in wave_blogs:
                            bm = b.get("metrics") or {}
                            recent_rows.append({
                                "label": b["url"][:32] + "...",
                                "sub": "web/forum",
                                "items": f"{b['text_length']//1000}k ch",
                                "score": bm.get("score", 0),
                                "all4": bool(bm.get("all_four_axes")),
                                "euploid": bool(bm.get("has_euploid")),
                                "lb": bool(bm.get("has_live_birth")),
                            })
                        if wave_blogs:
                            progressed_in_pass = True

                    if wave_stitched or wave_blogs:
                        final_wave = {
                            "preset": current_wave_tag,
                            "unrestricted": True,
                            "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                            "stitched_authors_tested": len(wave_stitched),
                            "stitched_all4_count": sum(1 for r in wave_stitched if r["post_stitch"]["all_four_axes"]),
                            "reddit_stitched": wave_stitched,
                            "blogs": wave_blogs,
                        }
                        out_file.write_text(json.dumps(final_wave, indent=2), encoding="utf-8")
                        if out_file not in written_files:
                            written_files.append(out_file)

                    # Log every evaluated wave (even 0-new-hit waves!) so saturation is explicitly recorded
                    if time.time() - wave_start_ts >= 1.5 or wave_stitched or wave_blogs:
                        wave_all4 = sum(1 for r in wave_stitched if r["post_stitch"]["all_four_axes"]) + sum(
                            1 for b in wave_blogs if (b.get("metrics") or {}).get("all_four_axes")
                        )
                        log_crawl_run_to_spreadsheet(
                            started_ts=wave_start_ts,
                            finished_ts=time.time(),
                            crawl_mode="timed_wave",
                            wave_or_query=current_wave_tag,
                            raw_files=[out_file] if (wave_stitched or wave_blogs) else [],
                            new_raw_timelines=len(wave_stitched) + len(wave_blogs),
                            new_all4_candidates=wave_all4,
                            search_hits_checked=wave_checked_hits,
                            already_seen_skipped=wave_seen_skips,
                        )

                if not progressed_in_pass:
                    break
    except KeyboardInterrupt:
        interrupted = True
        console.print("\n[bold yellow]Crawl interrupted by user (Ctrl+C) — all completed timelines were safely saved![/bold yellow]")

    write_status(
        status_path,
        started_ts,
        deadline_ts,
        current_wave_idx,
        current_wave_tag,
        total_stitched,
        total_all4,
        total_blogs,
        "interrupted" if interrupted else "completed",
    )
    console.print(
        Panel(
            f"[bold]Session State:[/bold] {'Stopped early (saved)' if interrupted else 'Completed'}\n"
            f"[bold]Elapsed Time:[/bold] {format_seconds_hms(time.time() - started_ts)}\n"
            f"[bold]New Stitched Reddit Authors:[/bold] {total_stitched} ([green]{total_all4} all-4-axes[/green], "
            f"{total_euploid} euploid signals, {total_live_birth} live-birth signals)\n"
            f"[bold]New Forum/Blog Threads:[/bold] {total_blogs}\n"
            f"[bold]Checkpoint Files Written:[/bold] {len(written_files)}",
            title="[bold green]Crawl Summary[/bold green]",
            border_style="green",
        )
    )
    return written_files


# ============================================================================
# Action 2: Custom Subreddit / Keyword Search or Preset Crawl
# ============================================================================
def run_custom_or_preset_crawl(
    *,
    preset: Optional[str] = None,
    subreddits: Optional[Sequence[str]] = None,
    queries: Optional[Sequence[str]] = None,
    max_stitch: int = 15,
    before_date: Optional[str] = None,
    followup_days: int = 540,
    rescan_existing: bool = False,
) -> Optional[Path]:
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    run_start_ts = time.time()
    checked_hits = 0
    seen_skips = 0
    seen_authors = set() if rescan_existing else load_existing_stitched_authors(RAW_DIR)
    ts_slug = time.strftime("%Y%m%d_%H%M%S")

    if preset:
        console.print(f"[bold cyan]Running preset crawl:[/bold cyan] {preset} (max_stitch={max_stitch}, skipping {len(seen_authors)} known authors)")
        seeds = search_arctic_shift_seeds(preset, before_override=before_date)
        checked_hits = len(seeds)
        seen_skips = sum(1 for s in seeds if s.get("author") in seen_authors)
        tag = f"preset_{preset}_{ts_slug}"
    else:
        subs = [s.strip() for s in (subreddits or ["IVF", "infertility"]) if s.strip()]
        qs = [q.strip() for q in (queries or ["stim day"]) if q.strip()]
        console.print(f"[bold cyan]Running custom search:[/bold cyan] r/{{{','.join(subs)}}} queries={qs} (max_stitch={max_stitch})")
        b_ts = iso_date_to_epoch(before_date)
        seeds = []
        seen_ids = set()
        for sub in subs:
            for phrase in qs:
                for endpoint, text_key in (("posts", "selftext"), ("comments", "body")):
                    q_dict: Dict[str, Any] = {"subreddit": sub, text_key: phrase, "limit": 100, "sort": "desc"}
                    if b_ts:
                        q_dict["before"] = b_ts
                    url = f"{ARCTIC_BASE}/api/{endpoint}/search?{urllib.parse.urlencode(q_dict)}"
                    console.print(f"  [dim]Querying r/{sub} {endpoint} for '{phrase}'...[/dim]")
                    resp = curl_get_json_with_retry(url, timeout=25)
                    items = (resp or {}).get("data") or [] if isinstance(resp, dict) else []
                    for d in items:
                        author = d.get("author")
                        item_id = d.get("id")
                        body = (d.get("selftext") if endpoint == "posts" else d.get("body")) or ""
                        title = d.get("title") or ""
                        if not author or author in ("[deleted]", "AutoModerator") or not item_id or item_id in seen_ids or len(body) < 150:
                            continue
                        checked_hits += 1
                        if author in seen_authors:
                            seen_skips += 1
                            continue
                        seen_ids.add(item_id)
                        m = score_granularity(f"{title}\n\n{body}")
                        if m["granularity_score"] >= 10:
                            link_id = (d.get("link_id") or "").replace("t3_", "")
                            permalink = d.get("permalink") or (
                                f"/r/{sub}/comments/{item_id}/" if endpoint == "posts" else f"/r/{sub}/comments/{link_id}/_/{item_id}/"
                            )
                            seeds.append({
                                "id": item_id,
                                "kind": "post" if endpoint == "posts" else "comment",
                                "subreddit": d.get("subreddit", sub),
                                "author": author,
                                "created_utc": d.get("created_utc") or 0,
                                "title": title,
                                "body": body,
                                "url": f"https://www.reddit.com{permalink}",
                                "metrics": m,
                            })
                    time.sleep(1.4)
        seeds.sort(key=lambda x: (1 if x["metrics"]["all_four_axes"] else 0, x["metrics"]["score"]), reverse=True)
        slug_q = re.sub(r"[^a-z0-9]+", "_", qs[0].lower()).strip("_")[:24]
        tag = f"custom_{slug_q}_{ts_slug}"

    out_file = RAW_DIR / f"{tag}_candidates.json"
    console.print(f"Discovered [bold]{len(seeds)}[/bold] candidate seeds. Stitching up to [bold]{max_stitch}[/bold] novel authors...")

    stitched_results: List[Dict[str, Any]] = []
    blogs: List[Dict[str, Any]] = []
    try:
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TextColumn("{task.completed}/{task.total}"),
            TimeElapsedColumn(),
            console=console,
        ) as prog:
            task = prog.add_task("Stitching author timelines...", total=min(max_stitch, max(1, len(seeds))))
            for s in seeds:
                if len(stitched_results) >= max_stitch:
                    break
                author = s["author"]
                if author in seen_authors:
                    continue
                seen_authors.add(author)
                prog.update(task, description=f"Stitching u/{author}...")
                stitched = stitch_author_window(s, window_days=40, followup_days=followup_days)
                stitched_results.append(stitched)
                pm = stitched["post_stitch"]
                console.print(
                    f"  [green]✓[/green] u/{author:<20} | items={stitched['stitched_count']:>3} "
                    f"(+{stitched['outcome_followup_count']:>2} f/u) | score={pm['score']:>2} | "
                    f"all4={pm['all_four_axes']} | euploid={pm['has_euploid']} | lb={pm['has_live_birth']}"
                )
                payload = {
                    "preset": tag,
                    "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "stitched_authors_tested": len(stitched_results),
                    "stitched_all4_count": sum(1 for r in stitched_results if r["post_stitch"]["all_four_axes"]),
                    "reddit_stitched": stitched_results,
                    "blogs": [],
                }
                out_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
                prog.advance(task)

            blogs = []
            if preset and len(stitched_results) < max_stitch:
                prog.update(task, description="Searching forum/blog URLs...")
                blogs = search_ddg_lite_blogs(preset)
                if blogs or stitched_results:
                    payload = {
                        "preset": tag,
                        "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        "stitched_authors_tested": len(stitched_results),
                        "stitched_all4_count": sum(1 for r in stitched_results if r["post_stitch"]["all_four_axes"]),
                        "reddit_stitched": stitched_results,
                        "blogs": blogs,
                    }
                    out_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted — saved all stitched timelines collected so far.[/yellow]")

    all4_found = sum(1 for r in stitched_results if r["post_stitch"]["all_four_axes"]) + sum(
        1 for b in blogs if (b.get("metrics") or {}).get("all_four_axes")
    )
    log_row = log_crawl_run_to_spreadsheet(
        started_ts=run_start_ts,
        finished_ts=time.time(),
        crawl_mode="preset" if preset else "custom_search",
        wave_or_query=preset if preset else f"r/{','.join(subs)}:{','.join(qs)}",
        raw_files=[out_file] if out_file.exists() else [],
        new_raw_timelines=len(stitched_results) + len(blogs),
        new_all4_candidates=all4_found,
        search_hits_checked=checked_hits,
        already_seen_skipped=seen_skips,
    )
    console.print(
        f"[dim]Logged crawl run #{log_row['run_id']} to crawl_saturation_log.xlsx "
        f"(status: {log_row['saturation_status']}, cum_hours={log_row['cumulative_crawl_hours']:.2f}h)[/dim]"
    )

    if out_file.exists():
        console.print(f"[bold green]Saved {len(stitched_results)} stitched timelines to {out_file.relative_to(ROOT)}[/bold green]")
        return out_file
    console.print("[yellow]No novel matching candidates found.[/yellow]")
    return None


# ============================================================================
# Action 3: Fetch & Stitch a Single URL or Reddit Handle
# ============================================================================
def fetch_single_target(target: str, followup_days: int = 600) -> Optional[Path]:
    fetch_start_ts = time.time()
    info = parse_single_target(target)
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    manual_path = RAW_DIR / "manual_captures.json"
    existing: Dict[str, Any] = {"preset": "manual_captures", "reddit_stitched": [], "blogs": []}
    if manual_path.exists():
        try:
            existing = json.loads(manual_path.read_text(encoding="utf-8"))
        except Exception:
            pass

    if info["kind"] in ("reddit_post", "reddit_user"):
        seed = None
        if info["kind"] == "reddit_post":
            pid = info["post_id"]
            console.print(f"[cyan]Looking up Reddit post id={pid} via Arctic Shift...[/cyan]")
            resp = curl_get_json_with_retry(f"{ARCTIC_BASE}/api/posts/ids?ids={pid}", timeout=25)
            items = (resp or {}).get("data") or [] if isinstance(resp, dict) else []
            if items:
                d = items[0]
                body = d.get("selftext") or ""
                title = d.get("title") or ""
                sub = d.get("subreddit") or info["subreddit"]
                seed = {
                    "id": pid,
                    "kind": "post",
                    "subreddit": sub,
                    "author": d.get("author"),
                    "created_utc": d.get("created_utc") or int(time.time()),
                    "title": title,
                    "body": body,
                    "url": f"https://www.reddit.com{d.get('permalink') or f'/r/{sub}/comments/{pid}/'}",
                    "metrics": score_granularity(f"{title}\n\n{body}"),
                }
        else:
            author = info["author"]
            console.print(f"[cyan]Finding highest-signal IVF seed post/comment for u/{author}...[/cyan]")
            p_resp = curl_get_json_with_retry(
                f"{ARCTIC_BASE}/api/posts/search?{urllib.parse.urlencode({'author': author, 'limit': 100, 'sort': 'desc'})}",
                timeout=25,
            )
            c_resp = curl_get_json_with_retry(
                f"{ARCTIC_BASE}/api/comments/search?{urllib.parse.urlencode({'author': author, 'limit': 100, 'sort': 'desc'})}",
                timeout=25,
            )
            best_score = -1
            for d in ((p_resp or {}).get("data") or []):
                txt = f"{d.get('title') or ''}\n\n{d.get('selftext') or ''}"
                m = score_granularity(txt)
                if m["score"] > best_score and d.get("id"):
                    best_score = m["score"]
                    sub = d.get("subreddit") or "IVF"
                    plink = d.get("permalink") or f"/r/{sub}/comments/{d['id']}/"
                    seed = {
                        "id": d["id"], "kind": "post", "subreddit": sub, "author": author,
                        "created_utc": d.get("created_utc") or int(time.time()),
                        "title": d.get("title") or "", "body": d.get("selftext") or "",
                        "url": f"https://www.reddit.com{plink}",
                        "metrics": m,
                    }
            for d in ((c_resp or {}).get("data") or []):
                txt = d.get("body") or ""
                m = score_granularity(txt)
                if m["score"] > best_score and d.get("id"):
                    best_score = m["score"]
                    sub = d.get("subreddit") or "IVF"
                    lid = (d.get("link_id") or "").replace("t3_", "")
                    plink = d.get("permalink") or f"/r/{sub}/comments/{lid}/_/{d['id']}/"
                    seed = {
                        "id": d["id"], "kind": "comment", "subreddit": sub, "author": author,
                        "created_utc": d.get("created_utc") or int(time.time()),
                        "title": "", "body": txt,
                        "url": f"https://www.reddit.com{plink}",
                        "metrics": m,
                    }

        if not seed or not seed.get("author") or seed["author"] in ("[deleted]", "AutoModerator"):
            console.print("[red]Could not resolve an active Reddit author/post from that target.[/red]")
            return None

        console.print(f"[cyan]Stitching timeline for u/{seed['author']} (±40d stim + {followup_days}d follow-up)...[/cyan]")
        stitched = stitch_author_window(seed, window_days=40, followup_days=followup_days)
        pm = stitched["post_stitch"]

        was_new = all(x.get("author") != seed["author"] for x in (existing.get("reddit_stitched") or []))
        r_list = [x for x in (existing.get("reddit_stitched") or []) if x.get("author") != seed["author"]]
        r_list.insert(0, stitched)
        existing["reddit_stitched"] = r_list
        existing["fetched_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        manual_path.write_text(json.dumps(existing, indent=2), encoding="utf-8")

        log_crawl_run_to_spreadsheet(
            started_ts=fetch_start_ts,
            finished_ts=time.time(),
            crawl_mode="single_fetch",
            wave_or_query=f"u/{seed['author']}",
            raw_files=[manual_path],
            new_raw_timelines=1 if was_new else 0,
            new_all4_candidates=1 if (was_new and pm.get("all_four_axes")) else 0,
            search_hits_checked=1,
            already_seen_skipped=0 if was_new else 1,
        )

        console.print(
            Panel(
                f"[bold]Author:[/bold] u/{seed['author']}\n"
                f"[bold]Seed URL:[/bold] {seed['url']}\n"
                f"[bold]Stitched Items:[/bold] {stitched['stitched_count']} (+{stitched['outcome_followup_count']} follow-ups)\n"
                f"[bold]Granularity Score:[/bold] {pm['score']}  |  [bold]All-4-Axes:[/bold] {pm['all_four_axes']}  |  "
                f"[bold]Euploid:[/bold] {pm['has_euploid']}  |  [bold]Live Birth:[/bold] {pm['has_live_birth']}",
                title="[bold green]Stitched Reddit Author Saved[/bold green]",
                border_style="green",
            )
        )
        return manual_path

    # Web / Forum URL
    url = info["url"]
    console.print(f"[cyan]Fetching multi-page forum/blog text from {url}...[/cyan]")
    txt = fetch_multipage_forum_text(url, max_pages=4)
    if len(txt) < 300:
        console.print("[red]Fetched page had insufficient readable text (<300 chars).[/red]")
        return None
    m = score_granularity(txt)
    was_new_url = all(x.get("url") != url for x in (existing.get("blogs") or []))
    b_entry = {"url": url, "text_length": len(txt), "metrics": m, "excerpt_text": txt[:40000]}
    b_list = [x for x in (existing.get("blogs") or []) if x.get("url") != url]
    b_list.insert(0, b_entry)
    existing["blogs"] = b_list
    existing["fetched_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    manual_path.write_text(json.dumps(existing, indent=2), encoding="utf-8")

    log_crawl_run_to_spreadsheet(
        started_ts=fetch_start_ts,
        finished_ts=time.time(),
        crawl_mode="single_fetch",
        wave_or_query=url[:48],
        raw_files=[manual_path],
        new_raw_timelines=1 if was_new_url else 0,
        new_all4_candidates=1 if (was_new_url and m.get("all_four_axes")) else 0,
        search_hits_checked=1,
        already_seen_skipped=0 if was_new_url else 1,
    )

    console.print(
        Panel(
            f"[bold]URL:[/bold] {url}\n"
            f"[bold]Extracted Text:[/bold] {len(txt):,} chars\n"
            f"[bold]Granularity Score:[/bold] {m['score']}  |  [bold]All-4-Axes:[/bold] {m['all_four_axes']}  |  "
            f"[bold]Euploid:[/bold] {m['has_euploid']}  |  [bold]Live Birth:[/bold] {m['has_live_birth']}",
            title="[bold green]Web / Forum Capture Saved[/bold green]",
            border_style="green",
        )
    )
    return manual_path


# ============================================================================
# Action 4: Controlled Backfill of Euploid & Live-Birth Follow-Ups
# ============================================================================
def run_backfill_with_limit(followup_days: int = 600, max_authors: int = 40) -> None:
    now_ts = int(time.time())
    extracted_authors = set()
    if EXTRACTED_DIR.exists():
        for jf in EXTRACTED_DIR.glob("*.json"):
            if jf.name.startswith("_"):
                continue
            try:
                rec = json.loads(jf.read_text(encoding="utf-8"))
                src = rec.get("source") or {}
                if src.get("platform") == "reddit" and src.get("author_handle"):
                    extracted_authors.add(src["author_handle"])
            except Exception:
                pass

    console.print(
        f"[bold cyan]Scanning up to {max_authors} extracted/high-signal authors for new PGT-A euploid & live-birth updates...[/bold cyan]"
    )
    checked = 0
    enriched = 0
    checked_handles = set()

    try:
        for rf in sorted(RAW_DIR.glob("*.json")):
            if rf.name in ("outcome_backfill_report.json", "continuous_crawl_status.json"):
                continue
            if checked >= max_authors:
                break
            try:
                payload = json.loads(rf.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(payload, dict):
                continue

            changed = False
            for item in payload.get("reddit_stitched") or []:
                if checked >= max_authors:
                    break
                author = item.get("author")
                timeline = item.get("timeline") or []
                if not author or not timeline or author in checked_handles:
                    continue
                if author not in extracted_authors and (item.get("post_stitch") or {}).get("score", 0) < 40:
                    continue

                checked_handles.add(author)
                checked += 1
                seen_ids = {str(t.get("id")) for t in timeline if t.get("id")}
                min_ts = min(int(t.get("created_utc") or now_ts) for t in timeline)
                max_ts = max(int(t.get("created_utc") or 0) for t in timeline)
                q_after = max(min_ts, max_ts - 5 * 86400)
                q_before = min(min_ts + followup_days * 86400, now_ts + 86400)

                new_items = fetch_author_outcome_followups(
                    author=author, after_ts=q_after, before_ts=q_before, seen_ids=seen_ids, sleep_sec=1.4
                )
                if new_items:
                    timeline.extend(new_items)
                    timeline.sort(key=lambda x: x.get("created_utc") or 0)
                    item["timeline"] = timeline
                    item["stitched_count"] = len(timeline)
                    item["outcome_followup_count"] = item.get("outcome_followup_count", 0) + len(new_items)
                    combined = "\n\n---\n\n".join(
                        f"[{t.get('type')} r/{t.get('subreddit')} {time.strftime('%Y-%m-%d', time.gmtime(t.get('created_utc') or 0))}] "
                        f"{t.get('title', '')}\n{t.get('text', '')}"
                        for t in timeline
                    )
                    item["post_stitch"] = score_granularity(combined)
                    changed = True
                    enriched += 1
                    console.print(f"  [bold green]+{len(new_items)} new follow-ups[/bold green] for u/{author}!")
                else:
                    console.print(f"  [dim]Checked u/{author} (no new updates)[/dim]")

            if changed:
                rf.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except KeyboardInterrupt:
        console.print("\n[yellow]Backfill stopped early by user — all updates written to disk.[/yellow]")

    console.print(f"[bold green]Backfill finished:[/bold green] checked {checked} authors, enriched {enriched} timelines.")


# ============================================================================
# Action 5 & 6: LLM Extraction + SQLite Ingestion & DB Re-Sync
# ============================================================================
def run_extraction_pipeline(
    *,
    input_path: Path = RAW_DIR,
    provider: str = "auto",
    model: Optional[str] = None,
    min_score: int = 20,
    limit: int = 25,
    require_all4: bool = False,
    force: bool = False,
    dry_run: bool = False,
) -> None:
    load_dotenv_if_present(ROOT / ".env")
    extracted_dir = ROOT / "data" / "extracted"
    rejected_dir = extracted_dir / "rejected"
    manifest_path = extracted_dir / "_extraction_manifest.json"
    manifest = load_manifest(manifest_path)

    candidates = collect_raw_candidates(input_path, min_score=min_score, require_all4=require_all4)
    pending = [c for c in candidates if force or c["key"] not in manifest["processed"]][:limit]

    if dry_run or not pending:
        tbl = Table(
            title=f"Pending LLM Extraction Queue ({len(pending)} shown / {len(candidates)} total candidates ≥ score {min_score})",
            box=box.SIMPLE_HEAD,
            expand=True,
        )
        tbl.add_column("#", justify="right", style="dim")
        tbl.add_column("Platform", style="cyan")
        tbl.add_column("Author / URL", style="bold white", overflow="fold")
        tbl.add_column("Score", justify="right", style="green")
        tbl.add_column("All-4", justify="center")
        tbl.add_column("~Tokens", justify="right")
        tbl.add_column("Raw File", style="dim")
        for i, c in enumerate(pending, 1):
            lbl = f"u/{c['author']}" if c["author"] else (c["urls"][0][:52] if c["urls"] else c["key"])
            tbl.add_row(
                str(i),
                c["platform"],
                lbl,
                str(c["score"]),
                "[green]YES[/green]" if c["all4_hint"] else "no",
                f"{len(c['prompt']) // 4:,}",
                c["raw_file"],
            )
        console.print(tbl)
        if not pending:
            console.print("[yellow]No unextracted candidates match the filter (use --force to re-extract).[/yellow]")
        return

    try:
        client = LLMClient(provider=provider, model=model)
    except Exception as exc:
        console.print(f"[bold red]LLM configuration error:[/bold red] {exc}")
        console.print("[dim]Tip: Set GEMINI_API_KEY / OPENAI_API_KEY / ANTHROPIC_API_KEY in .env, or pass --provider ollama.[/dim]")
        return

    console.print(f"[bold cyan]Extracting {len(pending)} candidates[/bold cyan] via provider=[bold]{client.provider}[/bold], model=[bold]{client.model}[/bold]...")
    conn = init_database(ROOT / "data" / "ivf_cycles.db", ROOT / "schema" / "init_db.sql")

    total_passed = 0
    total_rejected = 0
    try:
        for idx, cand in enumerate(pending, 1):
            lbl = f"u/{cand['author']}" if cand["author"] else (cand["urls"][0][:55] if cand["urls"] else cand["key"])
            console.print(f"[{idx}/{len(pending)}] Extracting [bold]{lbl}[/bold] (score={cand['score']})...")
            try:
                llm_out = client.extract_cycles_json(cand["prompt"])
            except Exception as exc:
                console.print(f"  [red]✗ LLM error:[/red] {exc}")
                continue

            raw_cycles = llm_out.get("cycles") or []
            saved_ids, passed_ids = [], []
            for c_idx, rc in enumerate(raw_cycles, 1):
                if not isinstance(rc, dict):
                    continue
                record = normalize_extracted_cycle(
                    raw_cycle=rc,
                    default_platform=cand["platform"],
                    default_subforum=cand["subforum"],
                    default_author=cand["author"],
                    fallback_urls=cand["urls"],
                    stitched_count=cand["stitched_count"],
                    cycle_idx=c_idx,
                )
                out_path, passed = write_cycle_file(record, extracted_dir, rejected_dir)
                saved_ids.append(record["case_id"])
                gate = record["completeness_gate"]
                if passed:
                    total_passed += 1
                    passed_ids.append(record["case_id"])
                    upsert_cycle_record(conn, record, require_gate_pass=True)
                    console.print(f"  [bold green]✓ PASS[/bold green] {record['case_id']} (scans={gate['follicle_scan_checkpoints']})")
                else:
                    total_rejected += 1
                    console.print(f"  [yellow]○ REJECTED[/yellow] {record['case_id']} (missing={gate['missing_or_partial_fields']})")

            manifest["processed"][cand["key"]] = {
                "processed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "provider": client.provider,
                "model": client.model,
                "extracted_case_ids": saved_ids,
                "passed_case_ids": passed_ids,
            }
            save_manifest(manifest_path, manifest)
            if idx < len(pending):
                time.sleep(0.8)
    except KeyboardInterrupt:
        console.print("\n[yellow]Extraction stopped by user — manifest & SQLite updated for all completed items.[/yellow]")
    finally:
        conn.close()

    ensure_saturation_spreadsheet_initialized()
    console.print(
        f"[bold green]Extraction complete:[/bold green] {total_passed} new gate-passing cycles loaded into ivf_cycles.db "
        f"({total_rejected} moved to rejected/, saturation spreadsheet refreshed)."
    )


def sync_extracted_jsons_to_sqlite(include_personal: bool = False) -> None:
    conn = init_database(ROOT / "data" / "ivf_cycles.db", ROOT / "schema" / "init_db.sql")
    files: List[Path] = []
    if include_personal:
        personal_dir = ROOT / "my_data"
        if personal_dir.exists():
            files.extend(sorted(personal_dir.glob("*.json")))
    if EXTRACTED_DIR.exists():
        files.extend(p for p in sorted(EXTRACTED_DIR.glob("*.json")) if not p.name.startswith("_"))
    passed = 0
    rejected = 0
    for jf in files:
        rec = json.loads(jf.read_text(encoding="utf-8"))
        ok, _ = upsert_cycle_record(conn, rec, require_gate_pass=True)
        if ok:
            passed += 1
        else:
            rejected += 1
    conn.close()
    ensure_saturation_spreadsheet_initialized()
    console.print(
        f"[bold green]SQLite sync complete:[/bold green] {passed} gate-passing JSON records upserted into data/ivf_cycles.db "
        f"({rejected} skipped; crawl_saturation_log.xlsx refreshed)."
    )


def render_saturation_report(tail_rows: int = 18) -> None:
    csv_path, xlsx_path, rows = ensure_saturation_spreadsheet_initialized()
    kpis = compute_saturation_kpis(rows)

    kpi_panel = (
        f"[bold]Spreadsheet Files:[/bold] [cyan]{xlsx_path.relative_to(ROOT)}[/cyan]  &  [cyan]{csv_path.relative_to(ROOT)}[/cyan]\n"
        f"[bold]Cumulative Crawled Time:[/bold] {kpis['total_hours']:.2f} hours across {kpis['total_runs']} logged waves/runs\n"
        f"[bold]Cumulative Yield:[/bold] {kpis['total_raw']} raw timelines  |  [green]{kpis['total_all4']} all-4 candidates[/green]  |  "
        f"[bold bright_green]{kpis['total_db']} external DB entries[/bold bright_green]\n"
        f"[bold]Discovery Velocity (All-4 / Hour):[/bold] Initial 1st-Hr = [bold]{kpis['early_all4_per_hr']:.1f}/hr[/bold]  ->  "
        f"Recent Last-Hr = [bold]{kpis['recent_all4_per_hr']:.1f}/hr[/bold]  "
        f"(Marginal Retention = [bold yellow]{kpis['retention_pct']:.1f}%[/bold yellow])\n"
        f"[bold]Diagnosis:[/bold] {kpis['overall_verdict']}"
    )
    console.print(Panel(kpi_panel, title="[bold bright_cyan]Crawled Hours vs. New Entries — Saturation Analysis[/bold bright_cyan]", border_style="bright_blue"))

    tbl = Table(
        title=f"Recent Crawl Log Rows (Last {min(tail_rows, len(rows))} of {len(rows)} Runs — Full Log & Charts in crawl_saturation_log.xlsx)",
        box=box.SIMPLE_HEAD,
        expand=True,
    )
    tbl.add_column("Run#", justify="right", style="dim")
    tbl.add_column("Finished (UTC)", style="dim", no_wrap=True)
    tbl.add_column("Wave / Query", overflow="fold")
    tbl.add_column("Hrs", justify="right")
    tbl.add_column("Cum Hrs", justify="right", style="cyan")
    tbl.add_column("Seen%", justify="right")
    tbl.add_column("+Raw (Cum)", justify="right")
    tbl.add_column("+All4 (Cum)", justify="right", style="green")
    tbl.add_column("+DB (Cum)", justify="right", style="bold bright_green")
    tbl.add_column("Roll All4/Hr", justify="right", style="yellow")
    tbl.add_column("Saturation Status")

    for r in rows[-tail_rows:]:
        st = str(r["saturation_status"])
        if st.startswith("Healthy"):
            st_fmt = f"[green]{st}[/green]"
        elif st.startswith("Slowing"):
            st_fmt = f"[yellow]{st}[/yellow]"
        elif st.startswith("Approaching"):
            st_fmt = f"[dark_orange]{st}[/dark_orange]"
        else:
            st_fmt = f"[red]{st}[/red]"
        ov = f"{r['seen_overlap_pct']}%" if r.get("seen_overlap_pct") != "" else "-"
        tbl.add_row(
            str(r["run_id"]),
            str(r["finished_at_utc"])[5:16].replace("T", " "),
            str(r["wave_or_query"])[:32],
            f"{float(r['crawl_hours']):.2f}",
            f"{float(r['cumulative_crawl_hours']):.2f}",
            ov,
            f"+{r['new_raw_timelines']} ({r['cumulative_raw_timelines']})",
            f"+{r['new_all4_candidates']} ({r['cumulative_all4_candidates']})",
            f"+{r['new_db_entries']} ({r['cumulative_db_entries']})",
            f"{float(r['rolling_3run_all4_per_hour']):.1f}",
            st_fmt,
        )
    console.print(tbl)


# ============================================================================
# Interactive Terminal Menu Loop
# ============================================================================
def run_interactive_app() -> None:
    while True:
        console.print()
        render_status_dashboard(min_score=20, show_recent=False)

        menu = Table(box=box.SIMPLE, show_header=False, padding=(0, 2))
        menu.add_column("Key", style="bold bright_cyan", width=6)
        menu.add_column("Action", style="white")
        menu.add_row("\\[1]", "Timed Continuous Crawl (All IVF Profiles or Specific Wave — with live timer & Ctrl+C save)")
        menu.add_row("\\[2]", "Targeted Search Crawl (Custom Subreddits + Keywords OR Built-in Presets)")
        menu.add_row("\\[3]", "Fetch & Stitch a Single URL or Reddit Author (Post URL, u/handle, or Forum/Blog URL)")
        menu.add_row("\\[4]", "Backfill Euploid & Live-Birth Follow-Ups on Existing Entries")
        menu.add_row("\\[5]", "LLM Extraction & SQLite Ingestion Queue (Preview Dry-Run or Extract Pending)")
        menu.add_row("\\[6]", "Inspect Recent Database Cycles & Re-Sync Extracted JSONs -> SQLite")
        menu.add_row("\\[7]", "View Crawl Saturation Log & Refresh Excel/CSV Spreadsheet (Hours vs. New Entries)")
        menu.add_row("\\[q]", "Quit")

        console.print(Panel(menu, title="[bold]Select an Action[/bold]", border_style="cyan"))
        choice = Prompt.ask("Action", choices=["1", "2", "3", "4", "5", "6", "7", "q"], default="1").strip().lower()

        if choice == "q":
            console.print("[cyan]Goodbye![/cyan]")
            break

        if choice == "1":
            dur_str = Prompt.ask("Crawl duration (e.g. 15m, 45m, 2h, 3h)", default="20m")
            try:
                dur_sec = parse_duration_to_seconds(dur_str)
            except ValueError as exc:
                console.print(f"[red]{exc}[/red]")
                continue

            wave_tbl = Table(title="Available Crawl Waves", box=box.SIMPLE_HEAD)
            wave_tbl.add_column("#", justify="right", style="cyan")
            wave_tbl.add_column("Wave Name", style="white")
            wave_tbl.add_column("Sample Subreddits / Focus", style="dim")
            for idx, w in enumerate(WAVES, 1):
                subs = ", ".join(sorted({f"r/{s}" for s, _ in w.get("reddit_posts", [])}))
                wave_tbl.add_row(str(idx), w["name"], subs)
            console.print(wave_tbl)

            w_filter = Prompt.ask("Wave filter ('all', wave numbers like '2,3', or keyword like 'dor')", default="all")
            per_wave = IntPrompt.ask("Max stitched authors per wave pass", default=10)
            auto_ext = Confirm.ask("Run automated LLM extraction into SQLite right after crawl?", default=False)

            try:
                written = run_continuous_crawl_session(
                    duration_seconds=dur_sec,
                    wave_filter=w_filter,
                    authors_per_wave=per_wave,
                )
            except ValueError as exc:
                console.print(f"[red]{exc}[/red]")
                continue

            if auto_ext and written:
                for wf in written:
                    run_extraction_pipeline(input_path=wf, provider="auto", min_score=20, limit=50)

        elif choice == "2":
            mode = Prompt.ask("Search mode", choices=["custom", "preset"], default="custom")
            if mode == "preset":
                preset_name = Prompt.ask(
                    "Preset",
                    choices=["outcomes_cohort", "cycle2_levers", "live_birth_cohort", "general"],
                    default="outcomes_cohort",
                )
                max_st = IntPrompt.ask("Max authors to stitch", default=15)
                b_date = Prompt.ask("Optional upper date YYYY-MM-DD (blank for latest)", default="").strip() or None
                out_f = run_custom_or_preset_crawl(preset=preset_name, max_stitch=max_st, before_date=b_date)
            else:
                subs_raw = Prompt.ask("Subreddits (comma-separated)", default="IVF,infertility,DOR")
                q_raw = Prompt.ask("Search keywords/phrases (comma-separated)", default="stim day,follicles")
                max_st = IntPrompt.ask("Max authors to stitch", default=10)
                b_date = Prompt.ask("Optional upper date YYYY-MM-DD (blank for latest)", default="").strip() or None
                out_f = run_custom_or_preset_crawl(
                    subreddits=[s.strip() for s in subs_raw.split(",")],
                    queries=[q.strip() for q in q_raw.split(",")],
                    max_stitch=max_st,
                    before_date=b_date,
                )
            if out_f and Confirm.ask("Extract newly crawled candidates into SQLite via LLM now?", default=False):
                run_extraction_pipeline(input_path=out_f, provider="auto", min_score=18, limit=max_st + 5)

        elif choice == "3":
            target = Prompt.ask("Paste Reddit post URL, u/username, or Forum/Blog URL").strip()
            if not target:
                continue
            try:
                out_f = fetch_single_target(target)
            except ValueError as exc:
                console.print(f"[red]{exc}[/red]")
                continue
            if out_f and Confirm.ask("Run LLM extraction on manual_captures.json into SQLite now?", default=False):
                run_extraction_pipeline(input_path=out_f, provider="auto", min_score=10, limit=5, force=True)

        elif choice == "4":
            lim = IntPrompt.ask("Max authors to check for new follow-ups", default=30)
            f_days = IntPrompt.ask("Follow-up horizon (days post-cycle)", default=600)
            run_backfill_with_limit(followup_days=f_days, max_authors=lim)

        elif choice == "5":
            min_sc = IntPrompt.ask("Minimum granularity pre-score", default=20)
            lim = IntPrompt.ask("Batch size limit", default=25)
            run_extraction_pipeline(min_score=min_sc, limit=lim, dry_run=True)
            if Confirm.ask("Proceed with live LLM extraction & SQLite ingestion for this queue?", default=False):
                prov = Prompt.ask("LLM provider", choices=["auto", "gemini", "openai", "anthropic", "ollama"], default="auto")
                mod = Prompt.ask("Model override (leave blank for provider default)", default="").strip() or None
                run_extraction_pipeline(provider=prov, model=mod, min_score=min_sc, limit=lim, dry_run=False)

        elif choice == "6":
            render_status_dashboard(min_score=20, show_recent=True)
            if Confirm.ask("Re-sync all JSON files in data/extracted/ into data/ivf_cycles.db?", default=False):
                sync_extracted_jsons_to_sqlite()

        elif choice == "7":
            render_saturation_report(tail_rows=25)


# ============================================================================
# CLI Entrypoint
# ============================================================================
def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="crawl",
        description="Interactive Terminal App & CLI for IVF Longitudinal Data Crawling & Extraction.",
    )
    sub = parser.add_subparsers(dest="command")

    # status
    p_stat = sub.add_parser("status", help="Show SQLite database & raw crawl queue dashboard.")
    p_stat.add_argument("--min-score", type=int, default=20, help="Score threshold for pending queue count (default: 20).")

    # run (timed continuous crawl)
    p_run = sub.add_parser("run", help="Run timed multi-wave crawl with live terminal progress & Ctrl+C checkpointing.")
    p_run.add_argument("-d", "--duration", type=str, default="30m", help="Crawl duration, e.g. '20m', '1.5h', '90s', '3h' (default: 30m).")
    p_run.add_argument("-w", "--wave", type=str, default="all", help="Wave filter: 'all', wave index '1..12', or keyword like 'dor', 'pcos' (default: all).")
    p_run.add_argument("--authors-per-wave", type=int, default=10, help="Max stitched authors per wave pass (default: 10).")
    p_run.add_argument("--followup-days", type=int, default=600, help="Outcome follow-up horizon in days (default: 600).")
    p_run.add_argument("--extract", action="store_true", help="Automatically run LLM extraction + DB upsert on newly crawled files.")
    p_run.add_argument("--provider", choices=["auto", "gemini", "openai", "anthropic", "ollama"], default="auto")

    # custom
    p_cust = sub.add_parser("custom", help="Crawl specific subreddits & search phrases.")
    p_cust.add_argument("-s", "--subreddits", type=str, default="IVF,infertility", help="Comma-separated subreddits (default: IVF,infertility).")
    p_cust.add_argument("-q", "--query", type=str, required=True, help="Comma-separated search keyword(s), e.g. 'omnitrope,dual trigger'.")
    p_cust.add_argument("-n", "--max-stitch", type=int, default=10, help="Max novel authors to stitch (default: 10).")
    p_cust.add_argument("--before-date", type=str, default=None, help="Optional YYYY-MM-DD upper bound.")
    p_cust.add_argument("--extract", action="store_true", help="Run LLM extraction after crawl.")
    p_cust.add_argument("--provider", choices=["auto", "gemini", "openai", "anthropic", "ollama"], default="auto")

    # preset
    p_pre = sub.add_parser("preset", help="Run a built-in query preset crawl.")
    p_pre.add_argument("--name", choices=["outcomes_cohort", "cycle2_levers", "live_birth_cohort", "general"], default="outcomes_cohort")
    p_pre.add_argument("-n", "--max-stitch", type=int, default=15, help="Max novel authors to stitch (default: 15).")
    p_pre.add_argument("--before-date", type=str, default=None, help="Optional YYYY-MM-DD upper bound.")
    p_pre.add_argument("--rescan-existing", action="store_true", help="Re-stitch even if author is already cached.")
    p_pre.add_argument("--extract", action="store_true", help="Run LLM extraction after crawl.")
    p_pre.add_argument("--provider", choices=["auto", "gemini", "openai", "anthropic", "ollama"], default="auto")

    # fetch
    p_fetch = sub.add_parser("fetch", help="Fetch & stitch a single Reddit URL, u/username, or Forum/Blog URL.")
    p_fetch.add_argument("target", type=str, help="Reddit URL, u/username, or web URL.")
    p_fetch.add_argument("--followup-days", type=int, default=600)
    p_fetch.add_argument("--extract", action="store_true", help="Immediately extract into SQLite via LLM.")
    p_fetch.add_argument("--provider", choices=["auto", "gemini", "openai", "anthropic", "ollama"], default="auto")

    # backfill
    p_bf = sub.add_parser("backfill", help="Check existing authors for new PGT-A euploid & live-birth updates.")
    p_bf.add_argument("-n", "--limit", type=int, default=40, help="Max authors to check in this pass (default: 40).")
    p_bf.add_argument("--followup-days", type=int, default=600)

    # extract
    p_ext = sub.add_parser("extract", help="Run or preview batch LLM extraction into SQLite.")
    p_ext.add_argument("--input", type=Path, default=RAW_DIR, help="Raw JSON file or directory (default: data/raw).")
    p_ext.add_argument("--provider", choices=["auto", "gemini", "openai", "anthropic", "ollama"], default="auto")
    p_ext.add_argument("--model", type=str, default=None)
    p_ext.add_argument("--min-score", type=int, default=20)
    p_ext.add_argument("-n", "--limit", type=int, default=25)
    p_ext.add_argument("--require-all4", action="store_true")
    p_ext.add_argument("--force", action="store_true")
    p_ext.add_argument("--dry-run", action="store_true")

    # sync-db
    sub.add_parser("sync-db", help="Validate & upsert all data/extracted/*.json files into data/ivf_cycles.db.")

    # saturation
    p_sat = sub.add_parser(
        "saturation",
        help="Generate/refresh data/crawl_saturation_log.xlsx & .csv and display saturation metrics.",
    )
    p_sat.add_argument("-n", "--tail", type=int, default=20, help="Number of recent runs to print in terminal (default: 20).")

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if not args.command:
        try:
            run_interactive_app()
        except KeyboardInterrupt:
            console.print("\n[cyan]Exited crawler app.[/cyan]")
        return 0

    if args.command == "status":
        render_status_dashboard(min_score=args.min_score, show_recent=True)
        return 0

    if args.command == "run":
        try:
            dur_sec = parse_duration_to_seconds(args.duration)
            written = run_continuous_crawl_session(
                duration_seconds=dur_sec,
                wave_filter=args.wave,
                authors_per_wave=args.authors_per_wave,
                followup_days=args.followup_days,
            )
        except ValueError as exc:
            console.print(f"[bold red]Error:[/bold red] {exc}")
            return 2
        if args.extract and written:
            for wf in written:
                run_extraction_pipeline(input_path=wf, provider=args.provider, min_score=20, limit=50)
        return 0

    if args.command == "custom":
        out_f = run_custom_or_preset_crawl(
            subreddits=[s.strip() for s in args.subreddits.split(",")],
            queries=[q.strip() for q in args.query.split(",")],
            max_stitch=args.max_stitch,
            before_date=args.before_date,
        )
        if args.extract and out_f:
            run_extraction_pipeline(input_path=out_f, provider=args.provider, min_score=18, limit=args.max_stitch + 5)
        return 0

    if args.command == "preset":
        out_f = run_custom_or_preset_crawl(
            preset=args.name,
            max_stitch=args.max_stitch,
            before_date=args.before_date,
            rescan_existing=args.rescan_existing,
        )
        if args.extract and out_f:
            run_extraction_pipeline(input_path=out_f, provider=args.provider, min_score=20, limit=args.max_stitch + 5)
        return 0

    if args.command == "fetch":
        try:
            out_f = fetch_single_target(args.target, followup_days=args.followup_days)
        except ValueError as exc:
            console.print(f"[bold red]Error:[/bold red] {exc}")
            return 2
        if args.extract and out_f:
            run_extraction_pipeline(input_path=out_f, provider=args.provider, min_score=10, limit=5, force=True)
        return 0

    if args.command == "backfill":
        run_backfill_with_limit(followup_days=args.followup_days, max_authors=args.limit)
        return 0

    if args.command == "extract":
        run_extraction_pipeline(
            input_path=args.input,
            provider=args.provider,
            model=args.model,
            min_score=args.min_score,
            limit=args.limit,
            require_all4=args.require_all4,
            force=args.force,
            dry_run=args.dry_run,
        )
        return 0

    if args.command == "sync-db":
        sync_extracted_jsons_to_sqlite()
        return 0

    if args.command == "saturation":
        render_saturation_report(tail_rows=args.tail)
        return 0

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
