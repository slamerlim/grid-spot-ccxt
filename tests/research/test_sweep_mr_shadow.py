"""End-to-end, invented LIMIT scenarios for listing steps and calendar exits."""

import hashlib
import struct
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as runner
from scripts.leader_execution_audit import _check_mr
from scripts.mr_wicks import audit_wicks
from scripts.research_sweep_binary import engine_results
from scripts.stability_metrics import _scientific_hash

from .test_delist_execution import calendar
from .test_leader_prepost import _result
from .test_market_rule_execution import check_restart
from .test_research_sweep_gap_policy import START, run_failure, source
from .test_research_sweep_gap_policy import engine as engine
from .test_stability_ladder import MINUTE, fills, phases
from .test_sweep_mr_density_floor import _case
from .test_sweep_mr_ranked_funding import _funded
from .test_sweep_mr_windows import _windows
from .test_sweep_portfolio_selection import feature_file, observation

Row = dict[str, Any]


def _flags(root: Path, plan: Row, flags: bytes) -> None:
    path = root / "shadow.bin"
    ids = "".join(s["id"] + "\n" for s in plan["sources"])
    path.write_bytes(b"GRIDSHD1" + hashlib.sha256(ids.encode()).hexdigest().encode() + flags)
    plan["shadow_flags_v1"] = dict(
        path=str(path), sha256=runner.sha256(path), start_ms=START, end_ms=START + 60 * MINUTE
    )


@pytest.mark.parametrize("paths", range(1, 8))
@pytest.mark.parametrize("tp,expected", [(6, "86.50"), (8, "88.13")])
def test_listing_ladder_has_fixed_sell(
    engine: Path, tmp_path: Path, paths: int, tp: int, expected: str
) -> None:
    step = 10 - paths
    anchor = 81.604 / (1 - step / 100)
    plan = _case(tmp_path, [anchor, 81, 90], [0, 1, 2], 0, b"", paths)
    cfg = plan["configurations"][0]
    cfg["mr_v1"]["spacing"] = "narrow9"
    cfg["tp_pct"] = str(tp)
    row = _result(engine, plan, tmp_path / "full")
    _check_mr(cfg, row, plan)
    buy, sell = fills(tmp_path / "full")
    assert F(buy["price"]) == F("81.6") and F(sell["price"]) == F(expected)
    assert row["portfolio_selection"]["cycle_step_counts"][str(step)] >= 1


def test_guards_shared_and_direct(engine: Path, tmp_path: Path) -> None:
    markets = [source(tmp_path / "prices", "gate", f"M{i:03}", [100]) for i in range(257)]
    plan = _funded(tmp_path, markets, {f"M{i:03}": [0.5] for i in range(257)}, False)
    cfg = plan["configurations"][0]
    cfg["portfolio_selection_v1"]["top_k"] = 1
    cfg["mr_v1"].update(
        spacing="narrow9", sigma_days=90, wick_days=60, local_tp="fixed", lift_open_grid=True
    )
    plan.update(
        wide_control_risk_v1=True,
        block_bytes=256 * 1024,
        threads=4,
        start_ms=START,
        end_ms=START + MINUTE,
    )
    # No guard picks A. Upper suppresses A, either suppresses A and B.
    # Decline suppresses only A. C has old+new, so must beat D with one penalty.
    sigmas = [1.0, 0.91, 1.60, 0.80] + [0.1] * 253
    _windows(
        tmp_path,
        plan,
        {markets[2]["id"]: bytes([8])},
        b"".join(struct.pack("<dd", 0.5, v) * 24 for v in sigmas),
    )
    _flags(tmp_path, plan, bytes([5, 2, 3, 0]) + bytes(253))
    guards = ("", "upper", "either", "decline")
    plan["configurations"] = [
        dict(cfg, id=g or "base", mr_v1=dict(cfg["mr_v1"], **({"rank_guard": g} if g else {})))
        for g in guards
    ]
    for optimized in (True, False):
        folder = tmp_path / str(optimized)
        plan.update(selection_optimizations=optimized, output_dir=str(folder / "engine"))
        summary = runner.engine_run(engine, plan, folder)["summary"]
        assert summary["plan_sha256"] == _scientific_hash(plan)
        rows = engine_results(folder / "engine", summary)
        for config, row, winner in zip(plan["configurations"], rows, [0, 1, 2, 1], strict=True):
            _check_mr(config, row, plan)
            (selected,) = row["portfolio_selection"]["end_selected"]
            assert selected["source_id"] == markets[winner]["id"]


@pytest.mark.parametrize("fault", ["missing", "invalid", "old", "mode", "linked", "header"])
def test_guard_rejects_bad_binding(engine: Path, tmp_path: Path, fault: str) -> None:
    plan = _case(tmp_path, [100, 89, 95], [0, 1, 2], 0, b"")
    policy = plan["configurations"][0]["mr_v1"]
    policy.update(spacing="narrow9", rank_guard="upper")
    if fault != "missing":
        _flags(tmp_path, plan, bytes([8 if fault == "invalid" else 1]))
    if fault == "old":
        policy["spacing"] = "narrow"
    if fault == "mode":
        policy["rank_guard"] = "unknown"
    if fault == "linked":
        policy["local_tp"] = "step"
    if fault == "header":
        path = tmp_path / "shadow.bin"
        path.write_bytes(b"GRIDDEN1" + path.read_bytes()[8:])
        plan["shadow_flags_v1"]["sha256"] = runner.sha256(path)
    run_failure(engine, plan, tmp_path / "bad")


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
def test_calendar_sells_below_cost_before_stop(engine: Path, tmp_path: Path, order: str) -> None:
    plan = _case(tmp_path, [100, 95, 89, 90, 200], [0, 1, 2, 3, 4], 0, b"")
    plan["delistings_v1"] = calendar(plan["sources"][0], block=2, stop=4)
    plan["intraminute_order_v1"] = order
    old = _result(engine, dict(plan, output_dir=str(tmp_path / "old/engine")), tmp_path / "old")
    assert F(old["total"]["spent"]) > 0
    plan["delisting_exit_v1"] = True
    row = _result(engine, plan, tmp_path / "full")
    buy, sell = fills(tmp_path / "full")
    assert sell["timestamp_ms"] == START + 3 * MINUTE
    assert F(sell["price"]) == 89 and F(buy["price"]) == 96
    assert sell["exit_scope"] == "delisting"
    assert F(row["total"]["spent"]) == 0
    assert row["delisting_exit_v1"] is True
    folder = tmp_path / "full"
    summary = runner.read_json(folder / "engine/summary.json")
    audit = audit_wicks(folder, plan, summary)[row["id"]]
    assert audit["delisting_sells"] == 1 and F(audit["delisting_pnl"]) < 0
    assert audit["local_sells"] == 0
    assert phases(folder)[-1]["audit"][0][0] == "delisting"
    check_restart(engine, tmp_path, plan, row, stop=3)


def test_calendar_no_candle_no_exit(engine: Path, tmp_path: Path) -> None:
    plan = _case(tmp_path, [100, 95, 200], [0, 1, 5], 0, b"")
    plan.update(delisting_exit_v1=True, delistings_v1=calendar(plan["sources"][0], block=2, stop=5))
    row = _result(engine, plan, tmp_path / "full")
    assert len(fills(tmp_path / "full")) == 1
    assert F(row["total"]["spent"]) > 0
    check_restart(engine, tmp_path, plan, row, stop=2)


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
@pytest.mark.parametrize("gap", [True, False])
def test_delisting_uses_last_close_through_gap(
    engine: Path, tmp_path: Path, order: str, gap: bool
) -> None:
    # The notice is at minute 2. The last close is 95. Flat observations
    # and absent candles both leave the same LIMIT live until the first 96.
    times = [0, 1, 5, 6] if gap else list(range(7))
    prices = [100, 95, 96, 200] if gap else [100, 95, 95, 95, 95, 96, 200]
    plan = _case(tmp_path, prices, times, 0, b"")
    plan.update(
        delisting_exit_v1=True,
        intraminute_order_v1=order,
        delistings_v1=calendar(plan["sources"][0], block=2, stop=6),
    )
    folder = tmp_path / "full"
    row = _result(engine, plan, folder)
    _, sell = fills(folder)
    assert sell["exit_scope"] == "delisting"
    assert F(sell["price"]) == 95
    assert sell["timestamp_ms"] == START + 5 * MINUTE
    evidence = phases(folder)[-1]["audit"][0]
    assert evidence[0] == "delisting"
    assert F(evidence[1]) / F(evidence[2]) == 96
    assert F(row["total"]["spent"]) == 0


def test_announcement_can_exit_on_first_wick_without_waiting(engine: Path, tmp_path: Path) -> None:
    # The first post-notice high crosses yesterday's observed price of 95, below local TP.
    plan = _case(tmp_path, [100, 95, 95, 200], [0, 1, 2, 3], 0, b"")
    market = plan["sources"][0]
    path = Path(market["path"])
    data = bytearray(path.read_bytes())
    struct.pack_into("<f", data, 48 + 12, 96)
    path.write_bytes(data)
    market["sha256"] = runner.sha256(path)
    plan["selection_features"] = feature_file(
        tmp_path / "updated.bin", [market], {market["id"]: [observation(0.9)]}
    )
    _windows(tmp_path, plan, {}, struct.pack("<dd", 0.5, 0.8) * 24)
    plan.update(delisting_exit_v1=True, delistings_v1=calendar(market, block=2, stop=3))
    row = _result(engine, plan, tmp_path / "full")
    _, sell = fills(tmp_path / "full")
    assert sell["exit_scope"] == "delisting" and F(sell["price"]) == 95
    assert sell["timestamp_ms"] == START + 2 * MINUTE + 1000
    assert F(row["total"]["spent"]) == 0


def test_delist_cancelled_announcement_returns_to_individual_tp(
    engine: Path, tmp_path: Path
) -> None:
    plan = _case(tmp_path, [100, 95, 95, 99, 105], [0, 1, 2, 3, 4], 0, b"")
    plan.update(
        delisting_exit_v1=True,
        delistings_v1=calendar(plan["sources"][0], block=2, stop=3, resume=3),
    )
    row = _result(engine, plan, tmp_path / "full")
    _, sell = fills(tmp_path / "full")
    assert "exit_scope" not in sell and F(sell["price"]) == F("103.68")
    check_restart(engine, tmp_path, plan, row, stop=3)
