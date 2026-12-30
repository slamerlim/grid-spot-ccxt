"""Small independent feature-stream fixtures for the offline selection policy.

The feature rows below are explicitly invented past observations. They test the
consumer's decision timing and order handling; the feature producer has its own
tests for deriving those observations from completed historical candles.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import struct
import subprocess
from fractions import Fraction as F
from pathlib import Path
from statistics import stdev
from typing import Any, cast

import pytest

from scripts import research_sweep as runner
from scripts.results_viewer_jobs import _raw_frames

from .test_research_sweep_gap_policy import START, run_failure, source
from .test_sweep_limit_orders import trades

HOUR = 3_600_000
FEATURE_PLAN = "76" * 32
# E, P, known anchor, validity flags, sigma7, trend7, drawdown30.
Observation = tuple[int, int, float, int, float, float, float]
FeatureWire = tuple[int, int, int, int, float, float, float]


@pytest.fixture
def binary() -> Path:
    value = os.environ.get("GRID_SWEEP_TEST_BINARY")
    if not value or not Path(value).is_file():
        pytest.skip("set GRID_SWEEP_TEST_BINARY to the compiled offline selection engine")
    return Path(value)


def observation(
    sigma: float, *, exchanges: int = 1, pairs: int = 1, anchor: float = 100
) -> Observation:
    return exchanges, pairs, anchor, 15, sigma, 0.1, 0.2


def feature_file(
    path: Path,
    sources: list[dict[str, Any]],
    observations: dict[str, list[Observation]],
    *,
    calendar: list[dict[str, Any]] | None = None,
    resets: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Encode the documented wire format independently of the production writer."""
    ids = sorted(item["id"] for item in sources)
    assert set(ids) == set(observations)
    count = len(observations[ids[0]])
    assert count and all(len(rows) == count for rows in observations.values())
    manifest_sources = [
        dict(market, base=market["symbol"].split("/")[0], quote="USDT", trade=True, topology=True)
        for market in sources
    ]
    manifest = json.dumps(manifest_sources, sort_keys=True, separators=(",", ":")).encode()
    metadata = json.dumps(
        {
            "schema": "grid-portfolio-selection-cache-v1",
            "plan_sha256": FEATURE_PLAN,
            "source_manifest_sha256": hashlib.sha256(manifest).hexdigest(),
            "start_ms": START,
            "end_ms": START + count * HOUR,
            "frame_count": count,
            "sources": manifest_sources,
            "trade_source_ids": ids,
            "feature_contract": {"fixture": "invented_completed_observations"},
            **({"token_units_v1": calendar} if calendar else {}),
            **({"ticker_resets_v1": resets} if resets else {}),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    payload = bytearray(struct.pack("<8sIIQII", b"GRSFTR01", len(metadata), 40, count, len(ids), 0))
    payload.extend(metadata)
    for source_id in ids:
        for exchanges, pairs, anchor, flags, sigma, trend, drawdown in observations[source_id]:
            anchor_bits = struct.unpack("<I", struct.pack("<f", anchor))[0]
            payload.extend(
                struct.pack(
                    "<IIIIddd", exchanges, pairs, anchor_bits, flags, sigma, trend, drawdown
                )
            )
    path.write_bytes(payload)
    return {
        "path": str(path),
        "sha256": hashlib.sha256(payload).hexdigest(),
        "plan_sha256": FEATURE_PLAN,
    }


def plan_for(
    sources: list[dict[str, Any]],
    directory: Path,
    features: dict[str, Any] | None = None,
    *,
    top_k: int | None = 1,
    weight: str = "fixed",
    score: str = "sigma",
) -> dict[str, Any]:
    config: dict[str, Any] = {
        "id": "selection-fixture",
        "step_pct": "10",
        "tp_pct": "15",
        "grid_depth_pct": "30",
        "exchange_tp_pct": None,
        "global_tp_pct": None,
    }
    if top_k is not None:
        config["portfolio_selection_v1"] = {"top_k": top_k, "weight": weight, "score": score}
    plan = runner.make_plan(
        sources,
        directory / "engine",
        "validation",
        configurations=[config],
        threads=1,
        block_bytes=4096,
    )
    plan.update(
        matrix_kind="aggregate_tp_v1",
        statistics_mode="monthly_v1",
        balance_statistics="hourly",
        execution_model="limit_orders_v1",
        chart_mode="on_demand",
        max_timestamp_groups=1,
        trace=True,
    )
    if features is not None:
        plan["selection_features"] = features
    return plan


def result(binary: Path, plan: dict[str, Any], directory: Path) -> dict[str, Any]:
    summary = runner.engine_run(binary, plan, directory)["summary"]
    row: dict[str, Any] = summary["configurations"][0]
    return row


def rotating_case(tmp_path: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    offsets = [0, 1, 60, 61]
    a = source(tmp_path / "prices", "bingx", "A", [100, 90, 70, 120], offsets)
    b = source(tmp_path / "prices", "gate", "B", [100, 100, 100, 100], offsets)
    sources = [a, b]
    features = feature_file(
        tmp_path / "features.bin",
        sources,
        {
            a["id"]: [observation(0.2), observation(0.01)],
            b["id"]: [observation(0.01), observation(0.2)],
        },
    )
    return sources, features


def test_ranking_restores_reserve_before_same_phase_sell(tmp_path: Path, binary: Path) -> None:
    # At hour two A returns to the ranking and immediately crosses SELL. Its
    # pending BUY costs 90 before that sale releases any funds.
    offsets = [0, 1, 60, 61, 120, 121]
    a = source(tmp_path / "prices", "kucoin", "A", [100, 100, 100, 100, 120, 120], offsets)
    b = source(tmp_path / "prices", "kucoin", "B", [50] * 6, offsets)
    sources = [a, b]
    features = feature_file(
        tmp_path / "features.bin",
        sources,
        {
            a["id"]: [observation(x) for x in (0.2, 0.01, 0.2)],
            b["id"]: [observation(x, anchor=50) for x in (0.01, 0.2, 0.01)],
        },
    )
    rows = []
    for mode in ("summary", "daily", "hourly"):
        directory = tmp_path / mode
        plan = plan_for(sources, directory, features)
        plan.update(balance_statistics=mode, trace=False)
        rows.append(result(binary, plan, directory))
    assert rows[0] == rows[1] == rows[2]
    balances = rows[0]["balances"]
    expected = (100 + 50) * F(501, 500) + 90
    assert F(balances["total"]["capital"]) == F(balances["venues"][0]["capital"]) == expected
    assert rows[0]["total"]["sell_count"] == 1


def test_released_pair_still_needs_ranking_for_each_buy(tmp_path: Path, binary: Path) -> None:
    # A never crosses its global SELL. B crosses and re-enters, then drops out
    # of the hourly ranking before a price that crosses its next BUY.
    offsets = [0, 1, 2, 60, 61]
    a = source(tmp_path / "prices", "bingx", "A", [100, 100, 95, 90, 91], offsets)
    b = source(tmp_path / "prices", "gate", "B", [100, 106, 107, 80, 75], offsets)
    c = source(tmp_path / "prices", "htx", "C", [100, 100, 100, 100, 100], offsets)
    sources = [a, b, c]
    features = feature_file(
        tmp_path / "features.bin",
        sources,
        {
            a["id"]: [observation(0.3)] * 2,
            b["id"]: [observation(0.2), observation(0.01)],
            c["id"]: [observation(0.01), observation(0.2)],
        },
    )
    work = tmp_path / "release"
    plan = plan_for(sources, work, features, top_k=2)
    plan["release_closed_pairs_on_global_tp_v1"] = True
    plan["configurations"][0]["global_tp_pct"] = "2"
    cfg = result(binary, plan, work)
    events = trades(work)
    assert cfg["aggregate_cycles"]["global"]["pending_original_positions"] == 1
    assert [
        e["timestamp_ms"] for e in events if e["source_id"] == b["id"] and e["side"] == "BUY"
    ] == [START, START + 121_000]
    assert next(e["timestamp_ms"] for e in events if e["source_id"] == c["id"]) >= START + HOUR


def test_disabled_policy_preserves_existing_exact_trades_and_results(
    tmp_path: Path, binary: Path
) -> None:
    sources, features = rotating_case(tmp_path)
    baseline = tmp_path / "baseline"
    with_features = tmp_path / "with-features"
    baseline_plan = plan_for(sources, baseline, top_k=None)
    baseline_plan["balance_statistics"] = "summary"
    before = result(binary, baseline_plan, baseline)
    mixed_plan = plan_for(sources, with_features, features, top_k=None)
    mixed_plan["balance_statistics"] = "summary"
    selected_config = dict(
        mixed_plan["configurations"][0],
        id="enabled-neighbor",
        portfolio_selection_v1={"top_k": 1, "weight": "fixed", "score": "sigma"},
    )
    mixed_plan["configurations"].append(selected_config)
    after = result(binary, mixed_plan, with_features)
    assert after == before
    expected = trades(baseline)
    observed = [row for row in trades(with_features) if row["config_id"] == "selection-fixture"]
    assert observed == expected


def frozen_profile(
    cid: str, stale_depth: int | str, maturity_days: int, *, paused: bool
) -> dict[str, Any]:
    result: dict[str, Any] = dict(
        id=cid,
        step_pct="10",
        tp_pct="2.5",
        grid_depth_pct="50",
        exchange_tp_pct="11.5",
        global_tp_pct="7.5",
        stale_first_buy_depth_pct=stale_depth,
        stale_first_buy_age_days=70,
        stale_first_buy_only_first_entry_v1=True,
        stale_initial_position_tp_pct="4",
        first_coin_tp_unlock_v1=True,
        first_coin_tp_unlock_age_days=30,
        first_coin_tp_sample_age_at_entry=True,
        slow_third_buy_cap_v1=True,
        slow_third_buy_days=6,
        mature_global_tp_v1={"days": maturity_days, "tp_pct": "7.375"},
    )
    if paused:
        result["slow_third_buy_pause_days"] = 21
    return result


def test_profile_parameters_distinguish_profiles_in_one_batch(tmp_path: Path, binary: Path) -> None:
    offsets = [0, 70 * 1440, 160 * 1440]
    market = source(tmp_path / "prices", "okx", "A", [100, 80, 80], offsets)
    batch = tmp_path / "profiles"
    plan = plan_for([market], batch, top_k=None)
    profiles = [
        frozen_profile("early", 15, 0, paused=False),
        frozen_profile("medium", "15.75", 150, paused=True),
        frozen_profile("late", "16", 180, paused=True),
    ]
    plan.update(selection_control_v1=True, balance_statistics="summary", configurations=profiles)
    rows = runner.engine_run(binary, plan, batch)["summary"]["configurations"]
    assert [row["id"] for row in rows] == ["early", "medium", "late"]
    assert [row["aggregate_cycles"]["global"].get("mature_target", False) for row in rows] == [
        True,
        True,
        False,
    ]
    opened: dict[str, F] = {}
    for item in trades(batch):
        if item["side"] == "BUY":
            opened.setdefault(item["config_id"], F(item["price"]))
    assert opened == {"early": F(85), "medium": F("84.25"), "late": F(84)}


def test_frozen_third_buy_lock_releases_only_when_a_pause_was_declared(
    tmp_path: Path, binary: Path
) -> None:
    offsets = [0, 1, 2, 3, 4, 11 * 1440, 32 * 1440]
    market = source(tmp_path / "prices", "okx", "A", [100, 89, 100, 80, 74, 66, 59], offsets)
    batch = tmp_path / "third-buy"
    plan = plan_for([market], batch, top_k=None)
    plan.update(
        selection_control_v1=True,
        balance_statistics="summary",
        configurations=[
            frozen_profile("locked", 15, 150, paused=False),
            frozen_profile("paused", 15, 150, paused=True),
        ],
    )
    runner.engine_run(binary, plan, batch)
    after_pause = [
        (row["config_id"], F(row["price"]))
        for row in trades(batch)
        if row["side"] == "BUY" and row["timestamp_ms"] >= START + offsets[-1] * 60_000
    ]
    assert after_pause == [("paused", F("60.52"))]


def test_selection_batches_can_exceed_old_128_limit(tmp_path: Path, binary: Path) -> None:
    markets, features = rotating_case(tmp_path)
    batch = tmp_path / "large-batch"
    plan = plan_for(markets, batch, features)
    config = plan["configurations"][0]
    plan.update(
        balance_statistics="summary",
        trace=False,
        configurations=[
            dict(
                config,
                id=f"cfg-{step}-{depth}",
                step_pct=f"{step / 2:.1f}",
                grid_depth_pct=str(depth),
            )
            for step in range(1, 21)
            for depth in range(30, 61, 5)
        ],
    )
    summary = runner.engine_run(binary, plan, batch)["summary"]
    assert summary["configuration_count"] == 140
    assert all("portfolio_selection" in row for row in summary["configurations"])


def test_rotation_cancels_buys_but_retains_inventory_until_its_tp(
    tmp_path: Path, binary: Path
) -> None:
    sources, features = rotating_case(tmp_path)
    directory = tmp_path / "rotation"
    report = result(binary, plan_for(sources, directory, features), directory)
    rows = trades(directory)
    old = [trade for trade in rows if trade["source_id"] == sources[0]["id"]]
    # At the rotation A drops through every pending lower BUY. The old BUY
    # reservation must be cancelled before that observation, while its TP stays.
    assert [(row["side"], F(row["price"]), row["timestamp_ms"]) for row in old] == [
        ("BUY", F(100), START),
        ("SELL", F(115), START + HOUR + 60_000),
    ]
    new = [trade for trade in rows if trade["source_id"] == sources[1]["id"]]
    assert new and all(row["timestamp_ms"] >= START + HOUR for row in new)
    selection = report["portfolio_selection"]
    assert selection["rotations"] >= 1
    assert F(selection["peak_draining_cost"]) >= 100
    assert F(selection["draining_cost_minutes"]) > 0
    assert {row["source_id"] for row in selection["end_selected"]} == {sources[1]["id"]}


def test_shared_ladder_cache_is_deterministic_with_parallel_configurations(
    tmp_path: Path, binary: Path
) -> None:
    sources, features = rotating_case(tmp_path)
    serial = tmp_path / "serial"
    parallel = tmp_path / "parallel"
    plan = plan_for(sources, serial, features, weight="raw")
    plan.update(balance_statistics="summary", selection_optimizations=False, selection_profile=True)
    plan["configurations"].append(
        dict(
            plan["configurations"][0],
            id="other-weight",
            portfolio_selection_v1={"top_k": 1, "score": "sigma", "weight": "sqrt"},
        )
    )
    expected = runner.engine_run(binary, plan, serial)["summary"]
    plan.update(
        output_dir=str(parallel / "engine"),
        threads=2,
        scheduler="dynamic",
        selection_optimizations=True,
    )
    actual = runner.engine_run(binary, plan, parallel)["summary"]
    assert actual["configurations"] == expected["configurations"]
    assert actual["plan_sha256"] == expected["plan_sha256"]
    assert actual["selection_profile"]["ladder_cache_hits"] > 0
    assert actual["selection_profile"]["dispatch_feature_seconds"] > 0


def test_ladder_cache_distinguishes_rounded_seed_from_hourly_anchor(
    tmp_path: Path, binary: Path
) -> None:
    market = source(tmp_path / "prices", "okx", "A", [101, 69])
    market["rules"]["price_tick"] = "10"
    features = feature_file(
        tmp_path / "features.bin", [market], {market["id"]: [observation(0.2, anchor=101)]}
    )
    report = result(binary, plan_for([market], tmp_path / "run", features), tmp_path / "run")
    summary = report["portfolio_selection"]
    (selected,) = summary["end_selected"]
    assert F(selected["weight_limit"]) == F("340.68")
    assert F(selected["cycle_limit"]) == F("280.56")
    assert [F(row["price"]) for row in trades(tmp_path / "run") if row["side"] == "BUY"] == [
        110,
        90,
        80,
    ]


@pytest.mark.parametrize("venue_seats", [False, True])
def test_one_asset_uses_one_venue_and_cannot_switch_while_old_inventory_remains(
    tmp_path: Path, binary: Path, venue_seats: bool
) -> None:
    offsets = [0, 1, 60, 61, 120, 121]
    a = source(tmp_path / "prices", "bingx", "A", [100, 90, 70, 120, 120, 120], offsets)
    other = source(tmp_path / "prices", "gate", "A", [100] * len(offsets), offsets)
    observations = {
        a["id"]: [observation(s, exchanges=2, pairs=2) for s in (0.2, 0.01, 0.01)],
        other["id"]: [observation(s, exchanges=2, pairs=2) for s in (0.01, 0.2, 0.2)],
    }
    sources = [a, other]
    features = feature_file(tmp_path / "features.bin", sources, observations)
    directory = tmp_path / "venues"
    plan = plan_for(sources, directory, features, top_k=2)
    if venue_seats:
        plan["configurations"][0]["portfolio_selection_v1"]["one_per_venue"] = True
    report = result(binary, plan, directory)
    rows = trades(directory)
    held: dict[str, F] = {}
    for row in rows:
        venue = row["source_id"]
        quantity = F(row["quantity"])
        held[venue] = held.get(venue, F()) + (quantity if row["side"] == "BUY" else -quantity)
        assert all(amount >= 0 for amount in held.values())
        assert sum(amount > 0 for amount in held.values()) <= 1
    first_new_buy = next(
        row for row in rows if row["source_id"] == other["id"] and row["side"] == "BUY"
    )
    old_sale = next(row for row in rows if row["source_id"] == a["id"] and row["side"] == "SELL")
    assert first_new_buy["timestamp_ms"] >= old_sale["timestamp_ms"]
    assert len(report["portfolio_selection"]["end_selected"]) == 1


def test_venue_seats_after_best_venue_then_fill_in_rank_order(tmp_path: Path, binary: Path) -> None:
    ratings = [
        ("bingx", "A", 1.0),
        ("bingx", "B", 0.9),
        ("bingx", "C", 0.9),
        ("gate", "A", 1.0),
        ("gate", "D", 0.1),
        ("xt", "A", 0.99),
        ("htx", "E", 0.0),
    ]
    sources = [
        source(tmp_path / "prices", venue, asset, [100, 100], [0, 60])
        for venue, asset, _ in ratings
    ]
    features = feature_file(
        tmp_path / "features.bin",
        sources,
        {
            market["id"]: [observation(score, exchanges=int(score > 0))] * 2
            for market, (_, _, score) in zip(sources, ratings, strict=True)
        },
    )
    full = tmp_path / "ranked"
    plan = plan_for(sources, full, features, top_k=3)
    global_cfg = plan["configurations"][0]
    plan["configurations"].append(
        dict(
            global_cfg,
            id="represented",
            portfolio_selection_v1=dict(global_cfg["portfolio_selection_v1"], one_per_venue=True),
        )
    )
    # Exercise the prepared and reference rankers. Detailed trace disables early termination.
    plan.update(trace=False, balance_statistics="summary", threads=2, scheduler="dynamic")
    expected = runner.engine_run(binary, plan, full)["summary"]["configurations"]
    assert [
        {r["source_id"] for r in cfg["portfolio_selection"]["end_selected"]} for cfg in expected
    ] == [
        {"bingx:A/USDT", "bingx:B/USDT", "bingx:C/USDT"},
        {"bingx:A/USDT", "bingx:B/USDT", "gate:D/USDT"},
    ]
    assert "one_per_venue" not in expected[0]["portfolio_selection"]
    assert expected[1]["portfolio_selection"]["one_per_venue"] is True
    serial = tmp_path / "serial"
    slow = dict(plan, output_dir=str(serial / "engine"), threads=1, selection_optimizations=False)
    assert runner.engine_run(binary, slow, serial)["summary"]["configurations"] == expected
    paused, resumed = tmp_path / "paused", tmp_path / "resumed"
    stopped = dict(
        plan, output_dir=str(paused / "engine"), stop_after_blocks=1, max_timestamp_groups=1
    )
    runner.engine_run(binary, stopped, paused, expected_codes=(3,))
    resumed.mkdir()
    resumed_plan = runner.copy_checkpoint(binary, paused, resumed)
    assert runner.engine_run(binary, resumed_plan, resumed)["summary"]["configurations"] == expected


def test_full_ladder_plan_includes_minimum_seed_floor_level_and_exact_buy_fees(
    tmp_path: Path, binary: Path
) -> None:
    market = source(tmp_path / "prices", "okx", "A", [100, 69])
    market["rules"]["price_tick"] = "10"
    features = feature_file(tmp_path / "features.bin", [market], {market["id"]: [observation(0.2)]})
    directory = tmp_path / "ladder"
    report = result(binary, plan_for([market], directory, features), directory)
    buys = [row for row in trades(directory) if row["side"] == "BUY"]
    assert [F(row["price"]) for row in buys] == [100, 90, 80, 70]
    assert all(F(row["quantity"]) == 1 for row in buys)
    assert sum(F(row["cost"]) + F(row["fee"]) for row in buys) == F("340.68")
    assert F(report["portfolio_selection"]["peak_planned_ladders"]) == F("340.68")
    assert report["portfolio_selection"]["end_open_positions"] == 1


@pytest.mark.parametrize(("weight", "limit_ratio"), [("raw", 9), ("sqrt", 3)])
def test_weight_changes_grid_density_without_increasing_minimum_buy_size(
    tmp_path: Path, binary: Path, weight: str, limit_ratio: int
) -> None:
    a = source(tmp_path / "prices", "bingx", "A", [100, 69])
    b = source(tmp_path / "prices", "gate", "B", [100, 69])
    for market in (a, b):
        market["rules"].update(amount_tick="0.1", min_amount="0.1", min_cost="5")
    features = feature_file(
        tmp_path / "features.bin",
        [a, b],
        {
            a["id"]: [observation(0.2)],
            b["id"]: [observation(0.1, exchanges=3, pairs=3)],
        },
    )
    directory = tmp_path / "weights"
    report = result(
        binary, plan_for([a, b], directory, features, top_k=2, weight=weight), directory
    )
    selected = {row["source_id"]: row for row in report["portfolio_selection"]["end_selected"]}
    assert set(selected) == {a["id"], b["id"]}
    assert F(selected[b["id"]]["weight_limit"]) == (
        limit_ratio * F(selected[a["id"]]["weight_limit"])
    )
    assert F(selected[b["id"]]["cycle_step_pct"]) < F(selected[a["id"]]["cycle_step_pct"])
    for row in selected.values():
        assert F(row["cost"]) <= F(row["weight_limit"])
    buys = [row for row in trades(directory) if row["side"] == "BUY"]
    assert all(F(row["quantity"]) == F("0.1") and F(row["cost"]) >= 5 for row in buys)
    assert sum(row["source_id"] == b["id"] for row in buys) > sum(
        row["source_id"] == a["id"] for row in buys
    )


@pytest.mark.parametrize(("score", "selected_venue"), [("sigma", "bingx"), ("protected", "gate")])
def test_protected_score_penalizes_directional_drawdown_without_removing_asset(
    tmp_path: Path, binary: Path, score: str, selected_venue: str
) -> None:
    a = source(tmp_path / "prices", "bingx", "A", [100])
    b = source(tmp_path / "prices", "gate", "B", [100])
    features = feature_file(
        tmp_path / "features.bin",
        [a, b],
        {
            a["id"]: [(1, 1, 100, 15, 0.2, 0.99, 0.7)],
            b["id"]: [(1, 1, 100, 15, 0.1, 0.0, 0.0)],
        },
    )
    directory = tmp_path / "scores"
    result(binary, plan_for([a, b], directory, features, score=score), directory)
    rows = trades(directory)
    assert rows and all(row["source_id"].startswith(selected_venue + ":") for row in rows)


def test_future_feature_changes_cannot_change_preceding_trades(
    tmp_path: Path, binary: Path
) -> None:
    sources, features = rotating_case(tmp_path)
    changed = feature_file(
        tmp_path / "future-changed.bin",
        sources,
        {
            sources[0]["id"]: [observation(0.2), observation(0.9, exchanges=7, pairs=70)],
            sources[1]["id"]: [observation(0.01), observation(0.001)],
        },
    )
    first, second = tmp_path / "first", tmp_path / "second"
    result(binary, plan_for(sources, first, features, weight="raw"), first)
    result(binary, plan_for(sources, second, changed, weight="raw"), second)
    before = [row for row in trades(first) if row["timestamp_ms"] < START + HOUR]
    after = [row for row in trades(second) if row["timestamp_ms"] < START + HOUR]
    assert before and after == before
    assert trades(second) != trades(first)


def test_rotation_checkpoint_and_relocated_feature_cache_match_uninterrupted_run(
    tmp_path: Path, binary: Path
) -> None:
    sources, features = rotating_case(tmp_path)
    full = tmp_path / "full"
    plan = plan_for(sources, full, features)
    plan["selection_decision_trace"] = True
    expected = result(binary, plan, full)
    events = [
        row
        for row in _raw_frames(full / "engine/series.bin")
        if row.get("kind") == "selection_decision_v1"
    ]
    assert [
        (row["reason"], row["source_id"], row["allowed"])
        for row in events
        if row["action"] == "ranking"
    ] == [
        ("top", sources[0]["id"], True),
        ("outside_top", sources[0]["id"], False),
        ("top", sources[1]["id"], True),
    ]
    paused = tmp_path / "paused"
    stopped = dict(plan, output_dir=str(paused / "engine"), stop_after_blocks=3)
    runner.engine_run(binary, stopped, paused, expected_codes=(3,))
    restored = tmp_path / "restored"
    restored.mkdir()
    resumed = runner.copy_checkpoint(binary, paused, restored)
    assert result(binary, resumed, restored) == expected
    for name in ("trades.jsonl", "pairs.jsonl", "series.bin"):
        assert (restored / "engine" / name).read_bytes() == (full / "engine" / name).read_bytes()

    copied_cache = tmp_path / "cache-copy.bin"
    copied_cache.write_bytes(Path(features["path"]).read_bytes())
    copied = tmp_path / "copied"
    relocated = dict(features, path=str(copied_cache))
    copied_plan = plan_for(sources, copied, relocated)
    copied_plan["max_timestamp_groups"] = 64
    copied_plan["grid_level_cache"] = False
    assert result(binary, copied_plan, copied) == expected
    assert trades(copied) == trades(full)


def test_top_100_ranks_distinct_assets(tmp_path: Path, binary: Path) -> None:
    markets = [source(tmp_path / "prices", "gate", f"COIN{i}", [100, 100]) for i in range(101)]
    features = feature_file(
        tmp_path / "features.bin",
        markets,
        {s["id"]: [observation((i + 1) / 1000)] for i, s in enumerate(markets)},
    )
    work = tmp_path / "top100"
    selected = result(binary, plan_for(markets, work, features, top_k=100), work)[
        "portfolio_selection"
    ]
    assert selected["top_k"] == len(selected["end_selected"]) == 100
    assert {s["source_id"] for s in selected["end_selected"]} == {s["id"] for s in markets[1:]}


@pytest.mark.parametrize("k", [200, 300])
def test_wide_top_keeps_venue_seat_and_resumes(tmp_path: Path, binary: Path, k: int) -> None:
    # More than 256 sources exercise the shared ranking's early stop. The
    # lowest-scoring source wins the second venue's only reserved seat.
    markets = [
        source(tmp_path / "prices", "gate" if i else "okx", f"COIN{i}", [100, 90])
        for i in range(max(258, k + 2))
    ]
    features = feature_file(
        tmp_path / "features.bin",
        markets,
        {s["id"]: [observation((i + 1) / 1000)] for i, s in enumerate(markets)},
    )
    full = tmp_path / "full"
    plan = plan_for(markets, full, features, top_k=k, score="protected")
    plan.update(
        trace=False, balance_statistics="summary", block_bytes=131072, wide_control_risk_v1=True
    )
    plan["configurations"][0]["portfolio_selection_v1"]["one_per_venue"] = True
    expected = result(binary, plan, full)
    selected = expected["portfolio_selection"]["end_selected"]
    assert len(selected) == k
    assert {s["source_id"] for s in selected} == {s["id"] for s in [markets[0], *markets[1 - k :]]}
    reference = tmp_path / "reference"
    slow = dict(plan, output_dir=str(reference / "engine"), selection_optimizations=False)
    assert result(binary, slow, reference) == expected
    paused, resumed = tmp_path / "paused", tmp_path / "resumed"
    stopped = dict(plan, output_dir=str(paused / "engine"), stop_after_blocks=1)
    runner.engine_run(binary, stopped, paused, expected_codes=(3,))
    resumed.mkdir()
    assert result(binary, runner.copy_checkpoint(binary, paused, resumed), resumed) == expected


@pytest.mark.parametrize(
    "policy",
    [
        {"top_k": 0, "weight": "fixed", "score": "sigma"},
        {"top_k": 301, "weight": "fixed", "score": "sigma"},
        {"top_k": 2**32 + 200, "weight": "fixed", "score": "sigma"},
        {"top_k": 1, "weight": "unknown", "score": "sigma"},
        {"top_k": 1, "weight": "fixed", "score": "unknown"},
        {"top_k": 3, "weight": "fixed", "score": "sigma", "one_per_venue": "true"},
        *[
            dict(top_k=1, weight="fixed", score="sigma", first_buy_confirm_reviews=value)
            for value in (0, 3, True, 1.5, 2**32 + 2)
        ],
    ],
)
def test_invalid_selection_policy_refuses_financial_publication(
    tmp_path: Path, binary: Path, policy: dict[str, Any]
) -> None:
    sources, features = rotating_case(tmp_path)
    directory = tmp_path / "invalid"
    plan = plan_for(sources, directory, features)
    plan["configurations"][0]["portfolio_selection_v1"] = policy
    assert "selection" in run_failure(binary, plan, directory).lower()


def test_confirm_first_buy_on_same_venue_then_reenter_without_waiting(
    tmp_path: Path, binary: Path
) -> None:
    offsets = [0, 60, 120, 121, 122]
    sources = [
        source(tmp_path / "prices", v, "A", [100, 100, 100, 120, 90], offsets)
        for v in ("gate", "okx")
    ]
    features = feature_file(
        tmp_path / "features.bin",
        sources,
        {
            sources[0]["id"]: [observation(x) for x in (0.5, 0.1, 0.1)],
            sources[1]["id"]: [observation(x) for x in (0.1, 0.5, 0.5)],
        },
    )
    full = tmp_path / "full"
    plan = plan_for(sources, full, features)
    plan["configurations"][0]["portfolio_selection_v1"]["first_buy_confirm_reviews"] = 2
    expected = result(binary, plan, full)
    events = trades(full)
    assert {e["source_id"] for e in events} == {sources[1]["id"]}
    assert events[0]["timestamp_ms"] == START + 2 * HOUR
    assert any(e["side"] == "SELL" and e["timestamp_ms"] == START + 121 * 60_000 for e in events)
    assert any(e["side"] == "BUY" and e["timestamp_ms"] == START + 122 * 60_000 for e in events)
    assert expected["portfolio_selection"]["first_buy_confirm_reviews"] == 2

    # Stop between the first and second OKX reviews, then after confirmation.
    for blocks in (2, 3):
        paused, restored = tmp_path / f"paused-{blocks}", tmp_path / f"restored-{blocks}"
        stopped = dict(plan, output_dir=str(paused / "engine"), stop_after_blocks=blocks)
        runner.engine_run(binary, stopped, paused, expected_codes=(3,))
        restored.mkdir()
        resumed = runner.copy_checkpoint(binary, paused, restored)
        assert result(binary, resumed, restored) == expected
        assert trades(restored) == events


def test_missing_review_cancels_pending_first_buy_until_reconfirmed(
    tmp_path: Path, binary: Path
) -> None:
    a = source(tmp_path, "gate", "A", [100, 100, 120, 70, 65, 62], [0, 60, 61, 180, 181, 240])
    features = feature_file(tmp_path / "features.bin", [a], {a["id"]: [observation(1)] * 5})
    work = tmp_path / "run"
    plan = plan_for([a], work, features)
    plan["configurations"][0]["portfolio_selection_v1"]["first_buy_confirm_reviews"] = 2
    result(binary, plan, work)
    assert [(e["timestamp_ms"] - START, e["side"]) for e in trades(work)] == [
        (HOUR, "BUY"),
        (61 * 60_000, "SELL"),
        (4 * HOUR, "BUY"),
    ]


@pytest.mark.parametrize("close_outside", [False, True])
def test_confirmation_gates_only_new_positions_while_open_sells_keep_their_tp(
    tmp_path: Path, binary: Path, close_outside: bool
) -> None:
    offsets = [0, 60, 61, 120, 121, 180, 181, 182, 240]
    high = 120 if close_outside else 70
    a = source(tmp_path, "gate", "A", [100, 100, 100, 70, high, 70, 140, 60, 62], offsets)
    b = source(tmp_path, "okx", "B", [100] * len(offsets), offsets)
    features = feature_file(
        tmp_path / "features.bin",
        [a, b],
        {
            a["id"]: [observation(x) for x in (1, 1, 0, 1, 1)],
            b["id"]: [observation(x) for x in (0, 0, 1, 0, 0)],
        },
    )
    work = tmp_path / "run"
    plan = plan_for([a, b], work, features)
    plan["configurations"][0]["portfolio_selection_v1"]["first_buy_confirm_reviews"] = 2
    result(binary, plan, work)
    events = [
        (e["side"], (e["timestamp_ms"] - START) // 60_000)
        for e in trades(work)
        if e["source_id"] == a["id"]
    ]
    assert events[0] == ("BUY", 60)
    assert not any(s == "BUY" and 120 <= t < 180 for s, t in events)
    assert (("BUY", 180) in events) == (not close_outside)
    assert ("SELL", 121 if close_outside else 181) in events
    assert ("BUY", 182) not in events
    assert events[-1] == ("BUY", 240)


def test_one_review_matches_legacy_and_two_reviews_can_share_a_batch(
    tmp_path: Path, binary: Path
) -> None:
    sources, features = rotating_case(tmp_path)
    work = tmp_path / "default"
    plan = plan_for(sources, work, features)
    plan.update(balance_statistics="summary", trace=False)
    previous = result(binary, plan, work)
    explicit = tmp_path / "explicit"
    control = plan["configurations"][0]
    control["portfolio_selection_v1"]["first_buy_confirm_reviews"] = 1
    challenger = dict(
        control,
        id="wait-two",
        portfolio_selection_v1=dict(control["portfolio_selection_v1"], first_buy_confirm_reviews=2),
    )
    both = dict(
        plan, configurations=[control, challenger], threads=2, output_dir=str(explicit / "engine")
    )
    rows = runner.engine_run(binary, both, explicit)["summary"]["configurations"]
    assert rows[0] == previous
    assert rows[1]["total"]["buy_count"] == 0


def test_changed_feature_bytes_and_source_bindings_are_rejected(
    tmp_path: Path, binary: Path
) -> None:
    sources, features = rotating_case(tmp_path)
    cache = Path(features["path"])
    contents = cache.read_bytes()
    cache.write_bytes(contents[:-1] + bytes([contents[-1] ^ 1]))
    directory = tmp_path / "corrupt"
    assert (
        "feature" in run_failure(binary, plan_for(sources, directory, features), directory).lower()
    )

    cache.write_bytes(contents)
    changed_sources = [
        source(tmp_path / "changed-prices", "bingx", "A", [101, 90, 70, 120], [0, 1, 60, 61]),
        sources[1],
    ]
    directory = tmp_path / "changed-source"
    assert (
        "feature"
        in run_failure(binary, plan_for(changed_sources, directory, features), directory).lower()
    )


def prepare_feature_plan(
    directory: Path, sources: list[dict[str, Any]], hours: int
) -> tuple[Path, Path]:
    directory.mkdir()
    manifest = [
        dict(
            market,
            base=market.get("base", market["symbol"].split("/")[0]),
            quote=market.get("quote", "USDT"),
            trade=market.get("trade", True),
            topology=market.get("topology", True),
        )
        for market in sources
    ]
    raw = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    output, plan = directory / "features.bin", directory / "feature-plan.json"
    runner.write_json(
        plan,
        {
            "schema": "grid-portfolio-selection-features-v1",
            "output_file": str(output),
            "sources": manifest,
            "source_manifest_sha256": hashlib.sha256(raw).hexdigest(),
            "start_ms": START,
            "end_ms": START + hours * HOUR,
        },
    )
    return plan, output


def produce_features(binary: Path, plan: Path) -> dict[str, Any]:
    completed = subprocess.run(
        [str(binary), "selection-features", str(plan)],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    receipt: dict[str, Any] = json.loads(completed.stdout)
    path = Path(receipt["path"])
    assert hashlib.sha256(path.read_bytes()).hexdigest() == receipt["sha256"]
    assert not Path(str(path) + ".partial").exists()
    return receipt


def decode_features(path: Path) -> dict[str, list[FeatureWire]]:
    raw = path.read_bytes()
    magic, metadata_size, row_size, frames, count, reserved = struct.unpack_from("<8sIIQII", raw)
    assert magic == b"GRSFTR01" and row_size == 40 and reserved == 0
    metadata = json.loads(raw[32 : 32 + metadata_size])
    assert len(metadata["trade_source_ids"]) == count
    assert len(raw) == 32 + metadata_size + count * frames * row_size
    rows: dict[str, list[FeatureWire]] = {}
    for index, source_id in enumerate(metadata["trade_source_ids"]):
        rows[source_id] = [
            cast(
                FeatureWire,
                struct.unpack_from(
                    "<IIIIddd", raw, 32 + metadata_size + (index * frames + frame) * row_size
                ),
            )
            for frame in range(frames)
        ]
    return rows


def test_feature_producer_completed_hours_warmup_statistics_and_gap_reset(
    tmp_path: Path, binary: Path
) -> None:
    # The largest fixture is 43,319 candles (about 1 MiB), with one missing
    # minute after the complete 720-close drawdown window.
    omitted = 720 * 60 + 30
    offsets = [minute for minute in range(722 * 60) if minute != omitted]
    prices = [float(100 + (minute // 60) % 2) for minute in offsets]
    market = source(tmp_path / "prices", "okx", "A", prices, offsets)
    plan, output = prepare_feature_plan(tmp_path / "prepared", [market], 723)
    produce_features(binary, plan)
    rows = decode_features(output)[market["id"]]
    assert rows[0][3] == 0
    assert rows[168][3] == 1  # 168 closes supply only 167 returns.
    assert rows[169][3] == 7
    closes = [float(100 + hour % 2) for hour in range(169)]
    returns = [math.log(right / left) for left, right in zip(closes[:-1], closes[1:], strict=True)]
    assert rows[169][4] == pytest.approx(stdev(returns) * math.sqrt(24), rel=1e-12)
    assert rows[169][5] == pytest.approx(abs(sum(returns)) / sum(map(abs, returns)), abs=1e-12)
    assert rows[719][3] == 7
    assert rows[720][3] == 15
    assert rows[720][6] == pytest.approx(1 - 100 / 101, abs=1e-15)
    assert rows[721][3] == 0  # A missing minute invalidates the entire hourly close.
    assert rows[722][3] == 1  # Both lookback windows must warm up again.
    assert rows[722][4:] == (0, 0, 0)


def test_topology_counts_quote_roles_and_expires_at_exact_thirty_day_boundary(
    tmp_path: Path, binary: Path
) -> None:
    a = source(tmp_path / "prices", "bingx", "A", [100], [59])
    quote_role = dict(
        source(tmp_path / "prices", "gate", "B", [100], [59]),
        id="gate:B/A",
        symbol="B/A",
        base="B",
        quote="A",
        trade=False,
    )
    extra_pair = dict(
        source(tmp_path / "prices", "gate", "A", [100], [59]),
        id="gate:A/USDC",
        symbol="A/USDC",
        base="A",
        quote="USDC",
        trade=False,
    )
    later = dict(
        source(tmp_path / "prices", "okx", "C", [100], [119]),
        id="okx:C/A",
        symbol="C/A",
        base="C",
        quote="A",
        trade=False,
    )
    plan, output = prepare_feature_plan(
        tmp_path / "prepared", [a, quote_role, extra_pair, later], 724
    )
    produce_features(binary, plan)
    rows = decode_features(output)[a["id"]]
    assert rows[0][:2] == (0, 0)
    assert rows[1][:2] == (2, 3)  # Two Gate markets count once in E, twice in P.
    assert rows[2][:2] == rows[720][:2] == (3, 4)
    assert rows[721][:2] == (1, 1)  # Three candles are exactly on the excluded edge.
    assert rows[722][:2] == (0, 0)


def test_feature_producer_future_append_preserves_every_previous_decoded_frame(
    tmp_path: Path, binary: Path
) -> None:
    prices = [float(100 + (minute // 60) % 2) for minute in range(169 * 60)]
    before = source(tmp_path / "before", "okx", "A", prices)
    after = source(tmp_path / "after", "okx", "A", [*prices, *([25.0] * 60)])
    first_plan, first_output = prepare_feature_plan(tmp_path / "first", [before], 171)
    second_plan, second_output = prepare_feature_plan(tmp_path / "second", [after], 171)
    first_receipt = produce_features(binary, first_plan)
    second_receipt = produce_features(binary, second_plan)
    first = decode_features(first_output)[before["id"]]
    second = decode_features(second_output)[after["id"]]
    assert first[:170] == second[:170]
    assert first[170] != second[170]
    assert first_receipt["sha256"] != second_receipt["sha256"]


def test_feature_publication_is_exclusive_and_preserves_failed_partial(
    tmp_path: Path, binary: Path
) -> None:
    market = source(tmp_path / "prices", "okx", "A", [100])
    plan, output = prepare_feature_plan(tmp_path / "prepared", [market], 2)
    produce_features(binary, plan)
    original = output.read_bytes()
    repeated = subprocess.run(
        [str(binary), "selection-features", str(plan)], capture_output=True, timeout=30, check=False
    )
    assert repeated.returncode != 0 and output.read_bytes() == original

    bad_plan, bad_output = prepare_feature_plan(
        tmp_path / "failed", [dict(market, sha256="00" * 32)], 2
    )
    failure = subprocess.run(
        [str(binary), "selection-features", str(bad_plan)],
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert failure.returncode != 0
    assert not bad_output.exists()
    assert Path(str(bad_output) + ".partial").is_file()


def _unit_event(market: dict[str, Any], before: int, at: int, old: int, new: int) -> dict[str, Any]:
    return dict(
        id=market["id"],
        sha256=market["sha256"],
        before_ms=START + before * 60_000,
        suspension_ms=START + (before + 1) * 60_000,
        at_ms=START + at * 60_000,
        old_units=old,
        new_units=new,
        url="https://example.org/test-token-swap",
    )


@pytest.mark.parametrize("observed", [False, True])
def test_unit_changes_preserve_ranking_and_native_anchors(
    tmp_path: Path, binary: Path, observed: bool
) -> None:
    # A 1000:1 consolidation, then a 1:10 split inside a bar. B is a control
    # quoted in one unchanged denomination. Preserve the real 25% fall on A.
    boundary = 720 * 60
    split = boundary + 75
    before = boundary - (145 if observed else 1)
    minutes = [m for m in range(boundary + 180) if m <= before or m >= boundary]
    prices = [100 + m // 60 % 2 if m < boundary else 75 + m // 60 % 2 for m in minutes]
    native = [
        p * (1 if m < boundary else 1000 if m < split else 100)
        for m, p in zip(minutes, prices, strict=True)
    ]
    a = source(tmp_path / "prices", "gate", "A", native, minutes)
    b = source(tmp_path / "prices", "gate", "B", prices, minutes)
    events = [_unit_event(a, before, boundary, 1000, 1), _unit_event(a, split - 1, split, 1, 10)]
    path, _ = prepare_feature_plan(tmp_path / "features", [a, b], 724)
    plan = json.loads(path.read_bytes())
    plan.update(
        schema="grid-portfolio-selection-features-v2",
        bar_minutes=60,
        part_bytes=20000,
        observed_bars_v1=observed,
        token_units_v1=events,
    )
    runner.write_json(path, plan)
    done = subprocess.run([binary, "selection-features", path], capture_output=True, check=True)
    parts = json.loads(done.stdout)["parts"]
    assert len(parts) > 1
    rows: list[FeatureWire] = []
    for part in parts:
        file = Path(part["path"])
        raw = file.read_bytes()
        size = struct.unpack_from("<I", raw, 8)[0]
        assert json.loads(raw[32 : 32 + size])["token_units_v1"] == events
        decoded = decode_features(file)
        for left, right in zip(decoded[a["id"]], decoded[b["id"]], strict=True):
            assert left[:2] == right[:2] and left[3:] == right[3:]
        rows.extend(decoded[a["id"]])
    assert rows[721][3] == 15 and rows[721][6] == pytest.approx(1 - 75 / 101)
    for i, price in [(720, 101), (721, 75000), (722, 7600)]:
        assert rows[i][2] == struct.unpack("<I", struct.pack("<f", price))[0]


def test_unit_change_features_require_matching_source_and_adjacent_minutes(
    tmp_path: Path, binary: Path
) -> None:
    a = source(tmp_path / "prices", "gate", "A", [100, 99, 10000], [0, 1, 120])
    event = _unit_event(a, 1, 120, 100, 1)
    for i, events in enumerate(
        [
            [dict(event, sha256="00" * 32)],
            [dict(event, before_ms=START)],
            [dict(event, at_ms=START + 121 * 60_000)],
            [dict(event, old_units=0)],
            [event, event],
        ]
    ):
        path, output = prepare_feature_plan(tmp_path / str(i), [a], 4)
        plan = dict(json.loads(path.read_bytes()), token_units_v1=events)
        runner.write_json(path, plan)
        done = subprocess.run([binary, "selection-features", path], capture_output=True, timeout=30)
        assert done.returncode != 0 and b"token action" in done.stderr
        assert not output.exists()


def test_unit_change_calendar_must_match_between_features_and_engine(
    tmp_path: Path, binary: Path
) -> None:
    a = source(tmp_path / "prices", "gate", "A", [100, 99, 10000], [0, 1, 120])
    event = _unit_event(a, 1, 120, 100, 1)
    for i, calendar in enumerate([[], [event]]):
        path, _ = prepare_feature_plan(tmp_path / f"features{i}", [a], 4)
        if calendar:
            runner.write_json(path, dict(json.loads(path.read_bytes()), token_units_v1=calendar))
        receipt = produce_features(binary, path)
        directory = tmp_path / f"job{i}"
        job = plan_for([a], directory, {k: receipt[k] for k in ("path", "sha256", "plan_sha256")})
        if not calendar:
            job["token_units_v1"] = [event]
        assert "token unit calendar" in run_failure(binary, job, directory)


@pytest.mark.parametrize("minutes", [15, 30, 60, 120, 240])
def test_variable_bars_match_independent_calendar_and_resume_across_parts(
    tmp_path: Path, binary: Path, minutes: int
) -> None:
    # A single missing minute invalidates its complete bar. All preceding
    # prices form a known alternating series. Part boundaries cut the lookback.
    lookback = 30 * 1440 // minutes
    nreturns = 7 * 1440 // minutes
    missing = 30 * 1440 + 1
    offsets = [m for m in range((lookback + 2) * minutes) if m != missing]
    closes = [100.0 + (m // minutes) % 2 for m in offsets]
    market = source(tmp_path / "prices", "okx", "A", closes, offsets)
    plan_path, _ = prepare_feature_plan(tmp_path / "features", [market], 1)
    plan = json.loads(plan_path.read_bytes())
    plan.update(
        schema="grid-portfolio-selection-features-v2",
        bar_minutes=minutes,
        end_ms=START + (lookback + 3) * minutes * 60000,
        part_bytes=6200,
    )
    runner.write_json(plan_path, plan)
    done = subprocess.run(
        [binary, "selection-features", plan_path], capture_output=True, check=True
    )
    parts = json.loads(done.stdout)["parts"]
    assert len(parts) > 1
    observations = []
    for part in parts:
        file = Path(part["path"])
        assert file.stat().st_size <= 6200 and runner.sha256(file) == part["sha256"]
        observations.extend(decode_features(file)[market["id"]])
    assert len(observations) == lookback + 3 and observations[0][3] == 0
    assert observations[nreturns][3] == 1 and observations[nreturns + 1][3] == 7
    logs = [math.log((100 + (i + 1) % 2) / (100 + i % 2)) for i in range(nreturns)]
    assert observations[nreturns + 1][4] == pytest.approx(
        stdev(logs) * math.sqrt(1440 / minutes), rel=1e-12
    )
    assert observations[nreturns + 1][5] == pytest.approx(
        abs(sum(logs)) / sum(map(abs, logs)), abs=1e-13
    )
    assert observations[lookback - 1][3] == 7
    assert observations[lookback][3] == 15 and observations[lookback][6] == pytest.approx(
        1 - 100 / 101
    )
    assert observations[lookback + 1][3] == 0 and observations[lookback + 2][3] == 1
    # Only the last three bars trade, but the global cache keeps its historical warmup.
    work = tmp_path / "full"
    job = plan_for([market], work, {"parts": parts})
    job.update(
        start_ms=START + (lookback - 1) * minutes * 60000,
        end_ms=plan["end_ms"],
        selection_review_minutes=minutes,
        max_timestamp_groups=4,
    )
    expected = result(binary, job, work)
    assert expected["portfolio_selection"]["updates"] == 3
    stopped = tmp_path / "stopped"
    runner.engine_run(
        binary,
        dict(job, output_dir=str(stopped / "engine"), stop_after_blocks=4),
        stopped,
        expected_codes=(3,),
    )
    restored = tmp_path / "restored"
    restored.mkdir()
    resumed = runner.copy_checkpoint(binary, stopped, restored)
    assert result(binary, resumed, restored) == expected
    assert (work / "engine/trades.jsonl").read_bytes() == (
        restored / "engine/trades.jsonl"
    ).read_bytes()
    if minutes == 120:
        too_early = tmp_path / "incomplete-review"
        assert "review must use complete feature bars" in run_failure(
            binary,
            dict(job, output_dir=str(too_early / "engine"), selection_review_minutes=60),
            too_early,
        )
    if minutes == 15:
        hourly = tmp_path / "hourly"
        hour_job = dict(job, output_dir=str(hourly / "engine"), selection_review_minutes=60)
        row = result(binary, hour_job, hourly)
        assert row["portfolio_selection"]["updates"] == 2
        bad = tmp_path / "noncontiguous"
        broken = dict(
            job, output_dir=str(bad / "engine"), selection_features={"parts": parts[1:2] + parts}
        )
        assert "noncontiguous" in run_failure(binary, broken, bad)
        damaged = tmp_path / "damaged"
        path = Path(parts[-1]["path"])
        data = path.read_bytes()
        path.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        assert "SHA256" in run_failure(
            binary, dict(job, output_dir=str(damaged / "engine")), damaged
        )


def test_quarter_hour_rank_can_change_only_after_a_completed_bar(
    tmp_path: Path, binary: Path
) -> None:
    warmup = 30 * 1440
    offsets = list(range(warmup + 60))
    a = source(tmp_path / "prices", "okx", "A", [100 + (m // 15) % 2 for m in offsets], offsets)
    b = source(
        tmp_path / "prices",
        "gate",
        "B",
        [150 if warmup + 14 <= m < warmup + 30 else 100 for m in offsets],
        offsets,
    )
    sources = [a, b]
    path, _ = prepare_feature_plan(tmp_path / "features", sources, 1)
    plan = json.loads(path.read_bytes())
    plan.update(
        schema="grid-portfolio-selection-features-v2",
        bar_minutes=15,
        end_ms=START + (warmup + 60) * 60_000,
    )
    runner.write_json(path, plan)
    done = subprocess.run([binary, "selection-features", path], capture_output=True, check=True)
    feature = {"parts": json.loads(done.stdout)["parts"]}
    start = START + warmup * 60_000
    observed = {}
    for review in (15, 60):
        out = tmp_path / str(review)
        job = plan_for(sources, out, feature)
        job.update(start_ms=start, end_ms=start + HOUR, selection_review_minutes=review)
        row = result(binary, job, out)
        observed[review] = trades(out)
        assert row["portfolio_selection"]["updates"] == 60 // review
    first_rebalance = start + 15 * 60_000
    assert [t for t in observed[15] if t["timestamp_ms"] < first_rebalance] == [
        t for t in observed[60] if t["timestamp_ms"] < first_rebalance
    ]
    quick_buys = [t for t in observed[15] if t["source_id"] == b["id"] and t["side"] == "BUY"]
    assert quick_buys and min(t["timestamp_ms"] for t in quick_buys) >= first_rebalance
    assert all(t["source_id"] == a["id"] for t in observed[60])
