from __future__ import annotations

from fractions import Fraction
from typing import Any

import pytest

from scripts import results_accounting_view as view


@pytest.mark.parametrize("interval,label", [(3_600_000, "час"), (86_400_000, "день")])
@pytest.mark.parametrize("units,expected", [("pct", 75), ("usdt", 15)])
def test_free_balance_sends_only_verified_interval_maximum(
    interval: int, label: str, units: str, expected: int
) -> None:
    # All endpoints and the minimum differ from the high, including a nonzero close.
    bars = [(0, 6, 15, 2, 7), (2 * interval, 0, 0, 0, 0)]
    chart = view.period_chart(
        bars, "base_cost_free", Fraction(20), units, 60_000, 3 * interval, interval
    )
    (bar,) = chart.data
    assert bar.type == "bar"
    assert chart.layout.title.text == f"base_cost_free · максимум за {label}"
    assert bar.name == "Максимум"
    assert bar.y == (expected, 0)
    assert bar.width == (interval - 60_000, interval)
    assert bar.customdata[0].startswith("1970-01-01 00:01")
    assert bar.customdata[0].endswith(f"▲ {expected}")
    assert bar.customdata[1].endswith("▼ 0")


def test_monthly_free_peak_and_all_four_values_of_other_monthly_series() -> None:
    day = 86_400_000
    # January closes at zero. There are no February observations; March is a partial month.
    bars = [
        (0, 0, "15/2", 0, 2),
        (30 * day, 2, 5, 0, 0),
        (60 * day, 3, 4, 1, 3),
    ]

    def chart(key: str) -> Any:
        return view.period_chart(bars, key, Fraction(20), "pct", 0, 61 * day, None)

    peaks = chart("base_cost_free")
    assert peaks.data[0].y == (37.5, 20)
    assert peaks.data[0].width == (31 * day, 2 * day)
    assert all(t.y == (37.5, 20) for t in peaks.data)
    for key in (
        "quote_total",
        "quote_free",
        "quote_used",
        "base_cost_used",
        "base_cost_total",
        "spent",
    ):
        graph = chart(key)
        line = graph.data[0]
        assert line.y == (0, 37.5, 0, 0, None, 15, 20, 5, 15)
        assert line.x[4] is None and line.connectgaps is False
        assert line.x[0].startswith("1970-01") and line.x[5].startswith("1970-03")
        assert view.MONEY[key] == graph.layout.title.text
        assert graph.layout.dragmode == "zoom"
