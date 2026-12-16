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
    spec = chart.to_dict()
    bar = spec["layer"][0]
    assert bar["mark"]["type"] == "bar"
    assert spec["title"] == f"base_cost_free · максимум за {label}"
    assert bar["encoding"]["y"]["field"] == "H"
    assert [t["field"] for t in bar["encoding"]["tooltip"]] == ["utc", "H"]
    (records,) = spec["datasets"].values()
    assert [p["H"] for p in records] == [expected, 0]
    assert all(set(p) == {"start", "end", "middle", "segment", "utc", "H", "turn"} for p in records)
    assert [r["turn"] for r in records] == [2, -2]
    assert records[0]["utc"].startswith("1970-01-01 00:01")


def test_monthly_free_peak_uses_intramonth_high_and_all_other_lines_use_their_own_close() -> None:
    day = 86_400_000
    # January closes at zero. There are no February observations; March is a partial month.
    bars = [
        (0, 0, "15/2", 0, 2),
        (30 * day, 2, 5, 0, 0),
        (60 * day, 3, 4, 1, 3),
    ]

    def chart(key: str) -> dict[str, Any]:
        return view.period_chart(bars, key, Fraction(20), "pct", 0, 61 * day, None).to_dict()

    peaks = chart("base_cost_free")
    (peak_rows,) = peaks["datasets"].values()
    assert [p["H"] for p in peak_rows] == [37.5, 20]
    assert all(
        set(p) == {"start", "end", "middle", "segment", "utc", "H", "turn"} for p in peak_rows
    )
    for key in (
        "quote_total",
        "quote_free",
        "quote_used",
        "base_cost_used",
        "base_cost_total",
        "spent",
    ):
        spec = chart(key)
        (records,) = spec["datasets"].values()
        assert [(r["utc"], r["C"]) for r in records] == [("1970-01", 0), ("1970-03", 15)]
        assert records[0]["segment"] != records[1]["segment"]
        assert view.MONEY[key] == spec["title"]
        (zoom,) = (p for p in spec["params"] if p.get("bind") == "scales")
        assert zoom["select"] == {"type": "interval", "encodings": ["x"]}
