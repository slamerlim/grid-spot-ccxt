"""Simultaneous new ladders compete by review rank within each funded venue."""

import struct
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as runner

from .test_delist_execution import calendar
from .test_leader_prepost import _result
from .test_market_rule_execution import check_restart
from .test_research_sweep_gap_policy import START, source
from .test_research_sweep_gap_policy import engine as engine
from .test_stability_ladder import MINUTE, fills, phases
from .test_sweep_mr_ladder import _plan
from .test_sweep_mr_windows import WIDE, _windows
from .test_sweep_portfolio_selection import feature_file, observation

Row = dict[str, Any]


def _funded(root: Path, markets: list[Row], scores: dict[str, list[float]], half: bool) -> Row:
    policy = dict(
        WIDE,
        spacing="narrow",
        wick_minimum=True,
        wick_days=30,
        sigma_days=7,
        confirm_minutes=15,
        local_tp="step",
        cap_reentry=True,
    )
    if half:
        policy.update(venue_half=True, review_minutes=60)
    plan = _plan(root, markets, **policy)
    cfg = plan["configurations"][0]
    cfg.update(
        step_pct="3",
        tp_pct="8",
        exchange_tp_pct="5",
        global_tp_pct="3",
        venue_funding_v1={m["venue"]: "1600" for m in markets},
    )
    selection = cfg["portfolio_selection_v1"]
    selection["top_k"] = 2
    if not half:
        selection["one_per_venue"] = True
    rows = {m["id"]: [observation(v) for v in scores[m["symbol"].split("/")[0]]] for m in markets}
    plan["selection_features"] = feature_file(root / "base.bin", markets, rows)
    _windows(root, plan, {}, bytes(len(markets) * 24 * 16))
    return plan


@pytest.mark.parametrize("half", [False, True])
@pytest.mark.parametrize("other", ["AAA", "ZZZ"])
def test_rank_wins_regardless_of_market_name(
    engine: Path, tmp_path: Path, half: bool, other: str
) -> None:
    scores = {other: [0.6], "BBB": [0.1], "CCC": [0.2], "MMM": [0.9]}
    markets = [source(tmp_path / "prices", "gate", k, [100, 95]) for k in sorted(scores)]
    plan = _funded(tmp_path, markets, scores, half)
    row = _result(engine, plan, tmp_path / "full")
    selected = row["portfolio_selection"]["end_selected"]
    assert {r["source_id"] for r in selected} == {f"gate:{other}/USDT", "gate:MMM/USDT"}
    # Both ladders individually fit. Only one fits with all levels and fees.
    assert {F(r["cost"]) for r in selected} == {F("1425.12456")}
    assert row["venue_funding_v1"]["gate"]["refusals"] == 1
    (buy,) = fills(tmp_path / "full")
    assert (buy["source_id"], F(buy["price"])) == ("gate:MMM/USDT", F(96))
    check_restart(engine, tmp_path, plan, row, stop=1)


@pytest.mark.parametrize("half", [False, True])
@pytest.mark.parametrize("seller", ["AAA", "ZZZ"])
def test_updated_rank_and_simultaneous_sale_release(
    engine: Path, tmp_path: Path, half: bool, seller: str
) -> None:
    # The shortlist stays the same. At 01:00 the waiting pair moves to rank 1.
    # It may use the proceeds of a later row in the 01:01 phase, but cannot
    # steal the working grid before its SELL or fill its new BUY immediately.
    scores = {seller: [0.9, 0.6], "MMM": [0.6, 0.9], "BBB": [0.1] * 2, "CCC": [0.2] * 2}
    markets = [
        source(
            tmp_path / "prices",
            "gate",
            k,
            [100, 95, 97, 102, 95] if k == seller else [100, 100, 100, 100, 95],
            [0, 1, 60, 61, 62],
        )
        for k in sorted(scores)
    ]
    plan = _funded(tmp_path, markets, scores, half)
    row = _result(engine, plan, tmp_path / "full")
    assert [
        (t["source_id"], t["side"], (t["timestamp_ms"] - START) // MINUTE)
        for t in fills(tmp_path / "full")
    ] == [
        (f"gate:{seller}/USDT", "BUY", 1),
        (f"gate:{seller}/USDT", "SELL", 61),
        ("gate:MMM/USDT", "BUY", 62),
    ]
    _, sale, next_buy = phases(tmp_path / "full")
    assert next_buy["audit"][0][6] == sale["at"] < next_buy["at"]
    check_restart(engine, tmp_path, plan, row, stop=3)


@pytest.mark.parametrize("half", [False, True])
def test_refused_quote_rechecked_on_release_and_restart(
    engine: Path, tmp_path: Path, half: bool
) -> None:
    # The same two symbols compete after two hourly reviews. A new priority
    # alone cannot spend reserved cash. The later SELL releases it.
    scores = {"AAA": [0.9, 0.9, 0.6], "MMM": [0.6, 0.6, 0.9], "BBB": [0.1] * 3, "CCC": [0.2] * 3}
    markets = [
        source(
            tmp_path / "prices",
            "gate",
            k,
            [100, 95, 97, 97, 102, 95] if k == "AAA" else [100, 100, 100, 100, 100, 95],
            [0, 1, 60, 120, 121, 122],
        )
        for k in sorted(scores)
    ]
    plan = _funded(tmp_path, markets, scores, half)
    plan.update(selection_profile=True, minute_balances_v1=True)
    row = _result(engine, plan, tmp_path / "full")
    cached = runner.read_json(tmp_path / "full/engine/summary.json")
    control_plan = dict(plan, grid_level_cache=False, output_dir=str(tmp_path / "control/engine"))
    control = runner.engine_run(engine, control_plan, tmp_path / "control")["summary"]
    assert cached["selection_profile"]["avoided_grid_rebuilds"] > 0
    assert control["selection_profile"]["avoided_grid_rebuilds"] == 0
    for name in ("series.bin", "configurations.bin", "minutes.bin.zst"):
        assert (tmp_path / "full/engine" / name).read_bytes() == (
            tmp_path / "control/engine" / name
        ).read_bytes()
    assert [t["source_id"] for t in fills(tmp_path / "full")] == [
        "gate:AAA/USDT",
        "gate:AAA/USDT",
        "gate:MMM/USDT",
    ]
    check_restart(engine, tmp_path, plan, row, stop=3)


def test_no_borrowing_or_partial_grid_when_top_does_not_fit(engine: Path, tmp_path: Path) -> None:
    scores = {"AAA": [0.9], "BBB": [0.6], "CCC": [0.2], "DDD": [0.1]}
    markets = [
        source(tmp_path / "prices", venue, k, [100, 95])
        for venue in ("gate", "okx")
        for k in scores
    ]
    markets[0]["rules"]["min_amount"] = "2"
    plan = _funded(tmp_path, markets, scores, half=True)
    plan["configurations"][0]["venue_funding_v1"]["okx"] = "6000"
    row = _result(engine, plan, tmp_path / "full")
    assert [t["source_id"] for t in fills(tmp_path / "full")] == [
        "gate:BBB/USDT",
        "okx:AAA/USDT",
        "okx:BBB/USDT",
    ]
    assert row["venue_funding_v1"]["gate"]["refusals"] == 1
    assert row["venue_funding_v1"]["okx"]["refusals"] == 0


def test_delisting_before_review_releases_slot_and_cash(engine: Path, tmp_path: Path) -> None:
    scores = {"AAA": [0.9], "MMM": [0.6]}
    markets = [source(tmp_path / "prices", "gate", k, [100, 100, 95, 95]) for k in scores]
    plan = _funded(tmp_path, markets, scores, half=False)
    plan["delistings_v1"] = calendar(markets[0], block=1, stop=3)
    row = _result(engine, plan, tmp_path / "full")
    (buy,) = fills(tmp_path / "full")
    assert buy["source_id"] == "gate:MMM/USDT"
    check_restart(engine, tmp_path, plan, row, stop=2)


def test_missing_quotes_cannot_preempt_a_funded_grid(engine: Path, tmp_path: Path) -> None:
    # Rank 65 has a quote at the start. All higher ranks first quote later.
    scores = {f"M{i:03}": [1.0 - i / 200] for i in range(130)}
    markets = [
        source(tmp_path / "prices", "gate", k, [100, 95], [0 if k == "M064" else 1, 2])
        for k in scores
    ]
    plan = _funded(tmp_path, markets, scores, half=True)
    plan["block_bytes"] = 256 * 1024
    row = _result(engine, plan, tmp_path / "full")
    assert len(row["portfolio_selection"]["end_selected"]) == 65
    (buy,) = fills(tmp_path / "full")
    assert buy["source_id"] == "gate:M064/USDT"


@pytest.mark.parametrize(
    ("initial", "review_price", "buy_price"), [(2, 110, "96"), (2, 90, "86.4"), (1, 110, "96")]
)
def test_only_unfunded_steps_change_at_review(
    engine: Path, tmp_path: Path, initial: int, review_price: int, buy_price: str
) -> None:
    # P=2 gives 3%, too expensive for 1600. P=1 gives a 4% grid that fits.
    # An admitted but unfilled 4% grid must stay at 4% on the reverse change.
    prices = [100, review_price, int(F(buy_price)) - 1]
    m = source(tmp_path / "prices", "gate", "AAA", prices, [0, 60, 61])
    plan = _funded(tmp_path, [m], {"AAA": [0.8, 0.8]}, half=False)
    plan["selection_features"] = feature_file(
        tmp_path / "base.bin",
        [m],
        {m["id"]: [observation(0.8, pairs=p) for p in (initial, 3 - initial)]},
    )
    _windows(tmp_path, plan, {}, bytes(24 * 16))
    row = _result(engine, plan, tmp_path / "full")
    (selected,) = row["portfolio_selection"]["end_selected"]
    assert selected["P"] == 3 - initial and selected["cycle_P"] == 1
    assert row["portfolio_selection"]["cycle_step_counts"] == {"4": 1}
    assert row["venue_funding_v1"]["gate"]["refusals"] == int(initial == 2)
    (buy,) = fills(tmp_path / "full")
    assert F(buy["price"]) == F(buy_price)
    check_restart(engine, tmp_path, plan, row, stop=1)


def test_unfunded_grid_reprices_when_only_its_rank_changes(engine: Path, tmp_path: Path) -> None:
    # Both markets keep seven listings. AAA falls from first to second,
    # widening its unaffordable 3% ladder to 4%. BBB only quotes later.
    scores = {"AAA": [0.9, 0.6], "BBB": [0.6, 0.9]}
    markets = [
        source(tmp_path / "prices", "gate", "AAA", [100, 100, 95], [0, 60, 61]),
        source(tmp_path / "prices", "gate", "BBB", [100], [62]),
    ]
    plan = _funded(tmp_path, markets, scores, half=False)
    plan["configurations"][0]["mr_v1"].update(
        spacing="ranked", max_step_pct=5, sigma_days=90, wick_days=60
    )
    plan["selection_features"] = feature_file(
        tmp_path / "base.bin", markets, {m["id"]: [observation(0.5, pairs=7)] * 2 for m in markets}
    )
    sigmas = b"".join(
        struct.pack("<dd", value, value)
        for hours in scores.values()
        for value in hours + [0.0] * 22
    )
    _windows(tmp_path, plan, {}, sigmas)
    row = _result(engine, plan, tmp_path / "full")
    assert row["portfolio_selection"]["cycle_step_counts"] == {"4": 1}
    (buy,) = fills(tmp_path / "full")
    assert buy["source_id"] == "gate:AAA/USDT" and F(buy["price"]) == 96
    check_restart(engine, tmp_path, plan, row, stop=1)
