"""Feed the pinned XT SDK before any network activity or credentials."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from grid.exchange import spot, xt_account_stream
from grid.exchange.models import Failure, ReadError
from tests.live.test_private_spot import Interceptor
from tests.live.test_xt_orders import xt_reply

URL = "wss://stream.xt.com/private"
PUSH = {
    "order": dict(
        s="btc_usdt",
        t=1001,
        ct=1000,
        i="100001",
        ci="test123",
        st="PARTIALLY_FILLED",
        sd="BUY",
        tp="LIMIT",
        oq="1",
        eq="0.5",
        lq="0.5",
        p="100",
        ap="98",
    ),
    "trade": dict(s="btc_usdt", t=1001, i=800001, oi=100001, p="98", q="0.5", v="49", b=True, tm=1),
    "balance": dict(a="123", t=1002, c="usdt", b="100", f="20", z="SPOT"),
}


def push(topic: str, **changes: Any) -> dict[str, Any]:
    return dict(event=topic, topic=topic, data=dict(PUSH[topic], **changes))


@asynccontextmanager
async def session(
    monkeypatch: pytest.MonkeyPatch, *, key: Any = "invented"
) -> AsyncIterator[tuple[Any, Any, asyncio.Event]]:
    stub = Interceptor(monkeypatch)
    client, _ = spot._private_session("xt", "invented")
    client.set_markets([dict(client.market("BTC/USDT"), id="btc_usdt")])
    client.check_required_credentials = lambda: True
    # Exercise subscriptions and the actual CCXT ws.Client without opening
    # even the SDK's HTTP session, which production does not use for REST.
    client.asyncio_loop = asyncio.get_running_loop()
    client.open = lambda: None
    calls = 0

    async def intercept(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        assert calls == 1
        assert args == ("ws-token", ["private", "spot"], "POST", {})
        assert kwargs == {"config": {"cost": 1}}
        await asyncio.sleep(0)  # Force concurrent watches to share authentication.
        return xt_reply(dict(accessToken=key))

    gap = asyncio.Event()
    client.request = intercept
    xt_account_stream.install(client, gap.set)
    try:
        yield client, client.client(URL), gap
    finally:
        await client.close()
        assert not stub.frames and not stub.sent


def test_single_token_three_ccxt_watches_and_real_pong(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        async with session(monkeypatch) as (client, peer, gap):

            def watch(
                url: str, key: str, request: dict[str, Any], channel: str, sub: dict[str, Any]
            ) -> Any:
                assert url == URL and key == channel
                topic = key.removesuffix("::spot")
                assert request == dict(
                    method="subscribe", params=[topic], listenKey="invented", id=sub["id"]
                )
                peer.subscriptions[key] = sub
                fut = peer.future(key)
                peer.on_message_callback(peer, dict(id=sub["id"], code=0, msg="SUCCESS"))
                event = push(topic)
                if topic == "trade":
                    event["event"] = "trade@btc_usdt"
                peer.on_message_callback(peer, event)
                return fut

            client.watch = watch
            async with asyncio.timeout(2):
                orders, trades, balances = await asyncio.gather(
                    client.watch_orders(), client.watch_my_trades(), client.watch_balance()
                )
            assert orders[0]["id"] == trades[0]["order"] == "100001"
            assert trades[0]["id"] == "800001"
            assert orders[0]["symbol"] == trades[0]["symbol"] == "BTC/USDT"
            assert balances["total"] == {"USDT": "100"}
            peer.lastPong = 1
            assert peer.ping(peer) == "ping" and peer.lastPong == 1
            for pong in ("pong", {"event": "pong"}):
                peer.lastPong = 1
                peer.on_message_callback(peer, pong)
                assert peer.lastPong > 1
            assert not gap.is_set()

    asyncio.run(run())


@pytest.mark.parametrize("key", ["", None, 42, "x\ny", "x" * 8193])
def test_invalid_token_cannot_launch_or_repeat(monkeypatch: pytest.MonkeyPatch, key: Any) -> None:
    async def run() -> None:
        async with session(monkeypatch, key=key) as (client, peer, _):
            for _ in range(2):
                with pytest.raises(ReadError, match="AUTH_NOT_AUTHORIZED"):
                    await client.get_listen_key(False)
            assert "token" not in peer.subscriptions

    asyncio.run(run())


@pytest.mark.parametrize(
    "bad",
    [
        {"id": "order", "code": 401, "msg": "private error text"},
        {"id": "order", "code": 0, "msg": "invalid_listen_key"},
        {"id": "unknown", "code": 0, "msg": "success"},
        dict(push("order"), code=0),
        dict(push("order"), event="trade"),
        dict(push("trade"), event="trade@eth_usdt"),
        push("trade", oi=None),
        push("trade", i=True),
        push("trade", s="other_usdt"),
        push("trade", orderId="300000"),
        push("order", symbol="btc_usdt"),
        push("order", tp="MARKET"),
        push("order", eq="2"),
        push("order", ct=1002),
        push("balance", a="456"),
        push("balance", z="LEVER"),
        push("balance", f="101"),
        push("balance", coin="usdt"),
        None,
    ],
)
def test_invalid_push_rejects_all_waiters_without_private_text(
    monkeypatch: pytest.MonkeyPatch, bad: Any
) -> None:
    async def run() -> None:
        async with session(monkeypatch) as (client, peer, gap):
            await client.get_listen_key(False)
            peer.on_message_callback(peer, push("balance"))
            assert not gap.is_set()
            peer.subscriptions["order::spot"] = {"id": "order"}
            waiting = [peer.future(topic + "::spot") for topic in PUSH]
            peer.on_message_callback(peer, bad)
            assert gap.is_set()
            for fut in waiting:
                assert fut.done()
                with pytest.raises(ReadError) as refused:
                    await fut
                assert str(refused.value) == Failure.INCOMPLETE.value
            assert not client.orders and not client.myTrades
            peer.on_message_callback(peer, push("order"))
            assert not client.orders

    asyncio.run(run())


@pytest.mark.parametrize("fault", ["missing_ack", "pre_auth", "expired"])
def test_session_lifetime_and_missing_subscriptions(
    monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    async def run() -> None:
        now = 300.0
        monkeypatch.setattr(xt_account_stream, "time", SimpleNamespace(monotonic=lambda: now))
        async with session(monkeypatch) as (client, peer, gap):
            if fault != "pre_auth":
                await client.get_listen_key(False)
            if fault == "missing_ack":
                for topic in ("trade", "balance"):
                    peer.subscriptions[topic + "::spot"] = {"id": topic}
                    peer.on_message_callback(peer, dict(code=0, id=topic))
                assert not gap.is_set()
                peer.ping(peer)
            else:
                if fault == "expired":
                    now += 2 * 86400
                peer.on_message_callback(peer, push("trade"))
            assert gap.is_set()
            assert not client.myTrades

    asyncio.run(run())
