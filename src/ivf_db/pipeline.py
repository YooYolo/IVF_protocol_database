"""Validation gate, longitudinal metrics, and SQLite ingestion for IVF cycle records."""

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ivf_db.analytics import classify_dosing_pattern


def evaluate_completeness_gate(record: Dict[str, Any]) -> Dict[str, Any]:
    """Evaluate strict longitudinal completeness gate on a candidate cycle record.

    Requirements to pass:
    1. Baseline reserve present (AFC total or AMH ng/mL).
    2. Daily gonadotropin dosages recorded in daily_monitoring (at least 1 med entry with numeric dose).
    3. At least 2 monitoring checkpoints containing granular follicle tracking (sizes in mm or measured counts).
    4. Retrieval outcome present (eggs_retrieved and mature_mii or blastocysts_total).
    """
    missing: List[str] = []

    baseline = record.get("patient_baseline") or {}
    has_baseline_reserve = (
        baseline.get("afc_total") is not None or baseline.get("amh_ng_ml") is not None
    )
    if not has_baseline_reserve:
        missing.append("patient_baseline.afc_total_or_amh")
    if baseline.get("age") is None:
        missing.append("patient_baseline.age")

    daily = record.get("daily_monitoring") or []
    med_days = 0
    follicle_checkpoints = 0
    e2_checkpoints = 0

    for entry in daily:
        meds = entry.get("medications") or []
        if any(m.get("drug") and m.get("dose") is not None for m in meds):
            med_days += 1

        hormones = entry.get("hormones") or {}
        if hormones.get("e2_pg_ml") is not None:
            e2_checkpoints += 1

        us = entry.get("ultrasound") or {}
        all_follicles = (
            (us.get("right_follicles_mm") or [])
            + (us.get("left_follicles_mm") or [])
            + (us.get("combined_follicles_mm") or [])
        )
        if len(all_follicles) > 0 or (
            entry.get("stim_day", 0) > 0 and us.get("measured_follicle_count") is not None
        ):
            follicle_checkpoints += 1

    # Also count baseline scan if afc_total was measured at stim_day 0
    has_daily_dosages = med_days >= 1
    if not has_daily_dosages:
        missing.append("daily_monitoring.medications_with_dose")

    if follicle_checkpoints < 2:
        missing.append(f"daily_monitoring.follicle_scans(found={follicle_checkpoints},min=2)")

    has_serial_e2 = e2_checkpoints >= 2
    if not has_serial_e2:
        missing.append(f"daily_monitoring.serial_e2(found={e2_checkpoints},min=2)")

    outcomes = record.get("outcomes") or {}
    has_retrieval_outcome = outcomes.get("eggs_retrieved") is not None and (
        outcomes.get("mature_mii") is not None or outcomes.get("blastocysts_total") is not None
    )
    if not has_retrieval_outcome:
        missing.append("outcomes.eggs_retrieved_and_maturity")

    passed = (
        has_baseline_reserve
        and has_daily_dosages
        and follicle_checkpoints >= 2
        and has_retrieval_outcome
    )

    gate = {
        "passed": passed,
        "has_baseline_reserve": has_baseline_reserve,
        "has_daily_dosages": has_daily_dosages,
        "follicle_scan_checkpoints": follicle_checkpoints,
        "has_serial_e2": has_serial_e2,
        "has_retrieval_outcome": has_retrieval_outcome,
        "missing_or_partial_fields": missing,
    }
    record["completeness_gate"] = gate
    return gate


def init_database(db_path: Path, schema_sql_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.executescript(schema_sql_path.read_text(encoding="utf-8"))
    existing_cols = {
        r[1] for r in conn.execute("PRAGMA table_info(cases)").fetchall()
    }
    if "dosing_pattern" not in existing_cols:
        conn.execute("ALTER TABLE cases ADD COLUMN dosing_pattern TEXT")
    if "live_births" not in existing_cols:
        conn.execute("ALTER TABLE cases ADD COLUMN live_births INTEGER")
    conn.commit()
    return conn


def upsert_cycle_record(
    conn: sqlite3.Connection, record: Dict[str, Any], require_gate_pass: bool = True
) -> Tuple[bool, Dict[str, Any]]:
    """Validate and insert/replace a cycle record into SQLite."""
    gate = evaluate_completeness_gate(record)
    if require_gate_pass and not gate["passed"]:
        return False, gate

    case_id = record["case_id"]
    src = record.get("source") or {}
    base = record.get("patient_baseline") or {}
    proto = record.get("protocol") or {}
    priming = proto.get("priming") or {}
    trigger = proto.get("trigger") or {}
    out = record.get("outcomes") or {}
    daily = record.get("daily_monitoring") or []

    afc = base.get("afc_total")
    retrieved = out.get("eggs_retrieved")
    mii = out.get("mature_mii")

    foi: Optional[float] = round(retrieved / afc, 3) if (afc and retrieved is not None) else None
    mii_ratio: Optional[float] = (
        round(mii / retrieved, 3) if (retrieved and mii is not None) else None
    )

    e2_vals = [
        (d.get("hormones") or {}).get("e2_pg_ml")
        for d in daily
        if (d.get("hormones") or {}).get("e2_pg_ml") is not None
    ]
    peak_e2 = max(e2_vals) if e2_vals else None

    urls = src.get("urls") or [""]
    dosing_pattern = classify_dosing_pattern(record)
    conn.execute("DELETE FROM cases WHERE case_id = ?", (case_id,))
    conn.execute(
        """
        INSERT INTO cases (
            case_id, platform, subforum, author_handle, primary_url,
            stitched_post_count, cycle_date_approx,
            age, bmi, amh_ng_ml, afc_total, afc_right, afc_left,
            baseline_e2_pg_ml, baseline_fsh_iu_l, baseline_lh_miu_ml,
            diagnoses_json, genetic_testing_json,
            cycle_number, protocol_type, priming_type, priming_days,
            starting_gonadotropin_iu, dosing_pattern, total_stim_days,
            antagonist_drug, antagonist_start_day, adjuncts_json,
            trigger_day, trigger_category, trigger_meds_json,
            trigger_hours_prior, fertilization_method,
            eggs_retrieved, mature_mii, maturity_rate_pct,
            fertilized_2pn, fertilization_rate_pct, day3_embryos,
            blastocysts_total, blastocyst_rate_pct, euploid_blasts,
            pgt_m_unaffected_euploid, live_births, outcome_notes,
            follicle_to_oocyte_index, mii_to_retrieved_ratio, peak_e2_pg_ml,
            follicle_scan_checkpoints, completeness_passed, raw_record_json
        ) VALUES (
            ?, ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?, ?
        )
        """,
        (
            case_id,
            src.get("platform", "unknown"),
            src.get("subforum"),
            src.get("author_handle"),
            urls[0],
            src.get("stitched_post_count", len(urls)),
            src.get("cycle_date_approx"),
            base.get("age"),
            base.get("bmi"),
            base.get("amh_ng_ml"),
            afc,
            base.get("afc_right"),
            base.get("afc_left"),
            base.get("baseline_e2_pg_ml"),
            base.get("baseline_fsh_iu_l"),
            base.get("baseline_lh_miu_ml"),
            json.dumps(base.get("diagnoses") or []),
            json.dumps(base.get("genetic_testing_plan") or []),
            proto.get("cycle_number"),
            proto.get("protocol_type", "Unknown"),
            priming.get("type"),
            priming.get("duration_days"),
            proto.get("starting_gonadotropin_total_iu"),
            dosing_pattern,
            proto.get("total_stim_days"),
            proto.get("antagonist_drug"),
            proto.get("antagonist_start_stim_day"),
            json.dumps(proto.get("adjuncts") or []),
            trigger.get("stim_day"),
            trigger.get("trigger_category"),
            json.dumps(trigger.get("medications") or []),
            trigger.get("hours_before_retrieval"),
            proto.get("fertilization_method"),
            retrieved,
            mii,
            out.get("maturity_rate_pct")
            if out.get("maturity_rate_pct") is not None
            else (round(mii_ratio * 100, 1) if mii_ratio is not None else None),
            out.get("fertilized_2pn"),
            out.get("fertilization_rate_pct"),
            out.get("day3_embryos"),
            out.get("blastocysts_total"),
            out.get("blastocyst_rate_pct"),
            out.get("euploid_blasts"),
            out.get("pgt_m_unaffected_euploid"),
            out.get("live_births"),
            out.get("notes"),
            foi,
            mii_ratio,
            peak_e2,
            gate["follicle_scan_checkpoints"],
            1 if gate["passed"] else 0,
            json.dumps(record),
        ),
    )

    for entry in daily:
        sday = entry["stim_day"]
        horm = entry.get("hormones") or {}
        us = entry.get("ultrasound") or {}
        rf = us.get("right_follicles_mm") or []
        lf = us.get("left_follicles_mm") or []
        cf = us.get("combined_follicles_mm") or []
        all_f = rf + lf + cf

        ge18 = sum(1 for x in all_f if x >= 18.0) if all_f else None
        ge16 = sum(1 for x in all_f if x >= 16.0) if all_f else None
        ge14 = sum(1 for x in all_f if x >= 14.0) if all_f else None
        m_count = us.get("measured_follicle_count")
        if m_count is None and all_f:
            m_count = len(all_f)

        conn.execute(
            """
            INSERT INTO daily_monitoring (
                case_id, stim_day, cycle_day,
                e2_pg_ml, p4_ng_ml, lh_miu_ml, fsh_iu_l,
                endometrium_mm, endometrium_pattern,
                measured_follicle_count, follicles_ge_18mm, follicles_ge_16mm, follicles_ge_14mm,
                right_follicles_json, left_follicles_json, combined_follicles_json,
                small_unmeasured_note, notes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                case_id,
                sday,
                entry.get("cycle_day"),
                horm.get("e2_pg_ml"),
                horm.get("p4_ng_ml"),
                horm.get("lh_miu_ml"),
                horm.get("fsh_iu_l"),
                us.get("endometrium_mm"),
                us.get("endometrium_pattern"),
                m_count,
                ge18,
                ge16,
                ge14,
                json.dumps(rf),
                json.dumps(lf),
                json.dumps(cf),
                us.get("small_unmeasured_note"),
                entry.get("notes"),
            ),
        )

        for med in entry.get("medications") or []:
            conn.execute(
                """
                INSERT INTO daily_medications (
                    case_id, stim_day, drug, dose, unit, timing, dose_change_note
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    case_id,
                    sday,
                    med["drug"],
                    med.get("dose"),
                    med.get("unit"),
                    med.get("timing"),
                    med.get("dose_change_note"),
                ),
            )

    conn.commit()
    return True, gate
