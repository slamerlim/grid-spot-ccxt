"""Socket-denied tests for XT's fi/i bridge across a guarded CCXT depth snapshot."""

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from grid.exchange.market_stream import PublicMarketStream
from grid.exchange.models import ReadError
from tests.live.test_xt_reference import RAW, S, T
from tests.live.test_xt_reference import stream as xt_stream

type Row = dict[str, Any]
EVENT = "depth_update@" + RAW
GET = "https://sapi.xt.com/v4/public/depth?limit=500&symbol=" + RAW


def stream() -> PublicMarketStream:
    result = xt_stream()
    # Replay intercepted requests without the SDK's one-second sleep per snapshot.
    result._client.throttle = AsyncMock()
    return result


def delta(**fields: Any) -> Row:
    row = dict(s=RAW, t=T - 4, fi=104, i=108, b=[["99", "0"], ["98", "8"]])
    return dict(event=EVENT, topic="depth_update", data=dict(row, **fields))


def snapshot(**fields: Any) -> Row:
    row = dict(
        symbol=RAW, timestamp=T - 8, lastUpdateId=105, asks=[["101", "4"]], bids=[["99", "3"]]
    )
    return dict(rc=0, mc="SUCCESS", result=dict(row, **fields))


def test_pinned_watch_bootstrap_overlap_gap_and_recovery(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        source = stream()
        c = source._client
        updates = iter(
            (
                delta(fi=100, i=104, t=T - 10, b=[["99", "12"]]),
                delta(fi=109, i=110, t=T - 2, b=[["98.000000000000001", "4"]]),
                delta(fi=110, i=111, t=T - 1),  # Overlap is illegal after the bridge.
                delta(fi=116, i=116, t=T),  # Missing 115 following the replacement snapshot.
                delta(fi=117, i=118, t=T),
            )
        )
        received: list[Any] = []
        peer = SimpleNamespace(
            resolve=lambda ob, key: received.append(ob),
            reject=lambda exc, key: received.append(exc),
        )

        async def watch(url: str, key: str, request: Row, *args: Any) -> Any:
            assert url == "wss://stream.xt.com/public" and key == EVENT + "::spot"
            assert request["params"] == [EVENT] and request["method"] == "subscribe"
            received.clear()
            c.handle_message(peer, next(updates))
            assert len(received) == 1
            if isinstance(received[0], Exception):
                raise received[0]
            return received[0]

        replies = iter(
            (
                snapshot(),
                snapshot(lastUpdateId=114, timestamp=T - 1),
                snapshot(lastUpdateId=116, timestamp=T),
            )
        )

        async def http(url: str, method: str, proxy: str | None) -> Row:
            assert url == GET and method == "GET" and proxy is None
            page = next(replies)
            if page["result"]["lastUpdateId"] == 105:
                c.handle_message(peer, delta())  # Arrives during the first snapshot.
            return page

        monkeypatch.setattr(c, "watch", watch)
        monkeypatch.setattr(source, "_http", http)
        try:
            initial = await source.book(S, continuous=True)
            assert initial["bids"] == [["98", "8"]] and initial["timestamp"] == T - 4
            updated = await source.book(S, continuous=True)
            assert updated["bids"][0] == ["98.000000000000001", "4"]
            assert source.calls["direct"] == 1
            for nonce in (114, 116):
                replaced = await source.book(S, continuous=True)
                assert replaced["bids"] == [["99", "3"]]
                assert c.orderbooks[S]["nonce"] == nonce
            assert (await source.book(S, continuous=True))["bids"] == [["98", "8"]]
            assert source.calls["xt_depth_invalid"] == 2
            assert source.calls["resync_book"] == source.calls["direct"] == 3
        finally:
            await source.close()

    asyncio.run(run())


def test_invalid_snapshot_or_buffered_gap_never_seeds_a_book(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        source = stream()
        c = source._client
        peer = SimpleNamespace(reject=lambda *_: None)
        response = snapshot()

        async def http(*args: Any) -> Row:
            return response

        monkeypatch.setattr(source, "_http", http)
        try:
            c.handle_message(peer, delta(fi=107))
            with pytest.raises(ReadError):
                await c.fetch_order_book(S, 20)
            assert S not in c.orderbooks
            for page in (
                snapshot(lastUpdateId=True),
                snapshot(timestamp=T + 1),
                snapshot(symbol="btc_usdt"),
                snapshot(asks=[["99", "2"]]),
                snapshot(bids=[["99", "2"], ["99.0", "7"]]),
            ):
                response = page
                with pytest.raises(ReadError):
                    await c.fetch_order_book(S, 20)
                assert S not in c.orderbooks
        finally:
            await source.close()

    asyncio.run(run())


def test_invalid_ws_frame_poisons_unconsumed_book_and_blocks_older_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        source = stream()
        c = source._client
        refused = []
        peer = SimpleNamespace(reject=lambda exc, key: refused.append(key))
        response = snapshot()

        async def http(*args: Any) -> Row:
            return response

        monkeypatch.setattr(source, "_http", http)
        try:
            for frame in (
                delta(fi=None),
                delta(t=T - 9),
                delta(t=T + 1),
                delta(s="btc_usdt"),
                delta(b=[["99", 1.1]]),
                delta(b=[["99", "1"], ["99.0", "2"]]),
                delta(a=[["96", "1"]]),
            ):
                await c.fetch_order_book(S)
                pending = c.orderbooks[S]
                c.handle_message(peer, frame)
                assert refused.pop() == EVENT + "::spot"
                assert S not in c.orderbooks and pending["timestamp"] is None
            response = snapshot(lastUpdateId=104)
            with pytest.raises(ReadError):
                await c.fetch_order_book(S)
        finally:
            await source.close()

    asyncio.run(run())


def test_recovery_cannot_reuse_an_old_snapshot_or_publish_an_unobserved_tail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        source = stream()
        c = source._client
        peer = SimpleNamespace(reject=lambda *_: None)
        response = snapshot()

        async def http(*args: Any) -> Row:
            return response

        monkeypatch.setattr(source, "_http", http)
        try:
            await c.fetch_order_book(S)
            c.handle_message(peer, delta(fi=108, i=109))
            with pytest.raises(ReadError):
                await c.fetch_order_book(S)  # Old nonce still predates the missing delta.
            asks = [[str(p), "1"] for p in range(101, 601)]
            response = snapshot(asks=asks, lastUpdateId=109)
            await c.fetch_order_book(S)
            # A newly seen high ask cannot fill in the missing levels after 600.
            deletions = [[p, "0"] for p, _ in asks[:401]]
            c.handle_message(peer, delta(fi=110, i=520, a=deletions + [["800", "1"]]))
            assert S not in c.orderbooks and source.calls["xt_depth_invalid"] == 2
        finally:
            await source.close()

    asyncio.run(run())
