from fractions import Fraction

import pytest

from scripts import tp_minute_report as report
from scripts.run_global_tp_release import ORDERS
from scripts.run_tp_minute import FAMILIES, POLICIES


def test_closed_and_censored_sell_wait_are_separate() -> None:
    # Closed costs 1 and 3 waited one and three minutes. Open cost 2 waited four.
    raw = dict(
        filled_cost="4",
        filled_cost_ms="600000",
        open_cost="2",
        open_cost_ms="480000",
        filled_positions=2,
        open_positions=1,
        periodic_replacements=7,
    )
    assert report.wait_metrics(raw) == dict(
        filled_minutes=Fraction(5, 2), open_minutes=4, open_pct=Fraction(100, 3)
    )
    empty = dict(raw, filled_cost="0", filled_cost_ms="0", filled_positions=0)
    assert report.wait_metrics(empty)["filled_minutes"] is None
    with pytest.raises(ValueError, match="no principal"):
        report.wait_metrics(dict(empty, filled_cost_ms="1"))
    with pytest.raises(ValueError, match="counts"):
        report.wait_metrics(dict(raw, open_positions=-1))


def test_joint_goal_uses_both_orders_and_all_observed_venue_months() -> None:
    cases: report.Panel = {
        (a, t, p, o): dict(money=dict(pct="9.99"), coverage=150, days="5")
        for a in FAMILIES
        for t in report.THRESHOLDS
        for p in POLICIES
        for o in ORDERS
    }
    for o in ORDERS:
        cases["D", 5, "minute", o].update(money=dict(pct="10"), days="4")
        cases["A", 4, "minute", o].update(money=dict(pct="12"), coverage=149, days="1")
    cases["A", 6, "signal", "ohlc"].update(money=dict(pct="20"))
    r = report.ranking(cases)
    assert [(v["arm"], v["tp"], v["policy"]) for v in r if v["meets_goal"]] == [("D", 5, "minute")]
    assert r[0]["coverage"] == 150 and r[0]["days"] == "4"
