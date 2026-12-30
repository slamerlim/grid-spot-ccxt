"""Excluded markets stay in the historical audit but never compete for a grid."""

import json
import struct
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from grid.instruments import INSTRUMENT_POLICY_SHA256
from scripts import research_sweep as runner

from .test_research_sweep_gap_policy import START, run_failure, source
from .test_research_sweep_gap_policy import engine as engine
from .test_sweep_limit_orders import trades
from .test_sweep_portfolio_selection import (
    decode_features,
    feature_file,
    observation,
    plan_for,
    prepare_feature_plan,
    produce_features,
)
from .test_tp_fast_replay import recover


@pytest.mark.parametrize("execution", ["legacy", "limit_orders_v1"])
def test_unranked_exclusions_keep_audit_but_never_trade_or_reserve(
    engine: Path, tmp_path: Path, execution: str
) -> None:
    full = tmp_path / "full"
    normal = source(tmp_path, "gate", "JUP", [100] * 4)
    expected = [
        ("gate", "BTC3L", "embedded_leverage"),
        ("kucoin", "ETH3S", "embedded_leverage"),
        ("gate", "SOL5S", "embedded_leverage"),
        ("gate", "TQQQG", "leveraged_fund"),
        ("gate", "BTCDOWN", "suspect_leveraged_name"),
    ]
    blocked = [source(tmp_path, venue, base, [100, 30, 200, 500]) for venue, base, _ in expected]
    plan = plan_for([normal, *blocked], full, top_k=None)
    plan["execution_model"] = execution
    summary = runner.engine_run(engine, plan, full)["summary"]
    universe = summary["trading_universe_v1"]
    assert summary["processed_records"] == summary["audit"]["records"] == 24
    assert summary["source_count"] == 6 and universe["eligible_count"] == 1
    assert universe["instrument_policy_sha256"] == INSTRUMENT_POLICY_SHA256
    assert universe["excluded"] == {f"{v}:{b}/USDT": reason for v, b, reason in expected}
    assert [t["source_id"] for t in trades(full)] == [normal["id"]]
    row = summary["configurations"][0]
    assert Fraction(row["balances"]["total"]["spent"]) == 100
    assert Fraction(row["balances"]["total"]["quote_used"]) == 90
    assert Fraction(row["balances"]["venues"][1]["quote_used"]) == 0
    recover(engine, tmp_path, plan, row, 2)


def _bind_policy(cache: dict[str, Any]) -> None:
    # Keep the invented high score even in a current-format cache. A cached
    # feature is an observation, never permission to trade.
    path = Path(cache["path"])
    data = path.read_bytes()
    end = 32 + struct.unpack_from("<I", data, 8)[0]
    metadata = json.loads(data[32:end])
    metadata["instrument_policy_sha256"] = INSTRUMENT_POLICY_SHA256
    updated = json.dumps(metadata, sort_keys=True, separators=(",", ":")).encode()
    path.write_bytes(
        data[:8] + struct.pack("<I", len(updated)) + data[12:32] + updated + data[end:]
    )
    cache["sha256"] = runner.sha256(path)


def test_pre_policy_cache_with_excluded_topology_is_rejected(engine: Path, tmp_path: Path) -> None:
    markets = [source(tmp_path, "gate", base, [100]) for base in ("BTC3L", "BTC")]
    cache = feature_file(
        tmp_path / "cache.bin", markets, {s["id"]: [observation(1)] for s in markets}
    )
    full = tmp_path / "full"
    error = run_failure(engine, plan_for(markets, full, cache), full)
    assert "instrument policy mismatch" in error


def test_excluded_markets_do_not_inflate_another_assets_topology(
    engine: Path, tmp_path: Path
) -> None:
    # USDC is the quote of a leveraged product on a second venue.
    ordinary = source(tmp_path, "gate", "USDC", [1] * 60)
    excluded = source(tmp_path, "gate", "BTC3L", [10] * 60)
    other_quote = dict(
        source(tmp_path, "okx", "XSOXL", [20] * 60),
        id="okx:XSOXL/USDC",
        symbol="XSOXL/USDC",
        quote="USDC",
        trade=False,
    )
    plan, output = prepare_feature_plan(tmp_path / "prepared", [ordinary, excluded, other_quote], 2)
    receipt = produce_features(engine, plan)
    assert receipt["scanned_records"] == 180
    features = decode_features(output)
    assert features[ordinary["id"]][1][:2] == (1, 1)
    assert features[excluded["id"]][1] == (0, 0, 0, 0, 0, 0, 0)


@pytest.mark.parametrize("optimized", [False, True])
def test_high_cached_score_cannot_take_a_seat_or_spend_wallet(
    engine: Path, tmp_path: Path, optimized: bool
) -> None:
    # Above 256 markets the fast daily path shares a pre-sorted candidate list.
    sources = [
        source(tmp_path, "gate", base, [100] * 3)
        for base in ["BTC3L", "SYRUP", *(f"OTHER{i}" for i in range(255))]
    ]
    cache = feature_file(
        tmp_path / "cache.bin",
        sources,
        {s["id"]: [observation(1 / (i + 1))] for i, s in enumerate(sources)},
    )
    full = tmp_path / "full"
    plan = plan_for(sources, full, cache, top_k=1, score="protected")
    plan.update(
        balance_statistics="daily",
        buy_age_tp_study_v1=True,
        single_daily_v1=True,
        grid_buy_policy_v2="skip",
        wide_control_risk_v1=True,
        selection_optimizations=optimized,
        reader_buffer_records=256,
    )
    cfg = plan["configurations"][0]
    cfg["portfolio_selection_v1"]["one_per_venue"] = True
    cfg.update(
        prepost_full_grid_v1=True,
        record_portfolio_phases_v1=True,
        venue_funding_v1={"gate": "344.5878"},
    )
    _bind_policy(cache)
    row = runner.engine_run(engine, plan, full)["summary"]["configurations"][0]
    assert [t["source_id"] for t in trades(full)] == [sources[1]["id"]]
    assert [s["source_id"] for s in row["portfolio_selection"]["end_selected"]] == [
        sources[1]["id"]
    ]
    assert row["venue_funding_v1"]["gate"]["refusals"] == 0
    assert Fraction(row["venue_funding_v1"]["gate"]["minimum_free"]) == 0


def test_excluded_only_stays_empty_after_dated_rule_change(engine: Path, tmp_path: Path) -> None:
    market = source(tmp_path, "gate", "BTC3L", [100] * 3, [0, 60, 61])
    cache = feature_file(tmp_path / "cache.bin", [market], {market["id"]: [observation(1)] * 2})
    _bind_policy(cache)
    full = tmp_path / "full"
    plan = plan_for([market], full, cache)
    first = dict(
        id=market["id"],
        sha256=market["sha256"],
        at_ms=START,
        rules=market["rules"],
        cancel=False,
        block_buy=True,
    )
    events = [first, dict(first, at_ms=START + 3_600_000, block_buy=False)]
    plan.update(
        schema="grid-research-sweep-plan-v2",
        market_rules_v1=dict(policy="B2", events=events, sha256="f" * 64),
        balance_statistics="daily",
        buy_age_tp_study_v1=True,
        single_daily_v1=True,
        grid_buy_policy_v2="skip",
    )
    plan["configurations"][0].update(
        prepost_full_grid_v1=True, record_portfolio_phases_v1=True, measure_venue_funding_v1=True
    )
    summary = runner.engine_run(engine, plan, full)["summary"]
    assert summary["trading_universe_v1"]["eligible_count"] == 0
    row = summary["configurations"][0]
    assert not trades(full) and not row["portfolio_selection"]["end_selected"]
    assert Fraction(row["balances"]["total"]["capital"]) == 0
    recover(engine, tmp_path, plan, row, 1)


def test_explicit_leverage_cannot_hide_behind_plain_symbol(engine: Path, tmp_path: Path) -> None:
    blocked = dict(source(tmp_path, "gate", "AAA", [100, 30, 110]), leveraged=True)
    folder = tmp_path / "explicit"
    plan = plan_for([blocked], folder, top_k=None)
    summary = runner.engine_run(engine, plan, folder)["summary"]
    assert summary["trading_universe_v1"]["excluded"] == {blocked["id"]: "embedded_leverage"}
    assert not trades(folder)


def test_incompatible_binary_is_rejected_before_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    def stale(*args: Any, **kwargs: Any) -> Any:
        return subprocess.CompletedProcess(args, 0, stdout=b"old\n")

    monkeypatch.setattr(subprocess, "run", stale)
    folder = tmp_path / "blocked"
    plan = plan_for([source(tmp_path, "okx", "XTQQQ", [100, 90])], folder, top_k=None)
    with pytest.raises(ValueError, match="instrument policy"):
        runner.engine_run(tmp_path / "old", plan, folder)
    assert not (folder / "execution-start.json").exists()
