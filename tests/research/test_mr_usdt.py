"""Historical and automatic MR must count the same observed USDT listings."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from grid.live.mr import listing_counts
from scripts import mr_buy_only, mr_inputs, mr_reentry, mr_usdt, mr_windows
from scripts import research_sweep as run
from scripts.equity_variants import PERIODS
from scripts.mr_inputs import canonical
from scripts.mr_study import Row, plans_for

from .test_research_sweep_gap_policy import START, run_failure, source
from .test_research_sweep_gap_policy import engine as engine
from .test_sweep_portfolio_selection import (
    HOUR,
    decode_features,
    plan_for,
    prepare_feature_plan,
    rotating_case,
)


def _fixture(root: Path) -> tuple[Row, Row]:
    prices = root / "prices"
    gate = source(prices, "gate", "DEMO", [100, 50, 51], [0, 60, 120])
    okx = source(prices, "okx", "DEMO", [100, 101], [0, 240])
    watch = dict(source(prices, "xt", "DEMO", [100], [59]), trade=False)
    leveraged = dict(source(prices, "bingx", "DEMO", [100]), trade=False, leveraged=True)
    other = dict(
        source(prices, "kucoin", "DEMO", [100]), id="kucoin:DEMO/BTC", quote="BTC", trade=False
    )
    path, _ = prepare_feature_plan(root / "source", [gate, okx, watch, leveraged, other], 722)
    resume = START + 4 * HOUR
    identity = [dict(venue="gate", ticker="DEMO", asset_id="DEMO", at_ms=START)]
    units = [
        dict(
            id=gate["id"],
            sha256=gate["sha256"],
            before_ms=START,
            at_ms=START + HOUR,
            suspension_ms=START + 60_000,
            old_units=1,
            new_units=2,
            url="https://example.invalid",
        )
    ]
    plan = dict(
        run.read_json(path),
        schema="grid-portfolio-selection-features-v2",
        observed_bars_v1=True,
        bar_minutes=15,
        asset_identity_v1=identity,
        token_units_v1=units,
        ticker_resets_v1=[dict(id=okx["id"], sha256=okx["sha256"], at_ms=resume)],
    )
    stop = dict(
        id=okx["id"],
        sha256=okx["sha256"],
        block_ms=START + HOUR,
        stop_ms=START + 2 * HOUR,
        resume_ms=resume,
    )
    replay = dict(
        sources=[gate, okx],
        selection_review_minutes=60,
        asset_identity_v1=identity,
        token_units_v1=units,
        delistings_v1=dict(mode="block_all", events=[stop]),
        market_rules_v1=dict(
            events=[
                dict(id=s["id"], sha256=s["sha256"], at_ms=START, rules=s["rules"])
                for s in (gate, okx)
            ]
        ),
    )
    return plan, replay


def test_usdt_membership_first_close_stop_and_expiry(tmp_path: Path, engine: Path) -> None:
    if not engine.with_name("grid_abn").exists():
        pytest.skip("build the grid_abn target for the window-cache integration check")
    original, replay = _fixture(tmp_path)
    cache = tmp_path / "usdt"
    plan = mr_usdt.plan_for(original, replay, cache, [])
    assert len(plan["sources"]) == 4
    selection, receipt = mr_usdt.prepare(plan, replay["market_rules_v1"], cache, engine)
    assert receipt["schema"] == "grid-windows-receipt-v1"
    assert run.sha256(cache / "windows.bin") == receipt["sha256"]
    features = decode_features(Path(selection["parts"][0]["path"]))
    assert set(features) == {"gate:DEMO/USDT", "okx:DEMO/USDT"}
    gate = features["gate:DEMO/USDT"]
    assert gate[0][:2] == (0, 0) and gate[1][:2] == (2, 2)
    # XT observes only and closes exactly on the first review. The trading
    # block precedes the effective stop. A resume needs a new actual close.
    for hour, expected in ((1, 3), (2, 2), (4, 2), (5, 3), (720, 3), (721, 2)):
        observed = {"xt": 60, "gate": min(121, (hour - 1) * 60 + 1)}
        if hour == 1 or hour > 4:
            observed["okx"] = 1 if hour == 1 else 241
        snapshot = dict(
            type="mr_listings",
            as_of_ms=START + hour * HOUR,
            rows=[
                [v, "DEMO/USDT", "DEMO", "USDT", START + m * 60_000] for v, m in observed.items()
            ],
        )
        assert listing_counts(snapshot, observed)["DEMO"] == expected
        assert gate[hour * 4][:2] == (expected, expected)
    assert mr_usdt.prepare(plan, replay["market_rules_v1"], cache, engine) == (selection, receipt)
    path = cache / "features-receipt.json"
    cached = run.read_json(path)
    del cached["usdt_listings_v1"]
    run.write_json(path, cached)
    with pytest.raises(ValueError, match="invalid USDT listing feature receipt"):
        mr_usdt.prepare(plan, replay["market_rules_v1"], cache, engine)


def test_policy_rejects_non_usdt_leg_and_legacy_cache(tmp_path: Path, engine: Path) -> None:
    original, replay = _fixture(tmp_path)
    plan = mr_usdt.plan_for(original, replay, tmp_path, [])
    plan["sources"] = original["sources"]
    plan["source_manifest_sha256"] = hashlib.sha256(canonical(plan["sources"])).hexdigest()
    path = tmp_path / "invalid.json"
    run.write_json(path, plan)
    failure = subprocess.run(
        [engine, "selection-features", path], capture_output=True, text=True, timeout=20
    )
    assert failure.returncode and "USDT markets only" in failure.stderr
    sources, cache = rotating_case(tmp_path)
    invalid = plan_for(sources, tmp_path, cache)
    invalid["usdt_listings_v1"] = True
    assert "USDT listing policy" in run_failure(engine, invalid, tmp_path)


def test_observation_stop_resume_and_binding(tmp_path: Path, engine: Path) -> None:
    original, replay = _fixture(tmp_path)
    watch = next(s for s in original["sources"] if s["venue"] == "xt")
    watch.update(source(tmp_path / "prices", "xt", "DEMO", [100, 101], [59, 360]))
    event = dict(
        id=watch["id"],
        sha256=watch["sha256"],
        stop_ms=START + 3 * HOUR,
        resume_ms=START + 6 * HOUR,
    )
    plan = mr_usdt.plan_for(original, replay, tmp_path, [event])
    path = tmp_path / "new-plan.json"
    for bad in (dict(event, sha256="00" * 32), replay["delistings_v1"]["events"][0]):
        run.write_json(path, dict(plan, observation_delistings_v1=[bad]))
        failure = subprocess.run(
            [engine, "selection-features", path], capture_output=True, text=True, timeout=20
        )
        assert failure.returncode and "unbound USDT listing stop" in failure.stderr
    run.write_json(path, plan)
    receipt = json.loads(subprocess.check_output([engine, "selection-features", path], timeout=20))
    features = decode_features(Path(receipt["parts"][0]["path"]))
    assert set(features) == {"gate:DEMO/USDT", "okx:DEMO/USDT"}
    assert [features["gate:DEMO/USDT"][h * 4][1] for h in (1, 2, 3, 4, 5, 6, 7)] == [
        3,
        2,
        1,
        1,
        2,
        2,
        3,
    ]


def test_replay_refuses_either_calendar_change(tmp_path: Path, engine: Path) -> None:
    sources, _ = rotating_case(tmp_path)
    watch = dict(source(tmp_path / "prices", "xt", "A", [100]), trade=False)
    path, _ = prepare_feature_plan(tmp_path / "new", [*sources, watch], 2)
    event = dict(id=watch["id"], sha256=watch["sha256"], stop_ms=START + HOUR, resume_ms=0)
    common: Row = dict(
        observed_bars_v1=True,
        usdt_listings_v1=True,
        delistings_v1=dict(mode="block_all", calendar_sha256="ef" * 32, events=[]),
        observation_delistings_v1=[event],
    )
    generation = dict(
        run.read_json(path), schema="grid-portfolio-selection-features-v2", bar_minutes=15, **common
    )
    run.write_json(path, generation)
    receipt = json.loads(subprocess.check_output([engine, "selection-features", path], timeout=20))
    replay = dict(plan_for(sources, tmp_path, {"parts": receipt["parts"]}), **common)
    for changed in (
        dict(replay, delistings_v1=dict(common["delistings_v1"], mode="stop_only")),
        dict(replay, observation_delistings_v1=[]),
    ):
        assert "USDT listing policy" in run_failure(engine, changed, tmp_path)


def test_kucoin_stops_remove_only_observations(tmp_path: Path, engine: Path) -> None:
    source = mr_usdt.CACHE / "features.json"
    template = mr_buy_only.RECIPE / "templates/12-ohlc-either.json"
    if not source.is_file() or not template.is_file():
        pytest.skip("shared USDT listing inputs unavailable")
    original = run.read_json(source)
    replay = run.read_json(template)
    stops = mr_usdt.observation_stops(original["sources"], replay["delistings_v1"])
    plan = mr_usdt.plan_for(original, replay, tmp_path, stops)
    assert mr_usdt.plan_digest(plan) == mr_usdt.plan_digest(original)
    names = {"SIN", "HOUSE"}
    watches = {f"kucoin:{ticker}/USDT" for ticker in names}
    events = [row for row in plan["observation_delistings_v1"] if row["id"] in watches]
    assert {row["id"] for row in events} == watches
    stop = 1786694400000
    assert all(row["stop_ms"] == stop and row["resume_ms"] == 0 for row in events)
    assert watches.isdisjoint(row["id"] for row in plan["delistings_v1"]["events"])
    sources = [s for s in plan["sources"] if s["base"] in names]
    assert {s["id"] for s in sources if not s["trade"]} == watches
    ids = {s["id"] for s in sources if s["trade"]}
    plan.update(
        start_ms=stop - HOUR,
        end_ms=stop + HOUR,
        sources=sources,
        source_manifest_sha256=hashlib.sha256(canonical(sources)).hexdigest(),
        observation_delistings_v1=events,
    )
    for field in ("ticker_resets_v1", "asset_identity_v1", "token_units_v1"):
        del plan[field]
    trading = plan["delistings_v1"]
    trading["events"] = [r for r in trading["events"] if r["id"] in ids]
    path = tmp_path / "kucoin-check.json"
    run.write_json(path, plan)
    receipt = json.loads(subprocess.check_output([engine, "selection-features", path], timeout=35))
    features = decode_features(Path(receipt["parts"][0]["path"]))
    assert set(features) == ids
    for rows in features.values():
        assert (rows[3][1], rows[4][1]) == (2, 1)


def test_new_reentry_requires_fresh_usdt_graph(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mr_inputs, "SHARED_INPUTS", tmp_path / "shared")
    cache, root = tmp_path / "cache", tmp_path / "new"
    binary = tmp_path / "grid_backtest"
    cache.mkdir()
    path = cache / "windows.bin"
    path.write_bytes(b"new")
    plan = {"sources": [], "usdt_listings_v1": True, "observation_delistings_v1": []}
    digest = mr_usdt.plan_digest(plan)
    flags = {"parts": [{"plan_sha256": digest}]}
    receipt = dict(
        schema="grid-windows-receipt-v1",
        path=str(path),
        sha256=run.sha256(path),
        trade_count=5212,
        scanned_records=1,
        bytes=path.stat().st_size,
    )
    baseline = tmp_path / "baseline"
    (baseline / "tools").mkdir(parents=True)
    (baseline / "tools/verify_packets.py").write_bytes(b"test")
    (baseline / "calendar.json").write_bytes(b"test")
    summary = dict(
        calendar_sha256=run.sha256(baseline / "calendar.json"),
        ledger_sha256=run.sha256(baseline / "tools/verify_packets.py"),
        records={},
    )
    cfg = dict(
        id=mr_windows.TEMPLATE,
        venue_funding_v1={"gate": "10000"},
        mr_v1=dict(wick_rank=True, wick_signal="either"),
    )
    templates = {
        period: dict(
            configurations=[cfg],
            market_rules_v1={},
            runtime_limits={},
            selection_features={"parts": [{"plan_sha256": "legacy"}]},
            wick_features_v1={},
            abn_features_v1={},
        )
        for period in PERIODS
    }
    monkeypatch.setattr(mr_windows, "BASELINE", baseline)
    monkeypatch.setattr(mr_windows, "baseline_templates", lambda: (summary, templates))
    monkeypatch.setattr(mr_usdt, "inputs", lambda originals, target, *, listing_days: plan)
    monkeypatch.setattr(mr_usdt, "prepare", lambda *args: (flags, receipt))
    monkeypatch.setattr(mr_reentry, "snapshot_study", lambda *args: None)
    mr_reentry.prepare(root, binary, cache)
    with pytest.raises(FileExistsError):
        mr_reentry.prepare(root, binary, cache)
    packets = plans_for(root)
    assert len(packets) == 8 and sum(len(p["configurations"]) for p in packets.values()) == 48
    for name, packet in packets.items():
        assert packet["usdt_listings_v1"] is True
        assert packet["selection_features"] == flags
        assert not packet.keys() & {"wick_features_v1", "abn_features_v1"}
        rows = [
            dict(
                period=name[:7],
                config_id=c["id"],
                mr_v1=c["mr_v1"],
                funding=c["venue_funding_v1"],
                cycle_step_counts={"3": 1},
                cycle_level_counts={"3": 2},
            )
            for c in packet["configurations"]
        ]
        mr_reentry.check_packet(root, name, rows, run.read_json(root / "adaptive.json"))
    meta = run.read_json(root / "adaptive.json")
    assert meta["features_plan_sha256"] == digest and meta["schema"] == mr_reentry.SCHEMA
    with pytest.raises(ValueError, match="different USDT"):
        mr_reentry.matched_plans(root, dict(meta, features_plan_sha256="legacy"))
    del meta["usdt_listings_v1"]
    with pytest.raises(ValueError, match="USDT listing policy"):
        mr_reentry.matched_plans(root, meta)
