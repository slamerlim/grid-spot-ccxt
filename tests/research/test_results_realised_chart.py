from datetime import UTC, datetime, timedelta
from fractions import Fraction as F
from unittest.mock import patch

import pytest
import streamlit as st

from scripts import results_charts as plots
from scripts.results_accounting import DAY
from scripts.results_realised_chart import profit_charts
from scripts.results_tp_overlay import tp_layers

START = 1_730_419_200_000
FIRST = datetime.fromtimestamp(START // 1000, UTC)


@pytest.mark.parametrize("money", [False, True])
def test_profit_by_utc_day_keeps_zero_gains_and_both_tp_layers(money: bool) -> None:
    days = [START + i * DAY for i in range(3)]
    events = [
        {"minute": FIRST, "scope": "GATE"},
        {"minute": FIRST + timedelta(days=2), "scope": "Портфель"},
    ]
    with patch("scripts.results_tp_overlay._tp_detail"):
        signals = tp_layers(events, days, "total", venue=True, portfolio=True)
    with patch.object(st, "plotly_chart") as draw:
        profit_charts(days, [F(1, 3), F(0), F(2, 3)], F(10, 3), money, "gains", signals)
    line_call, bar_call = draw.call_args_list
    assert line_call.kwargs["key"] == "plot_gains_cumulative"
    assert bar_call.kwargs["key"] == "plot_gains_daily"
    line, bars = line_call.args[0], bar_call.args[0]
    assert line.layout.title.text == "Накопленная прибыль (RP)"
    assert bars.layout.title.text == "Прибыль за день (RP)"
    for fig in (line, bars):
        assert fig.layout.yaxis.title.text == ("USDT" if money else "% от пика spent за период")
        assert fig.layout.xaxis.range == (FIRST, FIRST + timedelta(days=3))
        assert [t.meta["tp"] for t in fig.data if t.yaxis == "y2"] == ["venue", "global"]
        assert fig.layout.yaxis2.fixedrange and fig.layout.dragmode == "zoom"
    curve, daily = line.data[0], bars.data[0]
    assert curve.line.width == 0.5 and not curve.line.simplify
    assert curve.x[0] == FIRST
    assert curve.x[-1] == FIRST + timedelta(days=3, milliseconds=-1)
    assert curve.y == ((0, 1 / 3, 1 / 3, 1) if money else (0, 10, 10, 30))
    assert daily.type == "bar" and daily.width == DAY
    assert daily.x[0] == FIRST.replace(hour=12)
    assert daily.y == ((1 / 3, 0, 2 / 3) if money else (10, 0, 20))
    logged = plots.logarithmic(bars, plots.series_minimum(bars))
    assert logged.data[0].customdata == daily.customdata and logged.data[0].y[1] == 0


def test_gaps_leave_a_break_and_zero_peak_never_creates_a_percentage() -> None:
    days = [START, START + 2 * DAY]
    with patch.object(st, "plotly_chart") as draw, patch.object(st, "caption") as note:
        profit_charts(days, [F(0), F(0)], F(0), False, "gains")
        draw.assert_not_called()
        assert "USDT" in note.call_args.args[0]
        profit_charts(days, [F(0), F(0)], F(0), True, "gains")
    line, bars = (call.args[0] for call in draw.call_args_list)
    assert line.data[0].y == (0, 0, None, 0)
    assert bars.data[0].y == (0, 0)


def test_rejects_signed_losses_or_misaligned_daily_data() -> None:
    with pytest.raises(ValueError, match="прибыли"):
        profit_charts([START], [F(-1)], F(10), True, "gains")
    with pytest.raises(ValueError, match="прибыли"):
        profit_charts([START], [], F(10), True, "gains")
    with pytest.raises(ValueError, match="календарь"):
        profit_charts([START, START], [F(1), F(0)], F(10), True, "gains")
