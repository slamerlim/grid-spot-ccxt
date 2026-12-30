"""Same fill, different spacing. Exercise the compiled sweep and restart codec."""

import hashlib
import struct
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as runner
from scripts.leader_execution_audit import _check_mr
from scripts.research_sweep import sha256
from scripts.research_sweep_binary import engine_results
from scripts.stability_metrics import _scientific_hash

from .test_leader_prepost import _result
from .test_market_rule_execution import check_restart
from .test_research_sweep_gap_policy import START, run_failure
from .test_research_sweep_gap_policy import engine as engine
from .test_stability_ladder import MINUTE, fills
from .test_sweep_mr_open_lift import _plan
from .test_sweep_mr_windows import _windows
from .test_sweep_portfolio_selection import feature_file, observation


def _case(
    root: Path, prices: list[float], minutes: list[int], floor: int, flags: bytes, listings: int = 1
) -> dict[str, Any]:
    plan = _plan(root, prices, minutes)
    plan.update(start_ms=START, end_ms=START + (minutes[-1] + 1) * MINUTE)
    markets = plan["sources"]
    key = markets[0]["id"]
    plan["selection_features"] = feature_file(
        root / "features2.bin",
        markets,
        {key: [observation(0.9, pairs=listings)] * (minutes[-1] // 60 + 1)},
    )
    # The 60-day ranking penalty is set throughout, independently of the BUY floor.
    _windows(root, plan, {key: bytes([8]) * 24}, struct.pack("<dd", 0.5, 0.8) * 24)
    plan["configurations"][0]["venue_funding_v1"]["gate"] = "3000"
    policy = plan["configurations"][0]["mr_v1"]
    policy.update(sigma_days=90, wick_days=60)
    if floor:
        policy["density_floor_pct"] = floor
        path = root / "density.bin"
        ids = hashlib.sha256((key + "\n").encode()).hexdigest().encode()
        path.write_bytes(b"GRIDDEN1" + ids + flags)
        plan["wick_density_v1"] = dict(
            path=str(path),
            sha256=sha256(path),
            start_ms=START,
            end_ms=START + len(flags) * 60 * MINUTE,
        )
    return plan


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
@pytest.mark.parametrize("tp,expected", [(6, "86.50"), (8, "88.13")])
@pytest.mark.parametrize(
    "floor,flag,anchor,step,listings",
    [
        (0, 0, 85, 4, 1),
        (20, 0, 85, 4, 1),
        (15, 1, 96, 15, 1),
        (20, 1, 102, 20, 1),
        (0, 0, 84.125, 3, 7),
        (15, 0, 84.125, 3, 7),
        (15, 1, 96, 15, 7),
        (20, 1, 102, 20, 7),
    ],
)
def test_density_preserves_local_sell(
    engine: Path,
    tmp_path: Path,
    order: str,
    tp: int,
    expected: str,
    floor: int,
    flag: int,
    anchor: float,
    listings: int,
    step: int,
) -> None:
    plan = _case(tmp_path, [anchor, 81, 90], [0, 1, 2], floor, bytes([flag]), listings)
    plan["intraminute_order_v1"] = order
    plan["configurations"][0]["tp_pct"] = str(tp)
    row = _result(engine, plan, tmp_path / "full")
    _check_mr(plan["configurations"][0], row, plan)
    buy, sale = fills(tmp_path / "full")
    assert F(buy["price"]) == F("81.60")
    assert F(sale["price"]) == F(expected)
    assert row["portfolio_selection"]["cycle_step_counts"][str(step)] >= 1
    check_restart(engine, tmp_path, plan, row, stop=2)


def test_density_freezes_until_cycle_finishes(engine: Path, tmp_path: Path) -> None:
    # The second BUY of a 20% ladder remains at 64 even after the flag disappears.
    plan = _case(tmp_path, [100, 79, 63, 82, 74], [0, 1, 60, 61, 62], 20, bytes([1, 0]))
    row = _result(engine, plan, tmp_path / "full")
    first, second, sale, reentry = fills(tmp_path / "full")
    assert [F(t["price"]) for t in (first, second, sale, reentry)] == [
        80,
        64,
        F("77.76"),
        F("74.64"),
    ]
    assert row["portfolio_selection"]["cycle_step_counts"] == {"20": 1, "4": 1}
    check_restart(engine, tmp_path, plan, row, stop=3)


@pytest.mark.parametrize(
    "fault", ["missing", "bad-byte", "header", "digest", "linked", "window", "floor"]
)
def test_density_inputs_are_mandatory(engine: Path, tmp_path: Path, fault: str) -> None:
    plan = _case(tmp_path, [100, 79, 90], [0, 1, 2], 20, bytes([2 if fault == "bad-byte" else 1]))
    desc = plan["wick_density_v1"]
    policy = plan["configurations"][0]["mr_v1"]
    if fault == "missing":
        del plan["wick_density_v1"]
    if fault == "header":
        path = Path(desc["path"])
        path.write_bytes(b"GRIDDEN1" + b"0" * 64 + bytes([1]))
        desc["sha256"] = sha256(path)
    if fault == "digest":
        desc["sha256"] = "0" * 64
    if fault == "linked":
        policy["local_tp"] = "step"
    if fault == "window":
        policy.update(wick_days=30, sigma_days=7)
    if fault == "floor":
        policy["density_floor_pct"] = 19
    run_failure(engine, plan, tmp_path / "bad")


@pytest.mark.parametrize("tp", [6, 8])
def test_old_sell_fills_before_lift(engine: Path, tmp_path: Path, tp: int) -> None:
    # A widened ladder leaves the same percentage on its resting SELL.
    plan = _case(tmp_path, [100, 79, 102, 102, 103], [0, 1, 2, 7, 8], 20, bytes([1]))
    plan["configurations"][0]["tp_pct"] = str(tp)
    _result(engine, plan, tmp_path / "full")
    buy, sold = fills(tmp_path / "full")
    assert F(buy["price"]) == 80
    # Original SELL is below 102. It must fill before confirmation, never chase price.
    assert F(sold["price"]) == F(80 * (100 + tp), 100)
    assert sold["timestamp_ms"] == START + 2 * MINUTE


def test_shared_ladder_pricing_and_signals(engine: Path, tmp_path: Path) -> None:
    # Same candles, all six settings. Independently re-run each profile without shared pricing.
    plan = _case(tmp_path, [100, 79, 104], [0, 1, 2], 15, bytes([1]))
    base = plan["configurations"][0]
    configs = []
    for tp in (6, 8):
        for floor in (0, 15, 20):
            policy = dict(base["mr_v1"])
            if floor:
                policy["density_floor_pct"] = floor
            else:
                del policy["density_floor_pct"]
            configs.append(dict(base, id=f"c{tp}-{floor}", tp_pct=str(tp), mr_v1=policy))
    plan.update(
        configurations=configs, threads=6, block_bytes=256 * 1024, selection_optimizations=True
    )
    folder = tmp_path / "group"
    plan["output_dir"] = str(folder / "engine")
    summary = runner.engine_run(engine, plan, folder)["summary"]
    assert summary["plan_sha256"] == _scientific_hash(plan)
    rows = list(engine_results(folder / "engine", summary))
    for cfg, row in zip(configs, rows, strict=True):
        _check_mr(cfg, row, plan)
        separate = dict(plan, configurations=[cfg], threads=1, selection_optimizations=False)
        floor = cfg["mr_v1"].get("density_floor_pct")
        if not floor:
            del separate["wick_density_v1"]
        separate["output_dir"] = str(tmp_path / cfg["id"] / "engine")
        standalone = _result(engine, separate, tmp_path / cfg["id"])
        assert set(row["portfolio_selection"]["cycle_step_counts"]) == {str(floor or 4)}
        for key in ("trade_hash", "balances", "portfolio_selection"):
            assert row[key] == standalone[key]
