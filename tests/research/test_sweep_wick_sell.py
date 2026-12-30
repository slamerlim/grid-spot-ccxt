"""An upper wick fills the whole accepted SELL, leaving only unorderable dust."""

from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts.research_sweep_matrix import _digest

from .test_leader_prepost import _job, _result
from .test_market_rule_execution import check_restart
from .test_research_sweep_gap_policy import START
from .test_research_sweep_gap_policy import engine as engine
from .test_stability_ladder import MINUTE, fills, phases
from .test_sweep_equity_tp import _fund
from .test_sweep_portfolio_selection import feature_file, observation
from .test_token_unit_execution import event

Row = dict[str, Any]


def _plan(root: Path, bars: list[tuple[int, ...]], minimum: int = 0) -> Row:
    plan = _job(root, bars, minimum=minimum)
    _fund(plan).update(mr_v1={"wick_minimum": True}, venue_funding_v1={"gate": "10000"})
    return plan


def _change_step(plan: Row, minute: int, *, cancel: bool = False, step: str = "2") -> None:
    market = plan["sources"][0]
    before = dict(
        id=market["id"],
        sha256=market["sha256"],
        at_ms=START,
        rules=market["rules"],
        block_buy=False,
        cancel=False,
    )
    after = dict(
        before,
        at_ms=START + minute * MINUTE,
        rules=dict(before["rules"], amount_tick=step),
        cancel=cancel,
    )
    events = [before, after]
    plan.update(
        schema="grid-research-sweep-plan-v2",
        market_rules_v1=dict(policy="B1", events=events, sha256=_digest(events)),
    )


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
@pytest.mark.parametrize("legacy", [None, False, True])
@pytest.mark.parametrize(
    "bar,quantity",
    [
        ((108, 109, 108, 108), 0),  # exact touch
        ((109, 111, 108, 109), 2),  # equality at both body edges, only High crosses
        ((109, 111, 108, 110), 2),  # close crosses
        ((110, 111, 108, 109), 2),  # open crosses
    ],
)
def test_full_sell_on_strict_crossing_only(
    tmp_path: Path,
    engine: Path,
    order: str,
    legacy: bool | None,
    bar: tuple[int, ...],
    quantity: int,
) -> None:
    plan = _plan(tmp_path, [(100,) * 4, (89,) * 4, bar])
    plan["intraminute_order_v1"] = order
    policy = {"carry_gaps": True}
    if legacy is not None:
        policy["wick_minimum"] = legacy
    plan["configurations"][0]["mr_v1"] = policy
    # Average cost 95 with a 14% TP, rounded up to the next whole USDT.
    plan["configurations"][0]["tp_pct"] = "14"
    market = plan["sources"][0]
    market["rules"]["price_tick"] = "1"
    plan["selection_features"] = feature_file(
        tmp_path / "tick.bin", [market], {market["id"]: [observation(0.3)]}
    )
    folder = tmp_path / "full"
    row = _result(engine, plan, folder)
    assert "wick_minimum" not in row["mr_v1"]
    sales = [t for t in fills(folder) if t["side"] == "SELL"]
    assert [(F(t["price"]), F(t["quantity"])) for t in sales] == (
        [(F(109), F(quantity))] if quantity else []
    )
    if sales:
        phase = "O" if bar[0] > 109 else "H"
        assert sales[0]["timestamp_ms"] == START + 2 * MINUTE + order.index(phase) * 1000


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
def test_second_wick_does_not_sell_already_closed_inventory(
    tmp_path: Path, engine: Path, order: str
) -> None:
    wick = (90, 95, 89, 90)
    plan = _plan(tmp_path, [(100,) * 4, (80,) * 4, wick, wick])
    plan["intraminute_order_v1"] = order
    plan["configurations"][0]["tp_pct"] = "2"
    folder = tmp_path / "full"
    row = _result(engine, plan, folder)
    # One aggregate sale realizes the PnL of all three lots at once.
    log = fills(folder)
    assert [F(t["price"]) for t in log] == [100, 90, 81, F("92.14")]
    assert [F(t["quantity"]) for t in log] == [1, 1, 1, 3]
    assert log[-1]["timestamp_ms"] == START + 2 * MINUTE + order.index("H") * 1000
    _, _, sale = phases(folder)
    assert F(sale["fills"][0][3]) == -271 and F(sale["spent"]) == 0
    assert F(row["total"]["fees"]) == sum(F(t["cost"]) for t in log) / 500
    realized = row["realized_metrics_v1"]
    assert F(realized["realized_loss"]) == 0
    assert F(realized["realized_profit"]) == 3 * F("92.14") - 271 - F(row["total"]["fees"])
    assert F(row["total"]["spent"]) == 0
    check_restart(engine, tmp_path, plan, row, 3)


@pytest.mark.parametrize("cancel", [False, True])
def test_wick_sells_whole_order_before_rule_change(
    tmp_path: Path, engine: Path, cancel: bool
) -> None:
    # The order has four units, even though the minimum at the limit is three.
    # No remainder can be sold or cancelled when the two-unit step takes effect.
    plan = _plan(tmp_path, [(100,) * 4, (105, 320, 104, 105), (105, 117, 104, 105)], 301)
    plan["configurations"][0].update(exchange_tp_pct="15", global_tp_pct="15")
    _change_step(plan, 2, cancel=cancel)
    folder = tmp_path / "full"
    row = _result(engine, plan, folder)
    assert [F(t["quantity"]) for t in fills(folder)] == [4, 4]
    assert all(p["audit"][0][10] == START for p in phases(folder))
    balance = row["balances"]["total"]
    assert F(balance["spent"]) == F(balance["base_cost_free"]) == F(balance["base_cost_used"]) == 0
    check_restart(engine, tmp_path, plan, row, 2)


def test_changed_step_dust_is_separate_from_resting_sell(tmp_path: Path, engine: Path) -> None:
    plan = _plan(tmp_path, [(100,) * 4, (72,) * 4, (95, 100, 94, 95), (95, 100, 94, 95)], 78)
    _change_step(plan, 1)
    folder = tmp_path / "full"
    row = _result(engine, plan, folder)
    # Old BUYs provide 1+1+1+2 units. Only four can be offered in steps of two.
    assert [F(t["quantity"]) for t in fills(folder)] == [1, 1, 1, 2, 4]
    sale = phases(folder)[-1]
    assert F(sale["fills"][0][3]) == -F("343.90")
    assert sale["audit"][0][10] == START + MINUTE
    balance = row["balances"]["total"]
    assert F(balance["spent"]) == F("72.90")
    assert F(balance["base_cost_free"]) == 95 and F(balance["base_cost_used"]) == 0
    check_restart(engine, tmp_path, plan, row, 3)


@pytest.mark.parametrize("scope", ["venue", "global"])
@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
def test_scope_closes_on_first_wick_without_repricing(
    tmp_path: Path, engine: Path, scope: str, order: str
) -> None:
    plan = _plan(
        tmp_path, [(100,) * 4, (89,) * 4, (101,) * 4, (101, 105, 98, 101), (97, 98, 96, 97)]
    )
    plan["configurations"][0].update(
        venue_funding_v1={"gate": "479"}, global_tp_pct="2" if scope == "global" else "15"
    )
    plan["intraminute_order_v1"] = order
    folder = tmp_path / "full"
    row = _result(engine, plan, folder)
    _, _, sale, next_seed = fills(folder)
    assert sale["side"] == "SELL" and sale["exit_scope"] == scope
    assert next_seed["side"] == "BUY" and next_seed["timestamp_ms"] > sale["timestamp_ms"]
    assert F(sale["price"]) == 101 and F(sale["quantity"]) == 2
    assert sale["timestamp_ms"] == START + 3 * MINUTE + order.index("H") * 1000
    cycles = row["aggregate_cycles"]
    (episode,) = cycles["tp_exit_episodes_v1"]
    assert episode["remaining"] == 0 and episode["last_fill_ms"] == sale["timestamp_ms"]
    wait = cycles["tp_sell_wait_v1"]["total"]
    assert wait["filled_positions"] == 1 and wait["periodic_replacements"] == 0
    assert F(wait["filled_cost"]) == 190
    assert F(wait["filled_cost_ms"]) == 190 * (MINUTE + order.index("H") * 1000)
    check_restart(engine, tmp_path, plan, row, 4)


def test_scope_touch_at_eof_keeps_both_reserved_base_and_ownership(
    tmp_path: Path, engine: Path
) -> None:
    plan = _plan(tmp_path, [(100,) * 4, (89,) * 4, (101,) * 4, (101, 101, 80, 82)])
    plan["configurations"][0]["venue_funding_v1"] = {"gate": "479"}
    folder = tmp_path / "full"
    row = _result(engine, plan, folder)
    # A later low through the old BUY at 81 must not restore a frozen grid.
    assert [F(t["price"]) for t in fills(folder)] == [100, 90]
    balance = row["balances"]["total"]
    assert F(balance["spent"]) == 190 and F(balance["base_cost_used"]) == 2 * 82
    assert F(balance["quote_used"]) == F(balance["base_cost_free"]) == 0
    assert F(balance["quote_free"]) == 479 - 190 - F(190, 500)
    cycles = row["aggregate_cycles"]
    (episode,) = cycles["tp_exit_episodes_v1"]
    assert episode["remaining"] == 1 and F(episode["remaining_spent"]) == 190
    assert episode["last_fill_ms"] is None
    assert cycles["global"]["completed_count"] == 0
    wait = cycles["tp_sell_wait_v1"]["total"]
    assert wait["filled_positions"] == 0 and wait["open_positions"] == 1
    assert F(wait["filled_cost"]) == 0 and F(wait["open_cost"]) == 190


def test_reverse_split_after_full_wick_sale_has_no_residue(tmp_path: Path, engine: Path) -> None:
    plan = _plan(tmp_path, [(100,) * 4, (89,) * 4, (101, 112, 100, 101), (202,) * 4, (220,) * 4])
    market = plan["sources"][0]
    calendar = [event(market, before=2, after=3, old=2)]
    plan.update(
        token_units_v1=calendar,
        selection_features=feature_file(
            tmp_path / "swap.bin", [market], {market["id"]: [observation(0.3)]}, calendar=calendar
        ),
    )
    folder = tmp_path / "full"
    row = _result(engine, plan, folder)
    assert [F(t["quantity"]) for t in fills(folder)] == [1, 1, 2]
    # No position remains to convert when the calendar event takes effect.
    assert market["id"] not in row["token_units_v1"]
    balance = row["balances"]["total"]
    assert F(balance["spent"]) == F(balance["base_cost_free"]) == 0
    check_restart(engine, tmp_path, plan, row, 3)


@pytest.mark.parametrize(
    ("ratio", "opening", "high", "step"), [(240, 4, 5, 1), (958, 1, 2, 1), (240, 4, 5, 7)]
)
def test_forward_split_allocates_fractional_cost_to_resting_inventory(
    tmp_path: Path, engine: Path, ratio: int, opening: int, high: int, step: int
) -> None:
    wick = (opening, high, opening, opening)
    # The post-split Low stays above the next grid's first bid in both cases.
    plan = _plan(tmp_path, [(900,) * 4, (900,) * 4, wick, wick, (high,) * 4])
    plan["configurations"][0].update(exchange_tp_pct="15", global_tp_pct="15")
    market = plan["sources"][0]
    calendar = [event(market, before=1, after=2, old=1, new=ratio)]
    plan.update(
        token_units_v1=calendar,
        selection_features=feature_file(
            tmp_path / "swap.bin", [market], {market["id"]: [observation(0.3)]}, calendar=calendar
        ),
    )
    if step != 1:
        _change_step(plan, 2, step=str(step))
    folder = tmp_path / "full"
    row = _result(engine, plan, folder)
    tradable = ratio - ratio % step
    log = fills(folder)
    assert [F(t["quantity"]) for t in log] == [1, tradable]
    # The first wick releases the full tradable basis, preserving sub-step dust.
    basis = 900 * 10**24 * tradable // ratio
    assert [-F(p["fills"][0][3]) * 10**24 for p in phases(folder)[1:]] == [basis]
    assert F(row["total"]["spent"]) == 900 - F(basis, 10**24)
    assert F(row["total"]["fees"]) == sum(F(t["cost"]) for t in log) / 500
    check_restart(engine, tmp_path, plan, row, 3)
