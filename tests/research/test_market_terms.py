"""The same approved order terms can be reused only within one market and version."""

from fractions import Fraction
from types import SimpleNamespace
from typing import Any

import pytest

from scripts.market_rules_audit import Terms


def test_fills_keep_placement_limits_across_markets_and_rule_changes() -> None:
    def event(key: str, at: int, lots: int) -> dict[str, Any]:
        rules = dict(
            price_tick="1",
            price_mode="tick",
            amount_tick="1",
            min_amount="1",
            min_cost=str(10 * lots),
            max_amount=str(lots),
            max_cost=str(10 * lots),
        )
        return dict(
            id=key,
            at_ms=at,
            rules=rules,
            cancel=False,
            assumed=["min_cost"] if not at else [],
            block_buy=not at,
        )

    first, second = "a:X/USDT", "b:X/USDT"
    calendar = dict(
        policy="B1", events=[event(first, 0, 1), event(first, 100, 2), event(second, 0, 3)]
    )
    amounts = SimpleNamespace(S=1000, amount=lambda x: int(Fraction(x) * 1000))
    meta = SimpleNamespace(start=0, tick={first: 0, second: 0})
    ledger = Terms(calendar, amounts).ledger(meta)

    def fill(key: str, placed: int, lots: int, price: int = 10, *, buy: bool = True) -> None:
        obs = (
            "grid" if buy else "venue",
            "9" if buy else "20",
            "1",
            str(lots),
            0,
            0,
            placed,
            "11",
            "100",
            1,
            placed,
        )
        ledger.check(meta, dict(at=200, fills=[(key, buy, str(price), "")], audit=[obs]))

    fill(first, 100, 2)
    fill(second, 0, 3)
    fill(first, 99, 1)
    fill(first, 99, 1, buy=False)
    fill(first, 100, 2)
    assert ledger.by_venue["a"] == dict(
        fills=4,
        buys=3,
        sells=1,
        assumed=2,
        unverified_old_buy=1,
        observed_minimum_buy=2,
        changed_before_fill=2,
    )
    assert ledger.by_venue["b"] == dict(fills=1, buys=1, assumed=1, unverified_old_buy=1)
    with pytest.raises(ValueError, match="below exchange minimum"):
        fill(first, 100, 1)
    with pytest.raises(ValueError, match="above max_amount"):
        fill(first, 99, 2)
    with pytest.raises(ValueError, match="above max_cost"):
        fill(first, 99, 1, 11, buy=False)
    with pytest.raises(ValueError, match="below exchange minimum"):
        fill(second, 0, 2)
