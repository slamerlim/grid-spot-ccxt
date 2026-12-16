"""Exit fills, original-position ownership and aged individual TP on actual native plans."""

import hashlib
import os
import struct
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as run
from tests.research.test_research_sweep_gap_policy import START, run_failure, source
from tests.research.test_sweep_limit_orders import plan_for, trades


@pytest.fixture
def engine() -> Path:
    path = os.environ.get("GRID_SWEEP_TEST_BINARY")
    if not path:
        pytest.skip("set GRID_SWEEP_TEST_BINARY to the offline engine")
    return Path(path)


def recover(engine: Path, root: Path, plan: dict[str, Any], frame: Any, blocks: int) -> None:
    stop, resumed = root / "stop", root / "resumed"
    run.engine_run(
        engine,
        dict(plan, output_dir=str(stop / "engine"), stop_after_blocks=blocks),
        stop,
        expected_codes=(3,),
    )
    resumed.mkdir()
    result = run.engine_run(engine, run.copy_checkpoint(engine, stop, resumed), resumed)
    assert result["summary"]["configurations"][0] == frame
    assert trades(resumed) == trades(root / "full")


@pytest.mark.parametrize(("order", "phase"), [("OHLC", 3), ("OLHC", 2)])
def test_reprice_in_same_bar_after_old_order_and_equal_quotes(
    tmp_path: Path, engine: Path, order: str, phase: int
) -> None:
    d = tmp_path / "full"
    a = source(tmp_path / "src", "bingx", "A", [100, 100, 100, 99])
    p = Path(a["path"])
    raw = bytearray(p.read_bytes())
    struct.pack_into("<ffff", raw, 2 * 24 + 8, 100, 100, 98, 99)
    p.write_bytes(raw)
    a["sha256"] = hashlib.sha256(raw).hexdigest()
    b = source(tmp_path / "src", "bingx", "B", [100, 106, 107, 107])
    plan = dict(
        plan_for([a, b], d, "2", "15"),
        intraminute_order_v1=order,
        reprice_sell_on_scope_tp_v1=True,
        reprice_on_each_observation_v1=True,
        record_exit_episodes_v1=True,
        record_tp_sell_wait_v1=True,
    )
    frame = run.engine_run(engine, plan, d)["summary"]["configurations"][0]
    [sale] = [e for e in trades(d) if e["side"] == "SELL" and e["source_id"] == a["id"]]
    assert (F(sale["price"]), sale["timestamp_ms"]) == (F(98), START + 120000 + phase * 1000)
    cyc = frame["aggregate_cycles"]
    [ep] = cyc["tp_exit_episodes_v1"]
    assert ep == dict(
        scope="bingx",
        start_ms=START + 60000,
        original=2,
        remaining=0,
        remaining_spent="0/1",
        last_fill_ms=sale["timestamp_ms"],
    )
    assert cyc["tp_sell_wait_v1"]["total"]["periodic_replacements"] == 1
    recover(engine, tmp_path, plan, frame, 2)


def test_takeover_keeps_both_original_cohorts_and_censors_at_eof(
    tmp_path: Path, engine: Path
) -> None:
    a = source(tmp_path / "src", "bingx", "A", [100, 103, 102])
    b = source(tmp_path / "src", "gate", "B", [100, 98, 110, 110, 112])
    d = tmp_path / "full"
    plan = dict(
        plan_for([a, b], d, "2", "4"),
        reprice_sell_on_scope_tp_v1=True,
        reprice_on_each_observation_v1=True,
        record_exit_episodes_v1=True,
        release_closed_pairs_on_global_tp_v1=True,
        release_closed_pairs_on_venue_tp_v1=True,
        start_ms=START,
        end_ms=START + 6 * 60000,
    )
    frame = run.engine_run(engine, plan, d)["summary"]["configurations"][0]
    v, g = frame["aggregate_cycles"]["tp_exit_episodes_v1"]
    assert (v["scope"], v["start_ms"], v["original"], v["remaining"], v["last_fill_ms"]) == (
        "bingx",
        START + 60000,
        1,
        1,
        None,
    )
    assert (g["scope"], g["start_ms"], g["original"], g["remaining"], g["last_fill_ms"]) == (
        "total",
        START + 120000,
        2,
        1,
        START + 240000,
    )
    assert F(g["remaining_spent"]) == F(v["remaining_spent"]) == 100
    recover(engine, tmp_path, plan, frame, 3)


@pytest.mark.parametrize("offset", [0, 3])
def test_age_from_first_buy_survives_dca_and_resets_after_sell(
    tmp_path: Path, engine: Path, offset: int
) -> None:
    day = 1440
    minutes = [0, 15 * day, 29 * day, (30 + offset) * day, 34 * day, 35 * day, 36 * day]
    a = source(tmp_path / "src", "gate", "A", [100, 89, 100, 100, 88, 94, 98], minutes)
    d = tmp_path / "full"
    plan = plan_for([a], d)
    cfg = dict(
        plan["configurations"][0],
        tp_pct="8",
        global_tp_pct=None,
        exchange_tp_pct=None,
        holding_tp_cap_v1=dict(days=30, tp_half=8),
    )
    plan.update(configurations=[cfg], start_ms=START, end_ms=START + (minutes[-1] + 1) * 60000)
    frame = run.engine_run(engine, plan, d)["summary"]["configurations"][0]
    sold = [e for e in trades(d) if e["side"] == "SELL"]
    assert [(F(e["price"]), e["timestamp_ms"]) for e in sold] == [
        (F("98.80"), START + minutes[3] * 60000 + 1000),
        (F("96.04"), START + minutes[-1] * 60000),
    ]
    assert frame["holding_tp_counts"] == [1, 1]
    recover(engine, tmp_path, plan, frame, 3)


def test_no_combined_clock_and_observation_review(tmp_path: Path, engine: Path) -> None:
    m = source(tmp_path / "in", "gate", "A", [100, 100])
    p = dict(
        plan_for([m], tmp_path),
        reprice_sell_on_scope_tp_v1=True,
        reprice_on_each_observation_v1=True,
        pending_sell_reprice_minutes_v1=1,
    )
    assert "exclusive" in run_failure(engine, p, tmp_path / "bad").lower()


@pytest.mark.parametrize(("path", "sale"), [([100, 110], 108), ([100, 100, 89, 100], F("98.8"))])
def test_old_sell_has_priority_and_dca_retains_mature_cap(
    engine: Path, tmp_path: Path, path: list[int], sale: F | int
) -> None:
    minutes = [0, 30 * 1440, 31 * 1440, 32 * 1440][: len(path)]
    src = source(tmp_path / "src", "gate", "A", path, minutes)
    work = tmp_path / "full"
    plan = plan_for([src], work)
    plan["configurations"][0].update(
        tp_pct="8",
        global_tp_pct=None,
        exchange_tp_pct=None,
        holding_tp_cap_v1=dict(days=30, tp_half=8),
    )
    result = run.engine_run(engine, plan, work)["summary"]["configurations"][0]
    [sold] = [e for e in trades(work) if e["side"] == "SELL"]
    assert F(sold["price"]) == sale and sold["timestamp_ms"] == START + minutes[-1] * 60000
    assert result["holding_tp_counts"] == ([0, 0] if len(path) == 2 else [1, 1])


@pytest.mark.parametrize(("min_cost", "price", "minute"), [("0", 99, 5), ("100", 100, 7)])
def test_replacement_rounds_up_respects_minimum_and_waits_at_equality(
    tmp_path: Path, engine: Path, min_cost: str, price: int, minute: int
) -> None:
    raw = tmp_path / "sources"
    a = source(raw, "gate", "A", [100, 100, 98.125, 98.5, 99, 99.125, 100, 100.25])
    a["rules"].update(price_tick="1", min_cost=min_cost)
    b = source(raw, "gate", "B", [100, 106, 107, 107, 107, 107, 107, 107])
    work = tmp_path / "full"
    plan = dict(
        plan_for([a, b], work, "2", "15"),
        reprice_sell_on_scope_tp_v1=True,
        reprice_on_each_observation_v1=True,
        record_tp_sell_wait_v1=True,
    )
    frame = run.engine_run(engine, plan, work)["summary"]["configurations"][0]
    sells = [e for e in trades(work) if e["side"] == "SELL" and e["source_id"] == a["id"]]
    assert len(sells) == 1
    assert F(sells[0]["price"]) == F(price) and sells[0]["timestamp_ms"] == START + minute * 60000
    assert frame["aggregate_cycles"]["tp_sell_wait_v1"]["total"]["periodic_replacements"] == int(
        min_cost == "0"
    )


def test_reopened_positions_excluded_from_original_global_exit(
    tmp_path: Path, engine: Path
) -> None:
    raw = tmp_path / "src"
    a = source(raw, "bingx", "A", [100, 100, 95, 95, 95, 101, 101])
    b = source(raw, "gate", "B", [100, 106, 107, 112, 113, 100, 100])
    c = source(raw, "gate", "C", [100, 104, 105, 100, 100], [2, 3, 4, 5, 6])
    d = source(raw, "bingx", "D", [100, 100, 100, 100, 100], [2, 3, 4, 5, 6])
    work = tmp_path / "full"
    plan = dict(
        plan_for([a, d, b, c], work, venue_tp="2"),
        release_closed_pairs_on_global_tp_v1=True,
        record_exit_episodes_v1=True,
    )
    frame = run.engine_run(engine, plan, work)["summary"]["configurations"][0]
    events = trades(work)
    assert any(
        e["source_id"] == b["id"]
        and e["side"] == "BUY"
        and START + 120000 < e["timestamp_ms"] < START + 300000
        for e in events
    )
    [first] = [
        e
        for e in frame["aggregate_cycles"]["tp_exit_episodes_v1"]
        if e["scope"] == "total" and e["start_ms"] == START + 60000
    ]
    assert (
        first["original"] == 2
        and first["remaining"] == 0
        and first["last_fill_ms"] == START + 300000
    )
