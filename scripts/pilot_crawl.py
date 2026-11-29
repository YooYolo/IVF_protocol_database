#!/usr/bin/env python3
"""Targeted longitudinal IVF crawler with long-horizon euploid & live-birth follow-up stitching.

Searches Reddit (via Arctic Shift archive API) and open-web IVF forums/blogs for:
  1. Dual trigger vs. Lupron-only maturity optimization ("dual trigger", "lupron trigger")
  2. Pre-cycle priming & cohort synchrony ("estrogen priming", "estradiol priming")
  3. Multi-cycle & mature-outcome cohorts with elapsed PGT-A euploid & live birth follow-ups

For every stitched Reddit author (and multi-page forum thread), automatically stitches:
  - Stage A (Stimulation & Retrieval Window): -35 days to +45 days around the seed post
  - Stage B (Long-Horizon Outcome Window): +45 days to +540 days post-seed across fertility,
    graduation, and pregnancy subreddits (e.g., r/IVF, r/infertility, r/InfertilityBabies,
    r/CautiousBB, r/BabyBumps) filtered to PGT-A/euploid, FET, graduation, and live birth updates.

Also supports `--backfill-outcomes` to re-query all existing extracted & raw entries up to the
present day for newly posted euploid, transfer, pregnancy, or live birth results.
"""

import argparse
import calendar
import html
import json
import re
import subprocess
import time
import urllib.parse
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

REDDIT_UA = "macos:ivf-longitudinal-study:v1.2 (research)"
BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
ARCTIC_BASE = "https://arctic-shift.photon-reddit.com"

FERTILITY_SUBS = {
    "ivf",
    "infertility",
    "askembryologists",
    "tryingforababy",
    "ttc30",
    "pcosandpregnant",
    "dor",
    "eggfreezing",
    "queerception",
    "ttcendo",
    "secondaryinfertility",
    "singlemothersbychoice",
    "ivfpositivity",
}

OUTCOME_FOLLOWUP_SUBS = FERTILITY_SUBS | {
    "infertilitybabies",
    "ivfaftersuccess",
    "cautiousbb",
    "pregnant",
    "babybumps",
    "whatworkedforme",
    "beyondthebump",
    "newparents",
}

OUTCOME_FOLLOWUP_RE = re.compile(
    r"\b("
    r"euploid|euploids|aneuploid|mosaic|pgt[\-\s]?a|pgt[\-\s]?m|pgs|normal\s+embryo|unaffected|"
    r"blast|blasts|blastocyst|retrieved|mature|mii|fertiliz|hunger\s+games|"
    r"fet\b|frozen\s+transfer|fresh\s+transfer|embryo\s+transfer|\d+dp\d+dt|beta\b|"
    r"heartbeat|graduat\w+|weeks\s+pregnant|trimester|due\s+date|"
    r"live\s+birth|gave\s+birth|birth\s+story|baby\s+(?:boy|girl|is\s+here|arrived|born)|"
    r"delivered|born\s+at|healthy\s+baby|our\s+(?:son|daughter|twins)"
    r")\b",
    re.IGNORECASE,
)

EUPLOID_SIGNAL_RE = re.compile(
    r"\b(?:\d+\s*(?:were\s*|are\s*|of\s+\d+\s*)?euploids?\b|euploids?\s*[:=\-]?\s*\d+|pgt[\-\s]?a\s*normal)",
    re.IGNORECASE,
)

LIVE_BIRTH_SIGNAL_RE = re.compile(
    r"\b(?:live\s+births?|gave\s+birth|birth\s+story|delivered\s+(?:a\s+|our\s+)?(?:healthy\s+)?(?:baby|son|daughter)|"
    r"baby\s+(?:boy|girl)?\s*(?:was\s+)?born|holding\s+my\s+.*\bbaby\b|resulted\s+in\s+(?:a\s+)?live\s+birth)",
    re.IGNORECASE,
)

RAW_DIR = Path(__file__).resolve().parents[1] / "data" / "raw"
EXTRACTED_DIR = Path(__file__).resolve().parents[1] / "data" / "extracted"

# Tuple format: (subreddit, phrase, optional_before_iso_date)
PRESET_REDDIT_POST_ANCHORS: Dict[str, List[Tuple[str, str, Optional[str]]]] = {
    "cycle2_levers": [
        ("IVF", "dual trigger", None),
        ("IVF", "estrogen priming", None),
        ("IVF", "estradiol priming", None),
        ("IVF", "second ER", None),
        ("IVF", "lupron trigger", None),
        ("IVF", "stim day", None),
        ("infertility", "dual trigger", None),
        ("infertility", "estrogen priming", None),
    ],
    "outcomes_cohort": [
        ("IVF", "live birth", None),
        ("IVF", "graduated", None),
        ("IVF", "follicle sizes", None),
        ("IVF", "follistim", None),
        ("IVF", "ganirelix", None),
        ("IVF", "omnitrope", None),
        ("InfertilityBabies", "menopur", None),
        ("InfertilityBabies", "gonal", None),
    ],
    "live_birth_cohort": [
        ("WhatWorkedForMe", "title:IVF", None),
        ("InfertilityBabies", "title:birth story", None),
        ("IVF", "title:live birth", None),
        ("IVF", "title:birth story", None),
        ("InfertilityBabies", "follicles", None),
    ],
    "general": [
        ("IVF", "stim day", None),
        ("IVF", "estradiol", None),
        ("IVF", "cetrotide", None),
        ("infertility", "stim day", None),
    ],
}

PRESET_REDDIT_COMMENT_ANCHORS: Dict[str, List[Tuple[str, str, Optional[str]]]] = {
    "cycle2_levers": [
        ("infertility", "dual trigger", None),
        ("infertility", "estrogen priming", None),
        ("infertility", "menopur", None),
        ("IVF", "stim day 8", None),
    ],
    "outcomes_cohort": [
        ("infertility", "stim day 6", None),
        ("infertility", "follistim", None),
        ("InfertilityBabies", "menopur", None),
    ],
    "live_birth_cohort": [],
    "general": [
        ("infertility", "stim day 8", None),
        ("infertility", "menopur", None),
    ],
}

PRESET_WEB_QUERIES: Dict[str, List[str]] = {
    "cycle2_levers": [
        'ivf "dual trigger" "stim day" menopur estradiol follicles',
        'ivf "estrogen priming" OR "estradiol priming" "stim day" menopur follicles',
        'site:community.babycenter.com "stim day" menopur estradiol follicles retrieved',
        'site:inspire.com "stim day" menopur estradiol follicles mature',
        'site:whattoexpect.com "stim day" gonal menopur estradiol follicles',
        '"cycle 2" ivf "stim day" gonal menopur estradiol follicles mature blog',
    ],
    "outcomes_cohort": [
        'ivf "stim day" menopur estradiol follicles "euploid" "live birth" blog',
        'ivf "stim day" gonal menopur follicles retrieved mature euploid blog',
        'site:community.babycenter.com "stim day" gonal menopur estradiol follicles blast',
        'site:whattoexpect.com "stim day" menopur estradiol follicles euploid',
    ],
    "live_birth_cohort": [
        'ivf "stim day" menopur estradiol follicles "live birth" OR "born at" blog',
    ],
    "general": [
        'ivf "stim day" menopur gonal estradiol follicles mm',
        'site:community.babycenter.com "stim day" menopur estradiol follicles',
    ],
}


class SimpleTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip = False
        self.chunks: List[str] = []

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in ("script", "style", "noscript", "svg", "nav", "footer", "header"):
            self._skip = True

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "noscript", "svg", "nav", "footer", "header"):
            self._skip = False
        if tag in ("p", "li", "tr", "br", "div", "h1", "h2", "h3", "h4"):
            self.chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            text = data.strip()
            if text:
                self.chunks.append(text + " ")

    def get_text(self) -> str:
        raw = "".join(self.chunks)
        return re.sub(r"\n{3,}", "\n\n", raw).strip()


def iso_date_to_epoch(date_str: Optional[str]) -> Optional[int]:
    if not date_str:
        return None
    parts = [int(p) for p in date_str.strip().split("-")]
    year = parts[0]
    month = parts[1] if len(parts) >= 2 else 1
    day = parts[2] if len(parts) >= 3 else 1
    return int(calendar.timegm((year, month, day, 0, 0, 0, 0, 0, 0)))


def curl_get(url: str, ua: str = REDDIT_UA, timeout: int = 25) -> Tuple[Optional[str], int]:
    cmd = [
        "/usr/bin/curl",
        "-sSL",
        "--max-time",
        str(timeout),
        "-H",
        f"User-Agent: {ua}",
        "-H",
        "Accept: application/json,text/html,*/*;q=0.8",
        url,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 or not res.stdout:
        if res.returncode != 0:
            print(f"  [curl err rc={res.returncode}] {url[:75]}")
        return None, res.returncode
    return res.stdout, 0


def curl_get_json_with_retry(
    url: str, timeout: int = 25, max_attempts: int = 3
) -> Optional[Any]:
    """GET JSON with polite exponential backoff when Arctic Shift reports server load timeouts."""
    for attempt in range(max_attempts):
        raw, rc = curl_get(url, ua=REDDIT_UA, timeout=timeout)
        if rc == 6:
            return None
        if not raw:
            if attempt < max_attempts - 1:
                time.sleep(2.5 * (attempt + 1))
                continue
            return None
        try:
            parsed = json.loads(raw)
        except Exception:
            if attempt < max_attempts - 1:
                time.sleep(2.5 * (attempt + 1))
                continue
            return None

        if isinstance(parsed, dict) and parsed.get("error"):
            err = str(parsed.get("error"))
            err_low = err.lower()
            if (
                "timeout" in err_low
                or "slow down" in err_low
                or "too many requests" in err_low
                or "429" in err_low
            ) and (attempt < max_attempts - 1):
                wait_s = 5.5 * (attempt + 1)
                print(f"  [backoff {wait_s:.1f}s] {err[:60]} ({url[:65]}...)")
                time.sleep(wait_s)
                continue
            print(f"  [api err] {url[:75]} -> {err[:120]}")
            return None
        return parsed
    return None


def detect_cycle2_levers(low: str) -> List[str]:
    """Identify Cycle 2 optimization levers, baseline-reserve matches, and PGT/birth signals."""
    tags: List[str] = []
    if re.search(r"\bdual\s*trigger\b", low) or (
        "lupron" in low and any(h in low for h in ("pregnyl", "novarel", "ovidrel", "hcg"))
    ):
        tags.append("dual_trigger")
    elif re.search(r"\blupron\s*trigger\b", low):
        tags.append("lupron_trigger")

    if re.search(r"\b(?:estrogen|estradiol|estrace)\s*prim(?:ing|ed)\b", low):
        tags.append("estradiol_priming")
    elif re.search(r"\b(?:bcp|ocp|birth\s*control)\s*prim(?:ing|ed)?\b", low):
        tags.append("ocp_priming")

    if re.search(
        r"\b(?:second\s*er|2nd\s*er|er\s*#?2|round\s*2|cycle\s*#?2|er1\s*(?:vs|and)\s*er2)\b",
        low,
    ):
        tags.append("multi_cycle")

    if re.search(r"\bpgt[\-\s]?m\b", low):
        tags.append("pgt_m")

    if EUPLOID_SIGNAL_RE.search(low):
        tags.append("has_euploid")

    if LIVE_BIRTH_SIGNAL_RE.search(low):
        tags.append("has_live_birth")

    for m in re.finditer(r"\bafc\s*(?:of|was|is|:|=|~)?\s*(\d{1,2})\b", low):
        val = int(m.group(1))
        if 15 <= val <= 32:
            tags.append("afc_15_32_match")
            break

    for m in re.finditer(r"\bamh\s*(?:of|was|is|:|=|~)?\s*(\d+(?:\.\d+)?)\b", low):
        val = float(m.group(1))
        if 1.5 <= val <= 4.0:
            tags.append("amh_1.5_4.0_match")
            break

    return tags


def score_granularity(text: str) -> Dict[str, Any]:
    """Score longitudinal 4-axis completeness + Cycle 2 lever & euploid/live-birth signals."""
    low = text.lower()
    stim_days = set(re.findall(r"(?:stim\s*day|stims?\s*day|\bsd)\s*(\d{1,2})\b", low))
    day_markers = set(re.findall(r"(?:\*\*|\b)day\s*(\d{1,2})(?:\*\*|\s*[:\-\(\n])", low))
    distinct_days = len(stim_days | day_markers)

    mm_mentions = len(re.findall(r"\b\d{1,2}(?:\.\d)?\s*mm\b", low))
    size_lists = len(
        re.findall(
            r"\b(?:r|right|l|left)\s*(?:ovary|side)?\s*[:\-]\s*\d{1,2}(?:\s*,\s*\d{1,2})+",
            low,
        )
    )
    comma_sizes = len(re.findall(r"\b\d{2}\s*,\s*\d{2}\s*,\s*\d{1,2}\b", low))
    iu_doses = re.findall(
        r"\b(?:75|112\.5|125|150|175|200|225|250|275|300|350|375|450)\s*(?:iu|units?)?\b",
        low,
    )
    has_gonadotropins = any(
        k in low for k in ("gonal", "follistim", "menopur", "pergoveris")
    )
    has_e2 = bool(re.search(r"\b(?:estradiol|e2)\b", low))
    has_afc = bool(re.search(r"\bafc\b", low))
    has_amh = bool(re.search(r"\bamh\b", low))
    has_retrieved = bool(
        re.search(
            r"\b\d+\s*(?:eggs?\s*)?retrieved\b|\bretrieved\s*[:\-]?\s*\d+|\ber\s*results?\b",
            low,
        )
    )
    has_mature = bool(
        re.search(
            r"\b\d+\s*(?:were\s*|eggs?\s*)?(?:mature|mii|usable|useable)\b|\bmature\s*[:\-]?\s*\d+",
            low,
        )
    )
    has_euploid = bool(EUPLOID_SIGNAL_RE.search(low))
    has_live_birth = bool(LIVE_BIRTH_SIGNAL_RE.search(low))

    has_follicle_tracking = (
        mm_mentions >= 2 or size_lists >= 1 or comma_sizes >= 1
    ) and distinct_days >= 2
    has_daily_dosage = has_gonadotropins and len(iu_doses) >= 2
    has_baseline = has_afc or has_amh
    has_outcome = has_retrieved and has_mature

    lever_tags = detect_cycle2_levers(low)
    lever_bonus = (
        (5 if "dual_trigger" in lever_tags else 0)
        + (5 if "estradiol_priming" in lever_tags else 0)
        + (4 if "multi_cycle" in lever_tags else 0)
        + (4 if "afc_15_32_match" in lever_tags else 0)
        + (3 if "amh_1.5_4.0_match" in lever_tags else 0)
        + (3 if "pgt_m" in lever_tags else 0)
        + (5 if has_euploid else 0)
        + (6 if has_live_birth else 0)
    )

    granularity_score = (
        min(distinct_days, 6) * 3
        + min(mm_mentions, 8) * 2
        + min(size_lists + comma_sizes, 4) * 4
        + (6 if has_daily_dosage else 0)
        + (4 if has_e2 else 0)
        + (5 if has_afc else 0)
        + (4 if has_amh else 0)
        + (6 if has_outcome else (3 if has_retrieved else 0))
    )
    return {
        "score": granularity_score + lever_bonus,
        "granularity_score": granularity_score,
        "lever_bonus": lever_bonus,
        "lever_tags": lever_tags,
        "distinct_days": distinct_days,
        "mm_mentions": mm_mentions,
        "size_lists": size_lists + comma_sizes,
        "has_follicle_tracking": has_follicle_tracking,
        "has_daily_dosage": has_daily_dosage,
        "has_e2": has_e2,
        "has_afc": has_afc,
        "has_amh": has_amh,
        "has_baseline": has_baseline,
        "has_outcome": has_outcome,
        "has_euploid": has_euploid,
        "has_live_birth": has_live_birth,
        "all_four_axes": bool(
            has_follicle_tracking and has_daily_dosage and has_baseline and has_outcome
        ),
    }


def load_existing_stitched_authors(raw_dir: Path) -> Set[str]:
    authors: Set[str] = set()
    if not raw_dir.exists():
        return authors
    for p in raw_dir.glob("*.json"):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            for item in (d.get("reddit_stitched") or []):
                if item.get("author") and item.get("stitched_count", 0) > 1:
                    authors.add(item["author"])
        except Exception:
            pass
    return authors


def fetch_author_outcome_followups(
    author: str,
    after_ts: int,
    before_ts: int,
    seen_ids: Set[str],
    sleep_sec: float = 1.5,
    include_stim_logs: bool = False,
) -> List[Dict[str, Any]]:
    """Query Arctic Shift forward in time (+45d to +540d) for PGT-A euploid, FET, pregnancy,
    and live-birth posts & comments across fertility and graduation/pregnancy subreddits."""
    if before_ts <= after_ts:
        return []

    followups: List[Dict[str, Any]] = []

    # 1. Posts in the long-horizon outcome window
    p_params = urllib.parse.urlencode(
        {
            "author": author,
            "after": after_ts,
            "before": before_ts,
            "limit": 100,
            "sort": "asc",
        }
    )
    p_resp = curl_get_json_with_retry(
        f"{ARCTIC_BASE}/api/posts/search?{p_params}", timeout=25
    )
    p_items = (p_resp or {}).get("data") or [] if isinstance(p_resp, dict) else []
    for p in p_items:
        sub = str(p.get("subreddit") or "")
        pid = f"t3_{p.get('id')}"
        selftext = p.get("selftext") or ""
        title = p.get("title") or ""
        combined = f"{title}\n{selftext}".strip()
        if pid in seen_ids or not combined or selftext == "[removed]":
            continue
        sub_low = sub.lower()
        # Accept if in fertility/pregnancy subs + outcome signal (or any fertility sub when looking backward for stim logs)
        if include_stim_logs and sub_low in FERTILITY_SUBS:
            pass
        elif sub_low in OUTCOME_FOLLOWUP_SUBS and OUTCOME_FOLLOWUP_RE.search(combined):
            pass
        elif ("ivf" in combined.lower() or "euploid" in combined.lower() or "fet" in combined.lower()) and (
            OUTCOME_FOLLOWUP_RE.search(combined)
        ):
            pass
        else:
            continue
        seen_ids.add(pid)
        permalink = p.get("permalink") or f"/r/{sub}/comments/{p.get('id')}/"
        followups.append(
            {
                "id": pid,
                "type": "post",
                "subreddit": sub,
                "created_utc": p.get("created_utc") or 0,
                "url": f"https://www.reddit.com{permalink}",
                "title": title,
                "text": selftext,
                "is_outcome_followup": not include_stim_logs,
            }
        )
    time.sleep(sleep_sec)

    # 2. Comments in the long-horizon outcome window
    c_params = urllib.parse.urlencode(
        {
            "author": author,
            "after": after_ts,
            "before": before_ts,
            "limit": 100,
            "sort": "asc",
        }
    )
    c_resp = curl_get_json_with_retry(
        f"{ARCTIC_BASE}/api/comments/search?{c_params}", timeout=25
    )
    c_items = (c_resp or {}).get("data") or [] if isinstance(c_resp, dict) else []
    for c in c_items:
        sub = str(c.get("subreddit") or "")
        cid = f"t1_{c.get('id')}"
        body = c.get("body") or ""
        if cid in seen_ids or len(body) < 25 or body in ("[deleted]", "[removed]"):
            continue
        sub_low = sub.lower()
        if sub_low not in OUTCOME_FOLLOWUP_SUBS:
            continue
        if not (include_stim_logs and sub_low in FERTILITY_SUBS) and not OUTCOME_FOLLOWUP_RE.search(body):
            continue
        seen_ids.add(cid)
        link_id = (c.get("link_id") or "").replace("t3_", "")
        permalink = c.get("permalink") or f"/r/{sub}/comments/{link_id}/_/{c.get('id')}/"
        followups.append(
            {
                "id": cid,
                "type": "comment",
                "subreddit": sub,
                "created_utc": c.get("created_utc") or 0,
                "url": f"https://www.reddit.com{permalink}",
                "title": "",
                "text": body,
                "is_outcome_followup": not include_stim_logs,
            }
        )
    time.sleep(sleep_sec)
    return followups


def search_arctic_shift_seeds(
    preset: str, before_override: Optional[str] = None, sleep_sec: float = 1.6
) -> List[Dict[str, Any]]:
    post_anchors = PRESET_REDDIT_POST_ANCHORS[preset]
    comment_anchors = PRESET_REDDIT_COMMENT_ANCHORS[preset]

    candidates: List[Dict[str, Any]] = []
    seen_keys: Set[str] = set()

    for sub, phrase, anchor_before in post_anchors:
        is_title_query = phrase.startswith("title:")
        clean_phrase = phrase[6:] if is_title_query else phrase
        q_dict: Dict[str, Any] = {
            "subreddit": sub,
            "limit": 100,
            "sort": "desc",
        }
        if is_title_query:
            q_dict["title"] = clean_phrase
        else:
            q_dict["selftext"] = clean_phrase
        b_ts = iso_date_to_epoch(before_override or anchor_before)
        if b_ts:
            q_dict["before"] = b_ts
        params = urllib.parse.urlencode(q_dict)
        url = f"{ARCTIC_BASE}/api/posts/search?{params}"
        b_lbl = f" (before={before_override or anchor_before})" if (before_override or anchor_before) else ""
        field_lbl = "title" if is_title_query else "selftext"
        print(f"[ArcticShift Posts] r/{sub} {field_lbl}='{clean_phrase}'{b_lbl}")
        resp = curl_get_json_with_retry(url, timeout=25)
        items = (resp or {}).get("data") or [] if isinstance(resp, dict) else []
        print(f"  -> returned {len(items)} posts")
        for d in items:
            author = d.get("author")
            pid = d.get("id")
            selftext = d.get("selftext") or ""
            title = d.get("title") or ""
            if (
                not author
                or author in ("[deleted]", "AutoModerator")
                or not pid
                or pid in seen_keys
                or len(selftext) < 200
            ):
                continue
            seen_keys.add(pid)
            text = f"{title}\n\n{selftext}"
            m = score_granularity(text)
            min_score = (
                7
                if (sub.lower() in ("whatworkedforme", "infertilitybabies") or m.get("has_live_birth"))
                else 12
            )
            if m["granularity_score"] >= min_score:
                candidates.append(
                    {
                        "id": pid,
                        "kind": "post",
                        "subreddit": d.get("subreddit", sub),
                        "author": author,
                        "created_utc": d.get("created_utc") or 0,
                        "title": title,
                        "body": selftext,
                        "url": f"https://www.reddit.com{d.get('permalink') or f'/r/{sub}/comments/{pid}/'}",
                        "metrics": m,
                    }
                )
        time.sleep(sleep_sec)

    for sub, phrase, anchor_before in comment_anchors:
        q_dict = {
            "subreddit": sub,
            "body": phrase,
            "limit": 100,
            "sort": "desc",
        }
        b_ts = iso_date_to_epoch(before_override or anchor_before)
        if b_ts:
            q_dict["before"] = b_ts
        params = urllib.parse.urlencode(q_dict)
        url = f"{ARCTIC_BASE}/api/comments/search?{params}"
        b_lbl = f" (before={before_override or anchor_before})" if (before_override or anchor_before) else ""
        print(f"[ArcticShift Comments] r/{sub} body='{phrase}'{b_lbl}")
        resp = curl_get_json_with_retry(url, timeout=25)
        items = (resp or {}).get("data") or [] if isinstance(resp, dict) else []
        print(f"  -> returned {len(items)} comments")
        for d in items:
            author = d.get("author")
            cid = d.get("id")
            body = d.get("body") or ""
            if (
                not author
                or author in ("[deleted]", "AutoModerator")
                or not cid
                or cid in seen_keys
                or len(body) < 160
            ):
                continue
            seen_keys.add(cid)
            m = score_granularity(body)
            if m["granularity_score"] >= 12:
                link_id = (d.get("link_id") or "").replace("t3_", "")
                permalink = d.get("permalink") or f"/r/{sub}/comments/{link_id}/_/{cid}/"
                candidates.append(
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

    candidates.sort(
        key=lambda x: (
            1
            if (
                x["metrics"]["has_follicle_tracking"]
                or x["metrics"]["mm_mentions"] >= 2
                or x["metrics"]["size_lists"] >= 1
            )
            else 0,
            x["metrics"]["score"],
        ),
        reverse=True,
    )
    return candidates


def stitch_author_window(
    seed: Dict[str, Any],
    window_days: int = 40,
    followup_days: int = 540,
    sleep_sec: float = 1.5,
) -> Dict[str, Any]:
    """Fetch stimulation-window posts/comments (+/- window_days) PLUS long-horizon post-ER
    outcome follow-ups (up to +followup_days) so PGT-A euploid & live birth results are saved."""
    author = seed["author"]
    seed_ts = int(seed.get("created_utc") or 0)
    after_ts = seed_ts - window_days * 86400
    stim_before_ts = seed_ts + window_days * 86400

    timeline: List[Dict[str, Any]] = []
    seen_ids: Set[str] = set()

    # Stage A: Stimulation & retrieval window
    p_params = urllib.parse.urlencode(
        {
            "author": author,
            "after": after_ts,
            "before": stim_before_ts,
            "limit": 100,
            "sort": "asc",
        }
    )
    p_resp = curl_get_json_with_retry(
        f"{ARCTIC_BASE}/api/posts/search?{p_params}", timeout=25
    )
    p_items = (p_resp or {}).get("data") or [] if isinstance(p_resp, dict) else []
    for p in p_items:
        sub = str(p.get("subreddit") or "")
        if sub.lower() not in OUTCOME_FOLLOWUP_SUBS:
            continue
        pid = f"t3_{p.get('id')}"
        selftext = p.get("selftext") or ""
        title = p.get("title") or ""
        if pid in seen_ids or (not selftext and not title) or selftext == "[removed]":
            continue
        seen_ids.add(pid)
        permalink = p.get("permalink") or f"/r/{sub}/comments/{p.get('id')}/"
        timeline.append(
            {
                "id": pid,
                "type": "post",
                "subreddit": sub,
                "created_utc": p.get("created_utc") or 0,
                "url": f"https://www.reddit.com{permalink}",
                "title": title,
                "text": selftext,
            }
        )
    time.sleep(sleep_sec)

    c_params = urllib.parse.urlencode(
        {
            "author": author,
            "after": after_ts,
            "before": stim_before_ts,
            "limit": 100,
            "sort": "asc",
        }
    )
    c_resp = curl_get_json_with_retry(
        f"{ARCTIC_BASE}/api/comments/search?{c_params}", timeout=25
    )
    c_items = (c_resp or {}).get("data") or [] if isinstance(c_resp, dict) else []
    for c in c_items:
        sub = str(c.get("subreddit") or "")
        if sub.lower() not in OUTCOME_FOLLOWUP_SUBS:
            continue
        cid = f"t1_{c.get('id')}"
        body = c.get("body") or ""
        if cid in seen_ids or len(body) < 30 or body in ("[deleted]", "[removed]"):
            continue
        seen_ids.add(cid)
        link_id = (c.get("link_id") or "").replace("t3_", "")
        permalink = c.get("permalink") or f"/r/{sub}/comments/{link_id}/_/{c.get('id')}/"
        timeline.append(
            {
                "id": cid,
                "type": "comment",
                "subreddit": sub,
                "created_utc": c.get("created_utc") or 0,
                "url": f"https://www.reddit.com{permalink}",
                "title": "",
                "text": body,
            }
        )
    time.sleep(sleep_sec)

    seed_full_id = f"{'t3' if seed['kind'] == 'post' else 't1'}_{seed['id']}"
    if seed_full_id not in seen_ids and seed["id"] not in seen_ids:
        seen_ids.add(seed_full_id)
        timeline.append(
            {
                "id": seed_full_id,
                "type": seed["kind"],
                "subreddit": seed["subreddit"],
                "created_utc": seed_ts,
                "url": seed["url"],
                "title": seed["title"],
                "text": seed["body"],
            }
        )

    # Stage B: Long-horizon PGT-A euploid, FET, pregnancy & live-birth follow-ups (+window_days to +followup_days)
    followup_count = 0
    now_ts = int(time.time())
    if followup_days > window_days and stim_before_ts < now_ts:
        f_end_ts = min(seed_ts + followup_days * 86400, now_ts + 86400)
        f_items = fetch_author_outcome_followups(
            author=author,
            after_ts=stim_before_ts,
            before_ts=f_end_ts,
            seen_ids=seen_ids,
            sleep_sec=sleep_sec,
        )
        followup_count = len(f_items)
        timeline.extend(f_items)

    # Note: If seed was a graduation/retrospective post (e.g. in r/InfertilityBabies or "live birth"),
    # also check -540d to -window_days so any earlier real-time stimulation posts are captured too!
    seed_low = f"{seed.get('title', '')} {seed.get('body', '')}".lower()
    if seed["subreddit"].lower() in ("infertilitybabies", "whatworkedforme", "cautiousbb", "babybumps") or (
        "live birth" in seed_low or "birth story" in seed_low or "graduat" in seed_low
    ):
        earlier_after = seed_ts - max(followup_days, 720) * 86400
        earlier_items = fetch_author_outcome_followups(
            author=author,
            after_ts=earlier_after,
            before_ts=after_ts,
            seen_ids=seen_ids,
            sleep_sec=sleep_sec,
            include_stim_logs=True,
        )
        timeline.extend(earlier_items)

    timeline.sort(key=lambda x: x["created_utc"])
    combined = "\n\n---\n\n".join(
        f"[{t['type']} r/{t['subreddit']} {time.strftime('%Y-%m-%d', time.gmtime(t['created_utc']))}] "
        f"{t['title']}\n{t['text']}"
        for t in timeline
    )
    post_metrics = score_granularity(combined)
    return {
        "author": author,
        "seed_url": seed["url"],
        "stitched_count": len(timeline),
        "outcome_followup_count": followup_count,
        "pre_stitch": seed["metrics"],
        "post_stitch": post_metrics,
        "timeline": timeline,
    }


def fetch_multipage_forum_text(url: str, max_pages: int = 3) -> str:
    """Fetch page 1 plus optional ?page=2..N on forum threads so later blast/euploid/birth posts are captured."""
    chunks: List[str] = []
    for page_num in range(1, max_pages + 1):
        if page_num == 1:
            target = url
        else:
            if not any(d in url.lower() for d in ("babycenter.com", "whattoexpect.com", "inspire.com")):
                break
            sep = "&" if "?" in url else "?"
            target = f"{url}{sep}page={page_num}"
        raw_html, _ = curl_get(target, ua=BROWSER_UA, timeout=15)
        if not raw_html or len(raw_html) < 500:
            break
        parser = SimpleTextExtractor()
        try:
            parser.feed(html.unescape(raw_html))
            txt = parser.get_text()
        except Exception:
            break
        if len(txt) < 400:
            break
        if chunks and txt[:300] == chunks[-1][:300]:
            break
        chunks.append(f"[PAGE {page_num}]\n{txt}")
        if page_num < max_pages:
            time.sleep(0.5)
    return "\n\n".join(chunks)


def search_ddg_lite_blogs(preset: str) -> List[Dict[str, Any]]:
    queries = PRESET_WEB_QUERIES[preset]
    urls: List[str] = []
    seen: Set[str] = set()

    for q in queries:
        print(f"[Web Search DDG Lite] {q}")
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
            if href not in seen:
                seen.add(href)
                urls.append(href)
        time.sleep(1.2)

    print(f"  -> discovered {len(urls)} candidate non-Reddit URLs")
    blogs: List[Dict[str, Any]] = []
    for u in urls[:20]:
        txt = fetch_multipage_forum_text(u, max_pages=3)
        if len(txt) < 600:
            continue
        m = score_granularity(txt)
        print(
            f"  [Page] score={m['score']:>2} all4={str(m['all_four_axes']):<5} "
            f"eup={str(m['has_euploid']):<5} lb={str(m['has_live_birth']):<5} {u[:60]}"
        )
        if m["granularity_score"] >= 14:
            blogs.append(
                {
                    "url": u,
                    "text_length": len(txt),
                    "metrics": m,
                    "excerpt_text": txt[:36000],
                }
            )
        time.sleep(0.5)

    blogs.sort(key=lambda x: x["metrics"]["score"], reverse=True)
    return blogs


def run_backfill_existing_outcomes(followup_days: int = 600, sleep_sec: float = 1.5) -> Path:
    """Check all existing extracted & raw entries for euploid, PGT-M, FET, and live birth follow-ups,
    updating raw timelines in place and writing a consolidated `outcome_backfill_report.json`."""
    now_ts = int(time.time())
    updated_authors = 0
    report_entries: List[Dict[str, Any]] = []

    # Prioritize authors that are already extracted in data/extracted/ plus top raw candidates
    extracted_authors: Set[str] = set()
    if EXTRACTED_DIR.exists():
        for jf in EXTRACTED_DIR.rglob("*.json"):
            if jf.name.startswith("_"):
                continue
            try:
                rec = json.loads(jf.read_text(encoding="utf-8"))
                src = rec.get("source") or {}
                if src.get("platform") == "reddit" and src.get("author_handle"):
                    extracted_authors.add(src["author_handle"])
            except Exception:
                pass

    print(f"=== Backfilling Euploid & Live-Birth Follow-Ups (prioritizing {len(extracted_authors)} extracted Reddit authors + top raw timelines) ===")

    for rf in sorted(RAW_DIR.glob("*.json")):
        if rf.name == "outcome_backfill_report.json":
            continue
        try:
            payload = json.loads(rf.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(payload, dict):
            continue

        file_changed = False
        for item in payload.get("reddit_stitched") or []:
            author = item.get("author")
            timeline = item.get("timeline") or []
            score = (item.get("post_stitch") or {}).get("score", 0)
            if not author or not timeline:
                continue
            # Check all extracted authors + all high-scoring raw authors (score >= 40)
            if author not in extracted_authors and score < 40:
                continue

            seen_ids = {str(t.get("id")) for t in timeline if t.get("id")}
            min_ts = min(int(t.get("created_utc") or now_ts) for t in timeline)
            max_ts = max(int(t.get("created_utc") or 0) for t in timeline)
            # Query from the start of their cycle all the way forward up to min(min_ts + followup_days, now)
            query_after = max(min_ts, max_ts - 5 * 86400)
            query_before = min(min_ts + followup_days * 86400, now_ts + 86400)

            new_items = fetch_author_outcome_followups(
                author=author,
                after_ts=query_after,
                before_ts=query_before,
                seen_ids=seen_ids,
                sleep_sec=sleep_sec,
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
                file_changed = True
                updated_authors += 1

            pm = item.get("post_stitch") or {}
            print(
                f"  [Backfill u/{author:<22}] +{len(new_items):>2} follow-up items (total={len(timeline):>3}) | "
                f"euploid_signal={str(pm.get('has_euploid')):<5} | live_birth_signal={str(pm.get('has_live_birth')):<5}"
            )
            report_entries.append(
                {
                    "author": author,
                    "raw_file": rf.name,
                    "was_extracted": author in extracted_authors,
                    "added_followup_items": len(new_items),
                    "total_timeline_items": len(timeline),
                    "has_euploid_signal": bool(pm.get("has_euploid")),
                    "has_live_birth_signal": bool(pm.get("has_live_birth")),
                    "new_snippets": [
                        {
                            "date": time.strftime("%Y-%m-%d", time.gmtime(x.get("created_utc") or 0)),
                            "subreddit": x.get("subreddit"),
                            "url": x.get("url"),
                            "title": x.get("title"),
                            "excerpt": (x.get("text") or "")[:500],
                        }
                        for x in new_items
                    ],
                }
            )

        # Also check multi-page forum blogs in raw files (e.g. BabyCenter page 2..4)
        for b in payload.get("blogs") or []:
            b_url = b.get("url") or ""
            if "babycenter.com" in b_url and "[PAGE 2]" not in (b.get("excerpt_text") or ""):
                expanded_txt = fetch_multipage_forum_text(b_url, max_pages=4)
                if len(expanded_txt) > len(b.get("excerpt_text") or ""):
                    b["excerpt_text"] = expanded_txt[:40000]
                    b["text_length"] = len(expanded_txt)
                    b["metrics"] = score_granularity(expanded_txt)
                    file_changed = True
                    print(
                        f"  [Backfill Forum] Expanded {b_url[:55]} -> {len(expanded_txt)} chars | "
                        f"euploid={b['metrics']['has_euploid']} | live_birth={b['metrics']['has_live_birth']}"
                    )

        if file_changed:
            rf.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    report_path = RAW_DIR / "outcome_backfill_report.json"
    report_path.write_text(
        json.dumps(
            {
                "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "updated_authors_count": updated_authors,
                "entries": report_entries,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"\nSaved backfill report to {report_path} ({updated_authors} timelines enriched with new follow-ups).")
    return report_path


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Crawl longitudinal IVF logs with long-horizon euploid & live-birth follow-ups."
    )
    parser.add_argument(
        "--preset",
        choices=["cycle2_levers", "outcomes_cohort", "live_birth_cohort", "general"],
        default="outcomes_cohort",
        help="Search query preset (default: outcomes_cohort).",
    )
    parser.add_argument(
        "--before-date",
        type=str,
        default=None,
        help="Optional ISO date (YYYY-MM-DD) upper bound for seed search (e.g. 2025-05-01 for mature live-birth cohorts).",
    )
    parser.add_argument(
        "--max-stitch",
        type=int,
        default=15,
        help="Maximum number of distinct Reddit authors to stitch in this run (default: 15).",
    )
    parser.add_argument(
        "--window-days",
        type=int,
        default=40,
        help="Days +/- around seed post for stimulation monitoring window (default: 40).",
    )
    parser.add_argument(
        "--followup-days",
        type=int,
        default=540,
        help="Days forward post-seed to stitch PGT-A euploid, FET & live birth follow-ups (default: 540).",
    )
    parser.add_argument(
        "--backfill-outcomes",
        action="store_true",
        help="Check and backfill euploid & live birth follow-ups for existing extracted/raw entries.",
    )
    parser.add_argument(
        "--only-backfill",
        action="store_true",
        help="Run --backfill-outcomes only and exit without starting a new seed crawl.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Output JSON path (default: data/raw/<preset>_candidates.json).",
    )
    parser.add_argument(
        "--rescan-existing",
        action="store_true",
        help="Re-stitch authors even if already saved in another data/raw/*.json file.",
    )
    args = parser.parse_args()

    RAW_DIR.mkdir(parents=True, exist_ok=True)
    pilot_start_ts = time.time()

    if args.backfill_outcomes or args.only_backfill:
        run_backfill_existing_outcomes(followup_days=max(args.followup_days, 600))
        if args.only_backfill:
            return

    out_file = args.output or (RAW_DIR / f"{args.preset}_candidates.json")
    already_stitched = set() if args.rescan_existing else load_existing_stitched_authors(RAW_DIR)
    if already_stitched:
        print(f"Loaded {len(already_stitched)} previously stitched authors to skip.")

    seeds = search_arctic_shift_seeds(args.preset, before_override=args.before_date)
    print(f"\nHigh-signal Reddit seeds (granularity >= 12): {len(seeds)}")

    single_post_complete = sum(1 for s in seeds if s["metrics"]["all_four_axes"])
    print(
        f"Single-post complete across ALL 4 axes before stitching: "
        f"{single_post_complete}/{len(seeds)}"
    )

    stitched_results: List[Dict[str, Any]] = []
    seen_authors: Set[str] = set(already_stitched)

    for s in seeds:
        author = s["author"]
        if author in seen_authors:
            continue
        seen_authors.add(author)
        stitched = stitch_author_window(
            s,
            window_days=args.window_days,
            followup_days=args.followup_days,
        )
        pm = stitched["post_stitch"]
        print(
            f"  [Stitch u/{author:<20}] items={stitched['stitched_count']:>3} "
            f"(+{stitched['outcome_followup_count']:>2} f/u) | "
            f"score {s['metrics']['score']:>2}->{pm['score']:>2} | "
            f"all4={str(pm['all_four_axes']):<5} | eup={str(pm['has_euploid']):<5} | "
            f"lb={str(pm['has_live_birth']):<5}"
        )
        stitched_results.append(stitched)

        checkpoint_payload = {
            "preset": args.preset,
            "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "reddit_seed_total": len(seeds),
            "single_post_all4_count": single_post_complete,
            "stitched_authors_tested": len(stitched_results),
            "stitched_all4_count": sum(
                1 for r in stitched_results if r["post_stitch"]["all_four_axes"]
            ),
            "reddit_stitched": stitched_results,
            "blogs": [],
        }
        out_file.write_text(json.dumps(checkpoint_payload, indent=2), encoding="utf-8")

        if len(stitched_results) >= args.max_stitch:
            break

    stitched_complete = sum(
        1 for r in stitched_results if r["post_stitch"]["all_four_axes"]
    )
    print(
        f"\nPost-stitching complete across ALL 4 axes: "
        f"{stitched_complete}/{len(stitched_results)} newly stitched authors!"
    )

    blogs = search_ddg_lite_blogs(args.preset)
    print(f"High-scoring blog/forum pages found: {len(blogs)}")

    final_payload = {
        "preset": args.preset,
        "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "reddit_seed_total": len(seeds),
        "single_post_all4_count": single_post_complete,
        "stitched_authors_tested": len(stitched_results),
        "stitched_all4_count": stitched_complete,
        "reddit_stitched": stitched_results,
        "blogs": blogs,
    }
    out_file.write_text(json.dumps(final_payload, indent=2), encoding="utf-8")
    print(f"\nSaved {args.preset} batch candidates to {out_file}")
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
        from ivf_db.saturation_logger import log_crawl_run_to_spreadsheet

        log_crawl_run_to_spreadsheet(
            started_ts=pilot_start_ts,
            finished_ts=time.time(),
            crawl_mode="preset",
            wave_or_query=args.preset,
            raw_files=[out_file],
            new_raw_timelines=len(stitched_results) + len(blogs),
            new_all4_candidates=stitched_complete + sum(1 for b in blogs if (b.get("metrics") or {}).get("all_four_axes")),
            search_hits_checked=len(seeds),
            already_seen_skipped=sum(1 for s in seeds if s.get("author") in already_stitched),
        )
    except Exception as exc:
        print(f"[warn] Could not update saturation log: {exc}")


if __name__ == "__main__":
    main()
