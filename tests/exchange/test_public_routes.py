"""Public REST routing with invented proxy entries and no network sockets."""

from __future__ import annotations

import asyncio
import ssl
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest
from aiohttp_socks import ProxyConnector
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL as Address

from grid.exchange import public_routes
from grid.exchange.adapter import ReadLimits
from grid.exchange.ccxt_transport import HTTPWire, WireReply
from grid.exchange.models import Failure, ReadError

URL = "https://www.okx.com/api/v5/public/instruments?instType=SPOT"
SOCKS = "socks5://test:unused@proxy.invalid:8080"
HTTP = "http://proxy.invalid:8080"
Reply = int | Exception | tuple[int, Exception] | asyncio.Event


@pytest.fixture(autouse=True)
def pool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, async_sockets: None) -> Path:
    path = tmp_path / "routes"
    monkeypatch.setattr(public_routes, "SYSTEM_POOL", path)
    path.touch(mode=0o600)
    path.write_text(SOCKS)
    return path


@pytest.fixture
def replies(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Reply]]:
    """Real session/connector lifecycle, intercepted before the HTTP call."""
    pending: list[Reply] = []
    sessions: list[aiohttp.ClientSession] = []
    connectors: list[aiohttp.BaseConnector] = []

    @asynccontextmanager
    async def get(session: aiohttp.ClientSession, url: str, **kwargs: Any) -> AsyncIterator[Any]:
        assert pending, "unexpected HTTP attempt"
        assert not session._retry_connection
        assert all(s.closed for s in sessions) and all(c.closed for c in connectors)
        assert url == URL and session.headers.get("Connection") == "close"
        assert not session.trust_env and "unused" not in repr(session.headers)
        assert kwargs["ssl"] is True and kwargs["allow_redirects"] is False
        connector = session.connector
        assert connector is not None and connector.force_close and connector.limit == 1
        if kwargs["proxy"]:
            assert kwargs["proxy"] == HTTP and not isinstance(connector, ProxyConnector)
        elif not sessions:
            assert isinstance(connector, ProxyConnector)
        sessions.append(session)
        connectors.append(connector)
        action = pending.pop(0)
        if isinstance(action, Exception):
            raise action
        if isinstance(action, asyncio.Event):
            action.set()
            await asyncio.Future()
            raise AssertionError("cancellation expected")
        status, error = action if isinstance(action, tuple) else (action, None)

        async def read(size: int) -> AsyncIterator[bytes]:
            yield b"response"
            if error is not None:
                raise error

        yield SimpleNamespace(
            status=status,
            headers={"Retry-After": "120"},
            content=SimpleNamespace(iter_chunked=read),
        )

    monkeypatch.setattr(aiohttp.ClientSession, "get", get)
    yield pending
    assert all(s.closed for s in sessions) and all(c.closed for c in connectors)
    assert not pending


def test_all_500_socks_routes_rotate_once_before_reuse_and_refresh(pool: Path) -> None:
    expected = [f"socks5://test:unused@proxy-{i}.invalid:8080" for i in range(500)]
    pool.write_text("\n".join(expected + expected[:1]).replace("socks5:", "socks5h:"))
    assert public_routes.next_proxy() == expected[0]
    # A caller with another proxy list cannot rewind the shared default rotation.
    assert public_routes.next_proxy((HTTP,)) == HTTP
    assert [public_routes.next_proxy() for _ in range(499)] == expected[1:]
    assert public_routes.next_proxy() == expected[0]
    pool.write_text(SOCKS)
    assert public_routes.next_proxy() == SOCKS


@pytest.mark.parametrize("case", ["absent", "empty", "exposed", "invalid", "symlink"])
def test_invalid_pool_is_not_a_connection_outage(
    pool: Path, case: str, replies: list[Reply]
) -> None:
    if case == "absent":
        pool.unlink()
    elif case == "empty":
        pool.write_text("\n")
    elif case == "exposed":
        pool.chmod(0o644)
    elif case == "invalid":
        pool.write_text(SOCKS + "\nhttp://test:unused@proxy.invalid:80")
    else:
        target = pool.rename(pool.with_suffix(".original"))
        pool.symlink_to(target)
    wire = HTTPWire()
    with pytest.raises(ReadError, match=Failure.POLICY) as caught:
        asyncio.run(wire.get(URL, ReadLimits()))
    assert "unused" not in str(caught.value)
    assert wire.attempts == wire.direct == 0


def test_explicit_http_route_must_be_credential_free(pool: Path, replies: list[Reply]) -> None:
    pool.unlink()
    replies.append(200)
    assert asyncio.run(HTTPWire((HTTP,)).get(URL, ReadLimits())).status == 200
    with pytest.raises(ReadError, match=Failure.POLICY):
        public_routes.next_proxy(("http://test:unused@proxy.invalid:8080",))


@pytest.mark.parametrize(
    "url",
    [
        "https://untrusted.invalid/public",
        URL.replace("https:", "http:"),
        URL + "&apiKey=unused",
        URL + "&signature=unused",
    ],
)
def test_public_route_refuses_untrusted_requests(url: str, replies: list[Reply]) -> None:
    wire = HTTPWire()
    with pytest.raises(ReadError, match=Failure.POLICY):
        asyncio.run(wire.get(url, ReadLimits()))
    assert wire.attempts == wire.direct == 0


@pytest.mark.parametrize("error", [ConnectionError(SOCKS), TimeoutError(SOCKS)])
def test_connect_failure_closes_proxy_before_single_direct_attempt(
    replies: list[Reply], error: Exception
) -> None:
    replies.extend([error, 200])
    wire = HTTPWire()
    assert asyncio.run(wire.get(URL, ReadLimits())) == WireReply(200, b"response")
    assert wire.attempts == wire.disconnected == 2 and wire.direct == 1
    asyncio.run(wire.close())
    with pytest.raises(ReadError):
        asyncio.run(wire.get(URL, ReadLimits()))


def test_outage_of_both_routes_stops_after_two_attempts(replies: list[Reply]) -> None:
    replies.extend([ConnectionError(SOCKS), TimeoutError()])
    wire = HTTPWire()
    with pytest.raises(ReadError, match=Failure.UNAVAILABLE):
        asyncio.run(wire.get(URL, ReadLimits()))
    assert wire.attempts == wire.disconnected == 2 and wire.direct == 1


@pytest.mark.parametrize("status", [200, 302, 403, 418, 429, 503])
def test_http_reply_does_not_trigger_direct_attempt(replies: list[Reply], status: int) -> None:
    replies.append(status)
    wire = HTTPWire()
    result = asyncio.run(wire.get(URL, ReadLimits()))
    # retry_after includes a one-second safety margin for clock granularity.
    assert result == WireReply(status, b"response", 121_000 if status in (418, 429) else None)
    assert wire.attempts == wire.disconnected == 1 and wire.direct == 0


@pytest.mark.parametrize("status", [403, 429])
def test_connect_refusal_is_not_a_network_outage(
    replies: list[Reply], pool: Path, status: int
) -> None:
    pool.write_text(HTTP)
    info = aiohttp.RequestInfo(Address(HTTP), "CONNECT", CIMultiDictProxy(CIMultiDict()))
    replies.append(aiohttp.ClientHttpProxyError(info, (), status=status, message="denied"))
    wire = HTTPWire()
    with pytest.raises(ReadError):
        asyncio.run(wire.get(URL, ReadLimits()))
    assert wire.attempts == wire.disconnected == 1 and wire.direct == 0


@pytest.mark.parametrize(
    "error",
    [
        ssl.SSLError(SOCKS),
        aiohttp.ServerFingerprintMismatch(b"expected", b"other", "exchange.invalid", 443),
        (403, TimeoutError(SOCKS)),
        (429, ConnectionError(SOCKS)),
    ],
)
def test_tls_or_interrupted_response_must_not_retry_directly(
    replies: list[Reply], error: Reply
) -> None:
    replies.append(error)
    wire = HTTPWire()
    with pytest.raises(ReadError) as caught:
        asyncio.run(wire.get(URL, ReadLimits()))
    assert "unused" not in str(caught.value)
    assert wire.attempts == wire.disconnected == 1 and wire.direct == 0


def test_cancellation_closes_sessions_without_starting_another_route(replies: list[Reply]) -> None:
    async def run() -> None:
        wire = HTTPWire()
        entered = asyncio.Event()
        replies.append(entered)
        pending = asyncio.create_task(wire.get(URL, ReadLimits()))
        await asyncio.wait_for(entered.wait(), 2)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert wire.attempts == wire.disconnected == 1 and wire.direct == 0

    asyncio.run(run())


@pytest.mark.parametrize(
    "url",
    [
        "https://open-api.bingx.com/openApi/spot/v1/common/symbols",
        "https://api.kucoin.com/api/v2/symbols",
        "https://sapi.xt.com/v4/public/symbol",
    ],
)
@pytest.mark.parametrize("outcome", [200, 302, 403, 429, "timeout"])
def test_direct_public_origins_never_consult_pool_or_retry(
    monkeypatch: pytest.MonkeyPatch, url: str, outcome: int | str
) -> None:
    def no_proxy(*args: Any) -> None:
        pytest.fail("a direct public venue must not read the proxy inventory")

    wire = HTTPWire()
    monkeypatch.setattr(public_routes, "next_proxy", no_proxy)
    sessions = []

    @asynccontextmanager
    async def get(session: aiohttp.ClientSession, target: str, **kwargs: Any) -> AsyncIterator[Any]:
        assert target == url and kwargs["proxy"] is None
        assert not session._retry_connection
        assert not session.trust_env and session.headers == {"Connection": "close"}
        assert not kwargs["allow_redirects"] and kwargs["ssl"]
        assert not isinstance(session.connector, ProxyConnector)
        assert isinstance(session.cookie_jar, aiohttp.DummyCookieJar)
        sessions.append(session)
        if outcome == "timeout":
            raise TimeoutError

        async def read(size: int) -> AsyncIterator[bytes]:
            yield b"public"

        yield SimpleNamespace(
            status=outcome, headers={}, content=SimpleNamespace(iter_chunked=read)
        )

    monkeypatch.setattr(aiohttp.ClientSession, "get", get)
    if outcome == "timeout":
        with pytest.raises(ReadError) as exc:
            asyncio.run(wire.get(url, ReadLimits()))
        assert exc.value.failure == Failure.UNAVAILABLE
    else:
        assert asyncio.run(wire.get(url, ReadLimits())).status == outcome
    assert len(sessions) == wire.attempts == wire.direct == wire.disconnected == 1
    assert sessions[0].closed
