"""Funded MR decisions for scope exits, using only invented account reports."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from decimal import Decimal
from fractions import Fraction as F
from pathlib import Path
from typing import Any, cast

import pytest

from grid.live.config import PairPolicy
from grid.live.execution import OfflineBatchGateway
from grid.live.mr import MINUTE
from grid.live.owner import Owner
from grid.live.paper import PaperAccount
from grid.live.runtime import Allocation, _mr_net_value
from grid.native.connection import OfflineGateway, SyntheticAccount
from tests.live import test_supervision as supervised
from tests.live.test_config import rules as market_rules
from tests.live.test_engine import Run, context
from tests.live.test_mr_decisions import filled, posted
from tests.live.test_mr_paper import bars, prepare, quote, settings, tick
from tests.native.test_runtime import NOW, fill, market, observation, start

type Row = dict[str, Any]


async def two_grids(o: Owner, c: Row, gateway: OfflineGateway) -> tuple[Row, Row]:
    for symbol in ("A", "B"):
        m = market(c, asset=symbol)
        await o.call(dict(type="market", market=m))
        await o.call(bars(m["id"]))
        await quote(o, m["id"], "100", NOW)
    await start(cast(Any, o))
    orders = await posted(o, gateway)
    first = next(x for x in orders if x["symbol"] == "A/USDT")
    second = next(x for x in orders if x["symbol"] == "B/USDT")
    return first, second


def test_flat_buy_cancels_do_not_delay_scope_completion(tmp_path: Path) -> None:
    async def run() -> None:
        c = settings(tmp_path)
        o = Owner(tmp_path / "state", c)
        try:
            gateway = OfflineGateway(o, SyntheticAccount())
            first, flat = await two_grids(o, c, gateway)
            await filled(o, first, NOW)
            for minute in range(1, 17):
                await quote(o, flat["market"], "100", NOW + minute * MINUTE)
                status = await tick(o, first["market"], "700", minute)
            assert status["cycles"]["*"]["episodes"] == [[1, [first["market"]]]]
            assert status["markets"][1]["exit_since_ms"] == 0
            for command in await o.call({"type": "commands"}):
                assert command["kind"] == "Cancel"
                if command["market"] == first["market"]:
                    await gateway.dispatch(command["id"])
            queued = await o.call({"type": "commands"})
            sell = queued.pop()
            assert sell["side"] == "sell" and sell["market"] == first["market"]
            await gateway.dispatch(sell["id"])
            await filled(o, sell, NOW + 16 * MINUTE)
            done = await o.call({"type": "status"})
            assert done["cycles"]["*"]["completed"] == 1
            assert done["cycles"]["*"]["episodes"] == []
            assert queued and all(x["market"] == flat["market"] for x in queued)
            assert Decimal(done["markets"][1]["reserved_quote"]) > 0
            for cancel in queued:
                await gateway.dispatch(cancel["id"])
            final = await o.call({"type": "status"})
            assert final["cycles"]["*"]["completed"] == 1
            assert final["markets"][1]["reserved_quote"] == "0"
        finally:
            await o.close()

    asyncio.run(run())


@pytest.mark.parametrize("bid", [80, 700])
def test_unofferable_fifo_tail_is_capped_separately(tmp_path: Path, bid: int) -> None:
    c = context()
    c.profile = PairPolicy(settings(tmp_path)["profile"]["configuration"])
    c.rules = market_rules(amount_tick="0.1", min_amount="0.6", min_cost="0")
    run = Run(c, start=False)
    run.state["mr_next"] = dict(step=4, paths=1, wick_flags=0)
    run.event("start")
    run.acknowledge_buys()
    c.rules = market_rules(min_cost="0")
    for i in (1, 2):
        assert run.fill(i, str(i)).accepted
    before = deepcopy(run.state)
    a = Allocation({}, run.context, run.state)
    fee = run.context.sell_fee
    # A coarser step leaves 0.2 of the latest BUY at 92.16. Its gain
    # cannot contribute to a signal. Its loss remains in marked equity.
    price, full, tail = F(bid), F(1), F("0.2")
    sold = price - fee.estimate(price, full)
    remainder = min(tail * F("92.16"), tail * price - fee.estimate(price, tail))
    assert _mr_net_value(a, full + tail, full, price, True) == sold + remainder
    assert run.state == before


def test_mr_reference_caps_only_the_positive_fraction_after_fees(tmp_path: Path) -> None:
    async def run() -> None:
        c = settings(tmp_path)
        o = Owner(tmp_path / "state", c)
        try:
            key = await prepare(o, c)
            buys = await posted(o, OfflineGateway(o, SyntheticAccount()))
            for i, buy in enumerate(buys[:2]):
                trade = fill(buy, str(i), NOW - 1 + i, amount="0.6")
                await o.call(observation(buy, status="canceled", filled="0.6", trades=[trade]))
            for minute in range(1, 17):
                status = await tick(o, key, "700", minute)
            assert status["cycles"]["*"]["signals"] == 1
            assert status["cycles"]["*"]["reference"] == "10603.94707137"
            assert status["markets"][0]["owned"] == "1.2"
            assert status["markets"][0]["spent"] == "112.896"
            assert status["markets"][0]["cost"] == "113.121792"
        finally:
            await o.close()

    asyncio.run(run())


def test_supervised_book_batch_cannot_reuse_the_first_mark(tmp_path: Path) -> None:
    async def run() -> None:
        c = supervised.settings(tmp_path)
        c.update(schema="grid-python-runtime-v1", profile=settings(tmp_path)["profile"])
        owner = Owner(tmp_path / "state", c)
        account = PaperAccount(c, "demo")
        gateway = OfflineBatchGateway(owner, {"demo": account}, clock=lambda: NOW)
        try:
            initial, _, book = supervised.facts(c)
            await owner.call(initial)
            await owner.call(bars(book["market"]))
            await owner.call(
                dict(
                    type="mr_listings",
                    as_of_ms=NOW,
                    rows=[["demo", "COIN/USDT", "COIN", "USDT", NOW]],
                )
            )
            await owner.call(book)
            await supervised.arm(owner, await gateway.synchronize())
            await owner.call(dict(type="tick", now_ms=NOW))
            buys = await owner.call(dict(type="ready_commands"))
            account.immediate[buys[0]["client_id"]] = dict(timestamp=NOW - 1)
            reports = await gateway.dispatch_batch([x["id"] for x in buys])
            assert all(x["outcome"] == "reconciled" for x in reports)
            high = dict(book, bid="700", ask="701", bids=[["700", "1"]])
            await owner.call(high)
            status = await owner.call(dict(type="tick", now_ms=NOW))
            assert all(cycle["since"] == NOW for cycle in status["cycles"].values())
            await owner.call(dict(type="books", events=[high, book, high]))
            after = await owner.call(dict(type="status"))
            assert all(cycle["since"] is None for cycle in after["cycles"].values())
            assert status["commands"] == after["commands"]
        finally:
            await gateway.close()
            await account.close()
            await owner.close()

    asyncio.run(run())


def test_venue_then_global_preserves_cash_and_resets_references_once(tmp_path: Path) -> None:
    async def run() -> None:
        c = settings(tmp_path, 2)
        o = Owner(tmp_path / "state", c)
        try:
            key = await prepare(o, c)
            gateway = OfflineGateway(o, SyntheticAccount())
            buys = await posted(o, gateway)
            await filled(o, buys[0], NOW)
            for minute in range(1, 17):
                first = await tick(o, key, "630", minute)
            assert first["cycles"]["v00"]["signals"] == 1
            assert first["cycles"]["*"]["reference"] == "20000"
            for cancel in await o.call({"type": "commands"}):
                await gateway.dispatch(cancel["id"])
            (venue_sell,) = await o.call({"type": "commands"})
            await gateway.dispatch(venue_sell["id"])
            for minute in range(17, 33):
                status = await tick(o, key, "800", minute)
                if minute == 17:
                    assert status["cycles"]["v00"]["peak"] == "0"
                    assert status["cycles"]["*"]["peak"] == "96"
                    assert status["cycles"]["*"]["since"] == NOW + minute * MINUTE
                    (cancel,) = await o.call({"type": "commands"})
                    await gateway.dispatch(cancel["id"])
                    (repriced,) = await o.call({"type": "commands"})
                    await gateway.dispatch(repriced["id"])
            clocks = status["cycles"]
            assert clocks["*"]["signals"] == clocks["v00"]["signals"] == 1
            assert clocks["v00"]["completed"] == 0
            assert clocks["v00"]["superseded"] == 1
            assert clocks["v00"]["episodes"] == []
            assert clocks["v01"]["reference"] == "10000"
            assert Decimal(clocks["*"]["reference"]) == Decimal(clocks["v00"]["reference"]) + 10000
            assert status["markets"][0]["exit_since_ms"] == NOW + 16 * MINUTE
            assert status["markets"][0]["spent"] == "96"
            later = await tick(o, key, "900", 33)
            assert later["cycles"]["*"]["peak"] == "0"
            assert later["cycles"]["*"]["reference"] == clocks["*"]["reference"]
            assert later["cycles"]["*"]["since"] is None
            (cancel,) = await o.call({"type": "commands"})
            assert cancel["kind"] == "Cancel" and cancel["side"] == "sell"
        finally:
            await o.close()

    asyncio.run(run())


@pytest.mark.parametrize("depth", [False, True])
def test_minimum_limit_never_marks_profit_at_a_higher_price(tmp_path: Path, depth: bool) -> None:
    async def run() -> None:
        c = settings(tmp_path)
        o = Owner(tmp_path / "state", c)
        try:
            gateway = OfflineGateway(o, SyntheticAccount())
            first, second = await two_grids(o, c, gateway)
            await filled(o, first, NOW - 1)
            await filled(o, second, NOW)
            orders = await o.call({"type": "commands"})
            for order in orders:
                await gateway.dispatch(order["id"])
            sell = next(x for x in orders if x["market"] == first["market"])
            # Enough realized cash to trigger even with B in loss. Its one
            # unit is worth 80 and a valid resting LIMIT requires at least 85.
            sale = fill(dict(sell, price="700"), "improved", NOW)
            sale["fees"][0]["cost"] = "0.2"  # Reported maker fee below the reserved maximum.
            await o.call(observation(sell, status="closed", filled=sell["amount"], trades=[sale]))
            for minute in range(1, 17):
                at = NOW + minute * MINUTE
                book = dict(
                    type="book", market=second["market"], bid="80", ask="81", observed_ms=at
                )
                if depth:
                    book["bids"] = [["80", "1"]]
                await o.call(book)
                status = await o.call({"type": "tick", "now_ms": at})
            cycle = status["cycles"]["*"]
            if depth:
                assert cycle["signals"] == 0 and cycle["since"] is None
                return
            assert cycle["signals"] == 1
            assert Decimal(cycle["reference"]) == Decimal("10587.256") - Decimal("0.00000063")
            for cmd in await o.call({"type": "commands"}):
                if cmd["market"] == second["market"]:
                    await gateway.dispatch(cmd["id"])
            offers = [x for x in await o.call({"type": "commands"}) if x["kind"] == "PlaceLimit"]
            (offer,) = offers
            assert offer["side"] == "sell" and offer["price"] == "85"
        finally:
            await o.close()

    asyncio.run(run())


@pytest.mark.parametrize("event", ["steady", "dip", "thin", "expiry"])
def test_each_intermediate_book_matches_full_confirmation_valuation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    """Mixed markets, duplicate symbols, late arrival and independent venue clocks."""

    async def run() -> None:
        c = supervised.settings(tmp_path, ("gate", "other"))
        c.update(schema="grid-python-runtime-v1", profile=settings(tmp_path)["profile"])
        s = await supervised.service(tmp_path, c)
        o = s.owner
        books: dict[str, Row] = {}

        def mark(asset: str, at: int, px: int, size: str = "1") -> Row:
            row = dict(
                books[asset], bid=str(px), ask=str(px + 1), bids=[[str(px), size]], observed_ms=at
            )
            if asset == "B":
                row["reference"] = dict(
                    kind="gate_spot_limits", timestamp=at, buy_max="800", sell_min="1"
                )
            return row

        try:
            listings = []
            for asset in ("A", "B", "C"):
                entry, _, book = supervised.facts(c, int(asset == "C"), asset)
                books[asset] = book
                if asset == "B":
                    entry["market"]["reference_kind"] = "gate_spot_limits"
                venue = entry["market"]["venue"]
                listings.append([venue, asset + "/USDT", asset, "USDT", NOW])
                await o.call(entry)
                await o.call(bars(book["market"]))
                await o.call(mark(asset, NOW, 100))
            await o.call(dict(type="mr_listings", as_of_ms=NOW, rows=listings))
            await s.control("resume", "test", "invented", confirmed=True)
            assert (await s.step())["working_orders"] == 66
            for account in s.accounts.values():
                for cid, order in account.orders.items():
                    if order["price"] == "96":
                        account.match(cid, NOW - 1)
            assert (await s.step())["working_orders"] == 66
            first = NOW + 1000
            high = [
                mark(asset, first, price)
                for asset, price in zip("ABC", (400, 400, 700), strict=True)
            ]
            await o.call(dict(type="books", events=high))
            initial = await o.call(dict(type="tick", now_ms=first))
            assert all(cycle["since"] == first for cycle in initial["cycles"].values())
            runtime = o._runtime
            current, full = runtime._confirmation_values, runtime._portfolio_values
            counts = []

            def count(*args: Any, **kwargs: Any) -> dict[str, Row]:
                counts.append(len(args[0]))
                return full(*args, **kwargs)

            def compare(a: Allocation, at: int, batch: Any) -> dict[str, Row]:
                result = current(a, at, batch)
                now = max(
                    runtime.now,
                    *(
                        b.context.book["observed_ms"]
                        for b in runtime.allocations.values()
                        if b.context.book
                    ),
                )
                expected = full(runtime._items(), None, False, observation_ms=now)
                for scope, row in expected.items():
                    assert {k: result[scope][k] for k in row} == row
                return result

            t = first + 100
            events = [
                mark("A", t + 2, 402),
                mark("C", t, 710),
                mark("A", t + 3, 100 if event == "dip" else 405, "0.5" if event == "thin" else "1"),
                mark("A", t + 4, 410),
                mark("C", first + (5001 if event == "expiry" else 5000), 715),
            ]
            with monkeypatch.context() as patch:
                patch.setattr(runtime, "_portfolio_values", count)
                patch.setattr(runtime, "_confirmation_values", compare)
                await o.call(dict(type="books", events=events))
            status = await o.call(dict(type="status"))
            if event == "steady":
                assert counts == [3, 1, 1, 1, 1]
            assert status["cycles"]["*"]["since"] == (
                None if event in ("thin", "expiry") else first
            )
            assert status["cycles"]["gate"]["since"] == (
                None if event in ("thin", "dip") else first
            )
            assert status["cycles"]["other"]["since"] == first
            assert status["commands"] == initial["commands"]
        finally:
            await s.close()
        restored = Owner(tmp_path / "state", c)
        try:
            replay = await restored.call(dict(type="status"))
            assert replay["cycles"] == status["cycles"] and replay["funds"] == status["funds"]
            assert replay["recovery_hold"]
        finally:
            await restored.close()

    asyncio.run(run())
