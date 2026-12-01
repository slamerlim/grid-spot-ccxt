"""LIMIT execution is verified from trades, not just ending balances."""

import json
import os
import struct
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as runner

from .test_research_sweep_gap_policy import START, configurations, source


@pytest.fixture
def binary() -> Path:
    value = os.environ.get("GRID_SWEEP_TEST_BINARY")
    if not value:
        pytest.skip("set GRID_SWEEP_TEST_BINARY to the compiled offline engine")
    return Path(value)


def plan_for(
    sources: list[dict[str, Any]],
    directory: Path,
    venue_tp: str | None = None,
    global_tp: str = "2",
) -> dict[str, Any]:
    config = dict(configurations()[0], global_tp_pct=global_tp, exchange_tp_pct=venue_tp)
    plan = runner.make_plan(sources, directory / "engine", "validation", configurations=[config])
    return dict(
        plan,
        matrix_kind="aggregate_tp_v1",
        statistics_mode="monthly_v1",
        balance_statistics="hourly",
        execution_model="limit_orders_v1",
        chart_mode="on_demand",
        trace=True,
        max_timestamp_groups=1,
    )


def trades(directory: Path) -> list[dict[str, Any]]:
    return [
        json.loads(row) for row in (directory / "engine/trades.jsonl").read_bytes().splitlines()
    ]


@pytest.mark.parametrize("crosses", [False, True])
def test_tick_seed_exit_minimum_equality_and_open_remainder(
    tmp_path: Path, binary: Path, crosses: bool
) -> None:
    prices = [5, 4.8, 5, 5.25 if crosses else 5]
    loser = source(tmp_path / "prices", "bingx", "A", prices)
    loser["rules"]["min_cost"] = "5"
    winner = source(tmp_path / "prices", "gate", "B", [100.003, 105, 106, 106])
    directory = tmp_path / "full"
    plan = plan_for([loser, winner], directory)
    result = runner.engine_run(binary, plan, directory)["summary"]
    assert result["execution_model"] == "limit_orders_v1"
    rows = trades(directory)
    seed = next(r for r in rows if r["source_id"] == winner["id"])
    assert F(seed["price"]) == F("100.01")
    assert F(seed["fee"]) == F("100.01") / 500
    other_sale = next(r for r in rows if r["source_id"] == winner["id"] and r["side"] == "SELL")
    assert (other_sale["timestamp_ms"], F(other_sale["price"])) == (START + 120_000, F(105))
    state = result["configurations"][0]["aggregate_cycles"]["global"]
    sales = [r for r in rows if r["source_id"] == loser["id"] and r["side"] == "SELL"]
    if crosses:
        assert len(sales) == 1
        assert F(sales[0]["price"]) == 5
        assert sales[0]["timestamp_ms"] == sales[0]["quote_timestamp_ms"] == START + 180_000
        assert state["completed_count"] == 1
    else:
        assert not sales and state["exiting"] and state["open_positions"] == 1
        total = result["configurations"][0]["balances"]["total"]
        assert F(total["base_cost_used"]) == 5 and F(total["base_cost_free"]) == 0


def test_global_adopts_original_venue_limit_and_restores_pending_exit(
    tmp_path: Path, binary: Path
) -> None:
    # Venue A exits at 103, then falls to 102. At that point B lifts the whole
    # portfolio over +4%. A must retain 103, even after global takeover.
    a = source(tmp_path / "prices", "bingx", "A", [100, 103, 102, 103, 104, 104])
    b = source(tmp_path / "prices", "gate", "B", [100, 98, 110, 110, 110, 112])
    directory = tmp_path / "full"
    plan = plan_for([a, b], directory, venue_tp="2", global_tp="4")
    result = runner.engine_run(binary, plan, directory)["summary"]["configurations"]
    sales = [r for r in trades(directory) if r["side"] == "SELL"]
    assert [(x["source_id"], F(x["price"]), x["timestamp_ms"], x["exit_scope"]) for x in sales] == [
        (a["id"], F(103), START + 240_000, "global"),
        (b["id"], F(110), START + 300_000, "global"),
    ]
    paused = tmp_path / "paused"
    paused_plan = dict(plan, output_dir=str(paused / "engine"), stop_after_blocks=3)
    runner.engine_run(binary, paused_plan, paused, expected_codes=(3,))
    checkpoint = json.loads((paused / "engine/checkpoint.latest.json").read_bytes())
    state = checkpoint["configurations"][0]
    assert state["aggregate_cycles"]["global"]["exiting"]
    assert [(F(p["sell"]), F(p["accepted_sell_lots"])) for p in state["pairs"]] == [
        (F(103), F(1)),
        (F(110), F(1)),
    ]
    resumed = tmp_path / "resumed"
    resumed.mkdir()
    restored = runner.copy_checkpoint(binary, paused, resumed)
    assert runner.engine_run(binary, restored, resumed)["summary"]["configurations"] == result
    for name in ("trades.jsonl", "pairs.jsonl", "series.bin"):
        assert (resumed / "engine" / name).read_bytes() == (
            directory / "engine" / name
        ).read_bytes()


def test_next_phase_of_same_minute_can_fill_aggregate_order(tmp_path: Path, binary: Path) -> None:
    market = source(tmp_path / "prices", "okx", "A", [100, 105])
    path = Path(market["path"])
    with path.open("r+b") as stream:
        stream.seek(24)
        stream.write(struct.pack("<q4f", START + 60_000, 105, 108, 104, 106))
    market["sha256"] = runner.sha256(path)
    directory = tmp_path / "full"
    runner.engine_run(binary, plan_for([market], directory), directory)
    rows = trades(directory)
    assert [(r["side"], F(r["price"]), r["timestamp_ms"]) for r in rows] == [
        ("BUY", F(100), START),
        ("SELL", F(105), START + 61_000),
        ("BUY", F(104), START + 62_000),
    ]
