"""Bounded Python owner: no shared library, FFI, or network side effects."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import os
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from grid.instruments import INSTRUMENT_POLICY_SHA256
from grid.live.config import load_configuration
from grid.live.history import prepare_histories
from grid.live.runtime import MAX_SEND_SLOTS, PRIORITY_CONTROLS, Runtime, _copy_committed
from grid.live.store import (
    DetachedAccounts,
    PaperWorkspace,
    StoreError,
    VenueParts,
    capture_history,
    decode,
    detach_account_sync,
    encode,
    lock_paper_workspace,
    pack_delivery,
    prepare_venues,
)

__all__ = ["LiveError", "Owner", "load_configuration"]
_QUEUE_LIMIT = 64
_DISPATCH_READS = frozenset(
    ("status", "cursor", "commands", "ready_commands", "send_check", "send_check_batch")
)


class LiveError(RuntimeError):
    pass


@dataclass(slots=True)
class _BackupBoundary:
    wake: Callable[[], None]
    confirm: asyncio.Event = field(default_factory=asyncio.Event)
    ready: bool = False


def implementation_digest() -> str:
    """Bind restart to the financial implementation, separately from research."""
    digest = hashlib.sha256()
    for name in (
        "config.py",
        "engine.py",
        "execution.py",
        "feed.py",
        "history.py",
        "listings.py",
        "minute_feed.py",
        "minute_history.py",
        "mr.py",
        "owner.py",
        "paper.py",
        "paper_rollover.py",
        "reconciliation.py",
        "supervisor.py",
        "stream.py",
        "runtime.py",
        "selection.py",
        "spot_limits.py",
        "store.py",
        "venue_limits.py",
    ):
        digest.update(name.encode() + b"\0")
        digest.update(Path(__file__).with_name(name).read_bytes())
    for name in (
        "exchange/account_auth.py",
        "exchange/account_stream.py",
        "exchange/account_sync.py",
        "exchange/bingx_history.py",
        "exchange/gate_history.py",
        "exchange/htx_history.py",
        "exchange/kucoin_history.py",
        "exchange/bingx_bitfinex_account.py",
        "exchange/gate_kucoin_account.py",
        "exchange/okx_htx_account.py",
        "exchange/xt_account_stream.py",
        "exchange/order_audit.py",
        "exchange/market_stream.py",
        "exchange/bitfinex_depth.py",
        "exchange/gate_limits.py",
        "exchange/xt_depth.py",
        "exchange/xt_orders.py",
        "exchange/xt_preflight.py",
        "exchange/price_limits.py",
        "exchange/public_routes.py",
        "exchange/ccxt_transport.py",
        "exchange/spot.py",
        "exchange/pagination.py",
        "exchange/private.py",
        "exchange/models.py",
        "native/connection.py",
    ):
        digest.update(name.encode() + b"\0")
        digest.update((Path(__file__).parent.parent / name).read_bytes())
    return digest.hexdigest()


class Owner:
    def __init__(self, directory: Path, configuration: dict[str, Any]) -> None:
        if not directory.is_absolute():
            raise LiveError("absolute Python state path required")
        self.configuration = copy.deepcopy(configuration)
        self.configuration["python_core_sha256"] = implementation_digest()
        self.configuration["instrument_policy_sha256"] = INSTRUMENT_POLICY_SHA256
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="grid-python-owner")
        self._pending = 0
        self._pending_controls: set[str] = set()
        self._send_revision = 0
        self._send_failed = False
        self._closed = False
        self._close_task: asyncio.Task[None] | None = None
        self._paper_workspace: PaperWorkspace | None = None
        self._backup_task: asyncio.Task[dict[str, Any]] | None = None
        self._backup_boundary: _BackupBoundary | None = None
        self._backup_confirmation = asyncio.Lock()
        self._paper_task: asyncio.Task[None] | None = None
        self._history_parts: VenueParts = {}
        self._history_versions: dict[str, tuple[str, str, int]] = {}
        self._history_task: asyncio.Task[list[dict[str, Any]]] | None = None
        try:
            self._runtime = self._worker.submit(Runtime, directory, self.configuration).result()
        except BlockingIOError as error:
            self._worker.shutdown(wait=True)
            raise LiveError("runtime or allocated account already owned") from error
        except Exception as error:
            self._worker.shutdown(wait=True)
            raise LiveError(str(error)) from error
        except BaseException:
            self._worker.shutdown(wait=True)
            raise

    def _call(self, request: bytes | DetachedAccounts) -> Any:
        try:
            return self._runtime.call(request)
        except Exception as error:
            self._send_failed = True
            raise LiveError(str(error)) from error

    def send_revision(self) -> int:
        return self._send_revision

    def send_current(self, revision: int | None) -> bool:
        # Cancels name a previously bound order. A peer's new write must
        # not starve their independent withdrawal lane.
        if (
            self._closed
            or self._send_failed
            or (revision is not None and revision != self._send_revision)
        ):
            return False
        if self._paper_workspace is not None:
            try:
                self._paper_workspace.check()
            except StoreError:
                self._send_failed = True
                return False
        return True

    async def _bind_fixture_sender(self, venue: str, account: str, markets: dict[str, str]) -> bool:
        if self._closed or self._pending >= _QUEUE_LIMIT:
            raise LiveError("Python owner closed or queue saturated")
        self._send_revision += 1
        future = asyncio.get_running_loop().run_in_executor(
            self._worker, self._runtime._bind_fixture_sender, venue, account, markets
        )
        bound: bool = await self._wait(future)
        return bound

    async def _expand_fixture_scope(
        self, venue: str, account: str, markets: dict[str, str], epoch: int
    ) -> dict[str, Any]:
        if self._closed or self._pending >= _QUEUE_LIMIT:
            raise LiveError("Python owner closed or queue saturated")
        self._send_revision += 1
        future = asyncio.get_running_loop().run_in_executor(
            self._worker, self._runtime._expand_fixture_scope, venue, account, markets, epoch
        )
        status: dict[str, Any] = await self._wait(future)
        return status

    async def _lock_paper_workspace(self, workspace: Path) -> PaperWorkspace:
        if self._closed or self._paper_workspace is not None:
            raise LiveError("paper workspace already owned or writer closed")
        lease = self._paper_workspace = lock_paper_workspace(workspace)
        future = asyncio.get_running_loop().run_in_executor(
            self._worker, self._runtime._bind_paper_workspace, lease
        )
        await self._wait(future)
        return lease

    async def save_paper_accounts(
        self,
        workspace: Path,
        run_id: str,
        venues: dict[str, Any],
        *,
        poll_control: Callable[[], Awaitable[None]] | None = None,
        financial_revisions: dict[str, int] | None = None,
    ) -> None:
        """Detach before yielding. Only the owner publishes the completed snapshot."""
        if self._closed or (self._paper_task is not None and not self._paper_task.done()):
            raise LiveError("paper snapshot closed or busy")
        lease = self._paper_workspace
        if lease is not None and workspace != lease.path:
            raise LiveError("paper snapshot workspace mismatch")
        # Compare the exact rows even on a book-only revision. A fixture
        # can change an old execution without advancing its financial cursor.
        versions: dict[str, tuple[str, str, int]] = {}
        parts: VenueParts | None = None
        if financial_revisions is not None:
            parts = {}
            for k, row in venues.items():
                token = (run_id, row["account"], financial_revisions[k])
                versions[k] = token
                last = self._history_versions.get(k)
                prior = (
                    self._history_parts.get(k)
                    if (last and last[:2] == token[:2] and token[2] >= last[2])
                    else None
                )
                history = capture_history(row, prior)
                if history is None:
                    parts = None
                    break
                parts[k] = history
        if parts is not None:
            counts = [len(h.pending) for h in parts.values() if h.pending]
            venues = {
                k: {field: value for field, value in v.items() if field not in ("orders", "trades")}
                for k, v in venues.items()
            }
        else:
            versions = {}
            counts = [len(v["orders"]) + len(v["trades"]) for v in venues.values() if "orders" in v]
        snapshot = _copy_committed(venues)
        calculators = self._runtime._market_calculations
        large = len(counts) > 1 and sum(counts) >= 1024

        async def save() -> None:
            parallel = None
            if large:
                if parts is not None:
                    parallel = calculators.encode_batch
                elif calculators.warm:
                    parallel = calculators.parallel
            publish = await asyncio.to_thread(
                prepare_venues,
                workspace,
                run_id,
                snapshot,
                parallel,
                _history=parts,
                workspace=lease,
            )
            await asyncio.get_running_loop().run_in_executor(self._worker, publish)
            self._history_parts = parts or {}
            self._history_versions = versions

        task = self._paper_task = asyncio.create_task(save())
        try:
            if poll_control is None:
                await asyncio.wait((task,))
            else:
                while not task.done():
                    await asyncio.wait((task,), timeout=0.01)
                    if not task.done():
                        await poll_control()
        finally:
            # Do not abandon an admitted write on cancellation or a failed poll.
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    # A second cancellation must not release the supervisor
                    # save lock while publication is still in flight.
                    continue
            task.result()

    async def call(
        self, request: dict[str, Any], *, backup_boundary: _BackupBoundary | None = None
    ) -> Any:
        kind = request.get("type") if type(request) is dict else None
        if backup_boundary is not None and kind != "backup":
            raise LiveError("backup boundary requires a backup request")
        action = request.get("action") if kind == "supervisor_priority" else None
        reserved = action if type(action) is str and action in PRIORITY_CONTROLS else None
        if self._closed:
            raise LiveError("Python owner closed or queue saturated")
        if reserved is not None:
            # Keep a stop admissible even while every transport outcome slot
            # is occupied. The writer still processes accepted work in order.
            if reserved in self._pending_controls:
                raise LiveError("supervisor control already pending")
        elif self._pending >= _QUEUE_LIMIT + MAX_SEND_SLOTS or (
            self._pending >= _QUEUE_LIMIT
            and kind not in ("unknown", "observation", "open_acknowledgements")
        ):
            raise LiveError("Python owner closed or queue saturated")
        if kind == "backup" and self._backup_task is not None and not self._backup_task.done():
            raise LiveError("backup already pending")
        try:
            # A bounded binary copy isolates the caller's mutable input. No JSON
            # stringify/parse round trip or native ABI is involved.
            encoded = detach_account_sync(request) if kind == "account_sync" else encode(request)
        except Exception as error:
            raise LiveError(str(error)) from error
        # Invalidate a returned placement proof as soon as a later write
        # enters the writer queue, including work with a cancelled caller.
        if kind not in _DISPATCH_READS:
            self._send_revision += 1
        if kind == "backup":
            assert isinstance(encoded, bytes)
            self._backup_boundary = backup_boundary
            self._backup_task = asyncio.create_task(self._backup(encoded, backup_boundary))
            return await self._wait(self._backup_task)
        future = asyncio.get_running_loop().run_in_executor(self._worker, self._call, encoded)
        return await self._wait(future, control=reserved)

    async def _backup(self, encoded: bytes, boundary: _BackupBoundary | None) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        request = decode(encoded)
        try:
            prefix = await loop.run_in_executor(
                self._worker, self._runtime._capture_backup, request
            )
            backup = None
            result: dict[str, Any] | Exception
            try:
                backup, result = await asyncio.to_thread(prefix.copy_and_verify)
            except Exception as error:
                self._send_failed = True
                result = error
            if boundary is not None and not isinstance(result, Exception):
                # The ordinary supervisor admits this audit between steps. A
                # failed copy still revokes dispatch as soon as it is known.
                boundary.ready = True
                boundary.wake()
                await boundary.confirm.wait()
            # An accepted emergency wave may be checking its exact account
            # revision. A successful audit waits; a storage failure does not.
            confirmation = (
                nullcontext() if isinstance(result, Exception) else self._backup_confirmation
            )
            async with confirmation:
                self._send_revision += 1
                return await loop.run_in_executor(
                    self._worker, self._runtime._confirm_backup, request, backup, result
                )
        except Exception as error:
            self._send_failed = True
            raise LiveError(str(error)) from error

    async def _inspect_private(
        self,
        venue: str,
        account: str,
        now_ms: int,
        inspection_sequence: int | None = None,
        snapshot: dict[str, Any] | None = None,
        scope: tuple[int, tuple[str, ...]] | None = None,
    ) -> dict[str, Any]:
        """Detach before yielding. Neither SDK responses nor errors are journal requests."""
        if self._closed or self._pending >= _QUEUE_LIMIT:
            raise LiveError("Python owner closed or queue saturated")
        try:
            data = None if snapshot is None else pack_delivery(snapshot)
            future = asyncio.get_running_loop().run_in_executor(
                self._worker,
                self._runtime.inspect_private,
                venue,
                account,
                now_ms,
                inspection_sequence,
                data,
                scope,
            )
            result: dict[str, Any] = await self._wait(future)
            return result
        except Exception:
            raise LiveError("private account inspection refused") from None

    async def _wait(self, future: asyncio.Future[Any], *, control: str | None = None) -> Any:
        if control is None:
            self._pending += 1
        else:
            self._pending_controls.add(control)

        def finished(future: asyncio.Future[Any]) -> None:
            if control is None:
                self._pending -= 1
            else:
                self._pending_controls.remove(control)
            if not future.cancelled():
                future.exception()

        future.add_done_callback(finished)
        return await asyncio.shield(future)

    async def _finish_close(self) -> None:
        try:
            if self._backup_task is not None:
                await asyncio.gather(self._backup_task, return_exceptions=True)
            if self._paper_task is not None:
                await asyncio.gather(self._paper_task, return_exceptions=True)
            if self._history_task is not None:
                # Preparation runs outside the writer, but its admitted commit
                # must finish before releasing the writer and account locks.
                await asyncio.gather(self._history_task, return_exceptions=True)
            await asyncio.get_running_loop().run_in_executor(self._worker, self._runtime.close)
        finally:
            try:
                self._worker.shutdown(wait=True)
            finally:
                if self._paper_workspace is not None:
                    os.close(self._paper_workspace.fd)
                    self._paper_workspace = None

    def _admit_histories(
        self, prepared: list[dict[str, Any]], cursors: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        try:
            return self._runtime.admit_histories(prepared, cursors)
        except Exception as error:
            raise LiveError(str(error)) from error

    async def _import_histories(
        self, requests: list[dict[str, Any]], workers: int, timeout: float
    ) -> list[dict[str, Any]]:
        loop = asyncio.get_running_loop()
        cursors = await loop.run_in_executor(
            self._worker,
            self._call,
            encode({"type": "history_cursors", "markets": [r["market"] for r in requests]}),
        )
        prepared = await prepare_histories(requests, workers=workers, timeout=timeout)
        self._send_revision += 1
        return await loop.run_in_executor(self._worker, self._admit_histories, prepared, cursors)

    async def import_histories(
        self, requests: list[dict[str, Any]], *, workers: int = 2, timeout: float = 120
    ) -> list[dict[str, Any]]:
        """Prepare immutable files off-owner, then admit in declared order.

        One bounded batch is allowed. Caller cancellation cannot abandon child
        processes or an admitted writer operation; close joins the retained task.
        """
        if self._closed or self._pending >= _QUEUE_LIMIT:
            raise LiveError("Python owner closed or queue saturated")
        if self._history_task is not None and not self._history_task.done():
            raise LiveError("history batch already active")
        if (
            not isinstance(requests, list)
            or not 1 <= len(requests) <= 64
            or any(
                not isinstance(r, dict) or not isinstance(r.get("market"), str) for r in requests
            )
            or len({r["market"] for r in requests}) != len(requests)
        ):
            raise LiveError("bounded distinct-market history batch required")
        if type(workers) is not int or not 1 <= workers <= 4:
            raise LiveError("history workers must be in 1..4")
        if type(timeout) not in (int, float) or not 0 < timeout <= 120:
            raise LiveError("history deadline must be in (0, 120] seconds")
        owned = decode(encode(requests))
        self._pending += 1
        task = asyncio.create_task(self._import_histories(owned, workers, timeout))
        self._history_task = task

        def finished(done: asyncio.Task[list[dict[str, Any]]]) -> None:
            self._pending -= 1
            if not done.cancelled():
                done.exception()

        task.add_done_callback(finished)
        return await asyncio.shield(task)

    async def close(self) -> None:
        if self._close_task is None:
            self._closed = True
            if self._backup_boundary is not None:
                self._backup_boundary.confirm.set()
            self._close_task = asyncio.create_task(self._finish_close())
        # Admitted work and file ownership outlive a canceled caller. Subsequent
        # close calls join the same shutdown, rather than releasing locks early.
        await asyncio.shield(self._close_task)
