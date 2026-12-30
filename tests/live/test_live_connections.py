"""Socket-denied SDK integration, paging, market recovery, and cancellation isolation."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from grid.exchange.ccxt_transport import ENDPOINTS
from grid.exchange.market_stream import PublicMarketStream, SpotPrices, public_proxies
from grid.exchange.models import Failure, ReadError
from grid.exchange.order_audit import PaperBuilder
from grid.exchange.spot import CCXTSpotTransport, HistoryRead
from grid.live.feed import market_row
from grid.live.owner import Owner
from grid.live.store import publish
from grid.live.supervisor import PaperSupervisor
from tests.live.test_readiness import unified
from tests.live.test_supervision import VENUES, facts, service, settings
from tests.native.test_runtime import NOW

CID = "g" + "1" * 26


def test_one_refused_cancellation_leaves_healthy_withdrawals_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, VENUES)
        s = await service(tmp_path, cfg)
        try:
            for i in range(7):
                await s.feed(facts(cfg, i, "TEST" + str(i)))
            await s.control("resume", "test", "setup", confirmed=True)
            assert (await s.step())["confirmed_open_orders"] == 126
            original = PaperBuilder.private

            async def reject_one(self: PaperBuilder, op: str, *args: Any) -> None:
                if self.venue == "okx" and op == "cancel" and args[2] == "1":
                    raise ValueError("injected one unsupported cancellation")
                await original(self, op, *args)

            monkeypatch.setattr(PaperBuilder, "private", reject_one)
            await s.control("emergency_halt", "test", "withdraw", confirmed=True)
            st = await s.step()
            assert st["emergency"] and not st["running"] and st["recovery_hold"]
            assert st["working_orders"] == len(st["commands"]) == 1
            assert sum(a.calls["cancel"] for a in s.accounts.values()) == 125
            assert s.accounts["okx"].calls["cancel"] == 17
            monkeypatch.setattr(PaperBuilder, "private", original)
            assert not (await s.step())["working_orders"]
            assert sum(a.calls["cancel"] for a in s.accounts.values()) == 126
        finally:
            await s.close()

    asyncio.run(run())


def test_halt_interrupts_blocked_read_and_pages_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("okx",))
        s = await service(tmp_path, cfg)
        a = s.accounts["okx"]
        try:
            await s.feed(facts(cfg) + facts(cfg, asset="BBB") + facts(cfg, asset="CCC"))
            await s.control("resume", "test", "setup", confirmed=True)
            await s.step()
            a.disconnect()
            assert (await s.step())["recovery_hold"]
            a.reconnect()
            entered, release = asyncio.Event(), asyncio.Event()
            reads = []
            old = PaperBuilder.private

            async def slow(self: PaperBuilder, op: str, *args: Any) -> None:
                if op == "open":
                    reads.append(args[0])
                    entered.set()
                    await release.wait()
                await old(self, op, *args)

            async def fast(method: str, *, reserve_only: bool = False) -> None:
                if not reserve_only:
                    a.calls[method] += 1

            monkeypatch.setattr(PaperBuilder, "private", slow)
            monkeypatch.setattr(a, "pace", fast)
            a.rate = 1
            a.weights["account"] = 5
            async with asyncio.timeout(4):
                work = asyncio.create_task(s.gateway.synchronize())
                await entered.wait()
                publish(
                    s.workspace,
                    "input.bin",
                    dict(
                        session=s.session,
                        sequence=1,
                        events=[],
                        control=dict(
                            action="emergency_halt", actor="test", reason="stop", confirmed=True
                        ),
                    ),
                )
                while not s.status["emergency"]:
                    await asyncio.sleep(0.001)
                assert not work.done() and not a.calls["cancel"]
                release.set()
                partial = await work
                assert partial["hold_reason"] == "account recovery in progress"
                assert not await s.owner.call(dict(type="ready_commands"))
                complete = await s.gateway.synchronize()
            assert (
                complete["emergency"] and not complete["recovery_hold"] and not complete["running"]
            )
            assert len(reads) == len(set(reads)) == 3
            assert len(await s.owner.call(dict(type="ready_commands"))) == 54
        finally:
            await s.close()

    asyncio.run(run())


def fill(i: int) -> dict[str, Any]:
    return dict(
        instType="SPOT",
        instId="BTC-USDT",
        ordId="100001",
        clOrdId=CID,
        tradeId=str(i),
        billId=str(3000 + i),
        side="buy",
        ordType="limit",
        fee="-0.2",
        feeCcy="USDT",
        fillPx="100",
        fillSz="1",
        ts=str(1700000000000 + i),
        fillTime=str(1700000000000 + i),
    )


def ok(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return dict(code="0", msg="", data=rows)


def test_spot_gate_sdk_response_and_advancing_trade_cursor() -> None:
    async def run() -> None:
        with pytest.raises(PermissionError):
            CCXTSpotTransport("okx", "invented")
        ack = ok([dict(ordId="100001", clOrdId=CID, sCode="0", sMsg="")])
        batch = ok([fill(i) for i in range(101, 1, -1)])
        t = CCXTSpotTransport(
            "okx", "invented", mock_responses=[ack, ack, batch, ok([fill(1)]), ok([]), batch, batch]
        )
        command = dict(
            kind="PlaceLimit",
            client_id=CID,
            account="invented",
            venue="okx",
            order_type="limit",
            symbol="BTC/USDT",
            raw_id="BTC-USDT",
            side="buy",
            amount="1",
            price="100",
        )
        try:
            with pytest.raises(ValueError):
                await t.execute(dict(command, account="other"))
            assert (await t.execute(command))["id"] == "100001"
            assert (await t.execute(dict(command, kind="Cancel", external_id="100001")))[
                "id"
            ] == "100001"
            h = HistoryRead(t, "trades", "BTC/USDT", "BTC-USDT")
            assert await h.advance(1) is None
            assert await h.advance(1) is None
            frame = t._sdk.recorder.frame
            assert frame and frame["params"]["after"] == "3002"
            trades = await h.advance(1)
            assert trades and len(trades) == 101 and trades[0]["fees"][0]["cost"] == "0.2"
            assert not t._client.apiKey and not t._client.secret
            bad = HistoryRead(t, "trades", "BTC/USDT", "BTC-USDT")
            with pytest.raises(ValueError, match="repeated"):
                await bad.advance(2)
        finally:
            await t.close()

    asyncio.run(run())


def source(venue: str = "okx") -> PublicMarketStream:
    cat = unified(venue)["catalogue"]
    item = market_row(
        venue, "never-transmit-account", cat["markets"][0], cat["precision_mode"], NOW, set()
    )
    assert item
    m = item[1]
    return PublicMarketStream(
        venue,
        {m.symbol: m},
        proxies=("http://proxy.invalid:8000", "http://other.invalid:8080"),
        clock=lambda: NOW,
        ws_timeout=0.02,
    )


@pytest.mark.parametrize(
    ("venue", "raw_id", "candle_path", "instrument"),
    [
        ("okx", "COIN-BTC", "/api/v5/market/candles", "instId"),
        ("htx", "coinbtc", "/market/history/candles", "symbol"),
        ("gate", "COIN_BTC", "/api/v4/spot/candlesticks", "currency_pair"),
        ("xt", "coin_btc", "/v4/public/kline", "symbol"),
        ("bingx", "COIN-BTC", "/openApi/spot/v1/market/kline", "symbol"),
        ("kucoin", "COIN-BTC", "/api/v1/market/candles", "symbol"),
        ("bitfinex", "tCOIN:BTC", "/v2/candles/trade:1m:tCOIN:BTC/hist", ""),
    ],
)
def test_listing_only_cross_uses_guarded_candles_and_cannot_subscribe_to_books(
    venue: str, raw_id: str, candle_path: str, instrument: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        initial = source(venue)
        observation = initial.markets["COIN/USDT"]
        await initial.close()
        symbol = "COIN/BTC"
        listing = replace(observation, symbol=symbol, raw_id=raw_id, quote="BTC", quote_id="BTC")
        stream = PublicMarketStream(
            venue,
            {observation.symbol: observation},
            listing_markets={symbol: listing},
            proxies=("http://proxy.invalid:8000",),
            clock=lambda: NOW,
        )
        sent: list[tuple[str, str | None]] = []
        want_candle = True
        at, seconds = NOW - 60000, (NOW - 60000) // 1000
        candle: dict[str, Any] = dict(open="1", high="2", low="1", close="2", volume="3")
        rows: dict[str, Any] = {
            "okx": [str(at), "1", "2", "1", "2", "3", "0", "0", "1"],
            "htx": dict(candle, id=seconds, amount="3", vol="6"),
            "gate": [str(seconds), "6", "2", "2", "1", "1", "3", "true"],
            "xt": dict(t=at, o="1", h="2", l="1", c="2", q="6", a="3"),
            "bingx": dict(candle, time=at),
            "kucoin": [str(seconds), "1", "2", "2", "1", "3", "6"],
            "bitfinex": [at, 1, 2, 2, 1, 3],
        }

        async def clocked_response(url: str, method: str, proxy: str | None) -> Any:
            assert method == "GET" and "never-transmit-account" not in url
            sent.append((url, proxy))
            if proxy is not None:
                raise ConnectionError
            assert candle_path in url and (not instrument or f"{instrument}={raw_id}" in url)
            data = [rows[venue]] if want_candle else []
            if venue in ("gate", "bitfinex"):
                return data
            if venue == "xt":
                return {"rc": 0, "mc": "SUCCESS", "result": data}
            if venue == "htx":
                return {"status": "ok", "data": data}
            code = {"okx": "0", "kucoin": "200000", "bingx": 0}[venue]
            return {"code": code, "msg": "", "data": data}

        monkeypatch.setattr(stream, "_http", clocked_response)
        try:
            assert set(stream.markets) == {"COIN/USDT"}
            assert await stream.latest_close(symbol, NOW) == NOW
            assert sent[0][1] in (stream.proxies[0], None) and sent[-1][1] is None
            count = len(sent)
            with pytest.raises(ReadError, match=Failure.POLICY.value):
                await stream.book(symbol, continuous=True)
            with pytest.raises(ReadError, match=Failure.POLICY.value):
                await stream.minutes(symbol, NOW - 60000)
            endpoint = ENDPOINTS[venue][1]
            book_url = (
                f"https://{endpoint.host}/v2/book/{raw_id}/P0"
                if venue == "bitfinex"
                else f"https://{endpoint.host}{endpoint.path}?{instrument}={raw_id}"
            )
            with pytest.raises(ReadError, match=Failure.POLICY.value):
                await stream._fetch(book_url)
            assert len(sent) == count
            want_candle = False
            assert await stream.latest_close(symbol, NOW) is None
        finally:
            await stream.close()

    asyncio.run(run())


def test_ws_first_proxy_direct_and_nonce_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        s = source()
        symbol = "COIN/USDT"
        quote = unified("okx")["books"][symbol]
        calls = []

        async def ws(sym: str) -> dict[str, Any]:
            calls.append("ws")
            if len(calls) == 1:
                return dict(quote, nonce=30)
            if len(calls) == 2:
                return dict(quote, nonce=35, previousNonce=34)
            raise TimeoutError

        async def http(url: str, method: str, proxy: str | None) -> dict[str, Any]:
            assert "never-transmit" not in url and method == "GET"
            calls.append(proxy or "direct")
            if proxy:
                raise ConnectionError
            return ok(
                [
                    dict(
                        bids=[["100", "100", "0", "1"]],
                        asks=[["100.01", "1", "0", "1"]],
                        ts=str(NOW),
                    )
                ]
            )

        monkeypatch.setattr(s._client, "watch_order_book", ws)
        monkeypatch.setattr(s, "_http", http)
        try:
            assert (await s.book(symbol))["timestamp"] == NOW and calls == ["ws"]
            assert (await s.book(symbol))["timestamp"] == NOW
            assert calls == ["ws", "ws", s.proxies[0], "direct"]
            assert (await s.book(symbol))["timestamp"] == NOW
            assert calls[-3:] == ["ws", s.proxies[1], "direct"]

            async def stale(sym: str) -> dict[str, Any]:
                return dict(quote, timestamp=NOW - 60001)

            monkeypatch.setattr(s._client, "watch_order_book", stale)
            assert (await s.book(symbol))["timestamp"] == NOW and s.calls["resync_book"] == 3
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("fault", ["price", "size", "coverage"])
def test_conflicting_equal_timestamp_resnapshot_blocks_placements(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    async def run() -> None:
        venue, symbol = "okx", "COIN/USDT"
        now = NOW
        packet = unified(venue)
        frames: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        worker = PaperSupervisor(
            Owner(tmp_path / "state", settings(tmp_path, (venue,))),
            tmp_path / "work",
            stream_proxies=("http://proxy.invalid:8000",),
            clock=lambda: now,
        )
        try:
            await worker.start()
            await worker.catalogue(packet["catalogue"])
            subscription = worker.streams[venue]
            stream = subscription.source
            depth = 21 if fault == "coverage" else 2
            quote = dict(
                packet["books"][symbol],
                bids=[["100", "100"], *[[str(100 - i), "5"] for i in range(1, depth)]],
                asks=[["100.01", "1"], *[[f"100.{i:02d}", "5"] for i in range(2, depth + 1)]],
            )

            async def watch(sym: str) -> dict[str, Any]:
                assert sym == symbol
                return await frames.get()

            async def bars(sym: str, since: int) -> list[list[Any]]:
                return [row for row in packet["ohlcv"][sym] if row[0] >= since]

            async def resnapshot(url: str, method: str, proxy: str | None) -> dict[str, Any]:
                assert method == "GET" and proxy is not None and "sz=20" in url
                bids = [[*level, "0", "1"] for level in quote["bids"]]
                asks = [[*level, "0", "1"] for level in quote["asks"]]
                if fault == "price":
                    bids[0][0], asks[0][0], asks[1][0] = "107", "107.01", "107.02"
                elif fault == "size":
                    bids[0][1] = "7"
                else:
                    bids, asks = bids[:20], asks[:20]
                return ok([dict(bids=bids, asks=asks, ts=str(NOW))])

            monkeypatch.setattr(stream._client, "watch_order_book", watch)
            monkeypatch.setattr(stream, "bars", bars)
            monkeypatch.setattr(stream, "_http", resnapshot)
            frames.put_nowait(dict(quote, nonce=30))
            async with asyncio.timeout(3):
                while not subscription.books or not subscription.bars:
                    await asyncio.sleep(0.002)
            await worker.step()
            await worker.control("resume", "operator", "invented book", confirmed=True)
            plan = await worker.owner.call(dict(type="tick", now_ms=now))
            assert plan["queued_placements"] == 18 and not worker._pending_quote(venue, symbol)

            bands = stream.bands
            assert isinstance(bands, SpotPrices)
            updated = dict(kind="okx_spot_limits", timestamp=NOW, buy_max="200", sell_min="80")

            async def reference(sym: str, book_ms: int, age: int) -> dict[str, Any]:
                assert sym == symbol and book_ms == NOW
                return updated

            with monkeypatch.context() as patch:
                patch.setitem(stream.reference_kinds, symbol, updated["kind"])
                patch.setitem(bands._latest, stream.markets[symbol].raw_id, updated)
                patch.setattr(bands, "reference", reference)
                frames.put_nowait(
                    dict(
                        quote,
                        nonce=31,
                        previousNonce=30,
                        bids=[["100.0", "100.00"], *quote["bids"][1:]],
                        asks=[["100.010", "1"], *quote["asks"][1:]],
                    )
                )
                async with asyncio.timeout(3):
                    while stream._nonces.get(symbol) != 31:
                        await asyncio.sleep(0.002)
                assert not subscription.failed and not subscription.books
                assert worker._pending_quote(venue, symbol)  # The independent price-band fence.

            frames.put_nowait(dict(quote, nonce=35, previousNonce=34))
            async with asyncio.timeout(3):
                while symbol in stream._nonces:
                    await asyncio.sleep(0.002)
            assert stream.calls["ws_book_invalid"] == stream.calls["resync_book"] == 1
            assert (symbol, "book") in subscription.failed and worker._pending_quote(venue, symbol)
            assert symbol not in subscription.books

            frames.put_nowait(dict(quote, nonce=30))
            async with asyncio.timeout(3):
                while stream._nonces.get(symbol) != 30:
                    await asyncio.sleep(0.002)
            assert (symbol, "book") in subscription.failed
            stopped = await worker.step()
            assert not stopped["running"] and not worker.accounts[venue].calls.get("place")

            now += 1
            frames.put_nowait(
                dict(
                    quote,
                    nonce=31,
                    previousNonce=30,
                    timestamp=now,
                    bids=[["107", "100"]],
                    asks=[["107.01", "1"]],
                )
            )
            async with asyncio.timeout(3):
                while symbol not in subscription.books:
                    await asyncio.sleep(0.002)
            assert (symbol, "book") not in subscription.failed
            await worker.step()
            assert worker.accounts[venue].books[symbol]["bids"][0][0] == "107"
            assert not worker.accounts[venue].calls.get("place")
        finally:
            await worker.close()

    asyncio.run(run())


@pytest.mark.parametrize("venue", VENUES)
def test_no_private_data_in_public_client(venue: str) -> None:
    async def run() -> None:
        stream = source(venue)
        try:
            stream._guard()
            assert not stream._client.apiKey and not stream._client.secret
            for bad in (
                "https://www.okx.com/api/v5/trade/order",
                "https://www.okx.com/api/v5/market/books?instId=COINUSDT&api%4Bey=no",
                "https://user:pw@www.okx.com/api/v5/market/books?instId=COINUSDT",
            ):
                with pytest.raises(ReadError):
                    await stream._fetch(bad)
            stream._client.apiKey = "forbidden"
            with pytest.raises(ReadError):
                await stream.book("COIN/USDT")
            assert not stream.calls
        finally:
            await stream.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "proxy",
    [
        "http://a:b@host:80",
        "http://host:80/path",
        "https://host:80?x=1",
        "socks5://host:80",
        "http://host:0",
    ],
)
def test_no_inline_secrets_or_proxy_paths(proxy: str) -> None:
    with pytest.raises(ValueError):
        public_proxies([proxy])


def test_supervised_continuous_ws_and_hour_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("okx",))
        worker = PaperSupervisor(
            Owner(tmp_path / "state", cfg), tmp_path / "work", stream_proxies=(), clock=lambda: NOW
        )
        await worker.start()
        try:
            packet = unified("okx")
            symbol = "COIN/USDT"
            await worker.catalogue(packet["catalogue"])
            feed = worker.streams["okx"]
            calls = []

            async def ws(sym: str) -> dict[str, Any]:
                await asyncio.sleep(0.005)
                return dict(packet["books"][sym])

            async def gap(*args: Any) -> list[list[Any]]:
                calls.append("ws")
                return list(packet["ohlcv"][symbol][1:])

            async def complete(*args: Any) -> list[list[Any]]:
                calls.append("http")
                return list(packet["ohlcv"][symbol])

            monkeypatch.setattr(feed.source._client, "watch_order_book", ws)
            monkeypatch.setattr(feed.source._client, "watch_ohlcv", gap)
            monkeypatch.setattr(feed.source._client, "fetch_ohlcv", complete)
            async with asyncio.timeout(2):
                while not feed.books or not feed.bars:
                    await asyncio.sleep(0.005)
                assert calls == ["ws", "http"]
                status = await worker.step()
                assert status["markets"][0]["last_bar"] == NOW
                await worker.control("resume", "test", "fresh", confirmed=True)
                assert (await worker.step())["confirmed_open_orders"] == 18
        finally:
            await worker.close()
        assert feed.source._closed and all(t.done() for t in feed._tasks)

    asyncio.run(run())


@pytest.mark.parametrize(
    "mode",
    [
        "direct",
        "timeout",
        "rate",
        "redirect",
        "canceled",
        "body_timeout",
        "body_disconnect",
        "denied",
        "server_error",
    ],
)
def test_disposable_public_http_closes_every_attempt(
    mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import aiohttp

    async def run() -> None:
        feed = source()
        sessions: list[dict[str, Any]] = []
        closed = []
        proxies = []
        started = asyncio.Event()

        class Response:
            status = {"rate": 429, "redirect": 302, "denied": 403, "server_error": 502}.get(
                mode, 200
            )
            headers: dict[str, str] = {}

            async def __aenter__(self) -> Response:
                started.set()
                if mode == "timeout" and len(sessions) == 1:
                    raise TimeoutError
                if mode == "canceled":
                    await asyncio.Event().wait()
                return self

            async def __aexit__(self, *args: Any) -> None:
                pass

            @property
            def content(self) -> Response:
                return self

            async def iter_chunked(self, size: int) -> Any:
                if mode == "body_timeout":
                    raise TimeoutError
                if mode == "body_disconnect":
                    yield b'{"code":"0",'
                    raise ConnectionError
                yield b'{"code":"0","data":[]}'

        class Session:
            def __init__(self, **kw: Any) -> None:
                sessions.append(kw)
                self.connector = kw["connector"]
                assert self.connector.force_close and kw["trust_env"] is False
                assert kw["headers"] == {"Connection": "close"}

            async def __aenter__(self) -> Session:
                return self

            async def __aexit__(self, *args: Any) -> None:
                await self.connector.close()
                closed.append(True)

            def request(self, method: str, url: str, **kw: Any) -> Response:
                proxies.append(kw["proxy"])
                assert getattr(self, "_retry_connection", True) is False
                assert method == "GET" and kw == dict(
                    proxy=kw["proxy"], allow_redirects=False, ssl=True
                )
                return Response()

        monkeypatch.setattr(aiohttp, "ClientSession", Session)
        url = "https://www.okx.com/api/v5/market/books?instId=COINUSDT&sz=20"
        try:
            if mode in (
                "rate",
                "redirect",
                "body_timeout",
                "body_disconnect",
                "denied",
                "server_error",
            ):
                with pytest.raises(ReadError):
                    await feed._fetch(url)
            elif mode == "canceled":
                task = asyncio.create_task(feed._fetch(url))
                await started.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                assert await feed._fetch(url) == {"code": "0", "data": []}
            assert len(closed) == len(sessions) == feed.calls["http_closed"]
            assert all(row["connector"].closed for row in sessions)
            assert proxies == ([feed.proxies[0], None] if mode == "timeout" else [feed.proxies[0]])
            failures = {
                "timeout": ("connect", 0, "timeout", 0),
                "body_timeout": ("body", 200, "timeout", 0),
                "body_disconnect": ("body", 200, "connection", len(b'{"code":"0",')),
                "denied": ("response", 403, Failure.POLICY.value, 0),
            }
            if mode in failures:
                details = feed.last_http_failure.copy()
                assert int(details.pop("elapsed_ms")) >= 0
                stage, status, cause, size = failures[mode]
                assert details == dict(
                    route="proxy", stage=stage, status=status, cause=cause, bytes=size
                )
        finally:
            await feed.close()

    asyncio.run(run())


def test_okx_pinned_ws_deltas_keep_decimal_precision() -> None:
    async def run() -> None:
        feed = source()
        try:
            c = feed._client
            book = c.order_book()
            c.handle_delta(book["bids"], ["99.999999999999999999", "3", "0", "2"])
            c.handle_delta(book["asks"], ["100.000000000000000001", "1", "0", "1"])
            row = feed._book("COIN/USDT", dict(book, symbol="COIN/USDT", timestamp=NOW), ws=True)
            assert row["bids"][0][0] == "99.999999999999999999"
            assert row["asks"][0][0] == "100.000000000000000001"
        finally:
            await feed.close()

    asyncio.run(run())


def test_spot_exact_lookup_after_empty_closed_page_and_account_balance() -> None:
    async def run() -> None:
        def order(state: str) -> dict[str, Any]:
            return ok(
                [
                    dict(
                        instType="SPOT",
                        instId="BTC-USDT",
                        tdMode="cash",
                        ordId="100001",
                        clOrdId=CID,
                        ordType="limit",
                        state=state,
                        side="buy",
                        sz="1",
                        px="100",
                        accFillSz="0",
                        cTime=str(NOW),
                        uTime=str(NOW),
                    )
                ]
            )

        balance = ok(
            [
                dict(
                    details=[
                        dict(ccy="USDT", cashBal="100", availBal="97", frozenBal="3", eq="100")
                    ]
                )
            ]
        )
        t = CCXTSpotTransport(
            "okx",
            "invented",
            mock_responses=[
                balance,
                ok([]),
                order("canceled"),
                ok([]),
                order("live"),
            ],
        )
        try:
            assert (await t.balances())["USDT"]["free"] == "97"

            def history() -> HistoryRead:
                return HistoryRead(
                    t, "closed", "BTC/USDT", "BTC-USDT", required_terminal_ids=("100001",)
                )

            h = history()
            assert await h.advance(1) is None
            done = await h.advance(1)
            assert done and len(done) == 1 and done[0]["status"] == "canceled"
            with pytest.raises(ValueError, match="unconfirmed"):
                await history().advance()
        finally:
            await t.close()

    asyncio.run(run())


def test_interrupted_resume_cannot_overwrite_a_new_pause(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("okx",))
        s = await service(tmp_path, cfg)
        try:
            await s.feed(facts(cfg))
            publish(
                s.workspace,
                "input.bin",
                dict(
                    session=s.session,
                    sequence=1,
                    events=[],
                    control=dict(action="pause", actor="test", reason="stop"),
                ),
            )
            state = await s.control("resume", "test", "verify", confirmed=True)
            assert not state["running"] and s.last_input == 1
            assert not (await s.step())["working_orders"]
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("venue", VENUES)
def test_sdk_public_recovery_uses_venue_route(venue: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # A hard test stop at the transport boundary must bypass the production
    # exception sanitizer, so an assertion in capture cannot count as success.
    class Intercepted(BaseException):
        pass

    async def run() -> None:
        s = source(venue)
        called = []

        async def offline(*args: Any) -> Any:
            raise TimeoutError

        async def capture(url: str, method: str, proxy: str | None) -> Any:
            called.append(proxy)
            assert method == "GET" and "never-transmit-account" not in url
            raise Intercepted("intercepted before network")

        monkeypatch.setattr(s._client, "watch_order_book", offline)
        monkeypatch.setattr(s._client, "watch_ohlcv", offline)
        monkeypatch.setattr(s, "_http", capture)
        try:
            if venue == "bitfinex":
                # REST books have no exchange time. Fail closed without a GET.
                with pytest.raises(ReadError) as error:
                    await s.book("COIN/USDT")
                assert error.value.failure is Failure.INCOMPLETE and not called
            else:
                with pytest.raises(Intercepted, match="intercepted"):
                    await s.book("COIN/USDT")
            with pytest.raises(Intercepted, match="intercepted"):
                await s.bars("COIN/USDT", 3600000)
            if venue in ("kucoin", "bingx", "xt"):
                assert called == [None, None] and s.calls["direct"] == 2
                assert not s.calls["proxy"]
            elif venue == "bitfinex":
                assert called == [s.proxies[0]] and not s.calls["direct"]
            else:
                assert called == list(s.proxies) and s.calls["direct"] == 0
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "override",
    [
        {},
        {"clOrdId": "other-owner"},
        {"ordType": "market"},
        {"fillTime": str(NOW + 1)},
        {"fillTime": "1.5"},
        {"fillTime": str(NOW - 2)},
        {"tdMode": "cross"},
    ],
)
def test_pinned_account_responses_reach_owner_and_check_order_fees(
    tmp_path: Path, override: dict[str, str]
) -> None:
    from grid.live.config import money, number

    async def run() -> None:
        cfg = settings(tmp_path, ("okx",))
        s = await service(tmp_path, cfg)
        try:
            await s.feed(facts(cfg))
            await s.control("resume", "test", "setup", confirmed=True)
            await s.step()
            a = s.accounts["okx"]
            cid = next(iter(a.orders))
            order = a.orders[cid]
            a.match(cid, NOW - 1)
            trade = a.trades[0]
            mid = a.sdk()._client.market(order["symbol"])["id"]
            raw = dict(
                fill(1),
                instId=mid,
                ordId=order["id"],
                clOrdId=cid,
                tdMode="cash",
                state="filled",
                fee=money(-number(trade["fees"][0]["cost"])),
                px=order["price"],
                sz=order["amount"],
                accFillSz=order["filled"],
                avgPx=trade["price"],
                fillPx=trade["price"],
                fillSz=trade["amount"],
                cTime=str(NOW - 2),
                uTime=str(NOW - 1),
                ts=str(NOW - 1),
                fillTime=str(NOW - 1),
            )
            t = CCXTSpotTransport(
                "okx", a.account, mock_responses=[ok([raw]), ok([dict(raw, **override)]), ok([])]
            )
            try:
                order.update(await t.order(order["symbol"], mid, order["id"]))
                rows = await HistoryRead(t, "trades", order["symbol"], mid).advance()
                assert rows and len(rows) == 1
                a.trades[0] = rows[0]
            finally:
                await t.close()
            status = await s.gateway.synchronize()
            if override and override != {"fillTime": str(NOW - 2)}:
                assert status["recovery_hold"] and not status["running"]
                assert status["markets"][0]["owned"] == "0"
                return
            assert not status["recovery_hold"] and status["markets"][0]["owned"] == "1"
            if override:
                allocation = s.owner._runtime.allocations["okx:COIN/USDT"]
                assert allocation.last_fill_ms == NOW - 2
            order["fee"] = dict(currency="USDT", cost="800")
            order["fees"] = [order["fee"]]
            a._changed()
            held = await s.gateway.synchronize()
            assert held["recovery_hold"] and held["markets"][0]["owned"] == "1"
        finally:
            await s.close()

    asyncio.run(run())


def test_public_collection_uses_ws_and_honors_attempt_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    from grid.native.__main__ import collect
    from grid.native.connection import PublicClient

    async def run() -> None:
        cfg = settings(tmp_path, ("okx",))
        owner = Owner(tmp_path / "state", cfg)
        calls = []

        async def markets(self: PublicClient) -> dict[str, Any]:
            self.requests += 1
            return {"COIN/USDT": unified("okx")["catalogue"]["markets"][0]}

        async def watch(self: PublicMarketStream, sym: str, since: int) -> list[list[Any]]:
            calls.append("bars")
            return [[since + i * 3600000, "100", "101", "99", "100"] for i in range(100)]

        async def book(self: PublicMarketStream, sym: str) -> dict[str, Any]:
            calls.append("book")
            return dict(unified("okx")["books"][sym], timestamp=time.time_ns() // 1000000)

        async def denied(self: PublicMarketStream, sym: str) -> dict[str, Any]:
            await self._fetch("https://www.okx.com/api/v5/market/books?instId=COINUSDT&sz=20")
            raise AssertionError

        monkeypatch.setattr(PublicClient, "markets", markets)
        monkeypatch.setattr(PublicMarketStream, "bars", watch)
        monkeypatch.setattr(PublicMarketStream, "book", book)
        try:
            result = await collect(owner, 1, 1, stream_proxies=())
            row = result["venues"][0]
            assert "failure" not in row and calls == ["bars", "book"]
            assert row["counts"]["history_pages"] == 1 and row["http_attempts"] == 1
            monkeypatch.setattr(PublicMarketStream, "book", denied)
            result = await collect(owner, 1, 1, stream_proxies=("http://mock.invalid:80",))
            row = result["venues"][0]
            assert row["failure"] == "PublicBoundary" and row["http_attempts"] == 1
        finally:
            await owner.close()

    asyncio.run(run())


@pytest.mark.parametrize("missing", [True, False])
def test_full_time_page_must_prove_its_boundary(
    missing: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        t = CCXTSpotTransport("bitfinex", "invented", mock_responses=[])
        data = [dict(id=str(i), timestamp=NOW + i) for i in range(100)]
        pages = [data, ([] if missing else [dict(id="101", timestamp=NOW), data[0]]), []]

        async def page(stream: str, symbol: str, raw_id: str, cursor: Any) -> list[dict[str, Any]]:
            if cursor:
                assert cursor.params(t.venue, stream)["end"] == NOW - (cursor.page - 2)
            return pages.pop(0)

        monkeypatch.setattr(t, "page", page)
        try:
            h = HistoryRead(t, "trades", "BTC/USDT", "tBTCUST")
            assert await h.advance(1) is None
            if missing:
                with pytest.raises(ValueError, match="overlap"):
                    await h.advance()
            else:
                rows = await h.advance()
                assert rows and len(rows) == 101
        finally:
            await t.close()

    asyncio.run(run())


def test_bingx_spot_depth_through_pinned_handler() -> None:
    async def run() -> None:
        from types import SimpleNamespace

        s = source("bingx")
        symbol = "COIN/USDT"
        raw_id = s.markets[symbol].raw_id
        topic = raw_id + "@depth100"
        resolved = []
        client = SimpleNamespace(
            url="wss://example.invalid/market",
            subscriptions={topic: {}},
            resolve=lambda book, _key: resolved.append(book),
        )
        try:
            s._client.handle_message(
                client,
                dict(
                    code=0,
                    success=True,
                    dataType=topic,
                    timestamp=NOW,
                    data=dict(
                        bids=[["100.001", "2.101"]],
                        asks=[["100.002", "1.25"]],
                        lastUpdateId=12,
                    ),
                ),
            )
            assert len(resolved) == 1
            book = s._book(symbol, resolved[0], ws=True)
            assert book["bids"] == [["100.001", "2.101"]]
            assert book["asks"] == [["100.002", "1.25"]]
            assert s._nonces[symbol] == 12
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.filterwarnings(
    "ignore:enable_cleanup_closed ignored:DeprecationWarning:aiohttp.connector"
)
def test_kucoin_cancelled_watch_preserves_one_public_spot_bootstrap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Subscribed(BaseException):
        pass

    async def run() -> None:
        s = source("kucoin")
        started = asyncio.Event()
        release = asyncio.Event()
        attempts = []
        topics = []

        async def bootstrap(url: str, method: str, route: str | None) -> dict[str, Any]:
            attempts.append((url, method, route))
            started.set()
            await release.wait()
            return dict(
                code="200000",
                data=dict(
                    token="synthetic",
                    instanceServers=[dict(endpoint="wss://example.invalid", pingInterval=50000)],
                ),
            )

        async def subscribe(
            url: str, hashes: Any, topic: str, keys: Any, params: Any, subscription: Any
        ) -> None:
            topics.append((topic, subscription))
            raise Subscribed

        monkeypatch.setattr(s, "_http", bootstrap)
        monkeypatch.setattr(s._client, "subscribe_multiple", subscribe)
        try:
            first = asyncio.create_task(s._client.watch_order_book("COIN/USDT"))
            await asyncio.wait_for(started.wait(), 2)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            release.set()
            with pytest.raises(Subscribed):
                await asyncio.wait_for(s._client.watch_order_book("COIN/USDT"), 2)
            for flags in ((True, False), (False, True)):
                with pytest.raises(ReadError):
                    await s._client.negotiate(*flags)
            assert attempts == [("https://api.kucoin.com/api/v1/bullet-public", "POST", None)]
            assert topics == [("/spotMarket/level2Depth50:" + s.markets["COIN/USDT"].raw_id, {})]
        finally:
            release.set()
            await s.close()

    asyncio.run(run())


def test_continuous_watch_survives_fast_http_and_idle_polls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from grid.exchange.market_stream import BookPending

    async def run() -> None:
        ref = source()
        symbol = "COIN/USDT"
        quote = unified("okx")["books"][symbol]
        now = NOW
        stream = PublicMarketStream("okx", ref.markets, clock=lambda: now)
        await ref.close()
        assert stream.ws_timeout == 0.05
        stream.ws_timeout = 0.01
        pending = asyncio.Event()
        attempts = []
        closed = []

        async def slow(sym: str) -> dict[str, Any]:
            attempts.append("watch")
            try:
                await pending.wait()
                pending.clear()
                return dict(quote, timestamp=now)
            finally:
                closed.append(sym)

        async def fallback(sym: str, depth: int) -> dict[str, Any]:
            attempts.append("http")
            return dict(quote, timestamp=now)

        monkeypatch.setattr(stream._client, "watch_order_book", slow)
        monkeypatch.setattr(stream._client, "fetch_order_book", fallback)
        try:
            assert (await stream.book(symbol, continuous=True))["timestamp"] == NOW
            assert attempts == ["watch", "http"]
            now += 50
            with pytest.raises(BookPending):
                await stream.book(symbol, continuous=True)
            assert stream._stamps[symbol] == NOW and not closed
            pending.set()
            assert (await stream.book(symbol, continuous=True))["timestamp"] == now
            assert attempts == ["watch", "http"]
            now += 1200
            assert (await stream.book(symbol, continuous=True))["timestamp"] == now
            assert attempts == ["watch", "http", "watch", "http"]
            assert stream.calls["ws_book_idle"] == 1 and stream.calls["ws_book_timeout"] == 2
        finally:
            await stream.close()
        assert closed == [symbol, symbol] and not stream._pending_books

    asyncio.run(run())


def test_timestamp_only_public_book_keeps_original_dispatch_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from grid.live.stream import Subscriptions

    async def run() -> None:
        s = source()
        symbol = "COIN/USDT"
        now = NOW
        s.clock = lambda: now
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

        async def watch(sym: str) -> dict[str, Any]:
            return await queue.get()

        monkeypatch.setattr(s._client, "watch_order_book", watch)
        feed = Subscriptions(s, {symbol: NOW})

        async def push(price: str = "100", size: str = "1") -> None:
            nonlocal now
            now += 1
            queue.put_nowait(
                dict(symbol=symbol, timestamp=now, bids=[[price, size]], asks=[["101", "2"]])
            )
            async with asyncio.timeout(1):
                while feed.books.get(symbol, {}).get("observed_ms") != now:
                    await asyncio.sleep(0)

        try:
            await push()
            assert feed.pending_change(symbol, None)
            first = feed.take_books()[symbol]
            accepted = dict(at=first["observed_ms"], bids=first["bids"], asks=first["asks"])
            await push()
            assert not feed.pending_change(symbol, accepted)
            assert accepted["at"] == NOW + 1 and feed.books[symbol]["observed_ms"] == NOW + 2
            assert feed.pending_change(symbol, dict(accepted, asks=[]))
            await push(size="2")
            assert feed.pending_change(symbol, accepted)
            await push()
            assert feed.pending_change(symbol, accepted)
            feed.take_books()
            await push()
            assert not feed.pending_change(symbol, accepted)
            await push("99")
            assert feed.pending_change(symbol, accepted)
            await push()
            assert feed.pending_change(symbol, accepted)
            feed.take_books()
            await push()
            feed.books[symbol]["reference"] = {"timestamp": now}
            assert feed.pending_change(symbol, accepted)
        finally:
            await feed.close()

    asyncio.run(run())
