"""Independent Gate spot price and POV orders must never be adopted as ordinary orders."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from grid.exchange.account_stream import AccountHint
from grid.exchange.spot import AccountRead, AccountRevisionChanged, CCXTSpotTransport
from tests.live.test_gate_kucoin_account import BoundWire, acks, session
from tests.live.test_spot_snapshot import BTC

MARKETS = {BTC: "BTC_USDT"}
WALLET = [dict(currency="USDT", available="100", locked="0")]
QUERIES = {
    "price_orders": dict(account="normal", limit=1, offset=0, status="open"),
    "pov_orders": dict(limit=1, page=1, status="open"),
}
CHANNEL = "spot.priceorders"


def test_gate_pending_uses_two_account_wide_requests_inside_the_wallet_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        replies: list[Any] = [WALLET, [], [], [], [], [], WALLET]
        wire = BoundWire(monkeypatch, "gate", *replies)
        t = CCXTSpotTransport("gate", "invented")
        costs: list[float] = []

        async def throttle(cost: float) -> None:
            costs.append(cost)

        try:
            monkeypatch.setattr(t._client, "throttle", throttle)
            read = AccountRead(t, MARKETS, native_scope="account", revision=lambda: 5)
            assert await read.advance(1) is None and len(wire.sent) == 1
            for path, params in QUERIES.items():
                assert await read.advance(1) is None
                assert wire.sent[-1] == "/api/v4/spot/" + path and costs[-1] == 1
                assert wire.frames[-1] == dict(
                    api=["private", "spot"], method="GET", path=path, params=params
                )
            assert await read.advance(3) is None
            result = await read.advance(1)
            assert result and result["gate_pending_clear"] is True
            assert result["source"] == "private_rest" and result["complete"] is False
            assert read.requests == len(wire.sent) == len(costs) == 7 and not wire.replies
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("fault", ["scope", "signer", "route"])
@pytest.mark.parametrize("pov", [False, True])
def test_gate_pending_refuses_a_changed_account_or_query(
    monkeypatch: pytest.MonkeyPatch, fault: str, pov: bool
) -> None:
    async def run() -> None:
        replies: list[Any] = [WALLET, [], []]
        wire = BoundWire(monkeypatch, "gate", *replies)
        t = CCXTSpotTransport("gate", "invented")
        try:
            read = AccountRead(t, MARKETS, native_scope="account", revision=lambda: 5)
            assert await read.advance(2 if pov else 1) is None
            if fault == "scope":
                t._client.options["unifiedAccount"] = True
            elif fault == "route":
                c = t._sdk._client
                method = "privateSpotGetPovOrders" if pov else "privateSpotGetPriceOrders"
                monkeypatch.setattr(c, method, c.privateSpotGetOpenOrders)
            else:
                sign = t._client.sign

                def changed(*args: Any) -> dict[str, Any]:
                    reply: dict[str, Any] = sign(*args)
                    reply["url"] = reply["url"].split("?")[0] + "?account=margin"
                    return reply

                monkeypatch.setattr(t._client, "sign", changed)
            with pytest.raises((ValueError, PermissionError)):
                await read.advance(1)
            assert read.requests == 2 + int(pov)
            assert len(wire.sent) == read.requests - 1 and len(wire.replies) == 2 - int(pov)
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "reply",
    [
        [
            dict(
                id=123,
                market="ETH_USDT",
                trigger=dict(price="108", rule=">=", expiration=3600),
                put=dict(type="limit", side="sell", price="108", amount="1", account="normal"),
            )
        ],
        [{}],
        {"data": []},
        None,
    ],
)
def test_gate_pending_rows_and_malformed_replies_abort_before_regular_orders(reply: Any) -> None:
    async def run() -> None:
        t = CCXTSpotTransport("gate", "invented", mock_responses=[WALLET, reply, [], [], []])
        try:
            read = AccountRead(t, MARKETS, native_scope="account", revision=lambda: 1)
            with pytest.raises(ValueError):
                await read.advance()
            assert read.requests == 2 and t._replies and len(t._replies) == 3
            with pytest.raises(ValueError, match="finished"):
                await read.advance()
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "reply",
    [
        [
            dict(
                id="1216",
                currency_pair="ETH_USDT",
                side="sell",
                amount="1",
                participation_rate=10,
                ttl="1h",
                trigger_price="108",
                status="CREATED",
                create_time_ms=1784279005258,
            )
        ],
        [{}],
        {"data": []},
        False,
    ],
)
def test_gate_empty_price_orders_cannot_clear_an_unproven_pov_inventory(
    monkeypatch: pytest.MonkeyPatch, reply: Any
) -> None:
    async def run() -> None:
        # A skipped POV request must leave an otherwise valid ordinary audit.
        replies: list[Any] = [WALLET, [], [], [], WALLET]
        wire = BoundWire(monkeypatch, "gate", *replies)
        wire.gate_pending = []
        t = CCXTSpotTransport("gate", "invented")
        try:
            read = AccountRead(t, MARKETS, native_scope="account", revision=lambda: 5)
            assert await read.advance(2) is None
            wire.gate_pending = reply
            with pytest.raises(ValueError):
                await read.advance()
            assert read.requests == 3 and wire.sent[-1] == "/api/v4/spot/pov_orders"
            assert len(wire.replies) == 4
            with pytest.raises(ValueError, match="finished"):
                await read.advance()
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("fault", ["budget", "revision"])
def test_gate_interrupted_inventory_restarts_from_the_wallet(fault: str) -> None:
    async def run() -> None:
        version = 1
        replies = [WALLET, [], WALLET, [], [], [], [], []]
        t = CCXTSpotTransport("gate", "invented", mock_responses=replies)
        try:
            read = AccountRead(
                t, MARKETS, native_scope="account", revision=lambda: version, max_requests=2
            )
            assert await read.advance(2) is None
            if fault == "revision":
                version += 1
                with pytest.raises(AccountRevisionChanged):
                    await read.advance(1)
            else:
                with pytest.raises(ValueError, match="budget exhausted"):
                    await read.advance(1)
            assert read.requests == 2
            fresh = AccountRead(t, MARKETS, native_scope="account", revision=lambda: version)
            result = await fresh.advance()
            assert fresh.requests == 6 and not t._replies
            assert result and result["gate_pending_clear"] is True and result["complete"] is True
        finally:
            await t.close()

    asyncio.run(run())


def test_gate_pending_does_not_renew_on_symbol_reads() -> None:
    async def run() -> None:
        t = CCXTSpotTransport("gate", "invented", mock_responses=[WALLET, [], [], []])
        try:
            read = AccountRead(t, MARKETS, native_scope="symbol", revision=lambda: 5)
            result = await read.advance()
            assert result and "gate_pending_clear" not in result and not t._replies
        finally:
            await t.close()

    asyncio.run(run())


def update(**changes: Any) -> dict[str, Any]:
    row = dict(uid="777", id="247480109", market="ETH_USDT", engine_type="normal")
    return dict(channel=CHANNEL, event="update", result=dict(row, **changes))


def test_gate_pending_requires_ack_and_every_native_object_forces_a_full_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        async with session(monkeypatch, "gate") as (sync, peer, wire):
            stream = sync.stream
            request = wire.channels["triggerOrders"]
            assert request["channel"] == CHANNEL and request["payload"] == ["!all"]
            assert len(wire.sessions[-1].clients) == 1
            for frame in acks(peer, "gate"):
                if frame["channel"] != CHANNEL:
                    peer.on_message_callback(peer, frame)
            assert not stream.ready
            ack = dict(
                id=request["id"], channel=CHANNEL, event="subscribe", result={"status": "success"}
            )
            peer.on_message_callback(peer, ack)
            assert stream.ready and "triggerOrders" in stream.channels
            waiter = peer.futures["triggerOrders"]
            for revision in (1, 2):
                peer.on_message_callback(peer, update())
                assert stream.changed.is_set() and not sync.current
                assert stream.drain() == [AccountHint("gate", "invented", "unscoped", (), revision)]
            assert stream.ready and peer.futures["triggerOrders"] is waiter and not waiter.done()
            peer.on_message_callback(peer, update(uid="778"))
            assert stream.gap and not stream.ready

    asyncio.run(run())


@pytest.mark.parametrize(
    "frame",
    [
        update(engine_type="margin"),
        update(id="bad"),
        update(id="0"),
        update(uid=None),
        dict(update(), result=[]),
        dict(update(), error={"code": 4}),
        dict(update(), event="unsubscribe"),
    ],
)
def test_gate_malformed_or_wrong_scope_price_orders_break_continuity(
    monkeypatch: pytest.MonkeyPatch, frame: dict[str, Any]
) -> None:
    async def run() -> None:
        async with session(monkeypatch, "gate") as (sync, peer, _):
            peer.on_message_callback(peer, frame)
            assert sync.stream.gap and not sync.stream.channels
            assert sync.stream.drain() == [AccountHint("gate", "invented", "gap", (), 1)]

    asyncio.run(run())


def test_gate_price_order_symbol_only_ack_cannot_confirm_account_coverage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        async with session(monkeypatch, "gate") as (sync, peer, wire):
            ack = dict(
                id=wire.channels["triggerOrders"]["id"],
                channel=CHANNEL,
                event="subscribe",
                payload=["BTC_USDT"],
                result={"status": "success"},
            )
            peer.on_message_callback(peer, ack)
            assert sync.stream.gap and not sync.stream.ready

    asyncio.run(run())
