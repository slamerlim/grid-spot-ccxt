"""Pinned CCXT Pro private subscriptions with both network boundaries intercepted."""

from __future__ import annotations

import asyncio
import gzip
import json
from typing import Any
from unittest.mock import AsyncMock

import aiohttp
import pytest

from grid.exchange import account_auth, spot
from grid.exchange.account_stream import AccountHint, PrivateAccountStream
from grid.exchange.account_sync import AccountSync
from grid.exchange.models import ReadError
from tests.live.test_private_spot import Interceptor
from tests.live.test_spot_snapshot import BTC, MID

type Row = dict[str, Any]
BALANCE = {"free": {"USDT": "100"}}
ORDER = {"symbol": BTC, "id": "10", "info": {"private": "ignored"}}


def test_bounded_mock_ingress_and_new_generation() -> None:
    async def run() -> None:
        t = spot.CCXTSpotTransport("xt", "invented", mock_responses=[])
        roster = {BTC: MID}
        wake = asyncio.Event()
        stream = PrivateAccountStream(t, roster, capacity=2, wake=wake)
        try:
            assert not stream.running
            await stream.start()
            stream.inject("orders", [ORDER, ORDER])
            stream.inject("trades", [dict(ORDER, id="11", order="10")])
            assert wake.is_set() and stream.dirty.is_set()
            assert stream.drain() == [
                AccountHint("xt", "invented", "orders", (BTC,), 1),
                AccountHint("xt", "invented", "trades", (BTC,), 2),
            ]
            assert not stream.dirty.is_set()
            wake.clear()
            for _ in range(3):
                stream.inject("balance", BALANCE)
            assert stream.gap and not stream.running and wake.is_set()
            assert stream.drain() == [AccountHint("xt", "invented", "gap", (), 5)]
            assert not stream.dirty.is_set() and stream.gap
            with pytest.raises(PermissionError):
                stream.inject("orders", [ORDER])
            with pytest.raises(RuntimeError):
                await stream.start()
            await stream.close()
            other = PrivateAccountStream(t, roster)
            await other.start()
            try:
                assert other.running and other.revision == 0 and not other.gap
                assert other.transport is t
                other.markets.clear()
                assert other.markets == roster
            finally:
                await other.close()
        finally:
            await stream.close()
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "kind,data",
    [
        ("gap", None),
        ("trades", []),
        ("orders", [ORDER, {"id": "3", "symbol": "BAD/USDT"}]),
        ("orders", [dict(ORDER, id=None)]),
        ("trades", [ORDER] * account_auth.CACHE_LIMIT),
        ("balance", {}),
        ("balance", {"info": {"apiKey": "redacted"}}),
    ],
)
def test_any_ambiguous_notification_forces_recovery(kind: str, data: Any) -> None:
    async def run() -> None:
        t = spot.CCXTSpotTransport("gate", "invented", mock_responses=[])
        stream = PrivateAccountStream(t, {BTC: MID})
        try:
            await stream.start()
            stream.inject(kind, data)
            assert stream.drain() == [AccountHint("gate", "invented", "gap", (), 1)]
            assert stream.gap and not stream.running
        finally:
            await stream.close()
            await t.close()

    asyncio.run(run())


def bootstrap(venue: str) -> list[Row]:
    if venue == "bingx":
        return [dict(listenKey="invented")]
    if venue == "xt":
        return [dict(rc=0, mc="SUCCESS", ma=[], result=dict(accessToken="invented"))]
    if venue == "kucoin":
        server = dict(
            encrypt=True,
            protocol="websocket",
            pingInterval=50000,
            endpoint="wss://push-private.kucoin.com/endpoint",
        )
        return [dict(code="200000", data=dict(token="invented", instanceServers=[server]))]
    return []


class Wire(Interceptor):
    """Record subscription attempts, never authenticate or establish a socket."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, venue: str, *replies: Row):
        self.channels: dict[str, Any] = {}
        self.sessions: list[Any] = []
        super().__init__(monkeypatch, *replies)

    def bind(self, venue: str, account: str, client: Any) -> None:
        super().bind(venue, account, client)
        self.sessions.append(client)
        if venue == "xt":
            client.set_markets([dict(client.market(BTC), id="btc_usdt")])
        if len(self.sessions) == 1:
            return
        signer = client.sign

        def sign(path: str, api: list[str], method: str, params: Row) -> Row:
            req: Row = signer(path, api, method, params)
            if venue == "bingx":
                req["url"] = (
                    "https://open-api.bingx.com/openApi/user/auth/userDataStream?timestamp=100&signature=intercepted"
                )
            return req

        client.sign = sign
        client.check_required_credentials = lambda: True
        client.secret = client.apiKey = client.password = ""
        client.hmac = lambda *args: "intercepted"

        def watch(
            url: str,
            name: str,
            message: Any = None,
            subscription: str | None = None,
            metadata: Any = None,
        ) -> Any:
            peer = client.client(url)
            peer.subscriptions[subscription or name] = metadata or True
            future = peer.future(name)
            if name in ("auth", "authenticated"):
                future.resolve(True)
            else:
                self.channels[name] = message
            return future

        client.watch = watch


@pytest.mark.parametrize("venue", sorted(account_auth._ENDPOINTS))
def test_stock_spot_watches_with_direct_scoped_bootstrap(
    monkeypatch: pytest.MonkeyPatch, venue: str
) -> None:
    async def run() -> None:
        wire = Wire(monkeypatch, venue, *bootstrap(venue))
        t = spot.CCXTSpotTransport(venue, "invented")
        stream = PrivateAccountStream(t, {BTC: "btc_usdt" if venue == "xt" else MID})
        try:
            await stream.start()
            client = wire.sessions[-1]
            assert client.throttler is t._client.throttler
            assert client.session.trust_env is False
            rest_request = t._client.request
            with pytest.raises(PermissionError):
                stream.inject("orders", [ORDER])
            expected = 4 if venue in ("gate", "okx", "kucoin") else 3
            async with asyncio.timeout(2):
                while stream.running and len(wire.channels) < expected:
                    await asyncio.sleep(0.001)
            assert stream.running and not stream.gap, wire.channels
            assert len(wire.channels) == expected and not wire.replies
            assert len(wire.sent) == len(bootstrap(venue))
            assert all(item["method"] == "POST" for item in wire.frames)
            assert t._client.request is rest_request and t._client.session is None
            sockets = {u for u in client.clients if u.startswith("wss://")}
            assert len(sockets) == (2 if venue == "okx" else 1)
            if venue == "okx":
                assert sockets == {
                    "wss://ws.okx.com:443/ws/v5/private",
                    "wss://ws.okx.com:443/ws/v5/business",
                }
                assert all(
                    wire.channels[k]["args"][0]["instType"] == "SPOT"
                    for k in ("orders", "orders::myTrades")
                )
            with pytest.raises(ReadError):
                client.client("wss://wrong.invalid/private")
            with pytest.raises(ReadError):
                await client.request("order", ["private"], "POST", {}, config={})
            assert len(wire.sent) == len(bootstrap(venue))
            client.on_error(None, ValueError("private error must stay private"))
            assert stream.drain() == [AccountHint(venue, "invented", "gap", (), 1)]
            assert stream.gap
        finally:
            await stream.close()
            assert wire.sessions[-1].session is None
            assert not t._closed
            await t.close()

    asyncio.run(run())


async def subscribed(wire: Wire, stream: PrivateAccountStream) -> tuple[Any, Any]:
    await stream.start()
    expected = 4 if stream.venue in ("gate", "okx", "kucoin") else 3
    async with asyncio.timeout(3):
        while stream.running and len(wire.channels) < expected:
            await asyncio.sleep(0.001)
    assert stream.running
    sdk = wire.sessions[-1]
    if stream.venue == "okx":
        return sdk, sdk.clients[account_auth._ENDPOINTS["okx"]]
    return sdk, next(v for k, v in sdk.clients.items() if k.startswith("wss://"))


@pytest.mark.parametrize(
    ("venue", "rest_uid", "ws_uid"),
    [(venue, "111111", "222222") for venue in sorted(account_auth._ENDPOINTS)]
    + [("okx", None, "222222"), ("okx", "111111", None)],
)
def test_separate_private_clients_require_the_same_verified_uid(
    monkeypatch: pytest.MonkeyPatch, venue: str, rest_uid: str | None, ws_uid: str | None
) -> None:
    async def run() -> None:
        wire = Wire(monkeypatch, venue, *bootstrap(venue))

        def bind(venue: str, account: str, client: Any) -> None:
            wire.bind(venue, account, client)
            client.uid = rest_uid if len(wire.sessions) == 1 else ws_uid

        monkeypatch.setattr(spot, "_bind_account", bind)
        transport = spot.CCXTSpotTransport(venue, "invented")
        sync = AccountSync(transport, {BTC: "btc_usdt" if venue == "xt" else MID}, max_age_ms=1000)
        try:
            with pytest.raises(PermissionError, match="setup refused"):
                await sync.start()
            assert len(wire.sessions) == 2 and not wire.channels and not wire.sent
            assert all(client.session is None for client in wire.sessions)
            assert sync.degraded and not sync.status()["subscribed"]
            assert sync.stream.drain() == [AccountHint(venue, "invented", "gap", (), 1)]
        finally:
            await sync.close()
            await transport.close()

    asyncio.run(run())


def raw_frame(peer: Any, packet: str) -> None:
    if peer.gunzip:
        peer.handle_message(
            aiohttp.WSMessage(aiohttp.WSMsgType.BINARY, gzip.compress(packet.encode()), None)
        )
    else:
        peer.handle_message(aiohttp.WSMessage(aiohttp.WSMsgType.TEXT, packet, None))


@pytest.mark.parametrize("venue", ["htx", "bingx"])
@pytest.mark.parametrize("variant", ["at_limit", "oversize", "truncated", "trailing", "crc"])
def test_private_gzip_requires_one_bounded_valid_frame(
    monkeypatch: pytest.MonkeyPatch, venue: str, variant: str
) -> None:
    from tests.live.test_okx_htx_account import confirmations

    async def run() -> None:
        wire = Wire(monkeypatch, venue, *bootstrap(venue))
        t = spot.CCXTSpotTransport(venue, "invented")
        stream = PrivateAccountStream(t, {BTC: MID})
        try:
            _, peer = await subscribed(wire, stream)
            assert peer.gunzip
            ack = (
                confirmations("htx")[0]
                if venue == "htx"
                else dict(id=peer.subscriptions["spot:balance"]["id"], code=0, msg="SUCCESS")
            )
            monkeypatch.setattr(account_auth, "_MAX_FRAME", 1024)
            packet = (" \n" + json.dumps(ack)).encode().ljust(1024)
            data = gzip.compress(packet)
            if variant == "oversize":
                data = gzip.compress(packet + b" " * 65536)
            elif variant == "truncated":
                data = data[:-2]
            elif variant == "trailing":
                data += gzip.compress(b" ")
            elif variant == "crc":
                data = data[:-8] + bytes([data[-8] ^ 1]) + data[-7:]
            peer.handle_message(aiohttp.WSMessage(aiohttp.WSMsgType.BINARY, data, None))
            if variant == "at_limit":
                assert stream.running and stream.channels and not stream.dirty.is_set()
            else:
                assert stream.gap and not stream.channels
                assert [hint.stream for hint in stream.drain()] == ["gap"]
        finally:
            await stream.close()
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "venue,conflict",
    [
        ("xt", '"code":401'),
        ("bingx", '"code":401'),
        ("okx", '"event":"error"'),
        ("htx", '"code":401'),
        ("gate", '"error":{"code":401}'),
        ("kucoin", '"type":"error"'),
        ("bitfinex", '"status":"FAIL"'),
    ],
)
def test_private_wire_duplicate_ack_fields_latch_gap(
    monkeypatch: pytest.MonkeyPatch, venue: str, conflict: str
) -> None:
    from tests.live.test_bingx_bitfinex_account import AUTH
    from tests.live.test_gate_kucoin_account import acks
    from tests.live.test_okx_htx_account import confirmations

    async def run() -> None:
        wire = Wire(monkeypatch, venue, *bootstrap(venue))
        t = spot.CCXTSpotTransport(venue, "invented")
        stream = PrivateAccountStream(t, {BTC: "btc_usdt" if venue == "xt" else MID})
        try:
            _, peer = await subscribed(wire, stream)
            if venue in ("gate", "kucoin"):
                ack = acks(peer, venue)[0]
            elif venue in ("okx", "htx"):
                ack = confirmations(venue)[0]
            elif venue == "bitfinex":
                ack = AUTH
            else:
                key = "spot:balance" if venue == "bingx" else "balance::spot"
                ack = dict(id=peer.subscriptions[key]["id"], code=0, msg="SUCCESS")
            raw_frame(peer, "{" + conflict + "," + json.dumps(ack)[1:])
            assert stream.gap and not stream.channels
            assert stream.drain() == [AccountHint(venue, "invented", "gap", (), 1)]
        finally:
            await stream.close()
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("venue", ["xt", "bingx"])
def test_private_wire_heartbeats_and_exact_decimals(
    monkeypatch: pytest.MonkeyPatch, venue: str
) -> None:
    from tests.live.test_xt_account_stream import push

    async def run() -> None:
        wire = Wire(monkeypatch, venue, *bootstrap(venue))
        t = spot.CCXTSpotTransport(venue, "invented")
        stream = PrivateAccountStream(t, {BTC: "btc_usdt" if venue == "xt" else MID})
        try:
            sdk, peer = await subscribed(wire, stream)
            if venue == "bingx":
                send = AsyncMock()
                monkeypatch.setattr(peer, "send", send)
                raw_frame(peer, "Ping")
                await asyncio.sleep(0)
                send.assert_awaited_once_with("Pong")
                assert not stream.dirty.is_set() and stream.running
                return
            peer.lastPong = 1
            raw_frame(peer, "pong")
            assert peer.lastPong > 1 and not stream.dirty.is_set()
            exact = "0.123456789012345678"
            packet = json.dumps(push("trade", p="1", v=exact)).replace('"0.5"', exact)
            raw_frame(peer, packet)
            await asyncio.wait_for(stream.dirty.wait(), 1)
            assert not stream.gap and sdk.myTrades[0]["info"]["q"] == exact
            assert stream.drain() == [AccountHint(venue, "invented", "trades", (BTC,), 1)]
            raw_frame(peer, packet.replace('"s":', '"s":"other_usdt","s":'))
            assert stream.gap and not stream.delivering
        finally:
            await stream.close()
            await t.close()

    asyncio.run(run())


def test_xt_stream_ingests_native_account_push_and_preserves_token_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.live.test_xt_account_stream import push

    async def run() -> None:
        wire = Wire(monkeypatch, "xt", *bootstrap("xt"))
        t = spot.CCXTSpotTransport("xt", "invented")
        stream = PrivateAccountStream(t, {BTC: "btc_usdt"})
        try:
            sdk, peer = await subscribed(wire, stream)
            for topic in ("order", "trade", "balance"):
                peer.on_message_callback(peer, push(topic))
            async with asyncio.timeout(2):
                while stream.revision < 3 and stream.running:
                    await asyncio.sleep(0.001)
            assert {h.stream: h.symbols for h in stream.drain()} == {
                "orders": (BTC,),
                "trades": (BTC,),
                "balance": (),
            }
            assert stream.running and wire.sent == ["/v4/ws-token"]
            sdk.on_close(peer, None)
            assert stream.gap
            await stream.close()
            assert sdk.session is None
            other = PrivateAccountStream(t, stream.markets)
            try:
                await other.start()
                await asyncio.wait_for(other.dirty.wait(), timeout=2)
                assert other.gap and t._blocked_until == 0
                assert wire.sent == ["/v4/ws-token"]
            finally:
                await other.close()
        finally:
            await stream.close()
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "kind", ["second_handshake", "redirect", "proxy", "decode", "lost_pong", "cancel"]
)
def test_private_socket_failures_latch_one_gap_and_reap_workers(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    from types import SimpleNamespace

    from aiohttp import WSMsgType
    from yarl import URL

    from grid.exchange import account_stream

    async def run() -> None:
        wire = Wire(monkeypatch, "okx")
        t = spot.CCXTSpotTransport("okx", "invented")
        stream = PrivateAccountStream(t, {BTC: MID})
        try:
            monkeypatch.setattr(account_stream, "_HEALTH_POLL_SECONDS", 0.01)
            sdk, peer = await subscribed(wire, stream)
            http = sdk.session
            trace = http.trace_configs[0]
            req = SimpleNamespace(url=URL(peer.url), method="GET")
            if kind == "second_handshake":
                await trace.on_request_start.send(http, None, req)
                with pytest.raises(ReadError):
                    await trace.on_request_start.send(http, None, req)
            if kind == "redirect":
                with pytest.raises(ReadError):
                    await trace.on_request_redirect.send(http, None, req)
            if kind == "proxy":
                peer.proxy = "http://untrusted.invalid"
                with pytest.raises(ReadError):
                    sdk.client(peer.url)
            if kind == "decode":
                peer.handle_message(
                    SimpleNamespace(type=WSMsgType.TEXT, data='{"untrusted-private-input":}')
                )
            if kind == "lost_pong":
                peer.last_message_at = sdk.milliseconds() - 300
                monkeypatch.setattr(account_stream, "_MAX_SILENCE_MS", 15)
            if kind == "cancel":
                next(iter(stream._tasks)).cancel()
            await asyncio.wait_for(stream.dirty.wait(), timeout=2)
            assert stream.gap and not stream.running
            await stream.close()
            assert not stream._tasks and http.closed
            assert stream.drain() == [AccountHint("okx", "invented", "gap", (), 1)]
        finally:
            await stream.close()
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("malformed", ["kucoin", "xt", "bingx"])
def test_invalid_token_or_peer_refused(monkeypatch: pytest.MonkeyPatch, malformed: str) -> None:
    async def run() -> None:
        reply = bootstrap(malformed)[0]
        if malformed == "kucoin":
            reply["data"]["instanceServers"][0]["endpoint"] = "wss://untrusted.invalid"
        if malformed == "xt":
            reply["result"]["accessToken"] = None
        if malformed == "bingx":
            reply["listenKey"] = "secret?route=invalid"
        wire = Wire(monkeypatch, malformed, reply)
        t = spot.CCXTSpotTransport(malformed, "invented")
        stream = PrivateAccountStream(t, {BTC: "btc_usdt" if malformed == "xt" else MID})
        try:
            await stream.start()
            await asyncio.wait_for(stream.dirty.wait(), timeout=2)
            assert stream.gap and not wire.channels and len(wire.sent) == 1
        finally:
            await stream.close()
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("endpoint", "valid"),
    [
        ("wss://ws-api-spot.kucoin.com/", True),
        ("wss://ws-api-spot.kucoin.com:444/", False),
        ("wss://ws-api-spot.kucoin.com/endpoint", False),
        ("wss://ws-api-spot.kucoin.com/?foreign=1", False),
        ("wss://wsapi-push.kucoin.com/", False),
    ],
)
def test_kucoin_token_selects_only_a_reviewed_classic_peer(
    monkeypatch: pytest.MonkeyPatch, endpoint: str, valid: bool
) -> None:
    async def run() -> None:
        reply = bootstrap("kucoin")[0]
        reply["data"]["instanceServers"][0]["endpoint"] = endpoint
        wire = Wire(monkeypatch, "kucoin", reply)
        transport = spot.CCXTSpotTransport("kucoin", "invented")
        stream = PrivateAccountStream(transport, {BTC: MID})
        try:
            if valid:
                sdk, peer = await subscribed(wire, stream)
                assert peer.url.partition("?")[0] == endpoint
                assert len(sdk.clients) == 1 and "orders-spot-trigger" in wire.channels
            else:
                await stream.start()
                await asyncio.wait_for(stream.dirty.wait(), timeout=2)
                assert stream.gap and not wire.channels and not wire.sessions[-1].clients
            assert len(wire.sent) == 1 and not wire.replies
        finally:
            await stream.close()
            await transport.close()

    asyncio.run(run())


def test_cancelled_close_preserves_shutdown_ownership(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        wire = Wire(monkeypatch, "okx")
        t = spot.CCXTSpotTransport("okx", "invented")
        stream = PrivateAccountStream(t, {BTC: MID})
        done, started = asyncio.Event(), asyncio.Event()
        try:
            sdk, _ = await subscribed(wire, stream)
            close = sdk.close

            async def wait_close() -> None:
                started.set()
                await done.wait()
                await close()

            sdk.close = wait_close
            task = asyncio.create_task(stream.close())
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not stream.running and sdk.session is not None
            done.set()
            await stream.close()
            assert sdk.session is None and not stream.gap
        finally:
            done.set()
            await stream.close()
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "option",
    [
        dict(proxy="http://invalid.example", verbose=True),
        dict(url="wss://invalid.example/private"),
        dict(options=dict(headers={"Cookie": "omitted"})),
        dict(options=dict(cookies={"session": "omitted"})),
    ],
)
def test_nested_sdk_options_cannot_override_private_routes(
    monkeypatch: pytest.MonkeyPatch, option: Row
) -> None:
    async def run() -> None:
        wire = Wire(monkeypatch, "okx")
        t = spot.CCXTSpotTransport("okx", "invented")
        stream = PrivateAccountStream(t, {BTC: MID})

        def bind(venue: str, account: str, client: Any) -> None:
            wire.bind(venue, account, client)
            client.options["ws"] = option

        try:
            monkeypatch.setattr(spot, "_bind_account", bind)
            with pytest.raises(PermissionError, match="setup refused"):
                await stream.start()
            assert not wire.channels and not wire.sent
            assert stream.gap and not stream.running
        finally:
            await stream.close()
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("venue", ["kucoin", "okx"])
def test_shutdown_joins_sdk_token_negotiation_and_dial(
    monkeypatch: pytest.MonkeyPatch, venue: str
) -> None:
    from ccxt.async_support.base.ws.client import Client  # type: ignore[import-untyped]

    async def run() -> None:
        wire = Wire(monkeypatch, venue)
        t = spot.CCXTSpotTransport(venue, "invented")
        stream = PrivateAccountStream(t, {BTC: MID})
        started, stopped = asyncio.Event(), asyncio.Event()

        async def stalled(*args: Any, **kwargs: Any) -> Any:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        def bind(venue: str, account: str, client: Any) -> None:
            wire.bind(venue, account, client)
            del client.watch

        try:
            monkeypatch.setattr(spot, "_bind_account", bind)
            if venue == "kucoin":
                monkeypatch.setattr(account_auth, "_bootstrap", stalled)
            monkeypatch.setattr(Client, "create_connection", stalled)
            await stream.start()
            await asyncio.wait_for(started.wait(), timeout=2)
            await stream.close()
            assert stopped.is_set() and not stream._tasks
            assert wire.sessions[-1].session is None and not wire.sent
        finally:
            await stream.close()
            await t.close()

    asyncio.run(run())
