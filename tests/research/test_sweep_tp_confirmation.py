"""Funded LIMIT scope TP confirmation on synchronized, invented price phases."""

from fractions import Fraction as F
from pathlib import Path

import pytest

from .test_leader_prepost import _job, _result
from .test_market_rule_execution import check_restart, dated
from .test_research_sweep_gap_policy import START, source
from .test_research_sweep_gap_policy import engine as engine
from .test_stability_ladder import MINUTE, fills
from .test_sweep_equity_tp import _fund, _signals
from .test_sweep_portfolio_selection import feature_file, observation


@pytest.mark.parametrize(("order", "offset"), [("OHLC", 3000), ("OLHC", 2000)])
def test_confirm_after_dip_and_restart(
    engine: Path, tmp_path: Path, order: str, offset: int
) -> None:
    # At 110 the exact net gain of 9.58 equals 2% of the full 479 wallet.
    # A single high is insufficient. A subsequent low restarts the clock.
    bars: list[tuple[int, ...]] = [(100,) * 4, (100, 110, 99, 100), (100, 110, 100, 110)]
    plan = _job(tmp_path, bars + [(110,) * 4] * 15 + [(111,) * 4])
    plan["intraminute_order_v1"] = order
    _fund(plan)["mr_v1"] = {"confirm_minutes": 15}
    row = _result(engine, plan, tmp_path / "full")
    (signal,) = _signals(tmp_path)
    assert signal["scope_index"] == 0  # simultaneous venue and global qualification
    assert F(signal["target_pct"]) == 2
    assert signal["confirmation_start_ms"] == START + 2 * MINUTE + offset
    assert signal["timestamp_ms"] == signal["confirmation_start_ms"] + 15 * MINUTE
    (sale,) = [t for t in fills(tmp_path / "full") if t["side"] == "SELL"]
    assert sale["timestamp_ms"] == START + 18 * MINUTE and F(sale["price"]) == 110
    check_restart(engine, tmp_path, plan, row, 8)


@pytest.mark.parametrize("unfunded_quotes", [False, True])
def test_gap_interrupts_confirmation(engine: Path, tmp_path: Path, unfunded_quotes: bool) -> None:
    plan = _job(tmp_path, [(100,) * 4] * 32)
    market = source(tmp_path / "sparse", "gate", "A", [100] + [110] * 17, [0, 1, *range(16, 32)])
    plan["sources"] = [market]
    # B has a quote at every point, but cannot fund its grid. Its quotes
    # cannot validate A's unchanged last mark through the missing minutes.
    if unfunded_quotes:
        plan["sources"].append(source(tmp_path / "data", "gate", "B", [100] * 32))
    plan["selection_features"] = feature_file(
        tmp_path / "sparse.features",
        plan["sources"],
        {s["id"]: [observation(0.3)] for s in plan["sources"]},
    )
    _fund(plan).update(global_tp_pct="10", mr_v1={"confirm_minutes": 15})
    _result(engine, plan, tmp_path / "full")
    (signal,) = _signals(tmp_path)
    assert signal["scope_index"] == 1
    assert signal["confirmation_start_ms"] == START + 16 * MINUTE
    assert signal["timestamp_ms"] == START + 31 * MINUTE


def test_one_fresh_holding_keeps_scope_observable(engine: Path, tmp_path: Path) -> None:
    plan = _job(tmp_path, [(p,) * 4 for p in [100] + [111] * 16])
    stale = source(tmp_path / "data", "gate", "B", [10])
    _fund(plan, stale)["mr_v1"] = {"confirm_minutes": 15}
    row = _result(engine, plan, tmp_path / "full")
    (signal,) = _signals(tmp_path)
    assert signal["timestamp_ms"] == START + 16 * MINUTE
    assert F(signal["equity_at_signal"]) == F("489.538")
    assert row["aggregate_cycles"]["tp_exit_episodes_v1"][0]["remaining"] == 2
    assert row["total"]["sell_count"] == 0


@pytest.mark.parametrize("interrupt", ["flat", "minimum"])
def test_confirmation_lost_on_empty_or_capped_inventory(
    engine: Path, tmp_path: Path, interrupt: str
) -> None:
    if interrupt == "flat":
        # An individual SELL at 115 realizes enough to stay above the target.
        # A later BUY at 103.50 provides the first new member of the scope.
        plan = _job(tmp_path, [(p,) * 4 for p in [100, 110, 116] + [102] * 16])
    else:
        # The higher minimum excludes the mark's positive gain for one bar.
        plan = dated(tmp_path, [100, 110, 110] + [111] * 16, {"min_cost": "111"}, minute=2)
    _fund(plan)["mr_v1"] = {"confirm_minutes": 15}
    _result(engine, plan, tmp_path / "full")
    (signal,) = _signals(tmp_path)
    assert signal["confirmation_start_ms"] == START + 3 * MINUTE
    assert signal["timestamp_ms"] == START + 18 * MINUTE


@pytest.mark.parametrize("delay", [0, 15])
def test_exact_venue_mean_frozen_at_start(engine: Path, tmp_path: Path, delay: int) -> None:
    plan = _job(tmp_path, [(100,) * 4] * 17)
    markets = [
        source(tmp_path / "data", "gate", symbol, [100, 120] + [price] * 15)
        for symbol, price in (("A", 121), ("B", 120), ("C", 120))
    ]
    markets.append(source(tmp_path / "data", "gate", "D", [100] * 15, list(range(2, 17))))
    markets.append(source(tmp_path / "data", "okx", "E", [100] * 17))
    for market in markets:
        # One valid lot per grid. The first sell tick is 200.
        market["rules"]["price_tick"] = "100"
    plan["sources"] = markets
    plan["selection_features"] = feature_file(
        tmp_path / "listings.features",
        markets,
        {
            s["id"]: [observation(0.3, pairs=count)]
            for s, count in zip(markets, [9, 8, 8, 1, 1], strict=True)
        },
    )
    _fund(plan).update(
        venue_funding_v1={"gate": "440.1", "okx": "479"},
        global_tp_pct="15",
        grid_depth_pct="60",
        mr_v1={"venue_mean": True, "listings": True, "confirm_minutes": delay},
    )
    row = _result(engine, plan, tmp_path / "full")
    # Net 3 * (120 * .998 - 100 * 1.002) = 58.68, exactly 40/3% of
    # 440.1. D's later 50% step and E on OKX cannot alter this target.
    (signal,) = _signals(tmp_path)
    assert signal["scope_index"] == 1
    assert signal["grid_step_sum_half_pct"] == 80
    assert signal["working_grids"] == 3 and F(signal["target_pct"]) == F(40, 3)
    assert signal["timestamp_ms"] == START + (1 + delay) * MINUTE
    if delay:
        assert signal["confirmation_start_ms"] == START + MINUTE
        assert row["aggregate_cycles"]["tp_exit_episodes_v1"][0]["original"] == 4
        check_restart(engine, tmp_path, plan, row, 8)


def test_flat_grid_changes_mean_without_a_fill(engine: Path, tmp_path: Path) -> None:
    plan = _job(tmp_path, [(100,) * 4] * 61)
    held = source(tmp_path / "data", "gate", "A", [100, 49, 58, 58], [0, 1, 2, 60])
    held["rules"]["price_tick"] = "50"
    flat = source(tmp_path / "data", "gate", "B", [10, 10], [2, 60])
    plan["sources"] = [held, flat]
    plan["selection_features"] = feature_file(
        tmp_path / "flat.features",
        plan["sources"],
        {
            held["id"]: [observation(0.3, pairs=9)] * 2,
            flat["id"]: [observation(0.3, anchor=10), observation(0.3, exchanges=0, pairs=0)],
        },
    )
    _fund(plan).update(
        venue_funding_v1={"gate": "60"},
        global_tp_pct="15",
        grid_depth_pct="60",
        mr_v1={"venue_mean": True, "listings": True, "lower_entry": True},
    )
    _result(engine, plan, tmp_path / "full")
    # The mark of 58 yields about 13% on 60. B's resting BUY temporarily
    # raises the target from 10% to 30%, until its next ranking removes it.
    (trade,) = fills(tmp_path / "full")
    assert F(trade["price"]) == 50 and trade["source_id"] == held["id"]
    (signal,) = _signals(tmp_path)
    assert signal["timestamp_ms"] == START + 60 * MINUTE
    assert signal["working_grids"] == 1 and F(signal["target_pct"]) == 10


def test_venue_mean_crosses_floor_then_waits_for_own_quotes(engine: Path, tmp_path: Path) -> None:
    plan = _job(tmp_path, [(100,) * 4] * 9)
    # Gate's held grid gets a 15% step. The second Gate pair has prices
    # throughout but no funding. Positions on either side in the sorted
    # book also have fresh quotes, which cannot fill the missing minute.
    markets = [
        source(tmp_path / "data", "bingx", "B", [100] * 9),
        source(
            tmp_path / "data",
            "gate",
            "A",
            [100, 109, 112, 116] + [117] * 4,
            [0, 1, 2, 3, 4, 6, 7, 8],
        ),
        source(tmp_path / "data", "gate", "C", [100] * 9),
        source(tmp_path / "data", "okx", "D", [100] * 9),
    ]
    for market in markets:
        market["rules"]["price_tick"] = "100"
    plan["sources"] = markets
    plan["selection_features"] = feature_file(
        tmp_path / "venues.features",
        markets,
        {m["id"]: [observation(0.3, pairs=8)] for m in markets},
    )
    _fund(plan).update(
        venue_funding_v1={m["venue"]: "110" for m in markets},
        global_tp_pct="15",
        grid_depth_pct="60",
        mr_v1={"venue_mean": True, "listings": True, "confirm_minutes": 2},
    )
    row = _result(engine, plan, tmp_path / "full")
    (signal,) = _signals(tmp_path)
    assert len(fills(tmp_path / "full")) == 3
    # 112 passes the 10% floor. Only 117 passes the 15% target on 110.
    assert signal["scope_index"] == 2 and F(signal["target_pct"]) == 15
    assert signal["working_grids"] == 1
    assert signal["confirmation_start_ms"] == START + 6 * MINUTE
    assert signal["timestamp_ms"] == START + 8 * MINUTE
    check_restart(engine, tmp_path, plan, row, 2)


@pytest.mark.parametrize("tick", ["1", "2"])
def test_partial_or_unreserved_base_marks_around_scope_exit(
    engine: Path, tmp_path: Path, tick: str
) -> None:
    # Two previously accepted 0.6 BUYs fill at 100 and 90. The coarser
    # replacement SELL can reserve either one unit or none of the 1.2.
    plan = dated(
        tmp_path,
        [100, 89, 94, 107, 107, 106, 105],
        dict(amount_tick=tick, min_amount=tick),
        initial=dict(amount_tick="0.1", min_amount="0.6"),
    )
    _fund(plan)["mr_v1"] = {"confirm_minutes": 1}
    row = _result(engine, plan, tmp_path / "full")
    assert [F(t["price"]) for t in fills(tmp_path / "full")] == [100, 90]
    balance = row["balances"]["total"]
    assert F(balance["spent"]) == 114
    assert F(balance["base_cost_total"]) == 126
    if tick == "1":
        (signal,) = _signals(tmp_path)
        assert signal["timestamp_ms"] == START + 4 * MINUTE
        # The 0.2 remainder's gain cannot finance the exit. Both portions
        # still move with the next quotes while the one-unit LIMIT waits.
        assert F(signal["equity_at_signal"]) == F("489.594")
        assert F(balance["base_cost_free"]) == 21 and F(balance["base_cost_used"]) == 105
        assert row["aggregate_cycles"]["global"]["pending_original_positions"] == 1
    else:
        assert not _signals(tmp_path)
        assert F(balance["base_cost_free"]) == 126 and F(balance["base_cost_used"]) == 0
        assert F(balance["quote_used"]) == F("92.34")
    check_restart(engine, tmp_path, plan, row, 5)
