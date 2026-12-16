from __future__ import annotations

from typing import Any
from unittest.mock import patch

import streamlit as st

from scripts import results_gallery_view as view


def test_seven_balance_charts_use_saved_values_and_monthly_free_peak() -> None:
    rows: list[dict[str, Any]] = [
        {
            "ms": 1,
            "spent": 10,
            "peak_spent": 15,
            "quote_total": 90,
            "quote_used": None,
            "quote_free": None,
            "base_cost_total": 12,
            "base_cost_used": 12,
            "base_cost_free": 0,
            "base_cost_free_max": 3,
        },
        {
            "ms": 2,
            "spent": 0,
            "peak_spent": 15,
            "quote_total": 105,
            "quote_used": 0,
            "quote_free": 105,
            "base_cost_total": 0,
            "base_cost_used": 0,
            "base_cost_free": 0,
            "base_cost_free_max": 2,
        },
    ]
    with patch.object(view, "chart") as chart, patch.object(st, "caption") as caption:
        view.balance_charts(rows, {}, 15)
    keys = [tuple(c.args[1]) for c in chart.call_args_list]
    assert keys == [
        ("spent", "peak_spent"),
        ("quote_total",),
        ("quote_free",),
        ("quote_used",),
        ("base_cost_total",),
        ("base_cost_used",),
        ("base_cost_free_max",),
    ]
    assert chart.call_args_list[-1].kwargs["bars_only"] is True
    assert caption.call_count == 2


def test_month_end_free_is_not_substituted_for_missing_maximum() -> None:
    with patch.object(view, "chart") as chart, patch.object(st, "caption") as caption:
        view.balance_charts(
            [{"ms": 1, "base_cost_free": 0, "base_cost_total": 25}],
            {"balance_axis": "% от начальной Equity"},
            None,
        )
    assert chart.call_count == 1
    assert chart.call_args.args[3] == "% от начальной Equity"
    assert "base_cost_free" in caption.call_args.args[0]


def test_daily_supplement_uses_monthly_last_sell_reserve_and_highest_free_base() -> None:
    from fractions import Fraction

    from scripts.results_accounting import DAY, METRICS

    def day(t: int, reserve: int, free: int) -> tuple[int, tuple[Any, ...]]:
        values = [(0, 0, 0, 0)] * len(METRICS)
        values[METRICS.index("base_cost_free")] = (0, free, 0, 0)
        values[METRICS.index("base_cost_used")] = (0, reserve + 5, 0, reserve)
        values[METRICS.index("quote_total")] = (30, 30, 30, 30)
        values[METRICS.index("quote_used")] = (0, 20, 0, 2 * reserve)
        values[METRICS.index("quote_free")] = (0, 30, 0, 30 - 2 * reserve)
        return t * DAY, tuple(values)

    bars = [day(29, 4, 7), day(30, 6, 1), day(31, 8, 2)]
    for units, scale in [("pct", 2), ("usdt", 1)]:
        monthly: list[dict[str, Any]] = [
            dict(ms=29 * DAY, base_cost_used=None),
            dict(ms=31 * DAY, base_cost_used=0),
            dict(ms=59 * DAY),
        ]
        view.complete_monthly_balances(monthly, bars, units, Fraction(50))
        assert monthly[0]["quote_used"] == 12 * scale
        assert monthly[0]["quote_total"] == 30 * scale
        assert monthly[0]["quote_free"] == 18 * scale
        assert monthly[0]["base_cost_used"] == 6 * scale
        assert monthly[0]["base_cost_free_max"] == 7 * scale
        assert monthly[1]["base_cost_used"] == 0
        assert monthly[1]["base_cost_free_max"] == 2 * scale
        assert monthly[2] == {"ms": 59 * DAY}


def test_daily_tp_uses_utc_and_never_splits_global_among_venues() -> None:
    signal = {
        "months": [0],
        "global_tp": [1],
        "venues": {"gate": [1], "okx": [1]},
        "starts_utc": {"total": [86400000], "gate": [86340000], "okx": [86340000]},
    }
    events = view.tp_events(signal, {}, "olhc")
    assert view.daily_tp_points(events, [0, 86400000], "total") == [
        {"ms": 0, "venue_tp": 2, "global_tp": 0},
        {"ms": 86400000, "venue_tp": 0, "global_tp": 1},
    ]
    assert view.daily_tp_points(events, [0], "gate") == [{"ms": 0, "venue_tp": 1, "global_tp": 0}]


def test_verified_day_close_precedes_next_month_ranking() -> None:
    from fractions import Fraction

    from scripts.results_accounting import METRICS

    bars = [(0, 0, 0, 0)] * len(METRICS)
    bars[METRICS.index("quote_used")] = (5, 7, 3, 4)
    bars[METRICS.index("quote_free")] = (15, 17, 13, 16)
    bars[METRICS.index("quote_total")] = (20, 20, 20, 20)
    points = [dict(ms=0, quote_used=8, quote_free=11, quote_total=19)]
    view.complete_monthly_balances(points, [(0, tuple(bars))], "usdt", Fraction(1))
    assert (points[0]["quote_used"], points[0]["quote_free"]) == (4, 16)
    assert points[0]["quote_total"] == points[0]["quote_used"] + points[0]["quote_free"]
