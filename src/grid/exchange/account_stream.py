"""Bounded, account-scoped private WebSocket invalidation for spot reconciliation.

A local revision is never an exchange sequence. The SDK can coalesce updates,
return a rolling cache, or omit fields. A hint can only invalidate a read,
never prove a fill, a balance, an order cancellation, or stream completeness.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

from grid.exchange import account_auth, okx_htx_account, spot
from grid.exchange.models import token
from grid.exchange.order_audit import TransportReached

_MAX_SILENCE_MS = 90_000
_SUBSCRIBE_MS = 15_000
_CHANNELS = frozenset(("orders", "trades", "balance"))
_HEALTH_POLL_SECONDS = 1.0


@dataclass(frozen=True, slots=True)
class AccountHint:
    venue: str
    account: str
    stream: str
    symbols: tuple[str, ...]
    revision: int


class PrivateAccountStream:
    """One stream generation. Subscribe before starting the account read."""

    def __init__(
        self,
        transport: spot.CCXTSpotTransport,
        markets: dict[str, str],
        *,
        capacity: int = 1024,
        wake: asyncio.Event | None = None,
    ) -> None:
        if type(capacity) is not int or not 1 <= capacity <= 20_000:
            raise ValueError("invalid private queue bound")
        # Use exactly the same scoped roster checks as exhaustive recovery.
        self._markets = spot.AccountRead(transport, markets, revision=lambda: 0).markets
        self._transport = transport
        self._mock = transport._replies is not None
        self._capacity = capacity
        self._wake = wake
        self.venue = transport.venue
        self.account = transport.account
        self._business = self.venue == "okx" and not self._mock
        self._required = (
            _CHANNELS.union(okx_htx_account.ALGO_CHANNELS) if self._business else _CHANNELS
        )
        if self.venue in account_auth.TRIGGER_WATCH_KEYS and not self._mock:
            self._required = _CHANNELS.union(("triggerOrders",))
        self.dirty = asyncio.Event()
        # A native callback can precede the watch coroutine. Interrupt
        # unsigned reads immediately, without advertising an unqueued hint.
        self.changed = asyncio.Event()
        # A queued hint may already have set changed before a paced read.
        # A disconnect must still wake that read without draining the hint.
        self.stopped = asyncio.Event()
        self._pending: list[AccountHint] = []
        self._symbols = 0
        self._revision = 0
        self.last_unscoped_ns = 0
        self._gap = False
        self._started = False
        self._confirmed: set[str] = set()
        self._delivering: dict[str, float] = {}
        self._client: Any = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._closing: asyncio.Task[None] | None = None

    @property
    def transport(self) -> spot.CCXTSpotTransport:
        return self._transport

    @property
    def markets(self) -> dict[str, str]:
        return self._markets.copy()

    @property
    def gap(self) -> bool:
        return self._gap

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def delivering(self) -> bool:
        """A native frame has resolved a watch but its hint is not queued yet."""
        return self.running and bool(self._delivering)

    def _arriving(self, channel: str) -> None:
        if self.running:
            if channel in self._delivering or channel not in _CHANNELS:
                self._invalidate()
                return
            self._delivering[channel] = time.monotonic()
            self.changed.set()

    @property
    def running(self) -> bool:
        # Subscription supervision is active. This does not imply delivery.
        return self._started and not self._gap and self._closing is None

    @property
    def ready(self) -> bool:
        """All subscriptions have evidence in this generation, independent of REST."""
        return self.running and self._confirmed == self._required

    @property
    def channels(self) -> list[str]:
        return sorted(self._confirmed) if self.running else []

    def _acknowledge(self, channel: str) -> None:
        if not self.running or channel in self._confirmed:
            return
        if channel not in self._required:
            self._invalidate()
            return
        self._confirmed.add(channel)
        if self.ready and self._wake is not None:
            self._wake.set()

    def drain(self) -> list[AccountHint]:
        pending, self._pending = self._pending, []
        self._symbols = 0
        self.dirty.clear()
        if not self.delivering:
            self.changed.clear()
        return pending

    def _queue(self, stream: str, symbols: tuple[str, ...]) -> None:
        if stream != "gap" and (
            len(self._pending) >= self._capacity or self._symbols + len(symbols) > 20_000
        ):
            self._invalidate()
            return
        self._symbols += len(symbols)
        self._revision += 1
        if not symbols:
            self.last_unscoped_ns = time.monotonic_ns()
        self._pending.append(AccountHint(self.venue, self.account, stream, symbols, self._revision))
        wake = stream == "gap" or not self.dirty.is_set()
        self.dirty.set()
        self.changed.set()
        if wake and self._wake is not None:
            self._wake.set()

    def _invalidate(self) -> None:
        if self._gap or self._closing is not None:
            return
        self._gap = True
        self.stopped.set()
        # An exhaustive read supersedes every partial hint, even on overflow.
        self._delivering.clear()
        self._pending.clear()
        self._queue("gap", ())
        self._closing = asyncio.create_task(self._shutdown())

    def _missed(self) -> None:
        if self.running:
            self._queue("unscoped", ())

    def _check(self) -> None:
        self.transport._require_direct()
        if (self.venue, self.account) != (self.transport.venue, self.transport.account):
            raise PermissionError("private stream scope changed")

    def _accept(self, stream: str, data: Any) -> None:
        if not self.running:
            return
        self._check()
        if stream == "balance":
            if not isinstance(data, dict) or not any(
                isinstance(data.get(name), dict) and data[name]
                for name in ("free", "used", "total")
            ):
                raise ValueError("invalid private balance notification")
            self._queue(stream, ())
            return
        if (
            stream not in ("orders", "trades")
            or not isinstance(data, list)
            or not 1 <= len(data) < account_auth.CACHE_LIMIT
        ):
            raise ValueError("invalid or saturated private update")
        symbols: set[str] = set()
        for row in data:
            if not isinstance(row, dict) or row.get("symbol") not in self._markets:
                raise ValueError("unknown private market")
            token(row["id"])
            symbol = row["symbol"]
            if not self._mock:
                self.transport._market(symbol, self._markets[symbol])
            symbols.add(symbol)
        self._queue(stream, tuple(sorted(symbols)))

    def inject(self, stream: str, payload: Any = None) -> None:
        """Exercise ingress on a transport built with explicit mock replies only."""
        if not self._mock or not self.running:
            raise PermissionError("active invented account required")
        try:
            self._accept(stream, payload)
        except Exception:
            self._invalidate()

    def _own_task(self) -> bool:
        # KuCoin token negotiation and socket establishment run as SDK
        # children. A cancelled watch alone would abandon their requests.
        task = asyncio.current_task()
        if task is None or not self.running:
            return False
        if task not in self._tasks:
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        return True

    async def start(self) -> None:
        if self._started or self._closing is not None:
            raise RuntimeError("new private stream generation required")
        self._check()
        self._started = True
        if self._mock:
            self._confirmed.update(_CHANNELS)
            return
        try:
            sdk, _ = spot._private_session(self.venue, self.account)
            self._client = sdk
            account_auth.prepare(
                sdk,
                self.transport,
                self._markets,
                self._invalidate,
                self._own_task,
                self._acknowledge,
                self._missed,
                self._arriving,
            )
            for stream, method in (
                ("orders", sdk.watch_orders),
                ("trades", sdk.watch_my_trades),
                ("balance", sdk.watch_balance),
            ):
                self._tasks.add(asyncio.create_task(self._watch(stream, method)))
            if self._business or self.venue in account_auth.TRIGGER_WATCH_KEYS:
                self._tasks.add(asyncio.create_task(self._watch_conditionals(sdk)))
            self._tasks.add(asyncio.create_task(self._monitor(sdk)))
        except (Exception, TransportReached):
            self._invalidate()
            await self.close()
            raise PermissionError("private stream setup refused") from None

    async def _monitor(self, sdk: Any) -> None:
        # A quiet account need not trade. Require inbound frames (including
        # pongs), never use our own outbound ping as proof of connectivity.
        started = time.monotonic()
        try:
            while self.running:
                await asyncio.sleep(_HEALTH_POLL_SECONDS)
                self._check()
                now = time.monotonic()
                age = now - started
                if any((now - at) * 1000 >= _SUBSCRIBE_MS for at in self._delivering.values()):
                    break  # A stuck SDK consumer requires a new generation.
                if not self.ready and age * 1000 >= _SUBSCRIBE_MS:
                    break
                if self.venue == "bingx" and age >= 1800:
                    break
                if age * 1000 < _MAX_SILENCE_MS:
                    continue
                sockets = [s for u, s in sdk.clients.items() if u.startswith("wss://")]
                at = sdk.milliseconds()
                if len(sockets) != 1 + self._business or any(
                    not 0 <= at - s.last_message_at < _MAX_SILENCE_MS for s in sockets
                ):
                    break
        except Exception:
            pass
        finally:
            self._invalidate()

    async def _watch_conditionals(self, sdk: Any) -> None:
        try:
            self._check()
            if self.venue in account_auth.TRIGGER_WATCH_KEYS:
                # Same authenticated socket. Native callbacks queue unscoped
                # hints and leave this subscription waiting for a disconnect.
                await sdk.watch_orders(params={"type": "spot", "trigger": True})
            else:
                await okx_htx_account.watch_algos(sdk)
        except (Exception, TransportReached):
            pass
        finally:
            self._invalidate()

    async def _watch(self, stream: str, method: Any) -> None:
        try:
            while self.running:
                self._check()
                params = {}
                if self.venue == "okx":
                    # Event-driven balances avoid periodic invalidation of quiet reads.
                    params = (
                        {"extraParams": '{"updateInterval":"0"}'}
                        if stream == "balance"
                        else {"type": "spot"}
                    )
                self._accept(stream, await method(params=params))
                self._delivering.pop(stream, None)
                # A cached SDK result can complete synchronously. Allow control
                # and recovery to run even under a continuous burst.
                await asyncio.sleep(0)
        except asyncio.CancelledError:
            self._invalidate()
            raise
        except (Exception, TransportReached):
            # Exceptions and private URLs can contain account details and tokens.
            self._invalidate()

    async def _shutdown(self) -> None:
        self._delivering.clear()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        if self._client is not None:
            client, self._client = self._client, None
            try:
                await client.close()
            except Exception:
                if not self._gap:
                    self._gap = True
                    self._queue("gap", ())

    async def close(self) -> None:
        if self._closing is None:
            self.stopped.set()
            self.changed.set()
            self._closing = asyncio.create_task(self._shutdown())
        await asyncio.shield(self._closing)
