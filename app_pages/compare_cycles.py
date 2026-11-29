"""Side-by-side multi-cycle protocol, ovarian trajectory, and embryology funnel comparison page."""

from typing import Any, Dict, List

import pandas as pd
import streamlit as st

from ivf_db.analytics import summarize_cycle_for_comparison
from ivf_db.dashboard_utils import (
    COHORT_MODE_LABELS,
     build_multi_cycle_comparison_figure,
    format_case_badge,
)

records_by_id: Dict[str, Dict[str, Any]] = st.session_state["_shared_records"]
filtered_df: pd.DataFrame = st.session_state["_shared_filtered_df"]
filtered_ids: List[str] = filtered_df["case_id"].astype(str).tolist()

top1, top2 = st.columns([1.2, 4.8], vertical_alignment="center")
with top1:
    if st.button("Cohort table", icon=":material/arrow_back:", width="stretch"):
        st.switch_page("app_pages/overview.py")
with top2:
    st.title(":material/compare_arrows: Side-by-side multi-cycle comparison")

all_ids = list(records_by_id.keys())
default_ids = st.session_state.get("compare_case_ids") or (
    filtered_ids[:3] if len(filtered_ids) >= 2 else all_ids[:2]
)
default_ids = [c for c in default_ids if c in records_by_id][:4]
if len(default_ids) < 2 and len(all_ids) >= 2:
    default_ids = all_ids[:2]

with st.container(border=True):
    c_sel1, c_sel2 = st.columns([3.4, 1.6], vertical_alignment="bottom")
    with c_sel1:
        selected_ids = st.multiselect(
            "Cycles to compare (select 2–4)",
            options=all_ids,
            default=default_ids,
            max_selections=4,
            format_func=format_case_badge,
            key="compare_multiselect",
        )
        st.session_state["compare_case_ids"] = selected_ids
    with c_sel2:
        comp_cohort_mode = st.selectbox(
            "Lead trajectory definition",
            options=["tertile", "fixed_rank"],
            format_func=lambda m: COHORT_MODE_LABELS[m],
            index=0,
            key="compare_cohort_mode",
        )

    if len(selected_ids) < 1:
        st.warning(
            "Select at least 2 cycles above to compare trajectories and outcomes side-by-side.",
            icon=":material/warning:",
        )
        st.stop()

    comp_fig = build_multi_cycle_comparison_figure(
        selected_ids, records_by_id, cohort_mode=comp_cohort_mode
    )
    st.plotly_chart(
        comp_fig,
        key="compare_trajectory_chart",
        alt="Multi-cycle comparison of lead follicle growth, estradiol, and daily gonadotropin dose",
    )

with st.container(border=True):
    st.subheader(":material/table_view: Protocol, ovarian dynamics & embryology funnel")
    summaries = {
        cid: summarize_cycle_for_comparison(records_by_id[cid]) for cid in selected_ids
    }
    metric_names = list(next(iter(summaries.values())).keys())
    comp_rows: List[Dict[str, str]] = []
    for metric in metric_names:
        row: Dict[str, str] = {"Parameter": metric}
        for cid in selected_ids:
            row[format_case_badge(cid)] = summaries[cid].get(metric, "—")
        comp_rows.append(row)

    comp_df = pd.DataFrame(comp_rows)
    st.dataframe(
        comp_df,
        hide_index=True,
        height=660,
        alt="Transposed side-by-side comparison of baseline reserve, stimulation protocol, follicle velocity, euploids, and live births",
        column_config={
            "Parameter": st.column_config.TextColumn(
                "Parameter", width="medium", pinned=True
            ),
        },
    )

with st.container(horizontal=True):
    for cid in selected_ids:
        if st.button(
            f"Open {format_case_badge(cid)}",
            icon=":material/monitoring:",
            key=f"jmp_{cid}",
        ):
            st.session_state["selected_case_id"] = cid
            st.session_state["detail_case_picker"] = cid
            st.switch_page("app_pages/cycle_detail.py")
