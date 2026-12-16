"""Offline tests of archived spot extrema, coverage and holding semantics."""

from __future__ import annotations

from contextlib import closing
from fractions import Fraction as F
from pathlib import Path

import pytest

from scripts.results_accounting import DAY
from scripts.results_viewer_jobs import DetailCatalog
from scripts.stability_archive import (
    extremes,
    held,
    scope_bars,
    turns,
    underwater,
)


def test_shift_ohlc_ties_and_signed_close_changes() -> None:
    # Cash has a constant funding offset. The first daily change includes its opening move.
    bars = [(-10, -2, -20, -15), (-20, 3, -20, -5), (-5, 2, -10, -6), (-6, 3, -12, -7)]
    row = extremes(bars, [0, 1, 2, 4], 10, shift=100)
    assert row["high"] == ["103/10", [[1, 1], [4, 4]]]
    assert row["low"] == ["8", [[0, 1]]]
    assert row["worst"] == ["-3/2", [[0, 0]]]
    assert row["best"] == ["1", [[1, 1]]]
    assert row["widest"] == ["23/10", [[1, 1]]]
    assert row["turns"] == [[1, 1, 1]]


def test_extrema_are_not_interpolated_through_gap_or_plateau() -> None:
    assert turns([2, 3, 3, 1, 1, 2], [0, 1, 2, 3, 4, 5]) == [[1, 2, 1], [3, 4, -1]]
    assert turns([2, 3, 3, 1, 1, 2], [0, 1, 3, 4, 5, 7]) == []
    row = extremes([(1, 1, 1, 1)] * 12, list(range(12)), 1)
    assert row["outliers"] == [[0, 0]]
    assert row["flat_iqr"] is True
    assert row["turns"] == []


def test_drawdowns_carry_the_peak_and_mark_open_tail() -> None:
    assert underwater([100, 80, 70, 70, 90, 100, 130, 80], [0, 1, 2, 3, 4, 5, 6, 7], 1) == [
        [0, 1, 2, 5, "30"],
        [6, 7, 7, None, "50"],
    ]
    assert underwater([-3, 0], [0, 1], 2) == [[-1, 0, 0, 1, "3/2"]]


def test_weighted_holding_and_nontrading_scope() -> None:
    assert held(F(100), F(200 * DAY), F(200 * DAY)) == dict(days="2", method="event")
    assert held(F(100), F(200 * DAY), None) == dict(days="2", method="minute_bound_3s")
    assert held(F(0), F(0), None)["days"] is None
    with pytest.raises(ValueError):
        held(F(100), F(200 * DAY), F(200 * DAY + 300001))


def test_exact_day_reconciliation_and_corruption(tmp_path: Path) -> None:
    # After buying 1 at 0.2% the cost basis is 1 and current value 1.5.
    values = ["249/500", "0/1", "-501/500", "-501/500", "0/1", "3/2", "0/1", "3/2", "1/1"]
    summary = dict(start_ms=0, end_ms=DAY, rp="0/1", spent_max="1/1")
    with closing(DetailCatalog(tmp_path, create=True)) as cat:
        cat.put("days", "x", 0, dict(data=[[0, [[x] * 4 for x in values]]]))
        values[1] = "1/100"
        cat.put("days", "bad", 0, dict(data=[[0, [[x] * 4 for x in values]]]))
        cat.commit({}, complete=True)
    with closing(DetailCatalog(tmp_path)) as cat:
        assert scope_bars(cat, "x", summary, 500)[8][0] == (500, 500, 500, 500)
        with pytest.raises(ValueError, match="ledger"):
            scope_bars(cat, "bad", summary, 500)
        with pytest.raises(ValueError, match="inexact"):
            scope_bars(cat, "x", summary, 10)


def test_same_phase_buys_are_counted_per_market_and_sales_pay_both_fees() -> None:
    from scripts.stability_archive import Phases

    p = Phases({"uid": "fixture"})
    p.feed(
        {
            "at": 0,
            "spent": "21",
            "fills": [["A", True, "10", "10"], ["B", True, "1", "1"], ["A", True, "5", "10"]],
        }
    )
    assert p.bursts == {1: 1, 2: 1}
    assert p.days[0]["max_n"] == 2
    assert p.days[0]["largest"] == ["A", 0, 2]
    p.feed({"at": DAY, "spent": "1", "fills": [["A", False, "8", "-20"]]})
    assert F(p.days[DAY]["rp"]) == F(4) - F(44, 500)
    with pytest.raises(ValueError, match="unmatched SELL"):
        p.feed({"at": DAY + 1000, "spent": "1", "fills": [["A", False, "8", "-20"]]})
