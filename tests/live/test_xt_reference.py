"""Pinned public XT trade frames, exact reference bounds and anonymous recovery."""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest

from grid.exchange.market_stream import PublicMarketStream
from grid.exchange.models import Failure, ReadError, map_market

S = "CAW/USDT"
RAW = "caw_usdt"
T = 1798512635905
GET = "https://sapi.xt.com/v4/public/trade/recent?limit=1&symbol=caw_usdt"


def stream() -> PublicMarketStream:
    market = map_market(
        dict(
            symbol=S,
            id=RAW,
            base="CAW",
            quote="USDT",
            baseId="caw",
            quoteId="usdt",
            active=True,
            type="spot",
            spot=True,
            contract=False,
            precision=dict(price="1e-11", amount="1000"),
        ),
        "xt",
        4,
        1,
        1,
    )
    return PublicMarketStream("xt", {S: market}, ws_timeout=0.01, clock=lambda: T)


def trade(**changes: Any) -> dict[str, Any]:
    return dict(
        dict(i="2123456789012345678", t=T - 10, p="0.00000004127", q="1000", b=True), **changes
    )


async def quiet(*args: Any) -> Any:
    return await asyncio.Future()


def test_pinned_watch_trades_uses_latest_exact_public_trade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        source = stream()
        client = source._client
        price = "12345678901234567890.12345678901"

        async def watch(url: str, key: str, request: dict[str, Any], *args: Any) -> Any:
            assert url == "wss://stream.xt.com/public" and key == "trade@caw_usdt::spot"
            assert set(request) == {"id", "method", "params"}
            assert request["params"] == ["trade@caw_usdt"] and request["method"] == "subscribe"
            results = []
            connection = SimpleNamespace(resolve=lambda rows, k: results.append((rows, k)))
            for data in (trade(s=RAW, p=price), trade(s=RAW, t=T - 20, i=1234)):
                client.handle_trade(
                    connection, dict(event="trade@caw_usdt", topic="trade", data=data)
                )
            assert results[-1][1] == key
            return results[-1][0]

        monkeypatch.setattr(client, "watch", watch)
        try:
            ref = await source.xt_reference(S, T, 100)
            assert ref == dict(kind="xt_limit_reference", price=price, timestamp=T - 10)
            assert not source.calls["direct"] and not source.calls["proxy"]
        finally:
            await source.close()

    asyncio.run(run())


def test_quiet_subscription_recovers_once_and_closes_http(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        source = stream()
        sessions = []

        async def chunks(size: int) -> AsyncIterator[bytes]:
            yield json.dumps(dict(rc=0, mc="SUCCESS", result=[trade()])).encode()

        @asynccontextmanager
        async def request(
            session: aiohttp.ClientSession, method: str, url: str, **kwargs: Any
        ) -> AsyncIterator[Any]:
            assert url == GET and method == "GET"
            assert not session.trust_env and dict(session.headers) == {"Connection": "close"}
            assert session.connector and session.connector.force_close
            assert kwargs == dict(proxy=None, allow_redirects=False, ssl=True)
            sessions.append(session)
            yield SimpleNamespace(status=200, content=SimpleNamespace(iter_chunked=chunks))

        monkeypatch.setattr(source._client, "watch_trades", quiet)
        monkeypatch.setattr(aiohttp.ClientSession, "request", request)
        try:
            ref = await source.xt_reference(S, T, 100)
            pending = source._pending_trades[S]
            ref["price"] = "9999"
            source.clock = lambda: T + 90
            assert await source.xt_reference(S, T + 90, 100) == dict(
                kind="xt_limit_reference", price="0.00000004127", timestamp=T - 10
            )
            assert len(sessions) == 1 and sessions[0].closed and source.calls["http_closed"] == 1
            assert source.calls["ws_xt_reference"] == source.calls["direct"] == 1
            assert not pending.done()
        finally:
            await source.close()
        assert pending.cancelled()

    asyncio.run(run())


def test_late_ws_wins_during_http_and_cleanup_is_awaited(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        source = stream()
        connecting = asyncio.Event()
        closed = asyncio.Event()

        async def watch(symbol: str) -> list[Any]:
            await connecting.wait()
            return [source._client.parse_trade(trade(s=RAW))]

        async def http(*args: Any) -> Any:
            connecting.set()
            try:
                await asyncio.Future()
            finally:
                await asyncio.sleep(0)
                closed.set()

        monkeypatch.setattr(source._client, "watch_trades", watch)
        monkeypatch.setattr(source, "_http", http)
        try:
            ref = await asyncio.wait_for(source.xt_reference(S, T, 100), 0.5)
            assert ref["timestamp"] == T - 10 and closed.is_set()
            assert not source._pending_trades
        finally:
            await source.close()

    asyncio.run(run())


def test_newer_trade_must_resolve_a_same_timestamp_price_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        source = stream()
        first = trade(s=RAW)
        second = trade(s=RAW, i=123, p="0.00000004128")
        page = [first, second]

        async def watch(symbol: str) -> list[Any]:
            return [source._client.parse_trade(item) for item in page]

        async def http(*args: Any) -> Any:
            return dict(rc=0, mc="SUCCESS", result=[first])

        monkeypatch.setattr(source._client, "watch_trades", watch)
        monkeypatch.setattr(source, "_http", http)
        try:
            with pytest.raises(ReadError, match="MALFORMED"):
                await source.xt_reference(S, T, 100)
            page = [trade(s=RAW, i=124, t=T)]
            assert (await source.xt_reference(S, T, 100))["timestamp"] == T
        finally:
            await source.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "bad",
    [
        dict(s="btc_usdt"),
        dict(t=T - 101),
        dict(t=T + 1),
        dict(t=True),
        dict(t=None),
        dict(p="0.000000041279"),
        dict(p=1.0),
        dict(p="0"),
        dict(q="0"),
        dict(i=None),
    ],
)
def test_bad_ws_and_rest_never_produce_a_reference(
    monkeypatch: pytest.MonkeyPatch, bad: dict[str, Any]
) -> None:
    async def run() -> None:
        source = stream()

        async def watch(symbol: str) -> list[Any]:
            return [source._client.parse_trade(dict({"s": RAW}, **trade(**bad)))]

        async def http(url: str, method: str, proxy: str | None) -> Any:
            assert url == GET and method == "GET" and proxy is None
            return dict(rc=0, mc="SUCCESS", result=[trade(**bad)])

        monkeypatch.setattr(source._client, "watch_trades", watch)
        monkeypatch.setattr(source, "_http", http)
        try:
            with pytest.raises(ReadError):
                await source.xt_reference(S, T, 100)
            assert source.calls["direct"] == 1
        finally:
            await source.close()

    asyncio.run(run())


def test_never_rewind_to_fit_an_older_book_or_replay_a_conflicting_price(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        source = stream()
        client = source._client
        event = trade(s=RAW, t=T)

        async def watch(symbol: str) -> list[Any]:
            return [client.parse_trade(event)]

        async def http(*args: Any) -> Any:
            return dict(rc=0, mc="SUCCESS", result=[event])

        monkeypatch.setattr(client, "watch_trades", watch)
        monkeypatch.setattr(source, "_http", http)
        try:
            with pytest.raises(ReadError, match="STALE"):
                await source.xt_reference(S, T - 1, 100)
            assert not source.calls["direct"]
            assert (await source.xt_reference(S, T, 100))["timestamp"] == T
            for stamp in (T - 1, T):
                event = trade(s=RAW, t=stamp, p="0.00000005127")
                with pytest.raises(ReadError):
                    await source.xt_reference(S, T, 100)
        finally:
            await source.close()

    asyncio.run(run())


def test_no_unapproved_requests_or_retry_on_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        source = stream()

        async def denied(*args: Any) -> None:
            raise ReadError(Failure.RATE_LIMIT)

        monkeypatch.setattr(source._client, "watch_trades", denied)
        try:
            for url in (
                GET.replace("limit=1", "limit=2"),
                GET.replace(RAW, "btc_usdt"),
                GET.replace("recent", "history"),
                GET + "&limit=1",
                GET + "&apiKey=forbidden",
            ):
                with pytest.raises(ReadError):
                    await source._fetch(url)
            for symbol, ts in ((S, T + 1), (S, T - 101), ("BTC/USDT", T)):
                with pytest.raises(ReadError):
                    await source.xt_reference(symbol, ts, 100)
            assert not source.calls
            with pytest.raises(ReadError, match="RATE_LIMIT"):
                await source.xt_reference(S, T, 100)
            source._client.apiKey = "forbidden"
            with pytest.raises(ReadError, match="POLICY"):
                await source.xt_reference(S, T, 100)
            assert not source.calls["direct"] and not source.calls["proxy"]
        finally:
            await source.close()

    asyncio.run(run())
