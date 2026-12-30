from datetime import UTC, datetime
from fractions import Fraction as F
from unittest.mock import MagicMock, patch

import pytest

from scripts import results_charts as plots
from scripts.results_accounting import DAY, METRICS, BarValues
from scripts.results_accounting_view import MONEY
from scripts.results_balance_chart import ALL_EDGES, COLORS, balance_chart
from scripts.results_gallery_view import daily_charts, daily_venue_signals
from scripts.results_tp_overlay import GLOBAL_TP, tp_layers


def _utc(stamp: int) -> datetime:
    return datetime.fromtimestamp(stamp / 1000, UTC)


START = 1_730_419_200_000
# A 100 USDT portfolio starts at 100 and closes at 105. The two component
# highs add up to 135, but the highest simultaneous portfolio value was 110.
SAMPLE: tuple[BarValues, ...] = (
    ("0", "10", "-6", "5"),
    ("0", "0", "0", "0"),
    ("70", "90", "60", "80"),
    ("60", "90", "35", "60"),
    ("10", "25", "0", "20"),
    ("30", "45", "10", "25"),
    ("0", "3", "0", "0"),
    ("30", "45", "7", "25"),
    ("30", "50", "10", "25"),
)


@pytest.mark.parametrize(("units", "scale"), [("usdt", 1), ("pct", 2)])
def test_simultaneous_balances_and_absolute_equity(units: str, scale: int) -> None:
    bars = [(START, SAMPLE), (START + 2 * DAY, SAMPLE)]
    fig = balance_chart(bars, F(100), F(50), units)
    visible = {t.name: t for t in fig.data if t.showlegend}
    assert list(visible) == list(COLORS)
    assert [t.y[3] for t in visible.values()] == [v * scale for v in (105, 80, 60, 20, 25, 0, 25)]
    assert visible["equity"].x[4] is visible["equity"].y[4] is None
    assert not visible["equity"].connectgaps
    for key, expected in [
        ("equity", (100, 110, 94, 105)),
        ("quote_free", (60, 90, 35, 60)),
        ("base_cost_free", (0, 3, 0, 0)),
    ]:
        points = tuple(v * scale for v in expected)
        assert visible[key].y == (*points, None, *points)
        assert [t.split(" · ")[0] for t in visible[key].text[:4]] == [
            "Начало",
            "Максимум",
            "Минимум",
            "Конец",
        ]


def test_two_years_keep_every_day_extrema_and_shared_cursor() -> None:
    bars = [(START + i * DAY, SAMPLE) for i in range(730)]
    fig = balance_chart(bars, F(100), F(50), "pct")
    assert fig.layout.height == 600
    assert fig.layout.xaxis.range == (_utc(START), _utc(START + 730 * DAY))
    assert fig.layout.hovermode == "x unified"
    assert fig.layout.dragmode == "zoom"
    assert len(fig.data) == len(COLORS)
    for line, (key, color) in zip(fig.data, COLORS.items(), strict=True):
        assert line.type == "scattergl" and line.mode == "lines"
        assert line.showlegend and line.name == key and line.line.color == color
        assert line.line.shape == "linear" and line.line.width == 0.5
        assert line.x == fig.data[0].x
        assert len(line.x) == len(line.y) == len(line.text) == 4 * 730
    dates = [datetime.fromisoformat(t) for t in fig.data[0].x]
    assert dates == sorted(set(dates))
    assert [t.date() for t in dates] == [_utc(START + i // 4 * DAY).date() for i in range(4 * 730)]
    assert fig.data[0].y == (200, 220, 188, 210) * 730


def test_unchecking_points_preserves_utc_slots_and_splits_calendar_gaps() -> None:
    bars = [(START + i * DAY, SAMPLE) for i in (0, 1, 3)]
    (full,) = balance_chart(bars, F(0), F(50), "usdt", metric="equity").data
    (partial,) = balance_chart(
        bars, F(0), F(50), "usdt", metric="equity", edges=frozenset(["open", "low"])
    ).data
    assert partial.type == "scatter" and partial.mode == "lines"
    assert partial.line.simplify is False and partial.line.width == 0.5
    assert partial.x == tuple(full.x[i] for i in (0, 2, 4, 6, 8, 9, 11))
    assert partial.y == (0, -6, 0, -6, None, 0, -6)
    assert partial.x[4] is None
    assert full.y[-4:] == (0, 10, -6, 5)


@pytest.mark.parametrize("metric", ["equity", "quote_free", "base_cost_used"])
def test_rejects_mismatched_simultaneous_balances_before_float_conversion(metric: str) -> None:
    values = list(SAMPLE)
    i = METRICS.index(metric)
    a, b, c, d = values[i]
    values[i] = (str(F(a) + F(1, 10**30)), b, c, d)
    with pytest.raises(ValueError, match="Не сходятся балансы"):
        balance_chart([(START, tuple(values))], F(100), F(50), "usdt")


def test_zero_peak_only_disables_percentage_scale() -> None:
    zero: BarValues = ("0", "0", "0", "0")
    bars = [(START, tuple(zero for _ in METRICS))]
    with pytest.raises(ValueError, match="шкала"):
        balance_chart(bars, F(0), F(0), "pct")
    assert balance_chart(bars, F(0), F(0), "usdt").layout.height == 600


@pytest.mark.parametrize(
    ("metric", "edges", "expected"),
    [
        (None, ALL_EDGES, "symlog"),  # equity > 0 but one of the seven series reaches zero
        ("equity", ALL_EDGES, "symlog"),
        ("quote_free", ALL_EDGES, "log"),
        ("quote_used", ALL_EDGES, "symlog"),  # only the intraday low reaches zero
        ("quote_used", frozenset(["open", "close"]), "log"),
        ("base_cost_free", frozenset(["high"]), "log"),
        ("base_cost_free", frozenset(["close"]), "symlog"),
    ],
)
def test_balance_scale_preserves_values_and_events(
    metric: str | None, edges: frozenset[str], expected: str
) -> None:
    event = dict(minute=datetime.fromtimestamp(START // 1000, UTC), scope="GATE", phase="H")
    signals = tp_layers([event], [START], "total", venue=True, portfolio=True)
    chart = balance_chart(
        [(START, SAMPLE)], F(100), F(50), "pct", metric=metric, edges=edges, signals=signals
    )
    original = chart.to_dict()
    scaled = plots.logarithmic(chart, plots.series_minimum(chart))
    assert chart.to_dict() == original
    assert scaled.layout.meta["scale"] == expected
    assert scaled.data[-1].yaxis == "y2"
    assert scaled.data[-1].x == chart.data[-1].x
    assert scaled.data[-1].y == chart.data[-1].y
    for before, after in zip(chart.data, scaled.data, strict=True):
        assert before.x == after.x
        assert before.text == after.text
        if expected == "log":
            assert before.y == after.y


def test_combined_chart_keeps_all_separate_daily_charts_visible() -> None:
    meta = {"start_ms": START, "end_ms": START + DAY, "capital": "100", "spent_max": "50"}
    bars = [(START, SAMPLE)]
    with patch("scripts.results_gallery_view.st.container") as container:
        assert daily_charts((meta, bars), {"price_order": "ohlc"}, "pct", funded=True)
        section = container.return_value
        checks = section.columns.return_value.__getitem__.return_value.checkbox.call_args_list
        assert [call.args[0] for call in checks] == [
            "Начало",
            "Минимум",
            "Максимум",
            "Конец",
            "Биржевой TP",
            "Глобальный TP",
        ]
        assert all(call.kwargs["value"] for call in checks)
        overview, *charts = [c.args[0] for c in section.plotly_chart.call_args_list]
        assert overview.layout.height == 600
        assert len(charts) == len(METRICS)
        assert {c.layout.title.text for c in charts} == {MONEY[k] for k in METRICS}
        assert charts[0].layout.title.text == "Реализованный PnL"
        assert charts[0].data[0].mode == "lines"


@pytest.mark.parametrize("edge", ["open", "high", "low", "close"])
@pytest.mark.parametrize("metric", [None, "equity"])
def test_one_day_field_only(edge: str, metric: str | None) -> None:
    chart = balance_chart(
        [(START, SAMPLE)], F(100), F(50), "usdt", edges=frozenset([edge]), metric=metric
    )
    (visible,) = [t for t in chart.data if t.name == "equity"]
    expected = {"open": 0, "low": -6, "high": 10, "close": 5}[edge] + (0 if metric else 100)
    assert visible.text[0].endswith(f" · {expected}")
    assert visible.showlegend is (metric is None)
    assert visible.y[0] == expected
    assert "markers" in visible.mode


@pytest.mark.parametrize("show_high", [True, False])
def test_shared_controls_only_global_tp_and_signed_pnl(show_high: bool) -> None:
    meta = {"start_ms": START, "end_ms": START + DAY, "capital": "100", "spent_max": "50"}
    bars = [(START, SAMPLE)]
    minute = datetime.fromtimestamp(START // 1000, UTC)
    events = [dict(minute=minute, scope=name, phase="L") for name in ("GATE", "Портфель")]
    checks = [MagicMock() for _ in range(6)]
    for i, box in enumerate(checks):
        box.checkbox.return_value = (show_high and i == 2) or i == 5
    with patch("scripts.results_gallery_view.st.container") as container:
        section = container.return_value
        section.columns.return_value = checks
        daily_charts((meta, bars), {"price_order": "ohlc"}, "pct", funded=False, events=events)
        assert section.plotly_chart.call_count == (10 if show_high else 0)
        for chart_call in section.plotly_chart.call_args_list:
            chart = chart_call.args[0]
            assert chart.data[-1].line.color == GLOBAL_TP
            assert chart.data[-1].yaxis == "y2"
            assert all("markers" in t.mode for t in chart.data[:-1])
            assert all(t.text[0].startswith("Максимум") for t in chart.data[:-1])


def test_venue_chart_keeps_empty_days_and_excludes_portfolio_tp() -> None:
    event = datetime.fromtimestamp(START // 1000, UTC)
    signals = [{"minute": event, "scope": v} for v in ("Портфель", "GATE", "GATE")]
    with patch("scripts.results_gallery_view.chart") as render:
        daily_venue_signals(signals, [START, START + DAY], ["gate", "xt"])
    assert render.call_args.args[0] == [
        {"ms": START, "gate": 2, "xt": 0},
        {"ms": START + DAY, "gate": 0, "xt": 0},
    ]


def test_zoom_changes_use_each_original_open_even_when_hidden() -> None:
    lo, hi = START + 60000, START + 3 * 60000
    fig = balance_chart(
        [(START, SAMPLE)],
        F(100),
        F(50),
        "pct",
        edges=frozenset(["close"]),
        changes=True,
        bounds=(lo, hi),
    )
    assert [trace.y[0] for trace in fig.data][:4] == [10, 20, 0, 20]
    assert fig.data[0].text[0].endswith("105 USDT")
    assert all(_utc(lo) <= datetime.fromisoformat(t.x[0]) < _utc(hi) for t in fig.data)
