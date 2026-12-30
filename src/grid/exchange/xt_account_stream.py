"""Narrow XT guards for the pinned CCXT Pro spot account reader.

XT's account notifications carry neither a contiguous account sequence nor
complete fee evidence. They only invalidate the corresponding REST facts.
https://doc.xt.com/docs/spot/WebSocket%20Private/GetWsToken
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from grid.exchange.models import Failure, ReadError, integer, mapping, money, token
from grid.exchange.spot import _success
from grid.exchange.xt_orders import identifier

_TOPICS = ("balance", "order", "trade")
_URL = "wss://stream.xt.com/private"


def _check_push(client: Any, message: dict[str, Any]) -> str | None:
    """Refuse ambiguous routing before the SDK drops native spot fields."""
    data = mapping(message["data"])
    topic = message["topic"]
    stamp = integer(data["t"], 1, 2**63 - 1)
    if (
        topic not in _TOPICS
        or data.get("z", "SPOT") != "SPOT"
        or data.get("bizType", "SPOT") != "SPOT"
        or not {"coin", "symbol", "positionSide", "orderId", "tradeId"}.isdisjoint(data)
    ):
        raise ReadError(Failure.MALFORMED)
    if topic == "balance":
        # CCXT otherwise maps LEVER balances onto the same currency cache.
        token(data["c"])
        if (
            message["event"] != "balance"
            or data["z"] != "SPOT"
            or money(data["f"]) > money(data["b"])
        ):
            raise ReadError(Failure.MALFORMED)
        return identifier(data["a"])

    raw_id = token(data["s"])
    if raw_id not in client.markets_by_id or message["event"] not in (topic, f"{topic}@{raw_id}"):
        raise ReadError(Failure.MALFORMED)
    identifier(data["i"])
    money(data["p"], positive=True)
    if topic == "trade":
        # Without oi the SDK sends the update to the public trade handler.
        identifier(data["oi"])
        money(data["q"], positive=True)
    else:
        integer(data["ct"], 1, stamp)
        # The SDK's order type here is the market type, not the order kind.
        if (
            data["tp"] != "LIMIT"
            or data["sd"] not in ("BUY", "SELL")
            or data["st"]
            not in ("NEW", "PARTIALLY_FILLED", "FILLED", "CANCELED", "REJECTED", "EXPIRED")
            or money(data["eq"]) > money(data["oq"], positive=True)
        ):
            raise ReadError(Failure.MALFORMED)
    return None


def install(
    client: Any, invalidate: Callable[[], None], acknowledge: Callable[[str], None] | None = None
) -> None:
    """Guard one fresh, private-only session before its first SDK subscription."""
    if client.id != "xt" or client.clients or client.urls["api"]["ws"]["spot"] + "/private" != _URL:
        raise ReadError(Failure.POLICY)
    issue = client.privateSpotPostWsToken
    dispatch = client.handle_message
    deadline: float | None = None
    account: str | None = None
    acknowledged: set[str] = set()
    failed = False

    def fail(peer: Any) -> None:
        nonlocal failed
        if not failed:
            failed = True
            invalidate()
        peer.reject(ReadError(Failure.INCOMPLETE))

    async def checked_token() -> dict[str, Any]:
        nonlocal deadline
        # CCXT single-flights all three watches. Never reissue a token to
        # recover a broken stream in place, even if the SDK drops its cache.
        if failed or deadline is not None:
            raise ReadError(Failure.AUTH)
        deadline = 0.0
        expires = time.monotonic() + 2 * 86400
        reply = await issue()
        _success("xt", reply)
        key = mapping(reply["result"]).get("accessToken")
        if (
            failed
            or type(key) is not str
            or not 1 <= len(key) <= 8192
            or not key.isascii()
            or not key.isprintable()
            or " " in key
        ):
            raise ReadError(Failure.AUTH)
        deadline = expires
        return {"result": {"accessToken": key}}

    def receive(peer: Any, message: Any) -> None:
        nonlocal account
        try:
            if failed or peer.url != _URL or not deadline or time.monotonic() >= deadline:
                fail(peer)
                return
            if message == "pong" or message == {"event": "pong"}:
                # Pinned Python client has no onPong() method.
                peer.lastPong = client.milliseconds()
                return
            if "code" in message:
                # CCXT otherwise silently ignores rejected spot subscriptions.
                if (
                    str(message["code"]) != "0"
                    or str(message.get("msg", "success")).lower() != "success"
                    or message.get("method", "subscribe") != "subscribe"
                    or "data" in message
                    or "event" in message
                ):
                    fail(peer)
                    return
                for topic in _TOPICS:
                    subscription = peer.subscriptions.get(topic + "::spot")
                    if subscription and message["id"] == subscription["id"]:
                        acknowledged.add(topic)
                        if acknowledge is not None:
                            acknowledge("balance" if topic == "balance" else topic + "s")
                        return
                fail(peer)
                return
            aid = _check_push(client, message)
            if aid is not None:
                if account is not None and account != aid:
                    fail(peer)
                    return
                account = aid
            dispatch(peer, message)
        except Exception:
            # Never echo remote error text or a private payload to waiters.
            fail(peer)

    def ping(peer: Any) -> str:
        # The SDK runs this after the first keepalive interval. Its default
        # implementation marks a pong on send, hiding dead connections.
        if not deadline or time.monotonic() >= deadline or len(acknowledged) != len(_TOPICS):
            fail(peer)
        return "ping"

    client.privateSpotPostWsToken = checked_token
    client.handle_message = receive
    client.ping = ping
