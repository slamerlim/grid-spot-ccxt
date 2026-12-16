"""Display units shared by the results catalog and its detailed cards."""

import streamlit as st

LABELS = {"pct": "%", "usdt": "USDT"}


def _update_units() -> None:
    st.query_params["units"] = st.session_state["viewer_display_units"]


def choose_units() -> str:
    units = st.query_params.get("units", "pct").lower()
    if units not in LABELS:
        units = "pct"
    if st.session_state.get("viewer_display_units") != units:
        st.session_state["viewer_display_units"] = units
    return st.radio(
        "Единицы",
        list(LABELS),
        key="viewer_display_units",
        format_func=LABELS.__getitem__,
        horizontal=True,
        on_change=_update_units,
    )
