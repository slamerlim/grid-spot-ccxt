"""One experimental variable: how long a closed USDT minute supports a listing."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from scripts import research_sweep as run
from scripts.mr_study import Row
from scripts.stability_metrics import _scientific_hash

from .test_research_sweep_gap_policy import START, run_failure, source
from .test_research_sweep_gap_policy import engine as engine
from .test_sweep_portfolio_selection import (
    HOUR,
    decode_features,
    plan_for,
    prepare_feature_plan,
    rotating_case,
)


def _policy() -> Row:
    return dict(
        observed_bars_v1=True,
        usdt_listings_v1=True,
        delistings_v1=dict(mode="block_all", calendar_sha256="ef" * 32, events=[]),
        observation_delistings_v1=[],
    )


def _prepare(engine: Path, path: Path, plan: Row) -> Row:
    run.write_json(path, plan)
    receipt: Row = json.loads(
        subprocess.check_output([engine, "selection-features", path], timeout=20)
    )
    assert receipt.get("listing_days_v1") == plan.get("listing_days_v1")
    return {"parts": receipt["parts"]}


@pytest.mark.parametrize("age", [7, 90])
def test_listing_age_changes_only_membership(tmp_path: Path, engine: Path, age: int) -> None:
    # The old high is in the DD30 warmup, outside the shorter listing window.
    offset = (age + 3) * 1440
    a = source(
        tmp_path,
        "gate",
        "A",
        [200, 100, 95, 105],
        [offset - 10 * 1440, offset - 45, offset - 30, offset - 15],
    )
    b = dict(
        source(tmp_path, "xt", "A", [100, 99], [offset - age * 1440 + 14, offset + 15]), trade=False
    )
    path, _ = prepare_feature_plan(tmp_path / "cache", [a, b], (age + 3) * 24 + 1)
    plan = dict(
        run.read_json(path),
        schema="grid-portfolio-selection-features-v2",
        bar_minutes=15,
        start_ms=START + (age + 3) * 24 * HOUR,
        **_policy(),
    )
    rows = {}
    for days in (None, 7, 30, 90):
        output = tmp_path / f"{days}.bin"
        generation = dict(plan, output_file=str(output))
        if days:
            generation["listing_days_v1"] = days
        _prepare(engine, path, generation)
        rows[days] = decode_features(output)[a["id"]]
    assert rows[30] == rows[None]
    expected = [(2, 2)] * 4 if age == 7 else [(1, 1), (1, 1), (2, 2), (2, 2)]
    assert [r[:2] for r in rows[30]] == expected
    # Last observed minute expires exactly at 00:15. XT reappears at 00:16.
    assert [r[:2] for r in rows[age]] == [(2, 2), (1, 1), (2, 2), (2, 2)]
    for days in (7, 90):
        assert [r[2:] for r in rows[days]] == [r[2:] for r in rows[30]]
    assert rows[7][0][3] == 15
    assert rows[7][0][6] == pytest.approx(1 - 95 / 200)


def test_listing_age_replay_requires_matching_plan(tmp_path: Path, engine: Path) -> None:
    sources, _ = rotating_case(tmp_path)
    path, _ = prepare_feature_plan(tmp_path / "new", sources, 2)
    generation = dict(
        run.read_json(path),
        schema="grid-portfolio-selection-features-v2",
        bar_minutes=15,
        listing_days_v1=7,
        **_policy(),
    )
    for value in (0, 8, 91, 7.0, "7", True):
        run.write_json(path, dict(generation, listing_days_v1=value))
        failed = subprocess.run(
            [engine, "selection-features", path], capture_output=True, text=True, timeout=20
        )
        assert failed.returncode and "listing_days_v1" in failed.stderr
    descriptor = _prepare(engine, path, generation)
    replay = dict(plan_for(sources, tmp_path, descriptor), **_policy())
    for changed in (replay, dict(replay, listing_days_v1=30)):
        assert "USDT listing policy" in run_failure(engine, changed, tmp_path)
    replay["listing_days_v1"] = 7
    summary = run.engine_run(engine, replay, tmp_path)["summary"]
    assert summary["plan_sha256"] == _scientific_hash(replay)


def test_listing_age_binds_window_file_without_changing_its_observations(
    tmp_path: Path, engine: Path
) -> None:
    abn = engine.with_name("grid_abn")
    if not abn.exists():
        pytest.skip("build grid_abn to verify window binding")
    sources, _ = rotating_case(tmp_path)
    path, _ = prepare_feature_plan(tmp_path / "new", sources, 2)
    raw = run.read_json(path)
    windows = []
    for days in (7, 30, 90):
        generation = dict(
            raw,
            output_file=str(tmp_path / f"{days}.bin"),
            schema="grid-portfolio-selection-features-v2",
            bar_minutes=15,
            listing_days_v1=days,
            **_policy(),
        )
        descriptor = _prepare(engine, path, generation)
        run.write_json(path, dict(selection_features=descriptor, sources=sources))
        output = tmp_path / f"windows-{days}.bin"
        subprocess.run([abn, path, output, "2", "--windows"], check=True, timeout=20)
        windows.append(output.read_bytes())
    assert len({w[:72] for w in windows}) == 3
    assert windows[0][72:] == windows[1][72:] == windows[2][72:]
