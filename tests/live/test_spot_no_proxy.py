"""No account operation may borrow a public route or consult proxy callbacks."""

import asyncio
from typing import Any

import pytest

from grid.exchange.spot import CCXTSpotTransport


def forbidden(*args: Any, **kwargs: Any) -> None:
    pytest.fail("route callback or SDK method invoked")


def test_private_transport_rejects_proxy_settings_before_preflight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        t = CCXTSpotTransport("okx", "invented", mock_responses=[{}])
        try:
            monkeypatch.setattr(t._sdk, "private", forbidden)
            monkeypatch.setattr(t._sdk, "prepare", forbidden)
            # Discover all proxy settings exposed by this SDK revision.
            fields = {
                name
                for name in dir(t._client)
                if ("prox" in name.lower() or name.endswith("trust_env"))
                and not callable(getattr(t._client, name))
            }
            assert {"httpProxy", "proxyUrlCallback", "aiohttp_trust_env"} <= fields
            for field in fields | {"session", "tcp_connector", "aiohttp_socks_connector"}:
                with monkeypatch.context() as patch:
                    value = forbidden if "callback" in field.lower() else True
                    patch.setattr(t._client, field, value)
                    with pytest.raises(PermissionError, match="proxy"):
                        await t.balances()
            t._client.options["httpsProxyCallback"] = forbidden
            with pytest.raises(PermissionError, match="proxy"):
                await t.order("BTC/USDT", "BTC-USDT", "1")
            for stream in ("open", "closed", "trades"):
                with pytest.raises(PermissionError, match="proxy"):
                    await t.page(stream, "BTC/USDT", "BTC-USDT")
            for kind in ("PlaceLimit", "Cancel"):
                with pytest.raises(PermissionError, match="proxy"):
                    await t.execute(
                        dict(venue="okx", account="invented", kind=kind, symbol="BTC/USDT")
                    )
            assert t._replies and len(t._replies) == 1
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("during_replay", [False, True])
def test_route_changes_cannot_consume_a_reply(
    monkeypatch: pytest.MonkeyPatch, during_replay: bool
) -> None:
    async def run() -> None:
        t = CCXTSpotTransport("okx", "invented", mock_responses=[{"code": "0", "data": []}])
        original = t._client.fetch_open_orders
        calls = 0

        async def fetch(*args: Any, **kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            if calls == (2 if during_replay else 1):
                t._client.proxyUrlCallback = forbidden
            return await original(*args, **kwargs)

        try:
            monkeypatch.setattr(t._client, "fetch_open_orders", fetch)
            with pytest.raises(PermissionError, match="proxy"):
                await t.page("open", "BTC/USDT", "BTC-USDT")
            assert calls == (2 if during_replay else 1)
            assert t._replies and len(t._replies) == 1
        finally:
            await t.close()

    asyncio.run(run())


def test_process_environment_cannot_route_private_operations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:8000")

    async def run() -> None:
        with pytest.raises(PermissionError, match="disabled"):
            CCXTSpotTransport("okx", "invented")
        t = CCXTSpotTransport("okx", "invented", mock_responses=[{"code": "0", "data": []}])
        try:
            assert t._client.trust_env is t._client.aiohttp_trust_env is False
            assert await t.page("open", "BTC/USDT", "BTC-USDT") == []
            assert t._client.session is None
        finally:
            await t.close()

    asyncio.run(run())
