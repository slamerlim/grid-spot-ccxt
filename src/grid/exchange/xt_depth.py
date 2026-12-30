"""Validate XT spot depth_update before the pinned CCXT book can be published.

https://doc.xt.com/docs/spot/WebSocket%20Public/OrderbookManage
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from grid.exchange.models import Failure, ReadError, integer, money

if TYPE_CHECKING:
    from grid.exchange.market_stream import PublicMarketStream

type Row = dict[str, Any]


def install_xt_depth(stream: PublicMarketStream) -> None:
    """Use the owner's existing bounded fallback as the snapshot, once per gap."""
    client = stream._client
    original = client.handle_message
    symbols = {m.raw_id: key for key, m in stream.markets.items()}
    queues: dict[str, list[Row]] = {}
    high: dict[str, int] = {}
    loading: set[str] = set()
    books = client.orderbooks

    def stamp(value: Any) -> int:
        now = stream.clock()
        return integer(value, max(1, now - stream.age), now)

    def advance(book: Any, data: Row) -> bool:
        # Drop deltas already included in the snapshot. Only the first
        # applied range can straddle its final update ID.
        expected = book["nonce"] + 1
        if book["snapshot"] and data["i"] < expected:
            return False
        if data["fi"] > expected:
            # A second reply at the old nonce cannot recover a known hole.
            high[book["symbol"]] = data["i"]
            raise ReadError(Failure.STALE)
        if (not book["snapshot"] and data["fi"] != expected) or data["t"] < book["timestamp"]:
            raise ReadError(Failure.STALE)
        client.handle_book_delta(book, data)  # Existing exact SDK prices and zero removals.
        book["timestamp"] = data["t"]
        book["snapshot"] = False
        # Only the first 500 levels were in the snapshot. If deletions
        # expose an unknown tail in the published 100, require a fresh GET.
        for side, closer in (("bids", max), ("asks", min)):
            levels = book[side]
            edge = book["edges"].get(side)
            if len(levels) >= 500:
                price = levels[499][0]
                book["edges"][side] = price if edge is None else closer(edge, price)
            if edge is not None and (
                len(levels) < 100 or closer(edge, levels[99][0]) != levels[99][0]
            ):
                raise ReadError(Failure.INCOMPLETE)
        book.limit()
        if not book["bids"] or not book["asks"] or book["bids"][0][0] >= book["asks"][0][0]:
            raise ReadError(Failure.MALFORMED)
        return True

    def route(peer: Any, message: Any) -> None:
        event = message.get("event") if isinstance(message, dict) else None
        if not isinstance(event, str) or not event.startswith("depth_update@"):
            if isinstance(message, dict) and message.get("topic") in ("depth", "depth_update"):
                return  # A limited snapshot's t can be its update ID, not exchange time.
            original(peer, message)
            return
        raw_id = event.removeprefix("depth_update@")
        symbol = symbols.get(raw_id)
        if symbol is None:
            return
        key = event + "::spot"
        data = message.get("data")
        book = books.get(symbol)
        try:
            if (
                message.get("topic") != "depth_update"
                or "code" in message
                or not isinstance(data, dict)
                or data.get("s") != raw_id
                or not data.keys() <= {"s", "t", "i", "fi", "a", "b"}
                or not (data.get("a") or data.get("b"))
            ):
                raise ReadError(Failure.MALFORMED)
            stamp(data.get("t"))
            integer(data.get("fi"), 1, integer(data.get("i"), 1, 2**63 - 1))
            for key_side in ("a", "b"):
                side = data.get(key_side, [])
                if (
                    not isinstance(side, list)
                    or len(side) > 1000
                    or any(not isinstance(level, list) or len(level) != 2 for level in side)
                    or len({money(level[0], positive=True) for level in side}) != len(side)
                ):
                    raise ReadError(Failure.MALFORMED)
            if book is None:
                # CCXT 4.5.91 waits for 26 frames then spawns its own GET.
                # Wake the regular book recovery immediately on the first.
                first = symbol not in queues
                queue = queues.setdefault(symbol, [])
                if len(queue) >= 64:
                    raise ReadError(Failure.INCOMPLETE)
                queue.append(data)
                if first and symbol not in loading:
                    peer.reject(ReadError(Failure.INCOMPLETE), key)
            elif advance(book, data):
                high[symbol] = book["nonce"]
                peer.resolve(book, key)
        except ReadError as error:
            stream.calls["xt_depth_invalid"] += 1
            queues.pop(symbol, None)
            if book is not None:
                books.pop(symbol, None)
                book["timestamp"] = None  # Invalidate an unconsumed SDK future too.
            peer.reject(error, key)

    async def snapshot(symbol: str, limit: int | None = None, params: Any = None) -> Row:
        stream._guard()
        if symbol not in stream.markets or params or limit not in (None, 20, 500):
            raise ReadError(Failure.POLICY)
        if symbol in loading:
            raise ReadError(Failure.BUSY)
        loading.add(symbol)
        raw_id = stream.markets[symbol].raw_id
        books.pop(symbol, None)
        queue = queues.setdefault(symbol, [])
        try:
            reply = await client.publicSpotGetDepth({"symbol": raw_id, "limit": 500})
            stream._guard()
            raw = reply.get("result") if isinstance(reply, dict) else None
            if (
                not isinstance(raw, dict)
                or type(reply.get("rc")) is not int
                or reply["rc"] != 0
                or reply.get("mc") != "SUCCESS"
                or raw.get("symbol", raw_id) != raw_id
                or queues.get(symbol) is not queue
            ):
                raise ReadError(Failure.MALFORMED)
            nonce = integer(raw.get("lastUpdateId"), high.get(symbol, 1), 2**63 - 1)
            for key in ("asks", "bids"):
                rows = raw.get(key)
                if (
                    not isinstance(rows, list)
                    or not 1 <= len(rows) <= 500
                    or any(not isinstance(row, list) or len(row) != 2 for row in rows)
                ):
                    raise ReadError(Failure.MALFORMED)
            parsed = client.parse_order_book(raw, symbol, stamp(raw.get("timestamp")))
            book = client.order_book(dict(parsed, nonce=nonce, snapshot=True), 500)
            book["edges"] = {k: book[k][-1][0] for k in ("asks", "bids") if len(book[k]) == 500}
            if (
                any(len(book[k]) != len(raw[k]) for k in ("bids", "asks"))
                or book["bids"][0][0] >= book["asks"][0][0]
            ):
                raise ReadError(Failure.MALFORMED)
            for data in queue:
                advance(book, data)
            if book["timestamp"] < stream._stamps.get(symbol, 0):
                raise ReadError(Failure.STALE)
            high[symbol] = book["nonce"]
            books[symbol] = book
            return dict(book)
        finally:
            loading.remove(symbol)
            if queues.get(symbol) is queue:
                del queues[symbol]

    client.handle_message = route
    client.fetch_order_book = snapshot
