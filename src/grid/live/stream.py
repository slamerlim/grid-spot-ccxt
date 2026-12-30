"""Continuous public subscriptions. Only the supervisor applies their data."""

from __future__ import annotations

import asyncio
from itertools import islice
from typing import Any

from grid.exchange.market_stream import BookPending, PublicMarketStream
from grid.live.feed import same_book_depth, stream_event
from grid.live.runtime import HOUR
from grid.live.selection import P12_HOURS


class Subscriptions:
    def __init__(
        self,
        source: PublicMarketStream,
        last_bars: dict[str, int],
        *,
        wake: asyncio.Event | None = None,
    ) -> None:
        self.wake = wake or asyncio.Event()
        self._accepted: dict[str, asyncio.Future[int]] = {}
        self.source = source
        self.books: dict[str, dict[str, Any]] = {}
        self._changed: set[str] = set()
        self._last: dict[str, dict[str, Any]] = {}
        self.bars: dict[str, list[list[Any]]] = {}
        self.failed: set[tuple[str, str]] = set()
        self._tasks: list[asyncio.Task[None]] = []
        for symbol in source.markets:
            self.failed.add((symbol, "book"))
            self._tasks.append(asyncio.create_task(self._read(symbol, "book", 0)))
            self._tasks.append(
                asyncio.create_task(self._read(symbol, "bars", last_bars.get(symbol, 0)))
            )

    def _queue_book(self, symbol: str, event: dict[str, Any]) -> None:
        prior = self._last.get(symbol)
        # A changed quote followed by a reversion is still a change.
        if prior is None or (
            prior["bids"] != event["bids"] or prior["asks"] != event["asks"] or "reference" in prior
        ):
            self._changed.add(symbol)
        self._last[symbol] = self.books[symbol] = event
        self.wake.set()

    def accept_bars(self, symbol: str, cursor: int) -> None:
        """Release the next page only after the owner has committed this one."""
        del self.bars[symbol]
        self._accepted.pop(symbol).set_result(cursor)

    def take_books(self, limit: int | None = None) -> dict[str, dict[str, Any]]:
        if limit is not None and len(self.books) > limit:
            names = list(islice(self.books, limit))
            books = {symbol: self.books.pop(symbol) for symbol in names}
            self._changed.difference_update(names)
            return books
        books, self.books = self.books, {}
        self._changed.clear()
        return books

    def pending_change(self, symbol: str, accepted: dict[str, Any] | None) -> bool:
        """A timestamp alone cannot invalidate an otherwise current P12 LIMIT."""
        event = self.books.get(symbol)
        if event is None:
            return False
        # The owner still checks the age of the original book at send time.
        # Never count a pending message as a freshness or liquidity refresh.
        return (
            symbol in self._changed
            or accepted is None
            or "reference" in event
            or not accepted["at"] < event["observed_ms"] <= self.source.clock()
            or event["bids"] != accepted["bids"]
            or event["asks"] != accepted["asks"]
        )

    async def _read(self, symbol: str, kind: str, since: int) -> None:
        source = self.source
        stamp = -1
        delay = 0.1
        while True:
            was_failed = (symbol, kind) in self.failed
            try:
                if kind == "book":
                    event = await stream_event(
                        source, source.markets[symbol], source.clock, source.age
                    )
                    if event["observed_ms"] > stamp:
                        self._queue_book(symbol, event)
                        stamp = event["observed_ms"]
                    else:
                        # A REST resnapshot and the previous WebSocket book
                        # may have the same exchange timestamp. Conflicting
                        # depth has no proven order at that timestamp.
                        if event["observed_ms"] == stamp and not same_book_depth(
                            self._last[symbol], event
                        ):
                            self.books.pop(symbol, None)
                            self._changed.discard(symbol)
                            raise ValueError("conflicting book at the same exchange timestamp")
                        await asyncio.sleep(0.01)
                        continue  # A repeat cannot clear an existing failure.
                else:
                    end = source.clock() // HOUR * HOUR
                    since = max(since, end - P12_HOURS * HOUR)
                    if since >= end:
                        self.failed.discard((symbol, kind))
                        await asyncio.sleep(max(0.001, (end + HOUR - source.clock()) / 1000))
                        continue
                    self.failed.add((symbol, kind))
                    rows = await source.bars(symbol, since)
                    if not rows:
                        raise ValueError("missing closed history")
                    accepted = asyncio.get_running_loop().create_future()
                    self._accepted[symbol] = accepted
                    self.bars[symbol] = rows
                    if rows[-1][0] + HOUR >= end:
                        self.failed.discard((symbol, kind))
                    self.wake.set()
                    since = await accepted
                    delay = 0.1
                    continue
                self.failed.discard((symbol, kind))
                delay = 0.1
                await asyncio.sleep(0)
            except BookPending:
                continue
            except Exception:
                # Never log raw exceptions or response payloads. An unavailable
                # stream cannot silently authorize a new exposure.
                if not was_failed:
                    self.wake.set()
                self.failed.add((symbol, kind))
                source.calls[kind + "_unavailable"] += 1
                await asyncio.sleep(delay)
                delay = min(5.0, delay * 2)

    async def close(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._accepted.clear()
        await self.source.close()
