"""Capped MR reentry with listing/rank-sensitive BUYs and a fixed basket TP."""

import asyncio
import hashlib
import struct
from fractions import Fraction as F
from math import ceil
from pathlib import Path
from typing import Any

import pytest

from grid.live.config import ConfigurationError, PairPolicy, validate_configuration
from grid.live.engine import request_cancel
from grid.live.mr import HOUR, MINUTE, cycle_inputs
from grid.live.owner import Owner
from grid.native.connection import OfflineGateway, SyntheticAccount
from tests.live.test_config import rules
from tests.live.test_engine import Run, context, places
from tests.live.test_mr_decisions import filled, posted
from tests.live.test_mr_paper import bars, prepare, quote, settings, tick
from tests.live.test_mr_scope_alignment import two_grids
from tests.native.test_runtime import NOW
from tests.research.test_leader_prepost import _result
from tests.research.test_research_sweep_gap_policy import START, source
from tests.research.test_research_sweep_gap_policy import engine as engine
from tests.research.test_stability_ladder import fills
from tests.research.test_sweep_mr_ranked_funding import _funded
from tests.research.test_sweep_mr_windows import _windows

type Row = dict[str, Any]

# The other eight arms select half the pairs on each venue. A globally
# ranked top portfolio cannot stand in for that policy.
CASES = {
    "F01": (7, 0, "either", 8),
    "F03": (90, 0, "either", 8),
    "F13": (7, 0, "either", 4),
    "F14": (7, 0, "either", 6),
    **{
        f"F{i:02}": (90, ceiling, direction, 8)
        for direction, start in (("either", 5), ("up", 9))
        for i, ceiling in enumerate((10, 20, 30, 50), start)
    },
    **{f"F{i:02}": (7, ceiling, "either", 8) for i, ceiling in enumerate((4, 5, 7, 10), 17)},
}


def comparison(path: Path, case: str) -> Row:
    sigma, ceiling, direction, target = CASES[case]
    cfg = settings(path)
    profile = cfg["profile"]
    profile["strategy_plan_options"].update(usdt_listings_v1=True, listing_days_v1=30)
    row = profile["configuration"]
    row.update(id=case, tp_pct=str(target))
    mr = row["mr_v1"]
    mr.update(
        cap_reentry=True,
        local_tp="fixed",
        sigma_days=sigma,
        wick_days=30 if sigma == 7 else 60,
        wick_signal=direction,
    )
    if ceiling:
        mr.update(spacing="ranked", max_step_pct=ceiling)
    return cfg


@pytest.mark.parametrize(
    ("case", "changes"),
    [
        ("F01", dict(cap_reentry=False)),
        ("F01", dict(cap_reentry=1)),
        ("F01", dict(spacing="narrow5")),
        ("F01", dict(wick_days=60)),
        ("F01", dict(wick_minimum=True)),
        ("F03", dict(venue_half=True, review_minutes=60)),
        ("F03", dict(wick_signal="up")),
        ("F05", dict(venue_half=True)),
        ("F05", dict(wick_signal="down")),
        ("F17", dict(local_tp="step")),
        ("F17", dict(wick_signal="up")),
        ("F17", dict(max_step_pct=50)),
    ],
)
def test_unsupported_comparison_fails_closed(tmp_path: Path, case: str, changes: Row) -> None:
    cfg = comparison(tmp_path, case)
    cfg["profile"]["configuration"]["mr_v1"].update(changes)
    with pytest.raises(ConfigurationError):
        validate_configuration(cfg)


@pytest.mark.parametrize("case", CASES)
def test_explicit_paper_configuration(tmp_path: Path, case: str) -> None:
    cfg = comparison(tmp_path, case)
    assert validate_configuration(cfg) == cfg
    profile = cfg["profile"]
    row = profile["configuration"]
    row["tp_freshness_v1"] = "last_known_capped"
    with pytest.raises(ConfigurationError):
        validate_configuration(cfg)
    row["tp_freshness_v1"] = "portfolio"
    del profile["strategy_plan_options"]["usdt_listings_v1"]
    del profile["strategy_plan_options"]["listing_days_v1"]
    with pytest.raises(ConfigurationError):
        validate_configuration(cfg)


@pytest.mark.parametrize(
    ("withdrawal", "bid", "head"),
    [
        ("rank", "120", "99.53"),
        ("rank", "90", "86.4"),
        ("*", "120", "99.53"),
        ("v00", "120", "99.53"),
    ],
)
def test_flat_reselection_keeps_sell_cap_until_confirmed_rise(
    tmp_path: Path, withdrawal: str, bid: str, head: str
) -> None:
    async def run() -> None:
        cfg = comparison(tmp_path, "F01")
        if withdrawal == "v00":
            cfg["profile"]["configuration"]["global_tp_pct"] = "10"
        owner = Owner(tmp_path / "paper", cfg)
        try:
            gateway = OfflineGateway(owner, SyntheticAccount())
            peer, buy = await two_grids(owner, cfg, gateway)
            key = buy["market"]

            async def queued() -> list[Row]:
                return [c for c in await owner.call(dict(type="commands")) if c["market"] == key]

            async def dispatch(kind: str, price: str | None = None) -> None:
                pending = await queued()
                assert pending and all(c["kind"] == kind and c["side"] == "buy" for c in pending)
                if price is not None:
                    assert max(F(c["price"]) for c in pending) == F(price)
                for cmd in pending[:-1]:
                    await gateway.dispatch(cmd["id"])
                assert await queued() == pending[-1:]
                await gateway.dispatch(pending[-1]["id"])

            rank = withdrawal == "rank"

            async def frame(minute: int, price: str) -> Row:
                if not rank:
                    await quote(owner, peer["market"], "700", NOW + minute * MINUTE)
                return await tick(owner, key, price, minute)

            start = 57 if rank else 13
            if not rank:
                # Only the peer has inventory when the 15-minute TP hold completes.
                await filled(owner, peer, NOW)
                for minute in range(1, start):
                    await frame(minute, "100")
            await frame(start, "95")
            await filled(owner, buy, NOW + start * MINUTE)
            (sell,) = await queued()
            assert sell["price"] == "103.68"
            await gateway.dispatch(sell["id"])
            await frame(start + 1, "120")
            await filled(owner, sell, NOW + (start + 1) * MINUTE)
            await dispatch("Cancel")
            await frame(start + 2, "120")
            await dispatch("PlaceLimit", "99.53")
            if rank:
                assert not (await frame(61, "120"))["markets"][1]["selected"]
                data = bars(key)
                for row in data["rows"]:
                    row[0] += HOUR
                await owner.call(dict(data, observed_ms=NOW + 61 * MINUTE))
            else:
                assert (await frame(16, "120"))["cycles"][withdrawal]["signals"] == 1
            await dispatch("Cancel")
            await frame(62 if rank else 17, bid)
            await dispatch("PlaceLimit", head)
            if rank and bid == "120":
                # An ordinary five-minute uplift can still replace the capped ladder.
                for minute in range(63, 67):
                    await frame(minute, bid)
                    assert not await queued()
                await frame(67, bid)
                await dispatch("Cancel")
                await frame(68, bid)
                await dispatch("PlaceLimit", "115.2")
        finally:
            await owner.close()

    asyncio.run(run())


@pytest.mark.parametrize("capped", [True, False])
def test_rejected_repost_and_late_buy_do_not_invent_a_new_anchor(
    tmp_path: Path, capped: bool
) -> None:
    cfg = comparison(tmp_path, "F01") if capped else settings(tmp_path)
    ctx = context()
    ctx.profile = PairPolicy(cfg["profile"]["configuration"])
    ctx.rules = rules(min_cost="0")
    run = Run(ctx, start=False, cash="1")
    run.state.update(
        round_id=2,
        phase="grid_pending",
        anchor="90",
        last_executed_sell_price="103.68",
        sweep_reseed=True,
        mr_next=dict(step=4, paths=1, wick_flags=0),
    )
    assert ctx.book
    ctx.book.update(bid="80", ask="80")
    assert "waiting for complete grid funding and fees" in run.reconcile().notices
    assert run.state["anchor"] == "90" and run.state["sweep_reseed"]
    ctx.book.update(bid="120", ask="120")
    run.state["quote_cash"] = "10000"
    buys = places(run.reconcile(), "buy")
    assert buys[0]["price"] == ("86.4" if capped else "115.2")
    run.acknowledge_buys()
    run.state = request_cancel(run.state, buys[0]["id"]).state
    assert run.fill(buys[0]["id"], "part", "0.4").accepted
    assert not run.sells()
    (sell,) = places(run.fill(buys[0]["id"], "late", "0.6"), "sell")
    assert run.fill(sell["id"], "first_sale", "0.5").accepted
    assert not places(run.fill(sell["id"], "last_sale", "0.5", price="130"), "buy")
    for old in buys[1:]:
        assert run.report(old["id"], "canceled").accepted
    assert run.state["anchor"] == run.state["last_executed_sell_price"] == "130"


@pytest.mark.parametrize(("first", "expected"), [(90, "86.4"), (120, "115.2")])
def test_repeated_withdrawal_tracks_confirmed_anchor(
    tmp_path: Path, engine: Path, first: int, expected: str
) -> None:
    # AAA sells while deselected. On return its grid either starts lower or
    # completes a sustained uplift, then is withdrawn again without a fill.
    scores = {"AAA": [0.95, 0.01, 0.95, 0.01, 0.95], "BBB": [0.5] * 5, "CCC": [0.8] * 5}
    offsets = [0, 1, 60, 119, 120, 121, 126, 180, 240, 241]
    prices = [100, 95, 95, 120, first, first, first, first, 120, 80]
    markets = [
        source(
            tmp_path / "prices", "gate", k, prices if k == "AAA" else [100] * len(prices), offsets
        )
        for k in scores
    ]
    plan = _funded(tmp_path, markets, scores, half=False)
    cfg = plan["configurations"][0]
    cfg["venue_funding_v1"]["gate"] = "10000"
    cfg["mr_v1"]["local_tp"] = "fixed"
    result = _result(engine, plan, tmp_path / "full")
    assert result["grid_uplifts_v1"]["raised"] == int(first == 120)
    buy, sale, next_buy, *_ = fills(tmp_path / "full")
    assert next_buy["timestamp_ms"] == START + 241 * MINUTE
    assert F(next_buy["price"]) == F(expected)

    async def run() -> None:
        config = comparison(tmp_path, "F01")
        owner = Owner(tmp_path / "paper", config)
        try:
            key = await prepare(owner, config)
            gateway = OfflineGateway(owner, SyntheticAccount())

            async def dispatch(kind: str) -> None:
                commands = await owner.call(dict(type="commands"))
                assert commands and all(c["kind"] == kind and c["side"] == "buy" for c in commands)
                for command in commands:
                    await gateway.dispatch(command["id"])

            async def reselect(hour: int, bid: str) -> Row:
                for h in (hour - 1, hour):
                    data = bars(key)
                    for row in data["rows"]:
                        row[0] += h * HOUR
                    await owner.call(dict(data, observed_ms=NOW + hour * HOUR))
                assert (await tick(owner, key, bid, hour * 60))["markets"][0]["selected"]
                commands: list[Row] = await owner.call(dict(type="commands"))
                return commands[0]

            buys = await posted(owner, gateway)
            assert F(buys[0]["price"]) == F(buy["price"])
            await tick(owner, key, "95", 1)
            await filled(owner, buys[0], NOW + MINUTE)
            (sell,) = await owner.call(dict(type="commands"))
            assert F(sell["price"]) == F(sale["price"])
            await gateway.dispatch(sell["id"])
            assert not (await tick(owner, key, "95", 61))["markets"][0]["selected"]
            await dispatch("Cancel")
            await tick(owner, key, "120", 119)
            await filled(owner, sell, NOW + 119 * MINUTE)
            assert not await owner.call(dict(type="commands"))
            head = await reselect(2, str(first))
            assert head["price"] == ("86.4" if first == 90 else "99.53")
            await dispatch("PlaceLimit")
            if first == 120:
                for minute in range(121, 126):
                    await tick(owner, key, "120", minute)
                await dispatch("Cancel")
                await tick(owner, key, "120", 126)
                await dispatch("PlaceLimit")
            assert not (await tick(owner, key, str(first), 181))["markets"][0]["selected"]
            await dispatch("Cancel")
            await owner.close()
            owner = Owner(tmp_path / "paper", config)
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
            head = await reselect(4, "120")
            assert F(head["price"]) == F(next_buy["price"])
        finally:
            await owner.close()

    asyncio.run(run())


@pytest.mark.parametrize("case", CASES)
def test_two_buy_and_replacement_sell_match_cpp(tmp_path: Path, engine: Path, case: str) -> None:
    row = validate_configuration(comparison(tmp_path, case))["profile"]["configuration"]
    mr = row["mr_v1"]
    evidence = cycle_inputs(mr, 1, 0, rank=1, count=2)
    # Two fills in the first pair. The other pair establishes the rank pool.
    low = (100 - evidence["step"]) ** 2 // 100 - 1
    scores = {"AAA": [0.9], "BBB": [0.2]}
    markets = [
        source(
            tmp_path / "prices", "gate", name, [100, low, low, 120] if name == "AAA" else [100] * 4
        )
        for name in scores
    ]
    plan = _funded(tmp_path, markets, scores, half=False)
    cpp = plan["configurations"][0]
    cpp["mr_v1"].update(mr)
    cpp.update(tp_pct=row["tp_pct"], venue_funding_v1={"gate": "10000"})
    sigmas = b"".join(struct.pack("<dd", x, x) * 24 for x in (0.9, 0.2))
    _windows(tmp_path, plan, {}, sigmas)
    if mr["wick_signal"] == "up":
        windows = plan["windows_features_v1"]
        path = Path(windows["path"])
        packet = b"GRIDWINU" + path.read_bytes()[8:]
        path.write_bytes(packet)
        windows["sha256"] = hashlib.sha256(packet).hexdigest()
    _result(engine, plan, tmp_path / "full")
    first, second, exit_row = fills(tmp_path / "full")
    assert [first["side"], second["side"], exit_row["side"]] == ["BUY", "BUY", "SELL"]

    ctx = context()
    ctx.profile = PairPolicy(row)
    ctx.rules = rules(min_cost="0")
    run = Run(ctx, start=False)
    run.state["mr_next"] = evidence
    buys = places(run.event("start"), "buy")
    assert [F(b["price"]) for b in buys[:2]] == [F(first["price"]), F(second["price"])]
    run.acknowledge_buys()
    assert run.fill(buys[0]["id"], "first").accepted
    (old,) = run.sells()
    run.report(old["id"])
    assert run.fill(buys[1]["id"], "second").accepted
    assert run.sells()[0]["id"] == old["id"]
    run.report(old["id"], "canceled")
    (replacement,) = run.sells()
    assert replacement["id"] != old["id"]
    assert F(replacement["amount"]) == F(exit_row["quantity"]) == 2
    target = (F(first["price"]) + F(second["price"])) * (100 + CASES[case][3]) / 2
    assert F(replacement["price"]) == F(exit_row["price"]) == F(ceil(target), 100)
