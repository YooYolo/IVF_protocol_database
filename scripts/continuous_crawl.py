#!/usr/bin/env python3
"""Continuous multi-wave longitudinal IVF web crawler (`--duration-seconds`).

Crawls longitudinal IVF cases across ALL patient ages, AMH/AFC ovarian reserve profiles,
diagnoses, and stimulation protocols (unrestricted by any baseline similarity filter),
saving incremental checkpoints (`data/raw/continuous_wave_<NN>.json`) and live progress
(`data/raw/continuous_crawl_status.json`) until the wall-clock timer expires.
"""

import argparse
import json
import re
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
sys.path.insert(0, str(SCRIPT_DIR.parent / "src"))

from ivf_db.saturation_logger import log_crawl_run_to_spreadsheet  # noqa: E402
from pilot_crawl import (  # noqa: E402
    ARCTIC_BASE,
    BROWSER_UA,
    RAW_DIR,
    curl_get_json_with_retry,
    fetch_multipage_forum_text,
    score_granularity,
    stitch_author_window,
)


WAVES: List[Dict[str, Any]] = [
    {
        "name": "general_stim_logs_early_mid",
        "reddit_posts": [
            ("IVF", "stim day 5"),
            ("IVF", "stim day 7"),
            ("IVF", "stim day 9"),
            ("infertility", "follicle sizes"),
        ],
        "reddit_comments": [
            ("infertility", "stim day 5"),
            ("infertility", "stim day 7"),
        ],
        "web_queries": [
            'site:community.babycenter.com "stim day 5" "stim day" follicles estradiol',
            'site:whattoexpect.com "stim day" follicles estradiol retrieved mature',
        ],
    },
    {
        "name": "dor_low_amh_flare_mini_ivf",
        "reddit_posts": [
            ("DOR", "stim day"),
            ("DOR", "follicles"),
            ("IVF", "microdose lupron"),
            ("IVF", "mini ivf"),
        ],
        "reddit_comments": [
            ("DOR", "menopur"),
            ("infertility", "microdose lupron"),
        ],
        "web_queries": [
            'ivf "low amh" "stim day" follicles estradiol retrieved mature blog',
            'site:inspire.com "microdose lupron" OR "low amh" "stim day" follicles',
        ],
    },
    {
        "name": "pcos_high_afc_stepdown",
        "reddit_posts": [
            ("IVF", "cabergoline"),
            ("IVF", "high afc"),
            ("PCOSandPregnant", "stim"),
            ("IVF", "step down"),
        ],
        "reddit_comments": [
            ("infertility", "cabergoline"),
            ("IVF", "pcos follicles mm"),
        ],
        "web_queries": [
            'ivf pcos "stim day" follicles estradiol lupron retrieved mature',
            'site:community.babycenter.com pcos "stim day" follicles estradiol retrieved',
        ],
    },
    {
        "name": "egg_freezing_cohorts",
        "reddit_posts": [
            ("eggfreezing", "stim day"),
            ("eggfreezing", "follicle"),
            ("eggfreezing", "menopur"),
            ("eggfreezing", "estradiol"),
        ],
        "reddit_comments": [
            ("eggfreezing", "retrieved mature"),
        ],
        "web_queries": [
            '"egg freezing" "stim day 1" "stim day" follicles estradiol mature blog',
        ],
    },
    {
        "name": "long_lupron_ppos_duostim",
        "reddit_posts": [
            ("IVF", "long lupron"),
            ("IVF", "provera"),
            ("IVF", "ppos"),
            ("IVF", "duostim"),
        ],
        "reddit_comments": [
            ("infertility", "long lupron"),
            ("infertility", "luteal start"),
        ],
        "web_queries": [
            'ivf "long lupron" "stim day" follicles estradiol retrieved mature',
            'ivf "duostim" OR "luteal phase stim" "stim day" follicles retrieved',
        ],
    },
    {
        "name": "international_protocols_pergoveris_rekovelle",
        "reddit_posts": [
            ("IVF", "pergoveris"),
            ("IVF", "rekovelle"),
            ("IVF", "puregon"),
            ("IVF", "fyremadel"),
        ],
        "reddit_comments": [
            ("infertility", "pergoveris"),
            ("IVF", "ovitrelle"),
        ],
        "web_queries": [
            'ivf pergoveris OR rekovelle "stim day" follicles retrieved mature',
            'ivf puregon OR bemfola "stim day" follicles retrieved mature',
        ],
    },
    {
        "name": "omnitrope_adjuvants_multi_er",
        "reddit_posts": [
            ("IVF", "saizen"),
            ("IVF", "zymot"),
            ("IVF", "calcium ionophore"),
            ("IVF", "clomid"),
        ],
        "reddit_comments": [
            ("infertility", "omnitrope"),
            ("infertility", "clomid gonal"),
        ],
        "web_queries": [
            'ivf omnitrope "stim day" follicles estradiol retrieved euploid blog',
        ],
    },
    {
        "name": "pgta_pgtm_pgtsr_genetics",
        "reddit_posts": [
            ("IVF", "pgt-m"),
            ("IVF", "balanced translocation"),
            ("AskEmbryologists", "stim day"),
            ("IVF", "euploid"),
        ],
        "reddit_comments": [
            ("infertility", "pgt-m"),
            ("IVF", "stim day 10"),
        ],
        "web_queries": [
            'ivf "pgt-m" "stim day" follicles retrieved mature blastocyst blog',
            'site:whattoexpect.com "pgt" "stim day" follicles estradiol blast',
        ],
    },
    {
        "name": "mfi_endo_rpl_diagnoses",
        "reddit_posts": [
            ("TTCEndo", "stim"),
            ("IVF", "adenomyosis"),
            ("IVF", "letrozole"),
            ("secondaryinfertility", "stim"),
        ],
        "reddit_comments": [
            ("infertility", "letrozole gonal"),
            ("infertility", "stim day 9"),
        ],
        "web_queries": [
            'ivf endometriosis "stim day" follicles estradiol retrieved mature blog',
        ],
    },
    {
        "name": "age_40_plus_and_smbc_queerception",
        "reddit_posts": [
            ("SingleMothersByChoice", "stim"),
            ("queerception", "follicles"),
            ("IVF", "41 amh"),
            ("IVF", "42 amh"),
        ],
        "reddit_comments": [
            ("SingleMothersByChoice", "follicles"),
            ("infertility", "stim day 11"),
        ],
        "web_queries": [
            'ivf "over 40" OR "at 41" OR "at 42" "stim day" follicles estradiol retrieved',
        ],
    },
    {
        "name": "graduation_and_live_birth_followups",
        "reddit_posts": [
            ("IVFpositivity", "follicles"),
            ("IVFAfterSuccess", "retrieval"),
            ("InfertilityBabies", "stim"),
            ("WhatWorkedForMe", "menopur"),
        ],
        "reddit_comments": [
            ("InfertilityBabies", "follicles"),
            ("WhatWorkedForMe", "gonal"),
        ],
        "web_queries": [
            'ivf "stim day 1" "stim day 8" follicles estradiol "live birth" OR "weeks pregnant"',
        ],
    },
    {
        "name": "deep_treatment_threads_late_stim",
        "reddit_posts": [
            ("IVF", "stim day 11"),
            ("IVF", "stim day 12"),
            ("IVF", "right ovary"),
            ("IVF", "pregnyl"),
        ],
        "reddit_comments": [
            ("infertility", "stim day 10"),
            ("infertility", "stim day 12"),
            ("infertility", "trigger tonight"),
            ("IVF", "right ovary"),
        ],
        "web_queries": [
            'site:community.babycenter.com "stim day 8" "stim day 10" follicles estradiol',
            'site:inspire.com "stim day 6" OR "stim day 8" follicles estradiol retrieved',
        ],
    },
]


def unrestricted_rank_score(metrics: Dict[str, Any]) -> int:
    """Rank purely on longitudinal clinical granularity + outcome signals, with NO bias
    toward any specific age, AMH, or AFC range."""
    base = int(metrics.get("granularity_score", 0))
    outcome_bonus = (6 if metrics.get("has_euploid") else 0) + (
        8 if metrics.get("has_live_birth") else 0
    )
    all4_bonus = 10 if metrics.get("all_four_axes") else 0
    return base + outcome_bonus + all4_bonus


def load_seen_authors_and_urls(raw_dir: Path) -> Tuple[Set[str], Set[str]]:
    authors: Set[str] = set()
    urls: Set[str] = set()
    if not raw_dir.exists():
        return authors, urls
    for p in raw_dir.glob("*.json"):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(d, dict):
            continue
        for item in d.get("reddit_stitched") or []:
            if item.get("author"):
                authors.add(str(item["author"]))
        for b in d.get("blogs") or []:
            if b.get("url"):
                urls.add(str(b["url"]))
    return authors, urls


def discover_wave_reddit_seeds(
    wave: Dict[str, Any],
    seen_authors: Set[str],
    deadline_ts: float,
    sleep_sec: float = 1.8,
) -> List[Dict[str, Any]]:
    seeds: List[Dict[str, Any]] = []
    seen_ids: Set[str] = set()

    for sub, phrase in wave.get("reddit_posts", []):
        if time.time() >= deadline_ts:
            break
        is_title = phrase.startswith("title:")
        clean = phrase[6:] if is_title else phrase
        q: Dict[str, Any] = {"subreddit": sub, "limit": 100, "sort": "desc"}
        q["title" if is_title else "selftext"] = clean
        url = f"{ARCTIC_BASE}/api/posts/search?{urllib.parse.urlencode(q)}"
        print(f"  [Seed Posts] r/{sub} '{phrase}'")
        resp = curl_get_json_with_retry(url, timeout=25)
        items = (resp or {}).get("data") or [] if isinstance(resp, dict) else []
        for d in items:
            author = d.get("author")
            pid = d.get("id")
            selftext = d.get("selftext") or ""
            title = d.get("title") or ""
            if (
                not author
                or author in ("[deleted]", "AutoModerator")
                or author in seen_authors
                or not pid
                or pid in seen_ids
                or len(selftext) < 180
            ):
                continue
            seen_ids.add(pid)
            m = score_granularity(f"{title}\n\n{selftext}")
            m["unrestricted_score"] = unrestricted_rank_score(m)
            min_g = 9 if sub.lower() in ("dor", "eggfreezing", "infertilitybabies", "whatworkedforme", "ivfaftersuccess", "ivfpositivity") else 12
            if m["granularity_score"] >= min_g:
                permalink = d.get("permalink") or f"/r/{sub}/comments/{pid}/"
                seeds.append(
                    {
                        "id": pid,
                        "kind": "post",
                        "subreddit": d.get("subreddit", sub),
                        "author": author,
                        "created_utc": d.get("created_utc") or 0,
                        "title": title,
                        "body": selftext,
                        "url": f"https://www.reddit.com{permalink}",
                        "metrics": m,
                    }
                )
        time.sleep(sleep_sec)

    for sub, phrase in wave.get("reddit_comments", []):
        if time.time() >= deadline_ts:
            break
        q = {"subreddit": sub, "body": phrase, "limit": 100, "sort": "desc"}
        url = f"{ARCTIC_BASE}/api/comments/search?{urllib.parse.urlencode(q)}"
        print(f"  [Seed Comments] r/{sub} '{phrase}'")
        resp = curl_get_json_with_retry(url, timeout=25)
        items = (resp or {}).get("data") or [] if isinstance(resp, dict) else []
        for d in items:
            author = d.get("author")
            cid = d.get("id")
            body = d.get("body") or ""
            if (
                not author
                or author in ("[deleted]", "AutoModerator")
                or author in seen_authors
                or not cid
                or cid in seen_ids
                or len(body) < 150
            ):
                continue
            seen_ids.add(cid)
            m = score_granularity(body)
            m["unrestricted_score"] = unrestricted_rank_score(m)
            if m["granularity_score"] >= 11:
                link_id = (d.get("link_id") or "").replace("t3_", "")
                permalink = d.get("permalink") or f"/r/{sub}/comments/{link_id}/_/{cid}/"
                seeds.append(
                    {
                        "id": cid,
                        "kind": "comment",
                        "subreddit": d.get("subreddit", sub),
                        "author": author,
                        "created_utc": d.get("created_utc") or 0,
                        "title": "",
                        "body": body,
                        "url": f"https://www.reddit.com{permalink}",
                        "metrics": m,
                    }
                )
        time.sleep(sleep_sec)

    seeds.sort(
        key=lambda x: (
            1
            if (
                x["metrics"]["has_follicle_tracking"]
                or x["metrics"]["mm_mentions"] >= 2
                or x["metrics"]["size_lists"] >= 1
            )
            else 0,
            x["metrics"]["unrestricted_score"],
        ),
        reverse=True,
    )
    return seeds


def crawl_wave_blogs(
    queries: List[str],
    seen_urls: Set[str],
    deadline_ts: float,
) -> List[Dict[str, Any]]:
    discovered: List[str] = []
    for q in queries:
        if time.time() >= deadline_ts:
            break
        print(f"  [Web Search] {q}")
        cmd = [
            "/usr/bin/curl",
            "-sSL",
            "--max-time",
            "15",
            "-X",
            "POST",
            "-H",
            f"User-Agent: {BROWSER_UA}",
            "-H",
            "Referer: https://lite.duckduckgo.com/",
            "--data-urlencode",
            f"q={q}",
            "https://lite.duckduckgo.com/lite/",
        ]
        res = subprocess.run(cmd, capture_output=True, text=True)
        page = res.stdout or ""
        for href in re.findall(r'href="(https?://[^"]+)"', page):
            if any(
                skip in href
                for skip in ("duckduckgo.com", "reddit.com", "google.com", "bing.com")
            ):
                continue
            if href not in seen_urls:
                seen_urls.add(href)
                discovered.append(href)
        time.sleep(1.5)

    blogs: List[Dict[str, Any]] = []
    for u in discovered[:16]:
        if time.time() >= deadline_ts:
            break
        txt = fetch_multipage_forum_text(u, max_pages=3)
        if len(txt) < 600:
            continue
        m = score_granularity(txt)
        m["unrestricted_score"] = unrestricted_rank_score(m)
        if m["granularity_score"] >= 14:
            print(
                f"    [Forum/Blog] score={m['unrestricted_score']:>2} all4={str(m['all_four_axes']):<5} "
                f"eup={str(m['has_euploid']):<5} lb={str(m['has_live_birth']):<5} {u[:62]}"
            )
            blogs.append(
                {
                    "url": u,
                    "text_length": len(txt),
                    "metrics": m,
                    "excerpt_text": txt[:36000],
                }
            )
        time.sleep(0.8)

    blogs.sort(key=lambda b: b["metrics"].get("unrestricted_score", 0), reverse=True)
    return blogs


def write_status(
    status_path: Path,
    started_ts: float,
    deadline_ts: float,
    wave_idx: int,
    wave_name: str,
    total_stitched: int,
    total_all4: int,
    total_blogs: int,
    state: str,
) -> None:
    now = time.time()
    payload = {
        "state": state,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started_ts)),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "elapsed_minutes": round((now - started_ts) / 60.0, 1),
        "remaining_minutes": round(max(0.0, deadline_ts - now) / 60.0, 1),
        "current_wave_index": wave_idx,
        "current_wave_name": wave_name,
        "total_waves_defined": len(WAVES),
        "newly_stitched_authors": total_stitched,
        "newly_stitched_all4": total_all4,
        "newly_fetched_blogs": total_blogs,
    }
    status_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Continuous unrestricted longitudinal IVF crawler with wall-clock deadline."
    )
    parser.add_argument(
        "--duration-seconds",
        type=int,
        default=10620,
        help="Maximum wall-clock crawl duration in seconds (default: 10620 = ~2h57m).",
    )
    parser.add_argument(
        "--authors-per-wave",
        type=int,
        default=10,
        help="Max distinct Reddit authors to stitch per wave before advancing (default: 10).",
    )
    parser.add_argument(
        "--followup-days",
        type=int,
        default=600,
        help="Post-ER outcome follow-up horizon in days (default: 600).",
    )
    args = parser.parse_args()

    RAW_DIR.mkdir(parents=True, exist_ok=True)
    started_ts = time.time()
    deadline_ts = started_ts + args.duration_seconds
    status_path = RAW_DIR / "continuous_crawl_status.json"

    seen_authors, seen_urls = load_seen_authors_and_urls(RAW_DIR)
    print(
        f"=== Starting Continuous Unrestricted IVF Crawl ({args.duration_seconds}s budget) ===\n"
        f"Already known authors: {len(seen_authors)} | Already known blog URLs: {len(seen_urls)}"
    )

    total_stitched = 0
    total_all4 = 0
    total_blogs = 0
    pass_num = 0

    while time.time() < deadline_ts:
        pass_num += 1
        effective_per_wave = args.authors_per_wave * pass_num
        progressed_in_pass = False

        for w_idx, wave in enumerate(WAVES, start=1):
            if time.time() >= deadline_ts:
                break

            wave_tag = f"p{pass_num}_w{w_idx:02d}_{wave['name']}"
            out_file = RAW_DIR / f"continuous_{wave_tag}_candidates.json"
            wave_start_ts = time.time()
            print(
                f"\n--- Wave {w_idx}/{len(WAVES)} (Pass {pass_num}): {wave['name']} "
                f"[elapsed={(time.time() - started_ts)/60:.1f}m] ---"
            )
            write_status(
                status_path,
                started_ts,
                deadline_ts,
                w_idx,
                wave_tag,
                total_stitched,
                total_all4,
                total_blogs,
                "running",
            )

            seeds = discover_wave_reddit_seeds(wave, seen_authors, deadline_ts)
            print(f"  -> {len(seeds)} novel candidate seeds discovered in wave")

            wave_stitched: List[Dict[str, Any]] = []
            for s in seeds:
                if time.time() >= deadline_ts:
                    break
                author = s["author"]
                if author in seen_authors:
                    continue
                seen_authors.add(author)
                progressed_in_pass = True

                stitched = stitch_author_window(
                    s,
                    window_days=40,
                    followup_days=args.followup_days,
                    sleep_sec=1.8,
                )
                pm = stitched["post_stitch"]
                pm["unrestricted_score"] = unrestricted_rank_score(pm)
                wave_stitched.append(stitched)
                total_stitched += 1
                if pm.get("all_four_axes"):
                    total_all4 += 1

                print(
                    f"    [Stitch u/{author:<20}] items={stitched['stitched_count']:>3} "
                    f"(+{stitched['outcome_followup_count']:>2} f/u) | "
                    f"uScore={pm['unrestricted_score']:>2} | all4={str(pm['all_four_axes']):<5} | "
                    f"eup={str(pm['has_euploid']):<5} | lb={str(pm['has_live_birth']):<5}"
                )

                checkpoint = {
                    "preset": wave_tag,
                    "unrestricted": True,
                    "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "stitched_authors_tested": len(wave_stitched),
                    "stitched_all4_count": sum(
                        1 for r in wave_stitched if r["post_stitch"]["all_four_axes"]
                    ),
                    "reddit_stitched": wave_stitched,
                    "blogs": [],
                }
                out_file.write_text(json.dumps(checkpoint, indent=2), encoding="utf-8")
                write_status(
                    status_path,
                    started_ts,
                    deadline_ts,
                    w_idx,
                    wave_tag,
                    total_stitched,
                    total_all4,
                    total_blogs,
                    "running",
                )

                if len(wave_stitched) >= effective_per_wave:
                    break

            wave_blogs: List[Dict[str, Any]] = []
            if pass_num == 1 and time.time() < deadline_ts and wave.get("web_queries"):
                wave_blogs = crawl_wave_blogs(wave["web_queries"], seen_urls, deadline_ts)
                total_blogs += len(wave_blogs)
                if wave_blogs:
                    progressed_in_pass = True

            if wave_stitched or wave_blogs:
                final_wave = {
                    "preset": wave_tag,
                    "unrestricted": True,
                    "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "stitched_authors_tested": len(wave_stitched),
                    "stitched_all4_count": sum(
                        1 for r in wave_stitched if r["post_stitch"]["all_four_axes"]
                    ),
                    "reddit_stitched": wave_stitched,
                    "blogs": wave_blogs,
                }
                out_file.write_text(json.dumps(final_wave, indent=2), encoding="utf-8")

            log_crawl_run_to_spreadsheet(
                started_ts=wave_start_ts,
                finished_ts=time.time(),
                crawl_mode="continuous_wave",
                wave_or_query=wave_tag,
                raw_files=[out_file] if (wave_stitched or wave_blogs) else [],
                new_raw_timelines=len(wave_stitched) + len(wave_blogs),
                new_all4_candidates=sum(1 for r in wave_stitched if r["post_stitch"]["all_four_axes"])
                + sum(1 for b in wave_blogs if (b.get("metrics") or {}).get("all_four_axes")),
            )

        if not progressed_in_pass:
            print("All waves exhausted with no additional novel seeds; finishing early.")
            break

    write_status(
        status_path,
        started_ts,
        deadline_ts,
        len(WAVES),
        "completed",
        total_stitched,
        total_all4,
        total_blogs,
        "completed",
    )
    print(
        f"\n=== Continuous Crawl Complete ===\n"
        f"Elapsed: {(time.time() - started_ts)/60:.1f} min | "
        f"New Reddit timelines: {total_stitched} ({total_all4} all-4-axes) | "
        f"New forum/blog pages: {total_blogs}"
    )


if __name__ == "__main__":
    main()
