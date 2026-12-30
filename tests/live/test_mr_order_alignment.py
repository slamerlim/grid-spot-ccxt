"""MR order decisions under market ceilings, partial fills and changing step."""

from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from grid.live.config import PairPolicy, ranking_cost
from grid.live.engine import owned_base
from tests.live.test_config import rules as market_rules
from tests.live.test_engine import Run, context, places
from tests.live.test_mr_paper import settings
from tests.research.test_leader_prepost import _result
from tests.research.test_market_rule_execution import dated
from tests.research.test_research_sweep_gap_policy import engine as engine
from tests.research.test_stability_ladder import fills
from tests.research.test_sweep_equity_tp import _fund


def _owner(tmp_path: Path, **terms: str) -> Run:
    c = context()
    c.profile = PairPolicy(settings(tmp_path)["profile"]["configuration"])
    c.rules = market_rules(**{"min_cost": "0", **terms})
    run = Run(c, start=False)
    run.state["mr_next"] = dict(step=4, paths=1, wick_flags=0)
    return run


def _replay(
    engine: Path, tmp_path: Path, prices: list[int], initial: dict[str, str], **changes: str
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    plan = dated(tmp_path, prices, changes, initial=initial)
    _fund(plan).update(
        step_pct="3",
        tp_pct="8",
        grid_depth_pct="60",
        venue_funding_v1={"gate": "10000"},
        mr_v1=dict(
            spacing="narrow",
            lower_entry=True,
            carry_gaps=True,
            confirm_minutes=15,
            trail_minutes=5,
            trail_minimum=True,
        ),
    )
    result = _result(engine, plan, tmp_path / "full")
    return result, fills(tmp_path / "full")


@pytest.mark.parametrize(
    ("rules", "levels"),
    [
        (dict(min_cost="85", max_amount="2"), list(range(1, 21))),
        (dict(min_cost="85", max_cost="110"), [1, 2, 3, *range(15, 21)]),
        (dict(min_cost="1", max_cost="95"), list(range(2, 23))),
    ],
)
def test_only_eligible_minima_are_posted_with_original_levels(
    engine: Path, tmp_path: Path, rules: dict[str, str], levels: list[int]
) -> None:
    run = _owner(tmp_path, **rules)
    orders = places(run.event("start"), "buy")
    result, recorded = _replay(engine, tmp_path, [100, 20], rules)
    assert [o["level"] for o in orders] == levels
    assert [(F(o["price"]), F(o["amount"])) for o in orders] == [
        (F(t["price"]), F(t["quantity"])) for t in recorded
    ]
    # The rank estimates all levels. Funding covers only the eligible minimum orders.
    ctx = run.context
    assert ctx.rules
    estimate = ranking_cost(ctx.profile.with_step(4), ctx.rules, F(100))
    (selected,) = result["portfolio_selection"]["end_selected"]
    assert estimate == F(selected["cost"]) > F(result["total"]["spent"]) * F("1.002")


def test_uplift_with_ineligible_head_keeps_previous_grid_reference(
    engine: Path, tmp_path: Path
) -> None:
    terms = dict(max_cost="100")
    result, recorded = _replay(engine, tmp_path, [100] + [110] * 7 + [20], terms)
    assert result["grid_uplifts_v1"]["raised"] == 0
    assert F(recorded[0]["price"]) == 96
    # This is the same funding trial that precedes the first cancel in the owner.
    run = _owner(tmp_path, **terms)
    run.state.update(mr_replace="110", mr_cycle=run.state["mr_next"])
    assert run.context.book
    run.context.book.update(bid="110", ask="110")
    trial = run.event("start")
    assert not trial.commands and not run.state["orders"]
    assert "MR uplift requires an eligible first BUY" in trial.notices


def test_mr_never_shortens_for_cash_or_price_band(tmp_path: Path) -> None:
    run = _owner(tmp_path, min_cost="85", max_cost="110")
    run.state["quote_cash"] = "870"
    trial = run.event("start")
    assert "waiting for complete grid funding and fees" in trial.notices
    assert not trial.commands and not run.state["orders"]
    run = _owner(tmp_path, min_price="45")
    trial = run.event("start")
    assert "complete grid exceeds market price range" in trial.notices
    assert not trial.commands and not run.state["orders"]


def test_tick_change_prices_only_sellable_fifo_prefix(engine: Path, tmp_path: Path) -> None:
    initial = dict(amount_tick="0.1", min_amount="0.6")
    result, recorded = _replay(
        engine, tmp_path, [100, 90, 110], initial, amount_tick="1", min_amount="1"
    )
    run = _owner(tmp_path, **initial)
    run.event("start")
    run.acknowledge_buys()
    # Earlier accepted BUYs keep their terms. Only fresh SELLs require whole units.
    run.context.rules = market_rules(min_cost="0")
    first, second, sale = recorded
    for i, trade in enumerate((first, second), 1):
        assert F(run.order(i)["price"]) == F(trade["price"])
        assert F(run.order(i)["amount"]) == F(trade["quantity"]) == F("0.6")
        assert run.fill(i, str(i)).accepted
    (sell,) = run.sells()
    assert F(sell["price"]) == F(sale["price"]) == F("102.03")
    assert F(sell["amount"]) == F(sale["quantity"]) == 1
    assert owned_base(run.state) == F("1.2")
    assert run.fill(sell["id"], "sale").accepted
    assert owned_base(run.state) == F("0.2")
    assert F(run.state["position_principal"]) == F(result["total"]["spent"]) == F("18.432")


def test_partial_and_late_fills_retain_step_until_flat(tmp_path: Path) -> None:
    run = _owner(tmp_path)
    profile = settings(tmp_path)["profile"]["configuration"]
    profile["mr_v1"].update(local_tp="step", cap_reentry=True)
    run.context.profile = PairPolicy(profile)
    orders = places(run.event("start"), "buy")
    run.acknowledge_buys()
    run.state["mr_next"] = dict(step=3, paths=2, wick_flags=0)
    assert run.fill(1, "a").accepted
    first = run.sells()[0]["id"]
    run.report(first)
    assert run.fill(2, "b").accepted
    run.report(first, "canceled")
    second = run.sells()[0]["id"]
    run.report(second)
    assert run.fill(second, "partial", "1").accepted
    assert run.sells()[0]["price"] == "97.85" and not run.sells()[0]["cancel_requested"]
    assert run.fill(3, "c").accepted
    assert run.sells()[0]["cancel_requested"]
    run.report(second, "canceled")
    (sell,) = run.sells()
    assert sell["price"] == "93.93" and sell["amount"] == "2"
    assert run.fill(sell["id"], "exit").accepted
    assert run.fill(4, "late").accepted
    for order in orders[4:]:
        run.report(order["id"], "canceled")
    (sell,) = run.sells()
    assert sell["price"] == "88.33" and run.state["mr_cycle"]["step"] == 4
    new = places(run.fill(sell["id"], "final"), "buy")
    assert new[0]["price"] == "85.68" and run.state["mr_cycle"]["step"] == 3
