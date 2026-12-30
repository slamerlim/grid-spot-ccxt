"""One paper owner, independently supplied venue facts and a bounded event loop."""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
import signal
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, Any

from grid.exchange.market_stream import PublicMarketStream, public_proxies
from grid.exchange.models import MarketObservation, ReadError, map_market, token
from grid.live import engine, listings
from grid.live.config import money, number
from grid.live.execution import OfflineBatchGateway
from grid.live.feed import MockMarketData, bind_price_rules, book_event, market_row
from grid.live.minute_feed import MinuteFeed
from grid.live.minute_history import DEFAULT_ROOT
from grid.live.owner import LiveError, Owner, _BackupBoundary
from grid.live.paper import MarketRefresh, PaperAccount, match_books
from grid.live.runtime import (
    HOUR,
    MAX_ORDER_BATCH,
    MAX_PAPER_BATCH,
    PRIORITY_CONTROLS,
    integer,
    require,
)
from grid.live.store import (
    MonitorSnapshot,
    PaperWorkspace,
    StoreError,
    identity,
    read_snapshot,
    recover_paper_snapshots,
    venue_digest,
)
from grid.live.stream import Subscriptions

if TYPE_CHECKING:
    from grid.exchange.account_sync import AccountSync
    from grid.exchange.spot import CCXTSpotTransport


_HISTORY_PAGES_PER_VENUE = 8


class _MarketInterrupted(Exception):
    """The supervisor needs the shared request budget for higher-priority work."""


class _MarketWaits:
    """Only a wait for a slot can be interrupted. Already admitted reads finish."""

    def __init__(self) -> None:
        self.waiting: set[asyncio.Task[Any]] = set()
        self.stopped = False

    async def pace(self, account: PaperAccount, method: str) -> None:
        if self.stopped:
            raise _MarketInterrupted
        lane = asyncio.current_task()
        assert lane is not None
        self.waiting.add(lane)
        try:
            await account.pace(method)
        except asyncio.CancelledError:
            if not self.stopped:
                raise
            raise _MarketInterrupted from None
        finally:
            self.waiting.remove(lane)

    def stop(self) -> None:
        if not self.stopped:
            self.stopped = True
            for lane in self.waiting:
                lane.cancel()


@contextlib.contextmanager
def _input_notifications(workspace: Path, wake: asyncio.Event) -> Iterator[None]:
    """Wake on atomic input publication. Only the normal binary reader admits data."""
    # Python 3.12/3.13 expose no inotify wrappers. Resolve the existing
    # process symbols on Linux only. No disk library or optional dependency.
    import ctypes

    fd = -1
    watching = False
    loop = asyncio.get_running_loop()

    def ready() -> None:
        try:
            data = os.read(fd, 65536)
        except BlockingIOError:
            return
        # A hint only. Extra wakeups are safe, missing ones are covered
        # by the periodic heartbeat. Ignore our own monitor/venue renames.
        if b"input.bin\0" in data:
            wake.set()

    try:
        try:
            libc = ctypes.CDLL(None)
            fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
            # IN_ONLYDIR | IN_DONT_FOLLOW | IN_MOVED_TO | IN_CLOSE_WRITE
            if fd >= 0 and libc.inotify_add_watch(fd, os.fsencode(workspace), 0x03000088) >= 0:
                loop.add_reader(fd, ready)
                watching = True
        except (AttributeError, OSError, NotImplementedError):
            pass
        yield
    finally:
        if watching:
            loop.remove_reader(fd)
        if fd >= 0:
            os.close(fd)


class PaperSupervisor:
    def __init__(
        self,
        owner: Owner,
        workspace: Path,
        *,
        stream_proxies: tuple[str, ...] | None = None,
        minute_root: Path = DEFAULT_ROOT,
        minute_sources: Path | None = None,
        paper_products: dict[str, list[str]] | None = None,
        resume_after_reboot: bool = False,
        clock: Callable[[], int] = lambda: time.time_ns() // 1_000_000,
    ) -> None:
        self.owner = owner
        self.cfg = owner.configuration
        self.limits = self.cfg["supervision"]
        self.mr = "mr_v1" in self.cfg["profile"]["configuration"]
        self.clock = clock
        self.workspace = workspace
        self._resume_after_reboot = resume_after_reboot
        self._started = False
        self._boot_resume_pending = False
        self.stream_proxies = None if stream_proxies is None else public_proxies(stream_proxies)
        self.streams: dict[str, Subscriptions] = {}
        self._wake = asyncio.Event()
        self._monitor_only = False
        self.minutes = (
            MinuteFeed(
                self.cfg,
                clock,
                self.stream_proxies,
                wake=self._wake,
                root=minute_root,
                sources=minute_sources,
                products=paper_products,
            )
            if self.mr and self.stream_proxies is not None
            else None
        )
        require(
            self.minutes is not None
            or (paper_products is None and minute_sources is None and minute_root == DEFAULT_ROOT),
            "automatic minute options require an MR public stream",
        )
        self.session = secrets.token_hex(16)
        self.last_input = 0
        self._normal_stamp: tuple[int, ...] | None = None
        self.input_stamp: tuple[int, ...] | None = None
        self.accounts = {v["id"]: PaperAccount(self.cfg, v["id"]) for v in self.cfg["venues"]}
        self._private: dict[str, AccountSync] = {}
        self.sources = {v: MockMarketData(v, self.cfg["max_markets"]) for v in self.accounts}
        self._catalogue_locks = {v: asyncio.Lock() for v in self.accounts}
        self._venue_limits = {a.venue: a.batch_limit for a in self.accounts.values()}
        # Give the automatic feed a turn after at most 200 ms of placements
        # per venue. Withdrawals still use the account-proof budget.
        self._placement_limits = (
            {
                a.venue: max(1, a.rate // (5 * a.weights.get("place", 1)))
                for a in self.accounts.values()
            }
            if self.minutes
            else {}
        )
        capacity = min(self._venue_limits.values())
        self.gateway = OfflineBatchGateway(
            owner,
            self.accounts,
            clock=clock,
            save_venue_state=self._save_accounts,
            max_batch=min(MAX_PAPER_BATCH, max(MAX_ORDER_BATCH, capacity)),
        )
        self.gateway.poll_control = self._poll_control
        self.stop = asyncio.Event()
        self._poll_lock = asyncio.Lock()
        self._save_lock = asyncio.Lock()
        self._step_lock = asyncio.Lock()
        self._read_book_turn = 0
        self._check_at = 0.0
        self._revoked = False
        self._interrupts = 0
        self._priority_controls = 0
        self._refresh_pending = False
        self._deferred_events: list[dict[str, Any]] = []
        for account in self.accounts.values():
            account.allow_placement = self._allow_placement
            account.placement_epoch = self._placement_epoch
            account.poll_priority = self._poll_priority
            account.pending_quote = self._pending_quote
        self._close_task: asyncio.Task[None] | None = None
        self._saved: tuple[int, ...] = ()
        self._run_id = ""
        self._last_backup: int | None = None
        self._periodic_backup: tuple[Path, asyncio.Task[dict[str, Any]], _BackupBoundary] | None = (
            None
        )
        self.backup_path: Path | None = None
        self.status: dict[str, Any] = {}
        self.alerts: dict[str, int] = {}
        self._monitor_snapshot = MonitorSnapshot()

    async def watch_account(
        self, transport: CCXTSpotTransport, markets: dict[str, str], *, capacity: int = 1024
    ) -> AccountSync:
        """Attach an invented, read-only private stream. It owns the transport until close."""
        return await self._watch_account(transport, markets, capacity=capacity)

    async def watch_paper_account(
        self,
        orders: CCXTSpotTransport,
        account: CCXTSpotTransport,
        markets: dict[str, str],
        *,
        capacity: int = 1024,
    ) -> AccountSync:
        """Pair finite invented sessions, optionally before recovering the workspace."""
        from grid.exchange.spot import CCXTSpotTransport

        require(
            type(orders) is CCXTSpotTransport
            and type(account) is CCXTSpotTransport
            and orders is not account
            and orders._replies is not None
            and (orders.venue, orders.account) == (account.venue, account.account),
            "distinct invented sessions for the same account required",
        )
        return await self._watch_account(account, markets, capacity=capacity, orders=orders)

    async def expand_paper_account(self, venue: str, markets: dict[str, str]) -> AccountSync:
        """Install an explicitly supplied larger private roster at a step boundary."""
        async with self._step_lock:
            account = self.accounts.get(venue)
            if (
                not self._started
                or self.stop.is_set()
                or self._close_task is not None
                or account is None
                or not account.composed
                or self.gateway._task is not None
                and not self.gateway._task.done()
            ):
                raise ValueError("idle paired paper account required")
            sync, orders = account.private_sync, account._order_wire
            assert sync is not None and orders is not None
            orders._require_direct()
            require(orders._mock_orders is not None, "paper sender unavailable")
            replacement = sync._prepare_scope_expansion(markets)

            async def install() -> None:
                try:
                    await replacement.start()
                    self.status = await self.owner._expand_fixture_scope(
                        venue, account.account, replacement.markets, sync.epoch + 1
                    )
                except BaseException:
                    await replacement.close()
                    raise
                previous = sync._install_scope_expansion(replacement)
                account._fixture_read_revision = None
                account.dirty.set()
                self._wake.set()
                await previous.close()
                await self._poll_control()
                self.monitor()

            # A cancelled caller cannot release the step boundary with a
            # writer update admitted but its stream still on the old roster.
            work = asyncio.create_task(install())
            cancelled = None
            while not work.done():
                try:
                    await asyncio.shield(work)
                except asyncio.CancelledError as error:
                    cancelled = error
            work.result()
            if cancelled is not None:
                raise cancelled
            return sync

    async def _watch_account(
        self,
        transport: CCXTSpotTransport,
        markets: dict[str, str],
        *,
        capacity: int,
        orders: CCXTSpotTransport | None = None,
    ) -> AccountSync:
        from grid.exchange.account_sync import AccountSync
        from grid.exchange.spot import CCXTSpotTransport

        require(
            type(transport) is CCXTSpotTransport
            and transport._replies is not None
            and transport._mock_orders is None
            and transport.venue in self.accounts
            and not self.stop.is_set()
            and self._close_task is None
            and (self._started or self.owner._paper_workspace is None)
            and (self.gateway._task is None or self.gateway._task.done()),
            "idle invented account stream required",
        )
        account = self.accounts[transport.venue]
        require(
            account.account == transport.account
            and account.private_sync is None
            and account._mock_read is None
            and account._order_wire is None,
            "misbound or already attached account stream",
        )
        sync = AccountSync(
            transport,
            markets,
            max_age_ms=self.limits["account_age_ms"],
            clock=self.clock,
            capacity=capacity,
            wake=self._wake,
        )
        if orders is not None:
            orders._enable_mock_orders()
            account._order_wire = orders
        account._mock_source = True
        account.private_sync = sync
        self._private[account.venue] = sync
        account.dirty.set()
        if self._started:
            await self.owner.call({"type": "bind_fixtures", "venues": [account.venue]})
            self.status = await self.owner.call({"type": "account_hold"})
        if orders is None:
            await sync.start()
        elif self._started and not await self._start_paired_account(sync):
            raise PermissionError("paired paper account was refused")
        self._wake.set()
        return sync

    async def _start_paired_account(self, sync: AccountSync) -> bool:
        account = self.accounts[sync.venue]
        orders = account._order_wire
        assert orders is not None
        try:
            await sync.start()
            orders._require_direct()
        except PermissionError:
            pass  # The private pair itself was refused.
        else:
            if orders._mock_orders is not None and await self.owner._bind_fixture_sender(
                sync.venue, sync.account, sync.stream.markets
            ):
                return True
        # Keep durable fixture provenance and isolate cleanup of a refused pair.
        try:
            await account.close()
        except Exception:
            account.calls["private_close_failed"] += 1
        account.private_sync = None
        account._order_wire = None
        del self._private[account.venue]
        return False

    async def _start_paired_accounts(self) -> None:
        paired = {
            venue: sync
            for venue, sync in self._private.items()
            if self.accounts[venue]._order_wire is not None
        }
        if paired:
            await self.owner.call({"type": "bind_fixtures", "venues": list(paired)})
            for sync in paired.values():
                await self._start_paired_account(sync)

    async def watch_paper_orders(self, transport: CCXTSpotTransport) -> None:
        """Use a finite CCXT response queue for this simulated venue's order replies."""
        from grid.exchange.spot import CCXTSpotTransport

        require(
            type(transport) is CCXTSpotTransport
            and transport._replies is not None
            and transport.venue in self.accounts
            and not self.stop.is_set()
            and self._close_task is None
            and (self.gateway._task is None or self.gateway._task.done()),
            "idle paper order transport required",
        )
        account = self.accounts[transport.venue]
        require(
            account.account == transport.account
            and not account._mock_source
            and account._mock_read is None
            and account.private_sync is None
            and account._order_wire is None,
            "misbound or already attached order transport",
        )
        transport._enable_mock_orders()
        account._order_wire = transport

    async def _save_accounts(self) -> None:
        async with self._save_lock:
            for _ in range(2):
                await self._save_revision()
                if self._saved == tuple(a.revision for a in self.accounts.values()):
                    return
            raise LiveError("paper accounts changed during snapshot")

    def _workspace_lease(self) -> PaperWorkspace:
        workspace = self.owner._paper_workspace
        if workspace is None or self.owner._closed:
            raise LiveError("supervised workspace lease required")
        return workspace

    async def _save_revision(self) -> None:
        # Independent invented exchange facts. A lost or stale copy never
        # authorizes reconstruction of accepted orders from local intent.
        revisions = tuple(a.revision for a in self.accounts.values())
        if revisions == self._saved:
            return
        body = {
            v: dict(
                account=a.account,
                orders=a.orders,
                trades=a.trades,
                **({"archived": a.archived} if a.archived else {}),
                books={
                    k: a.books[k]
                    for k in {o["symbol"] for o in a.orders.values() if o["status"] == "open"}
                    if k in a.books
                },
                revision=a.revision,
                connected=a.connected,
                total={k: money(t) for k, t in a.total.items()},
            )
            for v, a in self.accounts.items()
        }
        await self.owner.save_paper_accounts(
            self.workspace,
            self._run_id,
            body,
            financial_revisions={v: a.financial_revision for v, a in self.accounts.items()}
            if all(a.revision == a._stream_revision for a in self.accounts.values())
            else None,
            poll_control=self._poll_control if self._saved and not self.stop.is_set() else None,
        )
        self._saved = revisions

    async def start(self) -> dict[str, Any]:
        require(not self._run_id, "already started")
        workspace = await self.owner._lock_paper_workspace(self.workspace)
        # Retain the held status before archive verification can refuse and
        # close the writer to further requests, including status reads.
        self.status = await self.owner.call({"type": "status"})
        try:
            self.status = await self.owner.call(
                dict(
                    type="supervisor_start",
                    workspace=str(self.workspace),
                    resume_after_reboot=self._resume_after_reboot,
                )
            )
            self._boot_resume_pending = bool(
                self._resume_after_reboot and self.status.get("restart_armed")
            )
            require(
                self.owner._paper_workspace is workspace and not self.owner._closed, "owner closed"
            )
            self._run_id = self.status["run_id"]
            recover_paper_snapshots(workspace, self.session, self._check_venue_recovery)
            require(self.clock() >= self.status["now_ms"], "wall clock behind durable journal")
            archives = self.status.get("paper_archives", {})
            try:
                saved = read_snapshot(self.workspace, "venue.bin", workspace=workspace)
            except FileNotFoundError:
                require(
                    self.status["sequence"] == 1, "independent venue state missing after restart"
                )
            else:
                rows = self._venue_image(saved)
                for v, a in self.accounts.items():
                    row = rows[v]
                    a.archived = row.get("archived", {})
                    a.archive_marker = archives.get(v)
                    a.last_trade.update(a.archived.get("last_trade", {}))
                    a._mock_source = a.private_sync is not None or v in self.status.get(
                        "fixture_venues", ()
                    )
                    a.orders, a.trades = row["orders"], row["trades"]
                    a.books = row["books"]
                    for trade in a.trades:
                        a.last_trade[trade["symbol"]] = max(
                            trade["timestamp"], a.last_trade.get(trade["symbol"], 0)
                        )
                    a.total = {k: number(t) for k, t in row["total"].items()}
                    a.revision, a.connected = row["revision"], row["connected"]
                    a.financial_revision = a.revision
                self._saved = tuple(a.revision for a in self.accounts.values())
                for a in self.accounts.values():
                    a.advance(self.clock())
            await self._save_accounts()
        except (LiveError, OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            # A refused restore must not publish a partially loaded venue on
            # shutdown or leave the previous session reporting it is running.
            self._saved = ()
            with contextlib.suppress(LiveError, OSError, StoreError):
                self.status["hold_reason"] = (
                    str(error)
                    if isinstance(error, (LiveError, ValueError))
                    else "independent venue state could not be restored"
                )
                self.monitor()
            raise
        # Give operators the current control session while recovery is held.
        self.monitor()
        await self._start_paired_accounts()
        self.status = await self.gateway.synchronize(
            service_emergency=True, pending_withdrawals=self._durable_withdrawals()
        )
        await self.backup(service_emergency=True)
        if self.minutes:
            self.minutes.start(self.status)
        elif self.stream_proxies is not None:
            self._restore_streams()
        await self._resume_at_boot()
        self.monitor()
        self._started = True
        return self.status

    def _venue_image(self, saved: dict[str, Any]) -> dict[str, dict[str, Any]]:
        rows: dict[str, dict[str, Any]] = saved["venues"]
        require(
            saved["run_id"] == self._run_id
            and set(rows) == set(self.accounts)
            and venue_digest(rows) == saved["digest"],
            "invalid independent venue state",
        )
        archives = self.status.get("paper_archives", {})
        for venue, account in self.accounts.items():
            row = rows[venue]
            require(row["account"] == account.account, "account scope changed")
            require(
                (identity(row["archived"]) if "archived" in row else None) == archives.get(venue),
                "paper archive generation mismatch",
            )
        return rows

    def _check_venue_recovery(
        self, candidate: dict[str, Any], current: dict[str, Any] | None
    ) -> None:
        snapshot = self._venue_image(candidate)
        if current is None:
            require(self.status["sequence"] == 1, "committed venue snapshot missing")
            return
        for venue, prior in self._venue_image(current).items():
            row = snapshot[venue]
            require(
                row == prior
                or (
                    integer(row["revision"], 2**63 - 1) > integer(prior["revision"], 2**63 - 1)
                    and prior["orders"].keys() <= row["orders"].keys()
                    and row["trades"][: len(prior["trades"])] == prior["trades"]
                ),
                "interrupted venue snapshot regressed or conflicted",
            )

    def _subscribe(
        self,
        venue: str,
        observations: dict[str, MarketObservation],
        markets: list[dict[str, Any]],
    ) -> None:
        if self.stream_proxies is None:
            return
        active = {k: m for k, m in observations.items() if m.active is True}
        if not active:
            return
        source = PublicMarketStream(
            venue,
            active,
            proxies=self.stream_proxies,
            clock=self.clock,
            max_age_ms=self.cfg["book_age_ms"],
        )
        since = {
            m["market"].split(":", 1)[1]: m.get("history_since_ms", m["last_bar"])
            for m in markets
            if m["market"].startswith(venue + ":")
        }
        bind_price_rules(
            source,
            {
                m["market"].split(":", 1)[1]: m
                for m in markets
                if m["market"].startswith(venue + ":") and m["eligible"] and "reference_kind" in m
            },
        )
        self.streams[venue] = Subscriptions(source, since, wake=self._wake)

    def _restore_streams(self) -> None:
        # Restore subscription routing only. Never republish old market rules,
        # books, account approvals or a fabricated fresh observation.
        markets = self.status["markets"]
        for row in markets:
            if "stream_ids" not in row:
                continue
            venue, symbol = row["market"].split(":", 1)
            if row["retired"] and row["owned"] == row["reserved_quote"] == "0":
                continue
            base_id, quote_id = row["stream_ids"]
            base, quote = symbol.split("/")
            raw: dict[str, Any] = dict(
                id=token(row["raw_id"]),
                symbol=symbol,
                base=base,
                quote=quote,
                baseId=token(base_id),
                quoteId=token(quote_id),
                spot=True,
                type="spot",
                contract=False,
                active=True,
            )
            if "stream_price_tick" in row:
                raw["precision"] = {"price": row["stream_price_tick"]}
            self.sources[venue].observations[symbol] = map_market(raw, venue, 4, 1, 0)
        for venue, feed in self.sources.items():
            self._subscribe(venue, feed.observations, markets)

    async def backup(self, *, service_emergency: bool = False) -> dict[str, Any]:
        await self._collect_periodic_backup(wait=True)
        path = self._backup_destination()
        work = asyncio.create_task(self.owner.call(dict(type="backup", directory=str(path))))
        return await self._await_backup(path, work, service_emergency=service_emergency)

    def _backup_destination(self) -> Path:
        return (
            self.workspace
            / "backups"
            / (self.session + "-" + str(self.clock()) + "-" + secrets.token_hex(4))
        )

    def _schedule_periodic_backup(self) -> None:
        path = self._backup_destination()
        boundary = _BackupBoundary(self._wake.set)
        work = asyncio.create_task(
            self.owner.call(dict(type="backup", directory=str(path)), backup_boundary=boundary)
        )

        def finished(task: asyncio.Task[dict[str, Any]]) -> None:
            if not task.cancelled():
                task.exception()  # The next step or shutdown reports this failure.
            self._wake.set()

        work.add_done_callback(finished)
        self._periodic_backup = path, work, boundary

    async def _collect_periodic_backup(self, *, wait: bool = False) -> None:
        if self._periodic_backup is None:
            return
        path, work, boundary = self._periodic_backup
        if not (wait or boundary.ready or work.done()):
            return
        boundary.confirm.set()
        try:
            await self._await_backup(path, work)
        finally:
            self._periodic_backup = None

    async def _await_backup(
        self, path: Path, work: asyncio.Task[dict[str, Any]], *, service_emergency: bool = False
    ) -> dict[str, Any]:
        try:
            while not work.done():
                await asyncio.wait((work,), timeout=0.01)
                if not work.done():
                    await self._poll_control()
                    if (
                        service_emergency
                        and self.status["emergency"]
                        and self._queued_cancellations()
                        and not self.stop.is_set()
                        and not self._deferred_events
                        and (self.gateway._task is None or self.gateway._task.done())
                    ):
                        service_emergency = False
                        await self._withdraw_during_backup(work)
        finally:
            await asyncio.gather(work, return_exceptions=True)
        result: dict[str, Any] = work.result()
        require(result["backup_verified"] is True, "backup verification failed")
        self._last_backup = self.clock()
        self.backup_path = path
        self.status = await self.owner.call({"type": "status"})
        return result

    async def _withdraw_during_backup(self, backup: asyncio.Task[Any]) -> None:
        async with self.owner._backup_confirmation:
            if backup.done():
                return
            before = self._interrupts
            ready = await self.owner.call(
                dict(
                    type="ready_commands",
                    limit=self.gateway.max_batch,
                    venue_limits=self._venue_limits,
                    cancellations_only=True,
                )
            )
            await self._poll_control()
            if not ready or self.stop.is_set() or self._interrupts != before:
                return
            # This cancellation wave services the pending interrupt. Its
            # settlement read should only be interrupted by a newer halt.
            self.gateway._emergency_requested = False
            wave = asyncio.create_task(self.gateway.dispatch_batch([c["id"] for c in ready]))
            cancelled = None
            while not wave.done():
                try:
                    await asyncio.shield(wave)
                except asyncio.CancelledError as error:
                    # Keep the verification audit out of the account read
                    # until all admitted cancellations finish or go unknown.
                    cancelled = error
            wave.result()
            if cancelled is not None:
                raise cancelled

    async def _resume_private(self, request: dict[str, Any]) -> dict[str, Any]:
        """A private callback can invalidate the proof even after the gateway ACK."""
        cancelled: asyncio.CancelledError | None = None

        async def admit() -> dict[str, Any]:
            # Check inside the task so no callback can run before submission.
            if self.stop.is_set() or any(not sync.proof_current for sync in self._private.values()):
                return self.status
            status: dict[str, Any] = await self.owner.call(request)
            return status

        async def commit(task: asyncio.Task[dict[str, Any]]) -> None:
            nonlocal cancelled
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError as error:
                    # The writer can already have admitted the resume. Finish
                    # its validity check and any resulting hold before leaving.
                    cancelled = error
            self.status = task.result()

        # Shutdown must wait for both writes before its final save and pause.
        async with self._save_lock:
            await commit(asyncio.create_task(admit()))
            changed = [v for v, sync in self._private.items() if not sync.proof_current]
            if changed:
                for venue in changed:
                    # The writer revokes the affected cursor with the hold.
                    self.accounts[venue].acknowledge(None)
                hold = {"type": "account_hold", "changed": changed}
                await commit(asyncio.create_task(self.owner.call(hold)))
        if cancelled is not None:
            raise cancelled
        return self.status

    def _current_listings(self) -> bool:
        if self.minutes is None:
            return True
        hour = self.clock() // HOUR
        return (
            self.status["listing_hour"] == hour * HOUR
            and all(
                v in self.minutes.catalogues
                and self.minutes.catalogues[v].observed_ms // HOUR == hour
                for v in self.accounts
            )
            and not any(t in ("catalogue", "identity") for _, t in self.minutes.failed)
        )

    async def _resume_at_boot(self) -> None:
        if not self._boot_resume_pending or self.status["running"]:
            return
        before = self._interrupts
        await self._poll_control()
        if not self.status.get("restart_armed"):
            self._boot_resume_pending = False
        elif (
            not self.status["running"]
            and before == self._interrupts
            and not self.stop.is_set()
            and not self._deferred_events
            and not self.status["recovery_hold"]
            and not self.status.get("missing_fixture_senders")
            and not self._queued_cancellations()
            and self._current_listings()
            and not any(src.failed for src in self.sources.values())
            and not any(s.failed for s in self.streams.values())
        ):
            await self._resume_private(
                dict(
                    type="resume_after_reboot",
                    run_id=self._run_id,
                    expected_sequence=self.status["sequence"],
                )
            )

    async def control(
        self,
        action: str,
        actor: str,
        reason: str,
        *,
        confirmed: bool = False,
        market: str | None = None,
    ) -> dict[str, Any]:
        if action == "backup":
            require(confirmed is True and bool(actor) and bool(reason), "confirmed backup required")
            await self.owner.call(dict(type="audit", action="backup", actor=actor, reason=reason))
            await self.backup()
            return self.status
        if action == "resume":
            require(self._current_listings(), "current automatic listing snapshot required")
            require(
                not any(src.failed for src in self.sources.values())
                and not any(stream.failed for stream in self.streams.values()),
                "market feed recovery required",
            )
            before = self._interrupts
            await self._save_accounts()
            self.status = await self.gateway.synchronize()
            # The final owner commit can outlast the last account read poll.
            # A halt published there must supersede this resume as well.
            await self._poll_control()
            if before != self._interrupts:
                return self.status
            require(
                confirmed and not self.status["recovery_hold"],
                "explicit reconciled resume required",
            )
        elif action == "shutdown":
            self.stop.set()
            action = "pause"
        request = dict(
            type=action if action in ("pause", "resume") else "control",
            action=action,
            actor=actor,
            reason=reason,
            confirmed=confirmed,
            market=market,
        )
        if action in PRIORITY_CONTROLS:
            # The writer may finish a control after its caller is cancelled.
            # Invalidate older send checks when the control begins.
            self._interrupts += 1
            self._priority_controls += 1
            try:
                request.update(type="supervisor_priority", run_id=self._run_id)
                task = asyncio.create_task(self.owner.call(request))
                cancelled = None
                while not task.done():
                    try:
                        await asyncio.shield(task)
                    except asyncio.CancelledError as error:
                        cancelled = error
                previous, self.status = task.result()
                self._boot_resume_pending = False
                self.gateway.priority_commit(
                    previous,
                    self.status["sequence"],
                    emergency=action == "emergency_halt" and self._queued_cancellations(),
                )
                self._wake.set()
                if cancelled is not None:
                    raise cancelled
                return self.status
            finally:
                self._priority_controls -= 1
        # A resume only applies to the exact reconciliation it approved.
        # A later cursor could silently supersede a concurrent emergency halt.
        request["expected_sequence"] = (
            self.status["sequence"]
            if action == "resume"
            else (await self.owner.call({"type": "cursor"}))["sequence"]
        )
        if action == "resume" and self._private:
            await self._resume_private(request)
        else:
            self.status = await self.owner.call(request)
        if action == "resume" and self.status["running"]:
            self._boot_resume_pending = False
        return self.status

    def _queued_cancellations(self) -> bool:
        return any(
            c["kind"] == "Cancel" and c["status"] == "queued"
            for c in self.status["commands"].values()
        )

    def _durable_withdrawals(self) -> frozenset[str]:
        if not self.status["emergency"] or self.stop.is_set():
            return frozenset()
        return frozenset(
            command["venue"]
            for command in self.status["commands"].values()
            if command["kind"] == "Cancel" and command["status"] == "queued"
        )

    async def catalogue(
        self, feed: dict[str, Any], *, waits: _MarketWaits | None = None
    ) -> set[str]:
        """One complete mocked load_markets result with explicit invented product evidence."""
        venue = feed["venue"]
        account = self.accounts[venue]
        at = integer(feed["observed_ms"])
        require(
            at <= self.clock()
            and feed["complete"] is True
            and len(feed["markets"]) <= self.cfg["max_markets"],
            "incomplete or future catalogue",
        )
        if waits is None:
            await account.pace("market")
        else:
            await waits.pace(account, "market")
        # An older complete snapshot must not retire an omitted market while
        # another refresh of this venue is installing newer observations.
        async with self._catalogue_locks[venue]:
            return await self._apply_catalogue(feed, venue, at)

    async def _apply_catalogue(self, feed: dict[str, Any], venue: str, at: int) -> set[str]:
        account = self.accounts[venue]
        identifiers = feed["verified_spot_ids"]
        require(
            isinstance(identifiers, list)
            and len(identifiers) <= len(feed["markets"])
            and all(isinstance(x, str) and x for x in identifiers)
            and len(set(identifiers)) == len(identifiers),
            "invalid verified product list",
        )
        verified = set(identifiers)
        rows = {}
        observations = {}
        pending = {}
        evidence = feed.get("rule_evidence", {})
        require(
            isinstance(evidence, dict) and len(evidence) <= len(feed["markets"]),
            "invalid rule evidence",
        )
        for raw in feed["markets"]:
            result = market_row(
                venue,
                account.account,
                raw,
                feed["precision_mode"],
                at,
                verified,
                evidence.get(raw.get("id")),
                paper="info" in raw,
                paper_assume_limit_gtc=account.policy.get("paper_assume_limit_gtc") is True,
            )
            if result is None:
                continue
            row, observation = result
            require(row["id"] not in rows, "duplicate market observation")
            observations[observation.symbol] = observation
            rows[row["id"]] = row
            if "window_start_ms" in row and row["raw_id"] not in evidence:
                pending[observation.symbol] = feed["precision_mode"], raw
        require(
            len({r["raw_id"] for r in rows.values()}) == len(rows)
            and evidence.keys() <= {r["raw_id"] for r in rows.values()},
            "duplicate or misbound market ID",
        )
        old = await self.owner.call({"type": "status"})
        require(
            all(
                m.get("rules_lost_ms", m["rules_ms"]) <= at
                for m in old["markets"]
                if m["market"].startswith(venue + ":")
            ),
            "regressing catalogue",
        )
        if self.stream_proxies is not None and pending:
            source = PublicMarketStream(
                venue,
                {sym: observations[sym] for sym in pending},
                clock=self.clock,
                proxies=self.stream_proxies,
            )
            try:
                await listings.resolve_windows(
                    listings.Catalogue(venue, at, observations, rows, {}, {}, pending), source
                )
            finally:
                await source.close()
        accepted = set()
        for row in rows.values():
            result = await self.owner.call(dict(type="market", market=row))
            if result["accepted"] and row["eligible"] and row["product_verified"]:
                accepted.add(row["id"])
        for m in old["markets"]:
            key = m["market"]
            if key.startswith(venue + ":") and key not in rows and not m["retired"]:
                await self.control(
                    "retire",
                    "catalogue",
                    "absent from complete snapshot",
                    confirmed=True,
                    market=key,
                )
        self.sources[venue].observations = observations
        if self.stream_proxies is not None:
            previous = self.streams.pop(venue, None)
            if previous:
                await previous.close()
            current = await self.owner.call({"type": "status"})
            self._subscribe(venue, observations, current["markets"])
        return accepted

    async def history(self, local: list[dict[str, Any]], pages: list[dict[str, Any]]) -> None:
        """Verified local jobs first. Every supplied unified page is admitted in order."""
        require(
            len(local) <= self.cfg["max_markets"] and len(pages) <= self.cfg["max_markets"] * 8,
            "history input bound",
        )
        if self.mr:
            require(
                not local and all(p.get("type") == "mr_minutes" for p in pages),
                "MR requires final minute observations",
            )
        for offset in range(0, len(local), 64):
            batch = local[offset : offset + 64]
            require(all(integer(j["observed_ms"]) <= self.clock() for j in batch), "future history")
            await self.owner.import_histories(batch)
        queues: dict[str, list[dict[str, Any]]] = {}
        for page in pages:
            venue = page["market"].split(":")[0]
            queues.setdefault(venue, []).append(page)

        async def backfill(v: str) -> None:
            for page in queues[v]:
                if not self.accounts[v].connected:
                    self.accounts[v].calls["feed_unavailable"] += 1
                    continue
                require(
                    integer(page["observed_ms"]) <= self.clock() and len(page["rows"]) <= 1000,
                    "invalid history page",
                )
                await self.accounts[v].pace("history")
                await self.owner.call({**page, "type": "mr_minutes" if self.mr else "ohlcv"})

        # No sampling by venue or symbol. Keep one outstanding page per venue.
        async with asyncio.TaskGroup() as group:
            for v in queues:
                group.create_task(backfill(v))

    async def _poll_markets(self, venues: list[str]) -> None:
        waits = _MarketWaits()
        polls = asyncio.gather(
            *(self._poll_market(v, waits) for v in venues), return_exceptions=True
        )

        async def drain() -> None:
            # Finish accepted pages and staged books before reading the control
            # cursor. A market commit between cursor and halt would invalidate it.
            waits.stop()
            await asyncio.wait((polls,))

        try:
            while not polls.done():
                await asyncio.wait((polls,), timeout=0.01)
                if self.stop.is_set():
                    await drain()
                elif not polls.done():
                    async with self._poll_lock:
                        await self._poll(urgent=True, controls_only=True, before_control=drain)
        finally:
            # A caller cancellation or a malformed input must not orphan a lane.
            waits.stop()
            while not polls.done():
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.shield(polls)
        for outcome in polls.result():
            if isinstance(outcome, BaseException):
                raise outcome
        await self._poll_control()

    async def _poll_market(self, v: str, waits: _MarketWaits) -> None:
        """Each venue gets a bounded fair turn. No network or assumed timestamps."""
        source = self.sources[v]
        a = self.accounts[v]
        books: list[dict[str, Any]] = []
        if not a.connected or self.clock() < source.retry_at:
            return
        try:
            if source.catalogue is not None:
                await self.catalogue(await source.load_markets(), waits=waits)
                source.catalogue = None
            budget = max(1, min(64, a.rate // 10))
            for _ in range(min(budget, len(source.pending))):
                kind, symbol = source.pending[0]
                obs = source.observations.get(symbol)
                target = source.books if kind == "book" else source.bars
                if obs is None:
                    a.calls["feed_unknown_symbol"] += 1
                elif kind == "book":
                    key = source.stamps.get(symbol, 0)
                    raw = await source.fetch_order_book(symbol)
                    at = integer(raw["timestamp"])
                    if at > key:
                        await waits.pace(a, "book")
                        if (sdk := a.sdk()) is not None:
                            await sdk.public_read("book", symbol, obs.raw_id)
                        event = book_event(obs, raw, self.clock(), self.cfg["book_age_ms"])
                        books.append(event)
                        source.stamps[symbol] = at
                    elif at < key:
                        raise ValueError("regressing market feed")
                else:
                    now = self.clock()
                    rows = await source.fetch_ohlcv(symbol, 0, now)
                    if rows:
                        await waits.pace(a, "history")
                        if (sdk := a.sdk()) is not None:
                            await sdk.public_read("history", symbol, obs.raw_id, rows[0][0])
                        await self.owner.call(
                            dict(type="ohlcv", market=v + ":" + symbol, rows=rows, observed_ms=now)
                        )
                        del source.bars[symbol][: len(rows)]
                    if source.bars[symbol]:
                        source.pending.rotate(-1)
                        continue
                source.pending.popleft()
                del target[symbol]
            source.failed = False
        except _MarketInterrupted:
            pass  # Keep the unstarted request queued and flush earlier books.
        except (
            ReadError,
            LiveError,
            ValueError,
            KeyError,
            TypeError,
            ConnectionError,
            TimeoutError,
        ):
            source.failed = True
            source.retry_at = self.clock() + 1000
            a.calls["feed_unavailable"] += 1
        if books:
            await self._match_books(books)

    async def _match_books(
        self, events: list[dict[str, Any]], *, during_read: bool = False
    ) -> None:
        request: dict[str, Any] = {"type": "books", "events": events}
        if during_read:
            request["response"] = "cursor"
        receipt = await self.owner.call(request)
        if during_read:
            self.gateway.book_commit(receipt["previous_sequence"], receipt["sequence"])
        if "dropped" in receipt:
            dropped = set(receipt["dropped"])
            events = [e for i, e in enumerate(events) if i not in dropped]
        match_books(self.accounts, events)

    async def feed(self, events: list[dict[str, Any]]) -> None:
        require(len(events) <= 100000, "feed event bound")
        if self.minutes:
            require(
                all(
                    e["type"] in ("match", "throttle", "cancel_final", "disconnect", "reconnect")
                    for e in events
                ),
                "cannot mix automatic and supplied market data",
            )
        if len(events) > 1 and all(event["type"] == "book" for event in events):
            groups: dict[str, list[dict[str, Any]]] = {}
            for event in events:
                require(integer(event["observed_ms"]) <= self.clock(), "future order book")
                groups.setdefault(event["market"].split(":")[0], []).append(event)

            async def refresh(venue: str, rows: list[dict[str, Any]]) -> None:
                account = self.accounts[venue]
                if not account.connected:
                    account.calls["feed_unavailable"] += len(rows)
                    return
                for start in range(0, len(rows), 64):
                    batch = rows[start : start + 64]
                    for _ in batch:
                        await account.pace("book")
                    await self._match_books(batch)

            async with asyncio.TaskGroup() as group:
                for venue, rows in groups.items():
                    group.create_task(refresh(venue, rows))
            return
        for event in events:
            kind = event["type"]
            if kind in ("catalogue", "market", "book"):
                venue = (
                    event["venue"]
                    if kind == "catalogue"
                    else (
                        event["market"]["venue"]
                        if kind == "market"
                        else event["market"].split(":")[0]
                    )
                )
                if not self.accounts[venue].connected:
                    self.accounts[venue].calls["feed_unavailable"] += 1
                    continue
            if kind == "ccxt":
                require(
                    not self.mr or not event.get("ohlcv"), "MR requires final minute observations"
                )
                self.sources[event["venue"]].update(event, self.clock())
            elif kind == "catalogue":
                await self.catalogue(event)
            elif kind == "history":
                await self.history(event.get("local", []), event.get("pages", []))
            elif kind == "market":
                row = event["market"]
                require(integer(row["observed_ms"]) <= self.clock(), "future market rules")
                await self.accounts[row["venue"]].pace("market")
                await self.owner.call(event)
            elif kind == "mr_listings":
                require(
                    self.mr and integer(event["as_of_ms"]) <= self.clock(),
                    "invalid or future MR listings",
                )
                await self.owner.call(event)
            elif kind in ("ohlcv", "mr_minutes"):
                require(self.mr == (kind == "mr_minutes"), "history does not match profile")
                await self.history([], [event])
            elif kind == "book":
                require(integer(event["observed_ms"]) <= self.clock(), "future order book")
                await self.accounts[event["market"].split(":")[0]].pace("book")
                if (await self.owner.call(event))["accepted"]:
                    self.accounts[event["market"].split(":")[0]].book(event)
            elif kind == "throttle":
                self.accounts[event["venue"]].throttle(event["retry_after_ms"])
            elif kind == "cancel_final":
                self.accounts[event["venue"]].finish_cancel(event["client_id"])
            elif kind == "match":
                self.accounts[event["venue"]].match(event["client_id"], **event["execution"])
            elif kind in ("disconnect", "reconnect"):
                a = self.accounts[event["venue"]]
                if kind == "disconnect":
                    a.disconnect()
                    self.status = await self.owner.call({"type": "account_hold"})
                else:
                    a.reconnect()
            else:
                raise ValueError("unknown paper feed event")

    def _pending_quote(self, venue: str, symbol: str) -> bool:
        subscription = self.streams.get(venue)
        source = (
            self.minutes.active_streams.get(venue)
            if self.minutes
            else subscription.source
            if subscription
            else None
        )
        # A price-limit push can change while the public book is quiet.
        # Recheck against the latest band before using a queued placement.
        if (
            source
            and symbol in getattr(source, "reference_kinds", {})
            and source.reference_changed(
                symbol, self.accounts[venue].books.get(symbol, {}).get("reference")
            )
        ):
            return True
        if self.minutes:
            key = venue + ":" + symbol
            return (
                not self.minutes.current(key)
                or self.minutes.book_dependency_pending(key)
                or key in self.minutes.books
                or (key, "book") in self.minutes.failed
                or (key, "identity") in self.minutes.failed
                or (key, "history_conflict") in self.minutes.failed
            )
        if self.stream_proxies is None:
            return False
        return (
            subscription is None
            or symbol not in subscription.source.markets
            or subscription.pending_change(symbol, self.accounts[venue].books.get(symbol))
            or bool(subscription.bars or subscription.failed)
        )

    async def _drain_minute_books(
        self, *, during_read: bool = False, limit: int | None = None
    ) -> None:
        minutes = self.minutes
        assert minutes is not None
        if during_read:
            # The feed keeps each market's rules ahead of its quotes. Only
            # composed accounts fence trading model changes during a read.
            venues = {v for v, a in self.accounts.items() if a.connected and a.composed}
            books = minutes.take_books(limit=64, venues=venues) if venues else {}
        else:
            books = minutes.take_books(limit=limit)
        max_age = self.cfg["book_age_ms"]
        now = self.clock()
        batch: list[dict[str, Any]] = []
        for key, book in books.items():
            if not (
                0 <= now - book["observed_ms"] <= max_age
                and self.accounts[key.partition(":")[0]].connected
                and minutes.current(key)
                and not minutes.book_dependency_pending(key)
            ):
                continue
            batch.append(book)
            if len(batch) == 64:
                await self._match_books(batch, during_read=during_read)
                batch = []
                # A durable receipt can outlast another staged quote.
                now = self.clock()
        if batch:
            await self._match_books(batch, during_read=during_read)

    async def _drain_streams(self) -> None:
        if self.minutes:
            if self.minutes.books and not self.minutes.events.empty():
                # Give ready quotes a bounded turn during backfill. The
                # feed retains books with uncommitted market dependencies.
                await self._drain_minute_books(limit=64)
            await self.minutes.drain(self.owner.call)
            await self._drain_minute_books()
            return
        active = [(v, stream) for v, stream in self.streams.items() if self.accounts[v].connected]
        pending: list[dict[str, Any]] = []

        async def flush() -> None:
            now = self.clock()
            max_age = self.cfg["book_age_ms"]
            fresh = [book for book in pending if 0 <= now - book["observed_ms"] <= max_age]
            if fresh:
                await self._match_books(fresh)
            pending.clear()

        # Keep each venue's existing chunks intact so the paper matcher can
        # reuse its per-venue order groups. Small chunks can share a commit.
        for _, stream in active:
            updates = list(stream.take_books().values())
            for offset in range(0, len(updates), 64):
                part = updates[offset : offset + 64]
                if len(pending) + len(part) > 64:
                    await flush()
                pending.extend(part)
        if pending:
            await flush()
        if self.stop.is_set() or (
            self.status.get("withdraw_buys") and self._queued_cancellations()
        ):
            return
        before = self._interrupts
        for venue, stream in active:
            now = self.clock()
            # Bound each venue's background turn. The producer cannot start
            # another page for a symbol until the owner confirms its cursor.
            for sym, page in tuple(islice(stream.bars.items(), _HISTORY_PAGES_PER_VENUE)):
                result = await self.owner.call(
                    dict(type="ohlcv", market=venue + ":" + sym, rows=page, observed_ms=now)
                )
                stream.accept_bars(sym, result.get("history_since_ms", result["last_bar"]))
                await self._poll_control()
                if self.stop.is_set() or self._interrupts != before:
                    return
            if stream.failed and self.status["running"]:
                await self.control("pause", "market stream", "missing or invalid market evidence")
        if any(stream.bars for _, stream in active):
            self._wake.set()

    async def _sync_before_tick(self) -> None:
        # A tick immediately provides current status. Avoid building every market
        # row twice, without ever exposing a receipt as supervisor status.
        result = await self.gateway._sync_idle(
            service_emergency=True,
            receipt=not (self.stop.is_set() or self._deferred_events or self._boot_resume_pending),
            pending_withdrawals=self._durable_withdrawals(),
        )
        if "commands" in result:
            # Holds and emergencies always include the full withdrawal state.
            self.status = result
        elif self.stop.is_set() or self._deferred_events:
            # A control arrived during the read. Tick may be skipped or delayed.
            self.status = await self.owner.call({"type": "status"})
        # Check after the indivisible writer operation, before the next tick.
        # A control replaces any earlier status with its own committed result.
        await self._poll_control()

    async def step(self) -> dict[str, Any]:
        async with self._step_lock:
            return await self._step()

    async def _step(self) -> dict[str, Any]:
        require(bool(self._saved), "start supervised owner before ticking")
        await self._collect_periodic_backup()
        if self._deferred_events:
            pending, self._deferred_events = self._deferred_events, []
            await self.feed(pending)
        await self._poll()
        polls = [v for v, src in self.sources.items() if src.catalogue is not None or src.pending]
        # A withdrawal already committed at entry has no new input to wake
        # a throttled poll. Leave its fixture pages queued until dispatch.
        if polls and not (self.status.get("withdraw_buys") and self._queued_cancellations()):
            await self._poll_markets(polls)
            if any(src.failed for src in self.sources.values()) and self.status["running"]:
                await self.control("pause", "market feed", "invalid or unavailable data")
        if self.streams or self.minutes:
            await self._drain_streams()
        now = self.clock()
        for account in self.accounts.values():
            account.advance(now)
        await self._save_accounts()
        last = self.status["account_checked_ms"]
        if (
            last is None
            or now - last >= self.limits["account_age_ms"] // 2
            or any(a.pending_account for a in self.accounts.values())
        ):
            await self._sync_before_tick()
        if self._deferred_events:
            pending, self._deferred_events = self._deferred_events, []
            await self.feed(pending)
            await self._save_accounts()
            if any(a.pending_account for a in self.accounts.values()):
                await self._sync_before_tick()
        await self._resume_at_boot()
        books_before_account = False

        async def admit_wave_books() -> None:
            nonlocal books_before_account
            if self.minutes is None or not self.minutes.books:
                return
            # Transport outcomes have joined. Drain a bounded burst of ready
            # books before handling account pages, polling controls between batches.
            for _ in range(4):
                pending = len(self.minutes.books)
                if not pending:
                    break
                await self._poll_control()
                if self._revoked or self.stop.is_set() or not self.status["running"]:
                    break
                books_before_account = True
                await self._drain_minute_books(limit=64)
                if len(self.minutes.books) >= pending:
                    break

        # Bound follow-up work while permitting same-cycle TP cancellation,
        # final-fill reconciliation and replacement. Never retry an attempt.
        response = {"response": "monitor"} if self._monitor_only else {}
        for wave in range(4):
            if self.stop.is_set():
                break
            tick = {"type": "tick", "now_ms": self.clock(), **response}
            self.status = await self.owner.call(tick)
            if not self.status["commands"]:
                # A quiet tick can become a withdrawal wave during the write.
                await self._poll_control()
                if self.stop.is_set() or not self.status["commands"]:
                    break
            before = self._interrupts
            ready = await self.owner.call(
                {
                    "type": "ready_commands",
                    "limit": self.gateway.max_batch,
                    "venue_limits": self._venue_limits,
                    "placement_limits": self._placement_limits,
                    "expand_buy_tail": self.minutes is not None,
                    "cancellations_only": any(
                        src.books or src.catalogue is not None for src in self.sources.values()
                    ),
                }
            )
            await self._poll_control()
            if self._interrupts != before:
                # Discard the stale selection. Only the owner may decide
                # which commands remain eligible after the control.
                continue
            if not ready:
                break
            self._revoked = False
            books_before_account = False
            await self.gateway.dispatch_batch(
                [c["id"] for c in ready],
                before_account_read=admit_wave_books if self.minutes else None,
            )
            # Catch packets that arrived while settling the final transport
            # calls, including batches consisting entirely of cancellations.
            if not self._deferred_events:
                await self._poll(urgent=True)
            if (
                books_before_account
                or self._refresh_pending
                or (self.minutes and self.minutes.books)
                or any(t.books or t.bars or t.failed for t in self.streams.values())
            ):
                self._refresh_pending = False
                await self._drain_streams()
                await self._poll()
                await self._save_accounts()
                if any(a.pending_account for a in self.accounts.values()):
                    self.status = await self.gateway.synchronize(service_emergency=True)
                else:
                    self.status = await self.owner.call({"type": "status", **response})
                break
            if self._deferred_events:
                await self.feed(self._deferred_events)
                self._deferred_events = []
                await self._save_accounts()
                self.status = await self.gateway.synchronize(service_emergency=True)
            elif wave == 3 or self.stop.is_set():
                self.status = await self.owner.call({"type": "status", **response})
        if (
            not self.stop.is_set()
            and self._periodic_backup is None
            and (
                self._last_backup is None
                or self.clock() - self._last_backup >= self.limits["backup_interval_ms"]
            )
        ):
            self._schedule_periodic_backup()
        if self.minutes:
            self.minutes.watch(self.status)
        if self._boot_resume_pending:
            # A startup receipt can be invalidated before the first decision
            # finishes. Only a healthy ordinary step completes the handoff.
            checked = self.status["account_checked_ms"]
            if not self.status.get("restart_armed") or (
                self.status["running"]
                and not self.status["recovery_hold"]
                and not self.stop.is_set()
                and not self._deferred_events
                and not self._refresh_pending
                and checked is not None
                and 0 <= self.clock() - checked <= self.limits["account_age_ms"]
                and not any(c["kind"] == "Cancel" for c in self.status["commands"].values())
                and not any(a.dirty.is_set() for a in self.accounts.values())
                and all(sync.proof_current for sync in self._private.values())
            ):
                self._boot_resume_pending = False
        self.monitor()
        return self.status

    def monitor(self) -> None:
        status = self.status
        now = self.clock()
        alerts: Counter[str] = Counter()
        private = {venue: sync.status() for venue, sync in self._private.items()}
        for stream in private.values():
            if stream["degraded"]:
                alerts["private_stream_degraded"] += 1
            if stream["pending"]:
                alerts["private_reconciliation_pending"] += 1
        if self.minutes:
            alerts.update(f"public_{kind}_unavailable" for _, kind in self.minutes.failed)
            if status["listing_hour"] != now // HOUR * HOUR:
                alerts["public_listings_pending"] = 1
        if self.streams:
            alerts["public_stream_unavailable"] = sum(len(t.failed) for t in self.streams.values())
        if any(src.failed for src in self.sources.values()):
            alerts["market_feed_error"] = sum(src.failed for src in self.sources.values())
        if status["recovery_hold"]:
            alerts["account_hold"] += 1
        if missing := status.get("missing_fixture_senders"):
            alerts["fixture_sender_unavailable"] = len(missing)
        if status["emergency"]:
            alerts["emergency_halt"] += 1
        if not status["running"] and status["commands"]:
            alerts["paused_with_commands"] += 1
        monitored = []
        hour = now // HOUR * HOUR
        for m in status["markets"]:
            if "paper_order_assumption" in m:
                alerts["xt_limit_gtc_assumed"] += 1
            if (
                m["selected"]
                or m["retired"]
                or m["reconcile_reason"]
                or m["owned"] != "0"
                or m["reserved_quote"] != "0"
            ):
                monitored.append(m)
            if m["reconcile_reason"]:
                alerts["accounting_hold"] += 1
            if m["valuation_wait"]:
                alerts[m["valuation_wait"]] += 1
            if not m["eligible"]:
                alerts["unverified_product_or_rules"] += 1
            if m["retired"]:
                alerts["retired"] += 1
            if now - m["rules_ms"] > self.cfg["rules_age_ms"] or (
                "rules_change_ms" in m and now >= m["rules_change_ms"]
            ):
                alerts["stale_rules"] += 1
            if (m.get("minute_end", m["last_bar"]) or 0) < hour:
                alerts["history_lag"] += 1
            if m["waiting"] == "listings":
                alerts["listing_lag"] += 1
            if (m["selected"] or m["owned"] != "0") and (
                m["book_ms"] is None or now - m["book_ms"] > self.cfg["book_age_ms"]
            ):
                alerts["stale_book"] += 1
            if m["waiting"] == engine.ORDER_HISTORY_FULL:
                alerts["order_history_full"] += 1
            if m["waiting"] in (
                "exit_depth_or_price_limit",
                "owned_dust",
                "exit_deadline",
                "exit_replacement_bound",
            ):
                alerts[m["waiting"]] += 1
        for c in status["commands"].values():
            if c["status"] == "attempted":
                alerts["unresolved_attempt"] += 1
        workspace = self._workspace_lease()
        filesystem = os.fstatvfs(workspace.fd)
        remaining = filesystem.f_bavail * filesystem.f_frsize
        if remaining < 64 * 1024 * 1024:
            alerts["low_disk"] += 1
        self.alerts = dict(alerts)
        self._monitor_snapshot.publish(
            self.workspace,
            dict(
                session=self.session,
                input_sequence=self.last_input,
                pending_market_requests={v: len(src.pending) for v, src in self.sources.items()},
                heartbeat_ms=now,
                **({"minute_feed": dict(self.minutes.counters)} if self.minutes else {}),
                public_http_failure={
                    src.venue: src.last_http_failure
                    for src in (
                        self.minutes.active_streams.values()
                        if self.minutes
                        else (sub.source for sub in self.streams.values())
                    )
                    if getattr(src, "last_http_failure", None)
                },
                stopping=self.stop.is_set(),
                alerts=self.alerts,
                **({"private_streams": private} if private else {}),
                free_bytes=remaining,
                backup_ms=self._last_backup,
                backup=str(self.backup_path),
                calls={v: dict(a.calls) for v, a in self.accounts.items()},
                status={**status, "markets": monitored},
            ),
            workspace=workspace,
        )

    async def _poll_control(self) -> None:
        async with self._poll_lock:
            await self._poll(urgent=True, controls_only=True)
            if (
                self.gateway._read_sequence is not None
                and self.status["running"]
                and not self._revoked
                and not self.stop.is_set()
                and (self.streams or (self.minutes and self.minutes.books))
            ):
                await self._books_during_account_read()

    async def _books_during_account_read(self) -> None:
        # One bounded turn keeps public data moving while a peer awaits REST.
        if self.minutes:
            await self._drain_minute_books(during_read=True)
            return
        streams = tuple(self.streams.items())
        for offset in range(len(streams)):
            turn = (self._read_book_turn + offset) % len(streams)
            venue, stream = streams[turn]
            account = self.accounts[venue]
            if not account.connected or not account.composed or not stream.books:
                continue
            self._read_book_turn = turn + 1
            now = self.clock()
            events = [
                book
                for book in stream.take_books(64).values()
                if 0 <= now - book["observed_ms"] <= self.cfg["book_age_ms"]
            ]
            if events:
                await self._match_books(events, during_read=True)
            break

    async def _poll_priority(self) -> None:
        # Check once per short time slice across all venue queues. Only the
        # writer can revoke admission. In-flight calls are always reconciled.
        async with self._poll_lock:
            now = asyncio.get_running_loop().time()
            if not self._revoked and not self._refresh_pending and now >= self._check_at:
                self._check_at = now + 0.005
                await self._poll(urgent=True)

    async def _allow_placement(self) -> bool:
        await self._poll_priority()
        if self._refresh_pending or any(not sync.proof_current for sync in self._private.values()):
            raise MarketRefresh
        return self._placement_epoch() is not None

    def _placement_epoch(self) -> int | None:
        if self._revoked or self._priority_controls or self.stop.is_set():
            return None
        return self._interrupts

    async def _poll(
        self,
        *,
        urgent: bool = False,
        controls_only: bool = False,
        before_control: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        workspace = self._workspace_lease()
        try:
            workspace.check()
            info = os.stat("input.bin", dir_fd=workspace.fd, follow_symlinks=False)
            stamp = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            if stamp == self.input_stamp or (controls_only and stamp == self._normal_stamp):
                return
            packet = read_snapshot(self.workspace, "input.bin", workspace=workspace)
        except FileNotFoundError:
            return
        if packet["session"] != self.session or packet["sequence"] <= self.last_input:
            self.input_stamp = stamp
            return
        require(packet["sequence"] == self.last_input + 1, "missing paper input packet")
        action = packet.get("control", {}).get("action")
        priority = action == "shutdown" or action in PRIORITY_CONTROLS
        if urgent and not priority:
            # Do not re-enter a venue pacer. Stop uninvoked placements and
            # consume this packet immediately after the retained batch settles.
            if controls_only:
                self._normal_stamp = stamp
            else:
                self._refresh_pending = bool(packet.get("events"))
            return
        if before_control:
            await before_control()
        self.input_stamp = stamp
        self.last_input += 1
        if priority:
            self._revoked = True
            await self.control(**packet["control"])
            if urgent:
                # Never re-enter the venue pacing lock for a mixed packet.
                self._deferred_events.extend(packet.get("events", []))
                return
        await self.feed(packet.get("events", []))
        if "control" in packet and not priority:
            await self.control(**packet["control"])

    async def run(self, interval_ms: int, cycles: int = 0) -> dict[str, Any]:
        require(1 <= interval_ms <= 60000 and 0 <= cycles <= 10000000, "invalid paper loop bounds")
        await self.start()
        count = 0
        stopped = asyncio.create_task(self.stop.wait())
        stopped.add_done_callback(lambda _: self._wake.set())
        try:
            with _input_notifications(self.workspace, self._wake):
                self._monitor_only = True
                while not self.stop.is_set():
                    # Clear before draining. A producer that runs while the
                    # writer is busy must wake the *next* step too.
                    self._wake.clear()
                    await self.step()
                    count += 1
                    if (cycles and count >= cycles) or self.stop.is_set():
                        break
                    if self.minutes and not self.minutes.events.empty():
                        await asyncio.sleep(0)
                        continue
                    wait_ms = interval_ms
                    if self._private:
                        wait_ms = min(
                            interval_ms, *(s.refresh_ms() for s in self._private.values())
                        )
                    with contextlib.suppress(TimeoutError):
                        async with asyncio.timeout(wait_ms / 1000):
                            await self._wake.wait()
        finally:
            self._monitor_only = False
            stopped.cancel()
            await asyncio.gather(stopped, return_exceptions=True)
        self.status = await self.owner.call({"type": "status"})
        return dict(cycles=count, session=self.session, alerts=self.alerts, live_enabled=False)

    async def _finish(self) -> None:
        self.stop.set()
        async with self._step_lock:
            await self._close_owned()

    async def _close_owned(self) -> None:
        try:
            if self.minutes:
                await self.minutes.close()
            await self.gateway.close()
            await self._collect_periodic_backup(wait=True)
            if self._saved:
                await self._save_accounts()
                if self._resume_after_reboot:
                    self.status = await self.owner.call(
                        dict(type="supervisor_park", run_id=self._run_id)
                    )
                else:
                    await self.control("pause", "supervisor", "graceful shutdown")
                await self.backup()
                self.monitor()
        finally:
            try:
                # Keep the owner locked until every independent session
                # finishes closing, including when a peer close fails.
                outcomes = await asyncio.gather(
                    *(stream.close() for stream in self.streams.values()),
                    *(a.close() for a in self.accounts.values()),
                    return_exceptions=True,
                )
                for outcome in outcomes:
                    if isinstance(outcome, asyncio.CancelledError):
                        raise outcome
                for outcome in outcomes:
                    if isinstance(outcome, BaseException):
                        raise outcome
            finally:
                await self.owner.close()

    async def close(self) -> None:
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._finish())
        await asyncio.shield(self._close_task)


type AccountAttachment = Callable[[PaperSupervisor], Awaitable[None]]


async def supervise(
    owner: Owner,
    workspace: Path,
    interval_ms: int,
    cycles: int,
    *,
    stream_proxies: tuple[str, ...] | None = None,
    minute_root: Path = DEFAULT_ROOT,
    minute_sources: Path | None = None,
    paper_products: dict[str, list[str]] | None = None,
    resume_after_reboot: bool = False,
    attach_accounts: AccountAttachment | None = None,
) -> dict[str, Any]:
    service = PaperSupervisor(
        owner,
        workspace,
        stream_proxies=stream_proxies,
        minute_root=minute_root,
        minute_sources=minute_sources,
        paper_products=paper_products,
        resume_after_reboot=resume_after_reboot,
    )
    loop = asyncio.get_running_loop()
    signals = (signal.SIGINT, signal.SIGTERM)
    try:
        for sig in signals:
            loop.add_signal_handler(sig, service.stop.set)
        # Trusted embedding supplies explicitly invented sessions before the
        # supervisor locks its workspace and starts private reconciliation.
        if attach_accounts is not None:
            await attach_accounts(service)
        return await service.run(interval_ms, cycles)
    finally:
        try:
            await service.close()
        finally:
            for sig in signals:
                loop.remove_signal_handler(sig)
