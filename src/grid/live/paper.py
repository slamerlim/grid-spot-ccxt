"""Programmable, independent CCXT-style account. No private network transport."""

from __future__ import annotations

import asyncio
import copy
import time
from collections import Counter, defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator
from contextlib import asynccontextmanager, contextmanager, nullcontext
from fractions import Fraction
from typing import TYPE_CHECKING, Any

from grid.exchange import pagination
from grid.exchange.pagination import PAGE_SIZE, Cursor, following
from grid.live.config import money, number, rounded
from grid.live.engine import Fee
from grid.live.store import account_digest, identity, private_seal

if TYPE_CHECKING:
    from grid.exchange.account_sync import AccountSync
    from grid.exchange.spot import AccountRead, CCXTSpotTransport

type _Order = tuple[str, dict[str, Any]]


def _outside_book(orders: list[_Order], buy: bool, level: list[str]) -> bool:
    """Check the whole side against the best price without sorting a resting grid."""
    price, _ = map(number, level)
    numerator, denominator = price.numerator, price.denominator
    for _, row in orders:
        limit = number(row["price"])
        int(row["id"])  # Keep the priority key validation even when skipping the sort.
        # Compare exact fractions without constructing negated prices for every BUY.
        left, right = limit.numerator * denominator, numerator * limit.denominator
        if (buy and left >= right) or (not buy and left <= right):
            return False
    return True


def wire_id(venue: str, client_id: str) -> str:
    """Only the pinned Gate builder adds a prefix to our g-prefixed IDs."""
    return "t-" + client_id if venue == "gate" else client_id


class RecoveryPending(Exception):
    """A complete account proof requires a further bounded read."""


class MarketRefresh(Exception):
    """A market packet needs to be applied before another placement."""


class PaperAccount:
    """Finite external truth for drills. Never reconstruct it from owner balances."""

    def __init__(self, configuration: dict[str, Any], venue: str) -> None:
        self.venue = venue
        policy = next(v for v in configuration["venues"] if v["id"] == venue)
        self.policy = copy.deepcopy(policy)
        self.account = policy["account"]
        self.fees = {
            side: Fee.from_dict(policy.get(k, configuration[k]))
            for side, k in (("buy", "paper_buy_fee"), ("sell", "paper_sell_fee"))
        }
        self.rate = policy["requests_per_second"]
        self.weights = dict(policy.get("request_weights", {}))
        # Leave at least half the proof lifetime for reads on this venue.
        self.batch_limit = max(
            1,
            self.rate
            * min(configuration["book_age_ms"], configuration["supervision"]["account_age_ms"])
            // (2000 * max(self.weights.get("place", 1), self.weights.get("cancel", 1))),
        )
        self._next = 0.0
        self._budget = asyncio.Lock()
        self._read_slots: asyncio.Semaphore | None = None
        self._proof_slots: asyncio.Semaphore | None = None
        self.calls: Counter[str] = Counter()
        self.revision = 0
        self.financial_revision = 0
        self._stream_revision = 0
        self.connected = True
        self._disconnected = asyncio.Event()
        self.connection_generation = 0
        self.dirty = asyncio.Event()
        self.orders: dict[str, dict[str, Any]] = {}
        self.trades: list[dict[str, Any]] = []
        self.archived: dict[str, Any] = {}
        self.archive_marker: str | None = None
        self.total = {"USDT": number(policy["allocated_usdt"])}
        self.immediate: dict[str, dict[str, Any]] = {}
        self.on_cancel: dict[str, dict[str, Any]] = {}
        self.lose_reply: set[str] = set()
        self._inspect: set[str] = set()
        self._pages: dict[tuple[str, str, int], list[dict[str, Any]]] = {}
        self._page_source: int | None = None
        self._looked_up: set[str] = set()
        # The finite venue can compare its entire image to the last delivered
        # revision. These are transport cursors, never the owner's balances.
        self._cursor: int | None = None
        self._mock_read: AccountRead | None = None
        self.private_sync: AccountSync | None = None
        self._order_wire: CCXTSpotTransport | None = None
        self._mock_source = False
        self._fixture_read_revision: int | None = None
        self._fixture_changes: set[str] = set()
        self._previous_orders: dict[str, dict[str, Any]] = {}
        self._previous_trades: list[dict[str, Any]] = []
        self._touched: set[str] = set()
        self._delivered_orders: dict[str, dict[str, Any]] = {}
        self._delivered_trades: list[dict[str, Any]] = []
        self.delivery_hash: str | None = None
        self.delay_cancel: set[str] = set()
        self._builder: Any = None
        self.clock: Callable[[], int] = lambda: time.time_ns() // 1_000_000
        self.simulation = configuration.get("simulation", {})
        self.max_age = configuration["book_age_ms"]
        self.books: dict[str, dict[str, Any]] = {}
        self.last_trade: dict[str, int] = {}
        self._next_event = 0
        self.pending_quote: Callable[[str, str], bool] | None = None
        self.allow_placement: Callable[[], Awaitable[bool]] | None = None
        self.placement_epoch: Callable[[], int | None] | None = None
        self.poll_priority: Callable[[], Awaitable[None]] | None = None

    async def pace(
        self, method: str, *, reserve_only: bool = False, symbol: str | None = None
    ) -> None:
        """Reserve weighted request time before the owner's final slot check."""
        loop = asyncio.get_running_loop()
        check = self.allow_placement if method == "place" else None
        poll = self.poll_priority if method == "cancel" and reserve_only else None
        pending = self.pending_quote if method == "place" and symbol is not None else None
        async with self._budget:
            while True:
                if poll:
                    await poll()  # Emergency controls must not interrupt withdrawals.
                if check and not await check():
                    raise PermissionError("placement interrupted before transport")
                if (
                    symbol is not None
                    and self.connected
                    and pending
                    and pending(self.venue, symbol)
                ):
                    # A definite deferral consumes no slot in this venue's budget.
                    raise MarketRefresh
                delay = self._next - loop.time()
                if delay <= 0:
                    break
                await asyncio.sleep(min(delay, 0.01) if check or poll or pending else delay)
            self._next = loop.time() + self.weights.get(method, 1) / self.rate
        if not self.connected:
            raise ConnectionError("paper venue disconnected")
        if not reserve_only:
            self.calls[method] += 1

    def throttle(self, retry_after_ms: int) -> None:
        """A simulated Retry-After extends the shared venue budget, including queued calls."""
        if type(retry_after_ms) is not int or not 1 <= retry_after_ms <= 60000:
            raise ValueError("invalid retry interval")
        self._next = max(self._next, asyncio.get_running_loop().time() + retry_after_ms / 1000)
        self.calls["throttle"] += 1

    def reconnect(self) -> None:
        if self.private_sync:
            self.private_sync.invalidate()
        self._disconnected.set()
        self._disconnected = asyncio.Event()
        self.connection_generation += 1
        self._cursor = None
        self.connected = True
        self._changed()

    def disconnect(self) -> None:
        if self.private_sync:
            self.private_sync.invalidate()
        self._disconnected.set()
        self.connection_generation += 1
        self._cursor = None
        self.connected = False
        self._changed()

    def _bump(self) -> None:
        if self.revision != self._stream_revision:
            self._cursor = None
            self.financial_revision = self.revision + 1
        self.revision += 1
        self._stream_revision = self.revision

    def _changed(self, symbol: str | None = None) -> None:
        self._pages.clear()
        self._looked_up.clear()
        self._bump()
        self.financial_revision = self.revision
        if self.composed:
            if symbol is None:
                self._fixture_read_revision = None
            else:
                self._fixture_changes.add(symbol)
        self.dirty.set()

    def sdk(self) -> Any:
        from grid.exchange.order_audit import ENDPOINTS, PaperBuilder

        if self._builder is None and self.venue in ENDPOINTS:
            self._builder = PaperBuilder(self.venue, paper_roster=True)
        return self._builder

    @property
    def composed(self) -> bool:
        return self._mock_source and self.private_sync is not None and self._order_wire is not None

    @property
    def simulates_orders(self) -> bool:
        return not self._mock_source or self.composed

    async def prepare(self, command: dict[str, Any]) -> None:
        if not self.simulates_orders:
            raise ValueError("read-only response fixture")
        if (command["account"], command["venue"]) != (self.account, self.venue):
            raise ValueError("wrong paper account")
        builder = self.sdk()
        if builder is None:
            return
        if command["kind"] == "PlaceLimit":
            client_id = await builder.prepare(command)
            if client_id != wire_id(self.venue, command["client_id"]):
                raise ValueError("SDK identity mismatch")
        elif command["kind"] == "Cancel":
            row = self.orders[command["client_id"]]
            if (row["id"], row["symbol"]) != (command["external_id"], command["symbol"]):
                raise ValueError("wrong paper cancellation identity")
            await builder.private("cancel", row["symbol"], row.get("raw_id", ""), row["id"])
        else:
            raise ValueError("unsupported mock account operation")

    async def emergency_open(self, symbol: str, raw_id: str) -> dict[str, Any]:
        """One fresh open page for withdrawal only. Never advance snapshot cursors."""
        if self._mock_source or not self.connected:
            raise ConnectionError("independent paper order evidence unavailable")
        generation = self.connection_generation
        async with self._account_page():
            at = self.clock()
            sdk = self.sdk()
            if sdk is not None:
                await sdk.private("open", symbol, raw_id)
        if self._mock_source or not self.connected or self.connection_generation != generation:
            raise ConnectionError("paper account changed during emergency read")
        rows = []
        for row in self.orders.values():
            if row["symbol"] == symbol and row["status"] == "open":
                rows.append(dict(row))
                if len(rows) == PAGE_SIZE:
                    break
        page = dict(
            source="synthetic_account",
            venue=self.venue,
            account=self.account,
            observed_ms=at,
            generation=generation,
            rows=rows,
        )
        self.delivery_hash = identity(page)
        return page

    def _reply(self, cid: str) -> dict[str, Any]:
        self._touched.add(cid)
        row = self.orders[cid]
        self._changed(row["symbol"])
        if cid in self.lose_reply:
            self.lose_reply.remove(cid)
            self._inspect.add(cid)
            raise TimeoutError("invented lost reply")
        return dict(row)

    async def place(self, command: dict[str, Any]) -> dict[str, Any]:
        self.calls["place"] += 1
        cid = command["client_id"]
        if (
            not self.simulates_orders
            or not self.connected
            or command["order_type"] != "limit"
            or cid in self.orders
        ):
            raise ValueError("unavailable or duplicate paper LIMIT")
        if len(self.orders) >= pagination.MAX_ORDERS:
            raise ValueError("paper order capacity reached")
        self._next_event = 0
        self.orders[cid] = {
            "id": str(self.archived.get("orders", 0) + len(self.orders) + 1),
            "clientOrderId": wire_id(self.venue, cid),
            "symbol": command["symbol"],
            "type": "limit",
            "side": command["side"],
            "amount": command["amount"],
            "price": command["price"],
            "filled": "0",
            "status": "open",
            "raw_id": command.get("raw_id", ""),
            "active_ms": self.clock() + self.simulation.get("placement_delay_ms", 0),
        }
        if cid in self.immediate:
            try:
                self.match(cid, **self.immediate.pop(cid))
            except Exception:
                # The venue already owns the order even if an invalid injected
                # fill prevents the acknowledgement. Persist it for inspection.
                self._inspect.add(cid)
                self._changed(command["symbol"])
                raise
        return self._reply(cid)

    async def cancel(self, command: dict[str, Any]) -> dict[str, Any]:
        self.calls["cancel"] += 1
        cid = command["client_id"]
        row = self.orders[cid]
        if not self.simulates_orders or not self.connected or command["external_id"] != row["id"]:
            raise ValueError("paper cancellation identity mismatch")
        if cid in self.on_cancel:
            self.match(cid, **self.on_cancel.pop(cid))
        if row["status"] == "open" and cid not in self.delay_cancel:
            delay = self.simulation.get("cancel_delay_ms", 0)
            if delay:
                row["cancel_ms"] = self.clock() + delay
                self._next_event = min(self._next_event, row["cancel_ms"])
            else:
                row["status"] = "canceled"
        return self._reply(cid)

    def finish_cancel(self, cid: str) -> None:
        if not self.simulates_orders:
            raise ValueError("read-only response fixture")
        if self.orders[cid]["status"] != "open":
            raise ValueError("cancellation no longer pending")
        self.orders[cid]["status"] = "canceled"
        self.delay_cancel.discard(cid)
        self._changed(self.orders[cid]["symbol"])

    def match(
        self,
        cid: str,
        timestamp: int,
        amount: str | None = None,
        price: str | None = None,
        fee_cost: str | None = None,
    ) -> None:
        """Simulate one confirmed execution, including while a client is disconnected."""
        if not self.simulates_orders:
            raise ValueError("read-only response fixture")
        row = self.orders[cid]
        remaining = number(row["amount"]) - number(row["filled"])
        qty = remaining if amount is None else number(amount)
        limit = number(row["price"])
        px = limit if price is None else number(price)
        buy = row["side"] == "buy"
        if (
            row["status"] != "open"
            or not 0 < qty <= remaining
            or px <= 0
            or (px > limit if buy else px < limit)
            or type(timestamp) is not int
            or timestamp <= 0
            or len(self.trades) >= pagination.MAX_TRADES
        ):
            raise ValueError("invalid invented execution")
        rule = self.fees[row["side"]]
        base = row["symbol"].split("/")[0]
        currency = base if rule.currency == "BASE" else "USDT"
        cost = qty * px
        charge = (
            rounded((qty if currency == base else cost) * rule.rate, rule.increment, True)
            if fee_cost is None
            else number(fee_cost)
        )
        if charge < 0:
            raise ValueError("negative fee")
        balances = dict(self.total)
        balances["USDT"] += -cost if buy else cost
        balances[base] = balances.get(base, Fraction(0)) + (qty if buy else -qty)
        balances[currency] -= charge
        if min(balances.values()) < 0:
            raise ValueError("invented account would overdraw")
        trade = {
            "id": str(self.archived.get("trades", 0) + len(self.trades) + 1),
            "order": row["id"],
            "symbol": row["symbol"],
            "type": "limit",
            "side": row["side"],
            "timestamp": timestamp,
            "amount": money(qty),
            "price": money(px),
            "cost": money(cost),
            "fees": [{"cost": money(charge), "currency": currency}],
        }
        self.total = balances
        self.last_trade[row["symbol"]] = max(timestamp, self.last_trade.get(row["symbol"], 0))
        self.trades.append(trade)
        row["filled"] = money(number(row["filled"]) + qty)
        if qty == remaining:
            row["status"] = "closed"
        self._changed(row["symbol"])

    def book(self, event: dict[str, Any]) -> None:
        """Each dated quote supplies one finite pool of executable liquidity."""
        self._book(event, None)

    def _book(self, event: dict[str, Any], groups: dict[str, list[_Order]] | None) -> None:
        if not self.simulates_orders:
            return
        symbol = event["market"].split(":", 1)[1]
        prior = self.books.get(symbol)
        at = event["observed_ms"]
        if prior and prior["at"] >= at:
            return
        # Bid-only legacy fixtures can opt in to an explicit synthetic ask size.
        if not self.simulation and "asks" not in event:
            if self.books.pop(symbol, None) is not None:
                self._bump()
            return
        if "asks" in event:
            asks = event["asks"]
        else:
            size = self.simulation.get("assumed_ask_size", "0")
            asks = [[event["ask"], size]] if number(size) > 0 else []
        # Depth is validated as pairs of immutable exact numbers. Detach
        # each mutable level, since partial fills consume its quantity.
        self.books[symbol] = dict(
            at=at,
            bids=[level[:] for level in event["bids"]],
            asks=[level[:] for level in asks],
        )
        if "reference" in event:
            self.books[symbol]["reference"] = dict(event["reference"])
        if groups is None:
            candidates = [
                (cid, row)
                for cid, row in self.orders.items()
                if row["symbol"] == symbol and row["status"] == "open"
            ]
        else:
            candidates = groups.get(symbol, [])
        # A previous event in this batch can have filled or canceled the last order.
        if any(row["status"] == "open" for _, row in candidates):
            self._bump()
            now = self.clock()
            if not self._resting_quote(symbol, now, candidates):
                self._advance(now, candidates)

    def _resting_quote(self, symbol: str, now: int, candidates: list[_Order]) -> bool:
        """Skip matching a fresh quote only if no order can cross or need a timer."""
        book = self.books[symbol]
        if (
            not book["asks"]
            or not book["bids"]
            or not 0 <= now - book["at"] <= self.max_age
            or self.last_trade.get(symbol, 0) >= now
        ):
            return False
        try:
            bid, _ = map(number, book["bids"][0])
            ask, _ = map(number, book["asks"][0])
            for _, row in candidates:
                if row["status"] != "open":
                    continue
                if row["symbol"] != symbol or "cancel_ms" in row or row["active_ms"] > now:
                    return False
                side = row["side"]
                if side not in ("buy", "sell"):
                    return False
                limit = number(row["price"])
                int(row["id"])
                buy = side == "buy"
                mark = ask if buy else bid
                left = limit.numerator * mark.denominator
                right = mark.numerator * limit.denominator
                if (buy and left >= right) or (not buy and left <= right):
                    return False
        except (KeyError, ValueError, TypeError, ArithmeticError):
            # Let the ordinary matcher validate the original quote and priorities.
            return False
        return True

    def advance(self, now: int, only: str | None = None) -> None:
        """Execute in price/time order, once per displayed unit and per observed millisecond."""
        if not self.simulates_orders:
            return
        # Dormant books have no work until a new quote, placement or timer.
        if only is None:
            if now < self._next_event:
                return
            self._next_event = 2**63 - 1
        self._advance(now, self.orders.items(), only)

    def _advance(self, now: int, candidates: Iterable[_Order], only: str | None = None) -> None:
        working: dict[tuple[str, str], list[_Order]] = defaultdict(list)
        pending = []
        for cid, row in candidates:
            if row["status"] != "open" or (only is not None and row["symbol"] != only):
                continue
            if "cancel_ms" in row:
                if row["cancel_ms"] <= now:
                    pending.append(cid)
                else:
                    self._next_event = min(self._next_event, row["cancel_ms"])
            if row["active_ms"] > now:
                self._next_event = min(self._next_event, row["active_ms"])
            if row["symbol"] in self.books and row["active_ms"] <= now:
                working[row["symbol"], row["side"]].append((cid, row))
        for (symbol, side), orders in working.items():
            book = self.books[symbol]
            if not 0 <= now - book["at"] <= self.max_age:
                continue
            buy = side == "buy"
            levels = book["asks" if buy else "bids"]
            # The normal path must still process due withdrawals and schedule
            # the symbol's next execution millisecond after a fill.
            if (
                len(orders) > 1
                and levels
                and not pending
                and self.last_trade.get(symbol, 0) < now
                and _outside_book(orders, buy, levels[0])
            ):
                continue
            orders.sort(
                key=lambda pair: (
                    -number(pair[1]["price"]) if buy else number(pair[1]["price"]),
                    pair[1]["active_ms"],
                    int(pair[1]["id"]),
                )
            )
            blocked = False
            for cid, row in orders:
                if blocked or not levels:
                    break
                limit = number(row["price"])
                while levels and row["status"] == "open":
                    stamp = max(book["at"], row["active_ms"], self.last_trade.get(symbol, 0) + 1)
                    if stamp >= row.get("cancel_ms", 2**63 - 1):
                        break
                    if stamp > now:
                        # Every included order is already active. The symbol's
                        # next execution timestamp blocks the entire side.
                        self._next_event = min(self._next_event, stamp)
                        blocked = True
                        break
                    px, qty = map(number, levels[0])
                    if (buy and px > limit) or (not buy and px < limit):
                        # No worse limit can cross this same displayed price.
                        blocked = True
                        break
                    amount = min(qty, number(row["amount"]) - number(row["filled"]))
                    # A resting order executes at its own limit. A new marketable
                    # LIMIT consumes displayed prices, never worse than its cap.
                    price = limit if row["active_ms"] < book["at"] else px
                    self.match(cid, stamp, amount=money(amount), price=money(price))
                    if amount == qty:
                        levels.pop(0)
                    else:
                        levels[0][1] = money(qty - amount)
        for cid in pending:
            if self.orders[cid]["status"] == "open":
                self.finish_cancel(cid)

    def use_mock_read(self, read: AccountRead) -> None:
        """Stage a finite, read-only CCXT fixture. Never mix it with simulated deltas."""
        from grid.exchange.spot import AccountRead, CCXTSpotTransport

        if (
            self._mock_read is not None
            or self.private_sync is not None
            or self._order_wire is not None
            or type(read) is not AccountRead
            or type(read.transport) is not CCXTSpotTransport
            or read.transport._replies is None
            or (read.transport.venue, read.transport.account) != (self.venue, self.account)
            or read.revision != self.revision
            or read.requests
        ):
            raise ValueError("unavailable or misbound account fixture")
        self._mock_source = True
        self._mock_read = read
        self._cursor = None
        self.dirty.set()

    @property
    def pending_account(self) -> bool:
        return self.dirty.is_set() or bool(self.private_sync and self.private_sync.pending)

    def delivered(self, revision: int | None) -> bool:
        if not self.connected:
            return False
        if self.private_sync:
            return (
                self.private_sync.current
                and revision == self.private_sync.stream.revision
                and (not self.composed or self._fixture_read_revision == self.financial_revision)
            )
        return revision == self.revision

    @contextmanager
    def limit_reads(
        self, slots: asyncio.Semaphore, proofs: asyncio.Semaphore | None = None
    ) -> Iterator[None]:
        """Bind this gateway wave's limits to its single account reader."""
        if self._read_slots is not None:
            raise ValueError("concurrent account reads")
        self._read_slots, self._proof_slots = slots, proofs
        try:
            yield
        finally:
            self._read_slots = self._proof_slots = None

    @asynccontextmanager
    async def _account_page(
        self,
        sync: AccountSync | None = None,
        slots: asyncio.Semaphore | None = None,
        scoped_ready: asyncio.Event | None = None,
    ) -> AsyncIterator[None]:
        loop = asyncio.get_running_loop()
        slots = slots or self._read_slots
        disconnected = self._disconnected
        while True:
            # Reserve venue time only when a slot is available. A throttled
            # venue must leave that slot free throughout its wait.
            async with self._proof_slots or nullcontext(), slots or nullcontext():
                if disconnected.is_set():
                    raise ConnectionError("paper venue disconnected")
                if sync is not None:
                    sync.check_pacing()
                delay = self._next - loop.time()
                if delay <= 0:
                    await self.pace("account")
                    yield
                    return
            if sync is None:
                try:
                    async with asyncio.timeout(delay):
                        await disconnected.wait()
                except TimeoutError:
                    pass
                continue
            # Full audits abort on any push. Before the first page or during
            # a scoped read, leave hints queued for the next paced request.
            signal = sync.stream.changed if sync.full_pending else sync.stream.stopped
            if not sync.stream.running:
                signal = disconnected  # Already reported the gap. Permit REST recovery.
            peer = scoped_ready if delay >= 0.05 and sync.continuation is None else None
            signals = {signal, disconnected}
            if peer is not None:
                signals.add(peer)
            async with asyncio.TaskGroup() as waits:
                _, pending = await asyncio.wait(
                    [waits.create_task(event.wait()) for event in signals],
                    timeout=delay,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
            if disconnected.is_set():
                raise ConnectionError("paper venue disconnected")
            sync.check_pacing()
            if peer is not None and peer.is_set():
                if not sync.full_pending:
                    # No page yet. A partial commit clears the writer cursor.
                    sync.invalidate()
                raise RecoveryPending

    async def _read_fixture(
        self,
        known_orders: dict[str, str] | None,
        archived_orders: dict[str, str] | None,
        page_slots: asyncio.Semaphore | None,
        scoped_ready: asyncio.Event | None,
        pages_spent: int,
    ) -> dict[str, Any]:
        read = self._mock_read
        sync = self.private_sync
        if sync is not None:
            if sync.transport._replies is None or read is not None:
                raise ValueError("read-only invented stream required")
            if self.composed and self._fixture_read_revision != self.financial_revision:
                # A new model revision cannot complete a previously started
                # read. Otherwise retain the baseline for complete symbol hints.
                if (
                    self._fixture_read_revision is None
                    or not self._fixture_changes
                    or sync.full_pending
                    or sync.continuation is not None
                ):
                    sync.invalidate()
                self._fixture_read_revision = self.financial_revision
            if sync.cooldown_ms():
                raise RecoveryPending
        elif read is None:
            raise ValueError("fresh CCXT account evidence required")
        budget = max(1, min(1024, 10 * self.rate // self.weights.get("account", 1)))
        try:
            for page in range(pages_spent, budget):
                if page and (page_slots is not None or self._read_slots is not None):
                    await asyncio.sleep(0)  # Immediate mock pages still take turns.
                async with self._account_page(sync, page_slots, scoped_ready):
                    if sync is not None:
                        if self.composed and self._fixture_read_revision != self.financial_revision:
                            raise ValueError("invented venue changed during private read")
                        result = await sync.advance(
                            max_pages=1,
                            known_orders=known_orders,
                            archived_orders=archived_orders,
                            restart_on_hint=True,
                            required_symbols=self._fixture_changes,
                        )
                    else:
                        assert read is not None
                        result = await read.advance(max_pages=1)
                        if read.revision != self.revision:
                            raise ValueError("account changed during pagination")
                if result is not None:
                    if self.composed and self._fixture_read_revision != self.financial_revision:
                        raise ValueError("invented venue changed during private read")
                    self._mock_read = None
                    result["ccxt_fixture"] = True
                    if self.composed:
                        result["paper_model_agrees"] = self._agrees_with_read(result)
                    self.delivery_hash = private_seal(result)
                    return result
        except RecoveryPending:
            raise
        except BaseException:
            self._mock_read = None
            if sync is not None:
                sync.invalidate()
            raise
        raise RecoveryPending

    def _agrees_with_read(self, snapshot: dict[str, Any]) -> bool:
        """An independent read can settle money even if the mock sender's image is stale."""
        from grid.live.reconciliation import _okx_execution, canonical_trade

        balances = {asset: number(row["total"]) for asset, row in snapshot["balances"].items()}
        if any(
            self.total.get(asset, 0) != balances.get(asset, 0)
            for asset in self.total.keys() | balances.keys()
        ):
            return False
        symbols = snapshot.get("read_symbols")
        if "since" in snapshot and not symbols:
            return True  # A healthy wallet-only delta follows an already agreed inventory.
        scope = set(symbols) if symbols else None
        modeled = {
            row["id"]: row
            for row in self.orders.values()
            if scope is None or row["symbol"] in scope
        }
        if len(snapshot["open"]) != sum(row["status"] == "open" for row in modeled.values()):
            return False
        for group in ("open", "closed"):
            for row in snapshot[group]:
                model = modeled.get(row["id"])
                if (
                    model is None
                    or row.get("clientOrderId") not in (None, model["clientOrderId"])
                    or any(row[key] != model[key] for key in ("symbol", "side", "status"))
                    or any(
                        row[key] != model[key] and number(row[key]) != number(model[key])
                        for key in ("price", "amount", "filled")
                    )
                ):
                    return False
        if not snapshot["trades"]:
            return True
        trades = {row["id"]: row for row in self.trades}
        for row in snapshot["trades"]:
            model = trades.get(row["id"])
            if model is None or (order := modeled.get(model["order"])) is None:
                return False
            if self.venue == "okx" and row.get("info") is not None:
                row = _okx_execution(row, self.clock())
            observed = canonical_trade(row, model["side"], order["clientOrderId"])
            if any(
                observed[k] != model[k]
                for k in ("order", "symbol", "price", "amount", "cost", "timestamp")
            ):
                return False
            fees = observed["fees"]
            if len(fees) != 1 or (fees[0]["currency"], number(fees[0]["cost"])) != (
                model["fees"][0]["currency"],
                number(model["fees"][0]["cost"]),
            ):
                return False
        return True

    def acknowledge(self, revision: int | None) -> None:
        """Advance only after the writer accepted this exact, stable delivery."""
        if self.private_sync is not None:
            accepted = revision is not None and self.delivered(revision)
            self.private_sync.acknowledge(accepted)
            if accepted:
                self.dirty.clear()
                if self.composed:
                    self._fixture_changes.clear()
                    self._touched.clear()
                    self._inspect.clear()
            return
        if self._mock_source:
            if revision == self.revision:
                self.dirty.clear()
            return
        if revision is None or self.revision != revision:
            self._cursor = None
            self._delivered_orders.clear()
            self._delivered_trades.clear()
            return
        if self._cursor is None:
            self._previous_orders.clear()
            self._previous_trades.clear()
        # Only acknowledge the detached rows actually sent. Never absorb
        # a later venue change into the already committed baseline.
        self._previous_orders.update(self._delivered_orders)
        self._previous_trades.extend(self._delivered_trades)
        self._delivered_orders.clear()
        self._delivered_trades.clear()
        self._cursor = revision
        if self._stream_revision != revision:
            # A fresh proof after a cursor gap can also precede the next book.
            self.financial_revision = revision
        self._stream_revision = revision
        self._touched.clear()
        self._inspect.clear()
        self.dirty.clear()

    def balances(self) -> dict[str, dict[str, str]]:
        # The invented venue freezes unfilled principal. Fee buffers remain
        # the owner's additional local reservation.
        locked: dict[str, Fraction] = defaultdict(Fraction)
        unfilled: dict[tuple[str, str], int] = defaultdict(int)
        for row in self.orders.values():
            if row["status"] == "open":
                if row["side"] == "buy" and row["filled"] == "0":
                    unfilled[row["price"], row["amount"]] += 1
                    continue
                qty = number(row["amount"]) - number(row["filled"])
                if row["side"] == "buy":
                    locked["USDT"] += qty * number(row["price"])
                else:
                    locked[row["symbol"].split("/")[0]] += qty
        for (price, amount), count in unfilled.items():
            locked["USDT"] += number(price) * number(amount) * count
        return {
            key: dict(total=money(value), used=money(locked[key]), free=money(value - locked[key]))
            for key, value in self.total.items()
        }

    async def snapshot(
        self,
        *,
        known_orders: dict[str, str] | None = None,
        archived_orders: dict[str, str] | None = None,
        page_slots: asyncio.Semaphore | None = None,
        scoped_ready: asyncio.Event | None = None,
        pages_spent: int = 0,
    ) -> dict[str, Any]:
        """Read complete balances and either a contiguous change set or full history."""
        self.delivery_hash = None
        if not self.connected:
            raise ConnectionError("paper venue disconnected")
        if self._mock_source:
            if type(pages_spent) is not int or pages_spent < 0:
                raise ValueError("invalid private page count")
            return await self._read_fixture(
                known_orders, archived_orders, page_slots, scoped_ready, pages_spent
            )
        if len(self.orders) > pagination.MAX_ORDERS or len(self.trades) > pagination.MAX_TRADES:
            raise ValueError("paper history page budget exceeded")
        rev = self.revision
        async with self._account_page():
            sdk = self.sdk()
            if sdk is not None:
                await sdk.private("balances")
        result: dict[str, Any] = {
            "venue": self.venue,
            "account": self.account,
            "balances": self.balances(),
            "revision": rev,
            "complete": False,
        }
        if self.archive_marker:
            result["paper_archive"] = self.archive_marker
        # Missing orders, rewritten executions, unknown replies, disconnects
        # and restarts invalidate the independent venue's coverage proof.
        prefix = len(self._previous_trades)
        if (
            self._inspect
            or self._cursor is not None
            and (
                rev != self._stream_revision
                or rev < self._cursor
                or not self._previous_orders.keys() <= self.orders.keys()
                or self.trades[:prefix] != self._previous_trades
            )
        ):
            self._cursor = None
        if self._cursor is not None:
            result["since"] = self._cursor
        else:
            prefix = 0
        self._delivered_orders = {
            cid: dict(row)
            for cid, row in self.orders.items()
            if self._cursor is None
            or cid in self._touched
            or row != self._previous_orders.get(cid)
            or (row["status"] == "open" and ("cancel_ms" in row or cid in self.delay_cancel))
        }
        self._delivered_trades = copy.deepcopy(self.trades[prefix:])
        rows = self._delivered_orders.values()
        trades = self._delivered_trades
        # Only this exhaustive mock can prove empty streams locally. Every
        # nonempty page still pays the venue budget and exercises the SDK.
        markets = {r["symbol"]: r.get("raw_id", "") for r in rows} if sdk else {}
        grouped: dict[str, dict[str, list[dict[str, Any]]]] = {
            symbol: {"open": [], "closed": [], "trades": []} for symbol in (markets or {"": ""})
        }
        if markets:
            # A delta can cover only a few symbols. Keep the other working
            # grids installed for the next book, placement or cancellation.
            active = {
                r["symbol"]: r.get("raw_id", "")
                for r in self.orders.values()
                if r["status"] == "open"
            }
            await sdk.account_markets(active | markets)
        for row in rows:
            key = "open" if row["status"] == "open" else "closed"
            grouped[row["symbol"] if markets else ""][key].append(row)
        for trade in trades:
            grouped[trade["symbol"] if markets else ""]["trades"].append(trade)
        # A slice never grants partial financial authority. Retain only
        # verified pages from this immutable venue generation. A new process
        # always begins an exhaustive read from the independent venue image.
        if self._page_source != self._cursor:
            self._pages.clear()
            self._looked_up.clear()
        self._page_source = self._cursor
        result.update(open=[], closed=[], trades=[])
        budget = max(1, min(1024, 10 * self.rate // self.weights.get("account", 1)))
        for symbol, streams in grouped.items():
            for key, records in streams.items():
                cursor: Cursor | None = None
                if self.venue == "bitfinex" and key == "trades":
                    records.sort(key=lambda row: row["timestamp"], reverse=True)
                while records:
                    page_no = 1 if cursor is None else cursor.page
                    start = (page_no - 1) * PAGE_SIZE
                    if cursor is not None and records[start - 1]["id"] != cursor.last_id:
                        raise ValueError("account page boundary changed")
                    page_key = (symbol, key, page_no)
                    page = self._pages.get(page_key)
                    if page is None:
                        if not budget:
                            raise RecoveryPending
                        async with self._account_page():
                            if symbol:
                                await sdk.private(key, symbol, markets[symbol], "", cursor)
                        if self.revision != rev:
                            raise ValueError("account changed during recovery")
                        budget -= 1
                        page = records[start : start + PAGE_SIZE]
                        self._pages[page_key] = page
                    elif page != records[start : start + PAGE_SIZE]:
                        self._pages.clear()
                        raise ValueError("account changed across recovery slices")
                    result[key].extend(
                        copy.deepcopy(page) if key == "trades" else [dict(r) for r in page]
                    )
                    if start + len(page) == len(records):
                        break
                    cursor = following(self.venue, key, page, cursor, invented=True)
        if sdk is not None:
            for cid in tuple(self._inspect):
                row = self.orders[cid]
                if cid not in self._looked_up:
                    if not budget:
                        raise RecoveryPending
                    async with self._account_page():
                        await sdk.private("order", row["symbol"], row.get("raw_id", ""), row["id"])
                    budget -= 1
                    self._looked_up.add(cid)
                if row not in result["open"] and row not in result["closed"]:
                    raise ValueError("inconsistent order lookup")
        self._pages.clear()
        self._looked_up.clear()
        if self.revision != rev:
            raise ValueError("account changed during pagination")
        result["complete"] = True
        self.delivery_hash = account_digest(result)
        return result

    async def close(self) -> None:
        reader = self.private_sync
        builder = self._builder
        failure: BaseException | None = None
        for resource in (
            reader,
            reader.transport if reader is not None else None,
            self._order_wire,
            builder,
        ):
            if resource is None:
                continue
            try:
                await resource.close()
            except BaseException as error:
                # Close the whole pair, and never mask cancellation with a
                # later transport cleanup error.
                if failure is None or (
                    isinstance(failure, Exception) and not isinstance(error, Exception)
                ):
                    failure = error
            else:
                if resource is builder:
                    self._builder = None
        if failure is not None:
            raise failure


def match_books(accounts: dict[str, PaperAccount], events: list[dict[str, Any]]) -> None:
    """Apply a synchronous quote batch in arrival order, retaining no index afterward."""
    by_venue: dict[str, dict[str, list[_Order]]] = {}
    for event in events:
        venue = event["market"].split(":", 1)[0]
        account = accounts[venue]
        if not account.simulates_orders:
            continue
        if venue not in by_venue:
            # No placements can interleave here. Keep references to the original
            # rows so fills and timed cancellations affect later events immediately.
            groups: dict[str, list[_Order]] = defaultdict(list)
            for cid, row in account.orders.items():
                if row["status"] == "open":
                    groups[row["symbol"]].append((cid, row))
            by_venue[venue] = groups
        account._book(event, by_venue[venue])
