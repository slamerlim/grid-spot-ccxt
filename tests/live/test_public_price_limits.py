"""Socket-denied public OKX, KuCoin and XT reference ingestion through pinned CCXT."""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import aiohttp
import ccxt.pro as ccxt  # type: ignore[import-untyped]
import pytest

from grid.exchange import price_limits
from grid.exchange.market_stream import PublicMarketStream
from grid.exchange.models import Failure, ReadError, map_market
from grid.live.feed import stream_event
from tests.live import test_xt_reference as xt

type Row = dict[str, Any]
T = 1798512635905
S = "BTC/USDT"
MID = "BTC-USDT"
ARG = dict(channel="price-limit", instId=MID)
PROXY = "http://proxy.invalid:8080"
UPPER = "110.01234567890123456789"
LOWER = "90.98765432109876543210"
OKX = "https://www.okx.com/api/v5/public/price-limit?instId=BTC-USDT"
KUCOIN = "https://api.kucoin.com/api/ua/v2/market/ticker?tradeType=SPOT"


def source(venue: str) -> PublicMarketStream:
    markets = {}
    for base in ("BTC", "ETH"):
        symbol = base + "/USDT"
        markets[symbol] = map_market(
            dict(
                symbol=symbol,
                id=base + "-USDT",
                base=base,
                quote="USDT",
                baseId=base,
                quoteId="USDT",
                active=True,
                type="spot",
                spot=True,
                contract=False,
                precision=dict(price="0.01", amount="0.00001"),
            ),
            venue,
            4,
            1,
            1,
        )
    stream = PublicMarketStream(venue, markets, proxies=(PROXY,), clock=lambda: T, ws_timeout=0.01)
    stream.reference_kinds = {key: venue + "_spot_limits" for key in markets}
    return stream


async def book(symbol: str) -> Row:
    return dict(symbol=symbol, timestamp=T, bids=[["99", "1"]], asks=[["101", "2"]])


def okx(**changes: Any) -> Row:
    data = dict(
        instId=MID, instType="SPOT", enabled=True, buyLmt=UPPER, sellLmt=LOWER, ts=str(T - 1)
    )
    return dict(data=[dict(data, **changes)])


def kucoin(*rows: Row, stamp: int = T - 1) -> Row:
    return dict(
        code="200000", data=dict(tradeType="SPOT", ts=stamp * 1_000_000 + 999999, list=list(rows))
    )


def ticker(symbol: str, **changes: Any) -> Row:
    return dict(dict(symbol=symbol, buyLimit=UPPER, sellLimit=LOWER), **changes)


async def event(stream: PublicMarketStream, symbol: str = S) -> Row:
    return await stream_event(stream, stream.markets[symbol], stream.clock, 100)


async def finish_get(stream: PublicMarketStream) -> None:
    assert stream.bands is not None
    jobs = [task for key, task in stream.bands._pending.items() if key.startswith("get:")]
    assert len(jobs) == 1
    await asyncio.wait_for(jobs[0], 2)


def test_okx_pinned_ws_channel_routes_only_the_target_and_preserves_exact_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        stream = source("okx")
        client = stream._client
        received: list[tuple[Row, str]] = []

        async def watch(url: str, key: str, frame: Row, subscription: str) -> Row:
            assert url == "wss://ws.okx.com:443/ws/v5/public"
            assert key == subscription == "price-limit:BTC-USDT"
            assert frame == dict(op="subscribe", args=[ARG])
            peer = SimpleNamespace(resolve=lambda msg, k: received.append((msg, k)))
            client.handle_message(peer, dict(event="subscribe", arg=ARG))
            client.handle_message(peer, dict(arg=dict(ARG, instId="BTC-USDC"), **okx()))
            assert not received
            client.handle_message(peer, "pong")
            assert peer.lastPong
            client.handle_message(peer, dict(arg=ARG, **okx()))
            assert len(received) == 1 and received[0][1] == key
            return dict(received[0][0])

        monkeypatch.setattr(client, "watch", watch)
        monkeypatch.setattr(client, "watch_order_book", book)
        try:
            assert stream.bands is not None
            # Both readers may wake on the same SDK future. Only one may retire it.
            first, second = await asyncio.gather(
                stream.bands.reference(S, T, 100), stream.bands.reference(S, T, 100)
            )
            assert len(received) == stream.calls["ws_spot_limits"] == 1
            monkeypatch.setattr(client, "watch", xt.quiet)
            item = await event(stream)
            assert (
                first
                == second
                == item["reference"]
                == dict(kind="okx_spot_limits", timestamp=T - 1, buy_max=UPPER, sell_min=LOWER)
            )
            item["reference"]["buy_max"] = "999"
            assert await stream.bands.reference(S, T - 2, 100) is None
            ref = await stream.bands.reference(S, T, 100)
            assert ref and ref["buy_max"] == UPPER
            assert not stream.calls["resync_spot_limits"]
        finally:
            await stream.close()

    asyncio.run(run())


@pytest.mark.parametrize(("venue", "cancel"), [("okx", False), ("kucoin", False), ("okx", True)])
def test_background_get_is_anonymous_deduplicated_and_closed(
    monkeypatch: pytest.MonkeyPatch, venue: str, cancel: bool
) -> None:
    async def run() -> None:
        stream = source(venue)
        monkeypatch.setattr(stream._client, "watch_order_book", book)
        monkeypatch.setattr(stream._client, "watch", xt.quiet)
        sessions: list[aiohttp.ClientSession] = []
        connectors: list[aiohttp.BaseConnector] = []
        entered, release = asyncio.Event(), asyncio.Event()
        snapshot = (
            dict(code="0", **okx())
            if venue == "okx"
            else kucoin(ticker(MID), ticker("ETH-USDT", buyLimit="301"))
        )

        async def chunks(size: int) -> AsyncIterator[bytes]:
            yield json.dumps(snapshot).encode()

        @asynccontextmanager
        async def request(
            session: aiohttp.ClientSession, method: str, url: str, **kwargs: Any
        ) -> AsyncIterator[Any]:
            assert method == "GET" and url == (OKX if venue == "okx" else KUCOIN)
            assert kwargs == dict(
                proxy=PROXY if venue == "okx" else None, ssl=True, allow_redirects=False
            )
            assert not session.trust_env and dict(session.headers) == {"Connection": "close"}
            assert session.connector and session.connector.force_close
            sessions.append(session)
            connectors.append(session.connector)
            entered.set()
            await release.wait()
            yield SimpleNamespace(status=200, content=SimpleNamespace(iter_chunked=chunks))

        monkeypatch.setattr(aiohttp.ClientSession, "request", request)
        try:
            assert "reference" not in await event(stream)
            await asyncio.wait_for(entered.wait(), 1)
            assert "reference" not in await event(stream)
            if not cancel:
                release.set()
                await finish_get(stream)
                assert (await event(stream))["reference"] == dict(
                    kind=venue + "_spot_limits", buy_max=UPPER, sell_min=LOWER, timestamp=T - 1
                )
                if venue == "kucoin":
                    assert (await event(stream, "ETH/USDT"))["reference"]["buy_max"] == "301"
                    assert not stream.calls["ws_spot_limits"]
            assert stream.calls["resync_spot_limits"] == 1
        finally:
            await stream.close()
        assert len(sessions) == len(connectors) == 1 and sessions[0].closed and connectors[0].closed
        assert stream.calls["http_closed"] == 1
        assert stream.bands and not stream.bands._pending

    asyncio.run(run())


def test_okx_concurrent_readers_do_not_retry_a_refused_watch_over_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        stream = source("okx")
        assert stream.bands

        async def refused(*args: Any) -> None:
            raise ccxt.RateLimitExceeded()

        monkeypatch.setattr(stream._client, "watch", refused)
        monkeypatch.setattr(stream, "_http", xt.quiet)
        try:
            refs = await asyncio.gather(
                stream.bands.reference(S, T, 100), stream.bands.reference(S, T, 100)
            )
            assert all(ref is None for ref in refs)
            assert stream.calls["ws_spot_limits"] == stream.calls["ws_spot_limits_refused"] == 1
            assert not stream.bands._pending and not stream.calls["resync_spot_limits"]
        finally:
            await stream.close()

    asyncio.run(run())


@pytest.mark.parametrize("conflicting", [False, True])
def test_okx_delayed_get_cannot_replace_or_reenable_disputed_ws_prices(
    monkeypatch: pytest.MonkeyPatch, conflicting: bool
) -> None:
    async def run() -> None:
        stream = source("okx")
        assert stream.bands
        client = stream._client
        entered, release = asyncio.Event(), asyncio.Event()
        peer = SimpleNamespace(resolve=lambda *_: None)

        async def http(*args: Any) -> Row:
            entered.set()
            await release.wait()
            stamp = T - 1 if conflicting else T - 2
            return dict(code="0", **okx(ts=str(stamp), buyLmt="115"))

        def publish(stamp: int) -> None:
            client.handle_message(peer, dict(arg=ARG, **okx(ts=str(stamp))))

        monkeypatch.setattr(client, "watch_order_book", book)
        monkeypatch.setattr(client, "watch", xt.quiet)
        monkeypatch.setattr(stream, "_http", http)
        try:
            assert "reference" not in await event(stream)
            await asyncio.wait_for(entered.wait(), 1)
            stream.bands._retry = float("inf")
            publish(T - 1)
            first = (await event(stream))["reference"]
            release.set()
            await finish_get(stream)
            assert stream.bands.changed(S, first) is conflicting
            if conflicting:
                for stamp in (T - 1, T - 2):
                    publish(stamp)
                    assert "reference" not in await event(stream)
            else:
                assert (await event(stream))["reference"] == first
            publish(T)
            assert (await event(stream))["reference"] == dict(first, timestamp=T)
            stream.clock = lambda: T + 101
            assert await stream.bands.reference(S, T + 101, 100) is None
        finally:
            await stream.close()

    asyncio.run(run())


def test_error_envelopes_or_inexact_venue_clocks_cannot_grant_limits() -> None:
    for error in (dict(event="error"), dict(code="60012")):
        with pytest.raises(ReadError):
            price_limits.okx_band(dict(arg=ARG, **error, **okx()), MID, ws=True)
    page = kucoin(ticker(MID))
    for stamp in (T, T * 1_000_000.0, str(T * 1_000_000), True):
        page["data"]["ts"] = stamp
        with pytest.raises(ReadError):
            price_limits.kucoin_bands(page, {MID})


@pytest.mark.parametrize(
    "change",
    [
        dict(enabled=False),
        dict(enabled=1),
        dict(instId="ETH-USDT"),
        dict(instType="SWAP"),
        dict(ts=T),
        dict(ts="123"),
        dict(buyLmt=110.5),
        dict(sellLmt="NaN"),
        dict(buyLmt="1e3"),
        dict(sellLmt="0"),
        dict(buyLmt="1"),
    ],
)
def test_okx_malformed_or_disabled_rows_cannot_grant_limits(change: Row) -> None:
    for ws, envelope in ((True, dict(arg=ARG)), (False, dict(code="0"))):
        with pytest.raises(ReadError):
            price_limits.okx_band(dict(envelope, **okx(**change)), MID, ws=ws)


def test_kucoin_refresh_omissions_and_duplicate_ids_retire_only_affected_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        stream = source("kucoin")
        assert stream.bands is not None
        monkeypatch.setattr(stream._client, "watch_order_book", book)
        page = kucoin(ticker(MID), ticker("ETH-USDT"), stamp=T - 5)

        async def http(*args: Any) -> Row:
            return page

        monkeypatch.setattr(stream, "_http", http)
        try:
            await event(stream)
            await finish_get(stream)
            assert "reference" in await event(stream)
            for index, bad in enumerate(
                ([ticker(MID), ticker(MID)], [ticker(MID, buyLimit=1.1)], []), start=1
            ):
                stream.bands._retry = 0
                page = kucoin(*bad, ticker("ETH-USDT"), stamp=T - 5 + index)
                await event(stream)
                await finish_get(stream)
                assert "reference" not in await event(stream)
                assert (await event(stream, "ETH/USDT"))["reference"]["timestamp"] == T - 5 + index
            stream.bands._retry = 0
            page["data"]["tradeType"] = "FUTURES"
            await event(stream)
            await finish_get(stream)
            assert "reference" not in await event(stream, "ETH/USDT")
        finally:
            await stream.close()

    asyncio.run(run())


@pytest.mark.parametrize("venue", ["okx", "kucoin"])
def test_price_routes_refuse_credentials_query_expansion_and_bad_methods(venue: str) -> None:
    async def run() -> None:
        stream = source(venue)
        url = OKX if venue == "okx" else KUCOIN
        try:
            wrong = (
                OKX.replace(MID, "BTC-USDC")
                if venue == "okx"
                else KUCOIN.replace("SPOT", "FUTURES")
            )
            for target in (
                wrong,
                url + "&apiKey=forbidden",
                url + "#secret",
                url.replace("https:", "http:"),
            ):
                with pytest.raises(ReadError):
                    await stream._fetch(target)
            for kwargs in (
                dict(method="POST"),
                dict(headers={"Authorization": "forbidden"}),
                dict(body="{}"),
            ):
                with pytest.raises(ReadError):
                    await stream._fetch(url, **kwargs)
            stream._client.secret = "forbidden"
            assert stream.bands
            with pytest.raises(ReadError, match="POLICY"):
                await stream.bands.reference(S, T, 100)
            assert not stream.calls
        finally:
            await stream.close()

    asyncio.run(run())


def test_xt_stream_event_attaches_trade_time_and_never_substitutes_a_midpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        stream = xt.stream()
        stream.reference_kinds = {xt.S: "xt_limit_reference"}
        monkeypatch.setattr(stream._client, "watch_order_book", book)

        async def trades(symbol: str) -> list[Row]:
            assert symbol == xt.S
            return [stream._client.parse_trade(xt.trade(s=xt.RAW))]

        async def blocked(symbol: str) -> None:
            raise ReadError(Failure.RATE_LIMIT)

        monkeypatch.setattr(stream._client, "watch_trades", trades)
        try:
            first = await event(stream, xt.S)
            assert first["reference"] == dict(
                kind="xt_limit_reference", price="0.00000004127", timestamp=T - 10
            )
            monkeypatch.setattr(stream._client, "watch_trades", blocked)
            later = await event(stream, xt.S)
            assert later["bids"] == first["bids"] and "reference" not in later
        finally:
            await stream.close()

    asyncio.run(run())
