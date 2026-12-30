"""Offline strict single-book LIMIT replay and funded-order evidence."""

import json
import subprocess
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as runner
from scripts.research_sweep_binary import engine_results
from scripts.results_viewer_jobs import _raw_frames

from .test_research_sweep_gap_policy import START, run_failure, source
from .test_sweep_portfolio_selection import binary as fixture_binary  # noqa: F401
from .test_sweep_portfolio_selection import (
    feature_file,
    observation,
    plan_for,
    prepare_feature_plan,
)


def single_plan(tmp_path: Path, market: dict[str, Any], feature: dict[str, Any]) -> dict[str, Any]:
    job = plan_for([market], tmp_path / "full", feature, top_k=20, score="protected")
    job.update(
        balance_statistics="daily",
        buy_age_tp_study_v1=True,
        grid_buy_policy_v2="skip",
        single_daily_v1=True,
        release_closed_pairs_on_global_tp_v1=True,
    )
    job["configurations"][0].update(
        step_pct="5",
        tp_pct="8",
        exchange_tp_pct="5",
        global_tp_pct="2",
        grid_depth_pct="60",
        record_portfolio_phases_v1=True,
    )
    return job


@pytest.mark.parametrize("observed", [False, True])
def test_single_daily_quarter_hour_without_age(
    tmp_path: Path, request: pytest.FixtureRequest, observed: bool
) -> None:
    binary = request.getfixturevalue("fixture_binary")
    warmup = 30 * 1440
    prices = [100 + (i // 15) % 2 for i in range(warmup)]
    prices.extend([100, 99, 95, 70, 120, 130])
    market = source(tmp_path / "prices", "gate", "A", prices)
    path, _ = prepare_feature_plan(tmp_path / "features", [market], 1)
    start = START + warmup * 60_000
    feature = json.loads(path.read_bytes())
    feature.update(
        schema="grid-portfolio-selection-features-v2",
        bar_minutes=15,
        end_ms=start + 15 * 60_000,
        observed_bars_v1=observed,
    )
    runner.write_json(path, feature)
    done = subprocess.run(
        [binary, "selection-features", path], capture_output=True, check=True, timeout=30
    )
    plan = single_plan(tmp_path, market, {"parts": json.loads(done.stdout)["parts"]})
    plan.update(
        start_ms=start,
        selection_review_minutes=15,
        observed_bars_v1=observed,
        result_output="framed_msgpack_v1",
        threads=2,
    )
    plain = plan["configurations"][0]
    seats = dict(plain["portfolio_selection_v1"], one_per_venue=True)
    plan["configurations"].append(dict(plain, id="seats", portfolio_selection_v1=seats))
    work = tmp_path / "full"
    summary = runner.engine_run(binary, plan, work)["summary"]
    assert summary["single_daily_v1"] is True
    assert summary["selection_bar_minutes"] == summary["selection_review_minutes"] == 15
    rows = list(engine_results(work / "engine", summary))
    assert len(rows) == 2
    frames = list(_raw_frames(work / "engine/series.bin"))
    assert not any(x["kind"] == "joint_slice_v1" for x in frames)
    for row in rows:
        assert row["single_daily_v1"] is True and row["grid_buy_policy_v2"] == "skip"
        assert "addition_age_v1" not in row and "rank_exit_v1" not in row
        assert any(x["kind"] == "balance_day_v1" and x["config_id"] == row["id"] for x in frames)
        phases = [
            x for x in frames if x["kind"] == "portfolio_phase_v1" and x["config_id"] == row["id"]
        ]
        assert [x["audit"][0][0] for x in phases[:2]] == ["seed", "grid"]
        assert all(len(x["audit"]) == len(x["fills"]) == 1 for x in phases)
        # Equality at 95 does not fill. Crossing several levels only fills the funded one.
        assert phases[1]["at"] == start + 3 * 60_000
        assert F(phases[1]["fills"][0][2]) == 95
        # The seed immediately funds the first lower order.
        assert phases[1]["audit"][0][6] == start
        assert F(phases[1]["audit"][0][7]) == 100
        assert "delay_buy_1m_v1" not in row
    paused = tmp_path / "paused"
    stopped = dict(plan, output_dir=str(paused / "engine"), stop_after_blocks=2)
    runner.engine_run(binary, stopped, paused, expected_codes=(3,))
    restored = tmp_path / "resumed"
    restored.mkdir()
    continuation = runner.copy_checkpoint(binary, paused, restored)
    resumed = runner.engine_run(binary, continuation, restored)["summary"]
    assert list(engine_results(restored / "engine", resumed)) == rows
    for name in ("series.bin", "trades.jsonl", "configurations.bin"):
        assert (work / "engine" / name).read_bytes() == (restored / "engine" / name).read_bytes()


def test_single_daily_requires_strict_audit(tmp_path: Path, request: pytest.FixtureRequest) -> None:
    binary = request.getfixturevalue("fixture_binary")
    market = source(tmp_path / "prices", "gate", "A", [100, 99, 70])
    feature = feature_file(tmp_path / "cache.bin", [market], {market["id"]: [observation(0.3)]})
    plan = single_plan(tmp_path, market, feature)
    config = plan["configurations"][0]
    without_flag = plan.copy()
    del without_flag["single_daily_v1"]
    no_phases = config.copy()
    del no_phases["record_portfolio_phases_v1"]
    for i, invalid in enumerate(
        [
            without_flag,
            # Joint studies still require an explicit age limit and BUY cancellation.
            dict(
                without_flag,
                joint_daily_v1=[[0, 1]],
                configurations=[config, dict(config, id="second", step_pct="4")],
            ),
            dict(plan, single_daily_v1=False),
            dict(plan, grid_buy_policy_v2="wait"),
            dict(plan, delay_buy_1m_v1=True),
            dict(plan, configurations=[dict(config, delay_buy_1m_v1=True)]),
            dict(plan, joint_daily_v1=[[0, 1]]),
            dict(plan, shared_joint_right_v1=True),
            dict(plan, balance_statistics="summary"),
            dict(plan, configurations=[no_phases]),
            dict(
                plan,
                configurations=[dict(config, addition_age_v1={"days": 30, "resting_buy": "keep"})],
            ),
        ]
    ):
        work = tmp_path / str(i)
        assert run_failure(binary, dict(invalid, output_dir=str(work / "engine")), work)
