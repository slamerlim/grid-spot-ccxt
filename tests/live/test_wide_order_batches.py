"""Wide invented-account batches preserve ownership and real durability bounds."""

from __future__ import annotations

import asyncio
import copy
import os
import threading
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from grid.live.execution import OfflineBatchGateway
from grid.live.owner import LiveError, Owner
from grid.live.store import Store
from grid.native.connection import SyntheticAccount
from tests.live.test_emergency_recovery import halt
from tests.live.test_fast_acknowledgements import financial
from tests.live.test_order_batches import records
from tests.live.test_supervision import launch, service, settings
from tests.native.test_runtime import config, market, seed, start


async def ready(root: Path) -> tuple[Owner, dict[str, SyntheticAccount], list[dict[str, Any]]]:
    configuration = config(root, 7)
    owner = Owner(root / "state", configuration)
    try:
        bridge: Any = owner
        for i in range(16):
            await seed(bridge, market(configuration, i % 7, f"ASSET{i:02}"))
        await start(bridge)
        commands = sorted(await owner.call({"type": "commands"}), key=lambda c: int(c["id"]))
        assert len(commands) == 288 and all(c["side"] == "buy" for c in commands)
        return owner, {v["id"]: SyntheticAccount() for v in configuration["venues"]}, commands
    except BaseException:
        await owner.close()
        raise


@pytest.mark.parametrize("count", [65, 256])
def test_wide_batch_attempts_sync_limits_receipts_and_reopen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    async def run() -> None:
        owner, accounts, commands = await ready(tmp_path)
        configuration = owner.configuration
        selected = commands[:count]
        ids = [c["id"] for c in selected]
        venue_counts = Counter(c["venue"] for c in selected)
        gateway = (
            OfflineBatchGateway(owner, accounts, concurrency=64, per_venue=16)
            if count == 65
            else OfflineBatchGateway(owner, accounts)
        )
        expected_peak, expected_venue = (64, 16) if count == 65 else (256, 64)
        assert (gateway.concurrency, gateway.per_venue) == (expected_peak, expected_venue)
        assert gateway.max_batch == 256
        expected_peak = min(
            expected_peak, sum(min(expected_venue, n) for n in venue_counts.values())
        )
        entered, release = asyncio.Event(), asyncio.Event()
        active = peak = syncs = 0
        venue_active: Counter[str] = Counter()
        venue_peak: Counter[str] = Counter()
        committed: list[dict[str, Any]] = []
        original_append, original_sync = owner._runtime.store.append, os.fsync

        def synced(fd: int) -> None:
            nonlocal syncs
            original_sync(fd)
            syncs += 1

        def appended(record: dict[str, Any]) -> None:
            original_append(record)
            if record["input"]["type"] == "attempt_batch":
                committed.append(copy.deepcopy(record))

        def install(venue: str, account: SyntheticAccount) -> None:
            original = account.place

            async def delayed(command: dict[str, Any]) -> dict[str, Any]:
                nonlocal active, peak
                assert len(committed) == 1 and syncs >= 1
                changes = committed[0]["command_changes"]
                assert set(changes) == set(ids)
                assert all(c["status"] == "attempted" for c in changes.values())
                active += 1
                venue_active[venue] += 1
                peak = max(peak, active)
                venue_peak[venue] = max(venue_peak[venue], venue_active[venue])
                if active == expected_peak:
                    entered.set()
                try:
                    await release.wait()
                    return await original(command)
                finally:
                    active -= 1
                    venue_active[venue] -= 1

            monkeypatch.setattr(account, "place", delayed)

        for venue, account in accounts.items():
            install(venue, account)
        try:
            before = await owner.call({"type": "status"})
            with monkeypatch.context() as patch:
                patch.setattr(os, "fsync", synced)
                patch.setattr(owner._runtime.store, "append", appended)
                task = asyncio.create_task(gateway.dispatch_batch(ids))
                await asyncio.wait_for(entered.wait(), 5)
                assert not task.done() and not any(a.calls for a in accounts.values())
                assert syncs == 1
                release.set()
                receipts = await task
            assert syncs == 2
            assert peak == expected_peak
            assert max(venue_peak.values()) == min(expected_venue, max(venue_counts.values()))
            assert all(n <= expected_venue for n in venue_peak.values())
            assert active == 0 and not any(venue_active.values())
            assert [r["id"] for r in receipts] == ids
            assert all(r["outcome"] == "acknowledged" for r in receipts)
            assert sum(len(a.calls) for a in accounts.values()) == count
            current = await owner.call({"type": "status"})
            assert current["sequence"] == before["sequence"] + 2
            assert current["funds"] == before["funds"]
            assert {c["id"] for c in await owner.call({"type": "commands"})} == {
                c["id"] for c in commands[count:]
            }
            saved = await financial(owner)
        finally:
            release.set()
            try:
                await gateway.close()
            finally:
                await owner.close()
        restored = Owner(tmp_path / "state", configuration)
        try:
            after = await financial(restored)
            assert after["status"]["recovery_hold"] is True
            after["status"]["recovery_hold"] = saved["status"]["recovery_hold"]
            assert after == saved
        finally:
            await restored.close()
        journal = records(tmp_path / "state")
        groups = [r for r in journal if r["input"]["type"] == "open_acknowledgements"]
        assert len(groups) == 1 and len(groups[0]["input"]["reports"]) == count
        Store.verify(tmp_path / "state")

    asyncio.run(run())


def test_busy_writer_has_bounded_capacity_for_a_full_wave_of_unknowns(tmp_path: Path) -> None:
    async def run() -> None:
        owner, _, commands = await ready(tmp_path)
        release = threading.Event()
        try:
            selected = commands[:256]
            await owner.call({"type": "attempt_batch", "ids": [c["id"] for c in selected]})
            before = await owner.call({"type": "status"})
            unknowns = [
                {
                    "type": "unknown",
                    "response": "receipt",
                    "market": c["market"],
                    "order_id": c["order_id"],
                }
                for c in selected
            ]
            owner._worker.submit(release.wait, 10)
            reads = [asyncio.create_task(owner.call({"type": "commands"})) for _ in range(64)]
            await asyncio.sleep(0)
            assert owner._pending == 64
            with pytest.raises(LiveError, match="saturated"):
                await owner.call({"type": "attempt", "id": commands[-1]["id"]})
            outcomes = [asyncio.create_task(owner.call(request)) for request in unknowns]
            await asyncio.sleep(0)
            assert owner._pending == 320
            with pytest.raises(LiveError, match="saturated"):
                await owner.call(unknowns[0])
            release.set()
            await asyncio.gather(*reads)
            receipts = await asyncio.gather(*outcomes)
            assert receipts == [
                {"accepted": True, "sequence": before["sequence"] + i, "market": c["market"]}
                for i, c in enumerate(selected, 1)
            ]
            assert owner._pending == 0
            assert (await owner.call({"type": "status"}))["funds"] == before["funds"]
            # A malformed request is terminal for this owner and needs a reopen.
            with pytest.raises(LiveError, match="unsupported unknown response"):
                await owner.call({**unknowns[0], "response": "invalid"})
            with pytest.raises(LiveError, match="requires reopen"):
                await owner.call({"type": "status"})
        finally:
            release.set()
            await owner.close()
        Store.verify(tmp_path / "state")

    asyncio.run(run())


def test_saturated_writer_accepts_emergency_and_retains_all_outcome_slots(tmp_path: Path) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path))
        owner = s.owner
        release = threading.Event()
        tasks: list[asyncio.Task[Any]] = []
        try:
            await launch(s)
            before = await owner.call({"type": "status"})
            unknown = dict(
                type="unknown",
                response="receipt",
                market=before["markets"][0]["market"],
                order_id=1,
            )
            pause = dict(
                type="supervisor_priority",
                run_id=s._run_id,
                action="pause",
                actor="test",
                reason="ordinary stop already waiting",
                confirmed=True,
                market=None,
            )
            owner._worker.submit(release.wait, 10)
            reads = [asyncio.create_task(owner.call({"type": "cursor"})) for _ in range(64)]
            tasks.extend(reads)
            await asyncio.sleep(0)
            assert owner._pending == 64
            ordinary_stop = asyncio.create_task(owner.call(pause))
            tasks.append(ordinary_stop)
            await asyncio.sleep(0)
            assert not ordinary_stop.done()
            with pytest.raises(LiveError, match="already pending"):
                await owner.call(pause)
            outcomes = [asyncio.create_task(owner.call(unknown)) for _ in range(256)]
            tasks.extend(outcomes)
            await asyncio.sleep(0)
            assert owner._pending == 320
            with pytest.raises(LiveError, match="saturated"):
                await owner.call(unknown)

            halt(s)
            stop = asyncio.create_task(s._poll_control())
            tasks.append(stop)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert not stop.done()
            assert owner._pending_controls == {"pause", "emergency_halt"}
            assert s._placement_epoch() is None

            release.set()
            await asyncio.gather(*reads)
            _, paused = await ordinary_stop
            assert not paused["running"] and not paused["emergency"]
            receipts = await asyncio.gather(*outcomes)
            assert [r["sequence"] for r in receipts] == list(
                range(paused["sequence"] + 1, paused["sequence"] + 257)
            )
            await stop
            assert s.last_input == 1 and s.status["emergency"]
            assert owner._pending == 0 and not owner._pending_controls
            assert s.status["sequence"] == receipts[-1]["sequence"] + 1
            assert s.status["funds"] == before["funds"]
            halted_sequence = s.status["sequence"]
        finally:
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            await s.close()
        journal = records(tmp_path / "state")
        stops = [row for row in journal if row["input"].get("action") == "emergency_halt"]
        assert len(stops) == 1 and journal[halted_sequence - 1] == stops[0]
        Store.verify(tmp_path / "state")

    asyncio.run(run())


def test_wide_unknown_storm_retains_every_attempt_without_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        owner, accounts, commands = await ready(tmp_path)
        configuration = owner.configuration
        selected = commands[:256]
        gateway = OfflineBatchGateway(owner, accounts, max_batch=256, concurrency=64, per_venue=16)
        sent: list[str] = []

        async def failed(command: dict[str, Any]) -> dict[str, Any]:
            sent.append(command["id"])
            await asyncio.sleep(0)
            raise ConnectionError("invented widespread uncertain submission")

        for account in accounts.values():
            monkeypatch.setattr(account, "place", failed)
        try:
            before = await owner.call({"type": "status"})
            receipts = await gateway.dispatch_batch([c["id"] for c in selected])
            assert [r["id"] for r in receipts] == [c["id"] for c in selected]
            assert all(r["outcome"] == "unknown" for r in receipts)
            assert 0 < len(sent) == len(set(sent)) <= 256
            assert any(r["error"] == "SendRevoked" for r in receipts)
            current = await owner.call({"type": "status"})
            assert current["sequence"] == before["sequence"] + 257
            assert current["funds"] == before["funds"]
            for command in selected:
                allocation = owner._runtime.allocations[command["market"]]
                binding = allocation.bindings[command["order_id"]]
                owned = next(
                    o for o in allocation.state["orders"] if o["id"] == command["order_id"]
                )
                assert binding["attempted"] and binding["external_id"] is None
                assert owned["unknown"] and owned["filled"] == "0"
            saved = await financial(owner)
            backup = await owner.call({"type": "backup", "directory": str(tmp_path / "backup")})
            assert backup["backup_verified"] and backup["sequence"] == current["sequence"]
        finally:
            try:
                await gateway.close()
            finally:
                await owner.close()
        verified = Store.verify(tmp_path / "backup", True)
        assert verified["backup_verified"] and verified["activated"] is False
        assert verified == backup
        # The writer appends the backup audit event after copying the journal.
        source = Store.verify(tmp_path / "state")
        assert source["sequence"] == verified["sequence"] + 1
        assert (
            (tmp_path / "state/transactions.bin")
            .read_bytes()
            .startswith((tmp_path / "backup/transactions.bin").read_bytes())
        )
        restored = Owner(tmp_path / "backup", configuration)
        try:
            after = await financial(restored)
            assert after["status"]["recovery_hold"] is True
            after["status"]["recovery_hold"] = saved["status"]["recovery_hold"]
            assert after == saved
        finally:
            await restored.close()
        journal = records(tmp_path / "state")
        assert journal[-1]["input"]["type"] == "backup"
        assert sum(r["input"]["type"] == "unknown" for r in journal) == 256
        assert not any(r["input"]["type"] == "fill" for r in journal)

    asyncio.run(run())
