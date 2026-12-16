from __future__ import annotations

import subprocess
from collections.abc import Iterable
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from scripts import research_sweep as run
from scripts.portfolio_funding_tapes import MASK, PACKED_UNIT, Peaks, reference_peak, save_msgpack
from tests.research.test_research_sweep_gap_policy import START, run_failure, source
from tests.research.test_sweep_limit_orders import trades
from tests.research.test_sweep_portfolio_selection import (
    binary,
    feature_file,
    observation,
    plan_for,
    result,
)

__all__ = ["binary"]
MIN = 60_000


def setup_case(
    path: Path, foreign: bool = False, only: bool = False
) -> tuple[dict[str, Any], dict[str, Any]]:
    offsets = [0, 1, 60, 61, 65, 120]
    a = source(path, "gate", "A", [100.0] * 6, offsets)
    b = source(path, "gate", "B", [100.0] * 6, offsets)
    c = source(path, "okx", "A", [100.0] * 6, offsets)
    markets = [a, b, c]
    none = (0, 0, 0.0, 0, 0.0, 0.0, 0.0)
    features = feature_file(
        path / "features.bin",
        markets,
        {
            m["id"]: [none, ob, ob]
            for m, ob in zip(
                markets, (observation(0.6), none if only else observation(0.3), none), strict=True
            )
        },
    )
    plan = plan_for(markets, path / "job", features)
    start = START
    end = START + 121 * MIN
    plan.update(start_ms=start, end_ms=end, buy_age_tp_study_v1=True)
    plan["configurations"][0]["portfolio_selection_v1"]["one_per_venue"] = True
    doc = dict(
        schema="grid-primary-positions-v1",
        id="primary",
        order="OHLC",
        start_ms=start,
        end_ms=end,
        sources=[m["id"] for m in markets],
        positions=[[] if foreign else [[start, end]], [], [[start, end]] if foreign else []],
    )
    return plan, doc


@pytest.mark.parametrize(
    ("scope", "replacement", "foreign", "only", "expected"),
    [
        ("market", "inside", False, False, None),
        ("market", "venue", False, False, "gate:B/USDT"),
        ("market", "venue", False, True, "gate:A/USDT"),
        ("market", "inside", True, False, "gate:A/USDT"),
        ("asset", "inside", True, False, None),
        ("asset", "venue", True, False, "gate:B/USDT"),
    ],
)
def test_entry_choices(
    tmp_path: Path,
    binary: Path,
    scope: str,
    replacement: str,
    foreign: bool,
    only: bool,
    expected: str | None,
) -> None:
    plan, doc = setup_case(tmp_path, foreign, only)
    path = tmp_path / "primary.bin"
    save_msgpack(path, doc)
    plan["primary_book_v1"] = dict(path=str(path), sha256=run.sha256(path), config_id="primary")
    rule = dict(scope=scope, replacement=replacement)
    plan["configurations"][0]["peer_first_buy_v1"] = rule
    row = result(binary, plan, tmp_path / "job")
    assert row["peer_first_buy_v1"] == rule
    buys = [t["source_id"] for t in trades(tmp_path / "job") if t["side"] == "BUY"]
    assert (buys[0] if buys else None) == expected


@pytest.mark.parametrize(
    ("start", "end", "expected"), [(60, 121, True), (0, 60, True), (0, 121, False)]
)
def test_strictly_previous_phase(
    tmp_path: Path, binary: Path, start: int, end: int, expected: bool
) -> None:
    plan, doc = setup_case(tmp_path)
    doc["positions"][0] = [[START + start * MIN, START + end * MIN]]
    p = tmp_path / "primary.bin"
    save_msgpack(p, doc)
    plan["primary_book_v1"] = dict(path=str(p), sha256=run.sha256(p), config_id="primary")
    plan["configurations"][0]["peer_first_buy_v1"] = dict(scope="market", replacement="inside")
    result(binary, plan, tmp_path / "job")
    ts = [t["timestamp_ms"] for t in trades(tmp_path / "job") if t["source_id"] == "gate:A/USDT"]
    assert bool(ts) == expected
    if start == 60:
        assert ts[0] == START + 60 * MIN
    if end == 60:
        assert ts[0] == START + 120 * MIN


def test_review_shift_and_corrupt_binding(tmp_path: Path, binary: Path) -> None:
    plan, doc = setup_case(tmp_path)
    plan.update(selection_review_minutes=120, selection_review_offset_minutes_v1=60)
    row = result(binary, plan, tmp_path / "job")
    assert row["selection_review_offset_minutes_v1"] == 60
    assert min(t["timestamp_ms"] for t in trades(tmp_path / "job")) == START + 60 * MIN
    path = tmp_path / "p.bin"
    save_msgpack(path, doc)
    plan["configurations"][0]["peer_first_buy_v1"] = dict(scope="market", replacement="inside")
    plan["primary_book_v1"] = dict(path=str(path), sha256="0" * 64, config_id="primary")
    plan["output_dir"] = str(tmp_path / "bad" / "engine")
    assert "checksum" in run_failure(binary, plan, tmp_path / "bad")


def test_joint_native_and_bigint(tmp_path: Path) -> None:
    binary = tmp_path / "peaks.so"
    src = Path(__file__).resolve().parents[2] / "cpp/backtest/portfolio_joint_peaks.cpp"
    subprocess.run(
        ["c++", "-std=c++20", "-shared", "-fPIC", "-O2", str(src), "-o", str(binary)], check=True
    )
    joint = Peaks(binary, [0, 3000, 6000])

    def stream(
        t: Iterable[int], amounts: Iterable[int], extra: dict[int, F] | None = None
    ) -> tuple[Any, Any, dict[int, F]]:
        return (
            np.array(list(t), dtype=np.uint32),
            np.asarray([[v & MASK, v >> 64] for v in amounts], dtype=np.uint64).reshape(-1, 2),
            extra or {},
        )

    first = stream([0, 3], [12, 0])
    second = stream([3, 4], [20, 7])
    assert joint(first, second) == [F(12, PACKED_UNIT), F(20, PACKED_UNIT)]
    for x in (stream([0], [2**128 - 1]), stream([1], [0], {0: F(2**140, 3)})):
        assert joint(x, first) == reference_peak(x, first, joint.edges)
    rng = np.random.default_rng(127)
    for _ in range(50):
        xs = [
            stream(sorted(rng.choice(6, n, replace=False)), list(map(int, rng.integers(0, 100, n))))
            for n in (4, 5)
        ]
        assert joint(*xs) == reference_peak(xs[0], xs[1], joint.edges)


def test_resume_peer_fallback(tmp_path: Path, binary: Path) -> None:
    plan, doc = setup_case(tmp_path, only=True)
    path = tmp_path / "primary.bin"
    save_msgpack(path, doc)
    plan["primary_book_v1"] = dict(path=str(path), sha256=run.sha256(path), config_id="primary")
    plan["configurations"][0].update(
        peer_first_buy_v1=dict(scope="market", replacement="venue"), record_portfolio_phases_v1=True
    )
    plan.update(trace=False, balance_statistics="summary")
    expected = result(binary, plan, tmp_path / "job")
    pause = tmp_path / "paused"
    restored = tmp_path / "restored"
    run.engine_run(
        binary,
        dict(plan, output_dir=str(pause / "engine"), stop_after_blocks=4),
        pause,
        expected_codes=(3,),
    )
    restored.mkdir()
    assert result(binary, run.copy_checkpoint(binary, pause, restored), restored) == expected
    assert (restored / "engine/series.bin").read_bytes() == (
        tmp_path / "job/engine/series.bin"
    ).read_bytes()


def test_reference_control_binary(tmp_path: Path, binary: Path) -> None:
    import os

    old = os.environ.get("GRID_FUNDING_CONTROL_BINARY")
    if not old:
        pytest.skip("requires archived reference executable")
    plan, _ = setup_case(tmp_path)
    plan["configurations"][0]["record_portfolio_phases_v1"] = True
    plan.update(trace=False, balance_statistics="summary")
    current = result(binary, dict(plan, output_dir=str(tmp_path / "new/engine")), tmp_path / "new")
    prior = result(Path(old), dict(plan, output_dir=str(tmp_path / "old/engine")), tmp_path / "old")
    assert current == prior
    assert (tmp_path / "new/engine/series.bin").read_bytes() == (
        tmp_path / "old/engine/series.bin"
    ).read_bytes()
