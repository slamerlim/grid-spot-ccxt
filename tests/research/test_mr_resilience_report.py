"""Check rolling Equity and side-by-side comparisons on the fixed report roster."""

from fractions import Fraction as F
from itertools import product

import pytest

from scripts.equity_variants import PROFILES
from scripts.mr_isolation_report import PERIODS, Cases, worst_30d
from scripts.mr_resilience_report import ARMS, BOTH, BUY, CONTROL, SELL, comparisons, report


def test_rolling_change_includes_opening_and_last_window_uses_fixed_denominator() -> None:
    assert worst_30d(F(100), [F(99)] * 30) == -1
    assert worst_30d(F(100), [F(120)] * 30 + [F(90)]) == -30
    with pytest.raises(ValueError, match="30-day"):
        worst_30d(F(100), [F(99)] * 29)


def test_separate_sides_compare_to_matching_profile_period_and_other_fill_side() -> None:
    cases: Cases = {}
    for profile, period, arm in product(PROFILES, PERIODS, ARMS):
        offset = 100 * PROFILES.index(profile) + 10 * PERIODS.index(period)
        delta = {BUY: -1, SELL: -2, BOTH: -5}.get(arm, 0)
        cases[f"{profile}-{arm}", period] = dict(
            uid="a" * 32,
            growth=str(offset + delta),
            dd="3",
            days_below=4,
            hold="3/2",
            coverage=True,
            worst_30d=str(delta),
        )
    changes = comparisons(cases)
    assert len(changes) == 72
    for r in changes:
        delta = {
            (CONTROL, BUY): -1,
            (CONTROL, SELL): -2,
            (CONTROL, BOTH): -5,
            (BUY, BOTH): -4,
            (SELL, BOTH): -3,
        }.get((r["before"], r["after"]), 0)
        assert F(r["growth"]) == F(r["worst_30d"]) == delta
    text = report(cases, changes)
    assert text.count("record=") == 64 and text.count(" → ") == 18
    assert "BUY по O/C → BUY и SELL по O/C | -4,00 … -4,00" in text
