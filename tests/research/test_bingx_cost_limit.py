"""Exact per-order BingX LIMIT notional, including pending exits and recovery."""

from fractions import Fraction as F
from pathlib import Path

import pytest

from scripts import research_sweep as run
from tests.research.test_independent_minute_tp import MIN, independent
from tests.research.test_research_sweep_gap_policy import START, run_failure, source
from tests.research.test_single_daily import single_plan
from tests.research.test_sweep_limit_orders import plan_for, trades
from tests.research.test_sweep_portfolio_selection import feature_file, observation, result
from tests.research.test_tp_fast_replay import engine as engine
from tests.research.test_tp_fast_replay import recover


@pytest.mark.parametrize(
    ("prices", "min_amount", "min_cost", "lots"),
    [
        ([100.003, 100], "1", "100", 1),  # Tick-rounded 100.01 fails, exact boundary is legal.
        ([40, 33], "3", "0", 3),  # Never downsize below the minimum quantity.
        ([34, 32], "1", "90", 3),  # Three lots are required at both prices.
    ],
)
def test_retry_seed_at_first_legal_minimum_lot(
    engine: Path, tmp_path: Path, prices: list[float], min_amount: str, min_cost: str, lots: int
) -> None:
    a = source(tmp_path / "in", "bingx", "A", prices)
    a["rules"].update(min_amount=min_amount, min_cost=min_cost, max_cost="100")
    folder = tmp_path / "full"
    frame = result(engine, plan_for([a], folder), folder)
    (buy,) = trades(folder)
    assert (buy["side"], buy["timestamp_ms"], F(buy["quantity"])) == ("BUY", START + MIN, F(lots))
    assert F(buy["cost"]) == F(frame["total"]["spent"]) == lots * prices[1]
    assert F(buy["fee"]) == F(buy["cost"]) / 500


def test_over_limit_ranking_anchor_does_not_exclude_a_later_legal_seed(
    engine: Path, tmp_path: Path
) -> None:
    # The hourly ranking uses 110. The price is legal one minute later,
    # while the same ranking is still in force.
    a = source(tmp_path / "in", "bingx", "A", [110, 100])
    a["rules"]["max_cost"] = "100"
    features = feature_file(
        tmp_path / "features.bin", [a], {a["id"]: [observation(0.3, anchor=110)]}
    )
    plan = single_plan(tmp_path, a, features)
    plan["configurations"][0]["prepost_full_grid_v1"] = True
    folder = tmp_path / "full"
    result(engine, plan, folder)
    (buy,) = trades(folder)
    assert (buy["side"], buy["timestamp_ms"], F(buy["cost"])) == ("BUY", START + MIN, F(100))


def test_preposted_grid_skips_illegal_levels_without_losing_lower_buys(
    engine: Path, tmp_path: Path
) -> None:
    # Six levels from 90 to 53.14 need two lots exceeding 100. The seventh
    # costs 2 × 47.82, so only it belongs in the resting BUY reserve.
    a = source(tmp_path / "in", "bingx", "A", [100, 89, 48, 47])
    a["rules"].update(min_cost="95", max_cost="100")
    features = feature_file(tmp_path / "features.bin", [a], {a["id"]: [observation(0.3)]})
    plan = single_plan(tmp_path, a, features)
    plan["configurations"][0].update(step_pct="10", prepost_full_grid_v1=True)
    folder = tmp_path / "full"
    frame = result(engine, plan, folder)
    seed, buy = trades(folder)
    assert F(seed["cost"]) == 100
    assert (buy["side"], buy["timestamp_ms"]) == ("BUY", START + 3 * MIN)
    assert F(buy["price"]) == F("47.82") and F(buy["quantity"]) == 2
    assert F(frame["total"]["spent"]) == F("195.64")
    recover(engine, tmp_path, plan, frame, 2)
    saved = run.read_json(tmp_path / "stop/engine/checkpoint.latest.json")["configurations"][0]
    assert F(saved["pairs"][0]["buy"]) == F("47.82")
    assert "lower_buys_v1" not in saved["pairs"][0]


@pytest.mark.parametrize("capped", [False, True])
def test_individual_sell_checks_the_entire_position(
    engine: Path, tmp_path: Path, capped: bool
) -> None:
    # Both BUYs are legal. Selling two lots for 109.25 each would exceed 120.
    a = source(tmp_path / "in", "bingx", "A", [100, 89, 111])
    if capped:
        a["rules"]["max_cost"] = "120"
    folder = tmp_path / "full"
    plan = plan_for([a], folder)
    plan["configurations"][0]["global_tp_pct"] = None
    frame = result(engine, plan, folder)
    assert [F(t["cost"]) for t in trades(folder)] == (
        [100, 90] if capped else [100, 90, F("218.5")]
    )
    balances = frame["balances"]["total"]
    assert F(balances["spent"]) == (190 if capped else 0)
    assert F(balances["base_cost_free"]) == (222 if capped else 0)
    assert F(balances["base_cost_used"]) == 0


@pytest.mark.parametrize(("target", "scope"), [("2", "global"), ("15", "venue")])
def test_oversized_scope_sell_recovers_and_retries_on_legal_quote(
    engine: Path, tmp_path: Path, target: str, scope: str
) -> None:
    # No order is accepted at 103 or 105. At 101 the LIMIT may be placed
    # but equality cannot fill it. The old order sees 102 before repricing.
    a = source(tmp_path / "in", "bingx", "A", [100, 103, 105, 101, 102, 100])
    a["rules"]["max_cost"] = "101"
    plan = independent(tmp_path, [a], target)
    folder = tmp_path / "full"
    frame = result(engine, plan, folder)
    seed, sell, entry = trades(folder)
    assert F(seed["cost"]) == 100
    assert (sell["exit_scope"], F(sell["cost"]), sell["timestamp_ms"]) == (
        scope,
        F(101),
        START + 4 * MIN,
    )
    assert (entry["side"], F(entry["cost"]), entry["timestamp_ms"]) == (
        "BUY",
        F(100),
        START + 5 * MIN,
    )
    recover(engine, tmp_path, plan, frame, 3)
    saved = run.read_json(tmp_path / "stop/engine/checkpoint.latest.json")["configurations"][0]
    p = saved["pairs"][0]
    assert p[f"pending_{scope}_sell"] and F(p["accepted_sell_lots"]) == 0
    assert F(p["metrics"]["spent"]) == 100


@pytest.mark.parametrize("bad", ["0", "-1", "9.999", "nan", "not-a-price", 100, None])
def test_maximum_must_be_a_positive_decimal_at_least_the_minimum(
    engine: Path, tmp_path: Path, bad: object
) -> None:
    a = source(tmp_path / "in", "bingx", "A", [100, 101])
    a["rules"].update(min_cost="10", max_cost=bad)
    folder = tmp_path / "invalid"
    assert run_failure(engine, plan_for([a], folder), folder)
