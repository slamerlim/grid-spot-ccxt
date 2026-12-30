"""Exercise real CCXT candle parsers with socket-free public response fixtures."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import Mock

import pytest

from grid.exchange.models import Failure, ReadError
from tests.live.test_live_connections import source
from tests.live.test_minute_transport import END, OPEN, SYMBOL, M, _reply

HOUR = 60 * M


def row(venue: str, at: int, final: bool = True) -> list[Any]:
    reply = _reply(venue, at)
    bar: list[Any] = reply["data"][0] if venue == "okx" else reply[0]
    if not final:
        bar[-1] = "0" if venue == "okx" else "false"
    return bar


def response(venue: str, *rows: list[Any]) -> Any:
    return dict(code="0", msg="", data=list(rows)) if venue == "okx" else list(rows)


@pytest.mark.parametrize("venue", ["gate", "okx"])
def test_closed_local_minute_waits_for_venue_confirmation(
    venue: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        stream = source(venue)
        stream.clock = lambda: END + 1
        first = END - M
        candle = row(venue, first)

        async def offline(*args: Any) -> Any:
            return response(venue, candle)

        monkeypatch.setattr(stream._client, "milliseconds", stream.clock)
        monkeypatch.setattr(stream._client, "fetch", offline)
        try:
            for raw in (
                row(venue, first, False),
                row(venue, first)[:-1],
                [*row(venue, first)[:-1], "unknown"],
            ):
                candle = raw
                with pytest.raises(ReadError) as error:
                    await stream.minutes(SYMBOL, first, backfill=True)
                assert error.value.failure == Failure.INCOMPLETE
                assert await stream.latest_close(SYMBOL, END) is None
            candle = row(venue, first)
            assert await stream.minutes(SYMBOL, first, backfill=True) == [
                [first, OPEN, "103", "97", "98"]
            ]
            assert await stream.latest_close(SYMBOL, END) == END
            assert not stream.calls["proxy"] and not stream.calls["direct"]
        finally:
            await stream.close()

    asyncio.run(run())


@pytest.mark.parametrize("venue", ["gate", "okx"])
def test_explicitly_open_interior_candle_cannot_become_an_empty_minute(
    venue: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        stream = source(venue)
        stream.clock = lambda: END + 1
        first = END - 3 * M
        candles = [row(venue, first), row(venue, first + M, False), row(venue, first + 2 * M)]

        async def offline(*args: Any) -> Any:
            return response(venue, *candles)

        monkeypatch.setattr(stream._client, "milliseconds", stream.clock)
        monkeypatch.setattr(stream._client, "fetch", offline)
        try:
            prefix = await stream.minutes(SYMBOL, first, backfill=True)
            assert prefix == [[first, OPEN, "103", "97", "98"]]
            candles[1] = row(venue, first + M)
            candles[2] = row(venue, first + 2 * M, False)
            assert await stream.latest_close(SYMBOL, END) == first + 2 * M
            assert len(await stream.minutes(SYMBOL, first, backfill=True)) == 2
        finally:
            await stream.close()

    asyncio.run(run())


@pytest.mark.parametrize("venue", ["gate", "okx"])
def test_ws_candle_update_before_close_requires_final_rest_or_ws(
    venue: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        stream = source(venue)
        stream.clock = lambda: END + 1
        client = stream._client
        symbol_id = stream.markets[SYMBOL].raw_id
        first = END - M
        final = False

        async def ws(*args: Any) -> list[list[Any]]:
            if venue == "okx":
                event = dict(
                    arg=dict(channel="candle1m", instId=symbol_id),
                    data=[row(venue, first, final)],
                )
            else:
                event = dict(
                    channel="spot.candlesticks",
                    event="update",
                    result=dict(
                        n="1m_" + symbol_id,
                        t=str(first // 1000),
                        o=OPEN,
                        h="103",
                        l="97",
                        c="98",
                        v="1",
                        w=final,
                    ),
                )
            client.handle_ohlcv(Mock(), event)
            return list(client.ohlcvs[SYMBOL]["1m"])

        async def offline(*args: Any) -> Any:
            return response(venue, row(venue, first, False))

        monkeypatch.setattr(client, "milliseconds", stream.clock)
        monkeypatch.setattr(client, "watch_ohlcv", ws)
        monkeypatch.setattr(client, "fetch", offline)
        try:
            with pytest.raises(ReadError) as error:
                await stream.minutes(SYMBOL, first)
            assert error.value.failure == Failure.INCOMPLETE
            assert stream.calls["resync_minutes"] == stream.calls["rest_minutes"] == 1
            final = True
            assert await stream.minutes(SYMBOL, first) == [[first, OPEN, "103", "97", "98"]]
            assert stream.calls["rest_minutes"] == 1
        finally:
            await stream.close()

    asyncio.run(run())


@pytest.mark.parametrize("venue", ["gate", "okx"])
def test_hourly_fallback_also_waits_for_completion(
    venue: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        stream = source(venue)
        end = END // HOUR * HOUR
        stream.clock = lambda: end + 1
        first = end - HOUR
        final = False

        async def ws(*args: Any) -> list[Any]:
            raise TimeoutError

        async def offline(*args: Any) -> Any:
            return response(venue, row(venue, first, final))

        monkeypatch.setattr(stream._client, "milliseconds", stream.clock)
        monkeypatch.setattr(stream._client, "watch_ohlcv", ws)
        monkeypatch.setattr(stream._client, "fetch", offline)
        try:
            with pytest.raises(ValueError, match="missing closed hour"):
                await stream.bars(SYMBOL, first)
            final = True
            assert await stream.bars(SYMBOL, first) == [[first, OPEN, "103", "97", "98"]]
        finally:
            await stream.close()

    asyncio.run(run())
