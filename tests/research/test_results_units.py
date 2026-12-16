from typing import Any
from unittest.mock import patch

import pytest_socket
import streamlit as st
from streamlit.testing.v1 import AppTest

from scripts import results_gallery_view as view


def test_selector_updates_only_units_and_reads_deep_links() -> None:
    pytest_socket.enable_socket()
    pytest_socket.disable_socket(allow_unix_socket=True)
    app = AppTest.from_string(
        "from scripts.results_viewer_units import choose_units\n"
        "import streamlit as st\n"
        "st.text(choose_units())"
    )
    app.query_params["record"] = "example"
    app.query_params["units"] = "usdt"
    app.run()
    assert not app.exception and app.radio[0].value == "usdt"
    app.radio[0].set_value("pct").run()
    assert app.text[0].value == "pct" and app.query_params == {
        "record": "example",
        "units": "pct",
    }
    app.radio[0].set_value("usdt").run()
    assert app.text[0].value == "usdt" and app.query_params["units"] == "usdt"


def test_usdt_curves_present_absolute_values_and_zero_without_a_spent_denominator() -> None:
    rows: list[dict[str, Any]] = [{"ms": 1, "spent": 0, "quote_total": 2, "base_cost_free_max": 0}]
    with patch.object(view, "chart") as chart, patch.object(st, "caption") as caption:
        view.balance_charts(rows, {"balance_axis": "% от начальной Equity"}, 0, units="usdt")
    assert chart.call_count == 3 and all(c.args[3] == "USDT" for c in chart.call_args_list)
    assert all(
        "0%" not in c.args[0] and "Пик spent" not in c.args[0] for c in caption.call_args_list
    )
    assert view.number("73/100", "usdt").endswith(" USDT")
    assert view.number(None, "usdt") == "—"
