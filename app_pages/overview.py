"""Cohort overview page: filterable longitudinal cycle table and KPI summary."""

import pandas as pd
import streamlit as st

df: pd.DataFrame = st.session_state["_shared_df"]
filtered_df: pd.DataFrame = st.session_state["_shared_filtered_df"]
active_pills: list[str] = st.session_state["_shared_active_pills"]
total_count = len(df)

st.title(":material/biotech: IVF protocol & cycle monitoring database")
st.caption(
    "Filter reference cycles by baseline reserve, protocol dosing, trigger, and outcomes in the sidebar. "
    "Click any row to open its synchronized follicle, hormone, and medication timeline."
)

if active_pills:
    pills_md = " · ".join(f"`{p}`" for p in active_pills)
    st.info(
        f"**Active filters ({len(filtered_df)}/{total_count} cycles shown):** {pills_md}",
        icon=":material/filter_alt:",
    )

with st.container(horizontal=True):
    st.metric("Matched cycles", f"{len(filtered_df)} / {total_count}", border=True)

    med_days = filtered_df["Stim days"].dropna().median()
    st.metric(
        "Median stim days",
        f"{med_days:.1f} d" if pd.notna(med_days) else "—",
        border=True,
    )

    med_e2 = filtered_df["Peak E2"].dropna().median()
    st.metric(
        "Median peak E2",
        f"{med_e2:,.0f} pg/mL" if pd.notna(med_e2) else "—",
        border=True,
    )

    med_mrate = filtered_df["Maturity %"].dropna().median()
    st.metric(
        "Median maturity (MII)",
        f"{med_mrate:.1f}%" if pd.notna(med_mrate) else "—",
        border=True,
    )

    eup_reported = int(filtered_df["Euploids"].notna().sum())
    lb_reported = int(filtered_df["Live births"].notna().sum())
    st.metric(
        "Cycles w/ euploid · birth data",
        f"{eup_reported} · {lb_reported}",
        border=True,
    )

all_display_cols = [
    "Case",
    "Age",
    "AMH",
    "AFC",
    "Priming",
    "Start IU",
    "Dosing type",
    "Stim days",
    "Trigger",
    "Peak E2",
    "ER → MII (%)",
    "Maturity %",
    "Blasts",
    "Euploids",
    "Scans",
    "Live births",
    "Reason for IVF",
    "Platform",
    "Post link",
]
compact_display_cols = [
    "Case",
    "Age",
    "AMH",
    "AFC",
    "Priming",
    "Start IU",
    "Dosing type",
    "Stim days",
    "Trigger",
    "Peak E2",
    "ER → MII (%)",
    "Maturity %",
    "Blasts",
    "Euploids",
    "Live births",
    "Post link",
]

with st.container(border=True):
    tb1, tb2, tb3 = st.columns([2.6, 1.5, 1.1], vertical_alignment="center")
    with tb1:
        table_mode = (
            st.segmented_control(
                "Row selection mode",
                options=["inspect", "compare"],
                default="inspect",
                format_func=lambda m: (
                    ":material/ads_click: Click row → cycle detail"
                    if m == "inspect"
                    else ":material/compare_arrows: Select 2–4 rows → compare"
                ),
                label_visibility="collapsed",
                key="overview_selection_mode",
            )
            or "inspect"
        )
    with tb2:
        compact_cols = st.toggle(
            "Compact column view",
            value=False,
            key="overview_compact_cols",
            help="Hide scans, platform, and full indication text on narrower screens.",
        )
    with tb3:
        csv_bytes = filtered_df[all_display_cols].to_csv(index=False).encode("utf-8")
        st.download_button(
            "Export CSV",
            data=csv_bytes,
            file_name="ivf_filtered_cohort.csv",
            mime="text/csv",
            icon=":material/download:",
            width="stretch",
        )

    display_cols = compact_display_cols if compact_cols else all_display_cols
    sel_mode = "single-row" if table_mode == "inspect" else "multi-row"
    nonce = st.session_state.get("table_nonce", 0)

    event = st.dataframe(
        filtered_df[display_cols],
        hide_index=True,
        on_select="rerun",
        selection_mode=sel_mode,
        key=f"cohort_table_{table_mode}_{nonce}",
        alt="Longitudinal IVF stimulation cycles showing baseline ovarian reserve, medication dosing, trigger, maturity rate, euploids, and live births",
        column_config={
            "Case": st.column_config.TextColumn(
                "Case ID",
                width="medium",
                pinned=True,
                help="Pinned cycle identifier.",
            ),
            "Age": st.column_config.NumberColumn("Age", format="%.0f", width="small"),
            "AMH": st.column_config.NumberColumn(
                "AMH", format="%.2f", help="Baseline AMH (ng/mL)"
            ),
            "AFC": st.column_config.NumberColumn(
                "AFC", format="%.0f", help="Baseline antral follicle count"
            ),
            "Priming": st.column_config.TextColumn("Priming", width="small"),
            "Start IU": st.column_config.NumberColumn(
                "Start IU",
                format="%.0f",
                help="Starting daily gonadotropin dose (rFSH + hMG IU)",
            ),
            "Dosing type": st.column_config.TextColumn(
                "Dosing type",
                help="Trajectory across stimulation: Steady, Step-up ↗, Step-down ↘, or Mixed ↕",
            ),
            "Stim days": st.column_config.NumberColumn("Stim days", format="%.0f"),
            "Trigger": st.column_config.TextColumn("Trigger", width="small"),
            "Peak E2": st.column_config.NumberColumn(
                "Peak E2", format="%.0f", help="Peak serum estradiol (pg/mL)"
            ),
            "ER → MII (%)": st.column_config.TextColumn(
                "ER → MII (%)",
                width="medium",
                help="Eggs retrieved → mature MII oocytes (maturity %)",
            ),
            "Maturity %": st.column_config.ProgressColumn(
                "MII bar",
                format="%.0f%%",
                min_value=0,
                max_value=100,
                width="small",
                help="Visual maturity rate bar (MII / eggs retrieved)",
            ),
            "Blasts": st.column_config.NumberColumn("Blasts", format="%.0f"),
            "Euploids": st.column_config.NumberColumn("Euploids", format="%.0f"),
            "Scans": st.column_config.NumberColumn(
                "Scans", format="%.0f", help="Post-baseline follicle ultrasound scans"
            ),
            "Live births": st.column_config.NumberColumn("Live births", format="%.0f"),
            "Reason for IVF": st.column_config.TextColumn(
                "Reason for IVF",
                width="medium",
                help="Hover any cell to read the full clinical indication.",
            ),
            "Platform": st.column_config.TextColumn("Platform", width="small"),
            "Post link": st.column_config.LinkColumn(
                "Post link", display_text="Open post ↗"
            ),
        },
    )

    selected_rows = (event.selection or {}).get("rows") or []
    if table_mode == "inspect":
        if selected_rows:
            chosen_idx = selected_rows[0]
            if 0 <= chosen_idx < len(filtered_df):
                chosen_case_id = str(filtered_df.iloc[chosen_idx]["case_id"])
                st.session_state["selected_case_id"] = chosen_case_id
                st.session_state["detail_case_picker"] = chosen_case_id
                st.session_state["table_nonce"] = nonce + 1
                st.switch_page("app_pages/cycle_detail.py")
    else:
        chosen_ids = [
            str(filtered_df.iloc[i]["case_id"])
            for i in selected_rows
            if 0 <= i < len(filtered_df)
        ]
        c_bar1, c_bar2 = st.columns([3.0, 1.4], vertical_alignment="center")
        with c_bar1:
            st.caption(
                f"Selected **{len(chosen_ids)}** cycle(s): "
                + (
                    ", ".join(f"`{c}`" for c in chosen_ids)
                    if chosen_ids
                    else "check 2–4 rows on the left of the table to compare."
                )
            )
        with c_bar2:
            if st.button(
                f"Compare selected ({len(chosen_ids)})",
                icon=":material/compare_arrows:",
                type="primary",
                disabled=(len(chosen_ids) < 2),
                width="stretch",
            ):
                st.session_state["compare_case_ids"] = chosen_ids[:4]
                st.session_state["table_nonce"] = nonce + 1
                st.switch_page("app_pages/compare_cycles.py")
