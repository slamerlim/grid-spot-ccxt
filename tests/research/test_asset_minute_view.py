from __future__ import annotations

import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from fractions import Fraction as F
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import pytest_socket
import streamlit as st
from streamlit.testing.v1 import AppTest

from scripts import results_gallery_view as view
from scripts.results_asset_charts import asset_charts

from .test_results_minute_view import MID, SOURCE, M, _fixture

FIRST = datetime.fromtimestamp(MID // 1000, UTC)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_zoom_between_fills_respects_unchanged_position() -> None:
    source = Path(view.__file__).with_name("results_chart_scale.js").read_text()
    checks = """
import assert from "node:assert/strict";
const plot = {
  _fullLayout: {xaxis: {range:[4,6], r2l:Number}, yaxis: {type:"linear"}},
  _fullData: [{visible:true, yaxis:"y", type:"scatter", mode:"lines",
               line:{shape:"hv"}, y:[100,0]}],
  calcdata: [[{x:0}, {x:10}]],
};
assert.deepEqual(visibleRange(plot), [95,105]);
"""
    subprocess.run(["node", "--input-type=module"], input=source + checks, text=True, check=True)


@pytest.mark.parametrize(("order", "prices"), [("ohlc", (5, 8, 2, 6)), ("olhc", (5, 2, 8, 6))])
@pytest.mark.parametrize(("units", "factor"), [("usdt", 1), ("pct", 2)])
def test_price_respects_order_gaps_and_fills_and_only_scales_money(
    order: str,
    prices: tuple[int, ...],
    units: str,
    factor: int,
) -> None:
    end = MID + 3 * M
    buy = MID + 1000 * order.index("l")
    sell = MID + 2 * M + 1000 * order.index("h")
    data = dict(
        bars=[(MID, (5, 8, 2, 6)), (MID + 2 * M, (6, 9, 5, 8))],
        fills=[(buy, "BUY", F(5, 2), F(4)), (sell, "SELL", F(6), F(5))],
        points=[
            (MID, F(1), F(8), F(-3), F(12)),
            (buy, F(5), F(18), F(-3), F(12)),
            (sell, F(0), F(0), F(8), F(23)),
            (end - 1, F(0), F(0), F(8), F(23)),
        ],
    )
    with patch.object(st, "plotly_chart") as draw:
        asset_charts(data, "gate:A/USDT", order, MID, end, "gate", F(50), units)
    price, qty, spent, pnl = [call.args[0] for call in draw.call_args_list]
    line, first, last = price.data
    assert line.type == "scattergl" and not line.connectgaps
    assert line.y[:4] == prices and line.y[4] is None and line.x[4] is None
    assert first.name == "BUY" and first.x == (FIRST + timedelta(seconds=order.index("l")),)
    assert first.y == (2.5,) and first.customdata[0] == ["2.5", "4"]
    assert last.name == "SELL" and last.y == (6,)
    assert qty.data[0].y == (1, 5, 0, 0) and qty.layout.yaxis.title.text == "A"
    assert spent.data[0].y == (8 * factor, 18 * factor, 0, 0)
    assert pnl.data[0].y == (-3 * factor, -3 * factor, 8 * factor, 8 * factor)
    assert pnl.data[1].y == (12 * factor, 12 * factor, 23 * factor, 23 * factor)
    for chart in (qty, spent, pnl):
        assert chart.layout.xaxis.range == (FIRST, FIRST + timedelta(minutes=3))
        assert all(trace.line.shape == "hv" and not trace.line.simplify for trace in chart.data)
    if units == "pct":
        assert "spent GATE" in spent.layout.yaxis.title.text


def test_no_quotes_or_deals_never_invent_a_price_or_rebase_the_open_quantity() -> None:
    state = F(1, 4), F(4), F(-1), F(5)
    data = dict(bars=[], fills=[], points=[(MID, *state), (MID + M - 1, *state)])
    with patch.object(st, "plotly_chart") as draw, patch.object(st, "caption") as note:
        asset_charts(data, "xt:A/USDT", "ohlc", MID, MID + M, "total", F(0), "pct")
        assert draw.call_count == 1
        assert draw.call_args.args[0].data[0].y == (0.25, 0.25)
        assert any("нет сделок" in c.args[0] for c in note.call_args_list)
        assert any("нет свечей" in c.args[0] for c in note.call_args_list)
        assert any("USDT" in c.args[0] for c in note.call_args_list)


def test_ticker_reuse_disclosure_only_for_affected_pairs() -> None:
    data = dict(bars=[], fills=[], points=[], identity_warning=False)
    with patch.object(st, "warning") as warn:
        asset_charts(data, "xt:A/USDT", "ohlc", MID, MID + M, "total", F(10), "usdt")
        warn.assert_not_called()
        asset_charts(
            dict(data, identity_warning=True),
            "xt:A/USDT",
            "ohlc",
            MID,
            MID + M,
            "total",
            F(10),
            "usdt",
        )
        assert "не переоценивается" in warn.call_args.args[0]


def test_selected_market_only_and_same_utc_window(monkeypatch: pytest.MonkeyPatch) -> None:
    # AppTest replaces __main__ with its temporary Streamlit script. Restore
    # the runner at teardown so later spawned validators import the right entry.
    monkeypatch.setitem(sys.modules, "__main__", sys.modules["__main__"])
    pytest_socket.enable_socket()
    pytest_socket.disable_socket(allow_unix_socket=True)
    daily, data = _fixture()

    def history(source: view.MinuteSource, name: str, lo: int, hi: int, step: int) -> view.Row:
        state = F(1), F(4), F(-2), F(12)
        return dict(bars=[(lo, (4, 6, 2, 3))], fills=[], points=[(lo, *state), (hi - 1, *state)])

    provider = SimpleNamespace(
        history_window=Mock(side_effect=history),
        markets=Mock(return_value=("xt:A/USDT", "gate:B/USDT")),
    )
    monkeypatch.setitem(sys.modules, "scripts.asset_minutes", provider)
    view._asset_window.clear()
    data.update(prefix_profit=F(), previous_close=None)
    app = AppTest.from_string(
        "import streamlit as st\n"
        "from scripts.results_gallery_view import minute_panel\n"
        "minute_panel(st.session_state.source, st.session_state.daily, {'price_order': 'olhc'}, "
        "st.session_state.units, True, [], 'xt', ['xt','gate'])"
    )
    app.session_state["daily"] = daily
    app.session_state["source"] = SOURCE
    app.session_state["units"] = "usdt"
    with patch("scripts.results_minute_charts._detail", return_value=data):
        app.run(timeout=15)
        assert not app.exception and not app.error
        assert app.radio(key="balance_display").value == "Абсолютные балансы"
        assert app.selectbox[0].options == ["XT · A/USDT"]
        assert app.selectbox[0].value is None
        provider.history_window.assert_not_called()
        original = len(app.get("plotly_chart"))
        app.selectbox[0].set_value("xt:A/USDT").run(timeout=15)
        assert not app.exception and not app.error
        provider.history_window.assert_called_once_with(
            SOURCE, "xt:A/USDT", MID - M, MID + 2 * M, M
        )
        assert len(app.get("plotly_chart")) == original + 4
        app.session_state["units"] = "pct"
        app.run(timeout=15)
        assert provider.history_window.call_count == 1
        assert all(r.key != "minute_length" for r in app.radio)
        assert not app.date_input
        assert app.radio(key="balance_display").value == "Абсолютные балансы"
        app.radio(key="balance_display").set_value("Изменение с начала окна").run(timeout=15)
        assert not app.exception and not app.error
        assert app.radio(key="balance_display").value == "Изменение с начала окна"
        assert len(app.get("plotly_chart")) == original + 4
        provider.history_window.assert_called_once_with(
            SOURCE, "xt:A/USDT", MID - M, MID + 2 * M, M
        )
