"""Classic private events at the CCXT callback boundary, with socket I/O disabled."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import aiohttp
import pytest

from grid.exchange.account_stream import AccountHint
from grid.exchange.account_sync import AccountSync
from grid.exchange.spot import AccountRead, AccountRevisionChanged, CCXTSpotTransport
from grid.live.config import money, number
from grid.live.owner import LiveError, Owner
from grid.live.paper import PaperAccount
from tests.live.test_account_stream import Wire, bootstrap
from tests.live.test_account_sync import venue_replies
from tests.live.test_private_spot import Response
from tests.live.test_spot_snapshot import BTC
from tests.live.test_supervision import settings
from tests.native.test_runtime import NOW

type Row = dict[str, Any]
_GATE = {
    "spot.orders": "orders",
    "spot.usertrades": "myTrades",
    "spot.balances": "spot.balance",
    "spot.priceorders": "triggerOrders",
}
_KC = "/spotMarket/tradeOrders"
_KC_STOP = "/spotMarket/advancedOrders"
_KC_STOP_WATCH = "orders-spot-trigger"
_BALANCE = "/account/balance"
_KC_PENDING = ("/api/v1/stop-order", "/api/v3/oco/orders")


def gate_order(**changes: Any) -> Row:
    row = dict(
        id="101",
        text="t-invented",
        account="spot",
        currency_pair="BTC_USDT",
        type="limit",
        event="put",
        side="buy",
        amount="1",
        left="1",
        price="100",
        filled_total="0",
        filled_amount="0",
        create_time_ms="1700000000000",
        update_time_ms="1700000000000",
        time_in_force="gtc",
        finish_as="open",
        user=777,
    )
    return dict(channel="spot.orders", event="update", result=[dict(row, **changes)])


def gate_trade(**changes: Any) -> Row:
    row = dict(
        id=201,
        order_id="101",
        user_id=777,
        currency_pair="BTC_USDT",
        side="buy",
        amount="0.5",
        price="100",
        role="maker",
        create_time=1700000000,
        create_time_ms="1700000000000.123",
        fee="0.05",
        fee_currency="USDT",
    )
    return dict(channel="spot.usertrades", event="update", result=[dict(row, **changes)])


def kucoin_order(**changes: Any) -> Row:
    row = dict(
        orderId="101",
        orderType="limit",
        type="open",
        status="open",
        side="buy",
        symbol="BTC-USDT",
        price="100",
        size="1",
        filledSize="0",
        originSize="1",
        remainSize="1",
        canceledSize="0",
        orderTime=1700000000000,
        ts=1700000000000000000,
    )
    return dict(
        topic=_KC,
        type="message",
        subject="orderChange",
        userId="777",
        channelType="private",
        data=dict(row, **changes),
    )


def kucoin_trade(**changes: Any) -> Row:
    row = dict(
        type="match",
        status="match",
        filledSize="0.5",
        remainSize="0.5",
        tradeId="201",
        liquidity="maker",
        matchPrice="100",
        matchSize="0.5",
    )
    return kucoin_order(**dict(row, **changes))


def kucoin_stop(**changes: Any) -> Row:
    row = dict(
        orderId="invented-stop",
        orderPrice="100",
        orderType="stop",
        side="buy",
        size="1",
        stop="loss",
        stopPrice="101",
        symbol="BTC-USDT",
        tradeType="TRADE",
        type="open",
        createdAt=1700000000000,
        ts=1700000000000000000,
    )
    return dict(
        topic=_KC_STOP,
        type="message",
        subject="stopOrder",
        userId="777",
        channelType="private",
        data=row | changes,
    )


def balance(venue: str, **changes: Any) -> Row:
    if venue == "gate":
        result = dict(
            user="777",
            currency="USDT",
            timestamp_ms="1700000000000",
            total="101",
            freeze="1",
            available="100",
        )
        return dict(channel="spot.balances", event="update", result=[dict(result, **changes)])
    data = dict(
        accountId="222",
        currency="USDT",
        total="101",
        hold="1",
        available="100",
        time="1700000000000",
        relationEvent="trade.hold",
    )
    return dict(
        topic=_BALANCE,
        type="message",
        channelType="private",
        userId="777",
        subject="account.balance",
        data=dict(data, **changes),
    )


class BoundWire(Wire):
    def bind(self, venue: str, account: str, client: Any) -> None:
        super().bind(venue, account, client)
        if venue == "gate":
            client.set_markets([dict(client.market(BTC), id="BTC_USDT")])


@asynccontextmanager
async def session(
    monkeypatch: pytest.MonkeyPatch, venue: str, *, with_reads: bool = False
) -> AsyncIterator[tuple[AccountSync, Any, BoundWire]]:
    replies = venue_replies(venue) if with_reads else []
    wire = BoundWire(monkeypatch, venue, *bootstrap(venue), *replies, *replies[:1])
    if venue == "gate":
        wire.gate_pending = []
    elif with_reads and venue == "kucoin":
        wire.kucoin_pending = {kind: kucoin_pending_page() for kind in ("stop-order", "oco/orders")}
    t = CCXTSpotTransport(venue, "invented")
    sync = AccountSync(t, {BTC: "BTC_USDT" if venue == "gate" else "BTC-USDT"}, max_age_ms=30000)
    try:
        await sync.start()
        async with asyncio.timeout(2):
            while sync.stream.running and len(wire.channels) < 4:
                await asyncio.sleep(0.001)
        assert sync.stream.running and not sync.stream.ready
        client = wire.sessions[-1]
        peer = next(v for k, v in client.clients.items() if k.startswith("wss://"))
        yield sync, peer, wire
    finally:
        await sync.close()
        await t.close()


def acks(peer: Any, venue: str) -> list[Row]:
    def ident(key: str) -> str:
        return next(str(k) for k, v in peer.subscriptions.items() if k.isdigit() and v == key)

    if venue == "gate":
        return [
            dict(
                id=int(ident(k)),
                channel=c,
                event="subscribe",
                error=None,
                result={"status": "success"},
            )
            for c, k in _GATE.items()
        ]
    return [dict(id=ident(t), type="ack") for t in (_KC, _BALANCE, _KC_STOP)]


async def wait_revision(sync: AccountSync, n: int) -> None:
    async with asyncio.timeout(1):
        while sync.stream.running and sync.stream.revision < n:
            await asyncio.sleep(0)
        assert sync.stream.running and sync.stream.revision == n
        await asyncio.sleep(0)


@pytest.mark.parametrize("venue", ["gate", "kucoin"])
def test_native_events_wake_private_rest(monkeypatch: pytest.MonkeyPatch, venue: str) -> None:
    async def run() -> None:
        async with session(monkeypatch, venue, with_reads=True) as (sync, peer, wire):
            stream = sync.stream
            if venue == "kucoin":
                assert {v["topic"] for v in wire.channels.values()} == {_KC, _BALANCE, _KC_STOP}
                assert all(v["privateChannel"] and v["response"] for v in wire.channels.values())
                peer.on_message_callback(peer, dict(type="welcome", id="private"))
                peer.on_message_callback(peer, dict(type="pong", id="1"))
                order, trade = kucoin_order(), kucoin_trade()
            else:
                assert {v["channel"] for v in wire.channels.values()} == set(_GATE)
                assert (
                    wire.channels["orders"]["payload"]
                    == wire.channels["myTrades"]["payload"]
                    == ["!all"]
                )
                order, trade = gate_order(), gate_trade()
            for msg in acks(peer, venue):
                assert not stream.ready
                peer.on_message_callback(peer, msg)
            assert stream.ready and stream.channels == [
                "balance",
                "orders",
                "trades",
                "triggerOrders",
            ]
            assert stream.revision == 0 and not stream.dirty.is_set()
            peer.on_message_callback(peer, order)
            await wait_revision(sync, 1)
            peer.on_message_callback(peer, trade)
            revision = 3 if venue == "kucoin" else 2
            await wait_revision(sync, revision)
            peer.on_message_callback(peer, balance(venue))
            await wait_revision(sync, revision + 1)
            assert stream.dirty.is_set() and sync.pending
            assert wire.sessions[-1].orders[-1]["id"] == "101"
            assert wire.sessions[-1].myTrades[-1]["id"] == "201"
            data = await sync.advance()
            assert data and not data["complete"] and data["source"] == "private_rest"
            assert (
                data["open"] == data["trades"] == []
                and data["balances"]["USDT"]["total"] == "10000"
            )
            assert not wire.replies
            assert sync.current
            peer.on_message_callback(
                peer,
                dict(order, channel="futures.orders")
                if venue == "gate"
                else dict(order, userId="888"),
            )
            assert stream.gap and not stream.ready and not sync.current
            sync.acknowledge(True)
            assert sync.pending

    asyncio.run(run())


def test_kucoin_stop_ack_and_unscoped_invalidation_require_fresh_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        async with session(monkeypatch, "kucoin", with_reads=True) as (sync, peer, wire):
            stream = sync.stream
            sdk = wire.sessions[-1]
            stop_sub = wire.channels[_KC_STOP_WATCH]
            assert len(sdk.clients) == 1
            assert stop_sub["type"] == "subscribe" and stop_sub["topic"] == _KC_STOP
            assert stop_sub["privateChannel"] is stop_sub["response"] is True
            waiter = peer.futures[_KC_STOP_WATCH]
            messages = acks(peer, "kucoin")
            for msg in messages[:-1]:
                peer.on_message_callback(peer, msg)
            assert stream.channels == ["balance", "orders", "trades"] and not stream.ready
            peer.on_message_callback(peer, kucoin_stop(symbol="UNWATCHED-USDT"))
            await wait_revision(sync, 1)
            assert not stream.ready and "triggerOrders" not in stream.channels
            assert stream.drain() == [AccountHint("kucoin", "invented", "unscoped", (), 1)]
            assert not sdk.orders and not waiter.done()

            assert str(messages[-1]["id"]) == str(stop_sub["id"])
            peer.on_message_callback(peer, dict(messages[-1], topic=_KC_STOP))
            assert stream.ready and stream.channels == [
                "balance",
                "orders",
                "trades",
                "triggerOrders",
            ]
            result = await sync.advance()
            assert result and result["kucoin_pending_clear"] is True and result["complete"] is False
            assert sync.current and not wire.replies
            assert all(wire.sent.count(path) == 1 for path in _KC_PENDING)

            peer.on_message_callback(peer, kucoin_stop(type="triggered", triggerSuccess=True))
            await wait_revision(sync, 2)
            assert stream.ready and not sync.current
            assert not sdk.orders and peer.futures[_KC_STOP_WATCH] is waiter and not waiter.done()
            sync.acknowledge(False)
            pages = venue_replies("kucoin")
            wire.replies.extend(Response(page) for page in (*pages, pages[0]))
            result = await sync.advance()
            assert result and result["kucoin_pending_clear"] is True and result["complete"] is False
            assert "read_symbols" not in result and not wire.replies and sync.current
            assert all(wire.sent.count(path) == 2 for path in _KC_PENDING)

    asyncio.run(run())


def test_kucoin_stop_ack_cannot_name_the_regular_order_topic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        async with session(monkeypatch, "kucoin") as (sync, peer, _):
            messages = acks(peer, "kucoin")
            for msg in messages[:-1]:
                peer.on_message_callback(peer, msg)
            peer.on_message_callback(peer, dict(messages[-1], topic=_KC))
            assert sync.stream.gap and not sync.stream.ready
            assert sync.stream.drain() == [AccountHint("kucoin", "invented", "gap", (), 1)]

    asyncio.run(run())


@pytest.mark.parametrize(
    "message",
    [
        dict(kucoin_stop(), userId="888"),
        dict(kucoin_stop(), channelType="public"),
        dict(kucoin_stop(), subject="orderChange"),
        dict(kucoin_stop(), data=[]),
        kucoin_stop(tradeType="MARGIN_TRADE"),
        kucoin_stop(orderType="limit"),
        kucoin_stop(orderId=""),
        kucoin_stop(symbol=""),
        kucoin_stop(type=""),
    ],
)
def test_kucoin_invalid_stop_frames_force_gap(
    monkeypatch: pytest.MonkeyPatch, message: Row
) -> None:
    async def run() -> None:
        async with session(monkeypatch, "kucoin") as (sync, peer, wire):
            for msg in acks(peer, "kucoin"):
                peer.on_message_callback(peer, msg)
            peer.on_message_callback(peer, kucoin_stop())
            await wait_revision(sync, 1)
            assert sync.stream.ready
            sync.stream.drain()
            peer.on_message_callback(peer, message)
            assert sync.stream.gap and not sync.stream.ready and not sync.current
            assert not wire.sessions[-1].orders
            assert sync.stream.drain() == [AccountHint("kucoin", "invented", "gap", (), 2)]

    asyncio.run(run())


@pytest.mark.parametrize("venue", ["gate", "kucoin"])
def test_no_unsent_request_ids_across_balance_updates(
    monkeypatch: pytest.MonkeyPatch, venue: str
) -> None:
    async def run() -> None:
        async with session(monkeypatch, venue) as (sync, peer, wire):
            for msg in acks(peer, venue):
                peer.on_message_callback(peer, msg)
            initial = dict(peer.subscriptions)
            for i in range(25):
                peer.on_message_callback(peer, balance(venue))
                await wait_revision(sync, i + 1)
                assert [hint.stream for hint in sync.stream.drain()] == ["balance"]
            assert peer.subscriptions == initial and sync.stream.ready and not wire.replies

    asyncio.run(run())


@pytest.mark.parametrize("venue", ["gate", "kucoin"])
@pytest.mark.parametrize("case", ["unknown", "alias", "reject", "error"])
def test_invalid_subscription_reply_forces_gap(
    monkeypatch: pytest.MonkeyPatch, venue: str, case: str
) -> None:
    async def run() -> None:
        async with session(monkeypatch, venue) as (sync, peer, _):
            messages = acks(peer, venue)
            bad = messages[0].copy()
            if case == "unknown":
                bad["id"] = "999"
            elif case == "alias":
                bad["id"] = "orders" if venue == "gate" else _KC
            elif case == "reject":
                bad["result"] = {"status": "failed"} if venue == "gate" else False
            else:
                bad["error"] = {"code": 4}
            peer.on_message_callback(peer, bad)
            for msg in messages:
                peer.on_message_callback(peer, msg)
            assert sync.stream.gap and not sync.stream.ready
            assert [h.stream for h in sync.stream.drain()] == ["gap"]

    asyncio.run(run())


@pytest.mark.parametrize(
    ("venue", "message"),
    [
        ("gate", gate_order(account="margin")),
        ("gate", dict(gate_order(), data={"errs": {"code": "INVALID_SIGN"}})),
        ("gate", gate_trade(order_id=None)),
        ("gate", dict(gate_trade(), channel="futures.usertrades")),
        ("gate", balance("gate", user=888)),
        ("gate", gate_order(currency_pair="OTHER_USDT")),
        ("kucoin", dict(kucoin_trade(), channelType="public")),
        ("kucoin", dict(kucoin_order(), topic="/contractMarket/tradeOrders")),
        ("kucoin", kucoin_order(tradeType="MARGIN_TRADE")),
        ("kucoin", kucoin_trade(tradeId=None)),
        ("kucoin", dict(kucoin_order(), type="pong")),
        ("kucoin", kucoin_order(type="bad")),
        ("kucoin", balance("kucoin", relationEvent="trade_hf.hold")),
        ("kucoin", balance("kucoin", relationEvent="margin.hold")),
        ("kucoin", dict(balance("kucoin"), userId="888")),
    ],
)
def test_wrong_account_or_product_invalidates_generation(
    monkeypatch: pytest.MonkeyPatch, venue: str, message: Row
) -> None:
    async def run() -> None:
        async with session(monkeypatch, venue) as (sync, peer, _):
            peer.on_message_callback(peer, gate_order() if venue == "gate" else kucoin_order())
            await wait_revision(sync, 1)
            assert "orders" in sync.stream.channels and not sync.stream.ready
            peer.on_message_callback(peer, message)
            assert sync.stream.gap and not sync.stream.ready
            assert [h.stream for h in sync.stream.drain()] == ["gap"]

    asyncio.run(run())


def kucoin_pending_page(**changes: Any) -> Row:
    page = dict(currentPage=1, pageSize=1, totalNum=0, totalPage=0, items=[])
    return dict(code="200000", data=page | changes)


def kucoin_inventory_wire(monkeypatch: pytest.MonkeyPatch, stop: Row, oco: Row) -> BoundWire:
    replies = venue_replies("kucoin")
    return BoundWire(monkeypatch, "kucoin", replies[0], stop, oco, *replies[1:], replies[0])


@pytest.mark.parametrize("scope", ["account", "symbol"])
def test_kucoin_proves_both_account_wide_inventories_without_admitting_private_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("kucoin",))
        cfg["venues"][0]["account"] = "invented"
        owner = Owner(tmp_path / "state", cfg)
        wire = kucoin_inventory_wire(
            monkeypatch, kucoin_pending_page(), kucoin_pending_page(totalPage=1)
        )
        transport = CCXTSpotTransport("kucoin", "invented")
        request = aiohttp.ClientSession._request
        probes: list[tuple[str, str, list[tuple[str, str]]]] = []

        async def record(session: Any, method: str, url: Any, **kwargs: Any) -> Any:
            if url.path in _KC_PENDING:
                probes.append((method, url.path, sorted(url.query.items())))
            return await request(session, method, url, **kwargs)

        try:
            monkeypatch.setattr(aiohttp.ClientSession, "_request", record)
            read = AccountRead(transport, {BTC: "BTC-USDT"}, native_scope=scope, revision=lambda: 6)
            assert await read.advance(1) is None
            assert await read.advance(2) is None
            assert wire.sent[1:] == list(_KC_PENDING)
            assert probes == [
                ("GET", path, [("currentPage", "1"), ("pageSize", "1")]) for path in _KC_PENDING
            ]
            assert await read.advance(3) is None
            snapshot = await read.advance(1)
            assert snapshot and snapshot["kucoin_pending_clear"] is True
            assert snapshot["source"] == "private_rest" and snapshot["complete"] is False
            assert read.requests == len(wire.sent) == 7 and not wire.replies

            journal = tmp_path / "state" / "transactions.bin"
            prior, owner_status = journal.read_bytes(), await owner.call({"type": "status"})
            plan = await owner._inspect_private("kucoin", "invented", NOW)
            observation = dict(
                snapshot, stream_epoch=1, stream_degraded=False, stream_observed_ms=NOW
            )
            read_scope = None
            if scope == "symbol":
                observation.update(since=5, read_symbols=[BTC])
                read_scope = (5, (BTC,))
            result = await owner._inspect_private(
                "kucoin", "invented", NOW, plan["inspection_sequence"], observation, read_scope
            )
            assert result["kucoin_pending_clear"] is True and result["complete"] is False
            del observation["kucoin_pending_clear"]
            with pytest.raises(LiveError, match="private account inspection refused"):
                await owner._inspect_private(
                    "kucoin", "invented", NOW, plan["inspection_sequence"], observation, read_scope
                )
            assert await owner.call({"type": "status"}) == owner_status
            assert journal.read_bytes() == prior
        finally:
            await transport.close()
            await owner.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("path", "reply"),
    [
        (
            _KC_PENDING[0],
            kucoin_pending_page(
                items=[{"id": "7", "symbol": "OTHER-USDT"}], totalNum=1, totalPage=1
            ),
        ),
        (
            _KC_PENDING[1],
            kucoin_pending_page(
                items=[{"id": "8", "symbol": "OTHER-USDT"}], totalNum=1, totalPage=1
            ),
        ),
        (_KC_PENDING[0], kucoin_pending_page(currentPage=2)),
        (_KC_PENDING[1], kucoin_pending_page(pageSize=2)),
        (_KC_PENDING[0], kucoin_pending_page(totalNum=1)),
        (_KC_PENDING[1], kucoin_pending_page(items={})),
        (_KC_PENDING[0], dict(code="200000", data={})),
    ],
)
def test_kucoin_pending_refusal_never_falls_back_to_regular_orders(
    monkeypatch: pytest.MonkeyPatch, path: str, reply: Row
) -> None:
    async def run() -> None:
        wire = kucoin_inventory_wire(
            monkeypatch,
            reply if path == _KC_PENDING[0] else kucoin_pending_page(),
            reply if path == _KC_PENDING[1] else kucoin_pending_page(),
        )
        transport = CCXTSpotTransport("kucoin", "invented")
        try:
            read = AccountRead(
                transport, {BTC: "BTC-USDT"}, native_scope="account", revision=lambda: 1
            )
            with pytest.raises(ValueError):
                await read.advance()
            last = _KC_PENDING.index(path) + 1
            assert wire.sent[1:] == list(_KC_PENDING[:last])
            assert read.requests == len(wire.sent) == 1 + last
            with pytest.raises(ValueError, match="finished"):
                await read.advance()
        finally:
            await transport.close()

    asyncio.run(run())


def test_kucoin_revision_change_during_inventory_invalidates_entire_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        revision = 1
        wire = kucoin_inventory_wire(monkeypatch, kucoin_pending_page(), kucoin_pending_page())
        transport = CCXTSpotTransport("kucoin", "invented")
        request = aiohttp.ClientSession._request

        async def update(session: Any, method: str, url: Any, **kwargs: Any) -> Any:
            nonlocal revision
            reply = await request(session, method, url, **kwargs)
            if url.path == _KC_PENDING[0]:
                revision += 1
            return reply

        try:
            monkeypatch.setattr(aiohttp.ClientSession, "_request", update)
            read = AccountRead(
                transport, {BTC: "BTC-USDT"}, native_scope="account", revision=lambda: revision
            )
            with pytest.raises(AccountRevisionChanged):
                await read.advance()
            assert read.requests == 2 and wire.sent[1:] == [_KC_PENDING[0]]
            with pytest.raises(ValueError, match="finished"):
                await read.advance()
        finally:
            await transport.close()

    asyncio.run(run())


async def image(a: PaperAccount, roster: dict[str, str]) -> list[Any]:
    """Native account-wide replies for the invented one-fill-per-BUY rehearsal."""
    assert a.venue in ("gate", "kucoin")
    gate = a.venue == "gate"
    balances = (await a.snapshot())["balances"]
    wallets = [
        dict(
            currency=code,
            available=b["free"],
            **(
                dict(locked=b["used"])
                if gate
                else dict(type="trade", balance=b["total"], holds=b["used"])
            ),
        )
        for code, b in balances.items()
    ]
    replies: list[Any] = [wallets if gate else dict(code="200000", data=wallets)]
    opened: list[Row] = []
    closed: list[Row] = []
    trades: list[Row] = []
    fees = {tr["order"]: tr["fees"][0] for tr in a.trades}
    assert len(fees) == len(a.trades)
    for row in a.orders.values():
        if row["symbol"] not in roster:
            continue
        mid = roster[row["symbol"]]
        amount, price, filled = (number(row[k]) for k in ("amount", "price", "filled"))
        assert row["side"] == "buy" and filled in (0, amount)
        active = row["status"] == "open"
        assert active or row["status"] == "closed"
        raw = dict(id=row["id"], side=row["side"], price=row["price"], type="limit")
        fee = fees.get(row["id"], {"cost": "0", "currency": "USDT"})
        raw["fee"] = fee["cost"]
        raw["fee_currency" if gate else "feeCurrency"] = fee["currency"]
        if gate:
            raw.update(
                text=row["clientOrderId"],
                account="spot",
                currency_pair=mid,
                amount=row["amount"],
                left=money(amount - filled),
                filled_amount=row["filled"],
                filled_total=money(price * filled),
                status=row["status"],
                finish_as="open" if active else "filled",
                time_in_force="gtc",
                create_time_ms=str(NOW - 2),
                update_time_ms=str(NOW - 1),
            )
        else:
            raw.update(
                clientOid=row["clientOrderId"],
                symbol=mid,
                tradeType="TRADE",
                size=row["amount"],
                dealSize=row["filled"],
                dealFunds=money(price * filled),
                active=active,
                cancelExist=False,
                timeInForce="GTC",
                createdAt=NOW - 2,
            )
        (opened if active else closed).append(raw)
    for trade in a.trades:
        if trade["symbol"] not in roster:
            continue
        mid = roster[trade["symbol"]]
        fee = trade["fees"][0]
        raw = dict(price=trade["price"], side=trade["side"], fee=fee["cost"])
        if gate:
            # Gate's SDK assumes 13-digit create_time_ms. The synthetic
            # epoch used by this workload needs the seconds form instead.
            raw.update(
                id=trade["id"],
                order_id=trade["order"],
                currency_pair=mid,
                amount=trade["amount"],
                create_time=money(number(str(trade["timestamp"])) / 1000),
                role="maker",
                fee_currency=fee["currency"],
            )
        else:
            raw.update(
                id=1000000000 + len(trades),
                tradeId=trade["id"],
                orderId=trade["order"],
                symbol=mid,
                type="limit",
                tradeType="TRADE",
                size=trade["amount"],
                funds=trade["cost"],
                createdAt=trade["timestamp"],
                liquidity="maker",
                feeCurrency=fee["currency"],
            )
        trades.append(raw)
    if gate:
        groups: dict[str, list[Row]] = {}
        for raw in opened:
            groups.setdefault(raw["currency_pair"], []).append(raw)
        for offset in range(0, max(map(len, groups.values()), default=0), 100):
            replies.append(
                [
                    dict(currency_pair=mid, total=len(orders), orders=orders[offset : offset + 100])
                    for mid, orders in groups.items()
                    if offset < len(orders)
                ]
            )
        replies.append([])
        for rows in (closed, trades):
            replies.extend(rows[offset : offset + 100] for offset in range(0, len(rows), 100))
            replies.append([])
        return replies
    for stream in (opened, closed, trades):
        size = 50 if stream is opened else 100
        groups = {mid: [] for mid in roster.values()}
        for row in stream:
            groups[row["symbol"]].append(row)
        for rows in groups.values():
            count = (len(rows) + size - 1) // size
            for page in range(max(1, count) if stream is opened else count + 1):
                items = rows[page * size : (page + 1) * size]
                data: Row = dict(items=items)
                if stream is opened:
                    data.update(
                        currentPage=page + 1, totalPage=count, totalNum=len(rows), pageSize=size
                    )
                elif items:
                    data.update(lastId=items[-1]["id"] if stream is trades else 2000000000 - page)
                replies.append(dict(code="200000", data=data))
    return replies
