"""Socket-free checks of the pinned public candle adapters and route boundaries."""

import asyncio
import ssl
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any
from unittest.mock import Mock
from urllib.parse import parse_qsl, urlsplit

import aiohttp
import pytest

from grid.exchange import public_routes
from grid.exchange.market_stream import MINUTE_PAGE, PublicMarketStream, minute_page_size
from grid.exchange.models import Failure, ReadError
from tests.live.test_live_connections import source
from tests.live.test_supervision import VENUES

M = 60_000
END = 1_700_000_040_000
SYMBOL = "COIN/USDT"
OPEN = "101.000000000000000001"


def _reply(venue: str, at: int) -> Any:
    # Feed the pinned CCXT parser at the raw HTTP boundary, prior to normalization.
    t, sec = str(at), str(at // 1000)
    h, low, c, v = "103", "97", "98", "1"
    if venue == "okx":
        return dict(code="0", msg="", data=[[t, OPEN, h, low, c, v, v, v, "1"]])
    if venue == "htx":
        return dict(status="ok", data=[dict(id=sec, open=OPEN, high=h, low=low, close=c, amount=v)])
    if venue == "gate":
        return [[sec, v, c, h, low, OPEN, v, "true"]]
    if venue == "xt":
        return dict(rc=0, mc="SUCCESS", result=[dict(t=t, o=OPEN, h=h, l=low, c=c, q=v)])
    if venue == "bingx":
        return dict(code=0, msg="", data=[[t, OPEN, h, low, c, v]])
    if venue == "kucoin":
        return dict(code="200000", data=[[sec, OPEN, c, h, low, v, v]])
    assert venue == "bitfinex"
    return [[at, OPEN, c, h, low, v]]


@pytest.mark.parametrize("venue", VENUES)
def test_ccxt_minute_requests_active_spot_usdt_only(
    monkeypatch: pytest.MonkeyPatch, venue: str
) -> None:
    async def run() -> None:
        s = source(venue)
        m = s.markets[SYMBOL]
        ref = replace(m, symbol="COIN/BTC", raw_id="COINBTC", quote="BTC", quote_id="BTC")
        with pytest.raises(ValueError):
            PublicMarketStream(venue, {ref.symbol: ref})
        with pytest.raises(ValueError):
            PublicMarketStream(venue, {SYMBOL: replace(m, active=False)})
        s.clock = lambda: END
        calls = []

        async def http(url: str, method: str, proxy: str | None) -> Any:
            assert method == "GET" and (proxy is None) == (venue in ("kucoin", "bingx", "xt"))
            assert "1m" in url and "never-transmit" not in url
            calls.append(url)
            return _reply(venue, END - M)

        monkeypatch.setattr(s, "_http", http)
        monkeypatch.setattr(s._client, "milliseconds", lambda: END)
        try:
            assert await s.minutes(SYMBOL, END - M, backfill=True) == [
                [END - M, OPEN, "103", "97", "98"]
            ]
            assert await s.latest_close(SYMBOL, END) == END
            assert "COINUSDT" in calls[0] and "COINUSDT" in calls[1]
            assert not s.calls["ws_minutes"]
            assert s.calls["direct"] == (2 if venue in ("bingx", "kucoin", "xt") else 0)
            with pytest.raises(ReadError):
                await s.book(ref.symbol)
            with pytest.raises(ReadError):
                await s.minutes(ref.symbol, END - M)
            with pytest.raises(ReadError):
                await s.latest_close(ref.symbol, END)
            with pytest.raises(ReadError):
                await s._fetch(calls[0].replace("COINUSDT", "COINBTC"))
            with pytest.raises(ReadError):
                await s._fetch(calls[0] + "&apiKey=forbidden")
            s._client.apiKey = "forbidden"
            with pytest.raises(ReadError):
                await s.minutes(SYMBOL, END - M)
            assert len(calls) == 2
        finally:
            await s.close()

    asyncio.run(run())


def _minute(t: int) -> list[Any]:
    return [t, "10", "12", "9", "11"]


@pytest.mark.parametrize("venue", VENUES)
def test_full_page_then_short_historical_gap_on_pinned_sdk(
    monkeypatch: pytest.MonkeyPatch, venue: str
) -> None:
    async def run() -> None:
        s = source(venue)
        s.clock = lambda: END
        monkeypatch.setattr(s._client, "milliseconds", s.clock)
        cap = minute_page_size(venue)
        assert cap == min(1000, s._client.features["spot"]["fetchOHLCV"]["limit"])
        begin = END - 30 * 1440 * M
        queries: list[dict[str, str]] = []

        async def http(url: str, method: str, proxy: str | None) -> Any:
            assert method == "GET" and (proxy is None) == (venue in ("kucoin", "bingx", "xt"))
            queries.append(dict(parse_qsl(urlsplit(url).query)))
            key = "result" if venue == "xt" else "data"
            reply = _reply(venue, begin)
            rows = reply[key] if isinstance(reply, dict) else reply
            for t in range(begin + M, end, M):
                item = _reply(venue, t)
                rows.extend(item[key] if isinstance(item, dict) else item)
            if venue == "xt":
                # On XT the truncated endTime minute is excluded, even for
                # a one-candle repair. Exercise the actual SDK query here.
                stop = int(queries[-1]["endTime"]) // M * M
                rows[:] = [r for r in rows if int(r["t"]) < stop]
            rows.reverse()
            return reply

        monkeypatch.setattr(s, "_http", http)
        try:
            # The first bounded request covers a full page. Only the last
            # missing minute before previously stored history remains.
            cutoff = begin + (cap + 1) * M
            for size in (cap, 1):
                end = begin + size * M
                page = await s.minutes(SYMBOL, begin, until_ms=cutoff + 5)
                assert page == [[t, OPEN, "103", "97", "98"] for t in range(begin, end, M)]
                q = queries[-1]
                if venue in ("htx", "gate"):
                    assert q["from"] == str(begin // 1000)
                    if venue == "gate":
                        assert "limit" not in q
                        assert q["to"] == str(min(end - 1, begin + (cap - 1) * M) // 1000)
                    else:
                        assert q["size"] == str(size) and q["to"] == str((end - 1) // 1000)
                elif venue == "kucoin":
                    assert q["startAt"] == str(begin // 1000) and q["endAt"] == str(
                        (end - 1) // 1000
                    )
                else:
                    first, last = {
                        "okx": ("before", "after"),
                        "bitfinex": ("start", "end"),
                    }.get(venue, ("startTime", "endTime"))
                    assert q[first] == str(begin - int(venue in ("okx", "bingx")))
                    assert q[last] == str(end if venue == "xt" else end - 1)
                    assert q["limit"] == str(size)
                begin = end
            assert await s.minutes(SYMBOL, begin, until_ms=begin) == []
            with pytest.raises(ValueError):
                await s.minutes(SYMBOL, begin, until_ms=begin - M)
            route = "direct" if venue in ("bingx", "kucoin", "xt") else "proxy"
            assert len(queries) == s.calls[route] == 2
            assert not s.calls["ws_minutes"]
            assert s.calls["direct"] == (2 if venue in ("bingx", "kucoin", "xt") else 0)
        finally:
            await s.close()

    asyncio.run(run())


def test_ws_requires_complete_tail_rest_marks_only_bounded_gaps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        s = source()
        s.clock = lambda: END + 10
        first = END - 3 * M
        tail = [_minute(t) for t in range(first, END + M, M)]
        page = list(tail)

        async def ws(symbol: str, interval: str, since: int, limit: int) -> list[list[Any]]:
            assert (symbol, interval, since, limit) == (SYMBOL, "1m", first, MINUTE_PAGE)
            return list(reversed(tail))

        async def rest(*args: Any) -> list[list[Any]]:
            return page

        monkeypatch.setattr(s._client, "watch_ohlcv", ws)
        monkeypatch.setattr(s._client, "fetch_ohlcv", rest)
        try:
            assert await s.minutes(SYMBOL, first) == tail[:-1]
            assert "rest_minutes" not in s.calls
            del tail[1]
            assert await s.minutes(SYMBOL, first) == page[:-1]
            assert s.calls["resync_minutes"] == s.calls["rest_minutes"] == 1
            page = tail[:-1]
            assert await s.minutes(SYMBOL, first) == [page[0], [first + M], page[1]]
            assert await s.minutes(SYMBOL, END) == []
            assert s.calls["ws_minutes"] == 3
            page = [page[0]]
            assert await s.minutes(SYMBOL, first, backfill=True) == page
            for clipped in ([], [tail[1]], [_minute(END)], [_minute(END - 50 * M)]):
                page = clipped
                with pytest.raises(ReadError) as info:
                    await s.minutes(SYMBOL, first, backfill=True)
                assert info.value.failure == Failure.INCOMPLETE
        finally:
            await s.close()

    asyncio.run(run())


def test_backfill_bounds_incomplete_prefix_and_historical_cutoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        s = source()
        s.clock = lambda: END
        cap = minute_page_size(s.venue)
        first = END - (cap + 1) * M
        page = [_minute(first), _minute(first + M), _minute(first + 3 * M)]
        calls = []

        async def rest(*args: Any) -> list[list[Any]]:
            calls.append(args)
            return page

        monkeypatch.setattr(s._client, "fetch_ohlcv", rest)
        try:
            assert await s.minutes(SYMBOL, first) == page[:2]
            assert not s.calls["ws_minutes"]
            assert calls == [(SYMBOL, "1m", first, cap, {"until": first + cap * M - 1})]
            page = [_minute(t) for t in range(first, END, M)]
            with pytest.raises(ReadError) as oversize:
                await s.minutes(SYMBOL, first)
            assert oversize.value.failure == Failure.MALFORMED
            page = [_minute(END - 2 * M), _minute(END - M), _minute(first)]
            assert await s.latest_close(SYMBOL, END - M) == END - M
            page = [_minute(END - 30 * 86400000 - M), _minute(END)]
            assert await s.latest_close(SYMBOL, END) is None
            page = [[first, "10", "9", "5", "8"]]
            with pytest.raises(ReadError) as malformed:
                await s.minutes(SYMBOL, first)
            assert malformed.value.failure == Failure.MALFORMED
            with pytest.raises(ValueError):
                await s.minutes(SYMBOL, first + 1)
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "error",
    [
        ssl.SSLError(),
        aiohttp.ServerFingerprintMismatch(b"expected", b"actual", "test.invalid", 443),
        aiohttp.ClientHttpProxyError(Mock(), (), status=403),
        aiohttp.ClientHttpProxyError(Mock(), (), status=429),
        ReadError(Failure.RATE_LIMIT),
        ValueError(),
    ],
)
def test_no_direct_request_on_policy_or_remote_failure(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    async def run() -> None:
        s = source()
        s.clock = lambda: END

        async def fail(*args: Any) -> None:
            raise error

        monkeypatch.setattr(s, "_http", fail)
        try:
            with pytest.raises(ReadError):
                await s.minutes(SYMBOL, END - M, backfill=True)
            assert s.calls["proxy"] == 1 and s.calls["direct"] == 0
        finally:
            await s.close()

    asyncio.run(run())


def test_attempt_cleanup_before_direct_fallback_and_on_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        s = source()
        s.clock = lambda: END
        sessions: list[aiohttp.ClientSession] = []
        connectors: list[aiohttp.BaseConnector] = []
        arrived = asyncio.Event()
        proxy = "socks5://test:unused@proxy.invalid:8000"
        monkeypatch.setattr(public_routes, "next_proxy", lambda _: proxy)

        @asynccontextmanager
        async def request(
            session: aiohttp.ClientSession, method: str, url: str, **kwargs: Any
        ) -> AsyncIterator[Any]:
            assert all(x.closed for x in sessions) and all(x.closed for x in connectors)
            assert not session.trust_env and session.headers["Connection"] == "close"
            assert kwargs == dict(proxy=None, allow_redirects=False, ssl=True)
            assert "unused" not in url and method == "GET"
            sessions.append(session)
            assert session.connector is not None
            connectors.append(session.connector)
            if len(sessions) == 1:
                raise ConnectionError(proxy)
            if len(sessions) == 2:
                raise TimeoutError(proxy)
            arrived.set()
            await asyncio.Future()
            yield None

        monkeypatch.setattr(aiohttp.ClientSession, "request", request)
        try:
            with pytest.raises(ReadError) as error:
                await s.minutes(SYMBOL, END - M, backfill=True)
            assert error.value.failure == Failure.UNAVAILABLE
            assert "unused" not in str(error.value)
            assert s.calls["proxy"] == s.calls["direct"] == 1
            task = asyncio.create_task(s.minutes(SYMBOL, END - M, backfill=True))
            await asyncio.wait_for(arrived.wait(), 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert all(x.closed for x in sessions) and all(x.closed for x in connectors)
            assert s.calls["http_closed"] == len(sessions) == 3
        finally:
            await s.close()

    asyncio.run(run())


def test_sparse_history_shortens_stalled_page_without_inventing_tail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        s = source("bitfinex")
        s.clock = lambda: END
        cap = minute_page_size(s.venue)
        first = END - (cap + 2) * M
        # Missing timestamps from a real Bitfinex BTC/USDT 1,000-minute
        # window. Only timestamps matter. All prices here are invented.
        gaps = {1, 2, 10, 17, 52, 984, 985, 991, 995, 997, 999}
        raw = [_minute(first + i * M) for i in range(cap) if i not in gaps]
        calls = []

        async def rest(symbol: str, since: int, end: int) -> list[list[Any]]:
            calls.append((since, end))
            return [r for r in raw if since <= r[0] < end]

        monkeypatch.setattr(s, "_rest_minutes", rest)
        try:
            with pytest.raises(ReadError, match=Failure.INCOMPLETE):
                await s.minutes(SYMBOL, first + M, backfill=True)
            result = await s.minutes(SYMBOL, first + M, backfill=True, anchor_floor_ms=first)
            assert calls[1:] == [(first, first + cap * M), (first, first + (cap - 1) * M)]
            assert len(result) == cap - 2
            assert [r for r in result if len(r) == 5] == raw[1:]
            assert {r[0] for r in result if len(r) == 1} == {first + i * M for i in gaps - {999}}
            assert result[-1][0] + M == first + 999 * M
            assert s.calls["sparse_recheck"] == 1
            # A listing epoch between the anchor and the cursor disallows it.
            with pytest.raises(ReadError, match=Failure.INCOMPLETE):
                await s.minutes(SYMBOL, first + M, backfill=True, anchor_floor_ms=first + 1)
            assert calls[-1][0] == first + M
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("case", ["pending", "revision", "clipped", "policy", "valid"])
def test_sparse_recheck_requires_consistent_closed_rows(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    from grid.exchange.market_stream import _UNCONFIRMED

    async def run() -> None:
        s = source()
        s.clock = lambda: END
        first = END - 10 * M
        calls = []

        async def rest(symbol: str, since: int, end: int) -> list[list[Any]]:
            calls.append((since, end))
            page = [_minute(first), _minute(first + 2 * M)]
            if len(calls) == 2:
                if case == "pending":
                    page[-1].append(_UNCONFIRMED)
                elif case == "revision":
                    page[0][1] = "10.1"
                elif case == "clipped":
                    page.pop()
                elif case == "policy":
                    raise ReadError(Failure.POLICY)
            return page

        monkeypatch.setattr(s, "_rest_minutes", rest)
        try:
            if case == "valid":
                assert await s.minutes(SYMBOL, first, backfill=True) == [
                    _minute(first),
                    [first + M],
                    _minute(first + 2 * M),
                ]
            else:
                with pytest.raises(ReadError) as error:
                    await s.minutes(SYMBOL, first, backfill=True)
                assert error.value.failure == (
                    Failure.POLICY if case == "policy" else Failure.INCOMPLETE
                )
            assert calls == [(first, END), (first, first + 3 * M)]
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("venue", ["bingx", "kucoin", "xt", "htx", "bitfinex"])
@pytest.mark.parametrize("successor", [False, True])
def test_markerless_ws_cannot_certify_delayed_or_reconnected_tail(
    venue: str, successor: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        stream = source(venue)
        now = END // (60 * M) * 60 * M
        stream.clock = lambda: now + 350
        order = []

        async def ws(sym: str, tf: str, since: int, limit: int) -> list[list[Any]]:
            order.append(("ws", tf))
            rows = [[since, "100", "101", "98", "101", "1"]]
            if successor:
                rows.append([now, "105", "105", "105", "105", "1"])
            return rows

        async def rest(sym: str, tf: str, since: int, *args: Any) -> list[list[Any]]:
            order.append(("rest", tf))
            return [[since, "100", "105", "98", "105", "2"]]

        monkeypatch.setattr(stream._client, "watch_ohlcv", ws)
        monkeypatch.setattr(stream._client, "fetch_ohlcv", rest)
        try:
            assert (await stream.minutes(SYMBOL, now - M))[0][4] == "105"
            assert (await stream.bars(SYMBOL, now - 60 * M))[0][4] == "105"
            assert order == [("ws", "1m"), ("rest", "1m"), ("ws", "1h"), ("rest", "1h")]
            assert stream.calls["ws_history_unconfirmed"] == 1
            assert stream.calls["ws_minutes_unconfirmed"] == 1
        finally:
            await stream.close()

    asyncio.run(run())


@pytest.mark.parametrize("venue", ["xt", "bingx"])
def test_spot_activity_uses_final_rest_volume_after_ws(
    venue: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        s = source(venue)
        s.clock = lambda: END
        seen = []

        async def watch(symbol: str, interval: str, *_: Any) -> list[list[Any]]:
            assert symbol == SYMBOL and interval == "1m"
            seen.append("ws")
            return [[*_minute(END - M), "10"]]

        async def http(url: str, method: str, proxy: str | None) -> Any:
            assert method == "GET" and proxy is None and "COINUSDT" in url
            query = dict(parse_qsl(urlsplit(url).query))
            assert query["interval"] == "1m"
            assert int(query["endTime"]) == END - (venue == "bingx")
            assert query["limit"] == ("1000" if venue == "bingx" else "100")
            seen.append("rest")
            return _reply(venue, END - 2 * M)

        monkeypatch.setattr(s._client, "watch_ohlcv", watch)
        monkeypatch.setattr(s, "_http", http)
        monkeypatch.setattr(s._client, "milliseconds", s.clock)
        try:
            assert await s.activity_minute(SYMBOL, END) == END - M
            assert seen == ["ws", "rest"]
            rows = [[*_minute(END - M), "0"], [*_minute(END), "1"]]

            async def page(*args: Any) -> list[list[Any]]:
                return rows

            monkeypatch.setattr(s, "_rest_minutes", page)
            assert await s.activity_minute(SYMBOL, END) is None
            rows[0][-1] = "-1"
            with pytest.raises(ReadError):
                await s.activity_minute(SYMBOL, END)
            rows[0][-1] = "0.000000000000001"
            rows.append(rows[0])
            with pytest.raises(ReadError):
                await s.activity_minute(SYMBOL, END)
            with pytest.raises(ValueError):
                await s.activity_minute(SYMBOL, END + 1)
            s._client.markets[SYMBOL]["id"] = "wrong"
            with pytest.raises(ReadError):
                await s.activity_minute(SYMBOL, END)
        finally:
            await s.close()

    asyncio.run(run())
