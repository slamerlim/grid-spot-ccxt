"""Dormant HTX conditional orders cannot be inferred from ordinary spot rows."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from grid.exchange.order_audit import HTX_PENDING_PATH
from grid.exchange.spot import AccountRead, CCXTSpotTransport
from tests.live.test_account_sync import venue_replies
from tests.live.test_okx_htx_account import NativeWire, confirmations, connection
from tests.live.test_spot_snapshot import BTC

ROSTER = {BTC: "btcusdt"}
EMPTY = {"code": 200, "data": []}


def pages() -> list[Any]:
    replies = venue_replies("htx")
    replies[0]["data"]["id"] = 87654
    return replies


def test_htx_pending_checks_the_dedicated_account_before_regular_orders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        replies = pages()
        wire = NativeWire(monkeypatch, "htx", *replies, replies[0])
        wire.htx_pending = EMPTY
        t = CCXTSpotTransport("htx", "invented")
        try:
            read = AccountRead(t, ROSTER, native_scope="account", revision=lambda: 1)
            assert await read.advance(1) is None
            assert await read.advance(1) is None
            assert wire.frames[-1] == dict(
                path=HTX_PENDING_PATH,
                api=["spot", "private"],
                method="GET",
                params=dict(accountId=87654, limit=1),
            )
            assert wire.sent[-1] == "/" + HTX_PENDING_PATH
            result = await read.advance()
            assert result and result["htx_pending_clear"] is True
            assert result["source"] == "private_rest" and result["complete"] is False
            assert read.requests == len(wire.sent) == 6 and not wire.replies
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "reply",
    [
        dict(code=200, data=[dict(accountId=87654, orderStatus="created", symbol="ethusdt")]),
        dict(EMPTY, nextId=99),
        dict(EMPTY, message="partial"),
        dict(EMPTY, code="200"),
        dict(EMPTY, data={}),
        dict(EMPTY, status="error"),
    ],
)
def test_htx_unproven_inventory_refuses_otherwise_valid_full_read(
    monkeypatch: pytest.MonkeyPatch, reply: dict[str, Any]
) -> None:
    async def run() -> None:
        replies = pages()
        wire = NativeWire(monkeypatch, "htx", *replies, replies[0])
        wire.htx_pending = reply
        t = CCXTSpotTransport("htx", "invented")
        try:
            read = AccountRead(t, ROSTER, native_scope="account", revision=lambda: 1)
            with pytest.raises(ValueError):
                await read.advance()
            assert read.requests == len(wire.sent) == 2 and wire.sent[-1] == "/" + HTX_PENDING_PATH
            assert len(wire.replies) == 4
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "extra", ["accountId=12345&limit=1", "accountId=87654&limit=1&symbol=btcusdt"]
)
def test_changed_htx_signed_inventory_scope_cannot_reach_http(
    monkeypatch: pytest.MonkeyPatch, extra: str
) -> None:
    async def run() -> None:
        wire = NativeWire(monkeypatch, "htx", pages()[0])
        wire.htx_pending = EMPTY
        t = CCXTSpotTransport("htx", "invented")
        try:
            sign = t._client.sign

            def changed(*args: Any) -> dict[str, Any]:
                result: dict[str, Any] = sign(*args)
                if args[0] == HTX_PENDING_PATH:
                    result["url"] = result["url"].partition("?")[0] + "?" + extra
                return result

            monkeypatch.setattr(t._client, "sign", changed)
            read = AccountRead(t, ROSTER, native_scope="account", revision=lambda: 1)
            with pytest.raises(PermissionError):
                await read.advance()
            assert read.requests == 2 and len(wire.sent) == 1
        finally:
            await t.close()

    asyncio.run(run())


def test_htx_symbol_read_does_not_refresh_conditional_inventory() -> None:
    async def run() -> None:
        t = CCXTSpotTransport("htx", "invented", mock_responses=venue_replies("htx"))
        try:
            read = AccountRead(t, ROSTER, native_scope="symbol", revision=lambda: 1)
            result = await read.advance()
            assert result and "htx_pending_clear" not in result
            assert read.requests == 4 and not t._replies
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(("event", "status"), [("trigger", "rejected"), ("deletion", "canceled")])
def test_htx_conditional_notification_invalidates_account_scope_without_disconnect(
    monkeypatch: pytest.MonkeyPatch, event: str, status: str
) -> None:
    async def run() -> None:
        async with connection(monkeypatch, "htx") as (stream, _, peer):
            for message in confirmations("htx"):
                peer.on_message_callback(peer, message)
            assert stream.ready
            row = dict(
                eventType=event,
                orderStatus=status,
                clientOrderId="foreign-conditional",
                orderSide="sell",
                symbol="ethusdt",
                lastActTime=1700000000000,
            )
            peer.on_message_callback(peer, dict(action="push", ch="orders#ethusdt", data=row))
            (hint,) = stream.drain()
            assert stream.ready and not stream.gap and hint.symbols == ()
            peer.on_message_callback(
                peer, dict(action="push", ch="orders#ethusdt", data=dict(row, accountId=999))
            )
            assert stream.gap and not stream.ready

    asyncio.run(run())
