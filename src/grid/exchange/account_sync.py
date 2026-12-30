"""Reconcile account-wide private hints with independent, bounded REST observations.

Only a finite invented transport can supply a completeness assertion. A CCXT
callback counter detects a race in this process, never a missing exchange fill.
"""

from __future__ import annotations

import asyncio
import random
import time
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from grid.exchange.account_stream import PrivateAccountStream
from grid.exchange.spot import (
    PENDING_INVENTORY_FIELDS,
    SCOPED_INVENTORY_VENUES,
    AccountRead,
    AccountRevisionChanged,
    CCXTSpotTransport,
)

if TYPE_CHECKING:
    from grid.live.owner import Owner

_RECONNECT_BACKOFF_EXPONENT = 5
_SCOPED_RESTARTS = 2


@dataclass(frozen=True, slots=True)
class _InspectionCursor:
    """A hint boundary only. No balances, rows, or authority to settle."""

    owner: weakref.ReferenceType[Owner]
    stream: PrivateAccountStream
    epoch: int
    inspection_sequence: int
    revision: int
    age: int


class AccountSync:
    """One disposable session per spot account, with one staged delivery."""

    def __init__(
        self,
        transport: CCXTSpotTransport,
        markets: dict[str, str],
        *,
        max_age_ms: int,
        clock: Callable[[], int] = lambda: time.time_ns() // 1_000_000,
        capacity: int = 1024,
        wake: asyncio.Event | None = None,
    ) -> None:
        if type(max_age_ms) is not int or max_age_ms < 1:
            raise ValueError("invalid account observation age")
        self._transport = transport
        self.venue, self.account = transport.venue, transport.account
        self._markets = dict(markets)
        self._clock = clock
        self._age = max_age_ms
        self._wake = wake
        self._capacity = capacity
        self._stream = self._new_stream()
        self.epoch = 1
        self._closed = False
        self._busy = False
        self._inspection: asyncio.Task[Any] | None = None
        self._checked: _InspectionCursor | None = None
        self._read: AccountRead | None = None
        self._baseline: int | None = None
        self._full_at = 0
        self._full_until = 0
        self._start = 0
        self._until = 0
        self._staged = False
        self._gap_seen = False
        self._scope: list[str] | None = None
        self._reconnecting = False
        self._hold_due = False
        self._revision = 0
        self._calls = 0
        self._restarts = 0
        self._conflicts = 0
        self._backoff_ns = 0
        self._last = "starting"
        self._retry_at = 0.0
        self._retries = 0
        self._opened_at = 0.0
        self._subscribed = False
        self._baseline_ready = False

    @property
    def stream(self) -> PrivateAccountStream:
        return self._stream

    @property
    def transport(self) -> CCXTSpotTransport:
        return self._transport

    def _new_stream(self) -> PrivateAccountStream:
        return PrivateAccountStream(
            self.transport, self._markets, capacity=self._capacity, wake=self._wake
        )

    def _prepare_scope_expansion(self, markets: dict[str, str]) -> PrivateAccountStream:
        if (
            self.transport._replies is None
            or self._closed
            or self._busy
            or self._staged
            or self._reconnecting
            or self._inspection is not None
            or self._hold_due
            or self.degraded
        ):
            raise ValueError("idle subscribed paper account required")
        if (
            type(markets) is not dict
            or len(markets) <= len(self._markets)
            or not self._markets.items() <= markets.items()
        ):
            raise ValueError("paper account roster must preserve existing market IDs and expand")
        return PrivateAccountStream(
            self.transport, markets, capacity=self._capacity, wake=self._wake
        )

    def _install_scope_expansion(self, stream: PrivateAccountStream) -> PrivateAccountStream:
        old = self._stream
        self.invalidate()
        # A real gap during the writer fence still requires ordinary recovery.
        self._hold_due |= old.gap
        self._markets = stream.markets
        self._install_stream(stream)
        self._retry_at = 0.0
        self._retries = 0
        self._opened_at = time.monotonic()
        return old

    def _install_stream(self, stream: PrivateAccountStream) -> None:
        self.epoch += 1
        self._conflicts = self._backoff_ns = 0
        self._gap_seen = False
        self._stream = stream

    async def start(self) -> None:
        if self._closed or self._last != "starting":
            raise ValueError("account stream already used")
        self._last = "recovery"
        await self.stream.start()
        self._opened_at = time.monotonic()

    async def reconnect(self) -> None:
        """An explicit new subscription invalidates every old page and cursor."""
        await self._replace_stream(automatic=False)

    async def _replace_stream(self, *, automatic: bool) -> None:
        if self._closed or self._busy or self._staged or self._reconnecting or self._inspection:
            raise ValueError("account read still in progress or closed")
        self._reconnecting = True
        self._retries = self._retries + 1 if automatic else 0
        self._retry_at = 0.0
        self._hold_due |= not self._gap_seen
        self.invalidate()
        try:
            await self.stream.close()
            if self._closed:
                raise ValueError("closed private account")
            self._install_stream(self._new_stream())
            self._last = "starting"
            await self.start()
        finally:
            self._reconnecting = False
            if self._wake:
                self._wake.set()

    def _retry_ms(self) -> int | None:
        if not self._retry_at or self._closed or not self._bound():
            return None
        deadline = max(
            self._retry_at, self.transport._blocked_until, self.transport._next_stream_token
        )
        return max(0, int((deadline - time.monotonic()) * 1000 + 0.999))

    def _bound(self) -> bool:
        try:
            self.transport._require_direct()
        except PermissionError:
            return False
        return (
            self.stream.transport is self.transport
            and (self.transport.venue, self.transport.account) == (self.venue, self.account)
            and (self.stream.venue, self.stream.account) == (self.venue, self.account)
        )

    @property
    def degraded(self) -> bool:
        return not self.stream.ready or not self._bound()

    def cooldown_ms(self) -> int:
        """Back off only a repeatedly invalidated read. A gap takes precedence."""
        if not self._backoff_ns or not self.stream.running:
            return 0
        delay = min(250, 25 << min(4, self._conflicts - 3))
        start = self._backoff_ns
        if self.stream.last_unscoped_ns > start:
            # Coalesce further wallet updates before spending another full
            # audit. Even a continuous burst must yield a retry within 1 s.
            start = self.stream.last_unscoped_ns
            delay = max(150, delay)
        deadline = min(start + delay * 1_000_000, self._backoff_ns + 1_000_000_000)
        return max(0, (deadline - time.monotonic_ns() + 999_999) // 1_000_000)

    def refresh_ms(self) -> int:
        """Wake at half age even when other accounts trigger intervening reads."""
        half = max(1, self._age // 2)
        retry = self._retry_ms()
        wait = half if retry is None else min(half, max(1, retry))
        if self._hold_due or not self.stream.running and not self._gap_seen:
            return 1
        if self._backoff_ns:
            # Another venue may have been reading when the deadline passed.
            return min(wait, max(1, self.cooldown_ms()))
        if (self._read is not None or self._restarts) and not self._staged:
            return 1  # Continue a successfully paced slice.
        if self._baseline is None:
            return wait  # Keep failed reads bounded by the normal heartbeat.
        elapsed = self._clock() - self._full_at
        remaining = (self._full_until - time.monotonic_ns()) // 1_000_000
        return max(1, min(wait, half - elapsed, remaining - half))

    def _baseline_current(self, age: int, until: int) -> bool:
        return not (
            self._baseline is None
            or self._staged
            or self._busy
            or self._closed
            or self._read is not None
            or self.stream.delivering
            or self.stream.dirty.is_set()
            or self._retry_ms() == 0
            or self.stream.ready != self._baseline_ready
            or not self._bound()
            or (not self.stream.running) != self._gap_seen
            or self.stream.revision != self._baseline
            or not 0 <= self._clock() - self._full_at < age
            or time.monotonic_ns() >= until
        )

    @property
    def proof_current(self) -> bool:
        """A subscribed, acknowledged baseline can authorize through its hard age."""
        return self._baseline_ready and self._baseline_current(self._age, self._full_until)

    @property
    def pending(self) -> bool:
        """Schedule a refresh before its proof expires."""
        return not self._baseline_current(self._age // 2, self._full_until - self._age * 500_000)

    @property
    def full_pending(self) -> bool:
        """A full audit has an unfinished page cursor, without a delivery yet."""
        return self._read is not None and self._scope is None and not self._staged

    @property
    def continuation(self) -> int | None:
        """Prior writer cursor for a bounded partial symbol read, never a new proof."""
        if self._scope is not None and not self._staged and (self._read or self._restarts):
            return self._baseline
        return None

    @property
    def observed_ms(self) -> int:
        # A symbol-only refresh cannot renew the untouched account's evidence.
        return self._start if self._scope is None else self._full_at

    @property
    def current(self) -> bool:
        return (
            not self._closed
            and self._staged
            and self._stable()
            and self.observed_ms <= self._clock() <= self.observed_ms + self._age
            and time.monotonic_ns() <= self._until
        )

    def _stable(self) -> bool:
        return (
            not self._closed
            and self._bound()
            and not self.stream.delivering
            and self.stream.revision == self._revision
            and (not self.stream.running) == self._gap_seen
        )

    def _read_window(self) -> tuple[asyncio.Event, float]:
        """Validate a page before signing or continuing a long response parse."""
        if self.stream.delivering or self.stream.revision != self._revision:
            raise AccountRevisionChanged("account changed during recovery")
        remaining = (self._until - time.monotonic_ns()) / 1_000_000_000
        if (
            self._closed
            or not self._busy
            or self._gap_seen != (not self.stream.running)
            or remaining <= 0
            or not 0 <= self._clock() - self.observed_ms <= self._age
        ):
            raise ValueError("account changed or expired during recovery")
        return self.stream.changed, remaining

    def status(self) -> dict[str, Any]:
        return dict(
            epoch=self.epoch,
            revision=self.stream.revision,
            degraded=self.degraded,
            pending=self.pending,
            last_read=self._last,
            requests=self._calls,
            revision_conflicts=self._conflicts,
            cooldown_ms=self.cooldown_ms(),
            channels=self.stream.channels,
            subscribed=self.stream.ready,
            reconnects=self._retries,
            retry_ms=self._retry_ms(),
            full_ms=self._full_at if self._baseline is not None else None,
        )

    def invalidate(self) -> None:
        self._checked = None
        self._read = None
        self._restarts = 0
        self._baseline = None
        self._staged = False
        self._last = "recovery"

    def _backoff(self) -> None:
        # Repeatedly superseded observations cannot prove a stable account.
        # Leave the gateway slot free and let gaps bypass this delay.
        if self._conflicts >= 3 and self.stream.running:
            self._backoff_ns = time.monotonic_ns()

    def _report_gap(self) -> None:
        self.invalidate()
        self._hold_due = False
        self._gap_seen = not self.stream.running
        if self.stream.gap:
            # Keep one retry at a time through extended outages, with bounded
            # backoff. This schedules a subscription, never a REST order.
            delay = 2 ** min(self._retries, _RECONNECT_BACKOFF_EXPONENT)
            self._retry_at = time.monotonic() + delay * random.uniform(1, 1.25)
        self.stream.drain()
        raise ValueError("private stream gap requires account recovery")

    def check_pacing(self) -> None:
        """Reject an obsolete audit before reserving the venue's next slot."""
        if self._read is None and not self._restarts:
            # A gap can stop a new read before _begin sees its first page.
            self._calls = 0
        if self._hold_due or not self.stream.running and not self._gap_seen:
            self._report_gap()
        if self.full_pending and (self.stream.revision != self._revision or self.stream.delivering):
            self._conflicts += 1
            self._backoff()
            self.invalidate()
            raise AccountRevisionChanged("account changed between slices")

    def acknowledge(self, accepted: bool) -> None:
        """Advance only after acceptance by the sole consumer of this delivery."""
        if self._inspection:
            raise ValueError("read-only inspection cannot acknowledge evidence")
        if not accepted or not self.current:
            # A peer can be paging or the owner committing when the push
            # arrives. Count the stale delivery once, not once per callback.
            if (
                self._staged
                and self.stream.running
                and (self.stream.delivering or self.stream.revision != self._revision)
            ):
                self._conflicts += 1
                self._backoff()
            self.invalidate()
            return
        self._baseline = self._revision
        self._conflicts = self._backoff_ns = 0
        if self._scope is None:
            self._full_at, self._full_until = self._start, self._until
            self._baseline_ready = self._subscribed
            if self._subscribed and time.monotonic() - self._opened_at >= 60:
                self._retries = 0
        self._staged = False
        self._read = None
        self._restarts = 0

    def _restart_scope(self) -> bool:
        # Keep only the affected names and their contiguous notification
        # boundary. No wallet, row, page cursor or age survives from the read.
        age = self._checked.age if self._checked else self._age
        if (
            self._scope is None
            or (self._baseline is None and self._checked is None)
            or self._restarts >= _SCOPED_RESTARTS
            or self.stream.revision <= self._revision
            or self.degraded
            or self._closed
            or time.monotonic_ns() > self._until
            or not 0 <= self._clock() - self._full_at <= age
        ):
            return False
        self._read = None
        self._restarts += 1
        self._last = "restarting"
        return True

    def restart_staged(self, revision: int) -> int | None:
        """Discard an invalidated scoped delivery still waiting for peer reads.

        Return the pages already charged to this slice. Never renew the
        original baseline or retry a gap, full audit or accepted delivery.
        """
        if not self._staged or revision != self._revision or not self._restart_scope():
            return None
        self._staged = False
        self._conflicts += 1
        return self._calls

    def _begin(
        self,
        known_orders: dict[str, str] | None,
        archived_orders: dict[str, str] | None,
        required_symbols: set[str] | None,
    ) -> None:
        now, mono = self._clock(), time.monotonic_ns()
        self._backoff_ns = 0
        if not self._restarts:
            self._calls = 0
        prior = self._checked.revision if self._checked else self._baseline
        if self._restarts:
            # The earlier interval is already represented in self._scope.
            prior = self._revision
        if self._hold_due or not self.stream.running and not self._gap_seen:
            self._report_gap()
        hints = self.stream.drain()
        self._subscribed = self.stream.ready
        self._revision = self.stream.revision
        self._start, self._until = now, mono + self._age * 1_000_000
        symbols = {s for hint in hints for s in hint.symbols}
        if self._restarts and self._scope:
            symbols.update(self._scope)
        # A balance or an unscoped event cannot identify affected markets.
        # A narrow read must cover every symbol in a contiguous hint set.
        age = self._checked.age if self._checked else self._age
        fresh = (
            (self._checked is not None or self._baseline is not None and self._baseline_ready)
            and not self.degraded
            and 0 <= now - self._full_at < age // 2
            and mono < self._full_until - age * 500_000
        )
        self._scope = None
        if (
            fresh
            and self._checked is None
            and self._revision == self._baseline
            and not hints
            and not required_symbols
        ):
            # A different venue triggered the sync. Re-check all balances
            # and locks without renewing the age of the last full audit.
            self._scope = []
            self._until = self._full_until
            return
        markets = self._markets
        # KuCoin lists every stream by symbol. HTX always needs one match
        # query per symbol, but a scoped read also splits both order lists.
        # Prefer the full audit for large bursts and account-wide endpoints.
        narrow = (
            len(symbols) == 1
            or self.venue == "kucoin"
            or self.venue == "htx"
            and 3 * len(symbols) < len(markets)
        )
        if (
            fresh
            and narrow
            and 0 < len(symbols) < len(markets)
            and (not required_symbols or required_symbols <= symbols)
            and all(h.stream in ("orders", "trades") and h.symbols for h in hints)
            and prior is not None
            and len(hints) == self._revision - prior
        ):
            self._scope = sorted(symbols)
            self._until = self._full_until
            markets = {s: self._markets[s] for s in self._scope}
        if known_orders and self._scope:
            known_orders = {k: s for k, s in known_orders.items() if s in markets}
        if archived_orders and self._scope:
            archived_orders = {k: s for k, s in archived_orders.items() if s in markets}
        self._read = AccountRead(
            self.transport,
            markets,
            known_orders=known_orders,
            archived_orders=archived_orders,
            revision=lambda: self.stream.revision,
            native_scope=("symbols" if len(markets) > 1 else "symbol")
            if self._scope
            else "account",
            now_ms=now,
        )

    async def inspect(
        self, owner: Owner, *, max_requests: int, full: bool = False
    ) -> dict[str, Any]:
        """Check private REST against the writer. Only clean, contiguous hints can narrow it."""
        if (
            self.transport._replies is not None
            or self._closed
            or self.degraded
            or self._busy
            or self._reconnecting
            or self._inspection
            or self._baseline is not None
            or self._read is not None
            or self._staged
            or self.cooldown_ms()
            or type(full) is not bool
            or type(max_requests) is not int
            or not 1 <= max_requests <= 100_000
        ):
            raise ValueError("fresh subscribed private account required")
        self._inspection = asyncio.current_task()
        checked = None
        try:
            loop = asyncio.get_running_loop()
            start = loop.time()
            async with asyncio.timeout(self._age / 1000):
                plan = await owner._inspect_private(self.venue, self.account, self._clock())
            if (
                self.degraded
                or self.stream.markets != self._markets
                or any(
                    symbol not in self._markets
                    or (mid is not None and self._markets[symbol] != mid)
                    for symbol, mid in plan["markets"].items()
                )
            ):
                raise ValueError("private account roster changed or incomplete")
            age = min(self._age, plan["max_age_ms"])
            deadline = start + age / 1000
            if loop.time() >= deadline:
                raise TimeoutError("private inspection plan expired")
            previous = self._checked
            if previous is not None and (
                full
                or previous.owner() is not owner
                or previous.stream is not self.stream
                or previous.epoch != self.epoch
                or previous.inspection_sequence != plan["inspection_sequence"]
                or previous.age != age
            ):
                self._checked = None
            async with asyncio.timeout_at(deadline):
                remaining = max_requests
                while remaining:
                    pages = min(8, remaining)
                    observation = await self.advance(
                        pages,
                        known_orders=plan["known"],
                        archived_orders=plan["archived"],
                        restart_on_hint=True,
                    )
                    if observation is not None:
                        break
                    # A notification can interrupt the first page of a slice.
                    # Count every attempted page, including discarded prefixes.
                    remaining = max_requests - self._calls
                else:
                    raise ValueError("private inspection request budget exhausted")
                if (
                    not self.current
                    or self.degraded
                    or observation["revision"] != self._revision
                    or observation["stream_epoch"] != self.epoch
                    or observation["stream_observed_ms"] != self.observed_ms
                ):
                    raise AccountRevisionChanged("private observation changed before inspection")
                scope = None
                if self._scope:
                    assert self._checked is not None
                    scope = (self._checked.revision, tuple(self._scope))
                result = await owner._inspect_private(
                    self.venue,
                    self.account,
                    self._clock(),
                    plan["inspection_sequence"],
                    observation,
                    scope,
                )
                if not self.current or self.degraded or loop.time() >= deadline:
                    raise AccountRevisionChanged("private observation changed during inspection")
                if result.pop("unchanged"):
                    if scope is None:
                        self._full_at = self._start
                        self._full_until = self._until - (self._age - age) * 1_000_000
                    checked = _InspectionCursor(
                        weakref.ref(owner),
                        self.stream,
                        self.epoch,
                        plan["inspection_sequence"],
                        self._revision,
                        age,
                    )
                self._conflicts = self._backoff_ns = 0
                return result
        finally:
            self.invalidate()  # No baseline, ACK, or reusable page from a diagnostic.
            self._checked = checked
            self._inspection = None

    async def advance(
        self,
        max_pages: int = 8,
        *,
        known_orders: dict[str, str] | None = None,
        archived_orders: dict[str, str] | None = None,
        restart_on_hint: bool = False,
        required_symbols: set[str] | None = None,
    ) -> dict[str, Any] | None:
        """Read one bounded slice. Neither an interrupted nor a stale prefix is usable."""
        if (
            self._closed
            or self._reconnecting
            or self._inspection is not None
            and asyncio.current_task() is not self._inspection
            or self._busy
            or self._staged
            or self._last == "starting"
            or type(max_pages) is not int
            or not 1 <= max_pages <= 128
        ):
            raise ValueError("account synchronization not ready")
        if self._inspection is None:
            self._checked = None
        if self._read is None and self._retry_ms() == 0:
            await self._replace_stream(automatic=True)
        self._busy = True
        guard = self.transport._read_guard
        token = guard.set(self._read_window)
        try:
            # A resolved SDK future can precede its watch task by one turn.
            # A still outstanding delivery fails the stability check below.
            if self.stream.delivering:
                await asyncio.sleep(0)
            if self._read is not None and not self.stream.running and not self._gap_seen:
                self._report_gap()
            if (
                self._read is not None
                and self.stream.running
                and self.stream.revision != self._revision
            ):
                if not restart_on_hint or not self._restart_scope():
                    raise AccountRevisionChanged("account changed between slices")
                # The notification arrived during pacing. The reserved slot
                # is still available for the first page of the new read.
                self._conflicts += 1
            if self._read is None:
                self._begin(known_orders, archived_orders, required_symbols)
            read = self._read
            if not self._stable() or time.monotonic_ns() > self._until:
                raise ValueError("account changed or expired between slices")
            result: dict[str, Any] | None
            if read is None:
                self._calls += 1
                balances = await self.transport.balances()
                result = dict(
                    venue=self.venue,
                    account=self.account,
                    revision=self._revision,
                    since=self._baseline,
                    open=[],
                    closed=[],
                    trades=[],
                    balances=balances,
                    complete=self.transport._replies is not None,
                )
                if not result["complete"]:
                    result["source"] = "private_rest"
            else:
                before = read.requests
                try:
                    result = await read.advance(max_pages)
                finally:
                    self._calls += read.requests - before
            if self.stream.delivering:
                await asyncio.sleep(0)
            if self.stream.revision != self._revision:
                raise AccountRevisionChanged("account changed during recovery")
            if (
                not self._stable()
                or time.monotonic_ns() > self._until
                or self._read is not read
                or (read is None and self._baseline is None)
            ):
                raise ValueError("account changed or expired during recovery")
            if result is None:
                return None
            inventory = PENDING_INVENTORY_FIELDS.get(self.venue)
            if (
                inventory is not None
                and (self._scope is None or self.venue in SCOPED_INVENTORY_VENUES and self._scope)
                and result.get(inventory) is not True
            ):
                raise ValueError("conditional inventory missing from audit")
            self._staged = True
            if not self.current:
                raise ValueError("expired account observation")
            self._last = "balances" if read is None else "symbols" if self._scope else "full"
            if self._scope:
                prior = self._checked.revision if self._checked else self._baseline
                result.update(since=prior, read_symbols=list(self._scope))
            result["stream_epoch"] = self.epoch
            result["stream_degraded"] = not self._subscribed or self.degraded
            result["stream_observed_ms"] = self.observed_ms
            return result
        except AccountRevisionChanged:
            self._conflicts += 1
            if restart_on_hint and self._restart_scope():
                return None  # The next paced slot starts from the wallet again.
            if restart_on_hint:
                self._backoff()
            self.invalidate()
            raise
        except BaseException:
            self.invalidate()
            raise
        finally:
            guard.reset(token)
            self._busy = False

    async def close(self) -> None:
        self._closed = True
        self.invalidate()
        await self.stream.close()
