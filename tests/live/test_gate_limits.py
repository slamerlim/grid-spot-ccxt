"""Gate spot LIMIT bounds from exact public candle fixtures, with sockets disabled."""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import aiohttp
import ccxt.pro as ccxt  # type: ignore[import-untyped]
import pytest

from grid.exchange.gate_limits import GateLimits, GateSnapshot, _snapshot
from grid.exchange.market_stream import PublicMarketStream
from grid.exchange.models import Failure, ReadError
from grid.live.config import number
from grid.live.engine import EngineError, make_context
from grid.live.feed import bind_price_rules, market_row, stream_event
from tests.live.test_listing_feed import spot
from tests.live.test_mr_inputs import supervised
from tests.live.test_venue_limits import sample
from tests.live.test_xt_reference import quiet

type Row = dict[str, Any]
S = "BTC/USDT"
T = 1798547063600
START = T // 60000 * 60000


def snapshot() -> GateSnapshot:
    return GateSnapshot(
        [
            [str(START // 1000 - 120), "1000", "100", "101", "98", "100", "10", "true"],
            [str(START // 1000 - 60), "1000", "100", "102", "99", "100", "10", "true"],
            [str(START // 1000), "1000", "100", "103", "99", "100", "10", "false"],
        ],
        str(T * 1000 + 999),
    )


def push(stream: PublicMarketStream, stamp: int, **changes: Any) -> None:
    raw = dict(
        n="1m_BTC_USDT",
        t=str(START // 1000),
        v="1100",
        a="11",
        o="100",
        c="100",
        h="105",
        l="99",
        w=False,
    )
    msg = dict(
        channel="spot.candlesticks",
        event="update",
        time=stamp // 1000,
        time_ms=stamp,
        result=dict(raw, **changes),
    )
    stream._client.handle_message(SimpleNamespace(resolve=lambda *_: None), msg)


def source() -> tuple[PublicMarketStream, Row]:
    obs, info, _ = sample("gate")
    item = spot(S, id=obs.raw_id, info=info, precision=dict(price="0.01", amount="0.000001"))
    result = market_row("gate", "paper", item, 4, T, set(), paper=True)
    assert result and result[0]["reference_kind"] == "gate_spot_limits"
    stream = PublicMarketStream(
        "gate",
        {S: obs},
        clock=lambda: T + 5,
        ws_timeout=0.005,
        proxies=("http://proxy.invalid:8080",),
    )
    bind_price_rules(stream, {S: result[0]})
    return stream, result[0]


@pytest.mark.parametrize(
    ("i", "j", "value"),
    [
        (0, 0, str(START // 1000 - 60)),
        (1, 0, str(START // 1000 - 61)),
        (2, 0, str(START // 1000 + 60)),
        (0, 7, "false"),
        (2, 7, "true"),
        (2, 7, False),
        (2, 1, "0"),
        (2, 1, "1100"),
        (2, 6, "0"),
        (1, 3, "99"),
        (0, 4, "0"),
        (0, 4, "1/2"),
        (1, 2, 100.0),
        (1, 5, "101e8000"),
    ],
)
def test_snapshot_requires_exact_prices_volumes_and_contiguous_flags(
    i: int, j: int, value: Any
) -> None:
    rows = snapshot()
    rows[i][j] = value
    with pytest.raises(ReadError):
        _snapshot(rows)


def test_snapshot_requires_exchange_clock_and_both_closed_rows() -> None:
    rows = snapshot()
    for bad in (
        list(rows),
        GateSnapshot(rows, None),
        GateSnapshot(rows, str(T)),
        GateSnapshot(rows, str((T + 60000) * 1000)),
        GateSnapshot(rows[1:], rows.out_time),
    ):
        with pytest.raises(ReadError):
            _snapshot(bad)
    rows[-1][1] = rows[-1][6] = "0"
    rows[-1][3] = rows[-1][4] = "100"
    with pytest.raises(ReadError):
        _snapshot(rows)


def test_public_bootstrap_then_ws_extrema_update_the_paper_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        stream, market = source()
        bands = stream.bands
        assert isinstance(bands, GateLimits)
        requests: list[aiohttp.ClientSession] = []
        order: list[str] = []

        async def book(symbol: str) -> Row:
            return dict(symbol=symbol, timestamp=T + 5, bids=[["99", "1"]], asks=[["101", "2"]])

        async def watch(url: str, key: str, frame: Row, *args: Any) -> Any:
            assert url == "wss://api.gateio.ws/ws/v4/" and key == "candles:1m:BTC/USDT"
            assert frame["channel"] == "spot.candlesticks" and frame["payload"] == [
                "1m",
                "BTC_USDT",
            ]
            order.append("ws")
            return await quiet()

        async def chunks(size: int) -> AsyncIterator[bytes]:
            yield json.dumps(snapshot()).encode()

        @asynccontextmanager
        async def request(
            session: aiohttp.ClientSession, method: str, url: str, **kwargs: Any
        ) -> AsyncIterator[Any]:
            assert method == "GET" and url == (
                "https://api.gateio.ws/api/v4/spot/candlesticks?currency_pair=BTC_USDT&interval=1m&limit=3"
            )
            assert kwargs == dict(
                proxy="http://proxy.invalid:8080", ssl=True, allow_redirects=False
            )
            assert not session.trust_env and dict(session.headers) == {"Connection": "close"}
            assert session.connector and session.connector.force_close
            requests.append(session)
            order.append("rest")
            yield SimpleNamespace(
                status=200,
                headers={"X-Out-Time": snapshot().out_time},
                content=SimpleNamespace(iter_chunked=chunks),
            )

        monkeypatch.setattr(stream._client, "watch_order_book", book)
        monkeypatch.setattr(stream._client, "watch", watch)
        monkeypatch.setattr(aiohttp.ClientSession, "request", request)
        try:
            assert "reference" not in await stream_event(
                stream, stream.markets[S], stream.clock, 100
            )
            await asyncio.wait_for(bands._pending["get:" + S], 1)
            assert order == ["ws", "rest"] and requests[0].closed
            row = await stream_event(stream, stream.markets[S], stream.clock, 100)
            assert row["reference"] == dict(
                kind="gate_spot_limits", buy_max="105.84", sell_min="92.7", timestamp=T
            )
            assert not bands.changed(S, row["reference"])
            assert await bands.reference(S, T - 1, 100) is None
            push(stream, T + 1)
            assert bands.changed(S, row["reference"])
            row = await stream_event(stream, stream.markets[S], stream.clock, 100)
            assert row["reference"]["sell_min"] == "94.5"
            assert stream.calls["resync_spot_limits"] == 1
            ctx = make_context(market, supervised())
            ctx.set_book(row)
            ctx.now_ms = T + 5
            ctx.validate_protection(number("105.84"), True)
            ctx.validate_protection(number("94.5"), False)
            for price, buy in (("105.85", True), ("94.49", False)):
                with pytest.raises(EngineError, match="protection"):
                    ctx.validate_protection(number(price), buy)
            stream.clock = lambda: T + 5002
            assert bands.changed(S, row["reference"])
            ctx.now_ms = stream.clock()
            with pytest.raises(EngineError, match="stale"):
                ctx.validate_protection(number("100"), True)
        finally:
            await stream.close()
        assert not bands._pending

    asyncio.run(run())


@pytest.mark.parametrize(
    "changes",
    [
        dict(h="102"),
        dict(o="101"),
        dict(a="9"),
        dict(l="110"),
        dict(w="false"),
        dict(v="0"),
        dict(v="1140"),
        dict(a="10", v="1000"),
        dict(h="140"),
        dict(t=str(START // 1000 - 60)),
    ],
)
def test_regressing_inconsistent_or_crossed_ws_invalidates_band(changes: Row) -> None:
    async def run() -> None:
        stream, _ = source()
        assert isinstance(stream.bands, GateLimits)
        try:
            stream.bands._save(S, *_snapshot(snapshot()))
            prior = stream.bands._latest[S]
            push(stream, T + 1, **changes)
            assert stream.bands.changed(S, prior)
            assert S not in stream.bands._latest
            assert stream.calls["ws_spot_limits_unavailable"] == 1
        finally:
            await stream.close()

    asyncio.run(run())


def test_rollover_requires_explicit_final_and_new_active_bar() -> None:
    async def run() -> None:
        stream, _ = source()
        bands = stream.bands
        assert isinstance(bands, GateLimits)
        try:
            bands._save(S, *_snapshot(snapshot()))
            previous = bands._latest[S]
            new = START + 60000
            stream.clock = lambda: new + 10
            assert bands.changed(S, previous)
            push(stream, new + 1, w=True)
            assert S not in bands._latest
            push(stream, new + 2, t=str(new // 1000), h="101")
            assert bands._latest[S] == dict(
                kind="gate_spot_limits", timestamp=new + 2, buy_max="106.92", sell_min="94.5"
            )
            assert len(bands._bars[S]) == 3
            push(stream, new + 2, t=str(new // 1000), h="103")
            assert S not in bands._latest
            push(stream, new + 2, t=str(new // 1000), h="101")
            assert S not in bands._latest
        finally:
            await stream.close()

    asyncio.run(run())


def test_history_timeout_does_not_cancel_book_reader_or_reuse_old_catalogue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        stream, _ = source()
        bands = stream.bands
        assert isinstance(bands, GateLimits)
        wait: asyncio.Future[Any] = asyncio.Future()

        def watch(*args: Any) -> asyncio.Future[Any]:
            return wait

        async def rest(*args: Any) -> list[list[Any]]:
            return [[START - 60000, "100", "102", "99", "100", "10"]]

        monkeypatch.setattr(stream._client, "watch", watch)
        monkeypatch.setattr(stream, "_rest_minutes", rest)
        try:
            bands._save(S, *_snapshot(snapshot()))
            ref = await bands.reference(S, T, 100)
            assert ref and await stream.minutes(S, START - 60000)
            assert wait.cancelled()
            assert await bands.reference(S, T, 100) == ref
            stream.reference_rates[S] = ("1.02", "0.98")
            assert bands.changed(S, ref)
            assert stream.calls["resync_spot_limits"] == 0
        finally:
            await stream.close()

    asyncio.run(run())


def test_refused_watch_does_not_fall_through_to_rest_and_private_state_is_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        stream, _ = source()
        bands = stream.bands
        assert isinstance(bands, GateLimits)

        async def refused(*args: Any) -> None:
            raise ccxt.PermissionDenied()

        monkeypatch.setattr(stream._client, "watch_ohlcv", refused)
        try:
            first, second = await asyncio.gather(
                bands.reference(S, T, 100), bands.reference(S, T, 100)
            )
            assert first is second is None
            assert stream.calls["ws_spot_limits"] == 1 and not bands._pending
            assert stream.calls["ws_spot_limits_refused"] == 1
            stream._client.headers = {"unexpected": "test"}
            with pytest.raises(ReadError) as caught:
                await bands.reference(S, T, 100)
            assert caught.value.failure is Failure.POLICY
        finally:
            await stream.close()

    asyncio.run(run())


def test_late_rest_snapshot_cannot_replace_newer_ws(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        stream, _ = source()
        bands = stream.bands
        assert isinstance(bands, GateLimits)
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_get(params: Row) -> GateSnapshot:
            started.set()
            await release.wait()
            return snapshot()

        monkeypatch.setattr(stream._client, "watch_ohlcv", quiet)
        monkeypatch.setattr(stream._client, "publicSpotGetCandlesticks", slow_get)
        try:
            bands._save(S, *_snapshot(snapshot()))
            stream.clock = lambda: T + 5005
            assert await bands.reference(S, stream.clock(), 60000) is None
            await asyncio.wait_for(started.wait(), 1)
            task = bands._pending["get:" + S]
            assert await bands.reference(S, stream.clock(), 60000) is None
            push(stream, T + 5001)
            release.set()
            await asyncio.wait_for(task, 1)
            ref = await bands.reference(S, stream.clock(), 60000)
            assert ref and ref["timestamp"] == T + 5001 and ref["sell_min"] == "94.5"
            assert stream.calls["resync_spot_limits"] == 1
        finally:
            await stream.close()

    asyncio.run(run())
