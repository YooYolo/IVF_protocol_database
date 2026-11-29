"""Zero-dependency LLM extraction, normalization, and batch manifest tracking for IVF cycles."""

import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from ivf_db.pipeline import evaluate_completeness_gate

CLINICAL_SIGNAL_RE = re.compile(
    r"\b("
    r"stim|stims|sd\d+|gonal|follistim|menopur|cetrotide|ganirelix|cetrorelix|"
    r"lupron|pregnyl|ovidrel|novarel|omnitrope|provera|letrozole|clomid|bravelle|pergoveris|"
    r"follicle|follicles|mm|estradiol|e2|amh|afc|fsh|progesterone|lining|endometrium|"
    r"trigger|triggered|retrieved|retrieval|er\b|mature|mii|fertiliz|icsi|blast|blasts|"
    r"euploid|euploids|aneuploid|mosaic|pgt|unaffected|fet\b|transfer|beta|dpt|"
    r"pregnant|pregnancy|heartbeat|graduat\w+|live\s+birth|gave\s+birth|born|delivered|baby"
    r")\b",
    re.IGNORECASE,
)

EXTRACTION_SYSTEM_PROMPT = """You are an expert Reproductive Endocrinology clinical data extractor.
Your task is to parse longitudinal patient IVF stimulation logs into structured JSON records.

CRITICAL EXTRACTION RULES:
1. Extract ONLY actual IVF ovarian stimulation cycles experienced by the patient (or distinct posters in a forum thread).
   - For a Reddit author timeline: ONLY extract the author's OWN IVF cycle(s). Ignore numbers quoted when replying to or advising other users.
   - If the author/page describes multiple distinct IVF cycles (e.g., Cycle 1 and Cycle 2, or multiple users sharing logs in one forum thread), output a separate object in `cycles` for each cycle.
   - If NO longitudinal IVF stimulation cycle with monitoring/dosage details is present, return `{"cycles": []}`.
2. NEVER invent, interpolate, or guess missing values. Use `null` whenever a metric is not explicitly stated.
   - In `ultrasound`, ONLY populate `right_follicles_mm`, `left_follicles_mm`, or `combined_follicles_mm` with explicit individual follicle measurements. If a post only states a follicle count and a size range/threshold (e.g., `"Left ovary measured 15 follicles ranging from 24.4mm down to 10.3mm, Right measured 12 follicles from 23.1mm down to 8.7mm, 27 total"`), leave the `*_follicles_mm` arrays EMPTY (`[]`), set `measured_follicle_count: 27`, and record the exact quoted ultrasound text in `small_unmeasured_note`! Do NOT put range endpoints `[24.4, 10.3]` into `*_follicles_mm` as if only 2 follicles were measured.
3. Convert 2D or 3D follicle dimensions (e.g., `18x14 mm` or `19x14x11 mm`) into their arithmetic mean diameter in millimeters (e.g., `16.0`, `14.7`).
4. Map `stim_day`:
   - Use `0` for Baseline ultrasound/bloodwork (prior to starting gonadotropins).
   - Use `1..N` for Stimulation Days. Note carefully when a patient says "after 4 nights of stims" -> that morning scan is `stim_day: 5` (or `4` if clinic counts completed nights; be consistent across the cycle and record `cycle_day` if stated).
5. Capture daily gonadotropin & antagonist dosages in `daily_monitoring[].medications` AND note any mid-cycle dose increases/decreases in `dose_change_note`. If a patient states "kept 225 Gonal + 150 Menopur from Day 1 to Day 9", populate the start day and scan days with those active medications/doses.
6. Standardize `trigger_category` strictly to one of: `"lupron_only"`, `"dual_trigger"`, `"hcg_only"`, or `null`.
7. Standardize `fertilization_method` strictly to one of: `"ICSI"`, `"Conventional_IVF"`, `"Split_IVF_ICSI"`, or `null`.
8. Carefully inspect ALL later/follow-up posts and comments in the timeline for post-retrieval outcomes:
   - `euploid_blasts`: integer count of PGT-A euploid (chromosomally normal) blastocysts from that specific retrieval (use `0` if PGT-A tested and 0 were euploid; `null` if untested or pending).
   - `pgt_m_unaffected_euploid`: integer count of embryos both PGT-A euploid and PGT-M unaffected/transferable when PGT-M was performed (`null` otherwise).
   - `live_births`: integer count of live births resulting from embryos created in that specific retrieval (`1` for singleton birth, `2` for twins, `0` if all embryos from that retrieval were transferred without a live birth, or `null` if transfers are still pending or ongoing pregnancy has not delivered yet — note any ongoing clinical pregnancy / weeks gestation in `outcomes.notes`).

OUTPUT JSON FORMAT (return ONLY valid JSON matching this structure):
{
  "cycles": [
    {
      "cycle_label": "c1",
      "poster_handle": "string or null",
      "cycle_date_approx": "YYYY-MM or YYYY or null",
      "source_urls_used": ["https://..."],
      "patient_baseline": {
        "age": 33,
        "bmi": 20.0,
        "amh_ng_ml": 2.23,
        "afc_total": 24,
        "afc_right": 14,
        "afc_left": 10,
        "baseline_e2_pg_ml": 24.0,
        "baseline_fsh_iu_l": 9.7,
        "baseline_lh_miu_ml": null,
        "diagnoses": ["string"],
        "genetic_testing_plan": ["PGT-A", "PGT-M"]
      },
      "protocol": {
        "cycle_number": 1,
        "protocol_type": "GnRH-Antagonist",
        "priming": {
          "type": "OCP | Luteal Estradiol | None | Other or null",
          "duration_days": 5,
          "break_days_before_stim": 2,
          "details": "string or null"
        },
        "starting_gonadotropin_total_iu": 375,
        "total_stim_days": 9,
        "antagonist_drug": "Cetrotide | Ganirelix | Provera | null",
        "antagonist_start_stim_day": 6,
        "adjuncts": ["Omnitrope"],
        "trigger": {
          "stim_day": 9,
          "trigger_category": "lupron_only",
          "medications": [
            { "drug": "Leuprolide Acetate (Lupron)", "dose": 2.0, "unit": "mg" }
          ],
          "hours_before_retrieval": 36.0
        },
        "fertilization_method": "ICSI"
      },
      "daily_monitoring": [
        {
          "stim_day": 6,
          "cycle_day": null,
          "medications": [
            { "drug": "Gonal-F", "dose": 225, "unit": "IU", "timing": "PM", "dose_change_note": null },
            { "drug": "Menopur", "dose": 150, "unit": "IU", "timing": "AM", "dose_change_note": null },
            { "drug": "Cetrotide", "dose": 0.25, "unit": "mg", "timing": "AM", "dose_change_note": "Started today" }
          ],
          "hormones": {
            "e2_pg_ml": 1093.0,
            "p4_ng_ml": 1.11,
            "lh_miu_ml": null,
            "fsh_iu_l": null
          },
          "ultrasound": {
            "endometrium_mm": 11.4,
            "endometrium_pattern": "trilaminar",
            "right_follicles_mm": [14.5, 12.5, 12.0],
            "left_follicles_mm": [13.5, 12.5, 10.5],
            "combined_follicles_mm": [],
            "measured_follicle_count": 6,
            "small_unmeasured_note": "R: 5+ small (<10mm)"
          },
          "notes": "string or null"
        }
      ],
      "outcomes": {
        "eggs_retrieved": 18,
        "mature_mii": 12,
        "maturity_rate_pct": 66.7,
        "fertilized_2pn": 11,
        "fertilization_rate_pct": 91.7,
        "day3_embryos": 11,
        "blastocysts_total": 7,
        "blastocyst_rate_pct": 63.6,
        "euploid_blasts": null,
        "pgt_m_unaffected_euploid": null,
        "live_births": null,
        "notes": "string or null"
      }
    }
  ]
}
"""


def load_dotenv_if_present(env_path: Path) -> None:
    """Load simple KEY=VALUE pairs from `.env` without overriding existing env vars."""
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def slugify(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", value.strip())
    return cleaned.strip("_")[:36] or "anon"


def filter_reddit_timeline_for_prompt(
    stitched_entry: Dict[str, Any], max_chars: int = 32000
) -> Tuple[str, List[str]]:
    """Build a compact, chronological prompt transcript from an author's stitched Reddit timeline.

    Retains all submissions (`post`), outcome follow-ups (`is_outcome_followup`), and comments
    containing clinical/outcome terms. Preserves both stimulation logs (head) and long-horizon
    euploid/live-birth follow-ups (tail) if middle chatter exceeds `max_chars`.
    """
    author = stitched_entry.get("author", "unknown")
    timeline = stitched_entry.get("timeline") or []

    stim_blocks: List[str] = []
    followup_blocks: List[str] = []
    urls_used: List[str] = []
    seen_urls = set()

    for item in timeline:
        itype = item.get("type", "comment")
        is_fu = bool(item.get("is_outcome_followup"))
        title = (item.get("title") or "").strip()
        text = (item.get("text") or "").strip()
        url = item.get("url") or ""
        ts = item.get("created_utc") or 0
        date_str = time.strftime("%Y-%m-%d", time.gmtime(ts)) if ts else "unknown-date"

        combined = f"{title}\n{text}".strip()
        if not combined:
            continue
        if itype != "post" and not is_fu and not CLINICAL_SIGNAL_RE.search(combined):
            continue

        fu_tag = " [POST-ER OUTCOME FOLLOW-UP]" if is_fu else ""
        header = f"=== [{itype.upper()}{fu_tag} by u/{author} on {date_str} | URL: {url}]"
        if title:
            header += f"\nTitle: {title}"
        block = f"{header}\n{text}"
        if is_fu:
            followup_blocks.append(block)
        else:
            stim_blocks.append(block)
        if url and url not in seen_urls:
            seen_urls.add(url)
            urls_used.append(url)

    stim_str = "\n\n".join(stim_blocks)
    fu_str = "\n\n".join(followup_blocks)
    if fu_str:
        if len(stim_str) + len(fu_str) > max_chars:
            fu_budget = min(len(fu_str), max_chars // 3)
            stim_budget = max_chars - fu_budget - 80
            transcript = (
                stim_str[:stim_budget]
                + "\n...[middle comments truncated]...\n\n"
                + fu_str[-fu_budget:]
            )
        else:
            transcript = f"{stim_str}\n\n{fu_str}" if stim_str else fu_str
    else:
        transcript = stim_str
        if len(transcript) > max_chars:
            transcript = transcript[:max_chars] + "\n...[truncated]..."

    prompt = (
        f"SOURCE TYPE: Stitched Reddit timeline for author `u/{author}`.\n"
        f"Extract ONLY `u/{author}`'s own IVF stimulation cycle(s).\n\n"
        f"{transcript}"
    )
    return prompt, urls_used


def prepare_blog_for_prompt(
    blog_entry: Dict[str, Any], max_chars: int = 28000
) -> Tuple[str, List[str]]:
    url = blog_entry.get("url", "")
    text = (blog_entry.get("excerpt_text") or blog_entry.get("text") or "")[:max_chars]
    prompt = (
        f"SOURCE TYPE: Web IVF forum thread or personal cycle blog.\n"
        f"URL: {url}\n"
        f"Extract each distinct patient longitudinal IVF stimulation cycle found on this page.\n\n"
        f"{text}"
    )
    return prompt, ([url] if url else [])


def parse_llm_json(raw_text: str) -> Dict[str, Any]:
    """Robustly parse JSON object from LLM text output (stripping markdown fences if any)."""
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        data = json.loads(cleaned)
        if isinstance(data, list):
            return {"cycles": data}
        if isinstance(data, dict):
            return data
    except json.JSONDecodeError:
        # Attempt to locate outermost JSON object
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end != -1 and end > start:
            return json.loads(cleaned[start : end + 1])
        raise
    return {"cycles": []}


def _to_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        m = re.search(r"-?\d+(?:\.\d+)?", val.replace(",", ""))
        return float(m.group(0)) if m else None
    return None


def _to_int(val: Any) -> Optional[int]:
    f = _to_float(val)
    return int(round(f)) if f is not None else None


def _clean_num_list(vals: Any) -> List[float]:
    if not isinstance(vals, list):
        return []
    out: List[float] = []
    for v in vals:
        fv = _to_float(v)
        if fv is not None and 0 < fv < 60:
            out.append(round(fv, 1))
    return sorted(out, reverse=True)


def normalize_extracted_cycle(
    raw_cycle: Dict[str, Any],
    default_platform: str,
    default_subforum: Optional[str],
    default_author: Optional[str],
    fallback_urls: List[str],
    stitched_count: int,
    cycle_idx: int,
) -> Dict[str, Any]:
    """Coerce LLM-extracted cycle JSON into strict schema compliance and compute derived rates."""
    poster = raw_cycle.get("poster_handle") or default_author or "anon"
    cnum = _to_int((raw_cycle.get("protocol") or {}).get("cycle_number"))
    label = raw_cycle.get("cycle_label") or (f"c{cnum}" if cnum else f"c{cycle_idx}")
    label_slug = slugify(str(label))

    if default_platform == "reddit":
        case_id = f"reddit_{slugify(poster)}_{label_slug}"
    else:
        domain = ""
        if fallback_urls:
            netloc = urlparse(fallback_urls[0]).netloc.replace("www.", "").replace("community.", "")
            domain = slugify(netloc.split(".")[0])
        prefix = f"{default_platform}_{domain}" if domain else default_platform
        case_id = f"{prefix}_{slugify(poster)}_{label_slug}"

    urls_used = [u for u in (raw_cycle.get("source_urls_used") or []) if isinstance(u, str) and u]
    if not urls_used:
        urls_used = list(fallback_urls)

    rb = raw_cycle.get("patient_baseline") or {}
    baseline = {
        "age": _to_float(rb.get("age")),
        "bmi": _to_float(rb.get("bmi")),
        "amh_ng_ml": _to_float(rb.get("amh_ng_ml")),
        "afc_total": _to_int(rb.get("afc_total")),
        "afc_right": _to_int(rb.get("afc_right")),
        "afc_left": _to_int(rb.get("afc_left")),
        "baseline_e2_pg_ml": _to_float(rb.get("baseline_e2_pg_ml")),
        "baseline_fsh_iu_l": _to_float(rb.get("baseline_fsh_iu_l")),
        "baseline_lh_miu_ml": _to_float(rb.get("baseline_lh_miu_ml")),
        "diagnoses": [str(x) for x in (rb.get("diagnoses") or []) if x],
        "genetic_testing_plan": [str(x) for x in (rb.get("genetic_testing_plan") or []) if x],
    }
    if (
        baseline["afc_total"] is None
        and baseline["afc_right"] is not None
        and baseline["afc_left"] is not None
    ):
        baseline["afc_total"] = baseline["afc_right"] + baseline["afc_left"]

    rp = raw_cycle.get("protocol") or {}
    rprim = rp.get("priming") or {}
    rtrig = rp.get("trigger") or {}
    trig_cat = rtrig.get("trigger_category")
    if trig_cat not in ("lupron_only", "dual_trigger", "hcg_only", None):
        low_tc = str(trig_cat).lower()
        if "dual" in low_tc:
            trig_cat = "dual_trigger"
        elif "lupron" in low_tc:
            trig_cat = "lupron_only"
        elif "hcg" in low_tc or "ovidrel" in low_tc or "pregnyl" in low_tc:
            trig_cat = "hcg_only"
        else:
            trig_cat = None

    fert_method = rp.get("fertilization_method")
    if fert_method not in ("ICSI", "Conventional_IVF", "Split_IVF_ICSI", None):
        low_fm = str(fert_method).lower()
        if "split" in low_fm:
            fert_method = "Split_IVF_ICSI"
        elif "icsi" in low_fm:
            fert_method = "ICSI"
        elif "conv" in low_fm or "ivf" in low_fm:
            fert_method = "Conventional_IVF"
        else:
            fert_method = None

    protocol = {
        "cycle_number": cnum,
        "protocol_type": str(rp.get("protocol_type") or "Unknown"),
        "priming": {
            "type": rprim.get("type"),
            "duration_days": _to_int(rprim.get("duration_days")),
            "break_days_before_stim": _to_int(rprim.get("break_days_before_stim")),
            "details": rprim.get("details"),
        },
        "starting_gonadotropin_total_iu": _to_float(rp.get("starting_gonadotropin_total_iu")),
        "total_stim_days": _to_int(rp.get("total_stim_days")),
        "antagonist_drug": rp.get("antagonist_drug"),
        "antagonist_start_stim_day": _to_int(rp.get("antagonist_start_stim_day")),
        "adjuncts": [str(x) for x in (rp.get("adjuncts") or []) if x],
        "trigger": {
            "stim_day": _to_int(rtrig.get("stim_day")),
            "trigger_category": trig_cat,
            "medications": [
                {
                    "drug": str(m.get("drug")),
                    "dose": m.get("dose"),
                    "unit": m.get("unit"),
                }
                for m in (rtrig.get("medications") or [])
                if isinstance(m, dict) and m.get("drug")
            ],
            "hours_before_retrieval": _to_float(rtrig.get("hours_before_retrieval")),
        },
        "fertilization_method": fert_method,
    }

    # Deduplicate and sort daily_monitoring by stim_day
    by_day: Dict[int, Dict[str, Any]] = {}
    for entry in raw_cycle.get("daily_monitoring") or []:
        if not isinstance(entry, dict):
            continue
        sday = _to_int(entry.get("stim_day"))
        if sday is None or sday < 0 or sday > 30:
            continue
        rh = entry.get("hormones") or {}
        rus = entry.get("ultrasound") or {}
        rf = _clean_num_list(rus.get("right_follicles_mm"))
        lf = _clean_num_list(rus.get("left_follicles_mm"))
        cf = _clean_num_list(rus.get("combined_follicles_mm"))
        mcount = _to_int(rus.get("measured_follicle_count"))
        if mcount is None and (rf or lf or cf):
            mcount = len(rf) + len(lf) + len(cf)

        meds_clean = []
        for m in entry.get("medications") or []:
            if isinstance(m, dict) and m.get("drug"):
                meds_clean.append(
                    {
                        "drug": str(m["drug"]),
                        "dose": _to_float(m.get("dose")),
                        "unit": m.get("unit"),
                        "timing": m.get("timing"),
                        "dose_change_note": m.get("dose_change_note"),
                    }
                )

        norm_entry = {
            "stim_day": sday,
            "cycle_day": _to_int(entry.get("cycle_day")),
            "medications": meds_clean,
            "hormones": {
                "e2_pg_ml": _to_float(rh.get("e2_pg_ml")),
                "p4_ng_ml": _to_float(rh.get("p4_ng_ml")),
                "lh_miu_ml": _to_float(rh.get("lh_miu_ml")),
                "fsh_iu_l": _to_float(rh.get("fsh_iu_l")),
            },
            "ultrasound": {
                "endometrium_mm": _to_float(rus.get("endometrium_mm")),
                "endometrium_pattern": rus.get("endometrium_pattern"),
                "right_follicles_mm": rf,
                "left_follicles_mm": lf,
                "combined_follicles_mm": cf,
                "measured_follicle_count": mcount,
                "small_unmeasured_note": rus.get("small_unmeasured_note"),
            },
            "notes": entry.get("notes"),
        }
        if sday in by_day:
            # Merge medications and keep non-null fields
            existing = by_day[sday]
            existing["medications"].extend(norm_entry["medications"])
            for k, v in norm_entry["hormones"].items():
                if existing["hormones"].get(k) is None and v is not None:
                    existing["hormones"][k] = v
            for k, v in norm_entry["ultrasound"].items():
                if not existing["ultrasound"].get(k) and v:
                    existing["ultrasound"][k] = v
        else:
            by_day[sday] = norm_entry

    daily_sorted = [by_day[k] for k in sorted(by_day.keys())]

    ro = raw_cycle.get("outcomes") or {}
    er = _to_int(ro.get("eggs_retrieved"))
    mii = _to_int(ro.get("mature_mii"))
    fert = _to_int(ro.get("fertilized_2pn"))
    blasts = _to_int(ro.get("blastocysts_total"))

    m_rate = _to_float(ro.get("maturity_rate_pct"))
    if m_rate is None and er and mii is not None:
        m_rate = round((mii / er) * 100.0, 1)

    f_rate = _to_float(ro.get("fertilization_rate_pct"))
    if f_rate is None and mii and fert is not None:
        f_rate = round((fert / mii) * 100.0, 1)

    b_rate = _to_float(ro.get("blastocyst_rate_pct"))
    if b_rate is None and fert and blasts is not None:
        b_rate = round((blasts / fert) * 100.0, 1)

    outcomes = {
        "eggs_retrieved": er,
        "mature_mii": mii,
        "maturity_rate_pct": m_rate,
        "fertilized_2pn": fert,
        "fertilization_rate_pct": f_rate,
        "day3_embryos": _to_int(ro.get("day3_embryos")),
        "blastocysts_total": blasts,
        "blastocyst_rate_pct": b_rate,
        "euploid_blasts": _to_int(ro.get("euploid_blasts")),
        "pgt_m_unaffected_euploid": _to_int(ro.get("pgt_m_unaffected_euploid")),
        "live_births": _to_int(ro.get("live_births")),
        "notes": ro.get("notes"),
    }

    record: Dict[str, Any] = {
        "case_id": case_id,
        "source": {
            "platform": default_platform,
            "subforum": default_subforum,
            "author_handle": poster,
            "urls": urls_used,
            "stitched_post_count": stitched_count,
            "cycle_date_approx": raw_cycle.get("cycle_date_approx"),
        },
        "patient_baseline": baseline,
        "protocol": protocol,
        "daily_monitoring": daily_sorted,
        "outcomes": outcomes,
    }
    evaluate_completeness_gate(record)
    return record


class LLMClient:
    """Multi-provider zero-dependency REST LLM client via macOS native `curl`."""

    DEFAULT_MODELS = {
        "gemini": "gemini-2.5-flash",
        "openai": "gpt-4o-mini",
        "anthropic": "claude-sonnet-4-20250514",
        "ollama": "qwen2.5:14b",
    }

    def __init__(self, provider: str = "auto", model: Optional[str] = None) -> None:
        self.provider = self._resolve_provider(provider)
        self.model = model or os.environ.get("IVF_LLM_MODEL") or self.DEFAULT_MODELS[self.provider]

    @staticmethod
    def _resolve_provider(provider: str) -> str:
        if provider != "auto":
            return provider
        if os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"):
            return "gemini"
        if os.environ.get("OPENAI_API_KEY"):
            return "openai"
        if os.environ.get("ANTHROPIC_API_KEY"):
            return "anthropic"
        if os.environ.get("OLLAMA_HOST"):
            return "ollama"
        raise RuntimeError(
            "No LLM API key detected. Set GEMINI_API_KEY (or GOOGLE_API_KEY), "
            "OPENAI_API_KEY, ANTHROPIC_API_KEY, or pass `--provider ollama`."
        )

    def _curl_post_json(
        self, url: str, headers: List[str], payload: Dict[str, Any], timeout: int = 90
    ) -> Dict[str, Any]:
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
            json.dump(payload, tf)
            tmp_path = tf.name

        try:
            for attempt in range(3):
                cmd = [
                    "/usr/bin/curl",
                    "-sS",
                    "--max-time",
                    str(timeout),
                    "-X",
                    "POST",
                    "-H",
                    "Content-Type: application/json",
                ]
                for h in headers:
                    cmd.extend(["-H", h])
                cmd.extend(["--data-binary", f"@{tmp_path}", url])

                res = subprocess.run(cmd, capture_output=True, text=True)
                if res.returncode != 0:
                    if attempt < 2:
                        time.sleep(2 ** (attempt + 1))
                        continue
                    raise RuntimeError(f"curl failed (rc={res.returncode}): {res.stderr.strip()}")

                data = json.loads(res.stdout)
                if isinstance(data, dict) and "error" in data and data["error"]:
                    err_str = json.dumps(data["error"])
                    if any(code in err_str for code in ("429", "503", "rate", "overloaded")) and attempt < 2:
                        time.sleep(3 ** (attempt + 1))
                        continue
                    raise RuntimeError(f"API error from {self.provider}: {err_str[:300]}")
                return data
            raise RuntimeError("Exhausted retries")
        finally:
            Path(tmp_path).unlink(missing_ok=True)

    def extract_cycles_json(self, user_prompt: str) -> Dict[str, Any]:
        if self.provider == "gemini":
            api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
            if not api_key:
                raise RuntimeError("Missing GEMINI_API_KEY or GOOGLE_API_KEY")
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{self.model}:generateContent?key={api_key}"
            )
            payload = {
                "systemInstruction": {"parts": [{"text": EXTRACTION_SYSTEM_PROMPT}]},
                "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                "generationConfig": {
                    "temperature": 0.0,
                    "responseMimeType": "application/json",
                },
            }
            resp = self._curl_post_json(url, [], payload)
            text = (
                resp["candidates"][0]["content"]["parts"][0]["text"]
            )
            return parse_llm_json(text)

        if self.provider == "openai":
            api_key = os.environ.get("OPENAI_API_KEY")
            if not api_key:
                raise RuntimeError("Missing OPENAI_API_KEY")
            base_url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
            url = f"{base_url}/chat/completions"
            payload = {
                "model": self.model,
                "temperature": 0.0,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": EXTRACTION_SYSTEM_PROMPT},
                    {"role": "user", "content": user_prompt},
                ],
            }
            resp = self._curl_post_json(url, [f"Authorization: Bearer {api_key}"], payload)
            text = resp["choices"][0]["message"]["content"]
            return parse_llm_json(text)

        if self.provider == "anthropic":
            api_key = os.environ.get("ANTHROPIC_API_KEY")
            if not api_key:
                raise RuntimeError("Missing ANTHROPIC_API_KEY")
            url = "https://api.anthropic.com/v1/messages"
            payload = {
                "model": self.model,
                "max_tokens": 8192,
                "temperature": 0.0,
                "system": EXTRACTION_SYSTEM_PROMPT,
                "messages": [
                    {
                        "role": "user",
                        "content": user_prompt + "\n\nRespond ONLY with the raw JSON object.",
                    }
                ],
            }
            headers = [
                f"x-api-key: {api_key}",
                "anthropic-version: 2023-06-01",
            ]
            resp = self._curl_post_json(url, headers, payload)
            text = resp["content"][0]["text"]
            return parse_llm_json(text)

        if self.provider == "ollama":
            host = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
            url = f"{host}/api/chat"
            payload = {
                "model": self.model,
                "stream": False,
                "format": "json",
                "options": {"temperature": 0.0},
                "messages": [
                    {"role": "system", "content": EXTRACTION_SYSTEM_PROMPT},
                    {"role": "user", "content": user_prompt},
                ],
            }
            resp = self._curl_post_json(url, [], payload, timeout=180)
            text = resp["message"]["content"]
            return parse_llm_json(text)

        raise ValueError(f"Unsupported provider: {self.provider}")
