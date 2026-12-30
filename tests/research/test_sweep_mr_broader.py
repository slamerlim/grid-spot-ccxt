"""Differential checks for the nine P12 listing profiles on invented prices."""

from collections import Counter, defaultdict
from fractions import Fraction as F
from pathlib import Path

import pytest

from scripts import research_sweep as run
from scripts.leader_execution_audit import check_execution_settings
from scripts.research_sweep_binary import engine_results

from .test_leader_prepost import _result
from .test_market_rule_execution import check_restart
from .test_research_sweep_gap_policy import engine as engine
from .test_research_sweep_gap_policy import source
from .test_stability_ladder import fills
from .test_sweep_limit_orders import trades
from .test_sweep_mr_ladder import _plan
from .test_sweep_mr_windows import WIDE, _windows
from .test_sweep_portfolio_selection import feature_file, observation

# Independent expected percentages at P=1 through P=9, including both floors.
STEPS = {
    "single15": (15, 3, 3, 3, 3, 3, 3, 3, 3),
    "single20": (20, 3, 3, 3, 3, 3, 3, 3, 3),
    "single25": (25, 3, 3, 3, 3, 3, 3, 3, 3),
    "single30": (30, 3, 3, 3, 3, 3, 3, 3, 3),
    "ramp15": (15, 10, 5, 3, 3, 3, 3, 3, 3),
    "ramp20": (20, 15, 10, 5, 3, 3, 3, 3, 3),
    "ramp25": (25, 20, 15, 10, 5, 3, 3, 3, 3),
    "ramp30": (30, 25, 20, 15, 10, 5, 3, 3, 3),
    "wide": (50, 45, 40, 35, 30, 25, 20, 15, 10),
}


def _ladder(step: int) -> list[F]:
    # The fixture has a 100 USDT anchor, one-unit lots and a one-cent price tick.
    cents = F(10_000)
    levels = []
    while (cents := cents * (100 - step) / 100) >= 4_000:
        levels.append(F(cents // 1, 100))
    return levels


@pytest.mark.parametrize("days", [7, 30])
def test_mixed_broader_steps_and_fills(engine: Path, tmp_path: Path, days: int) -> None:
    # More than 256 markets activates the shared sorted shortlist. A gap below
    # every ladder then exposes all executed levels, not just the reported step.
    markets = [source(tmp_path / "prices", "gate", f"M{i:03}", [100, 39]) for i in range(257)]
    plan = _plan(
        tmp_path,
        markets,
        **WIDE,
        wick_days=days,
        sigma_days=7,
        wick_minimum=True,
        confirm_minutes=15,
    )
    cfg = plan["configurations"][0]
    cfg["portfolio_selection_v1"].update(top_k=9, one_per_venue=True)
    cfg.update(
        tp_pct="8", global_tp_pct="3", exchange_tp_pct="5", venue_funding_v1={"gate": "50000"}
    )
    # M010 would win before the window penalty. For the remaining tied seat,
    # M001 (P=1) must beat the lexicographically earlier, costlier M000 (P=9).
    scores = [0.4, 0.4] + [1.0] * 8 + [0.5] + [0.1] * 246
    plan.update(
        wide_control_risk_v1=True,
        block_bytes=256 * 1024,
        threads=2,
        configurations=[
            dict(
                cfg,
                id=profile,
                step_pct="10" if profile == "wide" else "3",
                mr_v1=dict(cfg["mr_v1"], spacing=profile),
            )
            for profile in STEPS
        ],
        selection_features=feature_file(
            tmp_path / "base.bin",
            markets,
            {
                m["id"]: [observation(scores[i], pairs=i if 1 <= i <= 9 else 9)]
                for i, m in enumerate(markets)
            },
        ),
    )
    flags = {markets[10]["id"]: bytes([1 if days == 7 else 4])}
    _windows(tmp_path, plan, flags, bytes(24 * 16 * len(markets)))
    for optimized in (True, False):
        folder = tmp_path / ("shared" if optimized else "direct")
        plan.update(selection_optimizations=optimized, output_dir=str(folder / "engine"))
        summary = run.engine_run(engine, plan, folder)["summary"]
        executions = defaultdict(list)
        for trade in trades(folder):
            assert trade["side"] == "BUY"
            executions[trade["config_id"], trade["source_id"]].append(F(trade["price"]))
        rows = engine_results(folder / "engine", summary)
        for config, row in zip(plan["configurations"], rows, strict=True):
            check_execution_settings(config, row, plan, freshness="last_known_capped")
            profile = config["id"]
            selected = row["portfolio_selection"]
            members = {m["source_id"]: m for m in selected["end_selected"]}
            assert selected["cycle_step_counts"] == Counter(map(str, STEPS[profile]))
            for p, step in enumerate(STEPS[profile], 1):
                market_id = markets[p]["id"]
                member = members.pop(market_id)
                assert member["cycle_P"] == p and F(member["cycle_step_pct"]) == step
                expected = _ladder(step)
                assert executions.pop((profile, market_id)) == expected
                assert F(member["cycle_limit"]) == sum(expected) * F("1.002")
            assert not members
        assert not executions
    # Stop with nine different ladders posted and resume before the price gap.
    partial, resumed = tmp_path / "partial", tmp_path / "resumed"
    plan.update(
        selection_optimizations=True, stop_after_blocks=1, output_dir=str(partial / "engine")
    )
    run.engine_run(engine, plan, partial, expected_codes=(3,))
    resumed.mkdir()
    run.engine_run(engine, run.copy_checkpoint(engine, partial, resumed), resumed)
    for name in ("configurations.bin", "series.bin", "trades.jsonl"):
        shared = (tmp_path / "shared/engine" / name).read_bytes()
        assert (tmp_path / "direct/engine" / name).read_bytes() == shared
        assert (resumed / "engine" / name).read_bytes() == shared


@pytest.mark.parametrize("spacing", STEPS)
def test_broader_frozen_cycle_and_restart(engine: Path, tmp_path: Path, spacing: str) -> None:
    # At 01:00 the listing count changes while the initial ladder is resting.
    # Its first fill must keep P=1. The next cycle after SELL must use P=2.
    first, second = STEPS[spacing][:2]
    market = source(tmp_path / "prices", "gate", "A", [100, 100, 99 - first, 120], [0, 60, 61, 62])
    plan = _plan(tmp_path, [market], **dict(WIDE, spacing=spacing), wick_days=30, sigma_days=7)
    cfg = plan["configurations"][0]
    cfg.update(step_pct="10" if spacing == "wide" else "3", tp_pct="8")
    plan["selection_features"] = feature_file(
        tmp_path / "base.bin",
        [market],
        {market["id"]: [observation(0.3, pairs=p) for p in (1, 2)]},
    )
    _windows(tmp_path, plan, {}, bytes(24 * 16))
    row = _result(engine, plan, tmp_path / "full")
    check_restart(engine, tmp_path, plan, row, 2)
    purchase, sale = fills(tmp_path / "full")
    assert F(purchase["price"]) == 100 - first
    assert F(sale["price"]) == (100 - first) * F("1.08")
    (next_grid,) = row["portfolio_selection"]["end_selected"]
    assert next_grid["cycle_P"] == 2 and F(next_grid["cycle_step_pct"]) == second
