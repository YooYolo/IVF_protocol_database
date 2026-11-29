"""Cycle detail page: synchronized 3-panel longitudinal chart & rank-tertile follicle growth summary."""

from typing import Any, Dict, List

import pandas as pd
import streamlit as st

from ivf_db.analytics import (
    classify_dosing_pattern,
    compute_cohort_sizes_and_growth_tables,
    estimate_scan_size_distribution,
    extract_estimated_scan_logs,
)
from ivf_db.dashboard_utils import (
    COHORT_MODE_LABELS,
    DOSING_LABELS,
    TRIGGER_LABELS,
    build_longitudinal_figure,
    format_case_badge,
    get_self_case_id,
)

records_by_id: Dict[str, Dict[str, Any]] = st.session_state["_shared_records"]
filtered_df: pd.DataFrame = st.session_state["_shared_filtered_df"]
filtered_ids: List[str] = filtered_df["case_id"].astype(str).tolist()

available_ids = list(filtered_ids) if filtered_ids else list(records_by_id.keys())
current_id = st.session_state.get("selected_case_id", available_ids[0])
if current_id not in records_by_id:
    current_id = available_ids[0]
if current_id not in available_ids:
    available_ids = [current_id] + available_ids
cur_idx = available_ids.index(current_id)


def _format_case_option(cid: str) -> str:
    r = records_by_id.get(cid, {})
    b = r.get("patient_baseline") or {}
    p = r.get("protocol") or {}
    o = r.get("outcomes") or {}
    age_s = f"{int(b['age'])}y" if b.get("age") is not None else "—y"
    afc_s = f"AFC {b['afc_total']}" if b.get("afc_total") is not None else "AFC —"
    dosing_s = DOSING_LABELS.get(classify_dosing_pattern(r), "Steady")
    er_mii_s = f"{o.get('eggs_retrieved') or '—'} ER → {o.get('mature_mii') or '—'} MII"
    return (
        f"{format_case_badge(cid)}  "
        f"({age_s} · {afc_s} · {dosing_s} {p.get('starting_gonadotropin_total_iu') or '—'} IU · {er_mii_s})"
    )


def _on_detail_picker_change() -> None:
    st.session_state["selected_case_id"] = st.session_state["detail_case_picker"]


if st.session_state.get("detail_case_picker") not in available_ids:
    st.session_state["detail_case_picker"] = current_id

nav1, nav2, nav3, nav4, nav5 = st.columns(
    [1.15, 0.65, 0.65, 2.55, 1.25], vertical_alignment="center"
)
with nav1:
    if st.button("Cohort table", icon=":material/arrow_back:", width="stretch"):
        st.switch_page("app_pages/overview.py")
with nav2:
    if st.button(
        "Prev",
        icon=":material/chevron_left:",
        disabled=(len(available_ids) <= 1),
        width="stretch",
    ):
        prev_id = available_ids[(cur_idx - 1) % len(available_ids)]
        st.session_state["selected_case_id"] = prev_id
        st.session_state["detail_case_picker"] = prev_id
        st.rerun()
with nav3:
    if st.button(
        "Next",
        icon=":material/chevron_right:",
        disabled=(len(available_ids) <= 1),
        width="stretch",
    ):
        next_id = available_ids[(cur_idx + 1) % len(available_ids)]
        st.session_state["selected_case_id"] = next_id
        st.session_state["detail_case_picker"] = next_id
        st.rerun()
with nav4:
    chosen_id = st.selectbox(
        "Inspect cycle entry",
        options=available_ids,
        format_func=_format_case_option,
        label_visibility="collapsed",
        key="detail_case_picker",
        on_change=_on_detail_picker_change,
    )
    st.session_state["selected_case_id"] = chosen_id
with nav5:
    if st.button(
        "Compare cycle",
        icon=":material/compare_arrows:",
        width="stretch",
    ):
        self_cid = get_self_case_id(records_by_id)
        pair = (
            [self_cid, chosen_id]
            if self_cid and chosen_id != self_cid and self_cid in records_by_id
            else available_ids[:2]
        )
        dedup: List[str] = []
        for c in pair:
            if c not in dedup:
                dedup.append(c)
        st.session_state["compare_case_ids"] = dedup
        st.switch_page("app_pages/compare_cycles.py")

rec = records_by_id[chosen_id]
base = rec.get("patient_baseline") or {}
proto = rec.get("protocol") or {}
prim = proto.get("priming") or {}
trig = proto.get("trigger") or {}
out = rec.get("outcomes") or {}
src = rec.get("source") or {}

dosing_label = DOSING_LABELS.get(classify_dosing_pattern(rec), "Steady")
trig_label = TRIGGER_LABELS.get(trig.get("trigger_category"), "Unspecified")

st.title(f":material/monitoring: Cycle detail: `{chosen_id}`")

urls = [u for u in (src.get("urls") or []) if u.startswith("http")]
links_md = (
    " · ".join(f"[Source post {i + 1} ↗]({u})" for i, u in enumerate(urls[:5]))
    if urls
    else "`Local summary document`"
)
reasons = (base.get("diagnoses") or []) + [
    g
    for g in (base.get("genetic_testing_plan") or [])
    if g not in " ".join(base.get("diagnoses") or [])
]
ant_str = proto.get("antagonist_drug") or "None"
if proto.get("antagonist_start_stim_day"):
    ant_str = f"{ant_str} (Day {proto['antagonist_start_stim_day']})"

with st.container(border=True):
    st.markdown(
        f"**Platform:** `{src.get('platform', 'unknown')}` ({links_md}) &nbsp;|&nbsp; "
        f"**Protocol:** `{proto.get('protocol_type', '—')}` &nbsp;|&nbsp; "
        f"**Priming:** `{prim.get('type') or 'None'}` &nbsp;|&nbsp; "
        f"**Dosing:** `{dosing_label}` (start `{proto.get('starting_gonadotropin_total_iu') or '—'} IU`) &nbsp;|&nbsp; "
        f"**Suppression:** `{ant_str}` &nbsp;|&nbsp; "
        f"**Trigger:** `{trig_label}` &nbsp;|&nbsp; "
        f"**Indication:** {', '.join(reasons) if reasons else 'Unspecified'}"
    )

with st.container(horizontal=True):
    st.metric(
        "Age / AMH",
        f"{base.get('age') or '—'}y / {base.get('amh_ng_ml') or '—'}",
        border=True,
    )
    st.metric("Baseline AFC", f"{base.get('afc_total') or '—'}", border=True)
    st.metric(
        "Eggs retrieved",
        f"{out.get('eggs_retrieved') if out.get('eggs_retrieved') is not None else '—'}",
        border=True,
    )
    mrate = out.get("maturity_rate_pct")
    if mrate is None and out.get("eggs_retrieved") and out.get("mature_mii") is not None:
        mrate = round((out["mature_mii"] / out["eggs_retrieved"]) * 100.0, 1)
    st.metric(
        "Mature (MII)",
        f"{out.get('mature_mii') if out.get('mature_mii') is not None else '—'}",
        f"{mrate:.1f}% of ER" if mrate is not None else None,
        border=True,
    )
    st.metric(
        "Blasts / euploids",
        f"{out.get('blastocysts_total') if out.get('blastocysts_total') is not None else '—'} / "
        f"{out.get('euploid_blasts') if out.get('euploid_blasts') is not None else '—'}",
        border=True,
    )
    st.metric(
        "Live births",
        f"{out.get('live_births') if out.get('live_births') is not None else '—'}",
        border=True,
    )

with st.container(border=True):
    st.subheader(":material/ssid_chart: Synchronized follicle, hormone & medication timeline")
    ctl1, ctl2, ctl3 = st.columns([2.2, 1.5, 2.3], vertical_alignment="bottom")
    with ctl1:
        cohort_mode = st.selectbox(
            "Cohort definition (chart & growth table)",
            options=list(COHORT_MODE_LABELS.keys()),
            format_func=lambda m: COHORT_MODE_LABELS[m],
            index=0,
            key="detail_cohort_mode",
            help=(
                "Dynamic tertiles splits follicles at each scan into top/middle/bottom 1/3; "
                "Fixed-rank anchors rank slices to Scan 1 so newly recruited <10 mm follicles "
                "appear separately instead of diluting growth rates."
            ),
        )
    with ctl2:
        ref_options = ["none"] + [cid for cid in records_by_id if cid != chosen_id]
        ref_choice = st.selectbox(
            "Overlay reference cycle (optional)",
            options=ref_options,
            index=0,
            format_func=lambda c: "None" if c == "none" else format_case_badge(c),
            key="detail_ref_overlay",
        )
    with ctl3:
        with st.container(horizontal=True):
            cap_p4 = st.toggle(
                "Cap post-trigger P4",
                value=True,
                key="detail_cap_p4",
                help="Keep pre-trigger P4 (0–2.5 ng/mL) readable by showing post-trigger P4 surge as an annotation.",
            )
            show_lh = st.toggle(
                "Show LH",
                value=False,
                key="detail_show_lh",
                help="Plot serum LH (mIU/mL) when reported.",
            )
            all_doses = st.toggle(
                "All daily IU",
                value=False,
                key="detail_all_doses",
                help="Label every daily medication arrow in addition to start and dose-change days.",
            )

    ref_rec = records_by_id.get(ref_choice) if ref_choice != "none" else None
    fig = build_longitudinal_figure(
        rec,
        cohort_mode=cohort_mode,
        overlay_ref_record=ref_rec,
        cap_post_trigger_p4=cap_p4,
        show_lh_curve=show_lh,
        label_all_daily_doses=all_doses,
    )
    st.plotly_chart(
        fig,
        key="detail_longitudinal_chart",
        alt="Synchronized follicle size, hormone, and medication timeline across stimulation days",
    )

with st.container(border=True):
    st.subheader(
        f":material/analytics: Follicle growth summary table — {COHORT_MODE_LABELS[cohort_mode]}"
    )
    if cohort_mode == "tertile":
        st.caption(
            "Measured follicles at each ultrasound scan are ranked largest-to-smallest and partitioned into "
            "**Lead cohort (top 1/3)**, **Intermediate cohort (middle 1/3)**, and **Trailing cohort (bottom 1/3)**, "
            "listing actual follicle diameters (`mm`) in the top table and aligned scan-to-scan growth (`mm` and `mm/day`) right underneath."
        )
    elif cohort_mode == "fixed_rank":
        st.caption(
            "Cohorts are anchored to **Scan 1 rank positions** so follicles crossing `10 mm` on later scans are "
            "tracked separately in **Newly recruited** instead of diluting Lead/Intermediate velocity (`mm/day`)."
        )
    else:
        st.caption(
            "Follicles at each scan are grouped into clinical maturity bands (**≥16 mm**, **12–15.9 mm**, **<12 mm**), "
            "listing actual follicle diameters (`mm`) above and count shifts (`Δn`) across scans directly underneath."
        )

    size_cols, size_rows, growth_cols, growth_rows = compute_cohort_sizes_and_growth_tables(
        rec, mode=cohort_mode, include_overall=True
    )
    est_scan_logs = extract_estimated_scan_logs(rec)

    if size_rows:
        sizes_df = pd.DataFrame(size_rows)[size_cols]
        growth_df = pd.DataFrame(growth_rows)[growth_cols]

        size_col_cfg = {
            "Cohort": st.column_config.TextColumn(
                "Cohort", width="medium", pinned=True
            ),
            **{
                col: st.column_config.TextColumn(col, width="medium")
                for col in size_cols
                if col != "Cohort"
            },
        }
        growth_col_cfg = {
            "Cohort": st.column_config.TextColumn(
                "Cohort", width="medium", pinned=True
            ),
            **{
                col: st.column_config.TextColumn(col, width="medium")
                for col in growth_cols
                if col != "Cohort"
            },
        }

        st.markdown("**Per-scan follicle sizes & cohort counts (`n`)**")
        st.dataframe(
            sizes_df,
            hide_index=True,
            key="detail_cohort_sizes_table",
            alt="Measured or estimated follicle counts and diameters in millimeters per cohort at each ultrasound scan",
            column_config=size_col_cfg,
        )

        st.markdown("**Scan-to-scan cohort growth**")
        st.dataframe(
            growth_df,
            hide_index=True,
            key="detail_cohort_growth_table",
            alt="Scan-to-scan follicle cohort growth velocities aligned beneath each corresponding scan column",
            column_config=growth_col_cfg,
        )

        if est_scan_logs:
            est_lines = [
                f"- **Scan {item['scan_index']} (Stim day {item['stim_day']} · `n={item['count']}`, "
                f"est. `{item['min_mm']:g}–{item['max_mm']:g} mm`):** {item['source_text']}"
                for item in est_scan_logs
            ]
            st.warning(
                "Columns and cells marked **`[Est.]`** use an **estimated size distribution** synthesized from the "
                "reported follicle count and range/threshold notes because individual follicle diameters were not "
                "itemized in the source post. **Reported ultrasound text:**\n"
                + "\n".join(est_lines),
                title="Estimated size distribution notice",
                icon=":material/info:",
            )
    else:
        st.info(
            "No post-baseline follicle diameter measurements available to compute cohort growth.",
            icon=":material/info:",
        )

if out.get("notes"):
    st.info(f"**Cycle outcome notes:** {out['notes']}", icon=":material/notes:")

log_expander = st.expander(
    "Full day-by-day monitoring & medication log",
    icon=":material/list_alt:",
    on_change="rerun",
    key="detail_raw_log_expander",
)
if log_expander.open:
    with log_expander:
        log_rows = []
        for d in sorted(
            rec.get("daily_monitoring") or [], key=lambda x: x.get("stim_day", 0)
        ):
            h = d.get("hormones") or {}
            us = d.get("ultrasound") or {}
            meds_fmt = ", ".join(
                f"{m.get('drug')} {m.get('dose') or ''}{m.get('unit') or ''} ({m.get('timing') or ''})".strip()
                for m in (d.get("medications") or [])
            )
            sd_val = int(d.get("stim_day") or 0)
            all_mm = sorted(
                [float(x) for x in (us.get("right_follicles_mm") or [])]
                + [float(x) for x in (us.get("left_follicles_mm") or [])]
                + [float(x) for x in (us.get("combined_follicles_mm") or [])],
                reverse=True,
            )
            mfc_val = us.get("measured_follicle_count")
            if sd_val > 0:
                resolved_mm, is_est_log, _ = estimate_scan_size_distribution(
                    us, stim_day=sd_val, day_notes=d.get("notes")
                )
                if resolved_mm:
                    if mfc_val is None:
                        mfc_val = len(resolved_mm)
                    if is_est_log:
                        preview = (
                            ", ".join(f"{x:g}" for x in resolved_mm[:10])
                            if len(resolved_mm) <= 10
                            else f"{', '.join(f'{x:g}' for x in resolved_mm[:6])}, …, {', '.join(f'{x:g}' for x in resolved_mm[-2:])}"
                        )
                        follicles_str = f"[Est. n={len(resolved_mm)}]: {preview}"
                    else:
                        follicles_str = ", ".join(f"{x:g}" for x in resolved_mm)
                else:
                    follicles_str = "—"
            else:
                follicles_str = ", ".join(f"{x:g}" for x in all_mm) if all_mm else "—"
            log_rows.append(
                {
                    "Stim day": sd_val,
                    "Cycle day": d.get("cycle_day"),
                    "Medications": meds_fmt or "—",
                    "E2 (pg/mL)": h.get("e2_pg_ml"),
                    "P4 (ng/mL)": h.get("p4_ng_ml"),
                    "LH (mIU/mL)": h.get("lh_miu_ml"),
                    "Endo (mm)": us.get("endometrium_mm"),
                    "Measured follicles": mfc_val,
                    "Follicles (mm)": follicles_str,
                    "Reported scan text / notes": us.get("small_unmeasured_note") or d.get("notes") or "",
                }
            )
        st.dataframe(
            pd.DataFrame(log_rows),
            hide_index=True,
            alt="Chronological day-by-day medication doses, hormone labs, and follicle measurements",
        )
