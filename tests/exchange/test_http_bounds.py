"""Transport limits exercised without opening Internet sockets."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest

from grid.exchange import public_routes
from grid.exchange.adapter import ReadLimits
from grid.exchange.ccxt_transport import HTTPWire, PublicCCXT, WireReply
from grid.exchange.models import Failure, ReadError
from grid.native.connection import Budget, PublicBoundary, PublicClient

_BOOK = "https://www.okx.com/api/v5/market/books?instId=BTC-USDT&sz=20"


@pytest.fixture
def unavailable_proxy(monkeypatch: pytest.MonkeyPatch, async_sockets: None) -> None:
    monkeypatch.setattr(public_routes, "next_proxy", lambda _: "http://mock.invalid:1234")

    @asynccontextmanager
    async def get(session: aiohttp.ClientSession, url: str, **kwargs: Any) -> AsyncIterator[Any]:
        assert url == _BOOK
        if kwargs["proxy"]:
            raise ConnectionError

        async def read(size: int) -> AsyncIterator[bytes]:
            yield b'{"code":"0","data":[]}'

        yield SimpleNamespace(status=200, content=SimpleNamespace(iter_chunked=read))

    monkeypatch.setattr(aiohttp.ClientSession, "get", get)


def test_http_wire_cannot_retry_outside_remaining_claims(unavailable_proxy: None) -> None:
    async def run() -> None:
        wire = HTTPWire()
        for _ in range(2):
            with pytest.raises(ReadError, match=Failure.BUDGET):
                await wire.get(_BOOK, ReadLimits(requests=1))
        assert wire.attempts == wire.disconnected == 1 and wire.direct == 0
        await wire.close()
        observed = HTTPWire()
        with pytest.raises(ReadError, match=Failure.UNAVAILABLE):
            await observed.get(_BOOK, ReadLimits(750, 5000, 3000, 65536, 10, 3600000, 5000, True))
        assert observed.attempts == observed.disconnected == 1 and observed.direct == 0
        await observed.close()

    asyncio.run(run())


@pytest.mark.parametrize("budget", [1, 2])
def test_probe_fallback_consumes_a_separate_request(unavailable_proxy: None, budget: int) -> None:
    async def run() -> None:
        wire = HTTPWire()
        client = PublicCCXT("okx", ReadLimits(requests=budget), wire=wire)
        try:
            if budget == 2:
                assert await client._fetch(_BOOK) == {"code": "0", "data": []}
                assert [r.outcome for r in client.evidence] == [Failure.UNAVAILABLE, "OK"]
            with pytest.raises(ReadError, match=Failure.BUDGET):
                await client._fetch(_BOOK)
            assert len(client.evidence) == wire.attempts == wire.disconnected == budget
            assert wire.direct == budget - 1
        finally:
            await client.close()

    asyncio.run(run())


@pytest.mark.parametrize("budget", [1, 3])
def test_native_fallback_and_final_unpaired_request(unavailable_proxy: None, budget: int) -> None:
    async def run() -> None:
        wire = HTTPWire()
        audit = []

        async def record(receipt: dict[str, Any]) -> None:
            audit.append(receipt)

        client = PublicClient("okx", record, Budget(requests=budget), wire=wire)
        try:
            if budget == 3:
                assert await client._fetch(_BOOK) == {"code": "0", "data": []}
                assert audit[0]["failed"] and audit[1]["status"] == 200
                client.last_request = 0
            with pytest.raises(PublicBoundary, match="budget"):
                await client._fetch(_BOOK)
            assert audit[-1]["failed"]
            assert [r["attempt"] for r in audit] == list(range(1, budget + 1))
            assert client.requests == wire.attempts == wire.disconnected == budget
            assert wire.direct == budget // 2
        finally:
            await client.close()

    asyncio.run(run())


def test_http_reads_bounded_chunks_disables_redirects_and_closes(
    monkeypatch: pytest.MonkeyPatch,
    async_sockets: None,
) -> None:
    class Content:
        read_chunks = 0

        async def iter_chunked(self, size: int) -> AsyncIterator[bytes]:
            assert size == 16 * 1024
            for _ in range(10):
                self.read_chunks += 1
                yield b"x" * 128

    class Response:
        status = 200
        content = Content()
        exited = False

        async def __aenter__(self) -> Response:
            return self

        async def __aexit__(self, *args: object) -> None:
            self.exited = True

    class Session:
        closed = False
        response = Response()

        def __init__(self, **kwargs: Any) -> None:
            assert kwargs["trust_env"] is False
            assert kwargs["cookie_jar"].__class__.__name__ == "DummyCookieJar"
            self.connector = kwargs["connector"]

        def get(self, url: str, **kwargs: Any) -> Response:
            assert kwargs["allow_redirects"] is False
            assert kwargs["timeout"].total == 15
            return self.response

        async def close(self) -> None:
            self.closed = True
            await self.connector.close()

    sessions: list[Session] = []

    def factory(**kwargs: Any) -> Session:
        session = Session(**kwargs)
        sessions.append(session)
        return session

    from pathlib import Path

    monkeypatch.setattr("grid.exchange.public_routes.SYSTEM_POOL", Path("/no-test-proxies"))
    monkeypatch.setattr("grid.exchange.ccxt_transport.aiohttp.ClientSession", factory)

    async def scenario() -> None:
        wire = HTTPWire(("http://fixture.invalid:1234",))
        try:
            with pytest.raises(ReadError, match=Failure.BUDGET):
                await wire.get("https://www.okx.com/", ReadLimits(response_bytes=256))
            assert len(sessions) == 1
            assert sessions[0].response.content.read_chunks == 3
            assert sessions[0].response.exited
        finally:
            await wire.close()
        assert sessions[0].closed

    asyncio.run(scenario())


def test_slow_public_wire_times_out_without_retry(async_sockets: None) -> None:
    class SlowWire:
        calls = 0
        canceled = False
        closed = False

        async def get(self, url: str, limits: ReadLimits) -> WireReply:
            self.calls += 1
            try:
                await asyncio.Event().wait()
            finally:
                self.canceled = True
            raise AssertionError("unreachable")

        async def close(self) -> None:
            self.closed = True

    async def scenario() -> None:
        wire = SlowWire()
        transport = PublicCCXT("okx", ReadLimits(timeout_ms=10), wire=wire)
        try:
            with pytest.raises(ReadError, match=Failure.TIMEOUT):
                await transport.load_markets(False)
            assert wire.calls == 1 and wire.canceled
            with pytest.raises(ReadError, match=Failure.CLOSED):
                await transport.load_markets(True)
        finally:
            await transport.close()
        assert wire.closed

    asyncio.run(scenario())
