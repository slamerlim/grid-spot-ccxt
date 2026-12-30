"""Dated spot trading restrictions never settle a position or invent liquidity."""

import hashlib
import json
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as run
from tests.research.test_independent_minute_tp import MIN, independent
from tests.research.test_research_sweep_gap_policy import START, run_failure, source
from tests.research.test_single_daily import single_plan
from tests.research.test_sweep_limit_orders import trades
from tests.research.test_sweep_portfolio_selection import feature_file, observation, plan_for
from tests.research.test_token_unit_execution import event
from tests.research.test_tp_fast_replay import engine as engine
from tests.research.test_tp_fast_replay import recover


def calendar(
    market: dict[str, Any], mode: str = "block_all", block: int = 1, stop: int = 3, resume: int = 0
) -> dict[str, Any]:
    notice = dict(
        id=market["id"],
        sha256=market["sha256"],
        block_ms=START + block * MIN,
        stop_ms=START + stop * MIN,
        resume_ms=START + resume * MIN if resume else 0,
        evidence_sha256="e" * 64,
    )
    return dict(mode=mode, calendar_sha256="c" * 64, events=[notice])


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("block_all", [("A", F(100))]),
        ("block_entries", [("A", F(100)), ("A", F(90))]),
        ("stop_only", [("A", F(100)), ("A", F(90)), ("B", F(100))]),
    ],
)
def test_effective_minute_and_preexisting_buys(
    engine: Path, tmp_path: Path, mode: str, expected: list[tuple[str, F]]
) -> None:
    a = source(tmp_path / "in", "gate", "A", [100, 89, 89, 70, 200])
    b = source(tmp_path / "in", "gate", "B", [100, 100, 80, 120], [1, 2, 3, 4])
    cal = calendar(a, mode)
    cal["events"].extend(calendar(b)["events"])
    plan = dict(independent(tmp_path, [a, b]), delistings_v1=cal)
    summary = run.engine_run(engine, plan, tmp_path / "full")["summary"]
    digest = hashlib.sha256(
        json.dumps(cal, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    assert summary["delistings_v1"] == dict(
        count=2, mode=mode, calendar_sha256="c" * 64, sha256=digest
    )
    rows = trades(tmp_path / "full")
    assert all(t["side"] == "BUY" for t in rows)
    assert [(t["source_id"].split(":")[1].split("/")[0], F(t["price"])) for t in rows] == expected
    frame = summary["configurations"][0]
    assert F(frame["balances"]["total"]["quote_used"]) == 0
    assert F(frame["total"]["spent"]) == sum(price for _, price in expected)
    recover(engine, tmp_path, plan, frame, 2)


@pytest.mark.parametrize("target", ["2", "15"])
@pytest.mark.parametrize("resume", [0, 3])
def test_pending_exit_remains_open_after_stop(
    engine: Path, tmp_path: Path, target: str, resume: int
) -> None:
    a = source(tmp_path / "in", "gate", "A", [100, 103, 104, 500, 600])
    plan = dict(
        independent(tmp_path, [a], target), delistings_v1=calendar(a, stop=2, resume=resume)
    )
    frame = run.engine_run(engine, plan, tmp_path / "full")["summary"]["configurations"][0]
    assert [t["side"] for t in trades(tmp_path / "full")] == ["BUY"]
    assert F(frame["total"]["fees"]) == F("0.2")
    assert F(frame["total"]["spent"]) == 100
    assert F(frame["total"]["total_pnl"]) == F("2.8")
    balance = frame["balances"]["total"]
    assert F(balance["base_cost_free"]) == 103
    assert F(balance["base_cost_used"]) == F(balance["quote_used"]) == F(balance["rp_total"]) == 0
    (episode,) = frame["aggregate_cycles"]["tp_exit_episodes_v1"]
    assert episode["remaining"] == 1
    recover(engine, tmp_path, plan, frame, 4)


@pytest.mark.parametrize("mode", ["block_all", "block_entries"])
def test_tp_still_executes_but_no_reentry_before_stop(
    engine: Path, tmp_path: Path, mode: str
) -> None:
    a = source(tmp_path / "in", "gate", "A", [100, 103, 104, 100, 99])
    plan = dict(independent(tmp_path, [a]), delistings_v1=calendar(a, mode, stop=4))
    frame = run.engine_run(engine, plan, tmp_path / "full")["summary"]["configurations"][0]
    assert [(t["side"], F(t["price"])) for t in trades(tmp_path / "full")] == [
        ("BUY", F(100)),
        ("SELL", F(103)),
    ]
    assert F(frame["balances"]["total"]["quote_used"]) == F(frame["total"]["spent"]) == 0
    recover(engine, tmp_path, plan, frame, 3)


@pytest.mark.parametrize("resume", [2, 3])
def test_flat_pair_can_return_after_cancelled_notice_or_relisting(
    engine: Path, tmp_path: Path, resume: int
) -> None:
    a = source(tmp_path / "in", "gate", "A", [100] * 5)
    plan = dict(
        independent(tmp_path, [a]), delistings_v1=calendar(a, block=0, stop=2, resume=resume)
    )
    frame = run.engine_run(engine, plan, tmp_path / "full")["summary"]["configurations"][0]
    (buy,) = trades(tmp_path / "full")
    assert buy["timestamp_ms"] == START + resume * MIN
    recover(engine, tmp_path, plan, frame, 4)


def test_blocked_pair_yields_rank_before_selection(engine: Path, tmp_path: Path) -> None:
    a = source(tmp_path / "in", "gate", "A", [100] * 3)
    b = source(tmp_path / "in", "gate", "B", [100] * 3)
    f = feature_file(
        tmp_path / "features.bin",
        [a, b],
        {a["id"]: [observation(0.5)], b["id"]: [observation(0.2)]},
    )
    plan = dict(plan_for([a, b], tmp_path / "full", f), delistings_v1=calendar(a, block=0))
    frame = run.engine_run(engine, plan, tmp_path / "full")["summary"]["configurations"][0]
    assert [(t["side"], t["source_id"]) for t in trades(tmp_path / "full")] == [("BUY", b["id"])]
    recover(engine, tmp_path, plan, frame, 2)


def test_notice_after_last_pair_bar_cancels_entire_ladder(engine: Path, tmp_path: Path) -> None:
    a = source(tmp_path / "in", "gate", "A", [100, 100])
    f = feature_file(tmp_path / "features.bin", [a], {a["id"]: [observation(0.5)]})
    plan = dict(
        single_plan(tmp_path, a, f),
        end_ms=START + 10 * MIN,
        delistings_v1=calendar(a, block=2, stop=8),
    )
    plan["configurations"][0]["prepost_full_grid_v1"] = True
    frame = run.engine_run(engine, plan, tmp_path / "full")["summary"]["configurations"][0]
    assert F(frame["balances"]["total"]["quote_used"]) == 0
    assert F(frame["total"]["spent"]) == 100


@pytest.mark.parametrize("key", ["mode", "sha256", "id", "overlap", "timestamp", "evidence_sha256"])
def test_reject_malformed_or_unbound_calendar(engine: Path, tmp_path: Path, key: str) -> None:
    a = source(tmp_path / "in", "gate", "A", [100, 100])
    cal = calendar(a)
    row = cal["events"][0]
    if key == "overlap":
        cal["events"].append(dict(row, block_ms=START + 2 * MIN))
    elif key == "mode":
        cal["mode"] = "custom"
    elif key == "timestamp":
        row["block_ms"] += 1
    else:
        row[key] = {"sha256": "1" * 64, "id": "gate:B/USDT", "evidence_sha256": "x" * 64}[key]
    run_failure(engine, dict(independent(tmp_path, [a]), delistings_v1=cal), tmp_path / "full")


def test_repeated_windows_from_preperiod_and_missing_price(engine: Path, tmp_path: Path) -> None:
    a = source(tmp_path / "in", "gate", "A", [100, 100, 100, 80, 999], [0, 1, 2, 3, 6])
    b = source(tmp_path / "in", "gate", "B", [100] * 8)
    cal = calendar(a, block=-3, stop=-2, resume=2)
    cal["events"].extend(calendar(a, block=3, stop=4)["events"])
    plan = dict(independent(tmp_path, [a, b]), delistings_v1=cal)
    frame = run.engine_run(engine, plan, tmp_path / "full")["summary"]["configurations"][0]
    assert [
        (t["side"], t["timestamp_ms"])
        for t in trades(tmp_path / "full")
        if t["source_id"] == a["id"]
    ] == [("BUY", START + 2 * MIN)]
    assert F(frame["total"]["spent"]) == 200
    assert F(frame["balances"]["total"]["quote_used"]) == 90
    assert F(frame["balances"]["total"]["base_cost_free"]) == 80
    recover(engine, tmp_path, plan, frame, 5)


def test_delisted_inventory_keeps_its_asset_lock(engine: Path, tmp_path: Path) -> None:
    a = source(tmp_path / "in", "bingx", "A", [100, 100, 100, 200], [0, 1, 60, 61])
    b = source(tmp_path / "in", "gate", "A", [100, 100, 100, 100], [0, 1, 60, 61])
    c = source(tmp_path / "in", "gate", "C", [100, 100, 100, 100], [0, 1, 60, 61])
    f = feature_file(
        tmp_path / "features.bin",
        [a, b, c],
        {
            x["id"]: [observation(score)] * 2
            for x, score in zip([a, b, c], [0.5, 0.4, 0.3], strict=True)
        },
    )
    plan = dict(plan_for([a, b, c], tmp_path / "full", f), delistings_v1=calendar(a, stop=1))
    frame = run.engine_run(engine, plan, tmp_path / "full")["summary"]["configurations"][0]
    assert [t["source_id"] for t in trades(tmp_path / "full")] == [a["id"], c["id"]]
    assert F(frame["total"]["spent"]) == 200
    recover(engine, tmp_path, plan, frame, 2)


def test_precomputed_ranking_matches_direct_scan(engine: Path, tmp_path: Path) -> None:
    # Above 256 sources the optimized engine short-circuits a pre-sorted list.
    # A prohibited high scorer must not occupy one of the first two seats.
    markets = [source(tmp_path / "in", "gate", f"M{i:03}", [100, 102, 70, 100]) for i in range(257)]
    f = feature_file(
        tmp_path / "features.bin",
        markets,
        {m["id"]: [observation(1 - i / 300)] for i, m in enumerate(markets)},
    )
    plan = plan_for(markets, tmp_path / "full", f, top_k=2, score="protected")
    plan["configurations"][0]["portfolio_selection_v1"]["one_per_venue"] = True
    plan.update(
        balance_statistics="daily",
        wide_control_risk_v1=True,
        block_bytes=256 * 1024,
        max_timestamp_groups=4,
        delistings_v1=calendar(markets[0], block=0),
    )
    plan["delistings_v1"]["events"].extend(calendar(markets[1], stop=2)["events"])
    fast = run.engine_run(engine, plan, tmp_path / "full")["summary"]["configurations"][0]
    plain = tmp_path / "plain"
    slow = run.engine_run(
        engine, dict(plan, output_dir=str(plain / "engine"), selection_optimizations=False), plain
    )["summary"]["configurations"][0]
    assert [r["source_id"] for r in trades(plain)[:2]] == [markets[1]["id"], markets[2]["id"]]
    assert fast == slow
    assert trades(tmp_path / "full") == trades(plain)


def test_cannot_reuse_checkpoint_with_other_calendar(engine: Path, tmp_path: Path) -> None:
    a = source(tmp_path / "in", "gate", "A", [100, 99, 100, 103])
    plan = dict(
        independent(tmp_path, [a]),
        delistings_v1=calendar(a),
        stop_after_blocks=2,
        checkpoint_seconds=0,
    )
    run.engine_run(engine, plan, tmp_path / "full", expected_codes=(3,))
    resumed = tmp_path / "resumed"
    resumed.mkdir()
    altered = run.copy_checkpoint(engine, tmp_path / "full", resumed)
    altered["delistings_v1"]["events"][0]["evidence_sha256"] = "f" * 64
    assert "checkpoint plan or executable mismatch" in run_failure(engine, altered, resumed)


@pytest.mark.parametrize("price,signals", [(116, 0), (106, 1)])
def test_global_threshold_sees_zero_proceeds_but_needs_a_tradable_member(
    engine: Path, tmp_path: Path, price: int, signals: int
) -> None:
    a = source(tmp_path / "in", "gate", "A", [1, 500, 600])
    b = source(tmp_path / "in", "gate", "B", [100, price, price + 1])
    # B at 116 executes its individual SELL before the common signal.
    # At 106 it remains a real member, covering the missing proceeds from A.
    cal = calendar(a, stop=1)
    cal["events"].extend(calendar(b, stop=5)["events"])
    plan = dict(independent(tmp_path, [a, b]), delistings_v1=cal)
    frame = run.engine_run(engine, plan, tmp_path / "full")["summary"]["configurations"][0]
    assert len(frame["aggregate_cycles"]["tp_exit_episodes_v1"]) == signals
    assert F(frame["total"]["spent"]) == 1
    assert [t["source_id"] for t in trades(tmp_path / "full") if t["side"] == "SELL"] == [b["id"]]
    recover(engine, tmp_path, plan, frame, 2)


def test_relisted_asset_cannot_convert_predecessor_quantity(engine: Path, tmp_path: Path) -> None:
    a = source(tmp_path / "in", "gate", "A", [100, 100, 1000, 1100], [0, 1, 3, 4])
    plan = dict(
        independent(tmp_path, [a]),
        delistings_v1=calendar(a, stop=1, resume=3),
        token_units_v1=[event(a, old=10)],
    )
    frame = run.engine_run(engine, plan, tmp_path / "full")["summary"]["configurations"][0]
    assert [t["side"] for t in trades(tmp_path / "full")] == ["BUY"]
    assert F(frame["total"]["spent"]) == 100
    assert F(frame["balances"]["total"]["base_cost_free"]) == 100
    assert not frame.get("token_units_v1")
    recover(engine, tmp_path, plan, frame, 3)
