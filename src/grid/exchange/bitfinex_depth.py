"""Require Bitfinex's own WS timestamp on spot books.

https://docs.bitfinex.com/docs/ws-general
https://docs.bitfinex.com/docs/ws-websocket-checksum
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from grid.exchange.models import Failure, ReadError, integer, money

if TYPE_CHECKING:
    from grid.exchange.market_stream import PublicMarketStream

_CHECKSUM = 131072
_FLAGS = 32768 | 65536 | _CHECKSUM  # TIMESTAMP, SEQ_ALL, OB_CHECKSUM


def install_bitfinex_depth(stream: PublicMarketStream) -> None:
    """Configure each new public socket before the first subscription on it."""
    client = stream._client
    get_socket = client.client
    symbols = {m.raw_id: key for key, m in stream.markets.items()}

    def public_socket(url: str) -> Any:
        cached = url in (client.clients or {})
        peer = get_socket(url)
        if not cached:
            _configure(stream, peer, symbols)
        return peer

    client.client = public_socket


def _configure(stream: PublicMarketStream, peer: Any, symbols: dict[str, str]) -> None:
    client = stream._client
    send, receive = peer.send, peer.on_message_callback
    lock = asyncio.Lock()
    sent = confirmed = False
    sequence = 0

    async def transmit(message: Any) -> None:
        nonlocal sent
        if isinstance(message, dict) and message.get("event") == "subscribe" and not sent:
            async with lock:
                if not sent:
                    await send({"event": "conf", "flags": _FLAGS})
                    sent = True
        # CCXT 4.5.91 otherwise replaces all three flags after each book's
        # first update. Keep its checksum validation installed.
        if sent and message == {"event": "conf", "flags": _CHECKSUM}:
            return
        await send(message)

    def route(message: Any) -> None:
        nonlocal confirmed, sequence
        if isinstance(message, dict):
            event = message.get("event")
            if event == "conf":
                if (
                    not sent
                    or confirmed
                    or message.get("status") != "OK"
                    or type(message.get("flags")) is not int
                    or message["flags"] != _FLAGS
                ):
                    raise ReadError(Failure.INCOMPLETE)
                confirmed = True
                return
            if event == "subscribed" and message.get("channel") == "book":
                key = message.get("symbol")
                channel = str(integer(message.get("chanId"), 1, 2**63 - 1))
                if (
                    not confirmed
                    or key not in symbols
                    or channel in peer.subscriptions
                    or "book:" + key not in peer.subscriptions
                    or message.get("pair") != key[1:]
                    or message.get("prec") != "P0"
                    or message.get("freq") != "F0"
                    or message.get("len") != "25"
                ):
                    raise ReadError(Failure.MALFORMED)
                symbol = symbols[key]
                client.orderbooks.pop(symbol, None)
                stream._nonces.pop(symbol, None)
            receive(peer, message)
            return

        if not confirmed or not isinstance(message, list) or len(message) < 4:
            raise ReadError(Failure.INCOMPLETE)
        # Sequence numbers cover every array on the socket, including other
        # channels and heartbeats that may precede a subscription confirmation.
        channel = str(integer(message[0], 1, 2**63 - 1))
        sequence = integer(message[-2], sequence + 1, sequence + 1)
        stamp = integer(message[-1], 10**12, 10**13 - 1)
        if message[1] == "hb":
            return
        sub = peer.subscriptions.get(channel)
        if not isinstance(sub, dict):
            raise ReadError(Failure.INCOMPLETE)
        if sub.get("channel") != "book":
            receive(peer, message[:-2])
            return
        symbol = symbols[sub["symbol"]]
        book = client.orderbooks.get(symbol)
        if message[1] == "cs":
            if book is None or len(message) != 5:
                raise ReadError(Failure.INCOMPLETE)
            integer(message[2], -(2**31), 2**31 - 1)
            receive(peer, message[:-2])
            if symbol not in client.orderbooks:
                book["timestamp"] = None
                raise ReadError(Failure.INCOMPLETE)
            return

        if len(message) != 4 or not isinstance(message[1], list):
            raise ReadError(Failure.MALFORMED)
        snapshot = book is None
        levels = message[1] if snapshot else [message[1]]
        if not 1 <= len(levels) <= 50:
            raise ReadError(Failure.MALFORMED)
        for level in levels:
            if not isinstance(level, list) or len(level) != 3:
                raise ReadError(Failure.MALFORMED)
            count = integer(level[1], 1 if snapshot else 0, 2**31 - 1)
            quantity = money(level[2], signed=True)
            if not quantity or (count == 0 and abs(quantity) != 1):
                raise ReadError(Failure.MALFORMED)
        if (
            not 0 <= stream.clock() - stamp <= stream.age
            or stamp < stream._stamps.get(symbol, 0)
            or (book is not None and stamp < book["timestamp"])
        ):
            raise ReadError(Failure.STALE)
        # The pinned handler mutates the exact counted book and resolves its
        # future synchronously. Attach provenance before yielding to the waiter.
        receive(peer, message[:-2])
        book = client.orderbooks[symbol]
        if snapshot and len(book["bids"]) + len(book["asks"]) != len(levels):
            raise ReadError(Failure.MALFORMED)
        book["timestamp"] = stamp
        book["nonce"] = sequence

    def handle(socket: Any, message: Any) -> None:
        if (client.clients or {}).get(socket.url) is not socket:
            return
        try:
            route(message)
        except (ReadError, ValueError, ArithmeticError, KeyError, TypeError, IndexError):
            # A gap anywhere on this socket can hide a delta for any pair.
            # Invalidate unconsumed futures too. CCXT reopens on the next watch.
            stream.calls["bitfinex_depth_invalid"] += 1
            for book in client.orderbooks.values():
                book["timestamp"] = None
            client.orderbooks.clear()
            peer.on_error(ReadError(Failure.INCOMPLETE))

    peer.send = transmit
    peer.on_message_callback = handle
