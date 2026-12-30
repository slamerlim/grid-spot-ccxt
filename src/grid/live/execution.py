"""Bounded asynchronous dispatch to explicit invented accounts only.

The Python owner commits one complete attempt batch before any transport call.
The legacy fake supports zero-fill acknowledgements. Supervised accounts are
reconciled in execution order with full recovery after gaps. No private CCXT sender is enabled.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from grid.exchange.models import ReadError, token
from grid.live.config import number
from grid.live.owner import Owner
from grid.live.paper import MarketRefresh, PaperAccount, RecoveryPending, wire_id
from grid.live.runtime import MAX_ORDER_BATCH, MAX_PAPER_BATCH, MAX_SEND_SLOTS
from grid.live.store import identity
from grid.native.connection import SyntheticAccount

_MAX_VENUE_SLOTS = 64


class BatchError(ValueError):
    """Invalid admission or an incomplete batch that requires recovery."""


def _bound(value: int, name: str, maximum: int) -> int:
    if type(value) is not int or not 1 <= value <= maximum:
        raise BatchError(f"invalid {name} bound")
    return value


@dataclass(frozen=True)
class _Result:
    observation: dict[str, Any] | None
    error: str | None
    never_called: bool = False


class OfflineBatchGateway:
    def __init__(
        self,
        owner: Owner,
        accounts: Mapping[str, SyntheticAccount | PaperAccount],
        *,
        concurrency: int = MAX_SEND_SLOTS,
        per_venue: int = _MAX_VENUE_SLOTS,
        max_batch: int = MAX_ORDER_BATCH,
        timeout_seconds: float = 15,
        clock: Callable[[], int] = lambda: time.time_ns() // 1_000_000,
        save_venue_state: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        if not isinstance(owner, Owner):
            raise BatchError("Python owner required")
        self.owner = owner
        self.max_batch = _bound(
            max_batch,
            "batch",
            MAX_PAPER_BATCH if "supervision" in owner.configuration else MAX_ORDER_BATCH,
        )
        self.concurrency = _bound(concurrency, "concurrency", MAX_SEND_SLOTS)
        self.per_venue = _bound(per_venue, "venue concurrency", _MAX_VENUE_SLOTS)
        if (
            type(timeout_seconds) not in (int, float)
            or not math.isfinite(timeout_seconds)
            or not 0 < timeout_seconds <= 60
        ):
            raise BatchError("invalid transport timeout")
        self.timeout_seconds = timeout_seconds
        self.clock = clock
        self.save_venue_state = save_venue_state
        self.poll_control: Callable[[], Awaitable[None]] | None = None
        self._read_sequence: int | None = None
        self._read_book_commits = 0
        self._reconciled_accounts: dict[PaperAccount, tuple[int, int]] = {}
        self._emergency_requested = False
        self.paper = "supervision" in owner.configuration
        self.accounts = dict(accounts)
        venues = {venue["id"] for venue in owner.configuration["venues"]}
        if set(self.accounts) != venues or any(
            type(account) is not (PaperAccount if self.paper else SyntheticAccount)
            for account in self.accounts.values()
        ):
            raise BatchError("one explicit offline account per configured venue required")
        if len({id(account) for account in self.accounts.values()}) != len(self.accounts):
            raise BatchError("venue accounts must be distinct")
        if self.paper:
            for venue in owner.configuration["venues"]:
                account = self.accounts[venue["id"]]
                assert isinstance(account, PaperAccount)
                account.clock = clock
                if account.venue != venue["id"] or account.policy != venue:
                    raise BatchError("paper account policy mismatch")
                # A reused adapter may remember a cursor accepted by a prior
                # writer. Always establish this gateway's baseline exhaustively.
                account.acknowledge(None)
        self._task: asyncio.Task[Any] | None = None
        self._closed = False
        self._failed = False

    async def synchronize(
        self, *, service_emergency: bool = False, pending_withdrawals: frozenset[str] = frozenset()
    ) -> dict[str, Any]:
        return await self._sync_idle(
            service_emergency=service_emergency,
            receipt=False,
            pending_withdrawals=pending_withdrawals,
        )

    async def _sync_idle(
        self,
        *,
        service_emergency: bool,
        receipt: bool,
        pending_withdrawals: frozenset[str] = frozenset(),
    ) -> dict[str, Any]:
        if not self.paper or self._closed or (self._task is not None and not self._task.done()):
            raise BatchError("supervised idle gateway required")
        # Only one in-flight read can own the staged venue cursors. A
        # canceled caller must not allow another read or a dispatch to race it.
        work = asyncio.create_task(
            self._synchronize(
                service_emergency=service_emergency,
                receipt=receipt,
                pending_withdrawals=pending_withdrawals,
            )
        )
        self._task = work

        def finished(task: asyncio.Task[dict[str, Any]]) -> None:
            if self._task is task:
                self._task = None
            if not task.cancelled():
                task.exception()

        work.add_done_callback(finished)
        return await asyncio.shield(work)

    def priority_commit(self, previous: int, current: int, *, emergency: bool = False) -> None:
        # A priority stop only revokes authority. Any other writer activity
        # during the read must still invalidate the sequence proof.
        if previous == self._read_sequence and current == previous + 1:
            self._read_sequence = current
        if emergency:
            self._emergency_requested = True

    def book_commit(self, previous: int, current: int) -> None:
        # A contiguous book-only frame changes no order or financial facts.
        if previous == self._read_sequence and current == previous + 1:
            self._read_sequence = current
            self._read_book_commits += 1

    async def _synchronize(
        self,
        *,
        service_emergency: bool = False,
        receipt: bool = False,
        pending_withdrawals: frozenset[str] = frozenset(),
        settle_venues: frozenset[str] | None = None,
    ) -> dict[str, Any]:
        accounts = [
            account
            for account in self.accounts.values()
            if isinstance(account, PaperAccount)
            and (settle_venues is None or account.venue in settle_venues)
        ]
        model_revisions = {a.venue: a.financial_revision for a in accounts if a.composed}
        requested = [a.venue for a in accounts if a._mock_source]
        query: dict[str, Any] = {"type": "cursor"}
        if requested:
            query = {"type": "bind_fixtures", "venues": requested}
            if any(a.private_sync is not None for a in accounts):
                query["lookup_orders"] = True
                if {"bitfinex", "htx", "kucoin"}.intersection(requested):
                    query["lookup_ms"] = self.clock()
        cursor = await self.owner.call(query)
        fixtures = cursor.get("fixture_venues", ())
        for account in accounts:
            if account.venue in fixtures:
                account._mock_source = True
        at = self.clock()
        slots = asyncio.Semaphore(self.concurrency)
        # Returning a partial roster causes a hold. Never create one just
        # for scheduling while the writer has granted running authority.
        scoped_ready = asyncio.Event() if cursor.get("running") is False else None
        delivered: dict[str, str] = {}
        loop = asyncio.get_running_loop()
        started = loop.time()
        deadline = started + self.timeout_seconds
        age = self.owner.configuration["supervision"]["account_age_ms"] / 1000
        private_deadline = max(deadline, started + min(age, 60))

        async def read(account: PaperAccount, spent: int = 0) -> dict[str, Any]:
            # An exhaustive private audit can need more than the mutation
            # timeout during both recovery and scheduled running refreshes.
            expires = private_deadline if account.private_sync is not None else deadline
            async with asyncio.timeout_at(expires):
                if account._mock_source != (account.venue in fixtures):
                    raise BatchError("account source changed during read")
                account.delivery_hash = None
                if loop.time() >= expires:
                    raise TimeoutError
                if account.private_sync is not None:
                    data = await account.snapshot(
                        known_orders=cursor["lookup_orders"][account.venue],
                        archived_orders=cursor.get("archived_orders", {}).get(account.venue),
                        page_slots=slots,
                        scoped_ready=scoped_ready,
                        pages_spent=spent,
                    )
                else:
                    with account.limit_reads(slots):
                        data = await account.snapshot()
                digest = account.delivery_hash
                if account._mock_source != (account.venue in fixtures) or not isinstance(
                    digest, str
                ):
                    raise BatchError("account delivery missing or changed")
                delivered[account.venue] = digest
                if scoped_ready is not None and data.get("read_symbols"):
                    scoped_ready.set()
                return data

        self._read_sequence = cursor["sequence"]
        self._read_book_commits = 0
        tasks = [asyncio.create_task(read(a)) for a in accounts]
        pending = set(tasks)
        interrupt = False
        durable_interrupt = False
        interrupted: set[str] = set()
        try:
            while pending:
                _, pending = await asyncio.wait(
                    pending, timeout=0.01 if self.poll_control else None
                )
                if self.poll_control is not None:
                    await self.poll_control()
                    # A durable emergency can continue without a new control.
                    # Wait for evidence from a venue with queued withdrawals.
                    durable_ready = bool(
                        pending_withdrawals
                        and pending
                        and any(
                            a.venue in pending_withdrawals
                            and a.simulates_orders
                            and task.done()
                            and not task.cancelled()
                            and task.exception() is None
                            and isinstance(candidate := task.result(), dict)
                            and a.delivered(candidate.get("revision"))
                            for a, task in zip(accounts, tasks, strict=True)
                        )
                    )
                    if (
                        service_emergency
                        and (self._emergency_requested or durable_ready)
                        and not self._closed
                        and not self._failed
                    ):
                        # Only the supervisor's execution path can interrupt
                        # staged reads. Standalone synchronization never sends.
                        durable_interrupt = durable_ready and not self._emergency_requested
                        self._emergency_requested = False
                        interrupt = True
                        for account, task in zip(accounts, tasks, strict=True):
                            if task.cancel():
                                interrupted.add(account.venue)
                        break
                # While a peer is still paging, refresh a changed scoped
                # delivery under its original time, page and restart limits.
                # Never restart after a control or a financial commit.
                if (
                    cursor.get("running") is True
                    and self._read_sequence == cursor["sequence"] + self._read_book_commits
                    and loop.time() < private_deadline
                ):
                    for i, account in enumerate(accounts):
                        sync, task = account.private_sync, tasks[i]
                        if (
                            sync is None
                            or model_revisions.get(account.venue, account.financial_revision)
                            != account.financial_revision
                            or not sync.stream.dirty.is_set()
                            or not task.done()
                            or task.cancelled()
                            or task.exception() is not None
                        ):
                            continue
                        staged = task.result()
                        if not isinstance(staged, dict) or type(staged.get("revision")) is not int:
                            continue
                        spent = sync.restart_staged(staged["revision"])
                        if spent is not None:
                            delivered.pop(account.venue, None)
                            tasks[i] = asyncio.create_task(read(account, spent))
                            pending.add(tasks[i])
            snapshots = await asyncio.gather(*tasks, return_exceptions=True)
            expected = self._read_sequence
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        finally:
            self._read_sequence = None
            self._read_book_commits = 0
        changed_models = {
            a.venue
            for a in accounts
            if a.composed and model_revisions.get(a.venue) != a.financial_revision
        }
        recovering = {
            a.venue
            for a, outcome in zip(accounts, snapshots, strict=True)
            if isinstance(outcome, RecoveryPending)
            or (a.venue in interrupted and isinstance(outcome, asyncio.CancelledError))
        }
        # Interrupted tasks are also "recovering", but only a clean slice
        # boundary can carry an existing symbol-read cursor across calls.
        continuations = {
            f"{a.venue}:{a.account}": prior
            for a, outcome in zip(accounts, snapshots, strict=True)
            if isinstance(outcome, RecoveryPending)
            and a.venue not in changed_models
            and a.private_sync is not None
            and (prior := a.private_sync.continuation) is not None
        }
        # A peer can still be paginating after the first account returns.
        # Check revisions after the final await. The owner verifies delivery
        # seals on the same bytes it detaches, before yielding to another task.
        complete = []
        for a, snap in zip(accounts, snapshots, strict=True):
            if (
                not isinstance(snap, dict)
                or a.venue in changed_models
                or not a.delivered(snap.get("revision"))
                or a._mock_source != (a.venue in fixtures)
                or snap.get("venue") != a.venue
                or snap.get("account") != a.account
            ):
                continue
            complete.append(snap)
        result: dict[str, Any] = await self.owner.call(
            {
                "type": "account_sync",
                **({"response": "receipt"} if receipt else {}),
                "observed_ms": at,
                "now_ms": self.clock(),
                "expected_sequence": expected,
                "snapshots": complete,
                "delivery_hashes": delivered,
                "recovering": sorted(recovering),
                **({"continuations": continuations} if continuations else {}),
            }
        )
        accepted = set(result["reconciled_venues"])
        recovery_in_progress = result.get("hold_reason") == "account recovery in progress"
        self._reconciled_accounts.clear()
        changed = []
        for account, snapshot in zip(accounts, snapshots, strict=True):
            if (
                account.private_sync
                and isinstance(snapshot, RecoveryPending)
                and account.venue not in changed_models
            ):
                # A successfully bounded slice gets neither an ACK nor a
                # reset. A cancellation or any other failure loses its prefix.
                continue
            revision = None
            if account.venue in accepted and isinstance(snapshot, dict):
                revision = snapshot["revision"]
                if account.delivered(revision):
                    account.acknowledge(revision)
                    if account.simulates_orders:
                        self._reconciled_accounts[account] = (
                            account.connection_generation,
                            account.financial_revision,
                        )
                    continue
                changed.append(account.venue)
            account.acknowledge(revision)
        if changed:
            result = await self.owner.call({"type": "account_hold", "changed": changed})
        if not result["emergency"] or not result["commands"]:
            self._emergency_requested = False
        elif (
            interrupt
            and recovering
            and not self._closed
            and not self._failed
            and recovery_in_progress
        ):
            try:
                if durable_interrupt:
                    verified = frozenset(result["reconciled_venues"])
                    queued = {
                        key
                        for key, command in result["commands"].items()
                        if command["kind"] == "Cancel"
                        and command["status"] == "queued"
                        and command["venue"] in verified
                    }
                    if queued:
                        await self._withdraw(result, set())
                        settled = await self._synchronize(settle_venues=verified)
                        if any(
                            cid not in settled["commands"]
                            or settled["commands"][cid]["status"] != "queued"
                            for cid in queued
                        ):
                            return settled
                    # When the wave cannot advance, let a full audit finish
                    # before another partial withdrawal check.
                    return await self._synchronize()
                await self._withdraw(result, recovering)
                # A cancel response never settles funds. Re-read independently,
                # with the same page budget and the same unresolved-order checks.
                return await self._synchronize()
            except BaseException:
                self._failed = True
                raise
        return result

    async def _withdraw(self, status: dict[str, Any], interrupted: set[str]) -> None:
        """One bounded, venue-fair withdrawal wave before resuming recovery."""
        lanes: dict[str, dict[str, list[dict[str, Any]]]] = {}
        eligible = interrupted.union(status["reconciled_venues"])
        for command in status["commands"].values():
            if (
                command["kind"] == "Cancel"
                and command["status"] == "queued"
                and command["venue"] in eligible
            ):
                markets = lanes.setdefault(command["venue"], {})
                markets.setdefault(command["symbol"], []).append(command)
        if not lanes:
            return
        slots = asyncio.Semaphore(self.concurrency)
        # Leave one transport slot for cancellations with existing evidence
        # while other venues are still obtaining their open-order pages.
        reserved = int(any(v not in interrupted for v in lanes))
        reads = asyncio.Semaphore(max(1, self.concurrency - reserved))

        async def lane(venue: str, budget: int) -> None:
            account = self.accounts[venue]
            assert isinstance(account, PaperAccount)
            if not account.connected or (
                account._mock_source and (not account.composed or venue in interrupted)
            ):
                return
            budget = min(budget, account.batch_limit)
            generation = account.connection_generation
            if venue not in interrupted:
                # The complete proof already covers this venue's orders.
                ids = [order["id"] for orders in lanes[venue].values() for order in orders][:budget]
                if ids:
                    await self._dispatch(ids, withdrawal_slots=slots, generation=generation)
                return
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self.timeout_seconds
            for symbol, orders in lanes[venue].items():
                if (
                    not budget
                    or not account.connected
                    or account.connection_generation != generation
                    or account._mock_source
                    or loop.time() >= deadline
                ):
                    return
                orders = orders[:budget]
                budget -= len(orders)
                try:
                    async with asyncio.timeout_at(deadline):
                        account.delivery_hash = None
                        with account.limit_reads(slots, reads):
                            page = await account.emergency_open(symbol, orders[0].get("raw_id", ""))
                    if (
                        page["generation"] != generation
                        or account.connection_generation != generation
                        or account._mock_source
                    ):
                        return
                    if account.delivery_hash != identity(page):
                        continue
                    found = {r["id"]: r for r in page["rows"]}
                except asyncio.CancelledError:
                    return
                except Exception:
                    # This page can prove only its own market. Other markets
                    # may still have complete proof within the lane deadline.
                    continue
                proved = []
                for command in orders:
                    try:
                        self._check_reply(command, found[command["external_id"]], account)
                    except (KeyError, TypeError, ValueError, ReadError, ArithmeticError):
                        continue
                    proved.append(command["id"])
                if proved:
                    await self._dispatch(
                        proved,
                        withdrawal_slots=slots,
                        generation=generation,
                        page=page,
                    )

        cap, extra = divmod(self.max_batch, len(lanes))
        venues = sorted(lanes, key=interrupted.__contains__)
        budgets = {v: cap + int(i < extra) for i, v in enumerate(venues)}
        # With one slot, finish proven withdrawals before starting a possibly
        # stalled lookup. Always join admitted lanes, even on a peer failure.
        results: list[None | BaseException] = []
        if self.concurrency == 1:
            verified = [v for v in venues if v not in interrupted]
            results.extend(
                await asyncio.gather(
                    *(lane(v, budgets[v]) for v in verified), return_exceptions=True
                )
            )
            venues = [v for v in venues if v in interrupted]
        if not self._failed:
            results.extend(
                await asyncio.gather(*(lane(v, budgets[v]) for v in venues), return_exceptions=True)
            )
        if self.save_venue_state is not None:
            await self.save_venue_state()
        for result in results:
            if isinstance(result, BaseException):
                raise result

    async def dispatch_batch(
        self,
        ids: Sequence[str],
        *,
        before_account_read: Callable[[], Awaitable[None]] | None = None,
    ) -> list[dict[str, Any]]:
        if self._closed or self._failed or (self._task is not None and not self._task.done()):
            raise BatchError("batch gateway closed, failed, or already busy")
        if not isinstance(ids, (list, tuple)) or not 1 <= len(ids) <= self.max_batch:
            raise BatchError("bounded nonempty command batch required")
        copied = list(ids)
        if any(
            not isinstance(cid, str)
            or not 0 < len(cid.encode()) <= 256
            or any(ch in cid for ch in "\0\r\n\t")
            for cid in copied
        ) or len(set(copied)) != len(copied):
            raise BatchError("distinct valid command identities required")
        # Retain before the first await: a canceled caller cannot abandon an
        # owner attempt that is still completing on its shielded writer thread.
        work = asyncio.create_task(self._dispatch(copied, before_account_read=before_account_read))
        self._task = work

        def finished(task: asyncio.Task[list[dict[str, Any]]]) -> None:
            if not task.cancelled():
                task.exception()

        work.add_done_callback(finished)
        return await asyncio.shield(work)

    @staticmethod
    def _check_reply(command: dict[str, Any], row: Any, account: PaperAccount) -> None:
        # A reply can flag uncertainty but only independent account evidence
        # can settle an execution or prove cancellation final.
        if not isinstance(row, dict):
            raise BatchError("invalid paper order reply")
        oid = token(row.get("id"))
        filled, amount = number(row["filled"]), number(command["amount"])
        if not (
            oid == account.orders[command["client_id"]]["id"]
            and (command["kind"] == "PlaceLimit" or oid == command["external_id"])
            and row["clientOrderId"] == wire_id(command["venue"], command["client_id"])
            and row["symbol"] == command["symbol"]
            and row["side"] == command["side"]
            and row["type"] == "limit"
            and number(row["price"]) == number(command["price"])
            and number(row["amount"]) == amount
            and 0 <= filled <= amount
            and (row.get("remaining") is None or number(row["remaining"]) == amount - filled)
            and row["status"] in ("open", "closed", "canceled", "expired", "rejected")
            and (row["status"] != "closed" or filled == amount)
            and (row["status"] != "open" or filled < amount)
            and (row["status"] != "rejected" or not filled)
        ):
            raise BatchError("inconsistent paper order reply")

    @staticmethod
    def _acknowledgement(command: dict[str, Any], row: Any) -> dict[str, Any]:
        if not isinstance(row, dict):
            raise BatchError("invalid synthetic acknowledgement")
        expected_status = "open" if command["kind"] == "PlaceLimit" else "canceled"
        if (
            not isinstance(row.get("id"), str)
            or not 0 < len(row["id"].encode()) <= 256
            or any(ch in row["id"] for ch in "\0\r\n\t")
            or row.get("clientOrderId") != command["client_id"]
            or row.get("symbol") != command["symbol"]
            or row.get("type") != "limit"
            or row.get("side") != command["side"]
            or row.get("status") != expected_status
            or number(row["amount"]) != number(command["amount"])
            or number(row["price"]) != number(command["price"])
            or number(row["filled"]) != 0
        ):
            raise BatchError("only exact zero-fill synthetic acknowledgements are admitted")
        return {
            "type": "observation",
            "response": "receipt",
            "market": command["market"],
            "order_id": command["order_id"],
            "client_id": command["client_id"],
            "external_id": row["id"],
            "symbol": command["symbol"],
            "side": command["side"],
            "order_type": "limit",
            "amount": command["amount"],
            "price": command["price"],
            "status": expected_status,
            "filled": "0",
            "complete": True,
            "trades": [],
        }

    async def _dispatch(
        self,
        ids: list[str],
        *,
        withdrawal_slots: asyncio.Semaphore | None = None,
        generation: int | None = None,
        page: dict[str, Any] | None = None,
        before_account_read: Callable[[], Awaitable[None]] | None = None,
    ) -> list[dict[str, Any]]:
        try:
            global_slots = withdrawal_slots or asyncio.Semaphore(self.concurrency)
            venue_slots = {
                venue: asyncio.Semaphore(
                    1 if isinstance(a, PaperAccount) and a._order_wire else self.per_venue
                )
                for venue, a in self.accounts.items()
            }
            streams = [
                a.private_sync
                for a in self.accounts.values()
                if isinstance(a, PaperAccount) and a.private_sync is not None
            ]
            # Start from accepted evidence, including on accounts without a
            # private stream. A quote-only revision carries no financial change.
            model_proofs = self._reconciled_accounts.copy()

            def model_refusal() -> str | None:
                changed = False
                for a, (connection, revision) in model_proofs.items():
                    if not a.connected or a.connection_generation != connection:
                        return "SendRevoked"
                    changed |= a.financial_revision != revision
                return MarketRefresh.__name__ if changed else None

            stopped: BaseException | None = None
            ready: list[str] = []
            check_task: asyncio.Task[Any] | None = None

            checking = asyncio.Lock()

            async def check_ready() -> tuple[int, Any]:
                nonlocal stopped
                # At most one validation in the owner queue. Other occupied
                # transport slots join the following check while it runs.
                async with checking:
                    ids = list(ready)
                    ready.clear()
                    try:
                        revision = self.owner.send_revision()
                        checks = await self.owner.call(
                            {"type": "send_check_batch", "ids": ids, "response": "deadline"}
                        )
                        return revision, checks
                    except BaseException as error:
                        if stopped is None:
                            stopped = error
                        raise

            async def send(command: dict[str, Any]) -> _Result:
                # Waiting for a venue must not consume global transport slots.
                async with venue_slots[command["venue"]]:
                    if self._failed or stopped is not None:
                        raise BatchError("batch stopped after financial owner failure") from stopped
                    account = self.accounts[command["venue"]]
                    if isinstance(account, PaperAccount):
                        try:
                            async with asyncio.timeout(self.timeout_seconds):
                                if command["kind"] == "PlaceLimit":
                                    if refusal := model_refusal():
                                        return _Result(None, refusal, never_called=True)
                                    await account.pace(
                                        "place", reserve_only=True, symbol=command["symbol"]
                                    )
                                else:
                                    await account.pace("cancel", reserve_only=True)
                        except (Exception, asyncio.CancelledError) as error:
                            return _Result(None, type(error).__name__, never_called=True)
                    async with global_slots:
                        return await invoke(command, account)

            async def slot_allowed(cid: str, *, placing: bool) -> bool:
                nonlocal check_task
                # Only tasks holding both transport slots can share this check.
                # A timed SDK waiter must not cancel a peer's owner check.
                ready.append(cid)
                if len(ready) == 1:
                    check_task = asyncio.create_task(check_ready())
                assert check_task is not None
                revision, checked = await asyncio.shield(check_task)
                if self._failed or stopped is not None:
                    raise BatchError("batch stopped after financial owner failure") from stopped
                deadline = checked.get(cid) if isinstance(checked, dict) else None
                return (
                    type(deadline) is int
                    and time.monotonic_ns() < deadline
                    and self.owner.send_current(revision if placing else None)
                )

            async def send_refusal(
                command: dict[str, Any], account: PaperAccount | None
            ) -> str | None:
                placing = command["kind"] == "PlaceLimit"
                epoch = None
                if placing and account is not None:
                    if account.placement_epoch:
                        epoch = account.placement_epoch()
                    if account.allow_placement:
                        try:
                            if not await account.allow_placement():
                                return "PermissionError"
                        except MarketRefresh:
                            return MarketRefresh.__name__
                # Poll controls before asking the writer. All remaining
                # checks are synchronous so a returned permit can't span
                # another placement poll or transport wait.
                if not await slot_allowed(command["id"], placing=placing):
                    return "SendRevoked"
                if account is None:
                    return None
                if placing:
                    if account.placement_epoch and (
                        epoch is None or account.placement_epoch() != epoch
                    ):
                        return "SendRevoked"
                    if refusal := model_refusal():
                        return refusal
                    if (
                        account.pending_quote
                        and account.pending_quote(account.venue, command["symbol"])
                    ) or any(not stream.proof_current for stream in streams):
                        return MarketRefresh.__name__
                # Pacing, the owner check and placement controls can all span
                # a reconnect. A fresh emergency page can only prove a cancel.
                proof = self._reconciled_accounts.get(account)
                proven = proof[0] if proof else None
                if page is not None and not placing:
                    proven = generation
                if (
                    not account.connected
                    or not account.simulates_orders
                    or account.connection_generation != proven
                    or generation is not None
                    and (command["kind"] != "Cancel" or generation != proven)
                ):
                    return "SendRevoked"
                if account._mock_source:
                    sync = account.private_sync
                    if not account.composed or sync is None or sync.degraded:
                        return "SendRevoked"
                    if not sync.proof_current or (
                        account.connection_generation,
                        account.financial_revision,
                    ) != model_proofs.get(account):
                        return MarketRefresh.__name__
                return None

            async def invoke(
                command: dict[str, Any], account: SyntheticAccount | PaperAccount
            ) -> _Result:
                nonlocal stopped
                paper = account if isinstance(account, PaperAccount) else None
                wire = paper._order_wire if paper is not None else None
                operation = account.place if command["kind"] == "PlaceLimit" else account.cancel
                invoked = False
                reason = "SendRevoked"

                async def paper_order() -> dict[str, Any]:
                    assert paper is not None
                    prior = paper.connection_generation, paper.financial_revision
                    revision, trades = paper.revision, len(paper.trades)
                    row = await operation(dict(command))
                    fills = len(paper.trades) - trades
                    # The reply changes the model once, plus an optional fill
                    # on this order. A concurrent mutation cannot renew proof.
                    if (
                        model_proofs.get(paper) == prior
                        and paper.connection_generation == prior[0]
                        and fills in (0, 1)
                        and paper.financial_revision == revision + 1 + fills
                        and (not fills or paper.trades[-1]["order"] == row["id"])
                    ):
                        model_proofs[paper] = prior[0], paper.financial_revision
                    return row

                try:
                    async with asyncio.timeout(self.timeout_seconds):
                        if wire is not None and paper is not None:
                            from grid.exchange.spot import SendRevoked

                            refusal: str | None = None

                            async def send_check() -> bool:
                                nonlocal refusal
                                refusal = await send_refusal(command, paper)
                                return refusal is None

                            async def mock_sent() -> None:
                                nonlocal invoked
                                # Model the venue accepting the request, even when
                                # its ACK is lost or rejected by the SDK parser.
                                invoked = True
                                await paper_order()

                            try:
                                row = await wire.execute(
                                    command, send_check=send_check, mock_sent=mock_sent
                                )
                            except SendRevoked:
                                return _Result(None, refusal or "SendRevoked", never_called=True)
                            # The transport already checked the supplied terms.
                            # Some venues only echo an ID for cancellations.
                            if row["id"] != paper.orders[command["client_id"]]["id"]:
                                raise BatchError("order reply disagrees with the invented venue")
                            return _Result(row, None)
                        hold = await send_refusal(command, paper)
                        if hold is None:
                            invoked = True
                            if paper is not None:
                                row = await paper_order()
                                self._check_reply(command, row, paper)
                                return _Result(row, None)
                            row = await operation(dict(command))
                            return _Result(self._acknowledgement(command, row), None)
                        reason = hold
                except (Exception, asyncio.CancelledError) as error:
                    reason = type(error).__name__
                if stopped is not None:
                    raise BatchError("batch stopped after financial owner failure") from stopped
                if self.paper and not invoked:
                    return _Result(None, reason, never_called=True)
                if isinstance(account, PaperAccount):
                    account.acknowledge(None)
                # Publish uncertainty before releasing transport slots, so
                # waiting same-allocation calls see the hold in send_check.
                # Unlike fills, this control event has no settlement ordering.
                try:
                    await self.owner.call(
                        {
                            "type": "unknown",
                            "response": "receipt",
                            "market": command["market"],
                            "order_id": command["order_id"],
                        }
                    )
                except BaseException as error:
                    if stopped is None:
                        stopped = error
                    raise
                return _Result(None, reason)

            async def transmit(
                members: list[str],
            ) -> tuple[list[dict[str, Any]], list[_Result | BaseException]]:
                if self._failed or stopped is not None:
                    raise BatchError("batch stopped after financial owner failure") from stopped
                attempt: dict[str, Any] = {
                    "type": "attempt_batch",
                    "ids": members,
                    "zero_fill_only": not self.paper,
                }
                if page is not None:
                    attempt["emergency_open"] = page
                admitted = await self.owner.call(attempt)
                if self.paper and admitted == []:
                    return [], []
                if not isinstance(admitted, list) or [c["id"] for c in admitted] != members:
                    raise BatchError("owner returned a different attempt batch")
                completed = await asyncio.gather(
                    *(send(command) for command in admitted), return_exceptions=True
                )
                failure = stopped or next(
                    (r for r in completed if isinstance(r, BaseException)), None
                )
                if failure is not None:
                    raise BatchError(
                        "owner could not record every admitted batch outcome"
                    ) from failure
                return admitted, completed

            async def settle_paper_wave(members: Iterable[dict[str, Any]]) -> dict[str, Any]:
                for venue in {c["venue"] for c in members}:
                    paper = self.accounts[venue]
                    assert isinstance(paper, PaperAccount)
                    paper.advance(self.clock())
                if withdrawal_slots is not None:
                    # One save and full read after all admitted lanes have settled.
                    return {}
                try:
                    if before_account_read is not None:
                        await before_account_read()
                finally:
                    if self.save_venue_state is not None:
                        await self.save_venue_state()
                return await self._synchronize(service_emergency=True, receipt=True)

            requested = ids
            refused: set[str] = set()
            split = False
            if self.paper:
                queued = {
                    c["id"]: c for c in await self.owner.call({"type": "commands", "ids": ids})
                }
                if (
                    model_refusal() == MarketRefresh.__name__
                    and len(queued) == len(ids)
                    and all(c["kind"] == "PlaceLimit" for c in queued.values())
                ):
                    # A known execution change already disqualifies this entire
                    # placement wave. Keep its reservations queued and settle
                    # the new evidence before admitting any later attempts.
                    await settle_paper_wave(queued.values())
                    return [
                        dict(
                            id=c["id"],
                            market=c["market"],
                            order_id=c["order_id"],
                            outcome="deferred",
                            error=MarketRefresh.__name__,
                        )
                        for c in queued.values()
                    ]
                # A cancelled or timed-out preflight, including a child that
                # never started, cannot authorize any command on its venue.
                refused.update(ids)

                async def prepare(account: PaperAccount, members: list[str]) -> list[str]:
                    approved = []
                    try:
                        async with asyncio.timeout(self.timeout_seconds):
                            for cid in members:
                                try:
                                    await account.prepare(queued[cid])
                                except Exception:
                                    continue
                                approved.append(cid)
                    except TimeoutError:
                        return []
                    return approved

                lanes: dict[str, list[str]] = {}
                for cid in ids:
                    if cid in queued:
                        lanes.setdefault(queued[cid]["venue"], []).append(cid)
                tasks = []
                for venue, members in lanes.items():
                    account = self.accounts[venue]
                    assert isinstance(account, PaperAccount)
                    tasks.append(asyncio.create_task(prepare(account, members)))
                # A stalled SDK preflight has no transport pacer to poll
                # controls. Poll only while no lane is committing attempts
                # or outcomes. The controller's cursor and write must stay
                # together. Independent emergency lanes already share a wave.
                admission = asyncio.Lock()
                transmitting = 0
                has_cancels = any(c["kind"] == "Cancel" for c in queued.values())

                async def watch_preflight() -> None:
                    nonlocal stopped
                    assert self.poll_control is not None
                    pending = {task for task in tasks if not task.done()}
                    while pending:
                        _, pending = await asyncio.wait(pending, timeout=0.01)
                        if pending and not transmitting:
                            async with admission:
                                if not transmitting:
                                    try:
                                        await self.poll_control()
                                    except BaseException as error:
                                        stopped = error
                                        raise
                                    if self._emergency_requested and not has_cancels:
                                        # Nothing in this wave has been attempted.
                                        # Join the formatters before selecting withdrawals.
                                        for task in pending:
                                            task.cancel()
                                        return

                watcher = (
                    asyncio.create_task(watch_preflight())
                    if self.poll_control and withdrawal_slots is None
                    else None
                )
                if len(tasks) > 1 and has_cancels:
                    # Keep one atomic batch when every preflight is ready.
                    # A stalled venue must not stall other withdrawals. Each
                    # ready lane then gets its own durable attempt, sharing the
                    # same transport slots, final checks and settlement read.
                    _, waiting = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    split = bool(waiting)
                partial: dict[str, tuple[dict[str, Any], _Result | BaseException]] = {}

                async def finish(task: asyncio.Task[list[str]]) -> list[str]:
                    nonlocal stopped, transmitting
                    try:
                        approved = await task
                    except asyncio.CancelledError:
                        return []
                    # Only withdrawals can move ahead of a stalled peer.
                    batch = [cid for cid in approved if queued[cid]["kind"] == "Cancel"]
                    if batch:
                        async with admission:
                            transmitting += 1
                        try:
                            sent, answers = await transmit(batch)
                        except BaseException as error:
                            if stopped is None:
                                stopped = error
                            raise
                        finally:
                            transmitting -= 1
                        for c, r in zip(sent, answers, strict=True):
                            partial[c["id"]] = (c, r)
                    return approved

                joined = await asyncio.gather(
                    *(map(finish, tasks) if split else tasks), return_exceptions=True
                )
                if watcher is not None:
                    await watcher
                for approved in joined:
                    if not split and isinstance(approved, asyncio.CancelledError):
                        continue
                    if isinstance(approved, BaseException):
                        raise approved
                    refused.difference_update(approved)
                if withdrawal_slots is None and not has_cancels and self._emergency_requested:
                    # The durable halt superseded even successfully formatted
                    # placements. A stale attempt would revoke peer cancel evidence.
                    ids = []
                elif refused:
                    ids = [
                        cid for cid in ids if cid not in refused and queued[cid]["kind"] == "Cancel"
                    ]
                    if not ids:
                        if withdrawal_slots is not None:
                            return []
                        await self.owner.call({"type": "account_hold", "sdk_refused": True})
                        return [
                            dict(id=cid, outcome="held", error="SDKRefused") for cid in requested
                        ]
            if split:
                commands = [partial[cid][0] for cid in ids if cid in partial]
                results = [partial[cid][1] for cid in ids if cid in partial]
                if not refused and len(commands) < len(ids):
                    # Recheck the complete placement group with the owner only
                    # after every lane passed preflight and every cancel returned.
                    placements = [cid for cid in ids if queued[cid]["kind"] != "Cancel"]
                    if (
                        placements
                        and len(placements) + len(commands) == len(ids)
                        and all(isinstance(r, _Result) and r.error is None for r in results)
                    ):
                        more, answers = await transmit(placements)
                        commands.extend(more)
                        results.extend(answers)
            else:
                commands, results = await transmit(ids) if ids else ([], [])
            if self.paper and commands == []:
                return [
                    dict(id=cid, outcome="held", error="RevokedBeforeAttempt") for cid in requested
                ]
            if self.paper:
                deferred = [
                    c["id"]
                    for c, r in zip(commands, results, strict=True)
                    if isinstance(r, _Result) and r.never_called
                ]
                if deferred:
                    refresh_only = all(
                        isinstance(r, _Result)
                        and (
                            r.error is None
                            or (r.never_called and r.error == MarketRefresh.__name__)
                        )
                        for r in results
                    )
                    await self.owner.call(
                        {"type": "unsent_batch", "ids": deferred, "refresh_only": refresh_only}
                    )
                status = await settle_paper_wave(commands)
                if withdrawal_slots is not None:
                    return []
                outcomes = [
                    dict(
                        id=c["id"],
                        market=c["market"],
                        order_id=c["order_id"],
                        outcome="deferred"
                        if r.never_called
                        else ("held" if status["recovery_hold"] else "reconciled"),
                        error=r.error,
                    )
                    for c, r in zip(commands, results, strict=True)
                    if isinstance(r, _Result)
                ]
                if refused:
                    await self.owner.call({"type": "account_hold", "sdk_refused": True})
                if split or len(outcomes) != len(requested):
                    receipts_by_id = {o["id"]: o for o in outcomes}
                    return [
                        receipts_by_id.get(
                            cid,
                            dict(
                                id=cid,
                                outcome="held",
                                error="SDKRefused" if cid in refused else "RevokedBeforeAttempt",
                            ),
                        )
                        for cid in requested
                    ]
                return outcomes
            receipts = []
            open_reports: list[dict[str, Any]] = []

            async def flush_open_reports() -> None:
                if open_reports:
                    await self.owner.call(
                        {"type": "open_acknowledgements", "reports": open_reports}
                    )
                    open_reports.clear()

            for command, result in zip(commands, results, strict=True):
                assert isinstance(result, _Result)
                receipt = {
                    "id": command["id"],
                    "market": command["market"],
                    "order_id": command["order_id"],
                }
                if result.observation is None:
                    await flush_open_reports()
                    receipt.update(outcome="unknown", error=result.error)
                else:
                    if result.observation["status"] == "open":
                        open_reports.append(result.observation)
                    else:
                        await flush_open_reports()
                        await self.owner.call(result.observation)
                    receipt.update(outcome="acknowledged", status=result.observation["status"])
                receipts.append(receipt)
            await flush_open_reports()
            return receipts
        except BaseException:
            self._failed = True
            raise

    async def close(self) -> None:
        self._closed = True
        if self._task is not None:
            await asyncio.shield(self._task)
