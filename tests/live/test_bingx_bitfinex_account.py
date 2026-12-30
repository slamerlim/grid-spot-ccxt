"""Native spot messages through the pinned private CCXT Pro clients, offline only."""

from __future__ import annotations

import asyncio
import gzip
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import aiohttp
import pytest

from grid.exchange.account_stream import PrivateAccountStream
from grid.exchange.spot import CCXTSpotTransport
from grid.live.config import money, number
from grid.live.paper import PaperAccount
from tests.live.test_account_stream import Wire, bootstrap
from tests.live.test_private_spot import bitfinex_notification
from tests.live.test_spot_snapshot import BTC, MID
from tests.native.test_runtime import NOW

type Row = dict[str, Any]

AUTH = dict(
    event="auth",
    status="OK",
    chanId=0,
    userId=123,
    caps='{"orders":{"read":1},"wallets":{"read":1}}',
)
BFX = "tBTCUST"
TRADE = [9001, BFX, 1700000000000, 100001, "1", "100", "EXCHANGE LIMIT", "100", 1, None, None, 123]
WALLET = ["exchange", "UST", "100", "0", None, None, None]
BINGX_BALANCE: Row = dict(
    e="ACCOUNT_UPDATE",
    E=1700000000000,
    a=dict(B=[dict(a="USDT", wb="10", lk="1", cw="10")], m="ORDER"),
)


def report(**changes: Any) -> Row:
    row = dict(
        e="executionReport",
        E=1700000000000,
        T=1700000000000,
        O=1699999999999,
        s=MID,
        S="BUY",
        o="LIMIT",
        q="1",
        p="100",
        x="TRADE",
        X="PARTIALLY_FILLED",
        u=77,
        mu="88",
        i=100001,
        t=9001,
        l="0.5",
        z="0.5",
        L="99",
        n="-0.001",
        N="USDT",
        Z="49.5",
        Y="49.5",
        m=True,
    )
    return dict(code=0, dataType="spot.executionReport", data=dict(row, **changes))


class AccountWire(Wire):
    def bind(self, venue: str, account: str, client: Any) -> None:
        super().bind(venue, account, client)
        if venue == "bitfinex":
            client.set_markets([dict(client.market(BTC), id=BFX, quoteId="UST")])
        else:
            client.set_markets([dict(client.market(BTC), swap=False, linear=False)])
        if len(self.sessions) == 1:
            return

        def watch(
            url: str, name: str, message: Any = None, subscription: Any = None, metadata: Any = None
        ) -> Any:
            peer = client.client(url)
            # Keep only the first ID on shared subscriptions, just like CCXT.
            peer.subscriptions.setdefault(subscription or name, metadata or True)
            self.channels[name] = message
            return peer.future(name)

        client.watch = watch


@asynccontextmanager
async def session(
    monkeypatch: pytest.MonkeyPatch, venue: str
) -> AsyncIterator[tuple[PrivateAccountStream, Any]]:
    wire = AccountWire(monkeypatch, venue, *bootstrap(venue))
    t = CCXTSpotTransport(venue, "invented")
    stream = PrivateAccountStream(t, {BTC: BFX if venue == "bitfinex" else MID})
    try:
        await stream.start()
        async with asyncio.timeout(2):
            while not wire.channels or (venue == "bingx" and len(wire.channels) < 3):
                assert stream.running
                await asyncio.sleep(0.001)
        assert not stream.ready and not stream.channels
        sdk = wire.sessions[-1]
        peer = next(v for k, v in sdk.clients.items() if k.startswith("wss://"))
        assert not wire.replies and len(wire.frames) == int(venue == "bingx")
        yield stream, peer
    finally:
        await stream.close()
        await t.close()


async def hints(stream: PrivateAccountStream, n: int) -> set[str]:
    async with asyncio.timeout(1):
        while stream.running and stream.revision < n:
            await asyncio.sleep(0)
    assert stream.ready and not stream.gap
    updates = stream.drain()
    await asyncio.sleep(0)  # Let SDK watches subscribe to the next frame.
    for item in updates:
        assert item.symbols == (() if item.stream == "balance" else (BTC,))
    return {item.stream for item in updates}


def test_bingx_shared_execution_subscription_and_balance(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        async with session(monkeypatch, "bingx") as (stream, peer):

            def push(frame: Row) -> None:
                data = gzip.compress(json.dumps(frame).encode())
                peer.handle_message(aiohttp.WSMessage(aiohttp.WSMsgType.BINARY, data, None))

            push(dict(id=peer.subscriptions["spot:private"]["id"], code=0, msg="SUCCESS"))
            assert stream.channels == ["orders", "trades"] and not stream.ready
            push(
                dict(
                    id=peer.subscriptions["spot:balance"]["id"],
                    code=0,
                    msg="",
                    dataType="",
                    data=None,
                )
            )
            assert stream.ready and not stream.dirty.is_set()
            push(report(x="NEW", X="PENDING", t=0, l="0", z="0"))
            assert await hints(stream, 1) == {"orders"}
            push(report())
            assert await hints(stream, 3) == {"orders", "trades"}
            push(BINGX_BALANCE)
            assert await hints(stream, 4) == {"balance"}
            push(report(u=78))
            assert stream.gap and not stream.ready

    asyncio.run(run())


@pytest.mark.parametrize("reported", [77, 222, None])
def test_bingx_first_execution_respects_bound_uid(
    monkeypatch: pytest.MonkeyPatch, reported: int | None
) -> None:
    async def run() -> None:
        bind = AccountWire.bind

        def invent_binding(wire: AccountWire, venue: str, account: str, client: Any) -> None:
            bind(wire, venue, account, client)
            client.uid = "77"

        monkeypatch.setattr(AccountWire, "bind", invent_binding)
        async with session(monkeypatch, "bingx") as (stream, peer):
            for key in ("spot:private", "spot:balance"):
                peer.on_message_callback(peer, dict(id=peer.subscriptions[key]["id"], code=0))
            assert stream.ready and not stream.gap
            packet = report(u=reported, mu="77" if reported == 222 else "88")
            if reported is None:
                del packet["data"]["u"]
            peer.on_message_callback(peer, packet)
            if reported == 222:
                assert stream.gap and not stream.ready
                assert [notice.stream for notice in stream.drain()] == ["gap"]
            else:
                assert await hints(stream, 2) == {"orders", "trades"}

    asyncio.run(run())


def test_bitfinex_auth_then_order_execution_fee_and_wallet(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        async with session(monkeypatch, "bitfinex") as (stream, peer):

            def push(frame: Any) -> None:
                peer.on_message_callback(peer, frame)

            push(dict(event="info", version=2, platform=dict(status=1)))
            assert not stream.ready
            push(AUTH)
            assert stream.ready and not stream.dirty.is_set()
            async with asyncio.timeout(1):
                while not {"balance:exchange", "orders", "myTrade"} <= peer.futures.keys():
                    await asyncio.sleep(0)
            push([0, "hb"])
            push([0, "miu", ["base", []]])
            order = bitfinex_notification("buy")[4][0]
            order[3] = BFX
            push([0, "os", [order]])
            assert await hints(stream, 1) == {"orders"}
            push([0, "te", TRADE])
            assert await hints(stream, 2) == {"trades"}
            push([0, "tu", TRADE[:9] + ["-0.1", "UST", 123]])
            assert await hints(stream, 3) == {"trades"}
            push([0, "wu", WALLET])
            assert await hints(stream, 4) == {"balance"}
            push(dict(event="info", code=20060))
            assert stream.gap and not stream.ready

    asyncio.run(run())


@pytest.mark.parametrize("bound", [None, "123", "456"])
def test_bitfinex_first_auth_uid_must_match_bound_principal(
    monkeypatch: pytest.MonkeyPatch, bound: str | None
) -> None:
    async def run() -> None:
        bind = AccountWire.bind

        def invent_binding(wire: AccountWire, venue: str, account: str, client: Any) -> None:
            bind(wire, venue, account, client)
            client.uid = bound

        monkeypatch.setattr(AccountWire, "bind", invent_binding)
        async with session(monkeypatch, "bitfinex") as (stream, peer):
            assert not stream.ready
            peer.on_message_callback(peer, AUTH)
            if bound == "456":
                assert stream.gap and not stream.ready
                assert [notice.stream for notice in stream.drain()] == ["gap"]
            else:
                assert stream.ready and not stream.gap
                peer.on_message_callback(peer, dict(AUTH, userId=456))
                assert stream.gap and not stream.ready

    asyncio.run(run())


def test_bitfinex_early_and_coalesced_frames_require_full_reconciliation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        async with session(monkeypatch, "bitfinex") as (stream, peer):
            peer.on_message_callback(peer, AUTH)
            # Snapshots can arrive before the first watch has resumed after auth.
            assert "balance:exchange" not in peer.futures
            peer.on_message_callback(peer, [0, "ws", [WALLET]])
            assert [h.stream for h in stream.drain()] == ["unscoped"]
            async with asyncio.timeout(1):
                while "myTrade" not in peer.futures:
                    await asyncio.sleep(0)
            # Both trade events can arrive before CCXT rearms the future.
            peer.on_message_callback(peer, [0, "te", TRADE])
            peer.on_message_callback(peer, [0, "tu", TRADE[:9] + ["-0.1", "UST", 123]])
            assert [h.stream for h in stream.drain()] == ["unscoped"]
            assert await hints(stream, 3) == {"trades"}

    asyncio.run(run())


@pytest.mark.parametrize("topic", ["os", "ws"])
def test_bitfinex_empty_account_snapshot_invalidates_prior_rows(
    monkeypatch: pytest.MonkeyPatch, topic: str
) -> None:
    async def run() -> None:
        async with session(monkeypatch, "bitfinex") as (stream, peer):
            peer.on_message_callback(peer, AUTH)
            async with asyncio.timeout(1):
                while not {"balance:exchange", "orders"} <= peer.futures.keys():
                    await asyncio.sleep(0)
            order = bitfinex_notification("buy")[4][0]
            order[3] = BFX
            row = order if topic == "os" else WALLET
            peer.on_message_callback(peer, [0, topic, [row]])
            assert await hints(stream, 1) == {"orders" if topic == "os" else "balance"}
            for control in ("ps", "fos", "fcs", "fls"):
                peer.on_message_callback(peer, [0, control, []])
            assert not stream.dirty.is_set()
            peer.on_message_callback(peer, [0, topic, []])
            assert stream.ready and stream.dirty.is_set() and stream.revision == 2
            assert [(h.stream, h.symbols) for h in stream.drain()] == [("unscoped", ())]
            peer.on_message_callback(peer, [0, topic, [row]])
            assert await hints(stream, 3) == {"orders" if topic == "os" else "balance"}

    asyncio.run(run())


@pytest.mark.parametrize(
    "frame",
    [
        dict(code=0, id="unrelated", msg="SUCCESS"),
        dict(e="listenKeyExpired"),
        dict(code=999999, id="unknown", msg="untrusted text"),
        report(ps="BOTH"),
        dict(report(), ping=1000),
        report(i=0),
        report(s="NO-USDT"),
        report(t=None),
        report(o="MARKET"),
        dict(BINGX_BALANCE, a=dict(B=BINGX_BALANCE["a"]["B"], P=[])),
        dict(e="ACCOUNT_UPDATE", a=dict(B=[])),
    ],
)
def test_bingx_malformed_or_unbound_notification(
    monkeypatch: pytest.MonkeyPatch, frame: Row
) -> None:
    async def run() -> None:
        async with session(monkeypatch, "bingx") as (stream, peer):
            peer.on_message_callback(peer, frame)
            assert stream.gap and not stream.ready and not stream.channels
            assert [h.stream for h in stream.drain()] == ["gap"]

    asyncio.run(run())


@pytest.mark.parametrize(
    "frame",
    [
        dict(AUTH, status="FAIL"),
        dict(AUTH, chanId=1),
        dict(AUTH, caps=dict(orders=dict(read=1), wallets=dict(read=1), withdraw=dict(write=1))),
        dict(AUTH, caps=dict(orders=dict(read=1), wallets=dict(read=0))),
        dict(event="info", version=2, platform=dict(status=0)),
        dict(event="error", code=10001),
        [0, "te", TRADE],
    ],
)
def test_bitfinex_pre_auth_failure(monkeypatch: pytest.MonkeyPatch, frame: Any) -> None:
    async def run() -> None:
        async with session(monkeypatch, "bitfinex") as (stream, peer):
            peer.on_message_callback(peer, frame)
            assert stream.gap and not stream.ready

    asyncio.run(run())


@pytest.mark.parametrize(
    "frame",
    [
        dict(AUTH, userId=456),
        [1, "tu", TRADE],
        [0, "te", TRADE[:6] + ["LIMIT"] + TRADE[7:]],
        [0, "wu", ["margin", *WALLET[1:]]],
        [0, "tu", []],
        [0, "os", [[1, None, 123, BFX, 1, 2, 1, 1, "LIMIT"]]],
        dict(event="info", code=20051),
    ],
)
def test_bitfinex_cross_product_or_ambiguous_push(
    monkeypatch: pytest.MonkeyPatch, frame: Any
) -> None:
    async def run() -> None:
        async with session(monkeypatch, "bitfinex") as (stream, peer):
            peer.on_message_callback(peer, AUTH)
            assert stream.ready
            peer.on_message_callback(peer, frame)
            assert stream.gap and not stream.channels

    asyncio.run(run())


@pytest.mark.parametrize("topic", ["os", "ou"])
def test_bitfinex_automatic_expiry_invalidates_private_stream(
    monkeypatch: pytest.MonkeyPatch, topic: str
) -> None:
    async def run() -> None:
        async with session(monkeypatch, "bitfinex") as (stream, peer):
            peer.on_message_callback(peer, AUTH)
            assert stream.ready
            order = bitfinex_notification("buy")[4][0]
            order[3], order[10] = BFX, order[5] + 60_000
            peer.on_message_callback(peer, [0, topic, [order] if topic == "os" else order])
            assert stream.gap and not stream.ready
            assert [notice.stream for notice in stream.drain()] == ["gap"]

    asyncio.run(run())


async def image(a: PaperAccount, roster: dict[str, str]) -> list[Any]:
    """One invented account-wide spot read for fully resting or filled BUYs."""
    balances = (await a.snapshot())["balances"]
    assert a.venue in ("bingx", "bitfinex")
    bfx = a.venue == "bitfinex"

    def currency(code: str) -> str:
        return "UST" if bfx and code == "USDT" else code

    if bfx:
        result: list[Any] = [
            [["exchange", currency(c), b["total"], "0", b["free"]] for c, b in balances.items()]
        ]
    else:
        result = [
            dict(
                code=0,
                msg="",
                data=dict(
                    balances=[
                        dict(asset=c, free=b["free"], locked=b["used"]) for c, b in balances.items()
                    ]
                ),
            )
        ]
    opened: list[Any] = []
    closed: list[Any] = []
    trades: list[Any] = []
    bitfinex_orders: dict[int, list[Any]] = {}
    for row in a.orders.values():
        if row["symbol"] not in roster:
            continue
        assert row["side"] == "buy" and row["status"] in ("open", "closed")
        active = row["status"] == "open"
        order_id = int(row["id"])
        mid = roster[row["symbol"]]
        price = row["price"]
        amount = row["amount"]
        filled = row["filled"]
        cid = row["clientOrderId"]
        if bfx:
            item: Any = [
                order_id,
                None,
                int(cid),
                mid,
                NOW - 2,
                NOW - 1,
                amount if active else "0",
                amount,
                "EXCHANGE LIMIT",
                None,
                None,
                None,
                0,
                "ACTIVE" if active else "EXECUTED",
                None,
                None,
                price,
                "0" if active else price,
                "0",
                "0",
                None,
                None,
                None,
                0,
                0,
                None,
                None,
                None,
                "API>BFX",
                None,
                None,
                {},
            ]
            bitfinex_orders[order_id] = item
        else:
            item = dict(
                symbol=mid,
                orderId=order_id,
                clientOrderId=cid,
                price=price,
                origQty=amount,
                executedQty=filled,
                cummulativeQuoteQty=money(number(filled) * number(price)),
                status="PENDING" if active else "FILLED",
                type="LIMIT",
                side="BUY",
                time=NOW - 2,
                updateTime=NOW - 1,
            )
        (opened if active else closed).append(item)
    for tr in a.trades:
        if tr["symbol"] not in roster:
            continue
        mid = roster[tr["symbol"]]
        fee = tr["fees"][0]
        cost = money(-number(fee["cost"]))
        if bfx:
            order = bitfinex_orders[int(tr["order"])]
            # The seven-venue replay staggers the fills across milliseconds.
            order[4] = min(order[4], tr["timestamp"])
            order[5] = max(order[5], tr["timestamp"])
            trades.append(
                [
                    int(tr["id"]),
                    mid,
                    tr["timestamp"],
                    int(tr["order"]),
                    tr["amount"],
                    tr["price"],
                    "EXCHANGE LIMIT",
                    order[16],
                    1,
                    cost,
                    currency(fee["currency"]),
                    order[2],
                ]
            )
        else:
            trades.append(
                dict(
                    symbol=mid,
                    id=int(tr["id"]),
                    orderId=int(tr["order"]),
                    price=tr["price"],
                    qty=tr["amount"],
                    quoteQty=tr["cost"],
                    commission=cost,
                    commissionAsset=fee["currency"],
                    time=tr["timestamp"],
                    isBuyer=True,
                    isMaker=True,
                )
            )

    def page(rows: list[Any], kind: str) -> Any:
        return rows if bfx else dict(code=0, msg="", data={kind: rows})

    result.append(page(opened, "orders"))
    for rows, kind in ((closed, "orders"), (trades, "fills")):
        if not bfx and kind == "fills":
            result.append(page(rows, kind))
        else:
            result.extend(page(rows[i : i + 100], kind) for i in range(0, len(rows), 100))
            result.append(page([], kind))
    return result
