"""Automatic paper observations. Only the supervisor commits the bounded queue."""

from __future__ import annotations

import asyncio
import math
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from itertools import islice
from pathlib import Path
from typing import Any

from grid.exchange.ccxt_transport import HTTPWire
from grid.exchange.market_stream import BookPending, PublicMarketStream, minute_page_size
from grid.exchange.models import Failure, ReadError
from grid.live import listings
from grid.live.feed import bind_price_rules, same_book_depth, stream_event
from grid.live.history import _digest
from grid.live.minute_history import DEFAULT_ROOT, dataset_path, minute_pages
from grid.live.mr import HOUR, MINUTE, QUARTER, listing_counts
from grid.live.store import MINUTE_RECORD, RECORD_LIMIT, MinuteBlock, decode, identity

type Row = dict[str, Any]
type ListingReceipt = tuple[str, str, str, tuple[str, str], int, int]
MONTH = 30 * 24 * HOUR


def _sources(path: Path, accounts: Row, limit: int) -> dict[str, Row]:
    """Bind reviewed archives only. No epochs, gap declarations or price overrides."""
    if not path.is_file():
        raise ValueError("minute source manifest unavailable")
    with path.open("rb") as file:
        raw = decode(file.read(RECORD_LIMIT + 1))
    if not (
        isinstance(raw, dict)
        and raw.keys() == {"schema", "markets"}
        and raw["schema"] == "grid-minute-sources-v1"
        and isinstance(raw["markets"], dict)
        and 0 < len(raw["markets"]) <= limit
    ):
        raise ValueError("invalid minute source manifest")
    markets: dict[str, Row] = raw["markets"]
    for key, source in markets.items():
        if not (
            key.partition(":")[0] in accounts
            and isinstance(source, dict)
            and source.keys() == {"path", "sha256"}
            and _digest(source["sha256"])
            and isinstance(filename := source["path"], str)
            and len(filename.encode()) <= 4096
            and "\x00" not in filename
            and filename == str(dataset_path(key, Path(filename).parent))
        ):
            raise ValueError("invalid pinned minute source")
    return markets


def _pack_page(page: Row) -> Row:
    """Convert already checked CCXT strings once. No files or synthetic candles."""
    page = page.copy()
    rows = page.pop("rows")
    if not 1 <= len(rows) <= 1000:
        raise ValueError("minute page outside bound")
    start = rows[0][0]
    block = bytearray()
    for i, row in enumerate(rows):
        if len(row) not in (1, 5) or row[0] != start + i * MINUTE:
            raise ValueError("noncontiguous minute page")
        if len(row) == 5:
            candle = MINUTE_RECORD.pack(row[0], *map(float, row[1:]))
            _, o, h, low, c = MINUTE_RECORD.unpack(candle)
            if not (0 < low <= o <= h and low <= c <= h and math.isfinite(h)):
                raise ValueError("OHLC outside binary32 bounds")
            block.extend(candle)
    return dict(page, begin_ms=start, end_ms=start + len(rows) * MINUTE, candles=MinuteBlock(block))


def _book_dependency(event: Row) -> str | None:
    if event["type"] == "market":
        return str(event["market"]["id"])
    if event["type"] == "mr_history_conflict":
        return str(event["market"])
    return None


async def _each(
    symbols: Iterable[str], operation: Callable[[str], Awaitable[None]], workers: int
) -> None:
    # One iterator per venue. The request queue stays bounded even with thousands of pairs.
    pending = iter(symbols)

    async def worker() -> None:
        for symbol in pending:
            await operation(symbol)

    async with asyncio.TaskGroup() as tasks:
        for _ in range(workers):
            tasks.create_task(worker())


class MinuteFeed:
    def __init__(
        self,
        cfg: Row,
        clock: Callable[[], int],
        proxies: tuple[str, ...],
        *,
        wake: asyncio.Event | None = None,
        root: Path = DEFAULT_ROOT,
        sources: Path | None = None,
        products: dict[str, list[str]] | None = None,
    ) -> None:
        self.clock, self.proxies, self.root = clock, proxies, root
        self.accounts = {v["id"]: v["account"] for v in cfg["venues"]}
        self.paper_xt_gtc = any(
            v["id"] == "xt" and v.get("paper_assume_limit_gtc") is True for v in cfg["venues"]
        )
        self.products = products or {}
        self.age = cfg["book_age_ms"]
        self.max_markets = cfg["max_markets"]
        self.all_quote_listings = (
            cfg["profile"]["strategy_plan_options"].get("all_quote_listings_v1") is True
        )
        self.sources = _sources(sources, self.accounts, self.max_markets) if sources else {}
        params = cfg["profile"]["configuration"]["mr_v1"]
        # The first return can start at the left boundary. Its nonempty
        # 15-minute bar ends there, so include that bar in the initial read.
        self.window = max(
            max(30, params.get("wick_days", 0)) * 24 * HOUR,
            params["sigma_days"] * 24 * HOUR + QUARTER,
        )
        self.events: asyncio.Queue[Row] = asyncio.Queue(128)
        self._book_dependencies: Counter[str] = Counter()
        self.wake = wake or asyncio.Event()
        self._requests: dict[str, asyncio.Event] = {}
        self.active_streams: dict[str, PublicMarketStream] = {}
        self.books: dict[str, Row] = {}
        self._book_floor: dict[str, int] = {}
        self.watched: set[str] = set()
        self.failed: set[tuple[str, str]] = set()
        self.counters: Counter[str] = Counter()
        self.tasks: list[asyncio.Task[None]] = []
        self.epochs: dict[str, str] = {}
        self.products_seen: dict[str, tuple[str, str]] = {}
        self.ends: dict[str, int] = {}
        self.observed: dict[str, int] = {}
        self.at_hour: dict[str, int] = {}
        self.catalogues: dict[str, listings.Catalogue] = {}
        self.frames: dict[str, tuple[int, list[list[Any]]]] = {}
        self.listing_closes: dict[str, dict[str, ListingReceipt]] = {}
        self.published: int | None = None
        self._local = asyncio.Semaphore(2)
        self.warming: set[str] = set()

    def start(self, status: Row) -> None:
        self.published = status["listing_hour"]
        for row in status["markets"]:
            key = row["market"]
            if row.get("history_conflict_ms") is not None:
                self.failed.add((key, "history_conflict"))
            self.products_seen[key] = row["raw_id"], row["asset"]
            if row.get("book_ms") is not None:
                self._book_floor[key] = row["book_ms"]
            if row["minute_end"] is not None:
                self.ends[key] = row["minute_end"]
                self.epochs[key] = row["minute_epoch"]
                self.observed[key] = row["minute_observed_ms"]
        self.watch(status)
        self.tasks = [asyncio.create_task(self._venue(v)) for v in self.accounts]

    def current(self, key: str) -> bool:
        venue = key.split(":", 1)[0]
        cat = self.catalogues.get(venue)
        now = self.clock()
        return bool(
            cat
            and key in cat.markets
            and (key, "identity") not in self.failed
            and cat.observed_ms // HOUR == now // HOUR
            and now < cat.markets[key].get("rules_change_ms", 2**63 - 1)
            and (venue, "catalogue") not in self.failed
        )

    def book_dependency_pending(self, key: str) -> bool:
        return key in self._book_dependencies

    def _release_book_dependency(self, key: str | None) -> None:
        if key is not None:
            self._book_dependencies[key] -= 1
            if not self._book_dependencies[key]:
                del self._book_dependencies[key]

    async def _emit(self, event: Row) -> None:
        dependency = _book_dependency(event)
        if dependency is not None:
            self._book_dependencies[dependency] += 1
        try:
            await self.events.put(event)
        except asyncio.CancelledError:
            self._release_book_dependency(dependency)
            raise
        self.wake.set()

    def take_books(
        self, *, limit: int | None = None, venues: set[str] | None = None
    ) -> dict[str, Row]:
        if venues is None and limit is None and not self._book_dependencies:
            books, self.books = self.books, {}
        else:
            keys = tuple(
                islice(
                    (
                        key
                        for key in self.books
                        if key not in self._book_dependencies
                        and (venues is None or key.partition(":")[0] in venues)
                    ),
                    limit,
                )
            )
            books = {key: self.books.pop(key) for key in keys}
        for venue in {key.split(":", 1)[0] for key in books}:
            if venue in self._requests:
                self._requests[venue].set()
        return books

    async def drain(self, accept: Callable[[Row], Awaitable[Any]]) -> None:
        # Single consumer. Respect FIFO when a market or listing event separates pages.
        pages: list[Row] = []
        count = 0
        for _ in range(self.events.qsize()):
            event = self.events.get_nowait()
            if event["type"] == "mr_minutes":
                pages.append(event)
                count += (event["end_ms"] - event["begin_ms"]) // MINUTE
                if count >= 3000:
                    break
                continue
            if pages:
                await accept(dict(type="mr_minute_batch", pages=pages))
                pages = []
            if event["type"] == "mr_listings" and event["as_of_ms"] < self.clock() // HOUR * HOUR:
                self.counters["expired_frame"] += 1
                continue
            await accept(event)
            self._release_book_dependency(_book_dependency(event))
        if pages:
            await accept(dict(type="mr_minute_batch", pages=pages))

    def watch(self, status: Row) -> None:
        watched = {
            r["market"]
            for r in status["markets"]
            if r["selected"] or r["owned"] != "0" or r["reserved_quote"] != "0"
        }

        if watched != self.watched:
            self.watched = watched
            for request in self._requests.values():
                request.set()

    async def close(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()

    async def _page(self, page: Row) -> None:
        if "rows" in page:
            page = _pack_page(page)
        key = page["market"]
        start, end, block = page["begin_ms"], page["end_ms"], page["candles"]
        if start != self.ends[key] or not start < end <= page["observed_ms"]:
            raise ValueError("minute cursor mismatch")
        await self._emit(page)
        self.ends[key] = end
        hour = self.clock() // HOUR * HOUR
        # Keep the last real close on each side of the review boundary.
        if block:
            self.observed[key] = MINUTE_RECORD.unpack_from(block, -MINUTE_RECORD.size)[0] + MINUTE
            if start < hour:
                for offset in range(len(block) - MINUTE_RECORD.size, -1, -MINUTE_RECORD.size):
                    closed = MINUTE_RECORD.unpack_from(block, offset)[0] + MINUTE
                    if closed <= hour:
                        self.at_hour[key] = closed
                        break
        self.counters["minutes"] += (end - start) // MINUTE
        self.counters["candle_bytes"] += len(block)
        self.failed.discard((key, "minutes"))

    async def _warm(self, jobs: list[Row], stream: PublicMarketStream) -> None:
        jobs = [job for job in jobs if (job["market"], "history_conflict") not in self.failed]
        if not jobs:
            return
        limit = minute_page_size(jobs[0]["market"].split(":", 1)[0])

        epoch_starts = {job["market"]: job["epoch_start_ms"] for job in jobs}

        async def quarantine(event: Row) -> None:
            self.failed.add((event["market"], "history_conflict"))
            self.counters["history_conflicts"] += 1
            await self._emit(event)

        def unavailable(key: str, reason: str) -> None:
            # Archive EOF and incomplete gap reads are handled by the public
            # stream. A rejected pin must be visible and never retry the root.
            if (
                key in self.sources
                and (key, "history_conflict") not in self.failed
                and reason
                not in (
                    "minute archive before cursor",
                    "unconfirmed minute gap",
                    "incomplete gap response",
                )
            ):
                self.failed.add((key, "minute_source"))
                self.counters["minute_source_errors"] += 1
                self.wake.set()

        async def gap(job: Row, start: int, stop: int) -> AsyncIterator[Row]:
            key = job["market"]
            symbol = key.split(":", 1)[1]
            while start < stop:
                # Include adjacent actual candles in a short request. A sparse
                # exchange can then prove a no-trade interval without a fake bar.
                left = start - MINUTE if self.observed.get(key) == start and start else start
                right = min(stop + MINUTE, left + limit * MINUTE)
                self.counters["gap_pages"] += 1
                try:
                    if left == start and start > epoch_starts[key]:
                        rows = await stream.minutes(
                            symbol,
                            start,
                            backfill=True,
                            until_ms=right,
                            anchor_floor_ms=epoch_starts[key],
                        )
                    else:
                        rows = await stream.minutes(symbol, left, backfill=True, until_ms=right)
                except ReadError:
                    self.failed.add((key, "minutes"))
                    return
                anchors = [r for r in rows if r[0] < start or r[0] >= stop]
                rows = [r for r in rows if start <= r[0] < stop]
                if not rows:
                    self.failed.add((key, "minutes"))
                    return
                yield dict(
                    type="mr_minutes", **job, observed_ms=self.clock(), rows=rows, anchors=anchors
                )
                start = rows[-1][0] + MINUTE

        # Separate lanes keep a sparse or unavailable market from blocking all
        # other downloads. Only the local verification stage uses worker slots.
        lanes = min(4, len(jobs))

        async def lane(batch: list[Row]) -> None:
            while batch:
                part, batch = batch[:64], batch[64:]
                async for page in minute_pages(
                    part,
                    root=self.root,
                    fill_gap=gap,
                    on_unavailable=unavailable,
                    on_conflict=quarantine,
                    gap_page_size=limit - 2,
                    binary=True,
                    verification_slots=self._local,
                ):
                    self.failed.discard((page["market"], "minute_source"))
                    await self._page(page)
                    if self.ends[page["market"]] >= self.clock() // MINUTE * MINUTE:
                        self.warming.discard(page["market"])
                for job in part:
                    key = job["market"]
                    stop = job["observed_ms"] // MINUTE * MINUTE
                    cursor = self.ends[key]
                    if cursor == job["end_ms"] and cursor < stop:
                        # A 60/90/180-day profile may need several bounded
                        # slices of the same file before reaching the REST tail.
                        batch.append(
                            dict(job, begin_ms=cursor, end_ms=min(stop, cursor + 31 * 24 * HOUR))
                        )
                    else:
                        self.warming.discard(key)

        async with asyncio.TaskGroup() as tasks:
            for i in range(lanes):
                tasks.create_task(lane(jobs[i::lanes]))

    async def _install(self, cat: listings.Catalogue) -> tuple[list[str], list[Row]]:
        hour = cat.observed_ms // HOUR * HOUR
        end = cat.observed_ms // MINUTE * MINUTE
        jobs, symbols = [], []
        for key, row in cat.markets.items():
            sym = row["symbol"]
            epoch = identity([key, row["raw_id"], row["asset"], cat.epoch_starts[sym]])
            product = row["raw_id"], row["asset"]
            if (
                self.epochs.get(key, epoch) != epoch
                or self.products_seen.get(key, product) != product
            ):
                # A new project must never inherit the old inventory or rolling window.
                self.failed.add((key, "identity"))
                self.books.pop(key, None)
                continue
            self.failed.discard((key, "identity"))
            self.products_seen[key] = product
            self.epochs[key] = epoch
            row["product_verified"] = self.products.get(key) == [row["raw_id"], row["asset"]]
            await self._emit(dict(type="market", market=row))
            symbols.append(sym)
            if key not in self.ends:
                first = (cat.epoch_starts[sym] + MINUTE - 1) // MINUTE * MINUTE
                self.ends[key] = max(0, hour - self.window, first)
            since = self.ends[key]
            if since < end and (key not in self.observed or end - since > HOUR):
                jobs.append(
                    dict(
                        market=key,
                        epoch=epoch,
                        epoch_start_ms=cat.epoch_starts[sym],
                        begin_ms=since,
                        end_ms=min(end, since + 31 * 24 * HOUR),
                        observed_ms=cat.observed_ms,
                        **self.sources.get(key, {}),
                    )
                )
        return symbols, jobs

    async def _listing_frame(self, cat: listings.Catalogue, stream: PublicMarketStream) -> None:
        hour = cat.observed_ms // HOUR * HOUR
        if self.published == hour or self.clock() // HOUR * HOUR != hour:
            return
        venue = cat.venue
        rows: dict[str, list[Any]] = {}
        missing: set[str] = set()
        observations = cat.listing_observations if self.all_quote_listings else cat.observations
        closes = self.listing_closes.setdefault(venue, {}) if self.all_quote_listings else {}
        for sym in closes.keys() - observations.keys():
            del closes[sym]

        def pending(key: str, symbol: str) -> None:
            missing.add(symbol)
            self.failed.add((key, "listing"))

        async def observe(sym: str) -> None:
            key = f"{venue}:{sym}"
            saved = closes.pop(sym, None)
            if (key, "identity") in self.failed:
                if self.all_quote_listings:
                    pending(key, sym)
                return
            epoch = cat.epoch_starts[sym]
            start = max(hour - MONTH, epoch)
            if self.all_quote_listings:
                # A closed candle must start at or after the reviewed epoch.
                start = (start + MINUTE - 1) // MINUTE * MINUTE
            if self.all_quote_listings and start >= hour:
                # The reviewed epoch has no closed minute at this cutoff.
                return
            end = self.observed.get(key, 0)
            if end > hour:
                end = self.at_hour.get(key, 0)
            obs = observations[sym]
            receipt_key = (
                obs.raw_id,
                obs.base_id,
                obs.quote_id,
                cat.assets[sym],
                epoch,
            )
            if (
                not start < end <= hour
                and saved is not None
                and saved[:-1] == receipt_key
                and start < saved[-1] <= hour
            ):
                end = saved[-1]
            if not start < end <= hour:
                try:
                    end = (await stream.latest_close(sym, hour)) or 0
                    if self.all_quote_listings and venue == "kucoin" and not start < end <= hour:
                        end = (await stream.kucoin_listing_close(sym, start, hour)) or 0
                except ReadError:
                    pending(key, sym)
                    return
                if not end:
                    self.counters["no_close_observed"] += 1
                if self.all_quote_listings and not start < end <= hour:
                    # An empty tail sample cannot certify a 30-day absence.
                    pending(key, sym)
                    return
            missing.discard(sym)
            self.failed.discard((key, "listing"))
            if start < end <= hour:
                rows[sym] = [venue, sym, *cat.assets[sym], end]
                if self.all_quote_listings:
                    # Keep positive route evidence even if another path holds the frame.
                    closes[sym] = (*receipt_key, end)

        await _each(observations, observe, 4)
        while missing and self.clock() // HOUR * HOUR == hour:
            await asyncio.sleep(60)
            if self.clock() // HOUR * HOUR != hour:
                return
            await _each(sorted(missing), observe, 4)
        if self.clock() // HOUR * HOUR != hour:
            return
        if not rows:
            raise ValueError("no current listing evidence")
        self.frames[venue] = hour, list(rows.values())
        if all(self.frames.get(v, (0, []))[0] == hour for v in self.accounts):
            event = dict(
                type="mr_listings",
                as_of_ms=hour,
                rows=sorted(row for _, part in self.frames.values() for row in part),
            )
            listing_counts(event, self.accounts.keys())
            await self._emit(event)
            self.published = hour

    async def _history(
        self, cat: listings.Catalogue, stream: PublicMarketStream, symbols: list[str]
    ) -> None:
        venue = cat.venue
        retry: dict[str, float] = {}
        gaps: set[str] = set()

        async def advance(sym: str) -> None:
            key = f"{venue}:{sym}"
            now = self.clock() // MINUTE * MINUTE
            since = self.ends[key]
            if (
                key in self.warming
                or (key, "history_conflict") in self.failed
                or since >= now
                or asyncio.get_running_loop().time() < retry.get(sym, 0)
            ):
                return
            try:
                # After a missing prefix request the previous real candle as
                # an anchor. Only accept gaps bracketed by actual observations.
                if sym in gaps:
                    floor = cat.epoch_starts[sym]
                    if self.observed.get(key) == since:
                        floor = max(floor, since - MINUTE)
                    rows = await stream.minutes(sym, since, backfill=True, anchor_floor_ms=floor)
                else:
                    rows = await stream.minutes(sym, since, backfill=since + MINUTE < now)
                if not rows:
                    raise ReadError(Failure.INCOMPLETE)
            except ReadError as exc:
                self.failed.add((key, "minutes"))
                delay = (
                    60
                    if exc.failure in (Failure.RATE_LIMIT, Failure.POLICY, Failure.INCOMPLETE)
                    else 1
                )
                if exc.failure == Failure.INCOMPLETE:
                    if sym not in gaps and since > cat.epoch_starts[sym] and now - since > MINUTE:
                        delay = 0
                    gaps.add(sym)
                retry[sym] = asyncio.get_running_loop().time() + delay
                return
            await self._page(
                dict(
                    type="mr_minutes",
                    market=key,
                    epoch=self.epochs[key],
                    rows=rows,
                    observed_ms=self.clock(),
                )
            )
            retry.pop(sym, None)
            gaps.discard(sym)

        while True:
            await _each(symbols, advance, 16)
            now = self.clock()
            deadline = asyncio.get_running_loop().time()
            ready = any(
                (key := f"{venue}:{s}") not in self.warming
                and (key, "history_conflict") not in self.failed
                and self.ends[key] < now // MINUTE * MINUTE
                and deadline >= retry.get(s, 0)
                for s in symbols
            )
            wait = (MINUTE - now % MINUTE) / 1000
            if retry or any(f"{venue}:{s}" in self.warming for s in symbols):
                wait = min(wait, 1)
            await asyncio.sleep(0 if ready else wait)

    async def _books(self, cat: listings.Catalogue, stream: PublicMarketStream) -> None:
        request = self._requests.setdefault(cat.venue, asyncio.Event())
        readers: dict[str, asyncio.Task[None]] = {}
        delivered: dict[str, Row] = {}

        async def update(key: str) -> None:
            sym = cat.markets[key]["symbol"]
            delay = 0.1
            while key in self.watched and self.current(key):
                try:
                    event = await stream_event(stream, cat.observations[sym], self.clock, self.age)
                    stamp = event["observed_ms"]
                    if stamp <= self._book_floor.get(key, -1):
                        prior = delivered.get(key)
                        if (
                            prior is not None
                            and stamp == prior["observed_ms"]
                            and not same_book_depth(prior, event)
                        ):
                            raise ValueError("conflicting book at the same exchange timestamp")
                        # A repeat after reconnect, catalogue refresh or boot
                        # cannot renew a quote or clear a failure.
                        await asyncio.sleep(0.01)
                        continue
                except BookPending:
                    continue
                except Exception:
                    if (key, "book") not in self.failed:
                        self.failed.add((key, "book"))
                        self.wake.set()
                    await asyncio.sleep(delay)
                    delay = min(5.0, delay * 2)
                else:
                    if key in self.watched and self.current(key):
                        delivered[key] = event
                        self._book_floor[key] = stamp
                        self.books[key] = event
                        self.failed.discard((key, "book"))
                        self.wake.set()
                    return

        # One wait per watched allocation, bounded by the roster. A slow
        # peer cannot hold the next read for a ready symbol. Only the owner
        # releases a pending quote so a dip cannot be overwritten.
        async with asyncio.TaskGroup() as group:
            while True:
                request.clear()
                keys = {k for k in self.watched.intersection(cat.markets) if self.current(k)}
                for key, task in list(readers.items()):
                    if key not in keys or task.done():
                        if not task.done():
                            task.cancel()
                        del readers[key]
                for key in keys:
                    if key not in readers and key not in self.books:
                        readers[key] = group.create_task(update(key))
                await request.wait()

    async def _prepare(
        self, cat: listings.Catalogue, jobs: list[Row], stream: PublicMarketStream
    ) -> None:
        try:
            await self._warm(jobs, stream)
        finally:
            self.warming.difference_update(j["market"] for j in jobs)
        await self._listing_frame(cat, stream)

    async def _venue(self, venue: str) -> None:
        while True:
            wire = HTTPWire(self.proxies)
            stream = None
            try:
                if self.all_quote_listings:
                    self.frames.pop(venue, None)
                cat = await listings.read_catalogue(
                    venue,
                    self.accounts[venue],
                    clock=self.clock,
                    audit=self._emit,
                    wire=wire,
                    paper_assume_limit_gtc=venue == "xt" and self.paper_xt_gtc,
                    all_quote_listings=self.all_quote_listings,
                )
                if (
                    sum(len(c.markets) for v, c in self.catalogues.items() if v != venue)
                    + len(cat.markets)
                    > self.max_markets
                ):
                    raise ValueError("public market limit exceeded")
                stream = PublicMarketStream(
                    venue,
                    cat.observations,
                    listing_markets={
                        sym: obs
                        for sym, obs in cat.listing_observations.items()
                        if sym not in cat.observations
                    },
                    clock=self.clock,
                    proxies=self.proxies,
                    max_age_ms=self.age,
                )
                self.active_streams[venue] = stream
                await listings.resolve_windows(cat, stream)
                symbols, jobs = await self._install(cat)
                bind_price_rules(
                    stream,
                    {
                        row["symbol"]: row
                        for row in cat.markets.values()
                        if row["eligible"] and row["product_verified"] and "reference_kind" in row
                    },
                )
                self.catalogues[venue] = cat
                self.failed.discard((venue, "catalogue"))
                async with asyncio.TaskGroup() as group:
                    books = group.create_task(self._books(cat, stream))
                    self.warming.update(j["market"] for j in jobs)
                    history = group.create_task(self._history(cat, stream, symbols))
                    frame = group.create_task(self._prepare(cat, jobs, stream))
                    refresh_at = (cat.observed_ms // HOUR + 1) * HOUR
                    for row in cat.markets.values():
                        refresh_at = min(refresh_at, row.get("rules_change_ms", refresh_at))
                    while (remaining := refresh_at - self.clock()) > 0:
                        await asyncio.sleep(remaining / 1000)
                    frame.cancel()
                    history.cancel()
                    books.cancel()
            except Exception:
                if (venue, "catalogue") not in self.failed:
                    self.wake.set()
                self.failed.add((venue, "catalogue"))
                self.counters["refresh_error"] += 1
            finally:
                self.counters["catalogue_requests"] += wire.attempts
                self.counters["catalogue_closed"] += wire.disconnected
                if stream is not None:
                    self.warming.difference_update(cat.markets)
                    self.active_streams.pop(venue, None)
                    await stream.close()
                    self.counters.update(stream.calls)
            if (venue, "catalogue") in self.failed:
                await asyncio.sleep(60)
