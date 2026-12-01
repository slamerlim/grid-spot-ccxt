from __future__ import annotations

from fractions import Fraction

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
    assert spec["mark"]["type"] == "bar"
    assert spec["title"] == f"base_cost_free · максимум за {label}"
    assert spec["encoding"]["y"]["field"] == "H"
    assert [t["field"] for t in spec["encoding"]["tooltip"]] == ["utc", "H"]
    (records,) = spec["datasets"].values()
    assert [p["H"] for p in records] == [expected, 0]
    assert all(set(p) == {"start", "end", "utc", "H"} for p in records)
    assert records[0]["utc"].startswith("1970-01-01 00:01")


def test_quote_balance_chart_shows_interval_closes_and_zooms_time() -> None:
    bars = [(0, ((6, 15, 2, 7), (34, 42, 10, 33), (40, 52, 30, 40)))]
    spec = view.quote_balance_chart(bars, Fraction(20), "pct", 3_600_000, 3_600_000).to_dict()
    labels = ["Свободно", "Занято", "Всего"]
    assert spec["transform"][0]["fold"] == labels
    for channel in ("color", "strokeDash"):
        assert spec["encoding"][channel].get("legend", {}) is not None
    (records,) = spec["datasets"].values()
    assert [records[0][label] for label in labels] == [35, 165, 200]
    (zoom,) = spec["params"]
    assert zoom["bind"] == "scales"
    assert zoom["select"] == {"type": "interval", "encodings": ["x"]}
    assert spec["mark"]["clip"]
