"""Adaptive MR grids use an hourly signal and freeze the step on admission."""

import hashlib
import json
import struct
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as runner
from scripts.research_sweep_binary import engine_results
from scripts.research_sweep_matrix import _digest

from .test_leader_prepost import _result
from .test_market_rule_execution import check_restart
from .test_research_sweep_gap_policy import engine as engine
from .test_research_sweep_gap_policy import run_failure, source
from .test_stability_ladder import fills
from .test_sweep_mr_ladder import _plan
from .test_sweep_portfolio_selection import feature_file, observation

Row = dict[str, Any]
TRAIL = dict(lower_entry=True, trail_minutes=5, trail_minimum=True, carry_gaps=True)


def _flags(root: Path, plan: Row, flags: dict[str, bytes]) -> None:
    """Independent invented hourly observations bound to the fixture's feature table."""
    features = plan["selection_features"]
    data = Path(features["path"]).read_bytes()
    length = struct.unpack_from("<I", data, 8)[0]
    metadata = json.loads(data[32 : 32 + length])
    binding = dict(
        schema="GRIDABN1",
        manifest=metadata["source_manifest_sha256"],
        plan_sha256=metadata["plan_sha256"],
        features={k: v for k, v in features.items() if k != "path"},
        precision={m["id"]: [[0, "tick", "0.01", 0, 0]] for m in plan["sources"]},
    )
    payload = b"GRIDWCK1" + _digest(binding).encode()
    payload += b"".join(flags.get(k, b"").ljust(24, b"\0") for k in metadata["trade_source_ids"])
    path = root / "flags.bin"
    path.write_bytes(payload)
    plan["wick_features_v1"] = dict(path=str(path), sha256=hashlib.sha256(payload).hexdigest())


@pytest.mark.parametrize(
    ("spacing", "start", "end"),
    [
        ("narrow", 4, 3),
        ("medium", 8, 3),
        ("wide", 50, 10),
        ("wick", 4, 3),
        ("narrow_wick", 4, 3),
        ("medium_wick", 8, 3),
    ],
)
def test_step_frozen_and_exact_resume(
    engine: Path, tmp_path: Path, spacing: str, start: int, end: int
) -> None:
    market = source(tmp_path / "prices", "gate", "A", [100, 100, 99 - start, 120], [0, 60, 61, 62])
    plan = _plan(tmp_path, [market], **TRAIL, spacing=spacing)
    cfg = plan["configurations"][0]
    cfg.update(step_pct="3", tp_pct="8")
    plan["selection_features"] = feature_file(
        tmp_path / "past.bin",
        [market],
        {market["id"]: [observation(0.2, pairs=p) for p in (1, 9)]},
    )
    if "wick" in spacing:
        cfg["mr_v1"]["wick_signal"] = "down"
        _flags(tmp_path, plan, {market["id"]: bytes([1, 0])})
    result = _result(engine, plan, tmp_path / "full")
    purchase, sale = fills(tmp_path / "full")
    assert F(purchase["price"]) == 100 - start
    assert F(sale["price"]) == (100 - start) * F("1.08")
    report = result["portfolio_selection"]
    (selected,) = report["end_selected"]
    assert F(selected["cycle_step_pct"]) == end and selected["cycle_P"] == 9
    assert report["cycle_step_counts"] == {str(start): 1, str(end): 1}
    assert report["cycle_level_counts"][str(start)] == {4: 22, 8: 10, 50: 1}[start]
    check_restart(engine, tmp_path, plan, result, 2)


def test_wick_ranks_are_distinct_in_shared_and_direct_paths(engine: Path, tmp_path: Path) -> None:
    markets = [source(tmp_path / "prices", "gate", f"M{i:03}", [100]) for i in range(257)]
    plan = _plan(tmp_path, markets, **TRAIL)
    cfg = plan["configurations"][0]
    cfg["portfolio_selection_v1"]["top_k"] = 1
    cfg["step_pct"] = "3"
    for signal in ("down", "either"):
        plan["configurations"].append(
            dict(
                cfg,
                id=signal,
                mr_v1=dict(**TRAIL, wick_rank=True, wick_signal=signal, spacing="narrow"),
            )
        )
    plan.update(
        wide_control_risk_v1=True,
        block_bytes=256 * 1024,
        threads=3,
        selection_features=feature_file(
            tmp_path / "features.bin",
            markets,
            {m["id"]: [observation(max(0.1, 1 - i / 20))] for i, m in enumerate(markets)},
        ),
    )
    _flags(tmp_path, plan, {markets[0]["id"]: bytes([1]), markets[1]["id"]: bytes([2])})
    for optimized in (True, False):
        folder = tmp_path / ("fast" if optimized else "direct")
        plan.update(selection_optimizations=optimized, output_dir=str(folder / "engine"))
        summary = runner.engine_run(engine, plan, folder)["summary"]
        reports = [r["portfolio_selection"] for r in engine_results(folder / "engine", summary)]
        chosen = [r["end_selected"][0] for r in reports]
        assert [row["source_id"] for row in chosen] == [m["id"] for m in markets[:3]]
        # In a large roster each winner's cost can remain unevaluated until
        # admission. Both code paths must still use the actual trading step.
        assert [F(row["cycle_step_pct"]) for row in chosen] == [3, 4, 4]
        assert all(F(row["cycle_limit"]) == F(row["cost"]) for row in chosen)


@pytest.mark.parametrize("optimized", [True, False])
def test_fixed_tie_cost_and_actual_reserve(engine: Path, tmp_path: Path, optimized: bool) -> None:
    # At 3% both symbols cost exactly the same. B would win by cost at its
    # own 50% step. A wins by ID and reserves the full 10% grid instead.
    a, b = [source(tmp_path / "prices", "gate", key, [100]) for key in ("A", "B")]
    plan = _plan(tmp_path, [a, b], **TRAIL, spacing="wide")
    cfg = plan["configurations"][0]
    cfg["step_pct"] = "3"
    cfg["portfolio_selection_v1"]["top_k"] = 1
    plan.update(
        selection_optimizations=optimized,
        selection_features=feature_file(
            tmp_path / "features.bin",
            [a, b],
            {a["id"]: [observation(0.3, pairs=9)], b["id"]: [observation(0.3, pairs=1)]},
        ),
    )
    row = _result(engine, plan, tmp_path / "full")
    selection = row["portfolio_selection"]
    (market,) = selection["end_selected"]
    assert market["source_id"] == a["id"]
    expected = sum((10_000 * F(9, 10) ** i) // 1 for i in range(1, 9)) * F("0.01002")
    assert F(market["cycle_limit"]) == F(market["cost"]) == expected
    assert selection["cycle_level_counts"] == {"10": 8}
    cfg["venue_funding_v1"] = {"gate": "100"}
    plan["output_dir"] = str(tmp_path / "limited/engine")
    limited = _result(engine, plan, tmp_path / "limited")
    assert limited["portfolio_selection"]["cycle_step_counts"] == {}
    assert limited["venue_funding_v1"]["gate"]["refusals"] == 1


@pytest.mark.parametrize(
    "extra",
    [
        dict(spacing="unknown"),
        dict(spacing="medium", listings=True),
        dict(spacing="narrow", trail_minimum=False),
        dict(spacing="wick"),
        dict(wick_rank=True),
        dict(wick_signal="none", wick_rank=True),
        dict(wick_signal="down", wick_rank=True),  # no sidecar
    ],
)
def test_bad_spacing_policy(engine: Path, tmp_path: Path, extra: Row) -> None:
    market = source(tmp_path / "prices", "gate", "A", [100])
    plan = _plan(tmp_path, [market], **(TRAIL | extra))
    plan["selection_features"] = feature_file(
        tmp_path / "past.bin", [market], {market["id"]: [observation(0.1)]}
    )
    assert run_failure(engine, plan, tmp_path / "bad")
