"""Funded LIMIT exits use net Equity at the signal, including pending inventory."""

from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as runner
from scripts.research_sweep_binary import engine_results
from scripts.results_viewer_jobs import _raw_frames

from .test_leader_prepost import _job, _result
from .test_market_rule_execution import check_restart, dated
from .test_research_sweep_gap_policy import START, run_failure, source
from .test_research_sweep_gap_policy import engine as engine
from .test_stability_ladder import MINUTE, fills
from .test_sweep_portfolio_selection import feature_file, observation

Row = dict[str, Any]


def _fund(plan: Row, other: Row | None = None) -> Row:
    if other:
        plan["sources"].append(other)
        plan["selection_features"] = feature_file(
            Path(other["path"]).with_suffix(".features"),
            plan["sources"],
            {s["id"]: [observation(0.3)] for s in plan["sources"]},
        )
    plan["record_tp_signals_v1"] = True
    cfg: Row = plan["configurations"][0]
    cfg.update(
        step_pct="10",
        grid_depth_pct="30",
        tp_pct="15",
        exchange_tp_pct="2",
        global_tp_pct="2",
        tp_freshness_v1="last_known_capped",
        venue_funding_v1={s["venue"]: "479" for s in plan["sources"]},
        equity_tp_v1=True,
    )
    return cfg


def _signals(root: Path) -> list[Row]:
    return [
        r
        for r in _raw_frames(root / "full/engine/series.bin")
        if r["kind"] == "balance_tp_start_v1"
    ]


@pytest.mark.parametrize(("weight", "step"), [("fixed", 10), ("raw", 3), ("sqrt", 5)])
def test_funded_grid_weight_and_restart(
    engine: Path, tmp_path: Path, weight: str, step: int
) -> None:
    plan = _job(tmp_path, [(p,) * 4 for p in (100, 100, 89, 89)])
    other = source(tmp_path / "data", "okx", "B", [100] * 4)
    cfg = _fund(plan, other)
    cfg["venue_funding_v1"] = {"gate": "2000", "okx": "2000"}
    cfg["portfolio_selection_v1"].update(weight=weight, one_per_venue=True)
    a, b = plan["sources"]
    plan["selection_features"] = feature_file(
        tmp_path / "weights.bin",
        [a, b],
        {
            a["id"]: [observation(0.3, exchanges=2, pairs=2)],
            b["id"]: [observation(0.3)],
        },
    )
    row = _result(engine, plan, tmp_path / "full")
    # Same minimum lots. A's relative budget is 4x or 2x B's cheapest grid.
    selected = row["portfolio_selection"]["end_selected"]
    assert {s["source_id"]: F(s["cycle_step_pct"]) for s in selected} == {
        a["id"]: step,
        b["id"]: 10,
    }
    prices = [F(t["price"]) for t in fills(tmp_path / "full")]
    assert prices[:3] == [100, 100, 100 - step]
    check_restart(engine, tmp_path, plan, row, 1)


@pytest.mark.parametrize(("order", "offset"), [("OHLC", 1000), ("OLHC", 2000)])
def test_global_signal_at_high_even_if_close_below_target(
    engine: Path, tmp_path: Path, order: str, offset: int
) -> None:
    plan = _job(tmp_path, [(100,) * 4, (100, 110, 99, 100), (100,) * 4])
    plan["intraminute_order_v1"] = order
    _fund(plan)
    _result(engine, plan, tmp_path / "full")
    (signal,) = _signals(tmp_path)
    assert (signal["scope_index"], signal["timestamp_ms"]) == (0, START + MINUTE + offset)


def test_equity_equality_and_spent_control_in_same_packet(engine: Path, tmp_path: Path) -> None:
    plan = _job(tmp_path, [(p,) * 4 for p in (100, 103, 109, 110, 110)])
    cfg = _fund(plan)
    old = dict(cfg, id="spent")
    del old["equity_tp_v1"]
    plan["configurations"].append(old)
    full = tmp_path / "full"
    summary = runner.engine_run(engine, plan, full)["summary"]
    new, control = engine_results(full / "engine", summary)
    assert new["equity_tp_v1"] and "equity_tp_v1" not in control
    assert "realized_metrics_v1" not in control
    amounts = new["realized_metrics_v1"]
    assert F(amounts["realized_profit"]) == F(amounts["realized_loss"]) == 0
    assert F(amounts["realized_pnl"]) == 0
    assert F(amounts["total_pnl"]) == F(amounts["unrealized_pnl"]) == F(new["total"]["total_pnl"])
    assert control["aggregate_cycles"]["tp_exit_episodes_v1"][0]["start_ms"] == START + MINUTE
    # 110 - 100 - 0.2 - 0.22 = 9.58, exactly 2% of the full 479 wallet.
    # The resting BUY reserve is still cash. Only the global signal owns the exit.
    cycles = new["aggregate_cycles"]
    (signal,) = cycles["tp_exit_episodes_v1"]
    assert (signal["scope"], signal["start_ms"], signal["remaining"]) == (
        "total",
        START + 3 * MINUTE,
        1,
    )
    assert F(cycles["global"]["equity_reference"]) == F("488.58")
    assert new["total"]["sell_count"] == 0


def test_venue_then_global_snapshots_all_wallets(engine: Path, tmp_path: Path) -> None:
    plan = _job(tmp_path, [(p,) * 4 for p in (100, 110, 109, 109)])
    other = source(tmp_path / "data", "okx", "B", [100, 108, 111, 111])
    _fund(plan, other)
    row = _result(engine, plan, tmp_path / "full")
    # Gate reaches 2% alone. Its pending SELL drops one unit in value while
    # OKX rises. Together they reach exactly 2% of the original global 958.
    venue, portfolio = _signals(tmp_path)
    assert (venue["scope_index"], venue["timestamp_ms"]) == (1, START + MINUTE)
    assert (F(venue["equity_before"]), F(venue["equity_at_signal"])) == (F(479), F("488.58"))
    assert (portfolio["scope_index"], portfolio["timestamp_ms"]) == (0, START + 2 * MINUTE)
    assert F(portfolio["equity_before"]) == 958
    assert F(portfolio["equity_at_signal"]) == F("977.16")
    assert [F(x) for x in portfolio["venue_equity_at_signal"]] == [F("487.582"), F("489.578")]
    cycles = row["aggregate_cycles"]
    assert F(cycles["global"]["equity_reference"]) == F("977.16")
    assert [F(v["equity_reference"]) for v in cycles["venues"]] == [F("487.582"), F("489.578")]
    assert cycles["tp_exit_episodes_v1"][1]["original"] == 2
    check_restart(engine, tmp_path, plan, row, 2)


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
def test_pending_mark_lowers_equity_without_blocking_next_tp(
    engine: Path, tmp_path: Path, order: str
) -> None:
    plan = _job(tmp_path, [(p,) * 4 for p in (100, 111, 112, 123, 124)])
    plan["intraminute_order_v1"] = order
    b = source(tmp_path / "data", "gate", "B", [10, 9.125, 9], [0, 3, 4])
    _fund(plan, b)
    row = _result(engine, plan, tmp_path / "full")
    amounts = {k: F(v) for k, v in row["realized_metrics_v1"].items()}
    assert amounts["realized_profit"] > 0
    assert amounts["realized_profit"] - amounts["realized_loss"] == amounts["realized_pnl"]
    assert amounts["realized_pnl"] + amounts["unrealized_pnl"] == amounts["total_pnl"]
    # At the first signal Equity is 489.538. A sells at 111 and reopens at
    # 112. At 123 the gain including pending B is 10.53 - 0.87325 = 9.65675,
    # above 2% of the initial wallet but below 2% of the last reference.
    first, second = _signals(tmp_path)
    assert first["scope_index"] == second["scope_index"] == 0
    assert [first["timestamp_ms"], second["timestamp_ms"]] == [START + MINUTE, START + 4 * MINUTE]
    assert F(first["equity_at_signal"]) == F(second["equity_before"]) == F("489.538")
    cycles = row["aggregate_cycles"]
    assert F(cycles["global"]["equity_reference"]) == F("500.068")
    assert [(e["original"], e["remaining"]) for e in cycles["tp_exit_episodes_v1"]] == [
        (2, 1),
        (1, 1),
    ]
    assert F(row["total"]["spent"]) == 122
    check_restart(engine, tmp_path, plan, row, 4)


def test_repriced_loss_does_not_move_signal_reference(engine: Path, tmp_path: Path) -> None:
    plan = _job(tmp_path, [(p,) * 4 for p in (100, 110, 100, 101, 115)])
    _fund(plan)
    row = _result(engine, plan, tmp_path / "full")
    # Repricing to 100 and filling at 100 costs 0.4 after fees. The new
    # position's gain at 115 would trigger another exit from the fill baseline.
    realized = row["realized_metrics_v1"]
    assert F(realized["realized_profit"]) == 0
    assert F(realized["realized_loss"]) == -F(realized["realized_pnl"]) == F("0.4")
    assert [F(t["price"]) for t in fills(tmp_path / "full")] == [100, 100, 101]
    assert [s["timestamp_ms"] for s in _signals(tmp_path)] == [START + MINUTE]
    assert F(row["aggregate_cycles"]["global"]["equity_reference"]) == F("488.58")
    check_restart(engine, tmp_path, plan, row, 3)


@pytest.mark.parametrize("with_loss", [False, True])
def test_venue_target_uses_full_cycle_and_needs_an_exit_member(
    engine: Path, tmp_path: Path, with_loss: bool
) -> None:
    plan = _job(tmp_path, [(p,) * 4 for p in (100, 116, 103, 120, 120)])
    b = source(tmp_path / "data", "gate", "B", [10, 10, 10, 9, 10]) if with_loss else None
    _fund(plan, b).update(exchange_tp_pct="5", global_tp_pct="10")
    row = _result(engine, plan, tmp_path / "full")
    # A earned 29.65494 after both round trips. Only B can still exit,
    # despite its own loss of 1.038. An empty book must emit no signal.
    signals = _signals(tmp_path)
    assert len(signals) == int(with_loss)
    if with_loss:
        assert signals[0]["scope_index"] == 1
        assert F(signals[0]["equity_at_signal"]) == F("507.61694")
        assert [F(t["price"]) for t in fills(tmp_path / "full") if t.get("exit_scope")] == [9]
    assert F(row["aggregate_cycles"]["global"]["equity_reference"]) == 479


def test_unsellable_gain_cannot_raise_equity_for_tp(engine: Path, tmp_path: Path) -> None:
    plan = dated(tmp_path, [100, 110, 111], dict(min_cost="111"))
    _fund(plan)
    _result(engine, plan, tmp_path / "full")
    assert [s["timestamp_ms"] for s in _signals(tmp_path)] == [START + 2 * MINUTE]


@pytest.mark.parametrize("missing", ["venue_funding_v1", "tp_freshness_v1"])
def test_equity_tp_requires_fixed_wallets_and_capped_marks(
    engine: Path, tmp_path: Path, missing: str
) -> None:
    plan = _job(tmp_path, [(100,) * 4])
    del _fund(plan)[missing]
    assert "equity_tp_v1" in run_failure(engine, plan, tmp_path / "invalid")
