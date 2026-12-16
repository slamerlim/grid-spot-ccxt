from __future__ import annotations

from copy import deepcopy
from fractions import Fraction as F
from typing import Any

import pytest

from scripts.portfolio_cross_leaders import SCHEDULE, all_pairs, leaders, packet_count, portfolio_id
from scripts.portfolio_cross_validation import PARTS, holding_margins, sale_pass
from scripts.portfolio_funding_validation import pareto
from scripts.run_global_tp_release import ORDERS
from scripts.tp_adaptive_panel import DAY_MS


def test_roster_weights_and_even_budget() -> None:
    groups = [[f"{g}-{k}" for k in range(n)] for g, n in enumerate((22, 21, 22, 21))]
    pairs = all_pairs(groups)
    assert len(pairs) == len(set(pairs)) == 2773
    assert portfolio_id(["a", "2*b"]) == portfolio_id(["2*b", "a"])
    assert portfolio_id(["2*a", "b"]) != portfolio_id(["a", "2*b"])
    with pytest.raises(ValueError, match="distinct books"):
        portfolio_id(["a", "2*a"])
    assert packet_count(4000, [1500, 1600]) == 14
    for elapsed in (2, 6, 9, 11, 15):
        count = packet_count(elapsed * 3600, [1500, 1600])
        assert 2 <= count <= 14 and sum(g < 2 for g in SCHEDULE[:count]) == count // 2


def test_practical_inclusive_both_orders_and_unrestricted_frontier() -> None:
    def sample(rp: str, holding: str, days: str, active: int = 150) -> dict[str, Any]:
        return dict(
            orders={
                o: dict(
                    summary=dict(
                        holding_days=holding,
                        sell_day_share=days,
                        funded_pct=rp,
                        pooled_pct=rp,
                        active=active,
                        possible=150,
                    )
                )
                for o in ORDERS
            }
        )

    rows = dict(
        fast=sample("9", "7", "3/10"),
        income=sample("11", "8", "4/10"),
        incomplete=sample("99", "2", "4/10", 149),
        near=sample("10", "7", "0.30"),
    )
    rows["near"]["orders"]["olhc"]["summary"]["sell_day_share"] = "299999/1000000"
    chosen = leaders(rows)
    assert (chosen["rp"], chosen["practical"], chosen["practical_eligible"]) == (
        "income",
        "fast",
        1,
    )
    assert "fast" in pareto(rows, at_goal_only=False) and "fast" not in pareto(rows)


def test_disconnected_quarters_inherit_opening_and_count_unique_observed_days() -> None:
    ms: list[dict[str, Any]] = [
        dict(
            purchases=["1"],
            cost_ms=[str(7 * DAY_MS)],
            opening="10",
            observed_days=[1023] * 6 + [0],
            trade_days=[[0, 3] for _ in range(6)] + [[0, 0]],
        )
        for _ in range(24)
    ]
    margins = holding_margins(ms)
    for part, margin in zip(PARTS, margins, strict=True):
        segments = sum(q - 1 not in part for q in part)
        assert margin == F(-7 * DAY_MS * 10 * segments)
    second = deepcopy(ms)
    assert not sale_pass(ms, second).any()
    for m in second:
        m["trade_days"] = [[0, 5] for _ in range(6)] + [[0, 0]]
    assert sale_pass(ms, second).all()
    second[0]["trade_days"][-1][1] = 1
    with pytest.raises(ValueError, match="outside fold calendar"):
        sale_pass(ms, second)
