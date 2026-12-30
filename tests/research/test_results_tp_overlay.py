from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from unittest.mock import patch

import pytest

from scripts import results_charts as plots
from scripts.results_accounting import DAY
from scripts.results_tp_overlay import GLOBAL_TP, VENUE_TP, tp_layers

START = 1_730_419_200_000
FIRST = datetime.fromtimestamp(START // 1000, UTC)


def event(minute: int, scope: str, phase: str = "O") -> dict[str, Any]:
    t = FIRST + timedelta(minutes=minute)
    return dict(minute=t, scope=scope, phase=phase)


@pytest.mark.parametrize(
    ("venue", "portfolio", "colors"),
    [
        (False, False, []),
        (True, False, [VENUE_TP]),
        (False, True, [GLOBAL_TP]),
        (True, True, [VENUE_TP, GLOBAL_TP]),
    ],
)
def test_scope_and_independent_controls(venue: bool, portfolio: bool, colors: list[str]) -> None:
    events = [
        event(-1, "GATE"),
        event(0, "GATE", "H"),
        event(1, "OKX"),
        event(1439, "Портфель", "C"),
        event(1440, "Портфель"),
        event(2880, "OKX"),
    ]
    with patch("scripts.results_tp_overlay._tp_detail") as detail:
        layers = tp_layers(
            events, [START, START + 2 * DAY], "gate", venue=venue, portfolio=portfolio
        )
    assert [layer.line.color for layer in layers] == colors
    names = {VENUE_TP: "Биржевой TP", GLOBAL_TP: "Глобальный TP"}
    assert [layer.name for layer in layers if layer.showlegend] == [names[c] for c in colors]
    if not colors:
        detail.assert_not_called()
        return
    data = detail.call_args.kwargs["data"]
    assert ("venue" in data) == venue and ("global" in data) == portfolio
    for layer in layers:
        assert layer.yaxis == "y2" and layer.x == (FIRST.replace(hour=12),) * 2
        assert layer.line.shape == "vh" and not layer.line.simplify
        assert layer.y[0] < 0 < 1 < layer.y[1]
        assert 0 < layer.opacity < 1
        expected = "00:00" if layer.line.color == VENUE_TP else "23:59"
        assert data[layer.meta["tp"]] == [("2024-11-01", [expected])]


def test_coincident_signals_keep_independent_markers_and_original_event_list() -> None:
    events = [
        event(270, "GATE", "H"),
        event(270, "GATE", "C"),
        event(270, "OKX", "L"),
        event(270, "Портфель", "O"),
    ]
    events[-1]["minute"] = events[-1]["minute"].astimezone(timezone(timedelta(hours=9)))
    with patch("scripts.results_tp_overlay._tp_detail") as detail:
        layers = tp_layers(events, [START], "total", venue=True, portfolio=True)
    assert [e["phase"] for e in events] == ["H", "C", "L", "O"]
    assert len(layers) == 2 and layers[0].x == layers[1].x
    assert detail.call_args.kwargs["data"] == {
        "venue": [("2024-11-01", ["04:30"])],
        "global": [("2024-11-01", ["04:30"])],
    }


def test_global_legend_has_space_below_the_metric_title() -> None:
    fig = plots.figure(height=315, title="RP")
    fig.add_scatter(x=[FIRST], y=[3], showlegend=False)
    fig.add_traces(tp_layers([event(0, "Портфель")], [START], "total", venue=False, portfolio=True))
    with patch("streamlit.plotly_chart"):
        plots.draw_chart(fig)
    assert fig.data[-1].showlegend
    assert fig.layout.title.yanchor == "top"
    assert fig.layout.margin.t >= 70


def test_dense_chart_shares_one_minute_list_between_charts() -> None:
    dates = [START + i * DAY for i in range(40)]
    events = [event(i * 1440 + m, "GATE") for i in range(40) for m in range(589)]
    with patch("scripts.results_tp_overlay._tp_detail") as detail:
        (overlay,) = tp_layers(events, dates, "total", venue=True, portfolio=True)
    detail.assert_called_once()
    rows = detail.call_args.kwargs["data"]["venue"]
    assert len(rows) == len(dates) and len(overlay.x) == len(dates) + 1
    assert all(len(minutes) == 589 for _, minutes in rows)
    fig = plots.figure()
    fig.add_trace(overlay)
    fig.add_scatter(x=[FIRST], y=[3], mode="markers")
    assert plots.series_minimum(fig) == 3
    with patch("streamlit.plotly_chart") as draw:
        plots.draw_chart(fig)
    assert draw.call_args.args[0].layout.yaxis2.fixedrange
    assert fig.layout.yaxis2.range == (0, 1)
    assert draw.call_args.kwargs["config"]["doubleClick"] == "reset"


def test_missing_events_or_excluded_calendar_does_not_fabricate_signals() -> None:
    assert not tp_layers([], [START], "total", venue=True, portfolio=True)
    assert not tp_layers([event(0, "GATE")], [], "total", venue=True, portfolio=True)
    assert not tp_layers([event(0, "GATE")], [START], "okx", venue=True, portfolio=True)
