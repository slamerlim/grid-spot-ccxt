"""Only the research listing graph may include quotes other than USDT."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from scripts import research_sweep as run
from scripts.mr_study import Row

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
        all_quote_listings_v1=True,
        delistings_v1=dict(mode="block_all", calendar_sha256="ef" * 32, events=[]),
        observation_delistings_v1=[],
    )


def _plan(path: Path, policy: Row) -> Row:
    return dict(
        run.read_json(path), schema="grid-portfolio-selection-features-v2", bar_minutes=15, **policy
    )


def _build(engine: Path, path: Path, plan: Row) -> Row:
    run.write_json(path, plan)
    receipt: Row = json.loads(
        subprocess.check_output([engine, "selection-features", path], timeout=20)
    )
    assert receipt["all_quote_listings_v1"] is True and "usdt_listings_v1" not in receipt
    return {"parts": receipt["parts"]}


def test_quote_and_base_counts_respect_time_identity_and_stops(
    tmp_path: Path, engine: Path
) -> None:
    a = source(tmp_path, "gate", "A", [100, 101], [0, 120])
    b = source(tmp_path, "okx", "B", [100], [0])
    cross = dict(
        source(tmp_path / "cross", "gate", "A", [100, 101], [15, 120]),
        id="gate:A/B",
        symbol="A/B",
        quote="B",
        trade=False,
    )
    watch = dict(
        source(tmp_path, "xt", "C", [100], [29]),
        id="xt:C/A",
        symbol="C/A",
        quote="A",
        trade=False,
    )
    excluded = dict(
        source(tmp_path, "htx", "L", [100]),
        id="htx:L/A",
        symbol="L/A",
        quote="A",
        leveraged=True,
        trade=False,
    )
    path, output = prepare_feature_plan(tmp_path / "cache", [a, b, cross, watch, excluded], 3)
    policy = _policy()
    policy["observation_delistings_v1"] = [
        dict(id=watch["id"], sha256=watch["sha256"], stop_ms=START + HOUR, resume_ms=0)
    ]
    resume = START + 2 * HOUR
    policy["delistings_v1"]["events"] = [
        dict(id=a["id"], sha256=a["sha256"], stop_ms=START + 90 * 60_000, resume_ms=resume)
    ]
    policy["ticker_resets_v1"] = [dict(id=a["id"], sha256=a["sha256"], at_ms=resume)]
    policy["asset_identity_v1"] = [dict(venue="gate", ticker="A", asset_id="A2", at_ms=resume)]
    _build(engine, path, _plan(path, policy))
    features = decode_features(output)
    assert set(features) == {a["id"], b["id"]}
    # The same venue can provide several pairs. A close at 00:16 first
    # counts at 00:30. The leveraged product never contributes to A.
    rows = features[a["id"]]
    assert [rows[i][:2] for i in (0, 1, 2, 4)] == [(0, 0), (1, 1), (2, 3), (1, 2)]
    assert features[b["id"]][2][:2] == (2, 2)
    # Identity changes reset both legs of the cross until its next close.
    assert [rows[i][:2] for i in (8, 9)] == [(0, 0), (1, 2)]
    assert [features[b["id"]][i][:2] for i in (8, 9)] == [(1, 1), (2, 2)]


def test_quote_graph_does_not_authorize_non_usdt_trading(tmp_path: Path, engine: Path) -> None:
    market = dict(source(tmp_path, "gate", "A", [100]), id="gate:A/B", quote="B", symbol="A/B")
    path, _ = prepare_feature_plan(tmp_path / "cache", [market], 2)
    plan = _plan(path, _policy())
    for changed, expected in (
        (plan, "trade source must be USDT quoted"),
        (dict(plan, usdt_listings_v1=True), "select one listing policy"),
        (dict(plan, all_quote_listings_v1=False), "select one listing policy"),
    ):
        run.write_json(path, changed)
        failed = subprocess.run(
            [engine, "selection-features", path], capture_output=True, text=True, timeout=20
        )
        assert failed.returncode and expected in failed.stderr


def test_replay_binds_graph_and_calendar(tmp_path: Path, engine: Path) -> None:
    sources, _ = rotating_case(tmp_path)
    watch = dict(
        source(tmp_path, "xt", "A", [100]),
        id="xt:A/B",
        symbol="A/B",
        quote="B",
        trade=False,
    )
    path, _ = prepare_feature_plan(tmp_path / "new", [*sources, watch], 2)
    policy = _policy()
    descriptor = _build(engine, path, _plan(path, policy))
    replay = dict(plan_for(sources, tmp_path, descriptor), **policy)
    usdt = dict(replay, usdt_listings_v1=True)
    del usdt["all_quote_listings_v1"]
    for changed in (
        usdt,
        dict(replay, observation_delistings_v1=[{}]),
        dict(replay, delistings_v1=dict(policy["delistings_v1"], mode="stop_only")),
    ):
        assert "listing policy" in run_failure(engine, changed, tmp_path)
    assert run.engine_run(engine, replay, tmp_path)["summary"]["configurations"]
