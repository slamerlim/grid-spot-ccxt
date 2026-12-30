"""Priority withdrawal exercises with real owner commits and invented accounts."""

from __future__ import annotations

import asyncio
import copy
import os
import time
from collections import Counter
from pathlib import Path
from threading import Event
from typing import Any

import pytest

from grid.exchange.spot import AccountRead, CCXTSpotTransport
from grid.live import engine
from grid.live.execution import BatchError
from grid.live.owner import LiveError, Owner
from grid.live.store import Store, publish, read_snapshot, restore
from grid.live.supervisor import PaperSupervisor
from tests.live.test_mr_c02_config import configuration as c02_configuration
from tests.live.test_mr_paper import bars
from tests.live.test_supervision import VENUES, facts, launch, service, settings
from tests.native.test_runtime import NOW


def halt(s: PaperSupervisor) -> None:
    publish(
        s.workspace,
        "input.bin",
        dict(
            session=s.session,
            sequence=1,
            events=[],
            control=dict(action="emergency_halt", actor="test", reason="fault", confirmed=True),
        ),
    )


def test_operator_halt_commits_while_the_backup_is_verified(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path))
        try:
            await launch(s)
            entered = asyncio.Event()
            release = Event()
            loop = asyncio.get_running_loop()
            verify = Store.verify

            def delayed(directory: Path, required: bool = False) -> dict[str, Any]:
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(5)
                return verify(directory, required)

            with monkeypatch.context() as patch:
                patch.setattr(Store, "verify", staticmethod(delayed))
                backup = asyncio.create_task(s.backup())
                try:
                    async with asyncio.timeout(3):
                        await entered.wait()
                        halt(s)
                        while not s.status["emergency"]:
                            await asyncio.sleep(0.005)
                    stopped = s.status["sequence"]
                    assert not backup.done() and not s.status["running"]
                    assert s.status["working_orders"] == 18
                finally:
                    release.set()
                    await asyncio.gather(backup, return_exceptions=True)
                result = backup.result()
            assert s.backup_path is not None and result["sequence"] < stopped
            assert s.status["sequence"] == stopped + 1
            assert verify(s.backup_path, True) == result
            assert (
                (tmp_path / "state/transactions.bin")
                .read_bytes()
                .startswith((s.backup_path / "transactions.bin").read_bytes())
            )
            assert (await s.step())["working_orders"] == 0
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("phase", ["copy", "verify"])
def test_periodic_backup_allows_emergency_cancels_and_preserves_settlement_revision(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, phase: str
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("gate", "xt"))
        s = await service(tmp_path, cfg)
        release = Event()
        try:
            await s.feed(facts(cfg, 0, "AAA") + facts(cfg, 1, "BBB"))
            await s.control("resume", "operator", "fixture", confirmed=True)
            assert (await s.step())["working_orders"] == 36
            assert s._last_backup is not None
            s._last_backup -= s.limits["backup_interval_ms"]
            gate, xt = s.accounts["gate"], s.accounts["xt"]
            entered, verified = asyncio.Event(), asyncio.Event()
            settling, continue_read = asyncio.Event(), asyncio.Event()
            loop = asyncio.get_running_loop()
            verify = Store.verify
            sync = os.fsync
            snapshot = gate.snapshot

            def block() -> None:
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(5)

            def sync_copy(fd: int) -> None:
                path = Path(os.readlink(f"/proc/self/fd/{fd}"))
                if (
                    path.name == "transactions.bin"
                    and path.is_relative_to(s.workspace / "backups")
                    and not release.is_set()
                ):
                    block()
                sync(fd)

            def observe_verify(directory: Path, required: bool = False) -> dict[str, Any]:
                if phase == "verify":
                    block()
                result = verify(directory, required)
                loop.call_soon_threadsafe(verified.set)
                return result

            async def observe() -> dict[str, Any]:
                if gate.calls["cancel"] == 18:
                    settling.set()
                    await continue_read.wait()
                return await snapshot()

            with monkeypatch.context() as patch:
                patch.setattr(Store, "verify", staticmethod(observe_verify))
                if phase == "copy":
                    patch.setattr(os, "fsync", sync_copy)
                patch.setattr(gate, "snapshot", observe)
                active = asyncio.create_task(s.step())
                try:
                    async with asyncio.timeout(3):
                        await entered.wait()
                        await asyncio.shield(active)
                        prefix = (tmp_path / "state" / "transactions.bin").read_bytes()
                        xt.disconnect()
                        halt(s)
                        active = asyncio.create_task(s.step())
                        await settling.wait()
                        assert gate.calls["cancel"] == 18 and not xt.calls["cancel"]
                        assert not verified.is_set()
                        before = (await s.owner.call({"type": "cursor"}))["sequence"]
                        release.set()
                        await verified.wait()
                        # The successful audit cannot advance the account read's revision.
                        assert (await s.owner.call({"type": "cursor"}))["sequence"] == before
                finally:
                    release.set()
                    continue_read.set()
                    await asyncio.gather(active, return_exceptions=True)
                status = active.result()
                await s._collect_periodic_backup(wait=True)
            assert status["emergency"] and not status["running"] and status["recovery_hold"]
            assert status["working_orders"] == 18 and status["reconciled_venues"] == ["gate"]
            assert s.backup_path is not None and verify(s.backup_path, True)["backup_verified"]
            assert (s.backup_path / "transactions.bin").read_bytes() == prefix
            assert gate.calls["cancel"] == 18 and not xt.calls["cancel"]
        finally:
            release.set()
            await s.close()

    asyncio.run(run())


def test_periodic_backup_keeps_reading_books_and_settling_fills(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def run() -> None:
        now = NOW
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg, clock=lambda: now)
        release = Event()
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        verify = Store.verify

        def blocked(directory: Path, required: bool = False) -> dict[str, Any]:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return verify(directory, required)

        try:
            account = await launch(s)
            seed = next(o for o in account.orders.values() if o["price"] == "100")
            assert s._last_backup is not None
            prior_backup = s.backup_path
            s._last_backup -= s.limits["backup_interval_ms"]
            with monkeypatch.context() as patch:
                patch.setattr(Store, "verify", staticmethod(blocked))
                active = asyncio.create_task(s.step())
                try:
                    async with asyncio.timeout(3):
                        await entered.wait()
                        await asyncio.shield(active)
                        now += 1
                        publish(
                            s.workspace,
                            "input.bin",
                            dict(
                                session=s.session,
                                sequence=1,
                                events=[
                                    dict(facts(cfg)[-1], observed_ms=now),
                                    dict(
                                        type="match",
                                        venue="demo",
                                        client_id=seed["clientOrderId"],
                                        execution=dict(timestamp=now, amount="1"),
                                    ),
                                ],
                            ),
                        )
                        status = await s.step()
                        assert status["running"] and not status["recovery_hold"]
                        assert status["markets"][0]["book_ms"] == now
                        assert status["markets"][0]["owned"] == "1"
                        assert [
                            o["amount"] for o in account.orders.values() if o["side"] == "sell"
                        ] == ["1"]
                        assert s.backup_path == prior_backup
                finally:
                    release.set()
                    await asyncio.gather(active, return_exceptions=True)
            pending = s._periodic_backup
            assert pending is not None
            _, _, boundary = pending
            async with asyncio.timeout(3):
                while not boundary.ready:
                    await asyncio.sleep(0.005)
            await s.step()
            assert s.backup_path is not None and s.backup_path != prior_backup
            assert verify(s.backup_path, True)["backup_verified"]
        finally:
            release.set()
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("phase", ["account_read", "backup"])
def test_reboot_exposes_control_session_and_services_emergency_while_held(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, phase: str
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("gate", "xt"))

        def supervisor() -> PaperSupervisor:
            return PaperSupervisor(
                Owner(tmp_path / "state", cfg),
                tmp_path / "work",
                resume_after_reboot=True,
                clock=lambda: NOW,
            )

        first = supervisor()
        try:
            await first.start()
            await first.feed(facts(cfg, 0, "AAA") + facts(cfg, 1, "BBB"))
            await first.control("resume", "operator", "arm reboot", confirmed=True)
            assert (await first.step())["working_orders"] == 36
        finally:
            await first.close()

        restarted = supervisor()
        gate, xt = restarted.accounts.values()
        entered, read_release = asyncio.Event(), asyncio.Event()
        backup_release = Event()
        loop = asyncio.get_running_loop()
        verify = Store.verify
        snapshot = xt.snapshot

        def delayed(directory: Path, required: bool = False) -> dict[str, Any]:
            loop.call_soon_threadsafe(entered.set)
            assert backup_release.wait(5)
            return verify(directory, required)

        async def read() -> dict[str, Any]:
            entered.set()
            await read_release.wait()
            return await snapshot()

        try:
            with monkeypatch.context() as patch:
                if phase == "backup":
                    patch.setattr(Store, "verify", staticmethod(delayed))
                else:
                    patch.setattr(xt, "snapshot", read)
                boot = asyncio.create_task(restarted.start())
                try:
                    async with asyncio.timeout(4):
                        await entered.wait()
                        monitor = read_snapshot(restarted.workspace, "monitor.bin")
                        assert monitor["session"] == restarted.session
                        assert monitor["session"] != first.session
                        assert (
                            monitor["status"]["recovery_hold"] and not monitor["status"]["running"]
                        )
                        xt.disconnect()
                        halt(restarted)
                        while gate.calls["cancel"] < 18:
                            await asyncio.sleep(0.005)
                        assert not boot.done() and restarted.last_input == 1
                        assert not xt.calls.get("cancel")
                        assert not any(a.calls["place"] for a in restarted.accounts.values())
                finally:
                    read_release.set()
                    backup_release.set()
                    await asyncio.gather(boot, return_exceptions=True)
                status = boot.result()
            assert status["emergency"] and status["recovery_hold"]
            assert not status["running"] and not status.get("restart_armed")
            assert gate.calls["cancel"] == 18 and not xt.calls.get("cancel")
            assert restarted.backup_path is not None
            assert verify(restarted.backup_path, True)["backup_verified"]
            xt.reconnect()
            final = await restarted.step()
            assert final["emergency"] and not final["running"] and not final["working_orders"]
            assert gate.calls["cancel"] == xt.calls.get("cancel") == 18
            assert not any(a.calls["place"] for a in restarted.accounts.values())
        finally:
            await restarted.close()

    asyncio.run(run())


@pytest.mark.parametrize("staggered", [False, True])
def test_reboot_continues_a_durable_emergency_with_a_blocked_private_peer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, staggered: bool
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, VENUES)
        cfg["supervision"]["account_age_ms"] = 1000
        journal = tmp_path / "state" / "transactions.bin"
        origin = time.monotonic_ns()

        def supervisor() -> PaperSupervisor:
            active = PaperSupervisor(
                Owner(journal.parent, cfg),
                tmp_path / "work",
                resume_after_reboot=True,
                clock=lambda: NOW + (time.monotonic_ns() - origin) // 1_000_000,
            )
            active.gateway.timeout_seconds = 0.2
            return active

        first = supervisor()
        try:
            await first.start()
            await first.feed(
                [event for i in range(len(VENUES)) for event in facts(cfg, i, f"MOCK{i}")]
            )
            await first.control("resume", "test", "seed invented orders", confirmed=True)
            assert (await first.step())["working_orders"] == 126
            halted = await first.control("emergency_halt", "test", "persist halt", confirmed=True)
            assert halted["emergency"] and not halted.get("restart_armed")
            expected = {
                (v, order["id"])
                for v, account in first.accounts.items()
                if v != "xt"
                for order in account.orders.values()
            }
            assert len(expected) == 108
        finally:
            await first.close()
        prior = journal.read_bytes()
        sends: list[tuple[str, str]] = []

        async def reopen() -> Path:
            stagger = staggered and not sends
            worker = supervisor()
            xt = worker.accounts["xt"]
            reader = CCXTSpotTransport("xt", xt.account, mock_responses=[])
            waiting = asyncio.Event()
            gate_release = asyncio.Event()
            gate_snapshot = worker.accounts["gate"].snapshot

            async def blocked_balance(*args: Any, **kwargs: Any) -> dict[str, Any]:
                waiting.set()
                await asyncio.Event().wait()
                raise AssertionError("blocked fixture returned a wallet")

            async def late_snapshot() -> dict[str, Any]:
                await gate_release.wait()
                return await gate_snapshot()

            try:
                with monkeypatch.context() as patch:
                    patch.setattr(reader, "balances", blocked_balance)
                    await worker.watch_account(reader, {"MOCK3/USDT": "mock3_usdt"})
                    if stagger:
                        patch.setattr(worker.accounts["gate"], "snapshot", late_snapshot)
                    for venue, account in worker.accounts.items():
                        cancel = account.cancel

                        async def observed(
                            command: dict[str, Any], v: str = venue, send: Any = cancel
                        ) -> dict[str, Any]:
                            sends.append((v, command["external_id"]))
                            row: dict[str, Any] = await send(command)
                            return row

                        patch.setattr(account, "cancel", observed)
                    status = await worker.start()
                    assert waiting.is_set()
                    if stagger:
                        assert status["working_orders"] == 36 and not status["attempted_commands"]
                        assert len(sends) == 90 and all(v != "gate" for v, _ in sends)
                        gate_release.set()
                        status = await worker.step()
                    assert status["emergency"] and status["recovery_hold"] and not status["running"]
                    assert status["working_orders"] == 18 and not status["attempted_commands"]
                    assert all(c["venue"] == "xt" for c in status["commands"].values())
                    assert not any(account.calls["place"] for account in worker.accounts.values())
                    assert set(sends) == expected and len(sends) == len(expected)
            finally:
                await worker.close()
            assert worker.backup_path is not None
            return worker.backup_path

        await reopen()
        backup = await reopen()
        assert restore(backup, tmp_path / "copy")["backup_verified"]
        preserved = (tmp_path / "copy" / "transactions.bin").read_bytes()
        assert preserved == (backup / "transactions.bin").read_bytes()
        assert preserved.startswith(prior) and journal.read_bytes().startswith(preserved)

    asyncio.run(run())


def test_revoked_emergency_admission_keeps_the_healthy_venue_proof(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("xt", "gate"))
        s = await service(tmp_path, cfg)
        xt, gate = s.accounts.values()
        revoked = asyncio.Event()
        try:
            await s.feed(facts(cfg, 0, "AAA") + facts(cfg, 1, "BBB"))
            await s.control("resume", "operator", "fixture", confirmed=True)
            assert (await s.step())["working_orders"] == 36
            status = await s.control("emergency_halt", "operator", "withdraw", confirmed=True)
            dispatch = s.owner.call
            prepare = gate.prepare

            async def gate_after_xt(command: dict[str, Any]) -> None:
                await revoked.wait()
                await prepare(command)

            async def attempt(request: dict[str, Any]) -> Any:
                if request["type"] == "attempt_batch" and not revoked.is_set():
                    assert all(status["commands"][cid]["venue"] == "xt" for cid in request["ids"])
                    xt.disconnect()
                    held = await dispatch({"type": "account_hold", "changed": ["xt"]})
                    assert held["reconciled_venues"] == ["gate"]
                    try:
                        return await dispatch(request)
                    finally:
                        revoked.set()
                return await dispatch(request)

            with monkeypatch.context() as patch:
                patch.setattr(gate, "prepare", gate_after_xt)
                patch.setattr(s.owner, "call", attempt)
                await s.gateway._withdraw(status, set())
            assert revoked.is_set() and not xt.calls["cancel"] and gate.calls["cancel"] == 18
            held = await s.owner.call({"type": "status"})
            assert held["recovery_hold"] and held["reconciled_venues"] == ["gate"]
            xt.reconnect()
            recovered = await s.step()
            assert recovered["emergency"] and not recovered["running"]
            assert (
                not recovered["working_orders"] and xt.calls["cancel"] == gate.calls["cancel"] == 18
            )
        finally:
            revoked.set()
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "action", ["emergency_halt", "cancel_buys", "pause_buys", "pause", "shutdown"]
)
def test_priority_control_and_tick_share_an_exact_durable_revision(
    tmp_path: Path, action: str
) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path))
        confirmed = action not in {"pause", "shutdown"}
        try:
            account = await launch(s)
            # A separate cursor request previously let this ordinary tick
            # invalidate the stop and poison the writer with 18 orders open.
            stopped: dict[str, Any]
            s._wake.clear()
            stopped, _ = await asyncio.gather(
                s.control(action, "operator", "concurrent tick", confirmed=confirmed), s.step()
            )
            assert s.stop.is_set() == (action == "shutdown")
            assert stopped["emergency"] == (action == "emergency_halt")
            assert stopped["buy_paused"] == confirmed
            assert stopped["running"] == (action in {"pause_buys", "cancel_buys"})
            withdrawn = 18 if action in {"emergency_halt", "cancel_buys"} else 0
            current = await s.owner.call({"type": "status"})
            if withdrawn and current["working_orders"]:
                # The racing tick can finish before the caller receives its
                # halt. Dispatch still wakes as soon as the writer hands off.
                assert s._wake.is_set()
                current = await s.step()
            assert current["working_orders"] == 18 - withdrawn
            assert account.calls["cancel"] == withdrawn and account.calls["place"] == 18
        finally:
            await s.close()

        records: list[dict[str, Any]] = []
        with Store(tmp_path / "state") as journal:
            journal.replay(records.append)
        assert records[stopped["sequence"] - 1]["input"] == dict(
            type="control" if confirmed else "pause",
            action="pause" if action == "shutdown" else action,
            actor="operator",
            reason="concurrent tick",
            confirmed=confirmed,
            market=None,
            expected_sequence=stopped["sequence"] - 1,
        )

    asyncio.run(run())


def test_cancelled_control_caller_still_hands_off_durable_emergency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path))
        committed, release = asyncio.Event(), asyncio.Event()
        task: asyncio.Task[dict[str, Any]] | None = None
        call = s.owner.call

        async def delayed_receipt(request: dict[str, Any]) -> Any:
            receipt = await call(request)
            # Hold the response after the sole writer made the halt durable.
            if isinstance(receipt, tuple) and receipt[1]["emergency"]:
                committed.set()
                await release.wait()
            return receipt

        try:
            account = await launch(s)
            monkeypatch.setattr(s.owner, "call", delayed_receipt)
            task = asyncio.create_task(
                s.control("emergency_halt", "operator", "request disconnected", confirmed=True)
            )
            async with asyncio.timeout(3):
                await committed.wait()
                task.cancel()
                await asyncio.sleep(0)
                assert not task.done() and s._priority_controls == 1
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert s.status["emergency"] and s.gateway._emergency_requested
            status = await s.step()
            assert status["emergency"] and not status["working_orders"]
            assert account.calls["cancel"] == 18
        finally:
            release.set()
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("intervening", [False, True])
def test_stop_only_advances_a_staged_account_read_from_its_own_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, intervening: bool
) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path))
        try:
            account = await launch(s)
            account.match(next(iter(account.orders)), NOW - 1)
            read = account.snapshot

            async def paused() -> dict[str, Any]:
                result = await read()
                if intervening:
                    await s.owner.call(dict(type="audit", event="unrelated write"))
                await s.control("pause", "operator", "during account read")
                return result

            with monkeypatch.context() as patch:
                patch.setattr(account, "snapshot", paused)
                status = await s.gateway.synchronize()
            assert not status["running"] and status["recovery_hold"] is intervening
            assert status["markets"][0]["owned"] == ("0" if intervening else "1")
            fresh = await s.gateway.synchronize()
            assert not fresh["recovery_hold"] and fresh["markets"][0]["owned"] == "1"
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "change",
    [
        dict(run_id="wrong"),
        dict(expected_sequence=1),
        dict(action="resume"),
        dict(action="retire"),
        dict(confirmed=False),
        dict(type="control", expected_sequence=0),
        dict(type="pause", action="pause", expected_sequence=0),
    ],
)
def test_supervisor_priority_cannot_override_external_control_guards(
    tmp_path: Path, change: dict[str, Any]
) -> None:
    async def run() -> None:
        owner = Owner(tmp_path / "state", settings(tmp_path))
        try:
            status = await owner.call({"type": "status"})
            request = dict(
                type="supervisor_priority",
                action="emergency_halt",
                actor="test",
                reason="invalid stop",
                confirmed=True,
                market=None,
                run_id=status["run_id"],
            )
            request.update(change)
            with pytest.raises(LiveError, match="supervisor stop|confirmed control|stale operator"):
                await owner.call(request)
        finally:
            await owner.close()

    asyncio.run(run())


@pytest.mark.parametrize("slots", [1, 256])
def test_verified_peer_and_specific_open_orders_withdraw_before_exhaustive_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slots: int
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("okx", "htx"))
        s = await service(tmp_path, cfg)
        stalled, healthy = s.accounts.values()
        entered, fresh, settled, release = (asyncio.Event() for _ in range(4))
        peer_canceled = asyncio.Event()
        try:
            await s.feed(facts(cfg) + facts(cfg, 1, "OTHER"))
            await s.control("resume", "test", "setup", confirmed=True)
            initial = await s.step()
            assert initial["working_orders"] == 36
            stalled.disconnect()
            assert (await s.step())["recovery_hold"]
            stalled.reconnect()
            # Return the healthy read first, even with a single shared slot.
            s.gateway.concurrency = slots
            s.gateway.accounts = {healthy.venue: healthy, stalled.venue: stalled}
            first, second, *_ = stalled.orders
            stalled.on_cancel[first] = dict(timestamp=NOW, amount="0.25")
            stalled.lose_reply.add(second)
            read = stalled.snapshot
            open_page = stalled.emergency_open
            peer_cancel = healthy.cancel

            async def snapshot() -> dict[str, Any]:
                if not entered.is_set():
                    entered.set()
                    await asyncio.Event().wait()
                settled.set()
                await release.wait()
                return await read()

            async def prove(symbol: str, raw_id: str) -> dict[str, Any]:
                await fresh.wait()
                return await open_page(symbol, raw_id)

            async def withdraw(cmd: dict[str, Any]) -> dict[str, Any]:
                row = await peer_cancel(cmd)
                if healthy.calls["cancel"] == 18:
                    peer_canceled.set()
                return row

            monkeypatch.setattr(stalled, "snapshot", snapshot)
            monkeypatch.setattr(stalled, "emergency_open", prove)
            monkeypatch.setattr(healthy, "cancel", withdraw)
            async with asyncio.timeout(5):
                active = asyncio.create_task(s.step())
                await entered.wait()
                halt(s)
                await peer_canceled.wait()
                assert s.status["emergency"] and not stalled.calls.get("cancel")
                fresh.set()
                await settled.wait()
                pending = await s.owner.call({"type": "status"})
                assert pending["emergency"] and pending["recovery_hold"] and not pending["running"]
                assert pending["working_orders"] == 36
                assert stalled.calls["cancel"] == 18
                assert pending["attempted_commands"] == 36
                assert [m["reserved_quote"] for m in pending["markets"]] == [
                    m["reserved_quote"] for m in initial["markets"]
                ]
                assert not await s.owner.call(dict(type="ready_commands"))
                release.set()
                done = await active
            assert not done["running"] and not done["recovery_hold"]
            assert not done["working_orders"] and not done["commands"]
            assert sorted(m["owned"] for m in done["markets"]) == ["0", "0.25"]
            assert stalled.calls["cancel"] == healthy.calls["cancel"] == 18
            assert stalled.calls["place"] == healthy.calls["place"] == 18
        finally:
            fresh.set()
            release.set()
            await s.close()
        assert s.backup_path and Store.verify(s.backup_path, True)["backup_verified"]

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["place", "cancel"])
@pytest.mark.parametrize("fault", ["cancelled", "timeout"])
def test_incomplete_preflight_never_admits_its_venue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, fault: str
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("okx", "htx"))
        s = await service(tmp_path, cfg)
        stalled, healthy = s.accounts.values()
        try:
            await s.feed(facts(cfg) + facts(cfg, 1, "OTHER"))
            await s.control("resume", "test", "setup", confirmed=True)
            if kind == "cancel":
                assert (await s.step())["working_orders"] == 36
                await s.control("emergency_halt", "test", "withdraw", confirmed=True)
            else:
                await s.owner.call(dict(type="tick", now_ms=NOW))
            ready = await s.owner.call(dict(type="ready_commands"))
            ids = [c["id"] for c in ready]
            assert len(ids) == 36
            prepare = stalled.prepare
            count = 0

            async def interrupted(cmd: dict[str, Any]) -> None:
                nonlocal count
                count += 1
                if count == 2:
                    if fault == "cancelled":
                        raise asyncio.CancelledError
                    await asyncio.Event().wait()
                await prepare(cmd)

            monkeypatch.setattr(stalled, "prepare", interrupted)
            s.gateway.timeout_seconds = 1
            answers = await s.gateway.dispatch_batch(ids)
            assert count == 2 and [a["id"] for a in answers] == ids
            assert not stalled.calls[kind]
            peer_sent = 18 if kind == "cancel" else 0
            assert healthy.calls[kind] == peer_sent
            assert sum(a["error"] == "SDKRefused" for a in answers) == 36 - peer_sent
            held = await s.owner.call(dict(type="status"))
            assert held["recovery_hold"] and not held["attempted_commands"]
            assert held["working_orders"] == len(held["commands"]) == 36 - peer_sent
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("cancel_caller", [True, False])
def test_blocked_preflight_does_not_delay_verified_peer_cancellations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel_caller: bool
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("okx", "htx"))
        s = await service(tmp_path, cfg)
        stalled, healthy = s.accounts.values()
        entered, release, sent = (asyncio.Event() for _ in range(3))
        try:
            await s.feed(facts(cfg) + facts(cfg, 1, "OTHER"))
            await s.control("resume", "test", "setup", confirmed=True)
            assert (await s.step())["working_orders"] == 36
            await s.control("emergency_halt", "test", "withdraw", confirmed=True)
            ready = await s.owner.call(dict(type="ready_commands"))
            ids = [c["id"] for c in ready]
            prepare, cancel = stalled.prepare, healthy.cancel
            s.gateway.concurrency = 1

            async def wait_for_release(cmd: dict[str, Any]) -> None:
                entered.set()
                await release.wait()
                await prepare(cmd)

            async def withdraw(cmd: dict[str, Any]) -> dict[str, Any]:
                row = await cancel(cmd)
                if healthy.calls["cancel"] == 18:
                    sent.set()
                return row

            monkeypatch.setattr(stalled, "prepare", wait_for_release)
            monkeypatch.setattr(healthy, "cancel", withdraw)
            async with asyncio.timeout(5):
                active = asyncio.create_task(s.gateway.dispatch_batch(ids))
                await entered.wait()
                if cancel_caller:
                    active.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await active
                await sent.wait()
                with pytest.raises(BatchError):
                    await s.gateway.synchronize()
                pending = await s.owner.call(dict(type="status"))
                assert not stalled.calls.get("cancel")
                assert pending["attempted_commands"] == 18 and pending["working_orders"] == 36
                release.set()
                if cancel_caller:
                    await s.gateway.close()
                else:
                    receipts = await active
                    assert [a["id"] for a in receipts] == ids
                    assert all(a["outcome"] == "reconciled" for a in receipts)
            done = await s.owner.call(dict(type="status"))
            assert not done["working_orders"] and not done["commands"] and done["emergency"]
            assert healthy.calls["cancel"] == stalled.calls["cancel"] == 18
        finally:
            release.set()
            await s.close()

    asyncio.run(run())


def test_failed_durable_attempt_stops_a_later_preflight_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("okx", "htx"))
        s = await service(tmp_path, cfg)
        first, waiting = s.accounts.values()
        failed = asyncio.Event()
        try:
            await s.feed(facts(cfg) + facts(cfg, 1, "OTHER"))
            await s.control("resume", "test", "setup", confirmed=True)
            assert (await s.step())["working_orders"] == 36
            await s.control("emergency_halt", "test", "withdraw", confirmed=True)
            ready = await s.owner.call(dict(type="ready_commands"))
            call, prepare = s.owner.call, waiting.prepare

            async def delayed(cmd: dict[str, Any]) -> None:
                await failed.wait()
                await prepare(cmd)

            async def failure(request: dict[str, Any]) -> Any:
                if request["type"] == "attempt_batch" and not failed.is_set():
                    failed.set()
                    raise LiveError("durable attempt failed")
                return await call(request)

            monkeypatch.setattr(waiting, "prepare", delayed)
            monkeypatch.setattr(s.owner, "call", failure)
            async with asyncio.timeout(5):
                with pytest.raises((BatchError, LiveError)):
                    await s.gateway.dispatch_batch([c["id"] for c in ready])
            assert failed.is_set() and not first.calls["cancel"] and not waiting.calls["cancel"]
            assert not (await call(dict(type="status")))["attempted_commands"]
            with pytest.raises(BatchError):
                await s.gateway.dispatch_batch([ready[0]["id"]])
        finally:
            failed.set()
            with pytest.raises((BatchError, LiveError)):
                await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("fault", ["changed_page", "fixture", "read_exception", "read_cancelled"])
def test_unproven_order_read_cannot_send_or_block_a_verified_peer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("okx", "htx"))
        s = await service(tmp_path, cfg)
        stalled, healthy = s.accounts.values()
        entered = asyncio.Event()
        fixture = CCXTSpotTransport("okx", stalled.account, mock_responses=[{}])
        try:
            await s.feed(facts(cfg) + facts(cfg, 1, "OTHER"))
            await s.control("resume", "test", "setup", confirmed=True)
            assert (await s.step())["working_orders"] == 36
            page = stalled.emergency_open

            async def blocked() -> dict[str, Any]:
                if not entered.is_set():
                    entered.set()
                    await asyncio.Event().wait()
                raise ConnectionError("unavailable during settlement")

            async def faulty_page(symbol: str, raw_id: str) -> dict[str, Any]:
                if fault == "read_exception":
                    raise TimeoutError("open order read failed")
                if fault == "read_cancelled":
                    raise asyncio.CancelledError
                observed = await page(symbol, raw_id)
                observed["rows"][0]["price"] = "0.1"
                return observed

            if fault == "fixture":
                stalled.use_mock_read(
                    AccountRead(
                        fixture, {"COIN/USDT": "COIN-USDT"}, revision=lambda: stalled.revision
                    )
                )
                with pytest.raises(ConnectionError):
                    await page("COIN/USDT", "COIN-USDT")
            monkeypatch.setattr(stalled, "snapshot", blocked)
            monkeypatch.setattr(stalled, "emergency_open", faulty_page)
            async with asyncio.timeout(5):
                active = asyncio.create_task(s.gateway.synchronize(service_emergency=True))
                await entered.wait()
                halt(s)
                held = await active
            assert held["emergency"] and held["recovery_hold"] and not held["running"]
            assert held["working_orders"] == 18 and not held["attempted_commands"]
            assert {c["venue"] for c in held["commands"].values()} == {"okx"}
            assert not stalled.calls["cancel"] and healthy.calls["cancel"] == 18
            assert not await s.owner.call(dict(type="ready_commands"))
        finally:
            await fixture.close()
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("fault", ["malformed_page", "read_error"])
def test_c02_targeted_withdrawal_isolates_a_failed_market(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("okx", "htx"))
        c02 = c02_configuration()
        cfg.update(schema=c02["schema"], profile=c02["profile"])
        worker = await service(tmp_path, cfg)
        account, peer = worker.accounts.values()
        entered = asyncio.Event()
        queried: list[str] = []
        try:
            listings = []
            for i, asset in ((0, "AAA"), (0, "BBB"), (1, "CCC")):
                item, _, book = facts(cfg, i, asset)
                await worker.feed([item, bars(book["market"]), book])
                listings.append([cfg["venues"][i]["id"], f"{asset}/USDT", asset, "USDT", NOW])
            await worker.feed([dict(type="mr_listings", as_of_ms=NOW, rows=listings)])
            await worker.control("resume", "test", "fund C02", confirmed=True)
            active = await worker.step()
            assert not active["recovery_hold"] and active["selected_count"] == 3
            snapshot, page = account.snapshot, account.emergency_open
            totals = Counter(r["symbol"] for r in account.orders.values())
            assert len(totals) == 2 and all(totals.values())

            async def unavailable() -> dict[str, Any]:
                if not entered.is_set():
                    entered.set()
                    await asyncio.Event().wait()
                raise ConnectionError("exhaustive venue read unavailable")

            async def checked_page(symbol: str, raw_id: str) -> dict[str, Any]:
                queried.append(symbol)
                if len(queried) == 1:
                    if fault == "read_error":
                        raise TimeoutError("targeted market read refused")
                    invalid = await page(symbol, raw_id)
                    invalid["rows"][0]["price"] = "0.1"
                    return invalid
                cid = next(cid for cid, row in account.orders.items() if row["symbol"] == symbol)
                account.on_cancel[cid] = dict(timestamp=NOW - 1, amount="0.25")
                return await page(symbol, raw_id)

            monkeypatch.setattr(account, "snapshot", unavailable)
            monkeypatch.setattr(account, "emergency_open", checked_page)
            async with asyncio.timeout(5):
                syncing = asyncio.create_task(worker.gateway.synchronize(service_emergency=True))
                await entered.wait()
                halt(worker)
                held = await syncing
            assert set(queried) == set(totals)
            failed, checked = queried
            assert held["emergency"] and held["recovery_hold"] and not held["running"]
            assert held["working_orders"] == sum(totals.values())
            assert held["attempted_commands"] == account.calls["cancel"] == totals[checked]
            assert peer.calls["cancel"] == len(peer.orders)
            assert all(
                row["status"] == "open"
                for row in account.orders.values()
                if row["symbol"] == failed
            )
            assert len(account.trades) == 1 and account.trades[0]["symbol"] == checked
            before = next(row for row in held["markets"] if row["market"] == f"okx:{checked}")
            assert before["owned"] == "0"
            assert not await worker.owner.call(dict(type="ready_commands"))

            monkeypatch.setattr(account, "snapshot", snapshot)
            proven = await worker.gateway.synchronize()
            assert proven["working_orders"] == totals[failed] and not proven["attempted_commands"]
            assert proven["emergency"] and not proven["running"] and not proven["recovery_hold"]
            settled = next(row for row in proven["markets"] if row["market"] == f"okx:{checked}")
            assert settled["owned"] == "0.25"
            assert not (await worker.step())["working_orders"]
        finally:
            await worker.close()

    asyncio.run(run())


def test_open_page_proof_only_admits_bound_current_cancels(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg)
        try:
            a = await launch(s)
            await s.control("emergency_halt", "test", "withdraw", confirmed=True)
            status = await s.owner.call({"type": "account_hold"})
            cmd = next(iter(status["commands"].values()))
            page = await a.emergency_open(cmd["symbol"], cmd.get("raw_id", ""))
            row = next(r for r in page["rows"] if r["id"] == cmd["external_id"])

            async def attempt(observed: dict[str, Any]) -> Any:
                return await s.owner.call(
                    dict(type="attempt_batch", ids=[cmd["id"]], emergency_open=observed)
                )

            change: dict[str, Any]
            for change in (
                dict(venue="other"),
                dict(account="other"),
                dict(source="private"),
                dict(observed_ms=NOW - 30001),
                dict(observed_ms=NOW + 30000),
                dict(rows=[row, row]),
                dict(rows=[]),
            ):
                assert not await attempt(dict(page, **change))
            for change in (
                dict(id="wrong"),
                dict(clientOrderId="wrong"),
                dict(price="0.1"),
                dict(type="market"),
                dict(symbol="WRONG/USDT"),
                dict(amount="2"),
                dict(side="sell"),
                dict(status="closed"),
                dict(remaining="0"),
                dict(filled="1"),
                dict(raw_id="wrong"),
            ):
                assert not await attempt(dict(page, rows=[dict(row, **change)]))
            assert not await s.owner.call(dict(type="ready_commands"))
            assert len(await attempt(page)) == 1
            assert not await attempt(page)
            assert not await s.owner.call(dict(type="ready_commands"))
            assert (await s.owner.call(dict(type="send_check", id=cmd["id"])))["allowed"]
        finally:
            await s.close()
        reopened = Owner(tmp_path / "state", cfg)
        try:
            assert not (await reopened.call(dict(type="send_check", id=cmd["id"])))["allowed"]
            assert (await reopened.call(dict(type="status")))["recovery_hold"]
        finally:
            await reopened.close()

    asyncio.run(run())


def test_reconnect_revokes_queued_priority_sends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path))
        try:
            a = await launch(s)
            original, pace = a.snapshot, a.pace
            entered = asyncio.Event()

            async def blocked() -> dict[str, Any]:
                if not entered.is_set():
                    entered.set()
                    await asyncio.Event().wait()
                return await original()

            async def outage(method: str, *, reserve_only: bool = False) -> None:
                await pace(method, reserve_only=reserve_only)
                if method == "cancel":
                    a.disconnect()
                    a.reconnect()

            monkeypatch.setattr(a, "snapshot", blocked)
            monkeypatch.setattr(a, "pace", outage)
            async with asyncio.timeout(5):
                active = asyncio.create_task(s.gateway.synchronize(service_emergency=True))
                await entered.wait()
                halt(s)
                status = await active
            assert a.connection_generation > 0 and a.calls["cancel"] == 0
            assert status["emergency"] and not status["running"] and status["working_orders"] == 18
            assert not status["attempted_commands"]
            monkeypatch.setattr(a, "pace", pace)
            assert not (await s.step())["working_orders"] and a.calls["cancel"] == 18
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("when", ["queued", "paced", "final_check"])
def test_reconnect_revokes_uninvoked_placements(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path))
        try:
            a = s.accounts["demo"]
            await s.feed(facts(s.cfg))
            await s.control("resume", "test", "setup", confirmed=True)
            initial = await s.owner.call(dict(type="tick", now_ms=NOW))
            ids = [c["id"] for c in await s.owner.call(dict(type="ready_commands"))]
            assert len(ids) == 18
            pace, allow = a.pace, s._allow_placement
            paced = False

            def reconnect(stage: str) -> None:
                if when == stage and not a.connection_generation:
                    a.disconnect()
                    a.reconnect()

            async def reserve(
                method: str, *, reserve_only: bool = False, symbol: str | None = None
            ) -> None:
                nonlocal paced
                await pace(method, reserve_only=reserve_only, symbol=symbol)
                if method == "place":
                    paced = True
                    reconnect("paced")

            async def check() -> bool:
                accepted = await allow()
                if paced:
                    reconnect("final_check")
                return accepted

            s.gateway.per_venue = 1
            monkeypatch.setattr(a, "pace", reserve)
            monkeypatch.setattr(a, "allow_placement", check)
            reconnect("queued")
            receipts = await s.gateway.dispatch_batch(ids)
            assert a.connection_generation == 2 and not a.calls["place"]
            assert all(r["outcome"] == "deferred" and r["error"] == "SendRevoked" for r in receipts)
            paused = await s.owner.call(dict(type="status"))
            assert not paused["running"] and not paused["attempted_commands"]
            assert paused["commands"] == initial["commands"] and paused["funds"] == initial["funds"]
            assert not (await s.step())["running"] and not a.calls["place"]
            await s.control("resume", "test", "reconciled", confirmed=True)
            assert (await s.step())["confirmed_open_orders"] == 18
            assert a.calls.get("place") == 18
        finally:
            await s.close()

    asyncio.run(run())


def test_reconnect_revokes_ordinary_cancels_only_for_changed_venue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("alpha", "beta"))
        s = await service(tmp_path, cfg)
        a, peer = s.accounts.values()
        try:
            await s.feed(facts(cfg) + facts(cfg, 1, "OTHER"))
            await s.control("resume", "test", "setup", confirmed=True)
            assert (await s.step())["working_orders"] == 36
            await s.control("emergency_halt", "test", "withdraw", confirmed=True)
            ids = [c["id"] for c in await s.owner.call(dict(type="ready_commands"))]
            pace = a.pace

            async def outage(method: str, *, reserve_only: bool = False) -> None:
                await pace(method, reserve_only=reserve_only)
                if method == "cancel" and not a.connection_generation:
                    a.disconnect()
                    a.reconnect()

            monkeypatch.setattr(a, "pace", outage)
            receipts = await s.gateway.dispatch_batch(ids)
            assert sum(r["error"] == "SendRevoked" for r in receipts) == 18
            assert not a.calls["cancel"] and peer.calls["cancel"] == 18
            paused = await s.owner.call(dict(type="status"))
            assert (
                paused["emergency"] and not paused["running"] and not paused["attempted_commands"]
            )
            assert paused["working_orders"] == 18 and paused["reconciled_venues"] == [
                "alpha",
                "beta",
            ]
            assert not (await s.step())["working_orders"]
            assert a.calls["cancel"] == peer.calls["cancel"] == 18
        finally:
            await s.close()

    asyncio.run(run())


def test_reconnect_after_venue_acceptance_preserves_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path))
        try:
            a = s.accounts["demo"]
            await s.feed(facts(s.cfg))
            await s.control("resume", "test", "setup", confirmed=True)
            await s.owner.call(dict(type="tick", now_ms=NOW))
            ready = await s.owner.call(dict(type="ready_commands"))
            place = a.place

            async def lose_ack(cmd: dict[str, Any]) -> dict[str, Any]:
                await place(cmd)
                a.disconnect()
                a.reconnect()
                raise TimeoutError("lost response")

            with monkeypatch.context() as patch:
                patch.setattr(a, "place", lose_ack)
                receipts = await s.gateway.dispatch_batch([ready[0]["id"]])
            assert a.calls["place"] == 1
            assert receipts[0]["error"] == "TimeoutError" and receipts[0]["outcome"] == "reconciled"
            status = await s.owner.call(dict(type="status"))
            assert status["confirmed_open_orders"] == 1 and not status["attempted_commands"]
            assert (await s.step())["confirmed_open_orders"] == 18
            assert a.calls["place"] == 18 and set(a.orders) == {c["client_id"] for c in ready}
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("control", ["emergency_halt", "cancel_buys"])
def test_mixed_unsent_and_acknowledged_withdrawal(tmp_path: Path, control: str) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg)
        try:
            await s.feed(facts(cfg))
            await s.control("resume", "test", "setup", confirmed=True)
            await s.owner.call(dict(type="tick", now_ms=NOW))
            commands = await s.owner.call(dict(type="ready_commands"))
            sent = commands[::2]
            await s.gateway.dispatch_batch([c["id"] for c in sent])
            before = await s.owner.call(dict(type="status"))
            status = await s.control(control, "test", "withdraw", confirmed=True)
            assert len(status["commands"]) == status["working_orders"] == len(sent) == 9
            assert {c["client_id"] for c in status["commands"].values()} == {
                c["client_id"] for c in sent
            }
            assert all(c["kind"] == "Cancel" for c in status["commands"].values())
            assert before["markets"][0]["reserved_quote"] != status["markets"][0]["reserved_quote"]
            assert not (await s.step())["working_orders"]
            assert s.accounts["demo"].calls["place"] == s.accounts["demo"].calls["cancel"] == 9
        finally:
            await s.close()

    asyncio.run(run())


def test_failed_owned_withdrawal_reopens_before_the_halt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg)
        await launch(s)
        before = await s.owner.call({"type": "status"})
        committed = copy.deepcopy(s.owner._runtime.committed_allocations)
        original = engine._cancel

        def interrupted(state: dict[str, Any], oid: int, commands: list[dict[str, Any]]) -> None:
            original(state, oid, commands)
            if len(commands) == 3:
                raise ValueError("injected withdrawal interruption")

        try:
            monkeypatch.setattr(engine, "_cancel", interrupted)
            with pytest.raises(LiveError, match="injected withdrawal"):
                await s.control("emergency_halt", "test", "drill", confirmed=True)
            assert committed == s.owner._runtime.committed_allocations
            assert not s.accounts["demo"].calls["cancel"]
        finally:
            monkeypatch.setattr(engine, "_cancel", original)
            with pytest.raises(LiveError, match="reopen"):
                await s.close()
        restored = Owner(tmp_path / "state", cfg)
        try:
            recovered = await restored.call({"type": "status"})
            assert recovered["recovery_hold"] and not recovered["running"]
            assert not recovered["emergency"] and not recovered["commands"]
            assert recovered["working_orders"] == before["working_orders"] == 18
            assert recovered["funds"] == before["funds"]
            assert (
                recovered["markets"][0]["reserved_quote"] == before["markets"][0]["reserved_quote"]
            )
        finally:
            await restored.close()

    asyncio.run(run())
