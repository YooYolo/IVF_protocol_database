#!/usr/bin/env python3
"""Batch LLM extractor: parses stitched raw timelines/blogs in `data/raw/` into
`data/extracted/*.json`, enforces the longitudinal completeness gate, and loads
passing cycles into `data/ivf_cycles.db`.

Examples:
  # Preview candidate queue, clinical timeline pruning, and char/token counts (no API calls)
  python3 scripts/extract_with_llm.py --dry-run

  # Run batch extraction with Gemini (reads GEMINI_API_KEY from env or .env)
  python3 scripts/extract_with_llm.py --provider gemini --min-score 20

  # Run with OpenAI / OpenRouter / local Ollama
  python3 scripts/extract_with_llm.py --provider openai --model gpt-4o-mini
  python3 scripts/extract_with_llm.py --provider ollama --model qwen2.5:14b
"""

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ivf_db.extractor import (  # noqa: E402
    LLMClient,
    filter_reddit_timeline_for_prompt,
    load_dotenv_if_present,
    normalize_extracted_cycle,
    prepare_blog_for_prompt,
)
from ivf_db.pipeline import init_database, upsert_cycle_record  # noqa: E402


def load_manifest(manifest_path: Path) -> Dict[str, Any]:
    if manifest_path.exists():
        try:
            return json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"processed": {}}


def save_manifest(manifest_path: Path, manifest: Dict[str, Any]) -> None:
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")


def collect_raw_candidates(
    input_path: Path, min_score: int, require_all4: bool
) -> List[Dict[str, Any]]:
    """Discover stitched Reddit author timelines and blog/forum pages across `data/raw/`."""
    raw_files = (
        [input_path]
        if input_path.is_file()
        else sorted(input_path.glob("*.json"))
    )

    queue: List[Dict[str, Any]] = []
    seen_keys = set()

    for rf in raw_files:
        try:
            payload = json.loads(rf.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"[warn] Skipping unreadable raw file {rf.name}: {exc}")
            continue

        if not isinstance(payload, dict):
            continue

        # 1. Stitched Reddit timelines (`reddit_stitched` or `reddit_stitched_top`)
        stitched_list = (
            payload.get("reddit_stitched")
            or payload.get("reddit_stitched_top")
            or []
        )
        for entry in stitched_list:
            author = entry.get("author")
            metrics = entry.get("post_stitch") or entry.get("post_stitch_metrics") or {}
            score = metrics.get("score", 0)
            all4 = metrics.get("all_four_axes", False)
            if not author or score < min_score:
                continue
            if require_all4 and not all4:
                continue

            cand_key = f"reddit:{author}"
            if cand_key in seen_keys:
                continue
            seen_keys.add(cand_key)

            prompt, urls_used = filter_reddit_timeline_for_prompt(entry)
            timeline = entry.get("timeline") or []
            sub = timeline[0].get("subreddit", "IVF") if timeline else entry.get("subreddit", "IVF")
            queue.append(
                {
                    "key": cand_key,
                    "kind": "reddit",
                    "platform": "reddit",
                    "subforum": f"r/{sub}",
                    "author": author,
                    "score": score,
                    "all4_hint": all4,
                    "lever_tags": metrics.get("lever_tags") or [],
                    "stitched_count": entry.get("stitched_count")
                    or entry.get("stitched_item_count")
                    or len(timeline),
                    "urls": urls_used or [entry.get("seed_url", "")],
                    "prompt": prompt,
                    "raw_file": rf.name,
                }
            )

        # 2. Forum threads / Personal IVF blogs (`blogs` or `blog_candidates`)
        blog_list = payload.get("blogs") or payload.get("blog_candidates") or []
        for b in blog_list:
            url = b.get("url")
            metrics = b.get("metrics") or {}
            score = metrics.get("score", 0)
            all4 = metrics.get("all_four_axes", False)
            if not url or score < min_score:
                continue
            if require_all4 and not all4:
                continue

            url_hash = hashlib.sha1(url.encode("utf-8")).hexdigest()[:10]
            cand_key = f"web:{url_hash}"
            if cand_key in seen_keys:
                continue
            seen_keys.add(cand_key)

            is_forum = any(
                f in url.lower()
                for f in ("babycenter.", "inspire.com", "whattoexpect.com", "fertilityfriends")
            )
            prompt, urls_used = prepare_blog_for_prompt(b)
            queue.append(
                {
                    "key": cand_key,
                    "kind": "web",
                    "platform": "forum" if is_forum else "blog",
                    "subforum": None,
                    "author": None,
                    "score": score,
                    "all4_hint": all4,
                    "lever_tags": metrics.get("lever_tags") or [],
                    "stitched_count": 1,
                    "urls": urls_used,
                    "prompt": prompt,
                    "raw_file": rf.name,
                }
            )

    queue.sort(key=lambda x: (1 if x["all4_hint"] else 0, x["score"]), reverse=True)
    return queue


def write_cycle_file(
    record: Dict[str, Any], extracted_dir: Path, rejected_dir: Path
) -> Tuple[Path, bool]:
    passed = bool((record.get("completeness_gate") or {}).get("passed"))
    target_dir = extracted_dir if passed else rejected_dir
    target_dir.mkdir(parents=True, exist_ok=True)
    out_path = target_dir / f"{record['case_id']}.json"
    out_path.write_text(json.dumps(record, indent=2), encoding="utf-8")
    return out_path, passed


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Extract longitudinal IVF cycle JSONs from data/raw/ via LLM and load into SQLite."
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=ROOT / "data" / "raw",
        help="Path to a raw JSON file or directory (default: data/raw).",
    )
    parser.add_argument(
        "--provider",
        choices=["auto", "gemini", "openai", "anthropic", "ollama"],
        default="auto",
        help="LLM provider (default: auto-detect from env/.env).",
    )
    parser.add_argument(
        "--model",
        type=str,
        default=None,
        help="Override LLM model name (e.g., gemini-2.5-flash, gpt-4o-mini).",
    )
    parser.add_argument(
        "--min-score",
        type=int,
        default=20,
        help="Minimum granularity pre-score to send to LLM (default: 20).",
    )
    parser.add_argument(
        "--require-all4-hint",
        action="store_true",
        help="Only extract candidates flagged with all 4 axes by regex pre-scorer.",
    )
    parser.add_argument(
        "--lever",
        type=str,
        default=None,
        help="Optional lever tag filter (e.g., dual_trigger, estradiol_priming, multi_cycle, afc_15_32_match).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=50,
        help="Maximum number of candidates to extract in this run (default: 50).",
    )
    parser.add_argument(
        "--sleep",
        type=float,
        default=1.0,
        help="Seconds to pause between LLM calls (default: 1.0).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-extract even if candidate is already in _extraction_manifest.json.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview candidate queue and pruned prompt sizes without calling any LLM API.",
    )
    parser.add_argument(
        "--no-ingest",
        action="store_true",
        help="Write JSON files only without upserting into data/ivf_cycles.db.",
    )
    args = parser.parse_args()

    load_dotenv_if_present(ROOT / ".env")

    extracted_dir = ROOT / "data" / "extracted"
    rejected_dir = extracted_dir / "rejected"
    manifest_path = extracted_dir / "_extraction_manifest.json"
    manifest = load_manifest(manifest_path)

    candidates = collect_raw_candidates(
        args.input, min_score=args.min_score, require_all4=args.require_all4_hint
    )
    if args.lever:
        candidates = [c for c in candidates if args.lever in (c.get("lever_tags") or [])]
    pending = [
        c for c in candidates if args.force or c["key"] not in manifest["processed"]
    ][: args.limit]

    print(
        f"Discovered {len(candidates)} raw candidates (score >= {args.min_score}); "
        f"{len(pending)} pending extraction."
    )

    if args.dry_run:
        print("\n=== Dry-Run Extraction Queue ===")
        for idx, c in enumerate(pending, 1):
            est_tokens = len(c["prompt"]) // 4
            label = c["author"] or (c["urls"][0][:45] if c["urls"] else c["key"])
            tags_str = ",".join(c.get("lever_tags") or []) or "-"
            print(
                f"  {idx:>2}. [{c['platform']:<6}] {label:<45} | "
                f"score={c['score']:>2} | all4={str(c['all4_hint']):<5} | "
                f"~{est_tokens:>5} tok | tags={tags_str}"
            )
        return

    if not pending:
        print("Nothing new to extract. Pass `--force` to re-run processed candidates.")
        return

    client = LLMClient(provider=args.provider, model=args.model)
    print(f"Using LLM provider={client.provider}, model={client.model}\n")

    conn = None
    if not args.no_ingest:
        conn = init_database(ROOT / "data" / "ivf_cycles.db", ROOT / "schema" / "init_db.sql")

    total_extracted = 0
    total_passed = 0
    total_rejected = 0

    for idx, cand in enumerate(pending, 1):
        label = cand["author"] or (cand["urls"][0][:60] if cand["urls"] else cand["key"])
        print(f"[{idx}/{len(pending)}] Extracting {cand['key']} ({label})...")
        try:
            llm_out = client.extract_cycles_json(cand["prompt"])
        except Exception as exc:
            print(f"  [ERROR] LLM extraction failed for {cand['key']}: {exc}")
            continue

        raw_cycles = llm_out.get("cycles") or []
        saved_ids: List[str] = []
        passed_ids: List[str] = []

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
            total_extracted += 1
            saved_ids.append(record["case_id"])
            gate = record["completeness_gate"]

            if passed:
                total_passed += 1
                passed_ids.append(record["case_id"])
                if conn is not None:
                    upsert_cycle_record(conn, record, require_gate_pass=True)
                print(
                    f"  -> [PASS] {record['case_id']} "
                    f"(scans={gate['follicle_scan_checkpoints']}, saved to {out_path.relative_to(ROOT)})"
                )
            else:
                total_rejected += 1
                print(
                    f"  -> [REJECTED] {record['case_id']} "
                    f"(missing={gate['missing_or_partial_fields']}, saved to {out_path.relative_to(ROOT)})"
                )

        if not raw_cycles:
            print("  -> [EMPTY] No longitudinal cycle extracted.")

        manifest["processed"][cand["key"]] = {
            "processed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "provider": client.provider,
            "model": client.model,
            "extracted_case_ids": saved_ids,
            "passed_case_ids": passed_ids,
        }
        save_manifest(manifest_path, manifest)

        if idx < len(pending) and args.sleep > 0:
            time.sleep(args.sleep)

    print(
        f"\nBatch complete: {total_extracted} cycles parsed "
        f"({total_passed} passed gate & loaded into SQLite, {total_rejected} moved to rejected/)."
    )
    try:
        from ivf_db.saturation_logger import ensure_saturation_spreadsheet_initialized

        ensure_saturation_spreadsheet_initialized()
    except Exception:
        pass


if __name__ == "__main__":
    main()
