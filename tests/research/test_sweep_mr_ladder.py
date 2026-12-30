"""Offline, invented-market checks of the MR sweep's selection and grid policies."""

import hashlib
import json
import struct
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as runner
from scripts.leader_execution_audit import check_execution_settings
from scripts.research_sweep_binary import engine_results
from scripts.research_sweep_matrix import _digest

from .test_leader_prepost import _job, _result
from .test_market_rule_execution import check_restart, dated
from .test_research_sweep_gap_policy import START, run_failure, source
from .test_research_sweep_gap_policy import engine as engine
from .test_stability_ladder import fills
from .test_sweep_equity_tp import _fund
from .test_sweep_portfolio_selection import feature_file, observation


def _plan(root: Path, markets: list[dict[str, Any]], **mr: Any) -> dict[str, Any]:
    plan = _job(root, [(100,) * 4])
    cfg = _fund(plan)
    plan["sources"] = markets
    cfg.update(
        step_pct="10",
        grid_depth_pct="60",
        mr_v1=mr,
        venue_funding_v1={market["venue"]: "10000" for market in markets},
    )
    return plan


@pytest.mark.parametrize(
    ("listings", "formula", "step", "target"),
    [
        (1, "double", 50, "200"),
        (2, "half", 45, "122.5"),
        (3, "step", 40, "140"),
        (4, "recover", 35, "153.85"),
        (5, "recover", 30, "142.86"),
        (6, "recover", 25, "133.34"),
        (7, "recover", 20, "125"),
        (8, "recover", 15, "117.65"),
        (9, "recover", 10, "111.12"),
        (100, "step", 10, "110"),
        (0, "recover", 10, "111.12"),
    ],
)
def test_step_and_tick_rounded_basket_tp(
    engine: Path, tmp_path: Path, listings: int, formula: str, step: int, target: str
) -> None:
    market = source(tmp_path / "prices", "gate", "A", [100, 210])
    plan = _plan(tmp_path, [market], listings=bool(listings), local_tp=formula)
    plan["selection_features"] = feature_file(
        tmp_path / "past.bin", [market], {market["id"]: [observation(0.1, pairs=listings or 1)]}
    )
    result = _result(engine, plan, tmp_path / "full")
    (selected,) = result["portfolio_selection"]["end_selected"]
    assert F(selected["cycle_step_pct"]) == step
    assert [(t["side"], F(t["price"])) for t in fills(tmp_path / "full")] == [
        ("BUY", 100),
        ("SELL", F(target)),
    ]


def test_listing_change_applies_only_after_sale(engine: Path, tmp_path: Path) -> None:
    market = source(tmp_path / "prices", "gate", "A", [100, 54, 141, 126], [0, 60, 61, 62])
    plan = _plan(tmp_path, [market], listings=True, local_tp="recover")
    plan["selection_features"] = feature_file(
        tmp_path / "past.bin",
        [market],
        {market["id"]: [observation(0.2, pairs=p) for p in (2, 9)]},
    )
    result = _result(engine, plan, tmp_path / "full")
    # P=2 freezes a 45% decline through the second fill. The aggregate
    # price is ceil_tick(77.5 / .55). P=9 is used only on the next cycle.
    assert [F(t["price"]) for t in fills(tmp_path / "full")] == [
        100,
        55,
        F("140.91"),
        F("126.81"),
    ]
    (selected,) = result["portfolio_selection"]["end_selected"]
    assert selected["cycle_P"] == 9 and F(selected["cycle_step_pct"]) == 10
    check_restart(engine, tmp_path, plan, result, 2)


def test_half_price_boundary_stays_on_or_above_floor(engine: Path, tmp_path: Path) -> None:
    market = source(tmp_path / "prices", "gate", "A", [101, 50])
    market["rules"]["price_tick"] = "1"
    plan = _plan(tmp_path, [market], listings=True, local_tp="step")
    plan["configurations"][0]["grid_depth_pct"] = "50"
    plan["selection_features"] = feature_file(
        tmp_path / "past.bin", [market], {market["id"]: [observation(0.1, anchor=101)]}
    )
    result = _result(engine, plan, tmp_path / "full")
    assert [F(t["price"]) for t in fills(tmp_path / "full")] == [101, 51]
    check_restart(engine, tmp_path, plan, result, 1)


@pytest.mark.parametrize("minute", [1, 2])
def test_withdrawn_head_keeps_historical_budget_on_restart(
    engine: Path, tmp_path: Path, minute: int
) -> None:
    # A fully funded ladder at 65, 42.25 uses 0.1 lots. Its first accepted
    # BUY fills before or after the minimum rises to 1. Hourly ranking removes
    # this held pair, withdrawing the remaining BUY without forgetting its price.
    prices = [100, 64, 60, 60, 40, 60]
    plan = dated(
        tmp_path,
        prices,
        dict(amount_tick="1", min_amount="1"),
        initial=dict(amount_tick="0.1", min_amount="0.1"),
        minute=minute,
    )
    market = source(tmp_path / "sparse", "gate", "A", prices, [0, 1, 60, 120, 121, 122])
    rules = plan["market_rules_v1"]
    for event in rules["events"]:
        event["sha256"] = market["sha256"]
    rules["sha256"] = _digest(rules["events"])
    selected = observation(0.3, pairs=4)
    plan.update(
        sources=[market],
        selection_features=feature_file(
            tmp_path / "past.bin",
            [market],
            {market["id"]: [selected, (0, 0, 0, 0, 0, 0, 0), selected]},
        ),
    )
    _fund(plan).update(grid_depth_pct="60", mr_v1=dict(lower_entry=True, listings=True))
    result = _result(engine, plan, tmp_path / "full")
    # A return to the ranking cannot repost the old price above the cycle budget.
    (fill,) = fills(tmp_path / "full")
    assert F(fill["price"]) == 65 and F(fill["quantity"]) == F("0.1")
    check_restart(engine, tmp_path, plan, result, 3)


def test_rule_change_restarts_trail_after_checkpoint(engine: Path, tmp_path: Path) -> None:
    # A SELL at minute 2 anchors the new grid at 103.50. The minimum changes
    # at minute 6, immediately after the checkpoint. Reusing the old timer
    # would raise the first BUY to 108 before the dip at minute 9.
    plan = dated(tmp_path, [100, 89] + [120] * 7 + [106, 92], dict(min_cost="1"), minute=6)
    _fund(plan).update(
        venue_funding_v1={"gate": "2000"},
        mr_v1=dict(
            lower_entry=True,
            trail_minutes=5,
            confirm_minutes=15,
            carry_gaps=True,
            trail_minimum=True,
        ),
    )
    row = _result(engine, plan, tmp_path / "full")
    assert [F(t["price"]) for t in fills(tmp_path / "full")] == [90, F("103.50"), F("93.15")]
    check_restart(engine, tmp_path, plan, row, stop=6)


@pytest.mark.parametrize("funded", [False, True])
def test_no_seed_budgets_only_the_complete_lower_ladder(
    engine: Path, tmp_path: Path, funded: bool
) -> None:
    market = source(tmp_path / "prices", "gate", "A", [101, 49])
    market["rules"]["price_tick"] = "1"
    plan = _plan(tmp_path, [market], listings=True, lower_entry=True)
    plan["configurations"][0].update(
        grid_depth_pct="50", venue_funding_v1={"gate": "51.102" if funded else "51.101999"}
    )
    plan["selection_features"] = feature_file(
        tmp_path / "past.bin", [market], {market["id"]: [observation(0.1, anchor=101)]}
    )
    result = _result(engine, plan, tmp_path / "full")
    (selected,) = result["portfolio_selection"]["end_selected"]
    assert F(selected["cost"]) == F(selected["cycle_limit"]) == F("51.102")
    assert [F(t["price"]) for t in fills(tmp_path / "full")] == ([51] if funded else [])
    assert result["venue_funding_v1"]["gate"]["refusals"] == int(not funded)


def test_daily_half_ranks_markets_independently(engine: Path, tmp_path: Path) -> None:
    # Two venues can hold A. Gate's odd count rounds up. For equal scores
    # and costs, SHA-256 of the market ID ranks Gate C ahead of Gate B.
    # The 01:00 reversal waits until 00:00 UTC.
    markets = [
        source(tmp_path / "prices", venue, symbol, [100] * 4, [0, 60, 1440, 1441])
        for venue, tickers in (("gate", "ABC"), ("okx", "AB"))
        for symbol in tickers
    ]
    plan = _plan(tmp_path, markets, venue_half=True)
    plan["selection_features"] = feature_file(
        tmp_path / "past.bin",
        markets,
        {
            m["id"]: [observation(0.1)]
            + [observation(0.1 if m["symbol"] == "A/USDT" else 0.5)] * 24
            for m in markets
        },
    )
    full = tmp_path / "full"
    result = _result(engine, plan, full)
    report = result["portfolio_selection"]
    assert report["updates"] == 2 and report["top_k"] is None
    assert {r["source_id"] for r in report["end_selected"]} == {
        "gate:B/USDT",
        "gate:C/USDT",
        "okx:B/USDT",
    }
    next_review = START + 86_400_000
    assert [(t["timestamp_ms"], t["source_id"]) for t in fills(full)] == [
        (START, "gate:A/USDT"),
        (START, "gate:C/USDT"),
        (START, "okx:A/USDT"),
        (next_review, "gate:B/USDT"),
        (next_review, "okx:B/USDT"),
    ]
    assert F(report["peak_asset_cost_share"]) == F(2, 3)
    check_restart(engine, tmp_path, plan, result, 2)
    plain = tmp_path / "plain"
    plan.update(output_dir=str(plain / "engine"), selection_optimizations=False)
    assert _result(engine, plan, plain) == result


def _review_plan(root: Path, score: str, sigma: int, minutes: int, half: bool) -> dict[str, Any]:
    from .test_sweep_mr_windows import WIDE, _windows

    # A wins at midnight. A new 30-day wick flag at 01:00 halves its score.
    # Only hourly selection can switch to B before the first dip at 01:01.
    markets = [
        source(root / "prices", "gate", name, [100, 100, 95, 110, 100], [0, 60, 61, 62, 1440])
        for name in "AB"
    ]
    policy = dict(
        WIDE,
        spacing="narrow",
        score=score,
        wick_minimum=True,
        wick_days=30,
        sigma_days=sigma,
        confirm_minutes=15,
        local_tp="step",
        cap_reentry=True,
        venue_half=half,
        review_minutes=minutes,
    )
    plan = _plan(root, markets, **policy)
    cfg = plan["configurations"][0]
    cfg.update(step_pct="3", tp_pct="8", exchange_tp_pct="5", global_tp_pct="3")
    selection = cfg["portfolio_selection_v1"]
    selection["top_k"] = 220
    if not half:
        selection["one_per_venue"] = True
    vol = {markets[0]["id"]: 1.0, markets[1]["id"]: 0.8}
    plan["selection_features"] = feature_file(
        root / "base.bin", markets, {k: [observation(v)] * 25 for k, v in vol.items()}
    )
    bits = {k: bytes([0] + [4 if v == 1.0 else 0] * 47) for k, v in vol.items()}
    _windows(root, plan, bits, b"".join(struct.pack("<dd", v, v) * 48 for v in vol.values()))
    if score == "abn10":
        path = root / "abn.bin"
        binding = Path(plan["windows_features_v1"]["path"]).read_bytes()[8:72]
        path.write_bytes(
            b"GRIDABN1" + binding + b"".join(struct.pack("<dd", v, 0) * 2 for v in vol.values())
        )
        plan["abn_features_v1"] = dict(path=str(path), sha256=runner.sha256(path))
    return plan


@pytest.mark.parametrize(
    ("score", "sigma", "minutes", "half", "stress"),
    [
        ("protected", 7, 60, True, ""),
        ("protected", 30, 60, True, ""),
        ("protected", 90, 60, True, ""),
        ("abn10", 7, 60, True, ""),
        ("abn10", 7, 1440, True, ""),
        ("abn10", 7, 1440, False, ""),
        ("protected", 7, 60, True, "buy_open_close_only"),
        ("abn10", 7, 1440, False, "sell_open_close_only"),
    ],
)
def test_review_clock_controls_actual_buy_and_restart(
    engine: Path, tmp_path: Path, score: str, sigma: int, minutes: int, half: bool, stress: str
) -> None:
    plan = _review_plan(tmp_path, score, sigma, minutes, half)
    cfg = plan["configurations"][0]
    if stress:
        cfg["mr_v1"][stress] = True
    row = _result(engine, plan, tmp_path / "full")
    check_execution_settings(cfg, row, plan, freshness="last_known_capped")
    report = row["portfolio_selection"]
    assert row.get("selection_review_minutes", 60) == minutes
    assert report["updates"] == (3 if minutes == 60 else 2)
    assert report["top_k"] == (None if half else 220)
    expected = "AB" if not half else "B" if minutes == 60 else "A"
    assert {
        trade["source_id"]
        for trade in fills(tmp_path / "full")
        if trade["side"] == "BUY" and trade["timestamp_ms"] == START + 61 * 60_000
    } == {f"gate:{symbol}/USDT" for symbol in expected}
    assert {p["source_id"] for p in report["end_selected"]} == {
        f"gate:{symbol}/USDT" for symbol in ("B" if half else "AB")
    }
    check_restart(engine, tmp_path, plan, row, 2)
    wrong = 1440 if minutes == 60 else 60
    for changed in (
        dict(row, selection_review_minutes=wrong),
        dict(row, mr_v1=dict(row["mr_v1"], review_minutes=wrong)),
    ):
        with pytest.raises(ValueError):
            check_execution_settings(cfg, changed, plan, freshness="last_known_capped")


def test_unmatched_review_rejected_by_replay_and_audit(engine: Path, tmp_path: Path) -> None:
    plan = _review_plan(tmp_path, "protected", 7, 60, True)
    cfg = plan["configurations"][0]
    row = _result(engine, plan, tmp_path / "full")
    for change in (
        dict(review_minutes=1440),
        dict(review_minutes=120),
        dict(review_minutes=60.0),
        dict(venue_half=False),
        dict(cap_reentry=False),
        dict(open_close_only=True),
        dict(buy_open_close_only=True, sell_open_close_only=True),
        dict(trail_minutes=10),
        dict(confirm_minutes=10),
        dict(wick_days=90),
    ):
        invalid = dict(cfg, mr_v1=cfg["mr_v1"] | change)
        bad = dict(plan, configurations=[invalid], output_dir=str(tmp_path / "bad/engine"))
        assert "mr" in run_failure(engine, bad, tmp_path / "bad").lower()
        with pytest.raises(ValueError):
            check_execution_settings(
                invalid, dict(row, mr_v1=row["mr_v1"] | change), bad, freshness="last_known_capped"
            )


def test_abn_scores_drive_both_wide_rankings(engine: Path, tmp_path: Path) -> None:
    markets = [source(tmp_path / "prices", "gate", f"M{i:03}", [100]) for i in range(257)]
    plan = _plan(tmp_path, markets, score="abn10")
    cfg = plan["configurations"][0]
    cfg["portfolio_selection_v1"]["top_k"] = 2
    plan["configurations"].append(dict(cfg, id="eqb", mr_v1={"score": "abn_eqb"}))
    # An anchor and topology are available, but none of the protected-score
    # statistics. Supply independent invented ABN values for the same day.
    features = feature_file(
        tmp_path / "past.bin", markets, {m["id"]: [(1, 1, 100, 1, 0, 0, 0)] for m in markets}
    )
    data = Path(features["path"]).read_bytes()
    header_length = struct.unpack_from("<I", data, 8)[0]
    metadata = json.loads(data[32 : 32 + header_length])
    binding = {
        "schema": "GRIDABN1",
        "manifest": metadata["source_manifest_sha256"],
        "plan_sha256": metadata["plan_sha256"],
        "features": {k: v for k, v in features.items() if k != "path"},
        "precision": {m["id"]: [[0, "tick", "0.01", 0, 0]] for m in markets},
    }
    abn = tmp_path / "scores.bin"
    scores = {1: (0, 0), 10: (2, -1), 15: (-1, 3)}
    payload = (
        b"GRIDABN1"
        + _digest(binding).encode()
        + b"".join(struct.pack("<dd", *scores.get(i, (-1, -1))) for i in range(len(markets)))
    )
    abn.write_bytes(payload)
    plan.update(
        wide_control_risk_v1=True,
        selection_features=features,
        abn_features_v1={"path": str(abn), "sha256": hashlib.sha256(payload).hexdigest()},
        block_bytes=256 * 1024,
        threads=2,
    )
    for optimized in (True, False):
        directory = tmp_path / ("fast" if optimized else "reference")
        plan.update(selection_optimizations=optimized, output_dir=str(directory / "engine"))
        summary = runner.engine_run(engine, plan, directory)["summary"]
        selected = [
            {r["source_id"] for r in row["portfolio_selection"]["end_selected"]}
            for row in engine_results(directory / "engine", summary)
        ]
        assert selected == [
            {"gate:M001/USDT", "gate:M010/USDT"},
            {"gate:M001/USDT", "gate:M015/USDT"},
        ]
