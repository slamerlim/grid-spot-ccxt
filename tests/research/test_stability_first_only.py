"""A first BUY funds one position until SELL, independently for each configuration."""

import json
import subprocess
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as run
from scripts.research_sweep_binary import engine_results
from scripts.stability_families import CONTROLS
from tests.research.test_research_sweep_gap_policy import START, run_failure, source
from tests.research.test_single_daily import single_plan
from tests.research.test_sweep_limit_orders import trades
from tests.research.test_sweep_portfolio_selection import prepare_feature_plan
from tests.research.test_tp_fast_replay import engine as engine

Row = dict[str, Any]
# Measured on build-independent/grid_backtest (SHA-256 220577fe178c701c…) without the flag.
CONTROL_HASH = {
    "N01": "794bbc63130668ad174a37a74cfbf9f6147d4f39bd2fa0e95b098e2ed17a6e89",
    "N02": "d27e26586b8f684d9ba8347c5eefecd0dd76060c129ba2831947cba034ea4173",
    "N06": "69d8e1f8068abd29a7fb45016aa9c6b7b24fe85359d197b6ca270cc5fc1d845c",
    "P12": "f2ab6e1cf08f5099efd19ed16e29040ee0f50d766d5034058f0209980db67e7a",
}


def _plan(engine: Path, root: Path, key: str, prices: list[int]) -> Row:
    arm = CONTROLS[key]
    bar = 30 if arm.group == "standard" else 15
    warm = 30 * 1440
    start = START + warm * 60_000
    history = [100 + (i // bar) % 2 for i in range(warm)]
    market = source(root / "prices", "gate", "A", history + prices)
    path, _ = prepare_feature_plan(root / "features", [market], 1)
    run.write_json(
        path,
        dict(
            json.loads(path.read_bytes()),
            schema="grid-portfolio-selection-features-v2",
            bar_minutes=bar,
            end_ms=start + bar * 60_000,
            observed_bars_v1=True,
        ),
    )
    done = subprocess.run(
        [engine, "selection-features", path], capture_output=True, check=True, timeout=30
    )
    plan = single_plan(root, market, {"parts": json.loads(done.stdout)["parts"]})
    control = arm.config()
    first = dict(control, id=control["id"] + "-first", first_buy_only_v1=True)
    plan.update(
        start_ms=start,
        configurations=[control, first],
        selection_review_minutes=60 if bar == 30 else arm.review,
        observed_bars_v1=True,
        result_output="framed_msgpack_v1",
        threads=2,
        release_closed_pairs_on_venue_tp_v1=True,
        reprice_sell_on_scope_tp_v1=True,
        reprice_sell_on_new_minute_v1=True,
        record_exit_episodes_v1=True,
        record_tp_sell_wait_v1=True,
    )
    return plan


def _results(engine: Path, plan: Row, folder: Path) -> list[Row]:
    summary = run.engine_run(engine, plan, folder)["summary"]
    return list(engine_results(folder / "engine", summary))


@pytest.mark.parametrize("key", CONTROL_HASH)
def test_first_only_reserves_nothing_for_grid(engine: Path, tmp_path: Path, key: str) -> None:
    plan = _plan(engine, tmp_path, key, [100, 99])
    control, first = _results(engine, plan, tmp_path / "full")
    assert "first_buy_only_v1" not in control and first["first_buy_only_v1"] is True
    assert control["total"]["buy_count"] == first["total"]["buy_count"] == 1
    normal = control["balances"]["total"]
    single = first["balances"]["total"]
    assert F(normal["spent"]) == F(single["spent"]) == 100
    assert F(normal["quote_used"]) == 100 - F(plan["configurations"][0]["step_pct"])
    assert F(single["quote_used"]) == 0
    assert F(single["capital"]) == F("100.2")  # One minimum lot plus its BUY fee.


@pytest.mark.parametrize("key", CONTROL_HASH)
def test_first_only_reopens_after_sell_and_resumes(engine: Path, tmp_path: Path, key: str) -> None:
    plan = _plan(engine, tmp_path, key, [100, 99, 93, 92, 87, 86, 88, 103, 104, 110, 109, 98, 97])
    # The frozen control hashes include a grid reset after the last individual SELL.
    plan["configurations"][0]["empty_reset_control_v1"] = True
    full = tmp_path / "full"
    control, first = _results(engine, plan, full)
    assert control["trade_hash"] == CONTROL_HASH[key]
    assert control["total"]["buy_count"] == 4
    fills = [t for t in trades(full) if t["config_id"] == first["id"]]
    assert [t["side"] for t in fills] == ["BUY", "SELL", "BUY"]
    assert all(F(t["quantity"]) == 1 for t in fills)
    # The global TP at 103 posts a SELL. Only the next minute's 104 fills it.
    assert [F(t["price"]) for t in fills] == [100, 103, 104]
    assert fills[1]["timestamp_ms"] == plan["start_ms"] + 8 * 60_000
    assert fills[1]["timestamp_ms"] < fills[2]["timestamp_ms"]
    assert F(first["balances"]["total"]["spent"]) == F(fills[2]["cost"])

    # Stop while the first lot is open, ahead of both potential additions.
    paused = tmp_path / "paused"
    stop = dict(plan, output_dir=str(paused / "engine"), stop_after_blocks=2)
    run.engine_run(engine, stop, paused, expected_codes=(3,))
    resumed = tmp_path / "resumed"
    resumed.mkdir()
    restore = run.copy_checkpoint(engine, paused, resumed)
    assert _results(engine, restore, resumed) == [control, first]
    for file in ("trades.jsonl", "series.bin", "configurations.bin"):
        assert (resumed / "engine" / file).read_bytes() == (full / "engine" / file).read_bytes()

    # A switched mode must not resume a checkpoint under the old configuration IDs.
    changed = tmp_path / "changed"
    changed.mkdir()
    other = run.copy_checkpoint(engine, paused, changed)
    left, right = other["configurations"]
    left["first_buy_only_v1"] = right.pop("first_buy_only_v1")
    assert run_failure(engine, other, changed)


def test_first_only_rejects_invalid_flags_and_conflicts(engine: Path, tmp_path: Path) -> None:
    plan = _plan(engine, tmp_path, "N01", [100, 99, 93])
    first = plan["configurations"][1]
    ordinary = first.copy()
    del ordinary["independent_minute_tp_cycles_v1"]
    for i, cfg in enumerate(
        (
            dict(first, first_buy_only_v1=False),
            dict(first, first_buy_only_v1=1),
            dict(first, first_buy_only_v1="true"),
            dict(first, max_additions_v1=3),
            dict(first, resting_grid_buys_v1=2),
            dict(first, young_five_buys_v1=True),
            ordinary,
        )
    ):
        folder = tmp_path / str(i)
        invalid = dict(plan, configurations=[cfg], output_dir=str(folder / "engine"))
        assert run_failure(engine, invalid, folder)
