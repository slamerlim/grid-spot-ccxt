"""Dated asset identity in the native ranking producer and LIMIT replay."""

import json
import struct
import subprocess
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as runner
from tests.research.test_delist_execution import calendar
from tests.research.test_research_sweep_gap_policy import START, run_failure, source
from tests.research.test_sweep_limit_orders import trades
from tests.research.test_sweep_portfolio_selection import (
    decode_features,
    plan_for,
    prepare_feature_plan,
    result,
)
from tests.research.test_tp_fast_replay import engine as engine
from tests.research.test_tp_fast_replay import recover

Row = dict[str, Any]
MINUTE = 60_000


def identity(venue: str, asset: str, minute: int = 0) -> Row:
    return dict(venue=venue, ticker="ABC", at_ms=START + minute * MINUTE, asset_id=asset)


def markets(root: Path) -> list[Row]:
    # BingX has higher volatility. Neither venue crosses an exit or a second BUY.
    return [
        source(root, venue, "ABC", [100, 100 + change] * 6, list(range(0, 180, 15)))
        for venue, change in (("bingx", 3), ("gate", 1))
    ]


def prepare(
    engine: Path, root: Path, inputs: list[Row], identities: list[Row], *, relist: bool = False
) -> tuple[Row, Path]:
    path, data = prepare_feature_plan(root / "features", inputs, 3)
    features = json.loads(path.read_bytes())
    features.update(
        schema="grid-portfolio-selection-features-v2", bar_minutes=15, observed_bars_v1=True
    )
    selected = [m for m in inputs if m.get("trade", True)]
    plan = plan_for(selected, root / "full", top_k=2)
    plan.update(selection_review_minutes=15, observed_bars_v1=True)
    if identities:
        plan["asset_identity_v1"] = features["asset_identity_v1"] = identities
    if relist:
        gate = selected[1]
        plan["delistings_v1"] = calendar(gate, block=76, stop=80, resume=90)
        features["ticker_resets_v1"] = [
            dict(id=gate["id"], sha256=gate["sha256"], at_ms=START + 90 * MINUTE)
        ]
    runner.write_json(path, features)
    done = subprocess.run([engine, "selection-features", path], capture_output=True, timeout=30)
    assert done.returncode == 0, done.stderr
    plan["selection_features"] = {"parts": json.loads(done.stdout)["parts"]}
    raw = data.read_bytes()
    size = struct.unpack_from("<I", raw, 8)[0]
    meta = json.loads(raw[32 : 32 + size])
    if identities:
        assert meta["asset_identity_v1"] == identities
    else:
        assert "asset_identity_v1" not in meta
    return plan, data


@pytest.mark.parametrize("mode", ["legacy", "same", "different"])
def test_identity_controls_topology_and_one_position_per_asset(
    engine: Path, tmp_path: Path, mode: str
) -> None:
    a, b = markets(tmp_path / "raw")
    # ABC contributes to Gate's topology also as a quote, without being tradable here.
    extra = dict(
        source(tmp_path / "raw", "gate", "Z", [10]),
        id="gate:Z/ABC",
        symbol="Z/ABC",
        quote="ABC",
        trade=False,
    )
    different = mode == "different"
    ids = (
        []
        if mode == "legacy"
        else [
            identity("bingx", "ABC:main"),
            identity("gate", "ABC:other" if different else "ABC:main"),
        ]
    )
    plan, data = prepare(engine, tmp_path, [a, b, extra], ids)
    rows = decode_features(data)
    assert rows[a["id"]][3][:2] == ((1, 1) if different else (2, 3))
    assert rows[b["id"]][3][:2] == ((1, 2) if different else (2, 3))
    full = tmp_path / "full"
    report = result(engine, plan, full)
    buys = [t["source_id"] for t in trades(full) if t["side"] == "BUY"]
    assert sorted(buys) == ([a["id"], b["id"]] if different else [a["id"]])
    selected = report["portfolio_selection"]["end_selected"]
    assert {row["asset_id"] for row in selected} == (
        {"ABC:main", "ABC:other"} if different else {"ABC" if mode == "legacy" else "ABC:main"}
    )


def test_relisting_changes_only_the_new_asset_and_survives_restart(
    engine: Path, tmp_path: Path
) -> None:
    a, b = markets(tmp_path / "raw")
    plan, data = prepare(engine, tmp_path, [a, b], [identity("gate", "ABC:other", 90)], relist=True)
    rows = decode_features(data)
    for market in (a, b):
        assert rows[market["id"]][4][:2] == (2, 2)
        assert rows[market["id"]][9][:2] == (1, 1)
    assert rows[b["id"]][6][3] == 0
    assert rows[a["id"]][6][3] == 15
    full = tmp_path / "full"
    report = result(engine, plan, full)
    # At 90 the old ticker resets. Three new observed bars first give a score at 135.
    assert [(t["source_id"], t["timestamp_ms"]) for t in trades(full)] == [
        (a["id"], START + 45 * MINUTE),
        (b["id"], START + 135 * MINUTE),
    ]
    recover(engine, tmp_path, plan, report, 10)


@pytest.mark.parametrize("missing", ["features", "replay", "neither"])
def test_replay_rejects_changed_or_missing_feature_identity(
    engine: Path, tmp_path: Path, missing: str
) -> None:
    rows = [] if missing == "features" else [identity("gate", "ABC:other")]
    plan, _ = prepare(engine, tmp_path, markets(tmp_path / "raw"), rows)
    if missing == "replay":
        del plan["asset_identity_v1"]
    else:
        plan["asset_identity_v1"] = [identity("gate", "ABC:changed")]
    assert "asset" in run_failure(engine, plan, tmp_path / "full").lower()


@pytest.mark.parametrize("case", ["same_boundary", "unknown", "unbound_change"])
def test_reject_ambiguous_or_unbound_feature_identity(
    tmp_path: Path, engine: Path, case: str
) -> None:
    path, output = prepare_feature_plan(tmp_path / "features", markets(tmp_path / "raw"), 3)
    rows = {
        "same_boundary": [identity("gate", "ABC:main"), identity("gate", "ABC:other")],
        "unknown": [identity("okx", "ABC:other")],
        "unbound_change": [identity("gate", "ABC:other", 90)],
    }
    plan = json.loads(path.read_bytes())
    plan.update(
        schema="grid-portfolio-selection-features-v2", bar_minutes=15, asset_identity_v1=rows[case]
    )
    runner.write_json(path, plan)
    done = subprocess.run([engine, "selection-features", path], capture_output=True, timeout=30)
    assert done.returncode != 0 and b"asset" in done.stderr.lower()
    assert not output.exists()


def test_frozen_position_keeps_its_old_ownership_key(engine: Path, tmp_path: Path) -> None:
    # Gate wins before the suspension. Its frozen lot must still lock ABC on
    # BingX, and no post-relisting price may revalue or sell it.
    a, b = [
        source(tmp_path / "raw", venue, "ABC", [100, 100 + change] * 6, list(range(0, 180, 15)))
        for venue, change in (("bingx", 1), ("gate", 3))
    ]
    plan, _ = prepare(engine, tmp_path, [a, b], [identity("gate", "ABC:other", 90)], relist=True)
    full = tmp_path / "full"
    report = result(engine, plan, full)
    assert [(t["source_id"], t["side"]) for t in trades(full)] == [(b["id"], "BUY")]
    [position] = report["portfolio_selection"]["end_positions"]
    assert position["asset_id"] == "ABC"
    assert position["last_mark_ms"] < START + 80 * MINUTE
    assert not position["buy_enabled"]
    recover(engine, tmp_path, plan, report, 10)
