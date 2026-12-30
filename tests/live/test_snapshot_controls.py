"""Venue image preparation must not block emergency controls or outlive ownership."""

import asyncio
import copy
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from grid.live import owner as owner_module
from grid.live.owner import LiveError, Owner
from grid.live.store import StoreError, encode, identity, prepare_venues, read_snapshot
from tests.live.test_emergency_recovery import halt
from tests.live.test_supervision import launch, service, settings
from tests.native.test_runtime import NOW


def block_preparation(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[asyncio.Event, threading.Event, list[int]]:
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    writers: list[int] = []

    def prepare(*args: Any, **kwargs: Any) -> Callable[[], None]:
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(10), "snapshot preparation deadlocked"
        publish = prepare_venues(*args, **kwargs)

        def write() -> None:
            writers.append(threading.get_ident())
            publish()

        return write

    monkeypatch.setattr(owner_module, "prepare_venues", prepare)
    return entered, release, writers


@pytest.mark.parametrize("phase", ["idle", "preparing"])
def test_mount_workspace_change_requires_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg)
        relocated = tmp_path / "retired-work"
        previous = (s.workspace / "venue.bin").read_bytes()
        pending: asyncio.Task[None] | None = None
        release = threading.Event()
        try:
            account = await launch(s)
            previous = (s.workspace / "venue.bin").read_bytes()
            assert s.owner.send_current(None)
            if phase == "preparing":
                account.disconnect()
                entered, release, _ = block_preparation(monkeypatch)
                pending = asyncio.create_task(s._save_accounts())
                await asyncio.wait_for(entered.wait(), 5)
            s.workspace.rename(relocated)
            s.workspace.mkdir()
            release.set()
            if pending is not None:
                with pytest.raises(StoreError, match="workspace changed"):
                    await pending
            assert not s.owner.send_current(None)
            with pytest.raises(LiveError, match="workspace changed"):
                await s.owner.call({"type": "ready_commands"})
            with pytest.raises(StoreError, match="workspace changed"):
                s.monitor()
            assert account.calls["place"] == 18 and not account.calls["cancel"]
            assert not list(s.workspace.iterdir())
            assert (relocated / "venue.bin").read_bytes() == previous
        finally:
            release.set()
            if pending is not None:
                await asyncio.gather(pending, return_exceptions=True)
            if relocated.exists():
                with pytest.raises((StoreError, LiveError), match="workspace changed|reopen"):
                    await s.close()
            else:
                await s.close()
        assert s.owner._paper_workspace is None
        with pytest.raises(LiveError, match="workspace lease required"):
            s.monitor()

    asyncio.run(run())


@pytest.mark.parametrize("phase", ["step", "before_resume", "during_resume"])
def test_halt_commits_before_blocked_image_and_cannot_be_undone_by_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path))
        try:
            account = await launch(s)
            if phase != "step":
                await s.control("pause", "test", "before resume")
            account.reconnect()
            old = read_snapshot(s.workspace, "venue.bin")
            entered, release, _ = block_preparation(monkeypatch)
            if phase == "before_resume":
                halt(s)
            task = asyncio.create_task(
                s.step()
                if phase == "step"
                else s.control("resume", "test", "resume", confirmed=True)
            )
            try:
                async with asyncio.timeout(5):
                    await entered.wait()
                    if phase != "before_resume":
                        halt(s)
                    while not s.status["emergency"]:
                        await asyncio.sleep(0.001)
                    committed = await s.owner.call({"type": "status"})
                    assert committed["emergency"] and not committed["running"]
                    assert not task.done() and s.last_input == 1
                    assert read_snapshot(s.workspace, "venue.bin") == old
            finally:
                release.set()
                result = await task
            assert result["emergency"] and not result["running"]
            assert account.calls["place"] == 18
        finally:
            await s.close()

    asyncio.run(run())


def test_resume_uses_reconciled_revision_without_adopting_a_later_halt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path))
        sync, call = s.gateway.synchronize, s.owner.call
        reconciled: int | None = None

        async def synchronize() -> dict[str, Any]:
            nonlocal reconciled
            status = await sync()
            reconciled = status["sequence"]
            return status

        async def checked(request: dict[str, Any]) -> Any:
            if request["type"] == "cursor" and reconciled is not None and not s.last_input:
                # A second cursor read used to adopt an intervening emergency
                # commit, letting an older resume request clear the halt.
                halt(s)
                await s._poll_control()
            if request["type"] == "resume":
                assert request["expected_sequence"] == reconciled and not s.last_input
            return await call(request)

        try:
            with monkeypatch.context() as patch:
                patch.setattr(s.gateway, "synchronize", synchronize)
                patch.setattr(s.owner, "call", checked)
                result = await s.control("resume", "test", "verified", confirmed=True)
            assert reconciled is not None and result["sequence"] == reconciled + 1
            assert result["running"] and not s.last_input
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("cancellations", [1, 2])
def test_cancel_save_while_stopping_serializes_the_final_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancellations: int
) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path))
        s.accounts["demo"].reconnect()
        s.stop.set()
        entered, release, writers = block_preparation(monkeypatch)
        save = asyncio.create_task(s._save_accounts())
        try:
            async with asyncio.timeout(5):
                await entered.wait()
                for _ in range(cancellations):
                    save.cancel()
                    await asyncio.sleep(0)  # A second cancellation can interrupt the final join.
                closing = asyncio.create_task(s.close())
                await asyncio.sleep(0)
                assert s._save_lock.locked() and not writers
        finally:
            release.set()
            await s.close()
        await closing
        with pytest.raises(asyncio.CancelledError):
            await save
        assert writers and len(set(writers)) == 1
        image = read_snapshot(s.workspace, "venue.bin")
        assert image["venues"]["demo"]["revision"] == s.accounts["demo"].revision
        assert read_snapshot(s.workspace, "monitor.bin")["stopping"]

    asyncio.run(run())


def test_cancel_and_close_keep_detached_snapshot_on_single_owner_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        owner = Owner(tmp_path / "state", cfg)
        run_id = (await owner.call({"type": "status"}))["run_id"]
        workspace = tmp_path / "work"
        writer = await asyncio.get_running_loop().run_in_executor(
            owner._worker, threading.get_ident
        )
        venues: dict[str, Any] = {
            "demo": {
                "orders": {"o": {"filled": "1"}},
                "trades": [{"fees": [{"cost": "0.1"}]}],
                "books": {"A/USDT": {"bids": [["99", "1"]]}},
            }
        }
        expected = copy.deepcopy(venues)
        entered, release, writers = block_preparation(monkeypatch)
        save = asyncio.create_task(owner.save_paper_accounts(workspace, run_id, venues))
        try:
            async with asyncio.timeout(5):
                await entered.wait()
                venues["demo"]["orders"]["o"]["filled"] = "2"
                venues["demo"]["trades"][0]["fees"][0]["cost"] = "9"
                venues["demo"]["books"]["A/USDT"]["bids"][0][0] = "101"
                with pytest.raises(LiveError, match="busy"):
                    await owner.save_paper_accounts(workspace, run_id, venues)
                save.cancel()
                closing = asyncio.create_task(owner.close())
                await asyncio.sleep(0)
                assert not closing.done() and not writers
                with pytest.raises(LiveError, match="already owned"):
                    Owner(tmp_path / "other-state", cfg)
        finally:
            release.set()
            await owner.close()
        await closing
        with pytest.raises(asyncio.CancelledError):
            await save
        assert writers == [writer]
        assert read_snapshot(workspace, "venue.bin") == {
            "run_id": run_id,
            "venues": expected,
            "digest": identity(expected),
        }

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["prepare", "publish"])
def test_failed_save_preserves_previous_image_and_blocks_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path))
        try:
            s.accounts["demo"].reconnect()
            old = read_snapshot(s.workspace, "venue.bin")
            previous = s._saved

            def fail() -> None:
                raise OSError("injected failure")

            def prepare(*args: Any, **kwargs: Any) -> Callable[[], None]:
                if stage == "prepare":
                    fail()
                return fail

            with monkeypatch.context() as patch:
                patch.setattr(owner_module, "prepare_venues", prepare)
                with pytest.raises(OSError, match="injected failure"):
                    await s.control("resume", "test", "save failed", confirmed=True)
            assert not (await s.owner.call({"type": "status"}))["running"]
            assert s._saved == previous and read_snapshot(s.workspace, "venue.bin") == old
            await s._save_accounts()
            assert s._saved != previous
        finally:
            await s.close()

    asyncio.run(run())


def test_paper_history_reuse_follows_fills_and_successful_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        now = NOW
        s = await service(tmp_path, cfg, lambda: now)
        try:
            a = await launch(s)
            parts = s.owner._history_parts["demo"]
            symbol = next(iter(a.orders.values()))["symbol"]
            now += 1
            a.book(
                dict(
                    market="demo:" + symbol,
                    bid="99.99",
                    ask="100.01",
                    observed_ms=now,
                    bids=[["99.99", "20"]],
                    asks=[["100.01", "20"]],
                )
            )
            await s._save_accounts()
            assert s.owner._history_parts["demo"] is parts
            saved = read_snapshot(s.workspace, "venue.bin")
            row = saved["venues"]["demo"]
            assert row["books"][symbol]["at"] == now and row["orders"] == a.orders
            assert row["trades"] == []
            cid = next(k for k, v in a.orders.items() if v["price"] == "100")
            a.match(cid, now, amount="0.5")

            def blocked(*args: Any, **kwargs: Any) -> Callable[[], None]:
                prepare_venues(*args, **kwargs)

                def fail() -> None:
                    raise OSError("injected after encode")

                return fail

            with monkeypatch.context() as patch:
                patch.setattr(owner_module, "prepare_venues", blocked)
                with pytest.raises(OSError, match="injected after encode"):
                    await s._save_accounts()
            assert s.owner._history_parts["demo"] is parts
            assert read_snapshot(s.workspace, "venue.bin") == saved
            await s._save_accounts()
            assert s.owner._history_parts["demo"] != parts
            saved = read_snapshot(s.workspace, "venue.bin")
            row = saved["venues"]["demo"]
            assert row["orders"] == a.orders and row["trades"] == a.trades
            assert saved["digest"] == identity(saved["venues"])
        finally:
            await s.close()
        recovered = await service(tmp_path, cfg, lambda: now)
        try:
            assert recovered.accounts["demo"].trades == row["trades"]
            assert not recovered.status["recovery_hold"] and not recovered.status["running"]
            assert recovered.status["markets"][0]["owned"] == "0.5"
        finally:
            await recovered.close()

    asyncio.run(run())


def test_cold_snapshot_workers_preserve_exact_bytes_per_venue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        monkeypatch.setattr(os, "sched_getaffinity", lambda pid: {0, 1})
        venues = ("beta", "alpha")
        rows: dict[str, Any] = {
            k: dict(
                account="mock-" + k,
                orders={str(i): dict(amount="0.100", id=i) for i in range(512)},
                trades=[],
                books={},
            )
            for k in venues
        }
        revisions = dict.fromkeys(venues, 1)
        writer = Owner(tmp_path / "state", settings(tmp_path, venues))
        work = tmp_path / "work"
        workers = writer._runtime._market_calculations

        async def save() -> None:
            await writer.save_paper_accounts(work, "run", rows, financial_revisions=revisions)
            image = dict(run_id="run", digest=identity(rows), venues=rows)
            assert (work / "venue.bin").read_bytes() == encode(image)
            assert read_snapshot(work, "venue.bin") == image

        try:
            assert not workers.warm
            await save()
            assert workers.warm
            parts = writer._history_parts
            rows["alpha"]["orders"]["0"]["amount"] = "0.2"
            revisions["alpha"] += 1
            rows["beta"]["books"] = {"PAIR/USDT": dict(at=NOW)}
            await save()
            assert writer._history_parts["beta"] is parts["beta"]
            assert writer._history_parts["alpha"] != parts["alpha"]
        finally:
            await writer.close()
        assert not workers.warm

    asyncio.run(run())


def test_same_revision_edits_and_ordering_keep_exact_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from grid.live import store

    async def run() -> None:
        writer = Owner(tmp_path / "state", settings(tmp_path))
        work = tmp_path / "snap"
        orders = {
            cid: dict(id=cid, clientOrderId=cid, status="closed", at=1) for cid in ("z", "a", "m")
        }
        trades = [
            dict(id=str(i), order=cid, fees=[dict(cost="0.01")]) for i, cid in enumerate(orders)
        ]
        rows: dict[str, Any] = {
            "demo": dict(
                account="demo",
                orders=orders,
                trades=trades,
                books={},
                revision=1,
                connected=True,
                total={"USDT": "100"},
            )
        }
        counts = []
        original = store._encode_rows

        def track(batch: list[Any]) -> list[bytes]:
            counts.append(len(batch))
            return original(batch)

        monkeypatch.setattr(store, "_encode_rows", track)

        async def save(run: str = "run") -> None:
            await writer.save_paper_accounts(work, run, rows, financial_revisions={"demo": 1})
            image = dict(run_id=run, venues=rows, digest=identity(rows))
            assert (work / "venue.bin").read_bytes() == encode(image)

        try:
            await save()
            assert counts == [6]
            rows["demo"]["books"] = {"A/USDT": {"at": NOW}}
            await save()
            assert counts == [6]
            rows["demo"]["trades"][0]["fees"][0]["cost"] = "0.02"
            await save()
            assert counts == [6, 1]
            # Mutations comparing equal in Python can have distinct wire tags.
            rows["demo"]["orders"]["m"]["at"] = True
            await save()
            assert counts == [6, 1, 1]
            del orders["a"]
            trades.reverse()
            trades.append(copy.deepcopy(trades[0]))
            await save()
            assert counts == [6, 1, 1]
            await save("second")
            assert counts == [6, 1, 1, 5]
            rows["demo"]["orders"]["z"]["at"] = store.SignedInt(1)
            await save("second")
            assert not writer._history_parts
        finally:
            await writer.close()

    asyncio.run(run())


def test_cached_incomplete_row_cannot_enter_expanded_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from grid.live import store

    async def run() -> None:
        writer = Owner(tmp_path / "state", settings(tmp_path))
        work = tmp_path / "snap"
        rows: dict[str, Any] = {
            "demo": dict(
                account="demo",
                orders={"id": dict(id="id", clientOrderId="id")},
                trades=[],
                books={},
                revision=1,
                connected=True,
                total={"USDT": "100"},
            )
        }

        async def save() -> None:
            await writer.save_paper_accounts(work, "test", rows, financial_revisions={"demo": 1})

        try:
            with monkeypatch.context() as patch:
                patch.setattr(store, "RECORD_LIMIT", 512)
                await save()
                before = (work / "venue.bin").read_bytes()
                prior = writer._history_parts
                rows["demo"]["books"] = {"A/USDT": "x" * 315}
                with pytest.raises(store.StoreError, match="account record bound"):
                    await save()
                assert writer._history_parts is prior
                assert (work / "venue.bin").read_bytes() == before
                assert read_snapshot(work, "venue.bin")["venues"]["demo"]["books"] == {}
                rows["demo"]["orders"]["id"]["status"] = "closed"
                await save()
                assert read_snapshot(work, "venue.bin")["venues"] == rows
        finally:
            await writer.close()

    asyncio.run(run())
