"""Native private messages through the pinned OKX and HTX SDK callbacks offline."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from grid.exchange import spot
from grid.exchange.account_stream import AccountHint, PrivateAccountStream
from grid.exchange.account_sync import AccountSync
from grid.exchange.order_audit import OKX_PENDING_TYPES
from grid.exchange.spot import CCXTSpotTransport
from grid.live.config import money, number
from grid.live.paper import PaperAccount
from grid.live.store import restore
from tests.live.test_account_stream import Wire, subscribed
from tests.live.test_live_connections import fill, ok
from tests.live.test_private_spot import placement_replies
from tests.live.test_spot_snapshot import BTC, MID, order
from tests.live.test_supervision import facts, service, settings
from tests.native.test_runtime import NOW

type Row = dict[str, Any]
BUSINESS = "wss://ws.okx.com:443/ws/v5/business"
ALGOS = ("orders-algo", "algo-advance")


def confirm_business(sdk: Any) -> None:
    peer = sdk.clients[BUSINESS]
    for channel in ALGOS:
        arg = dict(channel=channel, instType="SPOT")
        peer.on_message_callback(peer, dict(event="subscribe", arg=arg, connId="connB"))


class NativeWire(Wire):
    def bind(self, venue: str, account: str, client: Any) -> None:
        super().bind(venue, account, client)
        if venue == "htx":
            client.set_markets([dict(client.market(BTC), id="btcusdt", lowercaseId="btcusdt")])


def confirmations(venue: str) -> list[Row]:
    if venue == "htx":
        return [
            dict(action="sub", ch=c, code=200, data={})
            for c in ("orders#*", "trade.clearing#*#0", "accounts.update#2")
        ]
    return [
        dict(event="subscribe", arg=a, connId="connA")
        for a in (dict(channel="orders", instType="SPOT"), dict(channel="account"))
    ]


def pushes(venue: str) -> list[Row]:
    if venue == "htx":
        data = dict(
            symbol="btcusdt",
            orderId=100001,
            clientOrderId="g1",
            orderPrice="100",
            orderSize="1",
            orderCreateTime=1700000000000,
            accountId=87654,
        )
        execution = dict(
            eventType="trade",
            orderStatus="filled",
            tradeId=401,
            tradePrice="100",
            tradeVolume="1",
            tradeTime=1700000000001,
            aggressor=True,
        )
        return [
            dict(
                action="push",
                ch="orders#btcusdt",
                data=dict(
                    data,
                    type="buy-limit",
                    orderSource="spot-api",
                    orderStatus="submitted",
                    eventType="creation",
                ),
            ),
            dict(
                ch="trade.clearing#btcusdt#0",
                data=dict(
                    data,
                    **execution,
                    orderSide="buy",
                    orderType="buy-limit",
                    source="spot-api",
                    transactFee="0.2",
                    feeCurrency="usdt",
                ),
            ),
            dict(
                action="push",
                ch="accounts.update#2",
                data=dict(
                    changeTime=1700000000002,
                    accountId=87654,
                    accountType="trade",
                    currency="usdt",
                    available="111.7",
                    balance="150",
                ),
            ),
        ]
    return [
        dict(
            arg=dict(channel="orders", instType="SPOT", instId=MID, uid="12345"),
            data=[
                dict(
                    order(100001),
                    tradeId="401",
                    avgPx="100",
                    accFillSz="1",
                    fillSz="1",
                    fillPx="100",
                    fillTime="10799999",
                    fillFee="-0.2",
                    fillFeeCcy="USDT",
                    execType="T",
                    state="filled",
                )
            ],
        ),
        dict(
            arg=dict(channel="account", uid="12345"),
            data=[
                dict(
                    uTime="10800000",
                    details=[dict(ccy="USDT", eq="150", availBal="111.7", frozenBal="38.3")],
                )
            ],
        ),
    ]


@asynccontextmanager
async def connection(
    monkeypatch: pytest.MonkeyPatch, venue: str, *, confirm_algos: bool = True
) -> AsyncIterator[tuple[PrivateAccountStream, Any, Any]]:
    wire = NativeWire(monkeypatch, venue)
    t = CCXTSpotTransport(venue, "invented")
    stream = PrivateAccountStream(t, {BTC: "btcusdt" if venue == "htx" else MID})
    try:
        sdk, peer = await subscribed(wire, stream)
        if venue == "okx":
            assert wire.channels["spot:algos"] == dict(
                op="subscribe", args=[dict(channel=c, instType="SPOT") for c in ALGOS]
            )
            assert wire.channels["account"] == dict(
                op="subscribe", args=[dict(channel="account", extraParams='{"updateInterval":"0"}')]
            )
            assert (
                wire.channels["orders"]
                == wire.channels["orders::myTrades"]
                == dict(op="subscribe", args=[dict(channel="orders", instType="SPOT")])
            )
        else:
            assert wire.channels == {
                entry["ch"]: dict(action="sub", ch=entry["ch"]) for entry in confirmations(venue)
            }
        assert not stream.ready and stream.channels == []
        if venue == "okx" and confirm_algos:
            confirm_business(sdk)
        yield stream, sdk, peer
        assert not wire.sent
    finally:
        await stream.close()
        await t.close()


@pytest.mark.parametrize("venue", ["okx", "htx"])
@pytest.mark.parametrize("ack", [True, False])
def test_native_frames_reach_three_spot_consumers(
    monkeypatch: pytest.MonkeyPatch, venue: str, ack: bool
) -> None:
    async def run() -> None:
        async with connection(monkeypatch, venue) as (stream, sdk, peer):
            if venue == "okx":
                assert {"orders", "account"}.issubset(peer.subscriptions)
                assert "orders::myTrades" not in peer.subscriptions
            if ack:
                if venue == "okx":
                    peer.on_message_callback(peer, dict(event="login", code="0", connId="connA"))
                    peer.on_message_callback(
                        peer, dict(event="channel-conn-count", channel="orders", connId="connA")
                    )
                else:
                    pong = AsyncMock()
                    monkeypatch.setattr(peer, "send", pong)
                    peer.on_message_callback(peer, dict(action="ping", data={"ts": 1700000000000}))
                    await asyncio.sleep(0)
                    pong.assert_awaited_once_with(dict(action="pong", data={"ts": 1700000000000}))
                assert stream.running and not stream.ready and not stream.delivering
                for frame in confirmations(venue):
                    assert not stream.ready
                    peer.on_message_callback(peer, frame)
                assert stream.ready and stream.revision == 0
            for frame in pushes(venue):
                peer.on_message_callback(peer, frame)
            async with asyncio.timeout(1):
                while stream.running and stream.revision < 3:
                    await asyncio.sleep(0)
            required = ["balance", "orders", "trades"]
            if venue == "okx":
                required.extend(ALGOS)
            assert stream.ready and stream.channels == sorted(required)
            assert not stream.gap and stream.revision == 3
            assert {(h.stream, h.symbols) for h in stream.drain()} == {
                ("orders", (BTC,)),
                ("trades", (BTC,)),
                ("balance", ()),
            }
            assert sdk.myTrades[0]["id"] == "401"
            assert sdk.orders[0]["id"] == sdk.myTrades[0]["order"] == "100001"

    asyncio.run(run())


@pytest.mark.parametrize(
    "venue,control",
    [
        ("okx", dict(op="unknown")),
        ("okx", dict(event="login", code="0")),
        ("okx", dict(event="channel-conn-count", channel="orders")),
        ("okx", dict(event="subscribe")),
        ("htx", dict(action="ping")),
        ("htx", dict(action="sub", code=200)),
    ],
)
def test_control_cannot_hide_a_private_push(
    monkeypatch: pytest.MonkeyPatch, venue: str, control: Row
) -> None:
    async def run() -> None:
        async with connection(monkeypatch, venue) as (stream, _, peer):
            for ack in confirmations(venue):
                peer.on_message_callback(peer, ack)
            assert stream.ready
            peer.on_message_callback(peer, dict(pushes(venue)[0], **control))
            assert stream.gap and not stream.ready and not stream.delivering
            assert stream.drain() == [AccountHint(venue, "invented", "gap", (), 1)]

    asyncio.run(run())


def test_htx_stock_parser_control(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reproduce the two stock routing problems before asserting compatibility."""

    async def run() -> None:
        async with connection(monkeypatch, "htx") as (stream, sdk, peer):
            routed: dict[str, Any] = {}
            stub = SimpleNamespace(resolve=lambda result, key: routed.update({key: result}))
            frames = pushes("htx")
            for frame in frames:
                type(sdk).handle_message(sdk, stub, frame)
            assert "orders#btcusdt" in routed and "orders#*" not in routed
            assert "trade.clearing#btcusdt#0" in routed and "trade.clearing#*#0" not in routed
            assert not routed["accounts.update#2"]["total"]
            assert {"orders#*", "trade.clearing#*#0", "accounts.update#2"}.issubset(
                peer.subscriptions
            )
            assert not stream.ready

    asyncio.run(run())


@pytest.mark.parametrize("venue", ["okx", "htx"])
@pytest.mark.parametrize("damage", ["ack", "owner", "product", "truncated", "routing", "late"])
def test_wrong_account_and_cross_product_reject_the_generation(
    monkeypatch: pytest.MonkeyPatch, venue: str, damage: str
) -> None:
    async def run() -> None:
        async with connection(monkeypatch, venue) as (stream, _, peer):
            frames = confirmations(venue)
            if damage == "ack":
                frames[-1].update(code="60012" if venue == "okx" else 500)
            elif damage == "late":
                if venue == "okx":
                    frames.append(
                        dict(event="channel-conn-count-error", channel="orders", connId="connA")
                    )
                else:
                    frames.append(dict(frames[-1], code=500))
            elif damage == "owner":
                if venue == "okx":
                    frames[0]["arg"]["uid"] = "111"
                    frames[1]["arg"]["uid"] = "222"
                else:
                    frames.append(pushes(venue)[1])
                    frames[-1]["data"]["accountId"] = 777
            elif damage == "product":
                frames.append(pushes(venue)[0])
                if venue == "okx":
                    frames[-1]["data"][0]["tdMode"] = "cross"
                else:
                    frames[-1]["data"]["orderSource"] = "margin-api"
            elif damage == "truncated":
                frames.append(dict(pushes(venue)[-1], data={}))
            elif venue == "okx":
                frames.append(pushes(venue)[0])
                frames[-1]["arg"]["instId"] = "ETH-USDT"
            else:
                frames.append(dict(pushes(venue)[1], ch="trade.clearing#ethusdt#0"))
            for frame in frames + confirmations(venue):
                peer.on_message_callback(peer, frame)
            assert stream.gap and not stream.ready and not stream.channels
            assert stream.drain() == [AccountHint(venue, "invented", "gap", (), 1)]

    asyncio.run(run())


@pytest.mark.parametrize("business", [False, True])
@pytest.mark.parametrize("at_ack", [False, True])
@pytest.mark.parametrize("matching", [False, True])
def test_okx_first_uid_must_match_bound_principal(
    monkeypatch: pytest.MonkeyPatch, business: bool, at_ack: bool, matching: bool
) -> None:
    async def run() -> None:
        expected = "12345"
        reported = expected if matching else "67890"
        bind = NativeWire.bind

        def invent_binding(wire: NativeWire, venue: str, account: str, client: Any) -> None:
            bind(wire, venue, account, client)
            client.uid = expected

        monkeypatch.setattr(NativeWire, "bind", invent_binding)
        async with connection(monkeypatch, "okx", confirm_algos=False) as (stream, sdk, peer):
            algo_peer = sdk.clients[BUSINESS]
            assert sdk.uid == expected
            for frame in confirmations("okx"):
                if at_ack and not business and frame["arg"]["channel"] == "orders":
                    frame["arg"]["uid"] = reported
                peer.on_message_callback(peer, frame)
            for channel in ALGOS:
                arg = dict(channel=channel, instType="SPOT")
                if at_ack and business and channel == ALGOS[0]:
                    arg["uid"] = reported
                algo_peer.on_message_callback(
                    algo_peer, dict(event="subscribe", arg=arg, connId="connB")
                )
            if not at_ack:
                assert stream.ready
                if business:
                    algo_peer.on_message_callback(
                        algo_peer,
                        dict(
                            arg=dict(channel=ALGOS[0], instType="SPOT", uid=reported),
                            data=[dict(instId=MID, instType="SPOT", algoId="101")],
                        ),
                    )
                else:
                    push = pushes("okx")[0]
                    push["arg"]["uid"] = reported
                    peer.on_message_callback(peer, push)
            if matching:
                assert stream.ready and not stream.gap
                if not at_ack:
                    async with asyncio.timeout(1):
                        while stream.running and stream.revision == 0:
                            await asyncio.sleep(0)
                    assert stream.drain()
            else:
                assert stream.gap and not stream.ready and not stream.delivering
                assert stream.drain() == [AccountHint("okx", "invented", "gap", (), 1)]

    asyncio.run(run())


def test_okx_reconnect_rejects_a_different_verified_principal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        wire = NativeWire(monkeypatch, "okx")

        def bind(venue: str, account: str, client: Any) -> None:
            wire.bind(venue, account, client)
            client.uid = "12345" if len(wire.sessions) <= 2 else "67890"

        monkeypatch.setattr(spot, "_bind_account", bind)
        transport = CCXTSpotTransport("okx", "invented")
        sync = AccountSync(transport, {BTC: MID}, max_age_ms=1000)
        try:
            first = sync.stream
            await sync.start()
            async with asyncio.timeout(3):
                while sync.stream.running and len(wire.channels) < 4:
                    await asyncio.sleep(0.001)
            sdk = wire.sessions[-1]
            peer = sdk.clients["wss://ws.okx.com:443/ws/v5/private"]
            for frame in confirmations("okx"):
                frame["arg"]["uid"] = "12345"
                peer.on_message_callback(peer, frame)
            confirm_business(sdk)
            assert sync.status()["subscribed"] and not sync.degraded
            wire.channels.clear()
            with pytest.raises(PermissionError, match="setup refused"):
                await sync.reconnect()
            assert not first.running and first is not sync.stream
            assert sync.status()["epoch"] == 2 and not sync.status()["subscribed"]
            assert sync.degraded and not wire.channels and not wire.sent
            assert sync.stream.drain() == [AccountHint("okx", "invented", "gap", (), 1)]
        finally:
            await sync.close()
            await transport.close()

    asyncio.run(run())


def test_okx_private_order_with_an_attached_exit_breaks_continuity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        async with connection(monkeypatch, "okx") as (stream, _, peer):
            for frame in confirmations("okx"):
                peer.on_message_callback(peer, frame)
            assert stream.ready
            update = pushes("okx")[0]
            update["data"][0]["attachAlgoOrds"] = [dict(tpTriggerPx="108", tpOrdPx="108")]
            peer.on_message_callback(peer, update)
            assert stream.gap and not stream.ready and not stream.channels
            assert stream.drain() == [AccountHint("okx", "invented", "gap", (), 1)]

    asyncio.run(run())


def test_okx_business_requires_both_spot_acks_and_independent_handshakes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from yarl import URL

    from grid.exchange.models import ReadError

    async def run() -> None:
        async with connection(monkeypatch, "okx", confirm_algos=False) as (stream, sdk, peer):
            business = sdk.clients[BUSINESS]
            assert business is not peer
            http = sdk.session
            trace = http.trace_configs[0]
            for socket in (peer, business):
                assert "authenticated" in socket.subscriptions
                request = SimpleNamespace(method="GET", url=URL(socket.url))
                await trace.on_request_start.send(http, None, request)
            for ack in confirmations("okx"):
                peer.on_message_callback(peer, ack)
            for channel in ALGOS:
                arg = dict(channel=channel, instType="SPOT")
                if channel == "algo-advance":
                    business.on_message_callback(business, dict(arg=arg, data=[]))
                assert not stream.ready and not stream.revision
                business.on_message_callback(
                    business, dict(event="subscribe", arg=arg, connId="connB")
                )
            assert stream.ready and not stream.dirty.is_set()
            with pytest.raises(ReadError):
                await trace.on_request_start.send(http, None, request)
            assert stream.gap and not stream.ready

    asyncio.run(run())


@pytest.mark.parametrize("channel", ALGOS)
def test_okx_business_update_requires_full_account_reread(
    monkeypatch: pytest.MonkeyPatch, channel: str
) -> None:
    from tests.live.test_account_sync import empty
    from tests.live.test_private_recovery import _native_account, _queue_native_pages

    async def run() -> None:
        async with _native_account(monkeypatch, "okx", False, replies=empty()) as (
            sync,
            _,
            wire,
            _,
        ):
            monkeypatch.setattr(sync.transport._client, "throttle", AsyncMock())
            first = await sync.advance(16)
            assert first and not first["complete"]
            sync.acknowledge(True)
            assert not sync.pending
            business = wire.sessions[-1].clients[BUSINESS]
            arg = dict(channel=channel, instType="SPOT", uid="12345", instId=MID)
            row = dict(algoId="12345", instType="SPOT", instId=MID, tdMode="cash", state="live")
            business.on_message_callback(business, dict(arg=arg, data=[row]))
            assert sync.pending and not sync.current and sync.stream.changed.is_set()
            assert sync.stream.ready and sync.stream.revision == 1
            _queue_native_pages(wire, "okx", empty())
            fresh = await sync.advance(16)
            assert fresh and "since" not in fresh and "read_symbols" not in fresh
            assert not fresh["complete"] and not fresh["trades"] and not wire.replies

    asyncio.run(run())


@pytest.mark.parametrize(
    "damage", ["peer", "callback", "connection", "scope", "identity", "closed", "stale"]
)
def test_okx_business_failure_revokes_the_whole_generation(
    monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    from grid.exchange import account_stream

    async def run() -> None:
        monkeypatch.setattr(account_stream, "_HEALTH_POLL_SECONDS", 0.005)
        async with connection(monkeypatch, "okx") as (stream, sdk, private):
            business = sdk.clients[BUSINESS]
            for ack in confirmations("okx"):
                ack["arg"]["uid"] = "12345"
                private.on_message_callback(private, ack)
            assert stream.ready
            arg = dict(channel="orders-algo", instType="SPOT")
            frame = dict(event="subscribe", arg=arg, connId="connB")
            if damage == "closed":
                sdk.on_close(business, None)
            elif damage == "stale":
                now = private.last_message_at = sdk.milliseconds()
                business.last_message_at = now - 30000
                monkeypatch.setattr(sdk, "milliseconds", lambda: now)
                monkeypatch.setattr(account_stream, "_MAX_SILENCE_MS", 30)
                await asyncio.wait_for(stream.dirty.wait(), 1)
            elif damage == "peer":
                # Even with the correct connection ID, this is the wrong socket.
                private.on_message_callback(private, dict(frame, connId="connA"))
            elif damage == "callback":
                private.on_message_callback(business, frame)
            else:
                if damage == "connection":
                    frame["connId"] = "connC"
                if damage == "scope":
                    arg["instId"] = MID
                if damage == "identity":
                    arg["uid"] = "other"
                business.on_message_callback(business, frame)
            assert stream.gap and not stream.ready
            assert stream.drain() == [AccountHint("okx", "invented", "gap", (), 1)]
            await stream.close()
            assert sdk.session is None and not stream._tasks

    asyncio.run(run())


async def image(a: PaperAccount, roster: dict[str, str]) -> list[Any]:
    """Native account balance, paged working orders, closed orders and executions."""
    assert a.venue in ("okx", "htx")
    htx = a.venue == "htx"
    # Rendering the invented venue's response must not consume its delivery cursor.
    balances = a.balances()
    replies: list[Any] = []
    if htx:
        wallet = [
            dict(currency=code.lower(), type=kind, balance=b[field])
            for code, b in balances.items()
            for kind, field in (("trade", "free"), ("frozen", "used"))
        ]
        replies.append(dict(status="ok", data=dict(id=101, type="spot", list=wallet)))
    else:
        replies.append(
            ok(
                [
                    dict(
                        details=[
                            dict(ccy=code, eq=b["total"], availBal=b["free"], frozenBal=b["used"])
                            for code, b in balances.items()
                        ]
                    )
                ]
            )
        )
    opened: list[Row] = []
    closed: list[Row] = []
    trades: dict[str, list[Row]] = {s: [] for s in roster} if htx else {"": []}
    ids = {}
    template = placement_replies("htx", account="101")[1]["data"] if htx else {}
    for row in sorted(a.orders.values(), key=lambda item: int(item["id"]), reverse=True):
        symbol = row["symbol"]
        if symbol not in roster:
            continue
        mid = roster[symbol]
        active = row["status"] == "open"
        ids[row["id"]] = row["clientOrderId"]
        if htx:
            assert row["side"] == "buy" and (active or row["status"] == "closed")
            assert number(row["filled"]) == (0 if active else number(row["amount"]))
            raw = dict(
                template,
                id=int(row["id"]),
                symbol=mid,
                price=row["price"],
                amount=row["amount"],
                state="submitted" if active else "filled",
                **{
                    "client-order-id": row["clientOrderId"],
                    "field-amount": row["filled"],
                    "field-cash-amount": money(number(row["price"]) * number(row["filled"])),
                    "created-at": NOW - 2,
                },
            )
        else:
            raw = dict(
                order(int(row["id"])),
                instId=mid,
                clOrdId=row["clientOrderId"],
                side=row["side"],
                px=row["price"],
                sz=row["amount"],
                accFillSz=row["filled"],
                uTime=str(NOW),
            )
            if number(row["filled"]):
                raw.update(state="partially_filled" if active else "filled", avgPx=row["price"])
            if row["status"] == "canceled":
                raw["state"] = "canceled"
        (opened if active else closed).append(raw)
    for tr in sorted(a.trades, key=lambda item: int(item["id"]), reverse=True):
        symbol = tr["symbol"]
        if symbol not in roster:
            continue
        (fee,) = tr["fees"]
        assert fee["currency"] == "USDT"
        mid = roster[symbol]
        if htx:
            raw = dict(
                id=int(tr["id"]),
                symbol=mid,
                type="buy-limit",
                price=tr["price"],
                role="maker",
                source="spot-api",
                **{
                    "account-id": 101,
                    "trade-id": int(tr["id"]),
                    "order-id": int(tr["order"]),
                    "filled-amount": tr["amount"],
                    "filled-fees": fee["cost"],
                    "fee-currency": "usdt",
                    "created-at": tr["timestamp"],
                },
            )
        else:
            raw = dict(
                fill(int(tr["id"])),
                instId=mid,
                ordId=tr["order"],
                clOrdId=ids[tr["order"]],
                side=tr["side"],
                ts=str(tr["timestamp"]),
                fillTime=str(tr["timestamp"]),
                fee=money(-number(fee["cost"])),
                fillPx=tr["price"],
                fillSz=tr["amount"],
            )
        trades[symbol if htx else ""].append(raw)
    for rows in [opened, closed, *trades.values()]:
        if rows is closed and htx and len(roster) > 1:
            for offset in range(0, max(1, len(rows)), 1000):
                reply: Row = dict(status="ok", data=rows[offset : offset + 1000])
                if offset + 1000 < len(rows):
                    reply["next-time"] = NOW - 3 - offset
                replies.append(reply)
            continue
        size = 500 if htx and rows is not closed else 100
        for offset in range(0, len(rows) + size, size):
            page = rows[offset : offset + size]
            replies.append(dict(status="ok", data=page) if htx else ok(page))
    return replies


def test_okx_reconnected_owner_requires_spot_cancel_to_release_reservation(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("okx",))
        s = await service(tmp_path, cfg)
        account = s.accounts["okx"]
        roster = {BTC: MID}
        pending = [ok([]) for _ in OKX_PENDING_TYPES]
        try:
            await s.feed(facts(cfg, 0, "BTC"))
            await s.control("resume", "test", "invented OKX", confirmed=True)
            assert (await s.step())["working_orders"] == 18
            baseline = await image(account, roster)
            cid = next(iter(account.orders))
            account.finish_cancel(cid)
            settled = await image(account, roster)
            t = CCXTSpotTransport(
                "okx", account.account, mock_responses=[baseline[0], *pending, *baseline[1:]]
            )
            sync = await s.watch_account(t, roster)
            first = await s.step()
            assert not first["recovery_hold"] and first["working_orders"] == 18

            # OKX closed history can omit a cancellation. Only an exact
            # order lookup may prove it once the list has been exhausted.
            canceled = settled[3]["data"][0]
            assert canceled["clOrdId"] == cid
            prefix = [settled[0], *pending, *settled[1:3], ok([])]
            sync.stream.inject("gap")
            assert (await s.step())["recovery_hold"]
            await sync.reconnect()
            assert t._replies is not None and not t._replies
            t._replies.extend([*prefix, ok([dict(canceled, state="order_failed")]), settled[-1]])

            held = await s.step()
            assert (held["recovery_hold"], held["working_orders"]) == (True, 18)
            assert held["funds"] == first["funds"]
            assert t._replies.popleft() == settled[-1] and not t._replies
            frame = t._sdk.recorder.frame
            assert frame and frame["params"] == {"ordId": canceled["ordId"], "instId": MID}

            t._replies.extend([*prefix, ok([canceled]), settled[-1]])
            recovered = await s.step()
            assert not recovered["recovery_hold"] and not recovered["running"]
            assert recovered["working_orders"] == recovered["confirmed_open_orders"] == 17
            assert account.calls["place"] == 18 and not t._replies
            await s.backup()
            assert s.backup_path and restore(s.backup_path, tmp_path / "copy")["backup_verified"]
        finally:
            await s.close()

    asyncio.run(run())
