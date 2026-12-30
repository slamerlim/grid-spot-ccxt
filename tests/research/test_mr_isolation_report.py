"""The paired report separates entry profile, fill clock and timing effects."""

from fractions import Fraction as F
from itertools import product

from scripts.mr_isolation_report import CLOCKS, FILLS, PERIODS, Cases, daily_risk, pairs, report


def test_daily_drawdown_includes_start_and_unfinished_streak() -> None:
    values = [F(x) for x in (90, 100, 120, 115, 108, 109)]
    assert daily_risk(F(100), values) == dict(dd="10", days_below=3, down_days=3)


def test_contrasts_keep_profile_and_period_fixed() -> None:
    cases: Cases = {}
    for profile, period, clock, fill in product(("P12", "Q10"), PERIODS, CLOCKS, FILLS):
        base = 100 * PERIODS.index(period) + (profile == "P12") * 50
        cases[f"{profile}-mri-{clock}-{fill}", period] = dict(
            growth=str(base + CLOCKS.index(clock) - 10 * FILLS.index(fill)),
            dd=str(3 - CLOCKS.index(clock)),
            hold="3/2",
            days_below=5,
            down_days=6,
            global_tp=4,
            venue_tp=5,
            coverage=True,
            high_test=(3, 1, 2, 0),
        )
    changes = pairs(cases)
    assert len(changes) == 72
    for delta in changes:
        a, b = delta["before"], delta["after"]
        if a.endswith("wick") and b.endswith("oc"):
            assert a.split("-")[0] == b.split("-")[0]
            assert (delta["growth"], delta["dd"]) == ("-10", "0")
        else:
            assert a.split("-")[1] == b.split("-")[1]
            assert F(delta["growth"]) > 0 and F(delta["dd"]) == -F(delta["growth"])
    table = report(cases, changes)
    assert table.count("1 / 5 |") == 48 and table.count(" → ") == 18
