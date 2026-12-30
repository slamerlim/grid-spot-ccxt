"""Replay Bitfinex's timestamped P0 stream through the pinned socket callbacks."""

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from grid.exchange.market_stream import BookPending, PublicMarketStream
from grid.exchange.models import ReadError, map_market

NOW = 1_798_547_426_000
URL = "wss://api-pub.bitfinex.com/ws/2"
SYMBOL = "BTC/USDT"
CONF = {"event": "conf", "flags": 229376}
SUB = {"event": "subscribe", "channel": "book", "symbol": "tBTCUST", "prec": "P0", "freq": "F0"}
ACK = dict(SUB, event="subscribed", chanId=73, pair="BTCUST", len="25")
SNAPSHOT = [73, [[99, 2, 3], [101, 1, -4]], 1, NOW - 100]


def stream() -> PublicMarketStream:
    raw = dict(
        type="spot",
        spot=True,
        active=True,
        contract=False,
        symbol=SYMBOL,
        id="tBTCUST",
        base="BTC",
        baseId="BTC",
        quote="USDT",
        quoteId="UST",
    )
    source = PublicMarketStream(
        "bitfinex", {SYMBOL: map_market(raw, "bitfinex", 3, 1, 1)}, clock=lambda: NOW
    )
    source._client.own_session = False  # The injected peer needs no HTTP session.
    return source


def push(peer: Any, message: Any) -> None:
    peer.handle_text_or_binary_message(json.dumps(message))


async def ready(source: PublicMarketStream) -> Any:
    peer = source._client.client(URL)
    peer.connection = SimpleNamespace(closed=False, send_str=AsyncMock(), close=AsyncMock())
    peer.subscriptions["book:tBTCUST"] = {"checksum": False}
    await peer.send(SUB)
    push(peer, dict(CONF, status="OK"))
    push(peer, ACK)
    assert not peer.error
    return peer


def test_conf_precedes_subscribe_and_sdk_checksum_request_cannot_drop_timestamp() -> None:
    async def run() -> None:
        source = stream()
        try:
            c = source._client
            peer = await ready(source)
            assert peer is c.client(URL)
            await peer.send({"event": "conf", "flags": 131072})
            request = dict(event="subscribe", channel="candles", key="trade:1m:tBTCUST")
            await peer.send(request)
            assert [json.loads(x.args[0]) for x in peer.connection.send_str.await_args_list] == [
                CONF,
                SUB,
                request,
            ]
            future = peer.future("book:tBTCUST")
            push(peer, SNAPSHOT)
            book = await future
            assert source._book(SYMBOL, book, ws=True)["timestamp"] == NOW - 100
            # Heartbeats and other channels advance the socket sequence, not book age.
            push(peer, [91, "hb", 2, NOW - 90])
            push(peer, dict(request, event="subscribed", chanId=91))
            push(peer, [91, [[NOW - 60000, 1, 1, 1, 1, 1]], 3, NOW - 80])
            assert book["timestamp"] == NOW - 100
            push(peer, [73, "cs", c.crc32("99:3:101:-4", True), 4, NOW - 70])
            assert not peer.error and book["timestamp"] == NOW - 100
            peer.handle_text_or_binary_message(
                f"[73,[99.1234567890123456789,2,1.00000000000000001],5,{NOW - 40}]"
            )
            push(peer, [73, [99, 0, 1], 6, NOW - 40])
            push(peer, [73, [102, 1, -7], 7, NOW - 20])
            push(peer, [73, [101, 0, -1], 8, NOW - 10])
            assert not peer.error and book["nonce"] == 8
            result = source._book(SYMBOL, book, ws=True)
            assert result["timestamp"] == NOW - 10
            assert result["bids"] == [["99.1234567890123456789", "1.00000000000000001"]]
            assert result["asks"] == [["102", "7"]]
        finally:
            await source.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "bad",
    [
        [73, [99, 1, 1]],
        [73, [99, 1, 1], 2, NOW + 1],
        [73, [99, 1, 1], 2, NOW - 101],
        [73, [99, 1, 1], 2, str(NOW)],
        [73, [99, 1, 1], 1, NOW],
        [73, [99, 1, 1], 3, NOW],
        [73, [99, 0, 5], 2, NOW],
        [73, [99, 1, 0], 2, NOW],
        [73, "cs", 0, 2, NOW],
        [91, "hb", 4, NOW],
        [91, [99, 2, 2], 2, NOW],
    ],
)
def test_gap_invalidates_pending_book_and_requires_fresh_socket_snapshot(bad: list[Any]) -> None:
    async def run() -> None:
        source = stream()
        try:
            peer = await ready(source)
            push(peer, SNAPSHOT)
            old = source._client.orderbooks[SYMBOL]
            source._book(SYMBOL, old, ws=True)
            push(peer, bad)
            assert peer.error and not source._client.orderbooks
            assert old["timestamp"] is None
            assert source.calls["bitfinex_depth_invalid"] == 1
            recovered = await ready(source)
            assert recovered is not peer
            push(recovered, [73, SNAPSHOT[1], 1, NOW])
            restored = source._client.orderbooks[SYMBOL]
            push(peer, [73, [99, 1, 99], 2, NOW])
            assert restored["bids"][0][1] == 3
            assert source._book(SYMBOL, restored, ws=True)["timestamp"] == NOW
        finally:
            await source.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "message",
    [
        ACK,
        dict(CONF, status="ERROR"),
        dict(CONF, status="OK", flags=131072),
        SNAPSHOT,
    ],
)
def test_missing_or_incomplete_timestamp_negotiation_fails(message: Any) -> None:
    async def run() -> None:
        source = stream()
        try:
            peer = source._client.client(URL)
            peer.connection = SimpleNamespace(closed=False, send_str=AsyncMock(), close=AsyncMock())
            await peer.send(SUB)
            push(peer, message)
            assert peer.error and not source._client.orderbooks
        finally:
            await source.close()

    asyncio.run(run())


def test_no_fabricated_rest_timestamp_on_delay_or_gap() -> None:
    async def run() -> None:
        source = stream()
        pending = asyncio.get_running_loop().create_future()
        source.ws_timeout = 0.002
        source._client.fetch_order_book = AsyncMock()

        async def watch(symbol: str) -> Any:
            assert symbol == SYMBOL
            return await pending

        source._client.watch_order_book = watch
        try:
            with pytest.raises(BookPending):
                await source.book(SYMBOL, continuous=True)
            pending.set_exception(ConnectionError())
            with pytest.raises(ReadError):
                await source.book(SYMBOL, continuous=True)
            source._client.fetch_order_book.assert_not_awaited()
        finally:
            await source.close()

    asyncio.run(run())
