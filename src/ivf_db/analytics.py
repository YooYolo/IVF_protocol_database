"""Domain analytics for IVF dashboard: dosing trajectories, daily med lanes, cohort growth, and cycle comparison."""

import re
from typing import Any, Dict, List, Optional, Tuple

RFSH_KEYWORDS = ("gonal", "follistim", "bravelle", "pergoveris", "puregon", "elonva")
HMG_KEYWORDS = ("menopur", "merional", "low-dose hcg", "low dose hcg", "hmg")
ANTAGONIST_KEYWORDS = (
    "cetrorelix",
    "cetrotide",
    "ganirelix",
    "orgalutran",
    "provera",
    "medroxyprogesterone",
    "progesterone priming",
    "progestin",
    "slynd",
    "drospirenone",
    "microdose lupron",
    "micro-dose lupron",
)
TRIGGER_KEYWORDS = ("lupron", "leuprolide", "pregnyl", "ovidrel", "novarel", "hcg", "decapentyl")

COHORT_MODES = ("fixed_rank", "tertile", "size_band")


def categorize_medication(drug_name: str, is_trigger_day: bool, note: Optional[str] = None) -> str:
    """Map a medication entry to one of: 'rfsh', 'menopur', 'antagonist', 'trigger', 'other'."""
    low = drug_name.lower()
    note_low = (note or "").lower()

    if "trigger" in note_low and "before trigger" not in note_low:
        return "trigger"
    if any(k in low for k in ANTAGONIST_KEYWORDS):
        return "antagonist"
    if any(k in low for k in RFSH_KEYWORDS):
        return "rfsh"
    if any(k in low for k in HMG_KEYWORDS):
        return "menopur"
    if any(k in low for k in TRIGGER_KEYWORDS):
        if is_trigger_day or "pregnyl" in low or "ovidrel" in low or "novarel" in low:
            return "trigger"
        if "lupron" in low or "leuprolide" in low:
            return "trigger"
    return "other"


def classify_dosing_pattern(record: Dict[str, Any]) -> str:
    """Classify stimulation gonadotropin trajectory into 'steady', 'step_up', 'step_down', or 'mixed'.

    Evaluates per-drug dosage sequences across stimulation days (avoiding false step changes
    from staggered AM/PM starts on Day 1 or partial final doses right before trigger) and also
    checks explicit `dose_change_note` annotations.
    """
    proto = record.get("protocol") or {}
    if proto.get("dosing_pattern") in ("steady", "step_up", "step_down", "mixed"):
        return proto["dosing_pattern"]

    daily = sorted(record.get("daily_monitoring") or [], key=lambda d: d.get("stim_day", 0))
    trigger_day = ((proto.get("trigger") or {}).get("stim_day")) or proto.get("total_stim_days") or 99

    per_drug_by_day: Dict[str, Dict[int, float]] = {}
    saw_up_note = False
    saw_down_note = False

    for entry in daily:
        sday = entry.get("stim_day", 0)
        if sday <= 0:
            continue
        for med in entry.get("medications") or []:
            drug = str(med.get("drug") or "")
            cat = categorize_medication(drug, sday == trigger_day, med.get("dose_change_note"))
            if cat not in ("rfsh", "menopur"):
                continue

            note = str(med.get("dose_change_note") or "").lower()
            if "before trigger" in note:
                continue

            if any(
                w in note
                for w in ("increas", "stepped up", "step up", "ramped", "added day")
            ) or re.search(r"\d+\s*->\s*\d+", note):
                arrow = re.findall(r"(\d+(?:\.\d+)?)\s*->\s*(\d+(?:\.\d+)?)", note)
                if arrow:
                    for a, b in arrow:
                        if float(b) > float(a):
                            saw_up_note = True
                        elif float(b) < float(a):
                            saw_down_note = True
                elif "added day" in note and sday >= 4:
                    saw_up_note = True
                elif any(w in note for w in ("increas", "stepped up", "step up", "ramped")):
                    saw_up_note = True

            if any(w in note for w in ("decreas", "stepped down", "step down", "dropped", "lower")):
                saw_down_note = True

            dose = med.get("dose")
            if dose is not None:
                key = drug.strip().lower()
                day_bucket = per_drug_by_day.setdefault(key, {})
                day_bucket[sday] = day_bucket.get(sday, 0.0) + float(dose)

    saw_up = saw_up_note
    saw_down = saw_down_note

    for _, day_map in per_drug_by_day.items():
        seq = sorted(day_map.items())
        if len(seq) < 2:
            continue
        for i in range(1, len(seq)):
            prev_d = seq[i - 1][1]
            curr_d = seq[i][1]
            if curr_d > prev_d + 1e-6:
                saw_up = True
            elif curr_d < prev_d - 1e-6:
                saw_down = True

    if saw_up and saw_down:
        return "mixed"
    if saw_up:
        return "step_up"
    if saw_down:
        return "step_down"
    return "steady"


def expand_daily_medication_lanes(record: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Build day-by-day medication arrow items for the visualization bottom swimlane.

    Features:
      * Aggregates multiple same-day entries within the same medication category.
      * Forward-fills per-category active continuous medications (`rfsh`, `menopur`, `antagonist`)
        across intermediate days on sparse checkpoint logs (even when another category changes dose
        on a checkpoint day, avoiding missing-arrow gaps).
      * Synthesizes the `antagonist` lane from `protocol.antagonist_drug` + `antagonist_start_stim_day`
        when a sparse record only captured suppression metadata at the protocol level.
      * Annotates every daily lane item with `change_type` ('start', 'step_up', 'step_down',
        'steady', 'pre_trigger_partial', 'trigger'), `prev_dose`, and `delta_dose`.
    """
    proto = record.get("protocol") or {}
    trig_info = proto.get("trigger") or {}
    stim_days = proto.get("total_stim_days")
    trig_day = trig_info.get("stim_day") or stim_days

    daily = sorted(record.get("daily_monitoring") or [], key=lambda d: d.get("stim_day", 0))
    explicit_by_day_cat: Dict[int, Dict[str, Dict[str, Any]]] = {}

    for d in daily:
        sd = d.get("stim_day", 0)
        if sd <= 0 or not d.get("medications"):
            continue
        is_trig = trig_day is not None and sd == trig_day
        for m in d.get("medications") or []:
            drug = str(m.get("drug") or "").strip()
            if not drug:
                continue
            note = str(m.get("dose_change_note") or "").strip()
            cat = categorize_medication(drug, is_trig, note)
            dose_val = float(m["dose"]) if m.get("dose") is not None else None
            unit = str(m.get("unit") or "").strip()
            timing = str(m.get("timing") or "").strip()

            day_cats = explicit_by_day_cat.setdefault(sd, {})
            dose_fmt = (
                f"{int(dose_val) if dose_val.is_integer() else dose_val} {unit}".strip()
                if dose_val is not None
                else ""
            )
            detail_str = f"{drug} {dose_fmt}".strip()
            if cat not in day_cats:
                day_cats[cat] = {
                    "stim_day": sd,
                    "category": cat,
                    "drugs": [drug],
                    "details": [detail_str],
                    "dose": dose_val if cat != "trigger" else None,
                    "unit": unit if cat != "trigger" else "",
                    "timings": [timing] if timing else [],
                    "notes": [note] if note else [],
                    "inferred": False,
                }
            else:
                agg = day_cats[cat]
                if drug not in agg["drugs"]:
                    agg["drugs"].append(drug)
                if detail_str not in agg["details"]:
                    agg["details"].append(detail_str)
                if cat != "trigger" and dose_val is not None:
                    if not agg["unit"] or not unit or agg["unit"].lower() == unit.lower():
                        agg["dose"] = (agg["dose"] or 0.0) + dose_val
                        if not agg["unit"] and unit:
                            agg["unit"] = unit
                    else:
                        agg["dose"] = None
                if timing and timing not in agg["timings"]:
                    agg["timings"].append(timing)
                if note and note not in agg["notes"]:
                    agg["notes"].append(note)

    max_day = max([trig_day or 0, stim_days or 0] + [d.get("stim_day", 0) for d in daily])
    if max_day <= 0:
        return []

    non_trigger_med_days = [
        sd for sd in explicit_by_day_cat if trig_day is None or sd < trig_day
    ]
    is_dense = len(non_trigger_med_days) >= max(1, (stim_days or max_day) - 2)
    end_gonadotropin_day = stim_days or (trig_day - 1 if trig_day else max_day)
    if trig_day is not None and end_gonadotropin_day >= trig_day:
        # On sparse logs where stim_days == trig_day, stim injections run Days 1..trig_day-1 (or trig_day if explicitly logged)
        if not is_dense:
            end_gonadotropin_day = max(1, trig_day)

    events: List[Dict[str, Any]] = []
    active_carry: Dict[str, Dict[str, Any]] = {}

    for day in range(1, max_day + 1):
        is_trig = trig_day is not None and day == trig_day
        day_cats = explicit_by_day_cat.get(day, {})

        for cat in ("rfsh", "menopur", "antagonist", "other", "trigger"):
            if cat in day_cats:
                raw = day_cats[cat]
                note_joined = "; ".join(raw["notes"])
                note_low = note_joined.lower()
                item = {
                    "stim_day": day,
                    "category": cat,
                    "drug": " + ".join(raw["details"]) if cat == "trigger" else " + ".join(raw["drugs"]),
                    "dose": raw["dose"],
                    "unit": raw["unit"],
                    "timing": "/".join(raw["timings"]),
                    "note": note_joined,
                    "inferred": False,
                }
                if raw["dose"] == 0 and any(w in note_low for w in ("stop", "discontinu", "held", "coast")):
                    active_carry.pop(cat, None)
                    continue

                events.append(item)
                if cat in ("rfsh", "menopur", "antagonist") and not is_trig:
                    if any(w in note_low for w in ("stop", "discontinu", "final")):
                        active_carry.pop(cat, None)
                    elif "before trigger" not in note_low:
                        active_carry[cat] = item
            elif (
                not is_dense
                and cat in ("rfsh", "menopur", "antagonist")
                and cat in active_carry
                and day <= end_gonadotropin_day
            ):
                if is_trig and cat in ("rfsh", "menopur"):
                    continue
                carried = active_carry[cat]
                events.append(
                    {
                        "stim_day": day,
                        "category": cat,
                        "drug": carried["drug"],
                        "dose": carried["dose"],
                        "unit": carried["unit"],
                        "timing": carried["timing"],
                        "note": "",
                        "inferred": True,
                    }
                )

        # Ensure trigger arrow appears on trigger_day even if only stored in protocol.trigger
        if is_trig and not any(e["stim_day"] == day and e["category"] == "trigger" for e in events):
            t_meds = trig_info.get("medications") or []
            if t_meds:
                label = " + ".join(
                    f"{tm.get('drug')} {tm.get('dose') or ''} {tm.get('unit') or ''}".strip()
                    for tm in t_meds
                )
            elif trig_info.get("trigger_category"):
                label = str(trig_info["trigger_category"]).replace("_", " ").title()
            else:
                label = "Trigger"
            events.append(
                {
                    "stim_day": day,
                    "category": "trigger",
                    "drug": label,
                    "dose": None,
                    "unit": "",
                    "timing": "Trigger",
                    "note": "Final maturation trigger",
                    "inferred": False,
                }
            )

    # Fallback: synthesize antagonist/suppression lane if recorded only in `protocol` metadata
    has_antagonist = any(e["category"] == "antagonist" for e in events)
    ant_drug = str(proto.get("antagonist_drug") or "").strip()
    ant_start = proto.get("antagonist_start_stim_day")
    if not has_antagonist and ant_drug and ant_start is not None and int(ant_start) >= 1:
        ant_end = trig_day if trig_day is not None else end_gonadotropin_day
        # Avoid pre-trigger day overflow when stim_days < trig_day
        if stim_days and trig_day and trig_day > stim_days:
            ant_end = stim_days
        elif trig_day and not is_dense:
            ant_end = max(int(ant_start), trig_day - 1)
        for day in range(int(ant_start), int(ant_end) + 1):
            events.append(
                {
                    "stim_day": day,
                    "category": "antagonist",
                    "drug": ant_drug,
                    "dose": None,
                    "unit": "",
                    "timing": "",
                    "note": "Protocol suppression schedule",
                    "inferred": True,
                }
            )

    events.sort(key=lambda e: (e["stim_day"], e["category"]))

    # Annotate dose-change transitions per lane
    seen_cat: Dict[str, bool] = {}
    prev_dose_cat: Dict[str, Optional[float]] = {}

    for ev in events:
        cat = ev["category"]
        if cat == "trigger":
            ev["change_type"] = "trigger"
            ev["prev_dose"] = None
            ev["delta_dose"] = None
            continue

        dose = ev["dose"]
        note_low = (ev.get("note") or "").lower()
        if not seen_cat.get(cat):
            ev["change_type"] = "start"
            ev["prev_dose"] = None
            ev["delta_dose"] = None
            seen_cat[cat] = True
            if dose is not None:
                prev_dose_cat[cat] = dose
        else:
            prev_d = prev_dose_cat.get(cat)
            ev["prev_dose"] = prev_d
            if "before trigger" in note_low:
                ev["change_type"] = "pre_trigger_partial"
                ev["delta_dose"] = (dose - prev_d) if (dose is not None and prev_d is not None) else None
            elif dose is not None and prev_d is not None:
                diff = dose - prev_d
                if diff > 1e-6:
                    ev["change_type"] = "step_up"
                    ev["delta_dose"] = diff
                elif diff < -1e-6:
                    ev["change_type"] = "step_down"
                    ev["delta_dose"] = diff
                else:
                    ev["change_type"] = "steady"
                    ev["delta_dose"] = 0.0
                prev_dose_cat[cat] = dose
            else:
                ev["change_type"] = "steady"
                ev["delta_dose"] = None
                if dose is not None:
                    prev_dose_cat[cat] = dose

    return events


def split_into_tertiles(sizes_desc: List[float]) -> Dict[str, List[float]]:
    """Split a descending list of follicle diameters into Top 1/3, Middle 1/3, and Bottom 1/3."""
    n = len(sizes_desc)
    if n == 0:
        return {"lead": [], "intermediate": [], "trailing": []}
    if n == 1:
        return {"lead": sizes_desc[:1], "intermediate": [], "trailing": []}
    if n == 2:
        return {"lead": sizes_desc[:1], "intermediate": [], "trailing": sizes_desc[1:]}

    i1 = max(1, round(n / 3))
    i2 = max(i1 + 1, round(2 * n / 3))
    i2 = min(i2, n - 1)
    return {
        "lead": sizes_desc[:i1],
        "intermediate": sizes_desc[i1:i2],
        "trailing": sizes_desc[i2:],
    }


def compute_anchor_rank_bounds(anchor_n: int) -> Tuple[int, int, int]:
    """Return `(k1, k2, anchor_n)` slice indices for Fixed-Rank cohorts anchored to Scan 1 count."""
    if anchor_n <= 0:
        return (0, 0, 0)
    if anchor_n == 1:
        return (1, 1, 1)
    if anchor_n == 2:
        return (1, 1, 2)
    k1 = max(1, round(anchor_n / 3))
    k2 = min(anchor_n - 1, max(k1 + 1, round(2 * anchor_n / 3)))
    return (k1, k2, anchor_n)


def split_into_fixed_ranks(sizes_desc: List[float], anchor_n: int) -> Dict[str, List[float]]:
    """Slice a descending follicle list using fixed rank positions anchored to Scan 1 (`anchor_n`)."""
    k1, k2, n1 = compute_anchor_rank_bounds(anchor_n)
    if n1 == 0 or not sizes_desc:
        return {"lead": [], "intermediate": [], "trailing": [], "recruited": []}
    return {
        "lead": sizes_desc[:k1],
        "intermediate": sizes_desc[k1:k2],
        "trailing": sizes_desc[k2:n1],
        "recruited": sizes_desc[n1:],
    }


def split_into_size_bands(sizes_desc: List[float]) -> Dict[str, List[float]]:
    """Group descending follicle sizes into clinical maturity bands: ≥16 mm, 12–15.9 mm, <12 mm."""
    return {
        "lead": [v for v in sizes_desc if v >= 16.0],
        "intermediate": [v for v in sizes_desc if 12.0 <= v < 16.0],
        "trailing": [v for v in sizes_desc if v < 12.0],
    }


def _linspace_desc(count: int, hi: float, lo: float) -> List[float]:
    if count <= 0:
        return []
    if count == 1:
        return [round((hi + lo) / 2.0, 1)]
    hi_v, lo_v = max(hi, lo), min(hi, lo)
    step = (hi_v - lo_v) / (count - 1)
    return [round(hi_v - idx * step, 1) for idx in range(count)]


def _default_range_by_stim_day(stim_day: int) -> Tuple[float, float]:
    if stim_day <= 5:
        return (7.0, 10.5)
    if stim_day <= 7:
        return (8.5, 13.5)
    if stim_day <= 9:
        return (10.0, 17.5)
    return (11.5, 20.5)


def estimate_scan_size_distribution(
    us: Dict[str, Any],
    stim_day: int = 8,
    day_notes: Optional[str] = None,
) -> Tuple[List[float], bool, Optional[str]]:
    """Resolve a post-baseline ultrasound scan into `(sizes_desc, is_estimated, source_text)`.

    * When every measured follicle has an explicit diameter (`len(explicit) >= measured_follicle_count`),
      returns `(explicit, False, None)`.
    * When individual diameters are unknown (`explicit` is empty) or only partial (e.g., only the
      single lead follicle was named out of `N` measured follicles), synthesizes a full estimated
      size distribution matching `measured_follicle_count` from all range/threshold/clause cues in
      `small_unmeasured_note` / `notes` (merging any explicit anchor sizes cleanly) and returns
      `is_estimated=True` along with the raw reported text so the UI can clearly mark `[Est.]` and
      quote the original scan description underneath the table.
    """
    rf = [float(x) for x in (us.get("right_follicles_mm") or [])]
    lf = [float(x) for x in (us.get("left_follicles_mm") or [])]
    cf = [float(x) for x in (us.get("combined_follicles_mm") or [])]
    explicit = sorted(rf + lf + cf, reverse=True)

    raw_count = us.get("measured_follicle_count")
    target_count = int(raw_count) if raw_count is not None and int(raw_count) > 0 else 0

    note_parts: List[str] = []
    if us.get("small_unmeasured_note"):
        note_parts.append(str(us["small_unmeasured_note"]).strip())
    if day_notes and str(day_notes).strip() not in " ".join(note_parts):
        note_parts.append(str(day_notes).strip())
    source_text = " — ".join(p for p in note_parts if p) or None

    # Case 1: Full individual measurements recorded
    if explicit and (target_count == 0 or len(explicit) >= target_count):
        return explicit, False, None

    if target_count == 0 and not source_text:
        return explicit, False, None

    text = source_text or ""
    low = text.lower()

    # Try multi-clause range parsing first (e.g., "Left: 15 follicles ranging from 24.4mm down to 10.3mm,
    # Right: 12 follicles ranging from 23.1mm down to 8.7mm", or "3 (14-17 mm), 2 (8-10 mm)")
    clause_sizes: List[float] = []
    clauses = re.split(r"[;.]|\band\b|\bplus\b|\+", low)
    range_pat = re.compile(
        r"(\d+(?:\.\d+)?)\s*(?:mm\s*)?(?:[\-–~]+|to|down\s+to|(?:leader|leading\s+follicle|lead)\s+down\s+to)\s*(\d+(?:\.\d+)?)\s*mm"
    )
    count_pat = re.compile(
        r"(?:~|about|around|approx\.?\s*)?(\d+)\s*(?:measured\s+|measurable\s+|growing\s+|mature(?:-sized)?\s+|medium\s+|large\s+|small(?:er)?\s+)?(?:follicles?\b|\()"
    )

    for cl in clauses:
        rm = range_pat.search(cl)
        cm = count_pat.search(cl)
        if rm and cm:
            c_n = int(cm.group(1))
            a, b = float(rm.group(1)), float(rm.group(2))
            if 0 < c_n <= 80 and 1.0 <= min(a, b) and max(a, b) <= 45.0:
                clause_sizes.extend(_linspace_desc(c_n, max(a, b), min(a, b)))

    if clause_sizes:
        if target_count > 0 and len(clause_sizes) == target_count:
            return sorted(clause_sizes, reverse=True), True, source_text
        if target_count == 0:
            return sorted(clause_sizes, reverse=True), True, source_text

    # Single overall range across `target_count` (or remaining missing follicles when explicit anchors exist)
    missing_n = max(0, target_count - len(explicit))
    if target_count > 0 and missing_n > 0:
        all_ranges = [
            (float(m.group(1)), float(m.group(2)))
            for m in range_pat.finditer(low)
            if 1.0 <= min(float(m.group(1)), float(m.group(2)))
            and max(float(m.group(1)), float(m.group(2))) <= 45.0
        ]

        hi_bound: Optional[float] = max(explicit) if explicit else None
        lo_bound: Optional[float] = None

        if all_ranges:
            r_hi = max(max(a, b) for a, b in all_ranges)
            r_lo = min(min(a, b) for a, b in all_ranges)
            hi_bound = max(hi_bound, r_hi) if hi_bound is not None else r_hi
            lo_bound = r_lo
        else:
            # Threshold cues: e.g. ">15 mm", ">= 17 mm", "<10 mm", "<= 9 mm", "around 10 mm", "largest 18 mm"
            lead_m = re.search(
                r"(?:largest|biggest|lead(?:er|ing)?(?:\s+follicle)?(?:\s+slightly\s+over)?)\s*(?:at|of|is|was|~)?\s*(\d+(?:\.\d+)?)\s*mm",
                low,
            )
            if lead_m:
                lv = float(lead_m.group(1))
                if 3.0 <= lv <= 40.0:
                    hi_bound = max(hi_bound, lv) if hi_bound is not None else lv

            gt_matches = [
                float(m.group(1))
                for m in re.finditer(r"(?:>=|>|at\s+least|over|above)\s*(\d+(?:\.\d+)?)\s*mm", low)
                if 3.0 <= float(m.group(1)) <= 35.0
            ]
            lt_matches = [
                float(m.group(1))
                for m in re.finditer(r"(?:<=|<|under|below)\s*(\d+(?:\.\d+)?)\s*mm", low)
                if 4.0 <= float(m.group(1)) <= 25.0
            ]
            approx_m = re.search(r"(?:~|around|about)\s*(\d+(?:\.\d+)?)\s*mm", low)

            def_lo, def_hi = _default_range_by_stim_day(stim_day)
            if gt_matches:
                lo_bound = min(gt_matches)
                if hi_bound is None or hi_bound <= lo_bound:
                    hi_bound = max(lo_bound + 4.0, def_hi)
            elif lt_matches and not explicit:
                hi_cap = max(lt_matches) - 0.5
                hi_bound = max(5.0, hi_cap)
                lo_bound = max(4.0, hi_bound - 3.5)
            elif approx_m:
                mid = float(approx_m.group(1))
                lo_bound = max(4.0, mid - 1.0)
                hi_bound = hi_bound if (hi_bound and hi_bound > lo_bound) else (mid + 1.0)
            else:
                lo_bound = def_lo
                if hi_bound is None or hi_bound <= lo_bound:
                    hi_bound = def_hi

        assert lo_bound is not None and hi_bound is not None
        if not explicit:
            synthesized = _linspace_desc(target_count, hi_bound, lo_bound)
        else:
            # Keep explicit measured sizes and fill `missing_n` follicles across `[lo_bound, fill_hi]`
            fill_hi = min(hi_bound, explicit[0] - 0.5) if len(explicit) == 1 and hi_bound >= explicit[0] else hi_bound
            fill_hi = max(lo_bound, fill_hi)
            synthesized = sorted(explicit + _linspace_desc(missing_n, fill_hi, lo_bound), reverse=True)

        summary_fallback = source_text or f"{target_count} follicles reported (individual sizes not itemized)"
        return synthesized, True, summary_fallback

    return explicit, False, None


def parse_range_fallback(note: Optional[str], count: Optional[int]) -> List[float]:
    """Synthesize evenly spaced diameters when a scan reports count + range/threshold notes."""
    if not count or count < 1:
        return []
    sizes, is_est, _ = estimate_scan_size_distribution(
        {"measured_follicle_count": count, "small_unmeasured_note": note},
        stim_day=8,
    )
    return sizes if is_est else []


def _extract_post_baseline_scans(record: Dict[str, Any]) -> List[Dict[str, Any]]:
    daily = sorted(record.get("daily_monitoring") or [], key=lambda d: d.get("stim_day", 0))
    scans: List[Dict[str, Any]] = []
    for entry in daily:
        sd = entry.get("stim_day", 0)
        if sd <= 0:
            continue
        us = entry.get("ultrasound") or {}
        combined, is_estimated, source_text = estimate_scan_size_distribution(
            us, stim_day=sd, day_notes=entry.get("notes")
        )
        if combined:
            scans.append(
                {
                    "stim_day": sd,
                    "sizes": combined,
                    "is_estimated": is_estimated,
                    "source_text": source_text,
                    "reported_count": us.get("measured_follicle_count") or len(combined),
                }
            )
    return scans


def _format_rank_range(start_1idx: int, end_incl: int) -> str:
    if end_incl < start_1idx:
        return "—"
    if start_1idx == end_incl:
        return f"#{start_1idx}"
    return f"#{start_1idx}–{end_incl}"


def compute_scan_cohort_series(
    record: Dict[str, Any], mode: str = "fixed_rank"
) -> List[Dict[str, Any]]:
    """Compute cohort mean trajectories `(stim_day, mean_mm)` for Panel 1 trend lines."""
    if mode not in COHORT_MODES:
        mode = "fixed_rank"

    scans = _extract_post_baseline_scans(record)
    if not scans:
        return []

    anchor_n = len(scans[0]["sizes"])
    k1, k2, n1 = compute_anchor_rank_bounds(anchor_n)

    cohort_color = "#1E293B"
    if mode == "fixed_rank":
        specs = [
            ("lead", f"Lead ({_format_rank_range(1, k1)})", "dash", cohort_color),
            ("intermediate", f"Intermediate ({_format_rank_range(k1 + 1, k2)})", "solid", cohort_color),
            ("trailing", f"Trailing ({_format_rank_range(k2 + 1, n1)})", "dash", cohort_color),
            ("recruited", f"Recruited (#{n1 + 1}+)", "dot", cohort_color),
        ]
    elif mode == "size_band":
        specs = [
            ("lead", "Lead (≥16 mm)", "dash", cohort_color),
            ("intermediate", "Intermediate (12–15.9 mm)", "solid", cohort_color),
            ("trailing", "Trailing (<12 mm)", "dash", cohort_color),
        ]
    else:
        specs = [
            ("lead", "Lead (top 1/3)", "dash", cohort_color),
            ("intermediate", "Intermediate (mid 1/3)", "solid", cohort_color),
            ("trailing", "Trailing (bottom 1/3)", "dash", cohort_color),
        ]

    series_out: List[Dict[str, Any]] = []
    for key, label, dash, color in specs:
        pts: List[Tuple[int, float, int]] = []
        for sc in scans:
            if mode == "fixed_rank":
                groups = split_into_fixed_ranks(sc["sizes"], anchor_n)
            elif mode == "size_band":
                groups = split_into_size_bands(sc["sizes"])
            else:
                groups = split_into_tertiles(sc["sizes"])
            vals = groups.get(key) or []
            if vals:
                pts.append((sc["stim_day"], sum(vals) / len(vals), len(vals)))
        if pts:
            series_out.append(
                {
                    "key": key,
                    "label": label,
                    "dash": dash,
                    "color": color,
                    "points": pts,
                }
            )
    return series_out


def _format_mm_val(val: float) -> str:
    return f"{int(val)}" if float(val).is_integer() else f"{val:g}"


def _format_actual_sizes_cell(vals: List[float], is_estimated: bool, mode: str) -> str:
    if not vals:
        return "n=0" if mode == "size_band" else "—"
    n = len(vals)
    est_prefix = "[Est.] " if is_estimated else ""
    if n <= 12:
        sizes_str = ", ".join(_format_mm_val(v) for v in vals)
        return f"{est_prefix}n={n}: {sizes_str} mm"
    head = ", ".join(_format_mm_val(v) for v in vals[:6])
    tail = ", ".join(_format_mm_val(v) for v in vals[-2:])
    return f"{est_prefix}n={n} ({_format_mm_val(vals[-1])}–{_format_mm_val(vals[0])} mm): {head}, …, {tail} mm"


def extract_estimated_scan_logs(record: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return metadata & verbatim reported text for every post-baseline scan whose individual
    follicle diameters had to be estimated from counts/ranges rather than itemized measurements.
    """
    scans = _extract_post_baseline_scans(record)
    out: List[Dict[str, Any]] = []
    for idx, sc in enumerate(scans):
        if sc["is_estimated"]:
            vals = sc["sizes"]
            out.append(
                {
                    "scan_index": idx + 1,
                    "stim_day": sc["stim_day"],
                    "count": len(vals),
                    "min_mm": min(vals) if vals else None,
                    "max_mm": max(vals) if vals else None,
                    "source_text": sc.get("source_text")
                    or f"{len(vals)} follicles reported (individual sizes not itemized)",
                }
            )
    return out


def compute_cohort_sizes_and_growth_tables(
    record: Dict[str, Any],
    mode: str = "fixed_rank",
    include_overall: bool = True,
) -> Tuple[
    List[str],
    List[Dict[str, str]],
    List[str],
    List[Dict[str, str]],
]:
    """Compute aligned Per-Scan Follicle Sizes and Scan-to-Scan Growth tables.

    Returns `(size_columns, size_rows, growth_columns, growth_rows)`:
      * `size_columns`: `["Cohort", "Scan 1 (Day d1)", "Scan 2 (Day d2)", ...]` (plus a trailing
        summary column `"Overall (Day d1 → Day dN)"` when `include_overall=True` and `len(scans) >= 2`
        so both stacked tables share the exact same number and order of columns).
      * `size_rows`: Lists the actual measured follicle diameters (`mm`) in each cohort at each scan.
      * `growth_columns`: `["Cohort", "Scan 1 (Day d1)", "Scan 1 → 2 (Day d1→d2)", ...]` (plus
        `"Overall (Day d1 → Day dN)"`), so `Scan k-1 → Scan k` growth aligns directly underneath
        `Scan k`'s column in the sizes table above!
      * `growth_rows`: Scan-to-scan cohort growth (`+Δ mm (+rate mm/d)`) or size-band count shift,
        with `"—"` under Scan 1.
    """
    if mode not in COHORT_MODES:
        mode = "fixed_rank"

    scans = _extract_post_baseline_scans(record)
    if not scans:
        return ["Cohort"], [], ["Cohort"], []

    anchor_n = len(scans[0]["sizes"])
    k1, k2, n1 = compute_anchor_rank_bounds(anchor_n)

    for sc in scans:
        if mode == "fixed_rank":
            sc["groups"] = split_into_fixed_ranks(sc["sizes"], anchor_n)
        elif mode == "size_band":
            sc["groups"] = split_into_size_bands(sc["sizes"])
        else:
            sc["groups"] = split_into_tertiles(sc["sizes"])

    if mode == "fixed_rank":
        cohort_specs = [
            ("lead", f"Lead Cohort (Ranks {_format_rank_range(1, k1)})"),
        ]
        if k2 > k1:
            cohort_specs.append(
                ("intermediate", f"Intermediate Cohort (Ranks {_format_rank_range(k1 + 1, k2)})")
            )
        else:
            cohort_specs.append(("intermediate", "Intermediate Cohort (—)"))
        if n1 > k2:
            cohort_specs.append(
                ("trailing", f"Trailing Cohort (Ranks {_format_rank_range(k2 + 1, n1)})")
            )
        else:
            cohort_specs.append(("trailing", "Trailing Cohort (—)"))
        if any(len(sc["groups"].get("recruited") or []) > 0 for sc in scans):
            cohort_specs.append(("recruited", f"Newly Recruited (Ranks #{n1 + 1}+)"))
    elif mode == "size_band":
        cohort_specs = [
            ("lead", "Lead Mature Band (≥16 mm)"),
            ("intermediate", "Intermediate Band (12–15.9 mm)"),
            ("trailing", "Trailing Small (<12 mm)"),
        ]
    else:
        cohort_specs = [
            ("lead", "Lead Cohort (Top 1/3)"),
            ("intermediate", "Intermediate Cohort (Middle 1/3)"),
            ("trailing", "Trailing Cohort (Bottom 1/3)"),
        ]

    size_cols = ["Cohort"] + [
        f"Scan {idx + 1} (Day {sc['stim_day']}){' [Est.]' if sc['is_estimated'] else ''}"
        for idx, sc in enumerate(scans)
    ]
    growth_cols = ["Cohort"]
    for idx, sc in enumerate(scans):
        if idx == 0:
            est_lbl = " [Est.]" if sc["is_estimated"] else ""
            growth_cols.append(f"Scan 1 (Day {sc['stim_day']}){est_lbl}")
        else:
            prev = scans[idx - 1]
            est_lbl = " [Est.]" if (prev["is_estimated"] or sc["is_estimated"]) else ""
            growth_cols.append(
                f"Scan {idx} → {idx + 1} (Day {prev['stim_day']}→{sc['stim_day']}){est_lbl}"
            )

    overall_col = f"Overall (Day {scans[0]['stim_day']} → Day {scans[-1]['stim_day']})"
    if include_overall and len(scans) >= 2:
        size_cols.append(overall_col)
        growth_cols.append(overall_col)

    size_rows: List[Dict[str, str]] = []
    growth_rows: List[Dict[str, str]] = []

    for key, label in cohort_specs:
        s_row: Dict[str, str] = {"Cohort": label}
        g_row: Dict[str, str] = {"Cohort": label}

        for idx, sc in enumerate(scans):
            vals = sc["groups"].get(key) or []
            s_col = size_cols[idx + 1]
            g_col = growth_cols[idx + 1]

            s_row[s_col] = _format_actual_sizes_cell(vals, sc["is_estimated"], mode)

            if idx == 0:
                g_row[g_col] = "—"
            else:
                prev = scans[idx - 1]
                prev_vals = prev["groups"].get(key) or []
                dt = sc["stim_day"] - prev["stim_day"]
                if mode == "size_band":
                    n_prev, n_curr = len(prev_vals), len(vals)
                    dn = n_curr - n_prev
                    sign = "+" if dn >= 0 else ""
                    g_row[g_col] = f"n: {n_prev} → {n_curr} ({sign}{dn})"
                elif prev_vals and vals and dt > 0:
                    m1 = sum(prev_vals) / len(prev_vals)
                    m2 = sum(vals) / len(vals)
                    diff = m2 - m1
                    rate = diff / dt
                    sign = "+" if diff >= 0 else ""
                    est_p = "[Est.] " if (prev["is_estimated"] or sc["is_estimated"]) else ""
                    n_tag = (
                        f"n={len(vals)}"
                        if len(prev_vals) == len(vals)
                        else f"n: {len(prev_vals)}→{len(vals)}"
                    )
                    g_row[g_col] = f"{est_p}{sign}{diff:.1f} mm ({sign}{rate:.2f} mm/d · {n_tag})"
                elif not prev_vals and vals:
                    est_p = "[Est.] " if sc["is_estimated"] else ""
                    g_row[g_col] = f"{est_p}+{len(vals)} recruited"
                else:
                    g_row[g_col] = "—"

        if include_overall and len(scans) >= 2:
            first_vals = scans[0]["groups"].get(key) or []
            last_vals = scans[-1]["groups"].get(key) or []
            total_dt = scans[-1]["stim_day"] - scans[0]["stim_day"]

            any_overall_est = scans[0]["is_estimated"] or scans[-1]["is_estimated"]
            est_ov = "[Est.] " if any_overall_est else ""
            if first_vals and last_vals:
                m1 = sum(first_vals) / len(first_vals)
                m2 = sum(last_vals) / len(last_vals)
                s_row[overall_col] = (
                    f"{est_ov}Mean {m1:.1f} → {m2:.1f} mm (n: {len(first_vals)}→{len(last_vals)})"
                )
            elif last_vals:
                m2 = sum(last_vals) / len(last_vals)
                s_row[overall_col] = f"{est_ov}Final mean {m2:.1f} mm (n={len(last_vals)})"
            else:
                s_row[overall_col] = "—"

            if mode == "size_band":
                dn = len(last_vals) - len(first_vals)
                sign = "+" if dn >= 0 else ""
                g_row[overall_col] = f"{est_ov}n: {len(first_vals)} → {len(last_vals)} ({sign}{dn})"
            elif first_vals and last_vals and total_dt > 0:
                m1 = sum(first_vals) / len(first_vals)
                m2 = sum(last_vals) / len(last_vals)
                diff = m2 - m1
                rate = diff / total_dt
                sign = "+" if diff >= 0 else ""
                g_row[overall_col] = (
                    f"{est_ov}{sign}{diff:.1f} mm ({sign}{rate:.2f} mm/d · n: {len(first_vals)}→{len(last_vals)})"
                )
            elif not first_vals and last_vals:
                m_last = sum(last_vals) / len(last_vals)
                g_row[overall_col] = f"{est_ov}Final {m_last:.1f} mm (n={len(last_vals)})"
            else:
                g_row[overall_col] = "—"

        size_rows.append(s_row)
        growth_rows.append(g_row)

    # Append a bottom total row showing total measured follicle counts (`n`) per scan & count shift
    total_s_row: Dict[str, str] = {"Cohort": "Total Measured Follicles"}
    total_g_row: Dict[str, str] = {"Cohort": "Total Measured Follicles"}
    for idx, sc in enumerate(scans):
        n_sc = len(sc["sizes"])
        s_col = size_cols[idx + 1]
        g_col = growth_cols[idx + 1]
        est_p = "[Est.] " if sc["is_estimated"] else ""
        lo_sc, hi_sc = min(sc["sizes"]), max(sc["sizes"])
        if abs(hi_sc - lo_sc) < 0.05:
            total_s_row[s_col] = f"{est_p}n={n_sc} ({_format_mm_val(hi_sc)} mm)"
        else:
            total_s_row[s_col] = (
                f"{est_p}n={n_sc} ({_format_mm_val(lo_sc)}–{_format_mm_val(hi_sc)} mm)"
            )

        if idx == 0:
            total_g_row[g_col] = "—"
        else:
            prev = scans[idx - 1]
            n_prev = len(prev["sizes"])
            dn = n_sc - n_prev
            sign = "+" if dn >= 0 else ""
            est_g = "[Est.] " if (prev["is_estimated"] or sc["is_estimated"]) else ""
            total_g_row[g_col] = f"{est_g}n: {n_prev} → {n_sc} ({sign}{dn})"

    if include_overall and len(scans) >= 2:
        n_first, n_last = len(scans[0]["sizes"]), len(scans[-1]["sizes"])
        dn_all = n_last - n_first
        sign_all = "+" if dn_all >= 0 else ""
        est_ov = "[Est.] " if (scans[0]["is_estimated"] or scans[-1]["is_estimated"]) else ""
        total_s_row[overall_col] = f"{est_ov}n: {n_first} → {n_last} ({sign_all}{dn_all})"
        total_g_row[overall_col] = f"{est_ov}n: {n_first} → {n_last} ({sign_all}{dn_all})"

    size_rows.append(total_s_row)
    growth_rows.append(total_g_row)

    return size_cols, size_rows, growth_cols, growth_rows


def compute_cohort_growth_summary(
    record: Dict[str, Any],
    mode: str = "fixed_rank",
    include_overall: bool = True,
) -> Tuple[List[str], List[Dict[str, str]]]:
    """Compute the combined Follicle Growth Summary Table across scans under `mode`."""
    if mode not in COHORT_MODES:
        mode = "fixed_rank"

    scans = _extract_post_baseline_scans(record)
    if not scans:
        return ["Cohort"], []

    size_cols, size_rows, growth_cols, growth_rows = compute_cohort_sizes_and_growth_tables(
        record, mode=mode, include_overall=include_overall
    )

    columns = ["Cohort"]
    for idx, sc in enumerate(scans):
        columns.append(f"Scan {idx + 1} (Day {sc['stim_day']}) Sizes")
        if idx < len(scans) - 1:
            nxt = scans[idx + 1]
            suffix = "Count Shift" if mode == "size_band" else "Growth"
            columns.append(f"Day {sc['stim_day']} → Day {nxt['stim_day']} {suffix}")

    overall_col = f"Overall (Day {scans[0]['stim_day']} → Day {scans[-1]['stim_day']})"
    if include_overall and len(scans) >= 2:
        columns.append(overall_col)

    rows: List[Dict[str, str]] = []
    for s_row, g_row in zip(size_rows, growth_rows):
        row: Dict[str, str] = {"Cohort": s_row["Cohort"]}
        for idx, sc in enumerate(scans):
            col_size = f"Scan {idx + 1} (Day {sc['stim_day']}) Sizes"
            row[col_size] = s_row[size_cols[idx + 1]]
            if idx < len(scans) - 1:
                nxt = scans[idx + 1]
                suffix = "Count Shift" if mode == "size_band" else "Growth"
                col_growth = f"Day {sc['stim_day']} → Day {nxt['stim_day']} {suffix}"
                row[col_growth] = g_row[growth_cols[idx + 2]]
        if include_overall and len(scans) >= 2:
            row[overall_col] = g_row[overall_col]
        rows.append(row)

    return columns, rows


def compute_tertile_growth_summary(record: Dict[str, Any]) -> Tuple[List[str], List[Dict[str, str]]]:
    """Backward-compatible wrapper returning dynamic rank-tertile growth columns without overall col."""
    return compute_cohort_growth_summary(record, mode="tertile", include_overall=False)


def summarize_cycle_for_comparison(record: Dict[str, Any]) -> Dict[str, str]:
    """Extract formatted protocol, dynamics, and embryology funnel metrics for side-by-side comparison."""
    base = record.get("patient_baseline") or {}
    proto = record.get("protocol") or {}
    prim = proto.get("priming") or {}
    trig = proto.get("trigger") or {}
    out = record.get("outcomes") or {}
    daily = sorted(record.get("daily_monitoring") or [], key=lambda d: d.get("stim_day", 0))

    e2_vals = [
        float((d.get("hormones") or {}).get("e2_pg_ml"))
        for d in daily
        if (d.get("hormones") or {}).get("e2_pg_ml") is not None
    ]
    peak_e2 = max(e2_vals) if e2_vals else None

    trig_day = trig.get("stim_day") or proto.get("total_stim_days")
    pre_p4 = [
        float((d.get("hormones") or {}).get("p4_ng_ml"))
        for d in daily
        if (d.get("hormones") or {}).get("p4_ng_ml") is not None
        and (trig_day is None or d.get("stim_day", 0) <= trig_day)
    ]
    peak_pre_p4 = max(pre_p4) if pre_p4 else None

    er = out.get("eggs_retrieved")
    mii = out.get("mature_mii")
    mrate = out.get("maturity_rate_pct")
    if mrate is None and er and mii is not None:
        mrate = round((mii / er) * 100.0, 1)

    e2_per_mii = round(peak_e2 / mii) if (peak_e2 and mii and mii > 0) else None

    # Compute fixed-rank Lead velocity if >= 2 scans
    scans = _extract_post_baseline_scans(record)
    lead_vel_str = "—"
    final_ge16_str = "—"
    if scans:
        final_sizes = scans[-1]["sizes"]
        ge16 = sum(1 for v in final_sizes if v >= 16.0)
        final_ge16_str = f"{ge16} / {len(final_sizes)} measured"
        if len(scans) >= 2:
            k1, _, _ = compute_anchor_rank_bounds(len(scans[0]["sizes"]))
            s1_lead = scans[0]["sizes"][:k1]
            s2_lead = scans[-1]["sizes"][:k1]
            dt = scans[-1]["stim_day"] - scans[0]["stim_day"]
            if s1_lead and s2_lead and dt > 0:
                vel = ((sum(s2_lead) / len(s2_lead)) - (sum(s1_lead) / len(s1_lead))) / dt
                lead_vel_str = f"{vel:+.2f} mm/d (Day {scans[0]['stim_day']}→{scans[-1]['stim_day']})"

    dosing_map = {
        "steady": "Steady",
        "step_up": "Step-Up ↗",
        "step_down": "Step-Down ↘",
        "mixed": "Mixed ↕",
    }
    trig_map = {
        "lupron_only": "Lupron Only",
        "dual_trigger": "Dual Trigger",
        "hcg_only": "hCG Only",
    }
    dosing_str = dosing_map.get(classify_dosing_pattern(record), "Steady")
    trig_str = trig_map.get(trig.get("trigger_category"), "Unspecified")
    if trig_day:
        trig_str = f"{trig_str} (Day {trig_day})"

    prim_str = prim.get("type") or "None"
    if prim.get("duration_days"):
        prim_str = f"{prim_str} ({prim['duration_days']}d)"

    ant_str = proto.get("antagonist_drug") or "—"
    if proto.get("antagonist_start_stim_day"):
        ant_str = f"{ant_str} (Day {proto['antagonist_start_stim_day']})"

    reasons = (base.get("diagnoses") or []) + [
        g for g in (base.get("genetic_testing_plan") or []) if g not in " ".join(base.get("diagnoses") or [])
    ]

    return {
        "Age": f"{int(base['age'])}" if base.get("age") is not None else "—",
        "AMH (ng/mL)": f"{base['amh_ng_ml']:.2f}" if base.get("amh_ng_ml") is not None else "—",
        "Baseline AFC": f"{base['afc_total']}" if base.get("afc_total") is not None else "—",
        "Indication": "; ".join(reasons) if reasons else "Unspecified",
        "Protocol Type": proto.get("protocol_type") or "—",
        "Priming": prim_str,
        "Starting Dose (IU)": f"{int(proto['starting_gonadotropin_total_iu'])} IU"
        if proto.get("starting_gonadotropin_total_iu") is not None
        else "—",
        "Dosing Trajectory": dosing_str,
        "Suppression / Antagonist": ant_str,
        "Total Stim Days": f"{proto['total_stim_days']} d"
        if proto.get("total_stim_days") is not None
        else "—",
        "Trigger": trig_str,
        "Peak E2 (pg/mL)": f"{int(round(peak_e2)):,}" if peak_e2 is not None else "—",
        "Peak E2 per Mature MII": f"{e2_per_mii:,} pg/mL" if e2_per_mii is not None else "—",
        "Peak Pre-Trigger P4": f"{peak_pre_p4:.2f} ng/mL" if peak_pre_p4 is not None else "—",
        "Lead Cohort Velocity": lead_vel_str,
        "Final Scan ≥16 mm": final_ge16_str,
        "Eggs Retrieved (ER)": f"{er}" if er is not None else "—",
        "Mature MII (%)": f"{mii} ({mrate:.1f}%)"
        if (mii is not None and mrate is not None)
        else (f"{mii}" if mii is not None else "—"),
        "Fertilized (2PN)": f"{out['fertilized_2pn']}" if out.get("fertilized_2pn") is not None else "—",
        "Blastocysts": f"{out['blastocysts_total']}" if out.get("blastocysts_total") is not None else "—",
        "Euploids": f"{out['euploid_blasts']}" if out.get("euploid_blasts") is not None else "—",
        "Live Births": f"{out['live_births']}" if out.get("live_births") is not None else "—",
    }
