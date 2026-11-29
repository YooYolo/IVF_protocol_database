#!/usr/bin/env python3
"""Ingest structured JSON cycle files into SQLite and print a Cycle 2 comparison report."""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ivf_db.pipeline import init_database, upsert_cycle_record  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Ingest structured JSON cycle files into SQLite and print a cohort report."
    )
    parser.add_argument(
        "--include-personal",
        action="store_true",
        help="Also ingest local personal data from my_data/ (excluded by default for public safety).",
    )
    parser.add_argument(
        "--rebuild",
        action="store_true",
        help="Delete and recreate data/ivf_cycles.db from scratch before ingesting.",
    )
    args = parser.parse_args()

    db_path = ROOT / "data" / "ivf_cycles.db"
    schema_sql = ROOT / "schema" / "init_db.sql"
    if args.rebuild and db_path.exists():
        db_path.unlink()
    conn = init_database(db_path, schema_sql)

    json_files = []
    if args.include_personal:
        personal_dir = ROOT / "my_data"
        if personal_dir.exists():
            json_files.extend(sorted(personal_dir.glob("*.json")))
    extracted_dir = ROOT / "data" / "extracted"
    if extracted_dir.exists():
        json_files.extend(
            p for p in sorted(extracted_dir.glob("*.json")) if not p.name.startswith("_")
        )
        rejected_dir = extracted_dir / "rejected"
        if rejected_dir.exists():
            json_files.extend(
                p for p in sorted(rejected_dir.glob("*.json")) if not p.name.startswith("_")
            )

    passed_count = 0
    rejected_count = 0
    print("=== Ingestion & Completeness Gate Report ===")
    for jf in json_files:
        if not jf.exists():
            continue
        record = json.loads(jf.read_text(encoding="utf-8"))
        ok, gate = upsert_cycle_record(conn, record, require_gate_pass=True)
        status = "PASS" if ok else "REJECTED"
        print(
            f"  [{status}] {record['case_id']} "
            f"(scans={gate['follicle_scan_checkpoints']}, "
            f"serial_e2={gate['has_serial_e2']}, "
            f"missing={gate['missing_or_partial_fields']})"
        )
        if ok:
            passed_count += 1
        else:
            rejected_count += 1

    print(f"\nSummary: {passed_count} passed gate and loaded into {db_path.name}, {rejected_count} rejected.\n")

    rows = conn.execute(
        """
        SELECT
            case_id, platform, age, afc_total, amh_ng_ml,
            priming_type, starting_gonadotropin_iu, dosing_pattern, total_stim_days,
            trigger_category, peak_e2_pg_ml,
            eggs_retrieved, mature_mii, maturity_rate_pct, blastocysts_total,
            euploid_blasts, live_births, follicle_scan_checkpoints
        FROM cases
        ORDER BY CASE WHEN platform = 'self' THEN 0 ELSE 1 END, case_id
        """
    ).fetchall()

    print("=== Longitudinal Reference Cohort Summary ===")
    header = (
        f"{'Case ID':<26} | {'Src':<6} | {'Age':>3} | {'AFC':>3} | {'AMH':>4} | "
        f"{'Priming':<10} | {'StartIU':>7} | {'Dosing':<9} | {'Days':>4} | {'Trigger':<12} | "
        f"{'PeakE2':>6} | {'ER->MII (%)':<14} | {'Blasts':>6} | {'Eupl':>4} | {'LB':>2} | {'Scans':>5}"
    )
    print(header)
    print("-" * len(header))
    for r in rows:
        (
            cid, plat, age, afc, amh, priming, start_iu, dosing, sdays,
            trig, pe2, er, mii, mrate, blasts, eupl, lb, scans
        ) = r
        er_mii = f"{er or '?'}->{mii or '?'} ({mrate or 0:.0f}%)"
        print(
            f"{cid[:26]:<26} | {plat[:6]:<6} | {str(age or '-'):>3} | {str(afc or '-'):>3} | "
            f"{(f'{amh:.2f}' if amh is not None else '-'):>4} | {str(priming or '-')[:10]:<10} | "
            f"{str(int(start_iu) if start_iu else '-'):>7} | {str(dosing or '-')[:9]:<9} | {str(sdays or '-'):>4} | "
            f"{str(trig or '-')[:12]:<12} | {str(int(pe2) if pe2 else '-'):>6} | "
            f"{er_mii:<14} | {str(blasts if blasts is not None else '-'):>6} | "
            f"{str(eupl if eupl is not None else '-'):>4} | {str(lb if lb is not None else '-'):>2} | {scans:>5}"
        )


if __name__ == "__main__":
    main()
