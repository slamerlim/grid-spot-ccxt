"""Replay the original candles and an independently verified read-only extension."""

from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as runner

from .test_research_sweep_gap_policy import START, run_failure, source
from .test_sweep_limit_orders import plan_for, trades
from .test_sweep_portfolio_selection import (
    _unit_event,
    decode_features,
    prepare_feature_plan,
    produce_features,
)
from .test_sweep_portfolio_selection import binary as binary
from .test_sweep_portfolio_selection import plan_for as selection_plan

MINUTE = 60_000


def split_history(
    root: Path, prices: list[float], cut: int, gap: int = 0
) -> tuple[dict[str, Any], dict[str, Any]]:
    minutes = list(range(cut)) + list(range(cut + gap, len(prices) + gap))
    whole = source(root / "whole", "okx", "A", prices, minutes)
    split = source(root / "prefix", "okx", "A", prices[:cut], minutes[:cut])
    tail = source(root / "tail", "okx", "A", prices[cut:], minutes[cut:])
    split["tail_v1"] = {k: tail[k] for k in ("path", "sha256", "records", "first_ms", "last_ms")}
    return whole, split


@pytest.mark.parametrize(("gap", "start"), [(0, 0), (2, 2), (0, 3)])
def test_replay_and_seek_across_join(tmp_path: Path, binary: Path, gap: int, start: int) -> None:
    whole, split = split_history(tmp_path, [100, 93, 80, 110, 117, 119], 2, gap)
    results = []
    for market, name in [(whole, "joined"), (split, "split")]:
        directory = tmp_path / name
        plan = dict(plan_for([market], directory), start_ms=START + start * MINUTE)
        summary = runner.engine_run(binary, plan, directory)["summary"]
        assert summary["audit"]["records"] == summary["input_records"] == 6
        assert summary["audit"]["missing_minutes"] == gap
        assert summary["last_ms"] == whole["last_ms"] + 3_000  # Fourth intraminute price (close).
        fills = trades(directory)
        assert fills[0]["timestamp_ms"] == START + (start + gap) * MINUTE
        results.append((summary["configurations"], summary["processed_records"], fills))
    assert results[0] == results[1]


def test_calendar_uses_prefix_hash_at_join(tmp_path: Path, binary: Path) -> None:
    whole, split = split_history(tmp_path, [100, 100, 50, 53], 2)
    rows = []
    for market, name in [(whole, "joined"), (split, "split")]:
        directory = tmp_path / name
        plan = plan_for([market], directory)
        plan["token_units_v1"] = [_unit_event(market, 1, 2, 1, 2)]
        rows.append(runner.engine_run(binary, plan, directory)["summary"]["configurations"])
    assert rows[0] == rows[1]


@pytest.mark.parametrize("stop", [2, 3])
def test_resume_at_join_and_inside_tail(tmp_path: Path, binary: Path, stop: int) -> None:
    whole, split = split_history(tmp_path, [100, 93, 80, 110, 117, 119], 2)
    reference = tmp_path / "reference"
    expected = runner.engine_run(binary, plan_for([whole], reference), reference)["summary"]
    stopped = tmp_path / "stopped"
    plan = dict(plan_for([split], stopped), checkpoint_seconds=0, stop_after_blocks=stop)
    runner.engine_run(binary, plan, stopped, expected_codes=(3,))
    resumed = tmp_path / "resumed"
    resumed.mkdir()
    restored = runner.copy_checkpoint(binary, stopped, resumed)
    actual = runner.engine_run(binary, restored, resumed)["summary"]
    assert actual["configurations"] == expected["configurations"]
    assert trades(resumed) == trades(reference)

    # Even a change confined to candles already consumed must invalidate resume.
    invalid = tmp_path / "invalid"
    invalid.mkdir()
    replay = runner.copy_checkpoint(binary, stopped, invalid)
    source(tmp_path / "tail", "okx", "A", [81, 110, 117, 119], [2, 3, 4, 5])
    assert "source SHA256 mismatch" in run_failure(binary, replay, invalid)


@pytest.mark.parametrize(
    ("part", "key", "value", "message"),
    [
        ("prefix", "sha256", "00" * 32, "source SHA256 mismatch"),
        ("tail", "sha256", "00" * 32, "source SHA256 mismatch"),
        ("prefix", "last_ms", START, "source last timestamp mismatch"),
        ("tail", "first_ms", START + MINUTE, "source tail overlaps"),
        ("tail", "first_ms", START + 3 * MINUTE, "source first timestamp mismatch"),
        ("tail", "last_ms", START + 5 * MINUTE, "source last timestamp mismatch"),
    ],
)
def test_tampered_manifest(
    tmp_path: Path, binary: Path, part: str, key: str, value: int | str, message: str
) -> None:
    _, split = split_history(tmp_path, [100, 93, 80, 110], 2)
    target = split if part == "prefix" else split["tail_v1"]
    target[key] = value
    assert message in run_failure(binary, plan_for([split], tmp_path), tmp_path)


def test_rejects_tail_reused_by_another_market(tmp_path: Path, binary: Path) -> None:
    _, split = split_history(tmp_path, [100, 93, 80, 110], 2)
    other = source(tmp_path / "other", "gate", "B", [99.0])
    other["tail_v1"] = split["tail_v1"]
    plan = plan_for([split, other], tmp_path)
    assert "duplicate research source" in run_failure(binary, plan, tmp_path)


def test_features_cross_join_and_bind_tail_after_source_sort(tmp_path: Path, binary: Path) -> None:
    # Cut inside the first complete hour so losing even the first minute breaks its close.
    prices = [100.0 + i for i in range(120)]
    whole, split = split_history(tmp_path, prices, 53)
    other = source(tmp_path / "other", "gate", "B", [99.0] * 120)
    path, output = prepare_feature_plan(tmp_path / "features", [split, other], 3)
    receipt = produce_features(binary, path)
    features = {k: receipt[k] for k in ("path", "sha256", "plan_sha256")}
    ref_path, ref_output = prepare_feature_plan(tmp_path / "reference", [whole, other], 3)
    produce_features(binary, ref_path)
    rows = decode_features(output)
    assert rows == decode_features(ref_output)
    assert rows[split["id"]][1][3] == 1
    directory = tmp_path / "replay"
    plan = selection_plan([split, other], directory, features)
    summary = runner.engine_run(binary, plan, directory)["summary"]
    assert summary["processed_records"] == 240

    # Same prefix, same time bounds, new valid candles and hash, stale features.
    replacement = source(tmp_path / "tail", "okx", "A", [77.0] * 67, list(range(53, 120)))
    split["tail_v1"]["sha256"] = replacement["sha256"]
    invalid = tmp_path / "invalid"
    modified = selection_plan([split, other], invalid, features)
    assert "tail differs from cache" in run_failure(binary, modified, invalid)
