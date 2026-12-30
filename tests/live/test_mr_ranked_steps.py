"""R05–R12 ranked spacing with invented listings, orders and completed minutes."""

import asyncio
import hashlib
import struct
from fractions import Fraction as F
from pathlib import Path
from typing import Any, cast

import pytest

from grid.live.config import (
    ConfigurationError,
    PairPolicy,
    factors,
    ranking_cost,
    validate_configuration,
)
from grid.live.mr import HOUR, MINUTE, cycle_inputs, validate_ranked_cycle, wick_detected
from grid.live.owner import Owner
from grid.native.connection import OfflineGateway, SyntheticAccount
from tests.live.test_config import rules
from tests.live.test_engine import Run, context, places
from tests.live.test_mr_decisions import filled, posted
from tests.live.test_mr_paper import bars, quote, settings, tick
from tests.native.test_runtime import NOW, market, start
from tests.research.test_leader_prepost import _result
from tests.research.test_research_sweep_gap_policy import START, source
from tests.research.test_research_sweep_gap_policy import engine as engine
from tests.research.test_sweep_limit_orders import trades
from tests.research.test_sweep_mr_ranked_funding import _funded
from tests.research.test_sweep_mr_windows import _windows
from tests.research.test_sweep_portfolio_selection import feature_file, observation

type Row = dict[str, Any]


def ranked(tmp_path: Path, maximum: int = 50, signal: str = "either") -> Row:
    cfg = settings(tmp_path)
    cfg["profile"]["strategy_plan_options"]["usdt_listings_v1"] = True
    cfg["profile"]["configuration"]["mr_v1"].update(
        spacing="ranked",
        max_step_pct=maximum,
        wick_signal=signal,
        sigma_days=90,
        wick_days=60,
        local_tp="step",
        cap_reentry=True,
    )
    return cfg


@pytest.mark.parametrize(
    "overrides",
    [{"max_step_pct": x} for x in (None, True, 3, 51, "10", 10.0, 2**32 + 50)]
    + [
        dict(spacing="narrow"),
        dict(wick_rank=False),
        dict(wick_signal="down"),
        dict(sigma_days=7),
        dict(wick_days=30),
        dict(cap_reentry=False),
        dict(local_tp="recover"),
        dict(wick_minimum=True),
        dict(venue_half=True),
    ],
)
def test_invalid_or_research_only_policy_fails_closed(tmp_path: Path, overrides: Row) -> None:
    cfg = ranked(tmp_path)
    cfg["profile"]["configuration"]["mr_v1"].update(overrides)
    with pytest.raises(ConfigurationError):
        validate_configuration(cfg)


@pytest.mark.parametrize(
    "changes",
    [
        dict(step_pct="4"),
        dict(grid_depth_pct="55"),
        dict(tp_freshness_v1="last_known_capped"),
        dict(venue_funding_v1={"gate": "10000"}),
    ],
)
def test_ranked_admission_keeps_paper_constraints(tmp_path: Path, changes: Row) -> None:
    cfg = ranked(tmp_path)
    cfg["profile"]["configuration"].update(changes)
    with pytest.raises(ConfigurationError):
        validate_configuration(cfg)


def test_ranked_scope_and_order_bounds(tmp_path: Path) -> None:
    cfg = ranked(tmp_path, maximum=30)
    validate_configuration(cfg)
    del cfg["profile"]["strategy_plan_options"]["usdt_listings_v1"]
    with pytest.raises(ConfigurationError):
        validate_configuration(cfg)
    policy = PairPolicy(cfg["profile"]["configuration"])
    assert policy.with_step(30).ratio == F(7, 10)
    assert policy.step == F(3, 100)
    for step in (2, 31, 50, True):
        with pytest.raises(ConfigurationError):
            policy.with_step(step)
    ordinary = PairPolicy(settings(tmp_path)["profile"]["configuration"])
    with pytest.raises(ConfigurationError):
        ordinary.with_step(11)
    with pytest.raises(ConfigurationError):
        factors(F("0.795"))


def test_cycle_pool_bounds_rounding_and_frozen_evidence(tmp_path: Path) -> None:
    mr = ranked(tmp_path)["profile"]["configuration"]["mr_v1"]
    assert cycle_inputs(mr, 1, 0, rank=1, count=1)["step"] == 27
    assert cycle_inputs(mr, 8, 3, rank=1, count=1)["step"] == 3
    assert cycle_inputs(mr, 7, 0, rank=220, count=220)["step"] == 27
    assert {
        cycle_inputs(mr, paths, 2, rank=i, count=220)["step"]
        for paths in range(1, 8)
        for i in range(1, 221)
    } == set(range(3, 51))
    for rank, count in ((0, 0), (0, 1), (1, 0), (2, 1), (1, 8193), (True, 1)):
        with pytest.raises(ValueError):
            cycle_inputs(mr, 1, 0, rank=rank, count=count)
    frozen = cycle_inputs(mr, 1, 0, rank=2, count=2)
    validate_ranked_cycle(mr, frozen, 2)
    for changed in (dict(step=49), dict(paths=2), dict(rank=1), dict(count=3), dict(paths=True)):
        with pytest.raises(ValueError):
            validate_ranked_cycle(mr, dict(frozen, **changed), 2)


def test_repriced_grid_does_not_rewrite_current_tp(tmp_path: Path) -> None:
    profile = ranked(tmp_path)["profile"]["configuration"]
    mr = profile["mr_v1"]
    ctx = context()
    ctx.profile = PairPolicy(profile)
    run = Run(ctx, start=False)
    run.state["mr_next"] = cycle_inputs(mr, 1, 0, rank=2, count=2)
    (buy,) = places(run.event("start"), "buy")
    assert buy["price"] == "50" and buy["amount"] == "2"
    run.state["mr_next"] = cycle_inputs(mr, 7, 0, rank=1, count=2)
    (sell,) = places(run.fill(buy["id"], "fill"), "sell")
    assert sell["price"] == "75" and sell["amount"] == "2"
    assert run.state["mr_cycle"]["step"] == 50 and run.state["mr_next"]["step"] == 3


def test_rerank_then_capped_reentry_and_binary_restore(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = ranked(tmp_path, signal="up")
        owner = Owner(tmp_path / "paper", cfg)
        try:
            a, b = (market(cfg, asset=s) for s in ("A", "B"))
            key = a["id"]
            gateway = OfflineGateway(owner, SyntheticAccount())
            for hour in (0, 1):
                at = NOW + hour * HOUR
                listings = [[m["venue"], m["symbol"], m["asset"], "USDT", at] for m in (a, b)]
                await owner.call(dict(type="mr_listings", rows=listings, as_of_ms=at))
                for m in (a, b):
                    if not hour:
                        await owner.call(dict(type="market", market=m))
                    data = bars(m["id"], spikes=bool(hour and m == b))
                    if m == a and not hour:
                        data["rows"][0][3] = data["rows"][1][3] = "90"
                    for row in data["rows"]:
                        row[0] += hour * HOUR
                    await owner.call(dict(data, observed_ms=at))
                if not hour:
                    await quote(owner, key, "100", NOW)
                    await start(cast(Any, owner))
                    (buy,) = await owner.call(dict(type="commands"))
                    assert (buy["market"], buy["price"]) == (key, "50")
                    await gateway.dispatch(buy["id"])
            # Lower reversals on A do not penalize the upper-wick profile.
            # The second review changes A's rank while its original BUY rests.
            pair = (await tick(owner, key, "49", 60))["markets"][0]
            assert pair["mr_cycle"] == dict(rank=2, count=2, paths=1, wick_flags=1, step=50)
            assert pair["mr_next"] == dict(rank=1, count=2, paths=1, wick_flags=1, step=27)
            await filled(owner, buy, NOW + HOUR)
            (sell,) = await owner.call(dict(type="commands"))
            assert sell["price"] == "75"
            await gateway.dispatch(sell["id"])
            await tick(owner, key, "100", 61)
            await filled(owner, sell, NOW + HOUR + MINUTE)
            await tick(owner, key, "100", 62)
            new = await owner.call(dict(type="commands"))
            assert [F(o["price"]) for o in new] == [F("54.75"), F("39.96")]
            before = await owner.call(dict(type="status"))
            assert before["markets"][0]["mr_cycle"] == pair["mr_next"]
            await owner.close()
            owner = Owner(tmp_path / "paper", cfg)
            restored = await owner.call(dict(type="status"))
            assert restored["recovery_hold"] and restored["markets"] == before["markets"]
        finally:
            await owner.close()

    asyncio.run(run())


def _funded_settings(tmp_path: Path) -> Row:
    cfg = settings(tmp_path)
    cfg["venues"][0].update(id="gate", allocated_usdt="1600")
    cfg["profile"]["configuration"]["mr_v1"].update(local_tp="step", cap_reentry=True)
    cfg["profile"]["configuration"]["portfolio_selection_v1"]["top_k"] = 2
    return cfg


@pytest.mark.parametrize(("price", "head"), [(120, "96"), (90, "86.4")])
def test_refused_grid_waits_for_review_and_retains_cap_after_restart(
    engine: Path, tmp_path: Path, price: int, head: str
) -> None:
    # P=2 at 100 costs more than 1600. A same-hour dip to 70 would
    # fit a newly anchored 3% grid. Only the review can replan at 4%.
    m = source(tmp_path / "prices", "gate", "AAA", [100, 70, 60, price, 10], [0, 1, 2, 60, 61])
    plan = _funded(tmp_path, [m], {"AAA": [0.8, 0.8]}, half=False)
    plan["selection_features"] = feature_file(
        tmp_path / "base.bin", [m], {m["id"]: [observation(0.8, pairs=p) for p in (2, 1)]}
    )
    _windows(tmp_path, plan, {}, bytes(24 * 16))
    report = _result(engine, plan, tmp_path / "full")
    assert report["venue_funding_v1"]["gate"]["refusals"] == 1
    expected = [F(t["price"]) for t in trades(tmp_path / "full") if t["side"] == "BUY"]
    assert len(expected) == 22 and expected[0] == F(head)

    async def run() -> None:
        cfg = _funded_settings(tmp_path)
        owner = Owner(tmp_path / "paper", cfg)
        key = m["id"]
        try:
            await owner.call(
                dict(type="market", market=dict(market(cfg, asset="AAA"), rules=m["rules"]))
            )
            for hour in (0, 1):
                at = NOW + hour * HOUR
                rows = [["gate", "AAA/USDT", "AAA", "USDT", at], ["gate", "B/AAA", "B", "AAA", at]]
                await owner.call(dict(type="mr_listings", rows=rows[: 2 - hour], as_of_ms=at))
                data = bars(key)
                for row in data["rows"]:
                    row[0] += hour * HOUR
                await owner.call(dict(data, observed_ms=at))
                if not hour:
                    await quote(owner, key, "100", NOW)
                    await start(cast(Any, owner))
                    assert not await owner.call(dict(type="commands"))
                    await owner.close()
                    owner = Owner(tmp_path / "paper", cfg)
                    assert (await owner.call(dict(type="status")))["recovery_hold"]
                    await start(cast(Any, owner))
                    pair = (await tick(owner, key, "70", 1))["markets"][0]
                    assert pair["mr_next"]["step"] == 3 and pair["mr_cycle"] is None
                    assert pair["reserved_quote"] == "0" and "funding" in pair["waiting"]
                    assert not await owner.call(dict(type="commands"))
            pair = (await tick(owner, key, str(price), 60))["markets"][0]
            assert pair["mr_cycle"]["step"] == 4
            orders = await owner.call(dict(type="commands"))
            assert [F(o["price"]) for o in orders] == expected
        finally:
            await owner.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("price", "head", "restart", "review"),
    [
        (110, "96", False, 0),
        (90, "88.47", False, 0),
        (90, "88.47", True, 0),
        (20, "96", True, 110),
        (20, "86.4", True, 90),
    ],
)
def test_sale_releases_same_hour_refusal_at_original_anchor(
    engine: Path, tmp_path: Path, price: int, head: str, restart: bool, review: int
) -> None:
    # The higher ranked MMM receives its first quote after AAA has taken
    # the cash. At release retain the original grid and skip crossed levels.
    offsets = [1, 2, 3, 4] + ([60, 61] if review else [])
    a = source(
        tmp_path / "prices",
        "gate",
        "AAA",
        [100, 95, 102, 99, 99] + ([99, 99] if review else []),
        [0, *offsets],
    )
    b = source(
        tmp_path / "prices",
        "gate",
        "MMM",
        [100, price, 110, 10] + ([review, 1] if review else []),
        offsets,
    )
    hours = 2 if review else 1
    plan = _funded(tmp_path, [a, b], {"AAA": [0.6] * hours, "MMM": [0.9] * hours}, half=False)
    # Just short of both grids initially. After one profitable sale both fit.
    cash = "2849" if review else "1600"
    plan["configurations"][0]["venue_funding_v1"]["gate"] = cash
    _result(engine, plan, tmp_path / "full")
    first, sale, *later = trades(tmp_path / "full")
    assert [first["side"], sale["side"]] == ["BUY", "SELL"]
    assert later[0]["timestamp_ms"] == START + (61 if review else 4) * MINUTE
    expected = [F(t["price"]) for t in later if t["source_id"] == b["id"]]
    assert expected[0] == F(head)

    async def run() -> None:
        cfg = _funded_settings(tmp_path)
        cfg["venues"][0]["allocated_usdt"] = cash
        owner = Owner(tmp_path / "paper", cfg)
        try:
            for asset, m in (("AAA", a), ("MMM", b)):
                detail = dict(market(cfg, asset=asset), rules=m["rules"])
                await owner.call(dict(type="market", market=detail))
                await owner.call(bars(m["id"], spikes=m == a))
            await quote(owner, a["id"], "100", NOW)
            await start(cast(Any, owner))
            gateway = OfflineGateway(owner, SyntheticAccount())
            buys = await posted(owner, gateway)
            assert F(buys[0]["price"]) == F(first["price"])
            await quote(owner, b["id"], "100", NOW + MINUTE)
            pair = (await tick(owner, a["id"], "95", 1))["markets"][1]
            assert pair["mr_rank"] == 1 and "funding" in pair["waiting"]
            await filled(owner, buys[0], NOW + MINUTE)
            (sell,) = await owner.call(dict(type="commands"))
            assert F(sell["price"]) == F(sale["price"])
            await gateway.dispatch(sell["id"])
            at = NOW + 2 * MINUTE
            await quote(owner, b["id"], str(price), at)
            await tick(owner, a["id"], "102", 2)
            await filled(owner, sell, at)
            if restart:
                # The sale gives an initial opportunity at 90, but the BUY
                # cancellations have not released enough to post the ladder.
                state = await owner.call(dict(type="tick", now_ms=at))
                reason = state["markets"][1]["waiting"]
                assert ("no eligible BUY levels" if review else "funding") in reason
            for cancel in await owner.call(dict(type="commands")):
                assert cancel["kind"] == "Cancel"
                await gateway.dispatch(cancel["id"])
            assert not await owner.call(dict(type="commands"))
            if restart:
                # Recover between the release and the next ranked decision.
                # A rebound cannot restore levels skipped before the restart.
                await owner.close()
                owner = Owner(tmp_path / "paper", cfg)
                state = await owner.call(dict(type="status"))
                assert state["recovery_hold"] and not state["working_orders"]
                proof = await owner.call(
                    dict(
                        type="reconcile",
                        source="synthetic_account",
                        complete=True,
                        expected_sequence=state["sequence"],
                        quote_balances=state["funds"],
                        base_balances={},
                        open_clients=[],
                        unowned_orders=[],
                    )
                )
                await owner.call(
                    dict(
                        type="resume",
                        actor="test",
                        reason="mock",
                        confirmed=True,
                        expected_sequence=proof["sequence"],
                    )
                )
                at += MINUTE
                await quote(owner, a["id"], "99", at)
                await quote(owner, b["id"], "110", at)
            await owner.call(dict(type="tick", now_ms=at))
            if review:
                # Every MMM level was crossed. The rebound must leave it
                # flat despite sufficient funds, until the next review.
                reopened = await owner.call(dict(type="commands"))
                assert {o["market"] for o in reopened} == {a["id"]}
                gateway = OfflineGateway(owner, SyntheticAccount())
                for cmd in reopened:
                    await gateway.dispatch(cmd["id"])
                for m in (a, b):
                    data = bars(m["id"], spikes=m == a)
                    for row in data["rows"]:
                        row[0] += HOUR
                    await owner.call(dict(data, observed_ms=NOW + HOUR))
                await quote(owner, a["id"], "99", NOW + HOUR)
                await tick(owner, b["id"], str(review), 60)
            orders = await owner.call(dict(type="commands"))
            assert {o["market"] for o in orders} == {b["id"]}
            assert [F(o["price"]) for o in orders] == expected
        finally:
            await owner.close()

    asyncio.run(run())


@pytest.mark.parametrize("maximum", [10, 20, 30, 50])
@pytest.mark.parametrize("signal", ["either", "up"])
def test_r05_to_r12_ladders_and_cost_match_funded_cpp(
    engine: Path, tmp_path: Path, maximum: int, signal: str
) -> None:
    config = validate_configuration(ranked(tmp_path, maximum, signal))
    profile = config["profile"]["configuration"]
    mr = profile["mr_v1"]
    # A lower reversal only affects the either-direction score. The C++
    # input encodes the direction-specific 60-day bit in the window packet.
    assert [wick_detected(mr, i) for i in range(4)] == [False, signal == "either", True, True]
    markets = [source(tmp_path / "prices", "gate", symbol, [100, 20]) for symbol in ("AAA", "BBB")]
    plan = _funded(tmp_path, markets, {"AAA": [0.8], "BBB": [0.6]}, half=False)
    cfg = plan["configurations"][0]
    cfg["mr_v1"].update(mr)
    cfg["venue_funding_v1"] = {"gate": "10000"}
    sigmas = b"".join(struct.pack("<dd", v, v) * 24 for v in (0.8, 0.6))
    _windows(tmp_path, plan, {markets[0]["id"]: bytes([8 if signal == "either" else 0])}, sigmas)
    if signal == "up":
        windows = plan["windows_features_v1"]
        path = Path(windows["path"])
        packet = b"GRIDWINU" + path.read_bytes()[8:]
        path.write_bytes(packet)
        windows["sha256"] = hashlib.sha256(packet).hexdigest()
    report = _result(engine, plan, tmp_path / "full")
    selected = {row["source_id"]: row for row in report["portfolio_selection"]["end_selected"]}
    executions = trades(tmp_path / "full")
    for i, archived in enumerate(markets):
        key = archived["id"]
        rank = (2 - i) if signal == "either" else (1 + i)
        evidence = cycle_inputs(mr, 1, 1 - i, rank=rank, count=2)
        assert F(selected[key]["cycle_step_pct"]) == evidence["step"]
        ctx = context()
        ctx.profile = PairPolicy(profile)
        ctx.rules = rules(min_cost="0")
        policy = ctx.profile.with_step(evidence["step"])
        assert ranking_cost(policy, ctx.rules, F(100)) == F(selected[key]["cost"])
        run = Run(ctx, start=False)
        run.state["mr_next"] = evidence
        posted = places(run.event("start"), "buy")
        assert [(F(o["price"]), F(o["amount"])) for o in posted] == [
            (F(t["price"]), F(t["quantity"])) for t in executions if t["source_id"] == key
        ]
