from __future__ import annotations

from fractions import Fraction
from typing import Any

import pytest

from scripts.risk_factorial_design import configuration
from scripts.sell_days_design import PACKET, candidates, case, per_family, terms
from scripts.sell_days_report import selection, sell_share
from scripts.tp_adaptive_panel import VENUES

Row = dict[str, Any]


def sample(rp: str, hold: int, sells: int, coverage: int = 150) -> Row:
    days = {v: dict(available=20, active=20, sell_days=20) for v in VENUES}
    days[VENUES[-1]] = dict(available=8, active=8, sell_days=sells)
    orders = {
        "ohlc": {"venue_days": days},
        "olhc": {"venue_days": {**days, VENUES[-1]: dict(available=10, active=10, sell_days=8)}},
    }
    return dict(rp=rp, days=str(hold), active=coverage, possible=150, orders=orders)


def test_actual_sells_both_orders_and_covered_months() -> None:
    a, b = sample("10", 5, 2), sample("10", 5, 7)
    assert sell_share(a) == Fraction(2, 8) and sell_share(b) == Fraction(8, 10)
    assert sell_share(sample("12", 1, 0)) == 0
    assert selection(
        {"a": a, "b": b, "low": sample("9", 1, 8), "missing": sample("99", 1, 8, 149)}
    ) == dict(
        fully_covered=3,
        target_hits=2,
        pareto=["b", "low"],
        shortest_at_target="b",
        highest_covered_rp="b",
    )
    a["orders"]["ohlc"]["venue_days"][VENUES[-1]].update(available=0, active=0, sell_days=0)
    assert sell_share(a) == Fraction(8, 10)
    a["orders"]["ohlc"]["venue_days"][VENUES[-1]]["sell_days"] = 1
    with pytest.raises(ValueError):
        sell_share(a)


def test_capacity_by_throughput_no_deadline() -> None:
    assert per_family(1800, 1800, 9999) == 1280
    assert per_family(3600, 3600, 9999) == 640
    assert per_family(3600, 3600, 200) == 200
    assert per_family(90000, 90000, 9999) == PACKET
    with pytest.raises(ValueError):
        per_family(float("inf"), 1, 999)


def test_paired_anchor_neighborhoods() -> None:
    pools = []
    for base, cut, minutes in (((16, 2, 5, 50, 30), 0, 120), ((16, 5, 8, 50, 30), 1, 60)):
        c = configuration(base, 4, cut, minutes)
        a = dict(configuration=c, selection_review_minutes=minutes)
        assert case(terms(c), a) == c
        probe = configuration((16, base[1], base[2] + 1, 50, 30), 4, cut, minutes)
        next_case = dict(config=probe["id"], base=terms(probe)[:5])
        older = configuration((16, base[1], base[2], 45, 30), 4, cut, minutes)
        known = {c["id"], older["id"]}
        coords = candidates(a, {"choices": [next_case]}, known)
        ids = [case(row, a)["id"] for row in coords]
        assert ids[0] == probe["id"] and len(ids) == len(set(ids)) > PACKET
        assert not known.intersection(ids)
        assert {v[-1] for v in coords[:PACKET]} == {1, 2, 3}
        pools.append(set(ids))
    assert pools[0].isdisjoint(pools[1])
