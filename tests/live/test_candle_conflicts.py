"""Check candle finality across page clipping and WebSocket cache updates."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import Mock

import aiohttp
import pytest

from grid.exchange.models import Failure, ReadError
from tests.live.test_candle_finality import HOUR, response, row
from tests.live.test_live_connections import source
from tests.live.test_minute_transport import END, SYMBOL, M


@pytest.mark.parametrize("venue", ["gate", "okx"])
@pytest.mark.parametrize("first_final", [True, False])
def test_duplicate_completion_evidence_rejects_the_page(
    venue: str, first_final: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        stream = source(venue)
        end = END // HOUR * HOUR
        stream.clock = lambda: end + 1
        client = stream._client
        stamp = end - M

        async def offline(*args: Any) -> Any:
            return response(
                venue, row(venue, stamp, first_final), row(venue, stamp, not first_final)
            )

        async def ws(*args: Any) -> Any:
            raise TimeoutError

        monkeypatch.setattr(client, "milliseconds", stream.clock)
        monkeypatch.setattr(client, "fetch", offline)
        monkeypatch.setattr(client, "watch_ohlcv", ws)
        try:
            # OKX requests limit=1 on a single-minute repair. Checking only the
            # clipped SDK result could hide the conflicting second observation.
            with pytest.raises(ReadError) as minute:
                await stream.minutes(SYMBOL, stamp, backfill=True)
            assert minute.value.failure == Failure.MALFORMED
            with pytest.raises(ReadError) as latest:
                await stream.latest_close(SYMBOL, end)
            assert latest.value.failure == Failure.MALFORMED
            stamp = end - HOUR
            with pytest.raises(ReadError) as hourly:
                await stream.bars(SYMBOL, stamp)
            assert hourly.value.failure == Failure.MALFORMED
        finally:
            await stream.close()

    asyncio.run(run())


@pytest.mark.parametrize("venue", ["gate", "okx"])
def test_pinned_subscription_replaces_pending_hour_in_place(
    venue: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        stream = source(venue)
        end = END // HOUR * HOUR
        stream.clock = lambda: end + 1
        client = stream._client
        stamp = end - HOUR
        raw_id = stream.markets[SYMBOL].raw_id
        final = False

        async def subscribe(*args: Any) -> Any:
            if venue == "okx":
                candle = row(venue, stamp, final)
                candle[4] = "99" if final else "98"
                event = dict(arg=dict(channel="candle1H", instId=raw_id), data=[candle])
            else:
                event = dict(
                    channel="spot.candlesticks",
                    event="update",
                    result=dict(
                        n="1h_" + raw_id,
                        t=str(stamp // 1000),
                        o="101",
                        h="103",
                        l="97",
                        c="99" if final else "98",
                        v="1",
                        w=final,
                    ),
                )
            client.handle_ohlcv(Mock(), event)
            return client.ohlcvs[SYMBOL]["1h"]

        async def offline(*args: Any) -> Any:
            return response(venue, row(venue, stamp, False))

        method = "subscribe" if venue == "okx" else "subscribe_public"
        monkeypatch.setattr(client, method, subscribe)
        monkeypatch.setattr(client, "milliseconds", stream.clock)
        monkeypatch.setattr(client, "fetch", offline)
        try:
            with pytest.raises(ValueError, match="missing closed hour"):
                await stream.bars(SYMBOL, stamp)
            ref = client.ohlcvs[SYMBOL]["1h"][0]
            final = True
            result = await stream.bars(SYMBOL, stamp)
            assert result[0][4] == "99"
            assert ref is client.ohlcvs[SYMBOL]["1h"][0]
            assert stream.calls["resync_history"] == 1
        finally:
            await stream.close()

    asyncio.run(run())


def test_refusals_count_only_status_and_venue(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        stream = source("htx")
        stream.clock = lambda: END
        secret = "never-record-this-detail"
        sessions: list[aiohttp.ClientSession] = []
        replies = (302, 403, 403, 999, None)

        @asynccontextmanager
        async def request(
            session: aiohttp.ClientSession, method: str, url: str, **kwargs: Any
        ) -> AsyncIterator[Any]:
            status = replies[len(sessions)]
            sessions.append(session)
            assert kwargs["allow_redirects"] is False
            if status is None:
                raise aiohttp.ClientHttpProxyError(Mock(), (), status=403, message=secret)
            yield Mock(status=status, headers={"Location": secret})

        monkeypatch.setattr(aiohttp.ClientSession, "request", request)
        try:
            for _ in replies:
                with pytest.raises(ReadError) as error:
                    await stream.minutes(SYMBOL, END - M, backfill=True)
                assert error.value.failure == Failure.POLICY
                assert secret not in str(error.value)
            assert all(s.closed for s in sessions)
            assert stream.calls == {
                "rest_minutes": 5,
                "proxy": 5,
                "http_closed": 5,
                "htx_http_302": 1,
                "htx_http_403": 2,
                "htx_http_0": 1,
                "htx_proxy_connect_403": 1,
            }
        finally:
            await stream.close()

    asyncio.run(run())
