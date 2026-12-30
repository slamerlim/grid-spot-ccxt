from fractions import Fraction as F
from unittest.mock import patch

import pandas as pd  # type: ignore[import-untyped]
import pytest
import streamlit as st

from scripts import asset_minutes as assets
from scripts import market_overview as markets
from scripts import results_charts as plots
from scripts import results_markets as view

from .test_results_minute_view import MID, SOURCE, M, _fixture


def test_market_summary_fees_stop_and_no_executions() -> None:
    empty = assets._position(iter([]), MID, MID + M)
    assert markets._summary(empty, [], [], MID + M) is None
    events = [
        [MID, True, "5", "1", 2, "10"],
        [MID + 1000, False, "7", "1", 1, "-5"],
    ]
    history = assets._position(iter(events), MID, MID + 3 * M, stops=(MID + M,))
    with patch.object(markets, "last_close", return_value=F(3)) as close:
        row = markets._summary(history, [], [MID + M], MID + 3 * M)
    close.assert_called_once_with([], MID + M)
    assert row is not None
    assert row["peak"] == 10 and row["spent"] == 5
    assert row["realized_profit"] == row["realized_pnl"] == F("1.976")
    assert row["total_pnl"] == F("-0.034")
    assert row["buy_count"] == row["sell_count"] == 1


def test_market_table_filter_all_rows_and_stable_selection_across_bases() -> None:
    entry = dict(
        realized_profit="4",
        realized_pnl="2",
        total_pnl="-1",
        spent="3",
        peak="10",
        buy_count=3,
        sell_count=2,
    )
    rows = {f"xt:A{i}/USDT": dict(entry) for i in range(2200)}
    rows["gate:BTC/USDT"] = dict(entry, realized_profit="5", peak="40")
    absolute = view.table(rows, "total", "", "usdt", F(1000), False)
    general = view.table(rows, "total", "", "pct", F(1000), False)
    per_pair = view.table(rows, "total", "", "pct", F(1000), True)
    assert len(general) == 2201 and general.index[0] == "gate:BTC/USDT"
    assert per_pair.index.equals(general.index) and absolute.index.equals(general.index)
    assert absolute.iloc[0]["RP"] == 5 and general.iloc[0]["RP"] == 0.5
    assert per_pair.iloc[0]["RP"] == 12.5 and per_pair.iloc[1]["Общий PnL"] == -10
    assert per_pair.iloc[0]["Пик spent"] == 40
    assert len(view.table(rows, "gate", "btc", "pct", F(1000), True)) == 1
    assert view.table(rows, "xt", "btc", "usdt", F(1000), False).empty
    assert view.table(rows, "gate", "", "pct", F(), False).iloc[0]["spent"] is None


def test_market_choice_follows_name_and_number_cells_and_survives_lost_focus() -> None:
    frame = pd.DataFrame(index=["gate:A/USDT", "gate:B/USDT", "xt:C/USDT"])
    with patch.object(st, "session_state", {}), patch.object(st, "dataframe") as grid:
        selection = grid.return_value.selection
        selection.cells = []
        assert view._pick_market(frame, "all") == "gate:A/USDT"
        assert grid.call_args.kwargs["selection_mode"] == "single-cell"
        assert grid.call_args.kwargs["on_select"] == "rerun"
        selection.cells = [(2, "Биржа · пара")]
        assert view._pick_market(frame, "all") == "xt:C/USDT"
        selection.cells = [(1, "RP")]
        assert view._pick_market(frame, "all") == "gate:B/USDT"
        selection.cells = []
        assert view._pick_market(frame, "all") == "gate:B/USDT"
        assert view._pick_market(frame.iloc[:2], "gate") == "gate:A/USDT"


@pytest.mark.parametrize(("units", "factor"), [("pct", 10), ("usdt", 1)])
def test_market_chart_only_has_rp_realized_pnl_and_spent(units: str, factor: int) -> None:
    data = dict(points=[(MID, 1, 3, -2, 4), (MID + 1, 0, 0, 1, 7)])
    chart = view.financial(data, F(10), units, "пары", 5 * M)
    for figure in (chart, plots.logarithmic(chart, plots.series_minimum(chart))):
        with patch.object(st, "plotly_chart"):
            plots.draw_chart(figure)
        assert [t.name for t in figure.data] == ["RP", "Реализованный PnL", "spent"]
        assert all(t.yaxis in (None, "y") for t in figure.data)
        assert "yaxis2" not in figure.layout
    rp, realized, spent = chart.data
    assert rp.y == (4 * factor, 7 * factor) and realized.y == (-2 * factor, factor)
    assert spent.y == (3 * factor, 0)


def test_minute_zoom_keeps_each_price_phase_and_simultaneous_fills() -> None:
    end = MID + 3 * M
    events = [
        [MID - M, True, "5", "1", 1, "5"],
        [MID + 1000, True, "4", "1", 1, "4"],
        [MID + 1000, False, "7", "1", 1, "-5"],
    ]
    data = assets._position(iter(events), MID, end)
    # No price observation in the middle minute, no fills in the last one.
    data["bars"] = [(MID, (5, 7, 3, 6)), (MID + 2 * M, (6, 7, 4, 5))]
    original = list(data["points"])
    chart = view.financial(data, F(10), "usdt", "пары", M)
    rp, realized, spent = chart.data
    times = [int(t.timestamp() * 1000) - MID for t in spent.x]
    assert times == [
        0,
        1000,
        1000,
        2000,
        3000,
        2 * M,
        2 * M + 1000,
        2 * M + 2000,
        2 * M + 3000,
        3 * M - 1,
    ]
    assert spent.y == (5, 9, 4, 4, 4, 4, 4, 4, 4, 4)
    assert rp.y == realized.y == (0, 0) + (1.976,) * 8
    assert all(t.x == spent.x and t.line.shape == "hv" for t in chart.data)
    assert data["points"] == original


def test_price_candles_keep_ohlc_clipped_bounds_gaps_and_execution_times() -> None:
    start, end = MID + M, MID + 17 * M
    data = dict(
        bars=[(start, (5, 8, 2, 6)), (MID + 5 * M, (7, 9, 4, 5)), (MID + 15 * M, (4, 7, 3, 6))],
        fills=[(start + 2000, "BUY", 4, 3), (MID + 6 * M + 1000, "SELL", 8, 2)],
    )
    chart = view.price_chart(data, "gate:A/USDT", start, end, 5 * M)
    assert chart is not None
    candle, buy, sell = chart.data
    assert candle.type == "candlestick"
    assert candle.open == (5, 7, 4) and candle.close == (6, 5, 6)
    assert candle.high == (8, 9, 7) and candle.low == (2, 4, 3)
    assert list(candle.customdata) == [
        [start, MID + 5 * M],
        [MID + 5 * M, MID + 10 * M],
        [MID + 15 * M, end],
    ]
    assert all("%{" + field in candle.hovertemplate for field in ("open", "high", "low", "close"))
    assert chart.layout.xaxis.rangeslider.visible is False
    assert buy.x[0].timestamp() * 1000 == start + 2000 and buy.y == (4,)
    assert sell.x[0].timestamp() * 1000 == MID + 6 * M + 1000 and sell.y == (8,)
    assert plots.series_minimum(chart) == 2
    log = plots.logarithmic(chart, plots.series_minimum(chart))
    assert log.layout.yaxis.type == "log" and log.data[0].high == candle.high


def test_isolated_flat_minute_has_a_visible_width_without_an_extra_price() -> None:
    data = dict(bars=[(MID, (3, 3, 3, 3))], fills=[])
    chart = view.price_chart(data, "gate:A/USDT", MID, MID + M, M)
    assert chart is not None
    (candle,) = chart.data
    assert candle.open == candle.high == candle.low == candle.close == (3, None)
    assert candle.x[0].timestamp() * 1000 == MID + M // 2
    assert candle.x[1].timestamp() * 1000 > MID + M
    assert plots.series_minimum(chart) == 3
    assert view.price_chart(dict(bars=[], fills=[]), "gate:A/USDT", MID, MID + M, M) is None


def test_market_panel_shows_only_financial_and_price_charts() -> None:
    daily, _ = _fixture()
    market = "gate:A/USDT"
    row = dict(
        realized_profit="3",
        realized_pnl="2",
        total_pnl="1",
        spent="5",
        peak="10",
        buy_count=2,
        sell_count=1,
    )
    with (
        patch.object(view, "st") as ui,
        patch.object(view, "_pick_market", return_value=market),
        patch.object(view, "_window", return_value={}),
        patch.object(view, "zoom_chart") as show,
    ):
        ui.columns.return_value = (ui, ui)
        ui.text_input.return_value = ""
        view.panel({market: row}, SOURCE, "total", daily, "usdt")
        assert [call.args[0] for call in show.call_args_list] == ["asset_financial", "asset_price"]
        assert all(call.kwargs["market"] == market for call in show.call_args_list)
        ui.plotly_chart.assert_not_called()
