#!/usr/bin/env python3
"""Entrypoint for the IVF longitudinal protocol & cycle monitoring Streamlit dashboard.

Run with:
  conda run -n IVF_protocol_database streamlit run app.py
"""

import sys
from pathlib import Path

import streamlit as st

ROOT = Path(__file__).resolve().parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from ivf_db.dashboard_utils import load_cases_from_db, render_sidebar_filters  # noqa: E402

st.set_page_config(
    page_title="IVF protocol database",
    page_icon=":material/biotech:",
    layout="wide",
    initial_sidebar_state="expanded",
)

df, records_by_id = load_cases_from_db()

if df.empty:
    st.warning(
        "No cycles found in `data/ivf_cycles.db`. Run `python3 scripts/ingest_and_report.py` first.",
        icon=":material/warning:",
    )
    st.stop()

st.session_state.setdefault("selected_case_id", str(df.iloc[0]["case_id"]))
st.session_state.setdefault("table_nonce", 0)

filtered_df, active_pills = render_sidebar_filters(df)

st.session_state["_shared_df"] = df
st.session_state["_shared_filtered_df"] = filtered_df
st.session_state["_shared_records"] = records_by_id
st.session_state["_shared_active_pills"] = active_pills

navigation = st.navigation(
    [
        st.Page(
            "app_pages/overview.py",
            title="Cohort overview",
            icon=":material/table_chart:",
            default=True,
        ),
        st.Page(
            "app_pages/cycle_detail.py",
            title="Cycle detail",
            icon=":material/monitoring:",
        ),
        st.Page(
            "app_pages/compare_cycles.py",
            title="Side-by-side compare",
            icon=":material/compare_arrows:",
        ),
    ]
)
navigation.run()
