"""Causal, invented window observations exercised by the funded sweep itself."""

import hashlib
import struct
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as runner
from scripts.leader_execution_audit import _check_mr
from scripts.research_sweep_binary import engine_results
from scripts.stability_metrics import _scientific_hash

from .test_leader_prepost import _result
from .test_market_rule_execution import check_restart
from .test_research_sweep_gap_policy import engine as engine
from .test_research_sweep_gap_policy import run_failure, source
from .test_stability_ladder import fills
from .test_sweep_mr_ladder import _plan
from .test_sweep_mr_spacing import TRAIL, _flags
from .test_sweep_portfolio_selection import feature_file, observation

Row = dict[str, Any]
WICKS = (7, 14, 30, 60, 90, 180)
SIGMAS = (7, 30, 90)
WIDE = dict(**TRAIL, spacing="wide", wick_rank=True, wick_signal="either")


def _windows(root: Path, plan: Row, bits: dict[str, bytes], sigmas: bytes) -> None:
    _flags(root, plan, bits)
    path = Path(plan.pop("wick_features_v1")["path"])
    payload = b"GRIDWIN1" + path.read_bytes()[8:] + sigmas
    path.write_bytes(payload)
    plan["windows_features_v1"] = dict(path=str(path), sha256=hashlib.sha256(payload).hexdigest())


def test_all_window_ranks_shared_and_direct(engine: Path, tmp_path: Path) -> None:
    # Each sigma favours a distinct six-market group. Exactly one of those
    # six escapes the penalty at each horizon. Market 256 lacks valid trend
    # and cannot win, despite its deliberately enormous sigma in every table.
    markets = [source(tmp_path / "prices", "gate", f"M{i:03}", [100]) for i in range(257)]
    plan = _plan(tmp_path, markets, **WIDE)
    cfg = plan["configurations"][0]
    cfg["portfolio_selection_v1"]["top_k"] = 1
    cfg.update(step_pct="10", tp_pct="8")
    configs = [
        dict(cfg, id=f"w{w}-s{s}", mr_v1=dict(**WIDE, wick_days=w, sigma_days=s))
        for s in SIGMAS
        for w in WICKS
    ]

    def sigma(i: int, group: int) -> float:
        if i == 256:
            return 100.0
        return 1.0 - i % 6 / 30 if i // 6 == group else 0.1

    features = {m["id"]: [observation(sigma(i, 0), pairs=i % 9 + 1)] for i, m in enumerate(markets)}
    features[markets[-1]["id"]] = [(1, 1, 100, 11, 100.0, 0.0, 0.2)]
    plan.update(
        configurations=configs,
        wide_control_risk_v1=True,
        block_bytes=256 * 1024,
        threads=4,
        selection_features=feature_file(tmp_path / "features.bin", markets, features),
    )
    bits = {m["id"]: bytes([63 ^ (1 << (i % 6))]) for i, m in enumerate(markets)}
    sigmas = b"".join(
        struct.pack("<dd", sigma(i, 1), sigma(i, 2)) * 24 for i in range(len(markets))
    )
    _windows(tmp_path, plan, bits, sigmas)
    runs = []
    for optimized in (True, False):
        folder = tmp_path / ("fast" if optimized else "direct")
        plan.update(selection_optimizations=optimized, output_dir=str(folder / "engine"))
        summary = runner.engine_run(engine, plan, folder)["summary"]
        assert summary["plan_sha256"] == _scientific_hash(plan)
        rows = list(engine_results(folder / "engine", summary))
        reports = []
        for i, (row, config) in enumerate(zip(rows, configs, strict=True)):
            assert _check_mr(config, row, plan) == row["mr_v1"]
            report = row["portfolio_selection"]
            (winner,) = report["end_selected"]
            assert winner["source_id"] == markets[i]["id"]
            step = 50 - (i % 9) * 5
            assert report["cycle_step_counts"] == {str(step): 1}
            assert F(winner["cycle_step_pct"]) == step
            assert F(winner["cycle_limit"]) == F(winner["cost"])
            reports.append(report)
        runs.append(reports)
    assert runs[0] == runs[1]


@pytest.mark.parametrize("optimized", [True, False])
@pytest.mark.parametrize(
    ("spacing", "step", "levels"),
    [
        ("wide", 50, 1),
        ("narrow", 4, 22),
        ("narrow5", 5, 17),
        ("narrow6", 6, 14),
        ("narrow7", 7, 12),
        ("medium", 8, 10),
        ("narrow9", 9, 9),
        ("narrow10", 10, 8),
    ],
)
def test_window_tie_prices_actual_grid(
    engine: Path, tmp_path: Path, optimized: bool, spacing: str, step: int, levels: int
) -> None:
    # A would win lexicographically using the same reference ladder for both.
    # B trades a wider, cheaper ladder with one listing at 60% depth.
    markets = [source(tmp_path / "prices", "gate", f"M{i:03}", [100]) for i in range(257)]
    plan = _plan(tmp_path, markets, **dict(WIDE, spacing=spacing), wick_days=90, sigma_days=7)
    cfg = plan["configurations"][0]
    cfg["portfolio_selection_v1"]["top_k"] = 1
    cfg.update(step_pct="10", tp_pct="8")
    plan.update(
        wide_control_risk_v1=True,
        block_bytes=256 * 1024,
        selection_optimizations=optimized,
        selection_features=feature_file(
            tmp_path / "base.bin",
            markets,
            {
                m["id"]: [observation(0.3 if i < 2 else 0.1, pairs=1 if i == 1 else 9)]
                for i, m in enumerate(markets)
            },
        ),
    )
    _windows(tmp_path, plan, {}, bytes(len(markets) * 24 * 16))
    row = _result(engine, plan, tmp_path / "full")
    assert _check_mr(cfg, row, plan) == row["mr_v1"]
    (market,) = row["portfolio_selection"]["end_selected"]
    assert market["source_id"] == markets[1]["id"]
    assert F(market["cycle_step_pct"]) == step
    cents = sum((10_000 * F(100 - step, 100) ** i) // 1 for i in range(1, levels + 1))
    assert F(market["cycle_limit"]) == F(market["cost"]) == cents * F("0.01002")


@pytest.mark.parametrize(
    ("spacing", "listings", "step"),
    [
        ("narrow", 1, 4),
        ("narrow5", 1, 5),
        ("narrow5", 2, 4),
        ("narrow6", 1, 6),
        ("narrow6", 2, 5),
        ("narrow6", 3, 4),
        ("narrow7", 1, 7),
        ("narrow7", 4, 4),
        ("medium", 1, 8),
        ("medium", 4, 5),
        ("narrow9", 1, 9),
        ("narrow9", 4, 6),
        ("narrow10", 1, 10),
        ("narrow10", 4, 7),
    ],
)
def test_narrow_grid_frozen_until_sell_and_across_restart(
    engine: Path, tmp_path: Path, spacing: str, listings: int, step: int
) -> None:
    market = source(tmp_path / "prices", "gate", "A", [100, 100, 99 - step, 120], [0, 60, 61, 62])
    plan = _plan(tmp_path, [market], **dict(WIDE, spacing=spacing), wick_days=90, sigma_days=30)
    cfg = plan["configurations"][0]
    cfg.update(step_pct="10", tp_pct="8")
    plan["selection_features"] = feature_file(
        tmp_path / "base.bin",
        [market],
        {market["id"]: [observation(0.3, pairs=p) for p in (listings, 9)]},
    )
    _windows(tmp_path, plan, {market["id"]: bytes([63, 0])}, struct.pack("<dd", 0.3, 0.2) * 24)
    row = _result(engine, plan, tmp_path / "full")
    check_restart(engine, tmp_path, plan, row, 2)
    purchase, sale = fills(tmp_path / "full")
    assert F(purchase["price"]) == 100 - step
    assert F(sale["price"]) == (100 - step) * F("1.08")
    selection = row["portfolio_selection"]
    assert selection["cycle_step_counts"] == {str(step): 1, "3": 1}
    (selected,) = selection["end_selected"]
    assert F(selected["cycle_step_pct"]) == 3 and selected["cycle_P"] == 9


@pytest.mark.parametrize("spacing", ["narrow5", "narrow6", "narrow7", "narrow9", "narrow10"])
def test_new_profiles_refused_without_windows(engine: Path, tmp_path: Path, spacing: str) -> None:
    market = source(tmp_path / "prices", "gate", "A", [100])
    plan = _plan(tmp_path, [market], **dict(WIDE, spacing=spacing))
    plan["selection_features"] = feature_file(
        tmp_path / "base.bin", [market], {market["id"]: [observation(0.3)]}
    )
    _flags(tmp_path, plan, {})
    assert "unsupported MR spacing" in run_failure(engine, plan, tmp_path / "bad")
    cfg = plan["configurations"][0]
    with pytest.raises(ValueError, match="inconsistent adaptive MR settings"):
        _check_mr(cfg, cfg, plan)


def test_shared_rank_keeps_profile_costs_and_funding_separate(engine: Path, tmp_path: Path) -> None:
    # At 100 USDT, the 17-level 5% grid costs 1,105.50 before fees and
    # 1,107.711 after. The two adjacent balances should straddle admission.
    market = source(tmp_path / "prices", "gate", "A", [100])
    plan = _plan(tmp_path, [market], **WIDE, wick_days=30, sigma_days=7)
    cfg = plan["configurations"][0]
    arms = [
        ("narrow", 1108, 0),
        ("narrow5", 1107, 0),
        ("narrow6", 1107, 6),
        ("narrow5", 1108, 5),
        ("narrow7", 774, 7),
        ("medium", 651, 0),
        ("narrow9", 580, 9),
        ("narrow10", 513, 0),
        ("narrow10", 514, 10),
    ]
    plan.update(
        threads=4,
        selection_features=feature_file(
            tmp_path / "base.bin", [market], {market["id"]: [observation(0.3)]}
        ),
        configurations=[
            dict(
                cfg,
                id=f"{spacing}-{cash}",
                step_pct="3",
                mr_v1=dict(cfg["mr_v1"], spacing=spacing),
                venue_funding_v1={"gate": str(cash)},
            )
            for spacing, cash, _ in arms
        ],
    )
    _windows(tmp_path, plan, {}, bytes(24 * 16))
    folder = tmp_path / "full"
    summary = runner.engine_run(engine, plan, folder)["summary"]
    for row, (_, _, step) in zip(engine_results(folder / "engine", summary), arms, strict=True):
        assert row["venue_funding_v1"]["gate"]["refusals"] == int(not step)
        assert row["portfolio_selection"]["cycle_step_counts"] == ({str(step): 1} if step else {})


def test_window_control_matches_legacy_wide_rank_and_resume(engine: Path, tmp_path: Path) -> None:
    a, b = [source(tmp_path / "prices", "gate", key, [100, 94, 49, 60]) for key in ("A", "B")]
    plan = _plan(tmp_path, [a, b], **WIDE)
    cfg = plan["configurations"][0]
    cfg["portfolio_selection_v1"]["top_k"] = 1
    cfg.update(step_pct="10", tp_pct="8")
    plan["selection_features"] = feature_file(
        tmp_path / "base.bin",
        [a, b],
        {a["id"]: [observation(0.4, pairs=9)], b["id"]: [observation(0.35, pairs=1)]},
    )
    _flags(tmp_path, plan, {a["id"]: b"\x02"})
    plan["output_dir"] = str(tmp_path / "legacy/engine")
    legacy = _result(engine, plan, tmp_path / "legacy")
    cfg["mr_v1"].update(wick_days=30, sigma_days=7)
    _windows(tmp_path, plan, {a["id"]: b"\x04"}, bytes(2 * 24 * 16))
    plan["output_dir"] = str(tmp_path / "full/engine")
    row = _result(engine, plan, tmp_path / "full")
    check_restart(engine, tmp_path, plan, row, 2)
    assert row["balances"] == legacy["balances"]
    assert row["portfolio_selection"] == legacy["portfolio_selection"]
    assert fills(tmp_path / "full") == fills(tmp_path / "legacy")
    # The one-listing winner actually posts the 50% head and the fixed
    # local TP is 8%, independent of the placeholder step in the base row.
    assert [F(t["price"]) for t in fills(tmp_path / "full")] == [50, 54]


@pytest.mark.parametrize("bad", ["missing", "extra", "binding", "flag", "short", "nan", "hash"])
def test_window_table_is_mandatory_bound_and_checked(
    engine: Path, tmp_path: Path, bad: str
) -> None:
    m = source(tmp_path / "prices", "gate", "A", [100])
    plan = _plan(tmp_path, [m], **WIDE, wick_days=30, sigma_days=7)
    plan["selection_features"] = feature_file(
        tmp_path / "base.bin", [m], {m["id"]: [observation(0.1)]}
    )
    _windows(tmp_path, plan, {}, bytes(24 * 16))
    descriptor = plan["windows_features_v1"]
    path = Path(descriptor["path"])
    data = bytearray(path.read_bytes())
    if bad == "missing":
        del plan["windows_features_v1"]
    elif bad == "extra":
        plan["wick_features_v1"] = descriptor
    elif bad == "binding":
        data[8] ^= 1
    elif bad == "flag":
        data[72] = 64
    elif bad == "short":
        data.pop()
    elif bad == "nan":
        data[-8:] = struct.pack("<d", float("nan"))
    path.write_bytes(data)
    descriptor["sha256"] = "0" * 64 if bad == "hash" else hashlib.sha256(data).hexdigest()
    assert run_failure(engine, plan, tmp_path / "bad")
