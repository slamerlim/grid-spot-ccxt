"""Confirmed open-grid lifts through the paper owner's real order lifecycle."""

import asyncio
from decimal import Decimal
from fractions import Fraction as F
from pathlib import Path
from typing import Any, cast

import pytest

from grid.live.config import ConfigurationError, PairPolicy, validate_configuration
from grid.live.engine import highest_buy, request_cancel
from grid.live.mr import MINUTE
from grid.live.owner import Owner
from grid.native.connection import OfflineGateway, SyntheticAccount
from tests.live.test_engine import Run, context, places
from tests.live.test_mr_buy_only import comparison
from tests.live.test_mr_decisions import filled, posted
from tests.live.test_mr_paper import bars, prepare, quote, tick
from tests.native.test_runtime import NOW, fill, market, observation, start
from tests.research.test_leader_prepost import _result
from tests.research.test_research_sweep_gap_policy import engine as engine
from tests.research.test_stability_ladder import fills
from tests.research.test_sweep_mr_open_lift import _plan

type Row = dict[str, Any]


def profile(path: Path) -> Row:
    cfg = comparison(path, "F01")
    cfg["profile"]["configuration"]["mr_v1"]["lift_open_grid"] = True
    return cfg


@pytest.mark.parametrize(
    "change",
    [
        dict(lift_open_grid=1),
        dict(lift_open_grid=False),
        dict(cap_reentry=False),
        dict(trail_minutes=4),
        dict(trail_minimum=False),
        dict(local_tp="step"),
    ],
)
def test_strict_open_lift_profile(tmp_path: Path, change: Row) -> None:
    cfg = profile(tmp_path)
    cfg["profile"]["configuration"]["mr_v1"].update(change)
    with pytest.raises(ConfigurationError):
        validate_configuration(cfg)


async def open_position(o: Owner, cfg: Row, gw: OfflineGateway) -> tuple[str, list[Row], Row]:
    key = await prepare(o, cfg)
    buys = await posted(o, gw)
    await filled(o, buys[0], NOW)
    (sell,) = await o.call(dict(type="commands"))
    assert sell["side"] == "sell" and sell["price"] == "103.68"
    await gw.dispatch(sell["id"])
    return key, buys, sell


@pytest.mark.parametrize("anchor", [100, 102])
def test_lift_minimum_lot_matches_cpp(engine: Path, tmp_path: Path, anchor: int) -> None:
    # At a 93 USDT minimum, lifting the next BUY from 92.16 to 94 halves its size.
    # Supply the same fresh minute prices throughout the five-minute confirmation.
    prices = [100, 95, *([anchor] * 6), 91, 110]
    plan = _plan(tmp_path, prices, list(range(len(prices))))
    plan["sources"][0]["rules"]["min_cost"] = "93"
    plan["configurations"][0]["venue_funding_v1"]["gate"] = "5000"
    _result(engine, plan, tmp_path / "full")
    expected = [(F(t["price"]), F(t["quantity"])) for t in fills(tmp_path / "full")]

    async def run() -> None:
        cfg = profile(tmp_path)
        cfg["venues"][0]["allocated_usdt"] = "5000"
        o = Owner(tmp_path / "paper", cfg)
        try:
            gw = OfflineGateway(o, SyntheticAccount())
            m = market(cfg)
            m["rules"]["min_cost"] = "93"
            key = m["id"]
            await o.call(dict(type="market", market=m))
            await o.call(bars(key, True))
            await quote(o, key, "100", NOW)
            await start(cast(Any, o))
            first, *tail = await posted(o, gw)
            assert len(tail) == 21 and (tail[0]["price"], tail[0]["amount"]) == ("92.16", "2")
            await tick(o, key, "95", 1)
            await filled(o, first, NOW + MINUTE)
            (sell,) = await o.call(dict(type="commands"))
            await gw.dispatch(sell["id"])
            for minute in range(2, 8):
                await tick(o, key, str(anchor), minute)
            cancels = await o.call(dict(type="commands"))
            if anchor == 102:
                assert len(cancels) == 21
                for cmd in cancels:
                    assert cmd["kind"] == "Cancel" and cmd["side"] == "buy"
                    await gw.dispatch(cmd["id"])
                await tick(o, key, "102", 7)
                wave = await o.call(dict(type="commands"))
                tail = [cmd for cmd in wave if cmd["side"] == "buy"]
                assert len(tail) == 21 and (tail[0]["price"], tail[0]["amount"]) == ("94", "1")
                for cmd in wave:
                    await gw.dispatch(cmd["id"])
                (sell,) = await o.call(dict(type="commands"))
                await gw.dispatch(sell["id"])
            else:
                assert not cancels
            await tick(o, key, "91", 8)
            await filled(o, tail[0], NOW + 8 * MINUTE)
            (cancel,) = await o.call(dict(type="commands"))
            assert cancel["kind"] == "Cancel" and cancel["client_id"] == sell["client_id"]
            await gw.dispatch(cancel["id"])
            (sale,) = await o.call(dict(type="commands"))
            assert sale["side"] == "sell"
            assert [(F(c["price"]), F(c["amount"])) for c in (first, tail[0], sale)] == expected
        finally:
            await o.close()

    asyncio.run(run())


def test_held_lift_keeps_remaining_levels_sell_origin_and_finality(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = profile(tmp_path)
        o = Owner(tmp_path / "paper", cfg)
        try:
            gw = OfflineGateway(o, SyntheticAccount())
            key, buys, sell = await open_position(o, cfg, gw)
            assert [b["price"] for b in buys[:2]] == ["96", "92.16"]
            for start, dip, price, head, target in (
                (1, "101", "102", "93.08", "104.72"),
                (8, "104", "104.5", "95.84", "107.83"),
            ):
                for minute in range(start, start + 5):
                    status = await tick(o, key, price, minute)
                    assert not status["commands"]
                    if minute == start:
                        await quote(o, key, dip, NOW + minute * MINUTE + 1)
                await tick(o, key, price, start + 5)
                cancels = await o.call(dict(type="commands"))
                assert len(cancels) == len(buys) - 1
                assert all(c["kind"] == "Cancel" and c["side"] == "buy" for c in cancels)
                for cmd in cancels:
                    await gw.dispatch(cmd["id"])
                assert not await o.call(dict(type="commands"))
                state = await tick(o, key, dip, start + 6)
                assert state["markets"][0]["spent"] == "96"
                assert F(state["markets"][0]["reserved_quote"]) > 0
                wave = await o.call(dict(type="commands"))
                (cancel,) = [c for c in wave if c["side"] == "sell"]
                assert cancel["kind"] == "Cancel" and cancel["client_id"] == sell["client_id"]
                tail = [c for c in wave if c["side"] == "buy"]
                assert len(tail) == len(buys) - 1 and tail[0]["price"] == head
                assert all(c["kind"] == "PlaceLimit" for c in tail)
                for cmd in wave:
                    await gw.dispatch(cmd["id"])
                (sell,) = await o.call(dict(type="commands"))
                assert sell["kind"] == "PlaceLimit" and sell["side"] == "sell"
                assert sell["amount"] == "1" and sell["price"] == target
                await gw.dispatch(sell["id"])
            await filled(o, tail[0], NOW + 14 * MINUTE)
            (cancel,) = await o.call(dict(type="commands"))
            assert cancel["kind"] == "Cancel" and cancel["client_id"] == sell["client_id"]
            await gw.dispatch(cancel["id"])
            (sell,) = await o.call(dict(type="commands"))
            assert sell["price"] == "103.6" and sell["amount"] == "2"
        finally:
            await o.close()

    asyncio.run(run())


def test_bid_at_the_open_grid_anchor_resets_lift_confirmation(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = profile(tmp_path)
        owner = Owner(tmp_path / "paper", cfg)
        try:
            gateway = OfflineGateway(owner, SyntheticAccount())
            key, _, _ = await open_position(owner, cfg, gateway)
            start = await tick(owner, key, "102", 1)
            assert start["markets"][0]["mr_rise"]["since"] == NOW + MINUTE
            flat = await tick(owner, key, "100", 2)
            assert flat["markets"][0]["mr_rise"] is None and not flat["commands"]
            restarted = await tick(owner, key, "102", 6)
            assert restarted["markets"][0]["mr_rise"]["since"] == NOW + 6 * MINUTE
            assert not restarted["commands"]
        finally:
            await owner.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("paid", "target"),
    [
        ("85", "99.54"),  # Normal TP 91.8 is below BUY 92.16.
        ("85.33", "99.54"),  # Normal TP rounds up to the same tick as BUY.
        ("85.34", "92.17"),  # Already above BUY, do not raise it.
    ],
)
def test_tp_above_own_buy_survives_owner_restart(tmp_path: Path, paid: str, target: str) -> None:
    async def run() -> None:
        cfg = profile(tmp_path)
        o = Owner(tmp_path / "paper", cfg)
        try:
            await prepare(o, cfg)
            buys = await posted(o, OfflineGateway(o, SyntheticAccount()))
            first = buys[0]
            trade = fill(dict(first, price=paid), "improved", NOW)
            await o.call(observation(first, status="closed", filled="1", trades=[trade]))
            (sell,) = await o.call(dict(type="commands"))
            assert (sell["side"], sell["price"], sell["amount"]) == ("sell", target, "1")
            assert F(sell["price"]) > F(buys[1]["price"]) == F("92.16")
            await o.close()
            o = Owner(tmp_path / "paper", cfg)
            assert await o.call(dict(type="commands")) == [sell]
            for buy in buys[1:]:
                await o.call(observation(buy))
            status = await o.call(dict(type="status"))
            assert F(status["markets"][0]["spent"]) == F(paid)
            account = next(iter(status["funds"]))
            quote_balance = Decimal(10000) - Decimal(paid) * Decimal("1.002")
            await o.call(
                dict(
                    type="reconcile",
                    source="synthetic_account",
                    complete=True,
                    expected_sequence=status["sequence"],
                    quote_balances={account: str(quote_balance.normalize())},
                    base_balances={account + ":A": "1"},
                    open_clients=[b["client_id"] for b in buys[1:]],
                    unowned_orders=[],
                )
            )
            await OfflineGateway(o, SyntheticAccount()).dispatch(sell["id"])
            assert not await o.call(dict(type="commands"))
        finally:
            await o.close()

    asyncio.run(run())


def test_cancel_pending_buy_still_sets_tp_until_final(tmp_path: Path) -> None:
    ctx = context()
    ctx.profile = PairPolicy(profile(tmp_path)["profile"]["configuration"])
    run = Run(ctx, start=False)
    run.state["mr_next"] = dict(step=4, paths=1, wick_flags=0)
    run.event("start")
    run.acknowledge_buys()
    run.state = request_cancel(run.state, 2).state
    run.event("cancel_ack", order_id=2)
    (sell,) = places(run.fill(1, "first", price="85"), "sell")
    assert sell["price"] == "99.54" and highest_buy(run.state) == F("92.16")
    run.report(2, "canceled")
    assert highest_buy(run.state) == F("88.47")


@pytest.mark.parametrize("exit_wins", [True, False])
def test_restore_higher_buy_tail_reprices_sell_first_then_recomputes_on_buy(
    tmp_path: Path, exit_wins: bool
) -> None:
    ctx = context()
    ctx.profile = PairPolicy(profile(tmp_path)["profile"]["configuration"])
    run = Run(ctx, start=False)
    run.state["mr_next"] = dict(step=4, paths=1, wick_flags=0)
    buys = places(run.event("start"), "buy")
    run.acknowledge_buys()
    run.fill(1, "entry")
    (old,) = run.sells()
    run.report(old["id"])
    for o in buys[1:]:
        run.report(o["id"], "canceled")
    # A reselected ladder has a higher confirmed anchor. Its first
    # still-unused BUY is now 129.02, above the old SELL at 103.68.
    run.state.update(anchor="140", mr_withdrawn=[o["id"] for o in buys[1:]])
    assert ctx.book
    ctx.book.update(bid="140", ask="140")
    (cancel,) = run.reconcile().commands
    assert cancel["type"] == "Cancel" and cancel["value"]["order_id"] == old["id"]
    assert not run.event("cancel_ack", order_id=old["id"]).commands
    assert not run.reconcile().commands
    if exit_wins:
        new = places(run.fill(old["id"], "exit"), "buy")
        assert "planned_buy_head" not in run.state and not run.sells()
        assert run.state["position_principal"] == "0"
        assert new and F(new[0]["price"]) < F(old["price"])
        return
    (higher,) = places(run.report(old["id"], "canceled"), "sell")
    assert higher["price"] == "139.35"
    assert not run.reconcile().commands
    tail = places(run.report(higher["id"]), "buy")
    assert len(tail) == len(buys) - 1
    assert [b["price"] for b in tail[:2]] == ["129.02", "123.86"]
    run.acknowledge_buys()
    (cancel,) = run.fill(tail[0]["id"], "second").commands
    assert cancel["type"] == "Cancel" and cancel["value"]["order_id"] == higher["id"]
    (updated,) = places(run.report(higher["id"], "canceled"), "sell")
    # Mean 112.51 gives 121.52. Apply TP 8% to the next remaining BUY instead.
    assert (updated["price"], updated["amount"]) == ("133.77", "2")
    assert run.state["position_principal"] == "225.02"
    assert highest_buy(run.state) == F("123.86")
    assert all(not run.order(o["id"])["cancel_requested"] for o in tail[1:])


@pytest.mark.parametrize("during", ["buy", "sell"])
@pytest.mark.parametrize("sold", ["1", "3"])
def test_old_sell_fills_while_lifting(tmp_path: Path, during: str, sold: str) -> None:
    async def run() -> None:
        cfg = profile(tmp_path)
        o = Owner(tmp_path / "paper", cfg)
        try:
            gw = OfflineGateway(o, SyntheticAccount())
            m = market(cfg)
            m["rules"]["min_cost"] = "200"  # 3 units in the first lot, 2 still sellable.
            key = m["id"]
            await o.call(dict(type="market", market=m))
            await o.call(bars(key, True))
            await quote(o, key, "100", NOW)
            await start(cast(Any, o))
            buys = await posted(o, gw)
            await filled(o, buys[0], NOW)
            (sell,) = await o.call(dict(type="commands"))
            assert (sell["amount"], sell["price"]) == ("3", "103.68")
            await gw.dispatch(sell["id"])
            for minute in range(1, 7):
                await tick(o, key, "102", minute)
            cancels = await o.call(dict(type="commands"))
            assert len(cancels) == len(buys) - 1
            if during == "sell":
                for cmd in cancels:
                    await gw.dispatch(cmd["id"])
                await tick(o, key, "102", 7)
                for cmd in await o.call(dict(type="commands")):
                    if cmd["side"] == "buy":
                        await gw.dispatch(cmd["id"])
                (cancel,) = await o.call(dict(type="commands"))
                assert cancel["kind"] == "Cancel" and cancel["client_id"] == sell["client_id"]
            at = NOW + (7 if during == "sell" else 6) * MINUTE
            status = "closed" if sold == "3" else "canceled" if during == "sell" else "open"
            await o.call(
                observation(sell, status=status, filled=sold, trades=[fill(sell, "take", at, sold)])
            )
            if during == "buy":
                for cmd in cancels:
                    await gw.dispatch(cmd["id"])
            result = (await tick(o, key, "102", 8))["markets"][0]
            assert result["owned"] == str(3 - int(sold))
            assert result["spent"] == str(96 * (3 - int(sold)))
            orders = await o.call(dict(type="commands"))
            sells = [cmd for cmd in orders if cmd["side"] == "sell"]
            if sold == "1" and during == "sell":
                (new,) = sells
                assert (new["kind"], new["amount"], new["price"]) == ("PlaceLimit", "2", "105.76")
            else:
                assert not sells
                if sold == "1":
                    assert orders[0]["price"] == buys[1]["price"]
                elif during == "sell":
                    assert all(cmd["kind"] == "Cancel" for cmd in orders)
        finally:
            await o.close()

    asyncio.run(run())
