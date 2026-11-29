"""Shared data loaders, sidebar cohort filters, and Plotly figure builders for the IVF Streamlit dashboard."""

import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import streamlit as st

from ivf_db.analytics import (
    classify_dosing_pattern,
    compute_scan_cohort_series,
    estimate_scan_size_distribution,
    expand_daily_medication_lanes,
)
from ivf_db.pipeline import init_database, upsert_cycle_record

ROOT = Path(__file__).resolve().parents[2]
DB_PATH = ROOT / "data" / "ivf_cycles.db"
PERSONAL_DATA_DIR = ROOT / "my_data"
SCHEMA_SQL_PATH = ROOT / "schema" / "init_db.sql"

DOSING_LABELS = {
    "steady": "Steady",
    "step_up": "Step-up ↗",
    "step_down": "Step-down ↘",
    "mixed": "Mixed ↕",
}

TRIGGER_LABELS = {
    "lupron_only": "Lupron only",
    "dual_trigger": "Dual trigger",
    "hcg_only": "hCG only",
}

COHORT_MODE_LABELS = {
    "tertile": "Dynamic tertiles (top / mid / bottom 1/3)",
    "fixed_rank": "Fixed-rank (anchored to Scan 1)",
    "size_band": "Clinical size bands (≥16 / 12–16 / <12 mm)",
}

COMPARE_PALETTE = ["#2563EB", "#DC2626", "#059669", "#D97706", "#7C3AED"]


def get_self_case_id(records_by_id: Dict[str, Dict[str, Any]]) -> Optional[str]:
    """Return the first local personal record's case_id (platform == 'self'), if loaded."""
    for cid, rec in records_by_id.items():
        if str((rec.get("source") or {}).get("platform") or "").lower() == "self":
            return cid
    return None


def format_case_badge(cid: str, platform: Optional[str] = None) -> str:
    return f"[Local Reference] {cid}" if str(platform or "").lower() == "self" else cid


def _format_dose_num(val: Optional[float]) -> str:
    if val is None:
        return ""
    return f"{int(val)}" if float(val).is_integer() else f"{val:g}"


def _include_personal_enabled() -> bool:
    return os.environ.get("IVF_INCLUDE_PERSONAL", "").strip().lower() in {"1", "true", "yes"}


def _load_personal_overlay_rows() -> List[Dict[str, Any]]:
    """Optionally load local personal JSON records in memory when IVF_INCLUDE_PERSONAL=1."""
    if not _include_personal_enabled() or not PERSONAL_DATA_DIR.exists():
        return []
    mem_conn = sqlite3.connect(":memory:")
    mem_conn.row_factory = sqlite3.Row
    mem_conn.executescript(SCHEMA_SQL_PATH.read_text(encoding="utf-8"))
    for jf in sorted(PERSONAL_DATA_DIR.glob("*.json")):
        try:
            rec = json.loads(jf.read_text(encoding="utf-8"))
            upsert_cycle_record(mem_conn, rec, require_gate_pass=True)
        except Exception:
            continue
    rows = [
        dict(r)
        for r in mem_conn.execute(
            "SELECT * FROM cases WHERE completeness_passed = 1 ORDER BY case_id ASC"
        ).fetchall()
    ]
    mem_conn.close()
    return rows


@st.cache_resource(show_spinner=False)
def _load_cases_cached(
    db_mtime: float, include_personal: bool = False
) -> Tuple[pd.DataFrame, Dict[str, Dict[str, Any]]]:
    """Read-only cached SQLite loader keyed on database modification time."""
    _ = db_mtime
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    if include_personal:
        db_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT *
                FROM cases
                WHERE completeness_passed = 1
                ORDER BY CASE WHEN LOWER(COALESCE(platform, '')) = 'self' THEN 0 ELSE 1 END,
                         case_id ASC
                """
            ).fetchall()
        ]
    else:
        db_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT *
                FROM cases
                WHERE completeness_passed = 1
                  AND LOWER(COALESCE(platform, '')) != 'self'
                ORDER BY case_id ASC
                """
            ).fetchall()
        ]
    conn.close()

    rows: List[Dict[str, Any]] = []
    seen_ids = set()
    if include_personal:
        for pr in _load_personal_overlay_rows():
            rows.append(pr)
            seen_ids.add(pr["case_id"])
    for dr in db_rows:
        if dr["case_id"] not in seen_ids:
            rows.append(dr)
            seen_ids.add(dr["case_id"])

    records_by_id: Dict[str, Dict[str, Any]] = {}
    table_rows: List[Dict[str, Any]] = []

    for r in rows:
        raw_rec = json.loads(r["raw_record_json"])
        cid = r["case_id"]
        records_by_id[cid] = raw_rec

        row_keys = r.keys()
        dosing_raw = (
            r["dosing_pattern"] if "dosing_pattern" in row_keys else None
        ) or classify_dosing_pattern(raw_rec)
        dosing_display = DOSING_LABELS.get(dosing_raw, dosing_raw.capitalize())

        trig_raw = r["trigger_category"]
        trig_display = TRIGGER_LABELS.get(trig_raw, "Unspecified")

        diagnoses = json.loads(r["diagnoses_json"] or "[]")
        genetics = json.loads(r["genetic_testing_json"] or "[]")
        reasons = list(diagnoses)
        for g in genetics:
            if g and g not in " ".join(reasons):
                reasons.append(g)
        reason_str = "; ".join(reasons) if reasons else "Unspecified"

        er = r["eggs_retrieved"]
        mii = r["mature_mii"]
        mrate = r["maturity_rate_pct"]
        if mrate is None and er and mii is not None:
            mrate = round((mii / er) * 100.0, 1)
        er_mii_str = (
            f"{er} → {mii} ({mrate:.0f}%)"
            if (er is not None and mii is not None and mrate is not None)
            else f"{er or '—'} → {mii or '—'}"
        )

        priming_str = r["priming_type"] or "None"
        if r["priming_days"]:
            priming_str = f"{priming_str} ({r['priming_days']}d)"

        url = r["primary_url"] or ""
        platform = r["platform"] or "unknown"
        post_link = url if url.startswith("http") else None

        table_rows.append(
            {
                "case_id": cid,
                "Case": format_case_badge(cid, platform),
                "Age": r["age"],
                "AMH": r["amh_ng_ml"],
                "AFC": r["afc_total"],
                "Priming": priming_str,
                "Priming_Base": r["priming_type"] or "None",
                "Start IU": r["starting_gonadotropin_iu"],
                "Dosing type": dosing_display,
                "Stim days": r["total_stim_days"],
                "Trigger": trig_display,
                "Peak E2": r["peak_e2_pg_ml"],
                "ER → MII (%)": er_mii_str,
                "Maturity %": mrate,
                "ER": er,
                "MII": mii,
                "Blasts": r["blastocysts_total"],
                "Euploids": r["euploid_blasts"],
                "Scans": r["follicle_scan_checkpoints"],
                "Live births": r["live_births"] if "live_births" in row_keys else None,
                "Reason for IVF": reason_str,
                "Platform": platform,
                "Post link": post_link,
            }
        )

    return pd.DataFrame(table_rows), records_by_id


def load_cases_from_db() -> Tuple[pd.DataFrame, Dict[str, Dict[str, Any]]]:
    """Load all passing longitudinal cycles from SQLite without write-locking on reruns."""
    if not DB_PATH.exists():
        conn = init_database(DB_PATH, SCHEMA_SQL_PATH)
        conn.close()
    return _load_cases_cached(DB_PATH.stat().st_mtime, _include_personal_enabled())


def _apply_numeric_range(
    df: pd.DataFrame,
    col: str,
    selected_range: Tuple[float, float],
    full_range: Tuple[float, float],
    include_missing: bool,
) -> pd.DataFrame:
    if selected_range == full_range and include_missing:
        return df
    lo, hi = selected_range
    cond = (df[col] >= lo) & (df[col] <= hi)
    if include_missing:
        cond = cond | df[col].isna()
    return df[cond]


def render_sidebar_filters(df: pd.DataFrame) -> Tuple[pd.DataFrame, List[str]]:
    """Render shared parameter filters across pages and return (filtered_df, active_filter_badges)."""
    self_rows = df[df["Platform"].astype(str).str.lower() == "self"]
    has_self = not self_rows.empty
    self_cid = str(self_rows.iloc[0]["case_id"]) if has_self else None

    with st.sidebar:
        st.subheader(":material/filter_alt: Cohort filters")

        with st.container(horizontal=True):
            if has_self and st.button(
                "Match my baseline",
                icon=":material/my_location:",
                key="btn_match_baseline",
                width="stretch",
            ):
                for k in list(st.session_state.keys()):
                    if k.startswith("flt_"):
                        del st.session_state[k]
                st.session_state["preset_match_me"] = True
                st.rerun()

            if st.button(
                "Reset filters" if not has_self else "Reset",
                icon=":material/restart_alt:",
                key="btn_reset_filters",
                width="stretch",
            ):
                for k in list(st.session_state.keys()):
                    if k.startswith("flt_") or k == "preset_match_me":
                        del st.session_state[k]
                st.rerun()

        include_missing = st.checkbox(
            "Include rows with unreported metrics",
            value=True,
            key="flt_inc_missing",
            help="Keep cases where an optional metric (e.g., age on forum threads or pending euploids/live births) was not reported.",
        )
        always_pin_self = (
            st.checkbox(
                "Keep local reference pinned",
                value=True,
                key="flt_pin_self",
            )
            if has_self
            else False
        )

        match_me = has_self and st.session_state.get("preset_match_me", False)
        self_row_vals = self_rows.iloc[0] if has_self else None

        def num_bounds(col: str, fallback: Tuple[float, float]) -> Tuple[float, float]:
            valid = df[col].dropna()
            if valid.empty:
                return fallback
            lo, hi = float(valid.min()), float(valid.max())
            if lo == hi:
                hi = lo + 1.0
            return lo, hi

        def _self_window(
            bounds: Tuple[float, float], col: str, delta: float
        ) -> Tuple[float, float]:
            if not match_me or self_row_vals is None or pd.isna(self_row_vals[col]):
                return bounds
            center = float(self_row_vals[col])
            return (max(bounds[0], center - delta), min(bounds[1], center + delta))

        st.markdown("**Baseline & ovarian reserve**")
        age_b = num_bounds("Age", (25.0, 42.0))
        age_default = _self_window(age_b, "Age", 3.0)
        age_sel = st.slider("Age", age_b[0], age_b[1], age_default, step=1.0, key="flt_age")

        amh_b = num_bounds("AMH", (0.5, 6.0))
        amh_default = _self_window(amh_b, "AMH", 1.2)
        amh_sel = st.slider("AMH (ng/mL)", amh_b[0], amh_b[1], amh_default, step=0.1, key="flt_amh")

        afc_b = num_bounds("AFC", (5.0, 50.0))
        afc_default = _self_window(afc_b, "AFC", 8.0)
        afc_sel = st.slider("Baseline AFC", afc_b[0], afc_b[1], afc_default, step=1.0, key="flt_afc")

        st.markdown("**Protocol & stimulation**")
        priming_opts = sorted(df["Priming_Base"].dropna().unique().tolist())
        priming_sel = st.multiselect(
            "Priming type", priming_opts, default=priming_opts, key="flt_priming"
        )

        dosing_opts = sorted(df["Dosing type"].dropna().unique().tolist())
        dosing_sel = st.multiselect(
            "Dosing type", dosing_opts, default=dosing_opts, key="flt_dosing"
        )

        trigger_opts = sorted(df["Trigger"].dropna().unique().tolist())
        trigger_sel = st.multiselect(
            "Trigger type", trigger_opts, default=trigger_opts, key="flt_trigger"
        )

        iu_b = num_bounds("Start IU", (75.0, 600.0))
        iu_sel = st.slider(
            "Starting gonadotropin (IU)", iu_b[0], iu_b[1], iu_b, step=25.0, key="flt_iu"
        )

        days_b = num_bounds("Stim days", (5.0, 18.0))
        days_sel = st.slider("Stim days", days_b[0], days_b[1], days_b, step=1.0, key="flt_days")

        e2_b = num_bounds("Peak E2", (200.0, 5000.0))
        e2_sel = st.slider("Peak E2 (pg/mL)", e2_b[0], e2_b[1], e2_b, step=50.0, key="flt_e2")

        st.markdown("**Outcomes & source**")
        mrate_b = num_bounds("Maturity %", (0.0, 100.0))
        mrate_sel = st.slider(
            "Maturity rate (%)", mrate_b[0], mrate_b[1], mrate_b, step=5.0, key="flt_mrate"
        )

        blasts_b = num_bounds("Blasts", (0.0, 15.0))
        eup_b = num_bounds("Euploids", (0.0, 10.0))
        scans_b = num_bounds("Scans", (2.0, 8.0))
        lb_b = num_bounds("Live births", (0.0, 3.0))
        plat_opts = sorted(df["Platform"].dropna().unique().tolist())

        with st.expander("More outcome & source filters", icon=":material/tune:"):
            blasts_sel = st.slider(
                "Blastocysts", blasts_b[0], blasts_b[1], blasts_b, step=1.0, key="flt_blasts"
            )
            eup_sel = st.slider(
                "Euploids", eup_b[0], eup_b[1], eup_b, step=1.0, key="flt_eup"
            )
            scans_sel = st.slider(
                "Ultrasound scans", scans_b[0], scans_b[1], scans_b, step=1.0, key="flt_scans"
            )
            lb_sel = st.slider(
                "Live births", lb_b[0], lb_b[1], lb_b, step=1.0, key="flt_lb"
            )
            plat_sel = st.multiselect(
                "Platform", plat_opts, default=plat_opts, key="flt_plat"
            )
            reason_q = (
                st.text_input(
                    "Reason for IVF contains",
                    value="",
                    placeholder="e.g. PGT-M, MFI, DOR",
                    key="flt_reason",
                )
                .strip()
                .lower()
            )

    active_pills: List[str] = []
    if not include_missing:
        active_pills.append("Strict non-null metrics")
    for name, sel, bounds in [
        ("Age", age_sel, age_b),
        ("AMH", amh_sel, amh_b),
        ("AFC", afc_sel, afc_b),
        ("Start IU", iu_sel, iu_b),
        ("Stim days", days_sel, days_b),
        ("Peak E2", e2_sel, e2_b),
        ("Maturity %", mrate_sel, mrate_b),
        ("Blasts", blasts_sel, blasts_b),
        ("Euploids", eup_sel, eup_b),
        ("Scans", scans_sel, scans_b),
        ("Live births", lb_sel, lb_b),
    ]:
        if sel != bounds:
            active_pills.append(f"{name}: {sel[0]:g}–{sel[1]:g}")
    if len(priming_sel) < len(priming_opts):
        active_pills.append(f"Priming ({len(priming_sel)}/{len(priming_opts)})")
    if len(dosing_sel) < len(dosing_opts):
        active_pills.append(f"Dosing: {', '.join(dosing_sel)}")
    if len(trigger_sel) < len(trigger_opts):
        active_pills.append(f"Trigger: {', '.join(trigger_sel)}")
    if len(plat_sel) < len(plat_opts):
        active_pills.append(f"Platform: {', '.join(plat_sel)}")
    if reason_q:
        active_pills.append(f"Reason ~ '{reason_q}'")

    out = df.copy()
    out = _apply_numeric_range(out, "Age", age_sel, age_b, include_missing)
    out = _apply_numeric_range(out, "AMH", amh_sel, amh_b, include_missing)
    out = _apply_numeric_range(out, "AFC", afc_sel, afc_b, include_missing)
    out = _apply_numeric_range(out, "Start IU", iu_sel, iu_b, include_missing)
    out = _apply_numeric_range(out, "Stim days", days_sel, days_b, include_missing)
    out = _apply_numeric_range(out, "Peak E2", e2_sel, e2_b, include_missing)
    out = _apply_numeric_range(out, "Maturity %", mrate_sel, mrate_b, include_missing)
    out = _apply_numeric_range(out, "Blasts", blasts_sel, blasts_b, include_missing)
    out = _apply_numeric_range(out, "Euploids", eup_sel, eup_b, include_missing)
    out = _apply_numeric_range(out, "Scans", scans_sel, scans_b, include_missing)
    out = _apply_numeric_range(out, "Live births", lb_sel, lb_b, include_missing)

    out = out[out["Priming_Base"].isin(priming_sel)]
    out = out[out["Dosing type"].isin(dosing_sel)]
    out = out[out["Trigger"].isin(trigger_sel)]
    out = out[out["Platform"].isin(plat_sel)]

    if reason_q:
        out = out[out["Reason for IVF"].str.lower().str.contains(reason_q, na=False)]

    if (
        always_pin_self
        and self_cid is not None
        and self_cid not in out["case_id"].values
    ):
        self_row = df[df["case_id"] == self_cid]
        out = pd.concat([self_row, out], ignore_index=True)

    return out.reset_index(drop=True), active_pills


def _compute_beeswarm_offsets(
    values: List[float],
    max_half_width: float = 0.36,
    y_radius_mm: float = 1.0,
    x_step: float = 0.085,
) -> List[float]:
    """Compute symmetric horizontal beeswarm offsets (in stim-day units) for a single day's
    follicle measurements so overlapping or near-equal diameters fan out cleanly without colliding.
    """
    n = len(values)
    if n <= 1:
        return [0.0] * n

    placed: List[Tuple[float, float]] = []
    offsets: List[float] = []

    # Build symmetric candidate slot offsets: 0, +s, -s, +2s, -2s, ...
    max_steps = max(1, int(max_half_width / x_step))
    candidates: List[float] = [0.0]
    for k in range(1, max_steps + 1):
        candidates.append(round(k * x_step, 4))
        candidates.append(round(-k * x_step, 4))

    for y in values:
        chosen_dx: Optional[float] = None
        for dx in candidates:
            collision = False
            for px, py in placed:
                dy_norm = (y - py) / y_radius_mm
                dx_norm = (dx - px) / x_step
                if (dx_norm * dx_norm + dy_norm * dy_norm) < 0.96:
                    collision = True
                    break
            if not collision:
                chosen_dx = dx
                break

        if chosen_dx is None:
            # Fallback if a dense PCOS scan exceeds max_half_width: pick candidate maximizing min distance
            best_dx = 0.0
            best_min_d2 = -1.0
            fine_candidates = [
                round((i - 8) * (max_half_width / 8.0), 4) for i in range(17)
            ]
            for dx in fine_candidates:
                min_d2 = min(
                    ((dx - px) / x_step) ** 2 + ((y - py) / y_radius_mm) ** 2
                    for px, py in placed
                )
                if min_d2 > best_min_d2:
                    best_min_d2 = min_d2
                    best_dx = dx
            chosen_dx = best_dx

        placed.append((chosen_dx, y))
        offsets.append(chosen_dx)

    # Re-center each tight cluster around x=0 so odd/even counts sit symmetrically on the stim day
    visited = [False] * n
    centered = list(offsets)
    for i in range(n):
        if visited[i]:
            continue
        cluster = [i]
        visited[i] = True
        queue = [i]
        while queue:
            cur = queue.pop()
            for j in range(n):
                if not visited[j] and abs(values[j] - values[cur]) <= y_radius_mm * 1.05:
                    visited[j] = True
                    cluster.append(j)
                    queue.append(j)
        mean_dx = (min(offsets[idx] for idx in cluster) + max(offsets[idx] for idx in cluster)) / 2.0
        if abs(mean_dx) > 1e-6:
            for idx in cluster:
                shifted = centered[idx] - mean_dx
                centered[idx] = max(-max_half_width, min(max_half_width, round(shifted, 4)))

    return centered


def build_longitudinal_figure(
    record: Dict[str, Any],
    cohort_mode: str = "tertile",
    overlay_ref_record: Optional[Dict[str, Any]] = None,
    cap_post_trigger_p4: bool = True,
    show_lh_curve: bool = False,
    label_all_daily_doses: bool = False,
) -> Any:
    """Build the 3-panel synchronized longitudinal chart sharing one Stim Day X-axis,
    with each subplot displaying its own simplified legend on the right:
      Row 1 (`legend`): Combined follicle sizes (mm) + unified cohort mean trajectories
      Row 2 (`legend2`): Serum Estradiol E2 (pg/mL, left Y) + Progesterone P4 (ng/mL, right Y)
      Row 3 (`legend3`): Medication & trigger arrows (red = rFSH, orange = Menopur, slate = antagonist, black = trigger)
    """
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots

    fig = make_subplots(
        rows=3,
        cols=1,
        shared_xaxes=True,
        vertical_spacing=0.07,
        row_heights=[0.46, 0.30, 0.24],
        specs=[
            [{"secondary_y": False}],
            [{"secondary_y": True}],
            [{"secondary_y": False}],
        ],
        subplot_titles=(
            f"Follicle size distribution & cohort trajectories ({COHORT_MODE_LABELS.get(cohort_mode, cohort_mode)})",
            "Serum estradiol (E2) & progesterone (P4)" + (" + LH" if show_lh_curve else ""),
            "Daily medications & trigger",
        ),
    )

    daily = sorted(record.get("daily_monitoring") or [], key=lambda d: d.get("stim_day", 0))
    proto = record.get("protocol") or {}
    trig_day = (proto.get("trigger") or {}).get("stim_day") or proto.get("total_stim_days")

    fig.add_hrect(
        y0=16.0,
        y1=22.0,
        fillcolor="rgba(16, 185, 129, 0.09)",
        line_width=0,
        annotation_text="16–22 mm mature zone",
        annotation_position="top left",
        annotation_font={"size": 10, "color": "#047857"},
        row=1,
        col=1,
    )
    fig.add_hline(
        y=10.0,
        line_width=1,
        line_dash="dot",
        line_color="rgba(100, 116, 139, 0.40)",
        annotation_text="10 mm threshold",
        annotation_position="bottom left",
        annotation_font={"size": 10, "color": "#64748B"},
        row=1,
        col=1,
    )

    # Combine all follicles into measured vs estimated series (keeping circle symbol + blue color family)
    fx_meas: List[float] = []
    fy_meas: List[float] = []
    ftext_meas: List[str] = []
    fx_est: List[float] = []
    fy_est: List[float] = []
    ftext_est: List[str] = []

    for d in daily:
        sd = d.get("stim_day", 0)
        if sd <= 0:
            continue
        us = d.get("ultrasound") or {}
        all_follicles, is_est, src_text = estimate_scan_size_distribution(
            us, stim_day=sd, day_notes=d.get("notes")
        )
        if not all_follicles:
            continue

        note_to_show = src_text or us.get("small_unmeasured_note")
        extra_note = f"<br>Reported text: {note_to_show}" if note_to_show else ""

        # Beeswarm horizontal offsets so overlapping or near-equal follicle diameters never collide
        swarm_offsets = _compute_beeswarm_offsets(all_follicles)
        for val, offset in zip(all_follicles, swarm_offsets):
            x_val = round(sd + offset, 4)
            if is_est:
                fx_est.append(x_val)
                fy_est.append(val)
                ftext_est.append(
                    f"Stim day {sd} · <b>[Estimated] {val:.1f} mm</b> (n={len(all_follicles)}){extra_note}"
                )
            else:
                fx_meas.append(x_val)
                fy_meas.append(val)
                ftext_meas.append(
                    f"Stim day {sd} · Follicle: <b>{val:.1f} mm</b> (n={len(all_follicles)}){extra_note}"
                )

    if fx_meas:
        fig.add_trace(
            go.Scatter(
                x=fx_meas,
                y=fy_meas,
                mode="markers",
                name="Follicles (mm)",
                legend="legend",
                marker={"size": 7.5, "color": "#2563EB", "opacity": 0.60, "symbol": "circle"},
                text=ftext_meas,
                hoverinfo="text",
            ),
            row=1,
            col=1,
        )

    if fx_est:
        fig.add_trace(
            go.Scatter(
                x=fx_est,
                y=fy_est,
                mode="markers",
                name="Estimated follicles (mm)",
                legend="legend",
                marker={
                    "size": 7.5,
                    "color": "rgba(37, 99, 235, 0.20)",
                    "symbol": "circle",
                    "line": {"width": 1.4, "color": "#2563EB"},
                },
                text=ftext_est,
                hoverinfo="text",
            ),
            row=1,
            col=1,
        )

    # Cohort mean trajectories share one single color (#1E293B) and line styles (solid / dash / dot)
    cohort_series = compute_scan_cohort_series(record, mode=cohort_mode)
    for ser in cohort_series:
        pts = ser["points"]
        if len(pts) >= 2 or (ser["key"] == "recruited" and len(pts) >= 1):
            fig.add_trace(
                go.Scatter(
                    x=[p[0] for p in pts],
                    y=[round(p[1], 1) for p in pts],
                    mode="lines" if len(pts) >= 2 else "markers",
                    name=ser["label"],
                    legend="legend",
                    line={"color": ser["color"], "width": 2.3, "dash": ser["dash"]},
                    marker={"size": 6, "color": ser["color"], "symbol": "circle"},
                    hovertext=[
                        f"Day {p[0]} · {ser['label']}: <b>{p[1]:.1f} mm</b> (n={p[2]})"
                        for p in pts
                    ],
                    hoverinfo="text",
                ),
                row=1,
                col=1,
            )

    e2_pts: List[Tuple[int, float]] = []
    p4_pre_pts: List[Tuple[int, float]] = []
    p4_post_pts: List[Tuple[int, float]] = []
    lh_pts: List[Tuple[int, float]] = []

    for d in daily:
        sd = d.get("stim_day", 0)
        h = d.get("hormones") or {}
        if h.get("e2_pg_ml") is not None:
            e2_pts.append((sd, float(h["e2_pg_ml"])))
        if h.get("p4_ng_ml") is not None:
            p4_val = float(h["p4_ng_ml"])
            if cap_post_trigger_p4 and trig_day is not None and sd > trig_day:
                p4_post_pts.append((sd, p4_val))
            else:
                p4_pre_pts.append((sd, p4_val))
        if show_lh_curve and h.get("lh_miu_ml") is not None:
            lh_pts.append((sd, float(h["lh_miu_ml"])))

    if e2_pts:
        fig.add_trace(
            go.Scatter(
                x=[p[0] for p in e2_pts],
                y=[p[1] for p in e2_pts],
                mode="lines+markers+text",
                name="Estradiol (E2)",
                legend="legend2",
                line={"color": "#2563EB", "width": 2.8},
                marker={"size": 7.5, "color": "#2563EB", "symbol": "circle"},
                text=[f"{int(round(p[1]))}" for p in e2_pts],
                textposition="top center",
                textfont={"size": 10, "color": "#1D4ED8"},
            ),
            row=2,
            col=1,
            secondary_y=False,
        )

    if p4_pre_pts:
        fig.add_trace(
            go.Scatter(
                x=[p[0] for p in p4_pre_pts],
                y=[p[1] for p in p4_pre_pts],
                mode="lines+markers+text",
                name="Progesterone (P4)",
                legend="legend2",
                line={"color": "#D97706", "width": 2.4, "dash": "dash"},
                marker={"size": 7, "color": "#D97706", "symbol": "circle"},
                text=[f"{p[1]:.2f}" for p in p4_pre_pts],
                textposition="bottom center",
                textfont={"size": 10, "color": "#B45309"},
            ),
            row=2,
            col=1,
            secondary_y=True,
        )
        fig.add_trace(
            go.Scatter(
                x=[0, max([p[0] for p in p4_pre_pts] + [trig_day or 10])],
                y=[1.5, 1.5],
                mode="lines",
                name="P4 1.5 ng/mL threshold",
                line={"color": "rgba(217, 119, 6, 0.30)", "width": 1.2, "dash": "dot"},
                hoverinfo="skip",
                showlegend=False,
            ),
            row=2,
            col=1,
            secondary_y=True,
        )

    if lh_pts:
        fig.add_trace(
            go.Scatter(
                x=[p[0] for p in lh_pts],
                y=[p[1] for p in lh_pts],
                mode="lines+markers+text",
                name="LH",
                legend="legend2",
                line={"color": "#64748B", "width": 2, "dash": "dot"},
                marker={"size": 6.5, "color": "#64748B", "symbol": "circle"},
                text=[f"LH {p[1]:.1f}" for p in lh_pts],
                textposition="top right",
                textfont={"size": 9, "color": "#475569"},
            ),
            row=2,
            col=1,
            secondary_y=True,
        )

    for sd_post, p4_post in p4_post_pts:
        lh_match = next(
            (
                float((d.get("hormones") or {}).get("lh_miu_ml"))
                for d in daily
                if d.get("stim_day") == sd_post
                and (d.get("hormones") or {}).get("lh_miu_ml") is not None
            ),
            None,
        )
        lh_suffix = f" · LH: {lh_match:.1f}" if lh_match is not None else ""
        fig.add_annotation(
            x=sd_post,
            y=1.0,
            xref="x2",
            yref="y2 domain",
            text=f"Post-trigger lab (Day {sd_post}): P4 {p4_post:.2f} ng/mL{lh_suffix}",
            showarrow=False,
            bgcolor="#FEF3C7",
            bordercolor="#D97706",
            font={"size": 10, "color": "#92400E"},
        )

    if overlay_ref_record and overlay_ref_record.get("case_id") != record.get("case_id"):
        ref_id = overlay_ref_record.get("case_id", "Ref")
        ref_plat = (overlay_ref_record.get("source") or {}).get("platform")
        ref_short = "Local Reference" if str(ref_plat or "").lower() == "self" else ref_id
        ref_daily = sorted(
            overlay_ref_record.get("daily_monitoring") or [],
            key=lambda d: d.get("stim_day", 0),
        )
        ref_e2 = [
            (d["stim_day"], float(d["hormones"]["e2_pg_ml"]))
            for d in ref_daily
            if (d.get("hormones") or {}).get("e2_pg_ml") is not None
        ]
        if ref_e2:
            fig.add_trace(
                go.Scatter(
                    x=[p[0] for p in ref_e2],
                    y=[p[1] for p in ref_e2],
                    mode="lines+markers",
                    name=f"{ref_short} E2",
                    legend="legend2",
                    line={"color": "rgba(37, 99, 235, 0.42)", "width": 2, "dash": "dot"},
                    marker={"size": 5, "color": "rgba(37, 99, 235, 0.55)", "symbol": "circle"},
                ),
                row=2,
                col=1,
                secondary_y=False,
            )

        ref_series = compute_scan_cohort_series(overlay_ref_record, mode=cohort_mode)
        ref_lead = next((s for s in ref_series if s["key"] == "lead"), None)
        if ref_lead and ref_lead["points"]:
            pts = ref_lead["points"]
            fig.add_trace(
                go.Scatter(
                    x=[p[0] for p in pts],
                    y=[round(p[1], 1) for p in pts],
                    mode="lines",
                    name=f"{ref_short} lead",
                    legend="legend",
                    line={"color": "rgba(30, 41, 59, 0.45)", "width": 2, "dash": "longdash"},
                ),
                row=1,
                col=1,
            )

    # Row 3: All medication & trigger events share one single triangle-up shape
    med_events = expand_daily_medication_lanes(record)
    lane_config = {
        "rfsh": {
            "y": 3.0,
            "name": "Gonal-F / Follistim",
            "color": "#DC2626",
            "base_size": 12,
        },
        "menopur": {
            "y": 2.0,
            "name": "Menopur",
            "color": "#EA580C",
            "base_size": 12,
        },
        "antagonist": {
            "y": 1.0,
            "name": "Antagonist",
            "color": "#64748B",
            "base_size": 11,
        },
        "trigger": {
            "y": 0.0,
            "name": "Trigger",
            "color": "#111827",
            "base_size": 15,
        },
    }

    for cat, cfg in lane_config.items():
        cat_items = sorted(
            [e for e in med_events if e["category"] == cat],
            key=lambda e: e["stim_day"],
        )
        if not cat_items:
            continue

        xs = [e["stim_day"] for e in cat_items]
        ys = [cfg["y"]] * len(cat_items)
        opacities: List[float] = []
        labels: List[str] = []
        hovers: List[str] = []

        for item in cat_items:
            sd = item["stim_day"]
            ctype = item.get("change_type", "steady")
            dval = item.get("dose")
            prev_d = item.get("prev_dose")
            inferred = bool(item.get("inferred"))
            dose_num = _format_dose_num(dval)
            unit = item.get("unit") or ""

            if cat == "trigger":
                opacities.append(1.0)
                labels.append("<b>Trigger</b>")
            elif ctype in ("step_up", "step_down"):
                arrow_ch = "↗" if ctype == "step_up" else "↘"
                opacities.append(1.0)
                labels.append(f"<b>{arrow_ch}{dose_num}</b>" if dose_num else f"<b>{arrow_ch}</b>")
            elif ctype == "start":
                opacities.append(0.65 if inferred else 0.95)
                labels.append(f"<b>{dose_num}</b>" if dose_num else ("Start" if not inferred else ""))
            elif ctype == "pre_trigger_partial":
                opacities.append(0.85)
                labels.append(f"{dose_num}*" if dose_num else "*")
            else:
                opacities.append(0.45 if inferred else 0.88)
                labels.append(dose_num if (label_all_daily_doses and dose_num) else "")

            dose_str = f"{dose_num} {unit}".strip() if dose_num else ""
            transition_str = ""
            if ctype == "step_up" and prev_d is not None and dval is not None:
                transition_str = f" · <b>Step-up ({_format_dose_num(prev_d)} → {dose_num} {unit})</b>"
            elif ctype == "step_down" and prev_d is not None and dval is not None:
                transition_str = f" · <b>Step-down ({_format_dose_num(prev_d)} → {dose_num} {unit})</b>"
            elif ctype == "start":
                transition_str = " · <b>Start</b>"
            inf_str = " <i>(continuous schedule)</i>" if inferred else ""
            note_str = f"<br>Note: {item['note']}" if item.get("note") else ""
            hovers.append(
                f"Stim day {sd}: <b>{item['drug']}</b> {dose_str}{transition_str}{inf_str}{note_str}".strip()
            )

        fig.add_trace(
            go.Scatter(
                x=xs,
                y=ys,
                mode="markers+text",
                name=cfg["name"],
                legend="legend3",
                marker={
                    "symbol": "triangle-up",
                    "size": cfg["base_size"],
                    "color": cfg["color"],
                    "opacity": opacities,
                    "line": {"width": 1.0, "color": "#FFFFFF"},
                },
                text=labels,
                textposition="top center",
                textfont={"size": 10, "color": cfg["color"]},
                hovertext=hovers,
                hoverinfo="text",
            ),
            row=3,
            col=1,
        )

    if trig_day is not None:
        er_day = trig_day + 2
        fig.add_vline(
            x=trig_day,
            line_width=1.3,
            line_dash="dash",
            line_color="#111827",
            opacity=0.45,
        )
        fig.add_vline(
            x=er_day,
            line_width=1.1,
            line_dash="dot",
            line_color="#64748B",
            opacity=0.55,
        )
        fig.add_annotation(
            x=er_day,
            y=0.0,
            xref="x3",
            yref="y4",
            text="<b>ER</b>",
            showarrow=False,
            yshift=12,
            font={"size": 10, "color": "#334155"},
        )

    fig.update_yaxes(title_text="Follicle size (mm)", rangemode="tozero", row=1, col=1)
    fig.update_yaxes(
        title_text="Estradiol E2 (pg/mL)",
        title_font={"color": "#2563EB"},
        rangemode="tozero",
        row=2,
        col=1,
        secondary_y=False,
    )
    sec_title = "P4 (ng/mL)" + (" / LH" if show_lh_curve else "")
    fig.update_yaxes(
        title_text=sec_title,
        title_font={"color": "#D97706"},
        rangemode="tozero",
        showgrid=False,
        row=2,
        col=1,
        secondary_y=True,
    )
    fig.update_yaxes(
        tickmode="array",
        tickvals=[0.0, 1.0, 2.0, 3.0],
        ticktext=["Trigger", "Antagonist", "Menopur", "rFSH"],
        range=[-0.6, 3.9],
        showgrid=True,
        row=3,
        col=1,
    )
    fig.update_xaxes(
        title_text="Stimulation day (0 = baseline)",
        dtick=1,
        showspikes=True,
        spikemode="across",
        spikesnap="cursor",
        row=3,
        col=1,
    )
    fig.update_xaxes(dtick=1, showspikes=True, spikemode="across", row=1, col=1)
    fig.update_xaxes(dtick=1, showspikes=True, spikemode="across", row=2, col=1)

    # Align each subplot's own legend vertically to the right of that subplot
    y1_dom = fig.layout.yaxis.domain or (0.60, 1.0)
    y2_dom = fig.layout.yaxis2.domain or (0.28, 0.54)
    y3_dom = fig.layout.yaxis4.domain or (0.0, 0.21)

    def _right_legend_cfg(dom: Tuple[float, float]) -> Dict[str, Any]:
        return {
            "orientation": "v",
            "x": 1.08,
            "xanchor": "left",
            "y": round((dom[0] + dom[1]) / 2.0, 4),
            "yanchor": "middle",
            "font": {"size": 11},
            "bgcolor": "rgba(255, 255, 255, 0.0)",
            "itemwidth": 30,
        }

    fig.update_layout(
        height=770,
        template="plotly_white",
        hovermode="closest",
        legend=_right_legend_cfg(y1_dom),
        legend2=_right_legend_cfg(y2_dom),
        legend3=_right_legend_cfg(y3_dom),
        margin={"l": 65, "r": 195, "t": 38, "b": 48},
    )
    return fig


def build_multi_cycle_comparison_figure(
    case_ids: List[str],
    records_by_id: Dict[str, Dict[str, Any]],
    cohort_mode: str = "fixed_rank",
) -> Any:
    """Build a synchronized 3-panel multi-cycle overlay figure."""
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots

    fig = make_subplots(
        rows=3,
        cols=1,
        shared_xaxes=True,
        vertical_spacing=0.07,
        row_heights=[0.42, 0.33, 0.25],
        subplot_titles=(
            f"Lead cohort follicle trajectory ({COHORT_MODE_LABELS.get(cohort_mode, cohort_mode)})",
            "Serum estradiol (E2 pg/mL) trajectory",
            "Total daily gonadotropin dose (rFSH + hMG IU/day)",
        ),
    )

    fig.add_hrect(
        y0=16.0,
        y1=22.0,
        fillcolor="rgba(16, 185, 129, 0.10)",
        line_width=0,
        annotation_text="16–22 mm mature target zone",
        annotation_position="top left",
        annotation_font={"size": 10, "color": "#047857"},
        row=1,
        col=1,
    )

    for idx, cid in enumerate(case_ids):
        rec = records_by_id.get(cid)
        if not rec:
            continue
        color = COMPARE_PALETTE[idx % len(COMPARE_PALETTE)]
        disp_name = format_case_badge(cid)
        proto = rec.get("protocol") or {}
        trig_day = (proto.get("trigger") or {}).get("stim_day") or proto.get("total_stim_days")

        series = compute_scan_cohort_series(rec, mode=cohort_mode)
        lead_ser = next((s for s in series if s["key"] == "lead"), None)
        if lead_ser and lead_ser["points"]:
            pts = lead_ser["points"]
            fig.add_trace(
                go.Scatter(
                    x=[p[0] for p in pts],
                    y=[round(p[1], 1) for p in pts],
                    mode="lines+markers",
                    name=disp_name,
                    legendgroup=cid,
                    line={"color": color, "width": 2.8},
                    marker={"size": 8, "color": color},
                    hovertext=[
                        f"<b>{disp_name}</b> · Day {p[0]}<br>Lead mean: {p[1]:.1f} mm (n={p[2]})"
                        for p in pts
                    ],
                    hoverinfo="text",
                ),
                row=1,
                col=1,
            )
            if trig_day is not None:
                fig.add_vline(
                    x=trig_day,
                    line_width=1.2,
                    line_dash="dot",
                    line_color=color,
                    opacity=0.45,
                )

        daily = sorted(rec.get("daily_monitoring") or [], key=lambda d: d.get("stim_day", 0))
        e2_pts = [
            (d["stim_day"], float(d["hormones"]["e2_pg_ml"]))
            for d in daily
            if (d.get("hormones") or {}).get("e2_pg_ml") is not None
        ]
        if e2_pts:
            fig.add_trace(
                go.Scatter(
                    x=[p[0] for p in e2_pts],
                    y=[p[1] for p in e2_pts],
                    mode="lines+markers",
                    name=f"{disp_name} E2",
                    legendgroup=cid,
                    showlegend=False,
                    line={"color": color, "width": 2.5},
                    marker={"size": 7, "color": color},
                    hovertext=[
                        f"<b>{disp_name}</b> · Day {p[0]}<br>E2: {int(round(p[1])):,} pg/mL"
                        for p in e2_pts
                    ],
                    hoverinfo="text",
                ),
                row=2,
                col=1,
            )

        lanes = expand_daily_medication_lanes(rec)
        iu_by_day: Dict[int, float] = {}
        for ev in lanes:
            if ev["category"] in ("rfsh", "menopur") and ev.get("dose") is not None:
                if (ev.get("unit") or "iu").lower() in ("iu", ""):
                    sd = ev["stim_day"]
                    iu_by_day[sd] = iu_by_day.get(sd, 0.0) + float(ev["dose"])
        if iu_by_day:
            iu_pts = sorted(iu_by_day.items())
            fig.add_trace(
                go.Scatter(
                    x=[p[0] for p in iu_pts],
                    y=[p[1] for p in iu_pts],
                    mode="lines+markers",
                    name=f"{disp_name} Total IU",
                    legendgroup=cid,
                    showlegend=False,
                    line={"color": color, "width": 2.2, "shape": "hv"},
                    marker={"size": 6, "color": color, "symbol": "triangle-up"},
                    hovertext=[
                        f"<b>{disp_name}</b> · Day {p[0]}<br>Total gonadotropin: {int(round(p[1]))} IU"
                        for p in iu_pts
                    ],
                    hoverinfo="text",
                ),
                row=3,
                col=1,
            )

    fig.update_yaxes(title_text="Lead size (mm)", rangemode="tozero", row=1, col=1)
    fig.update_yaxes(title_text="E2 (pg/mL)", rangemode="tozero", row=2, col=1)
    fig.update_yaxes(title_text="Total IU / day", rangemode="tozero", row=3, col=1)
    fig.update_xaxes(
        title_text="Stimulation day (0 = baseline)",
        dtick=1,
        showspikes=True,
        spikemode="across",
        row=3,
        col=1,
    )
    fig.update_xaxes(dtick=1, showspikes=True, spikemode="across", row=1, col=1)
    fig.update_xaxes(dtick=1, showspikes=True, spikemode="across", row=2, col=1)

    fig.update_layout(
        height=730,
        template="plotly_white",
        hovermode="closest",
        legend={
            "orientation": "h",
            "yanchor": "bottom",
            "y": 1.03,
            "xanchor": "left",
            "x": 0.0,
            "font": {"size": 11},
        },
        margin={"l": 65, "r": 45, "t": 80, "b": 45},
    )
    return fig
