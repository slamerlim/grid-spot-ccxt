"""Finite order batches: real owner/persistence, explicit delayed fake senders."""

from __future__ import annotations

import asyncio
import copy
import threading
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

from grid.live.execution import BatchError, OfflineBatchGateway
from grid.live.owner import LiveError, Owner
from grid.live.store import Store
from grid.native.connection import SyntheticAccount
from tests.native.test_runtime import NOW, book, config, fill, market, observation, seed, start


async def ready(
    root: Path, venues: int = 1
) -> tuple[Owner, dict[str, SyntheticAccount], list[dict[str, Any]]]:
    value = config(root, venues)
    owner = Owner(root / "state", value)
    try:
        bridge: Any = owner  # Shared observation fixture also serves the retained native owner.
        for index in range(venues):
            await seed(bridge, market(value, index, f"ASSET{index}"))
        await start(bridge)
        commands = sorted(await owner.call({"type": "commands"}), key=lambda row: int(row["id"]))
        assert len(commands) == venues * 18
        return owner, {row["id"]: SyntheticAccount() for row in value["venues"]}, commands
    except BaseException:
        await owner.close()
        raise


def records(path: Path) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    with Store(path) as store:
        store.replay(result.append)
    return result


def test_all_attempts_are_durable_before_bounded_concurrent_grid_sends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        owner, accounts, commands = await ready(tmp_path)
        gateway = OfflineBatchGateway(owner, accounts, concurrency=8, per_venue=8)
        committed: list[dict[str, Any]] = []
        checked: list[list[str]] = []
        original_append = owner._runtime.store.append
        original_call = owner.call

        async def call(request: dict[str, Any]) -> Any:
            if request["type"] == "send_check_batch":
                checked.append(list(request["ids"]))
            return await original_call(request)

        def append(record: dict[str, Any]) -> None:
            original_append(record)  # Real binary append and fsync complete first.
            if record.get("input", {}).get("type") == "attempt_batch":
                committed.append(copy.deepcopy(record))

        monkeypatch.setattr(owner._runtime.store, "append", append)
        monkeypatch.setattr(owner, "call", call)
        account = next(iter(accounts.values()))
        original_place = account.place
        first_wave, release = asyncio.Event(), asyncio.Event()
        sent = 0

        async def delayed(command: dict[str, Any]) -> dict[str, Any]:
            nonlocal sent
            assert len(committed) == 1
            changes = committed[0]["command_changes"]
            assert set(changes) == {row["id"] for row in commands}
            assert all(row["status"] == "attempted" for row in changes.values())
            sent += 1
            if sent == 8:
                first_wave.set()
            await release.wait()
            return await original_place(command)

        monkeypatch.setattr(account, "place", delayed)
        try:
            task = asyncio.create_task(gateway.dispatch_batch([row["id"] for row in commands]))
            await asyncio.wait_for(first_wave.wait(), 2)
            assert not task.done() and not account.calls
            with pytest.raises(BatchError, match="already busy"):
                await gateway.dispatch_batch([commands[0]["id"]])
            release.set()
            receipts = await task
            assert [r["id"] for r in receipts] == [c["id"] for c in commands]
            assert all(r["outcome"] == "acknowledged" for r in receipts)
            assert sent == len(account.calls) == 18
            assert checked[0] == [c["id"] for c in commands[:8]]
            assert len(checked) < len(commands)
            assert [cid for group in checked for cid in group] == [c["id"] for c in commands]
            assert not await owner.call({"type": "commands"})
        finally:
            release.set()
            await gateway.close()
            await owner.close()

    asyncio.run(scenario())


def test_global_and_each_venue_concurrency_are_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        owner, accounts, commands = await ready(tmp_path, 3)
        gateway = OfflineBatchGateway(owner, accounts, concurrency=4, per_venue=2)
        active = peak = 0
        venue_active = {venue: 0 for venue in accounts}
        venue_peak = dict(venue_active)
        completed: list[str] = []

        def install(venue: str, account: SyntheticAccount) -> None:
            original = account.place

            async def delayed(command: dict[str, Any]) -> dict[str, Any]:
                nonlocal active, peak
                active += 1
                venue_active[venue] += 1
                peak = max(peak, active)
                venue_peak[venue] = max(venue_peak[venue], venue_active[venue])
                try:
                    # Different delays deliberately reorder transport completion.
                    await asyncio.sleep(0.002 if int(command["id"]) % 2 == 0 else 0.01)
                    result = await original(command)
                    completed.append(command["id"])
                    return result
                finally:
                    active -= 1
                    venue_active[venue] -= 1

            monkeypatch.setattr(account, "place", delayed)

        for venue, account in accounts.items():
            install(venue, account)
        try:
            ids = [row["id"] for row in commands]
            receipts = await gateway.dispatch_batch(ids)
            assert [r["id"] for r in receipts] == ids and completed != ids
            assert peak == 4 and set(venue_peak.values()) == {2}
            assert active == 0 and not any(venue_active.values())
        finally:
            await gateway.close()
            await owner.close()
        observed = [
            report
            for r in records(tmp_path / "state")
            for report in (
                r["input"]["reports"]
                if r.get("input", {}).get("type") == "open_acknowledgements"
                else [r["input"]]
                if r.get("input", {}).get("type") == "observation"
                else []
            )
        ]
        assert [(r["market"], r["order_id"]) for r in observed] == [
            (c["market"], c["order_id"]) for c in commands
        ]

    asyncio.run(scenario())


def test_paused_owner_revokes_sends_still_waiting_for_transport_slots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        owner, accounts, commands = await ready(tmp_path)
        gateway = OfflineBatchGateway(owner, accounts, concurrency=2, per_venue=2)
        account = next(iter(accounts.values()))
        original = account.place
        entered, release = asyncio.Event(), asyncio.Event()
        started: list[str] = []

        async def send(command: dict[str, Any]) -> dict[str, Any]:
            started.append(command["id"])
            if len(started) == 2:
                entered.set()
            await release.wait()
            return await original(command)

        monkeypatch.setattr(account, "place", send)
        try:
            task = asyncio.create_task(gateway.dispatch_batch([c["id"] for c in commands]))
            await asyncio.wait_for(entered.wait(), 2)
            status = await owner.call({"type": "status"})
            await owner.call(
                {
                    "type": "pause",
                    "actor": "batch-test",
                    "reason": "revoke waiting sends",
                    "expected_sequence": status["sequence"],
                }
            )
            release.set()
            receipts = await task
            assert len(started) == len(account.calls) == 2
            assert sum(r["outcome"] == "acknowledged" for r in receipts) == 2
            refused = [r for r in receipts if r["outcome"] == "unknown"]
            assert len(refused) == 16 and all(r["error"] == "SendRevoked" for r in refused)
            assert not await owner.call({"type": "commands"})
            state = await owner.call({"type": "status"})
            assert state["running"] is False and state["working_orders"] == 18
            assert state["markets"][0]["reconcile_reason"] == "submission outcome unknown"
        finally:
            release.set()
            await gateway.close()
            await owner.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["transport", "unexpected_fill", "timeout"])
def test_failed_send_keeps_unknown_and_successful_peers_after_reopen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    async def scenario() -> None:
        owner, accounts, commands = await ready(tmp_path)
        value = owner.configuration
        gateway = OfflineBatchGateway(owner, accounts, timeout_seconds=0.05)
        account = next(iter(accounts.values()))
        original = account.place
        attempts: list[str] = []
        failed = commands[3]

        async def send(command: dict[str, Any]) -> dict[str, Any]:
            attempts.append(command["id"])
            if command["id"] == failed["id"]:
                if failure == "transport":
                    raise ConnectionError("invented transport outcome is unknown")
                if failure == "timeout":
                    await asyncio.sleep(60)
                row = await original(command)
                row["filled"] = "1"
                return row
            return await original(command)

        monkeypatch.setattr(account, "place", send)
        before = await owner.call({"type": "status"})
        try:
            receipts = await gateway.dispatch_batch([c["id"] for c in commands])
            unknown = [r for r in receipts if r["outcome"] == "unknown"]
            assert failed["id"] in {r["id"] for r in unknown}
            assert all(r["id"] == failed["id"] or r["error"] == "SendRevoked" for r in unknown)
            assert sum(r["outcome"] == "acknowledged" for r in receipts) == len(attempts) - 1
            assert len(attempts) == len(set(attempts)) <= 18
            current = await owner.call({"type": "status"})
            assert current["funds"] == before["funds"]
            assert current["markets"][0]["reconcile_reason"] == "submission outcome unknown"
            await gateway.close()
            await owner.close()
            owner = Owner(tmp_path / "state", value)
            restored = await owner.call({"type": "status"})
            assert restored["recovery_hold"] is True
            assert restored["markets"] == current["markets"]
            assert restored["funds"] == before["funds"]
            assert not await owner.call({"type": "commands"})
        finally:
            await gateway.close()
            await owner.close()
        journal = records(tmp_path / "state")
        assert sum(r.get("input", {}).get("type") == "unknown" for r in journal) == len(unknown)
        assert not any(r.get("input", {}).get("type") == "fill" for r in journal)

    asyncio.run(scenario())


def test_failure_blocks_waiting_same_allocation_before_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        owner, accounts, commands = await ready(tmp_path)
        gateway = OfflineBatchGateway(owner, accounts, concurrency=2, per_venue=2)
        account = next(iter(accounts.values()))
        original_place, original_append = account.place, owner._runtime.store.append
        entered, fail, finish_peer, unknown = (asyncio.Event() for _ in range(4))
        loop = asyncio.get_running_loop()
        started: list[str] = []

        def append(record: dict[str, Any]) -> None:
            original_append(record)
            if record.get("input", {}).get("type") == "unknown":
                loop.call_soon_threadsafe(unknown.set)

        async def send(command: dict[str, Any]) -> dict[str, Any]:
            started.append(command["id"])
            if len(started) == 2:
                entered.set()
            if command["id"] == commands[0]["id"]:
                await fail.wait()
                raise ConnectionError("invented uncertain first submission")
            await finish_peer.wait()
            return await original_place(command)

        monkeypatch.setattr(owner._runtime.store, "append", append)
        monkeypatch.setattr(account, "place", send)
        try:
            task = asyncio.create_task(gateway.dispatch_batch([c["id"] for c in commands]))
            await asyncio.wait_for(entered.wait(), 2)
            fail.set()
            await asyncio.wait_for(unknown.wait(), 2)
            finish_peer.set()
            receipts = await task
            assert len(started) == 2 and len(account.calls) == 1
            assert sum(r["outcome"] == "unknown" for r in receipts) == 17
            assert sum(r.get("error") == "SendRevoked" for r in receipts) == 16
            assert receipts[1]["outcome"] == "acknowledged"
        finally:
            fail.set()
            finish_peer.set()
            await gateway.close()
            await owner.close()

    asyncio.run(scenario())


def test_failed_unknown_commit_stops_waiting_sends_and_joins_inflight_peer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        owner, accounts, commands = await ready(tmp_path)
        gateway = OfflineBatchGateway(owner, accounts, concurrency=2, per_venue=2)
        account = next(iter(accounts.values()))
        original_place, original_call = account.place, owner.call
        entered, fail, finish_peer, owner_failed = (asyncio.Event() for _ in range(4))
        started: list[str] = []

        async def call(request: dict[str, Any]) -> Any:
            if request["type"] == "unknown":
                owner_failed.set()
                raise LiveError("invented unavailable financial owner")
            return await original_call(request)

        async def send(command: dict[str, Any]) -> dict[str, Any]:
            started.append(command["id"])
            if len(started) == 2:
                entered.set()
            if command["id"] == commands[0]["id"]:
                await fail.wait()
                raise ConnectionError("invented uncertain submission")
            await finish_peer.wait()
            return await original_place(command)

        monkeypatch.setattr(owner, "call", call)
        monkeypatch.setattr(account, "place", send)
        try:
            task = asyncio.create_task(gateway.dispatch_batch([c["id"] for c in commands]))
            await asyncio.wait_for(entered.wait(), 2)
            fail.set()
            await asyncio.wait_for(owner_failed.wait(), 2)
            assert not task.done()  # The already-started peer is still retained.
            finish_peer.set()
            with pytest.raises(BatchError, match="could not record") as error:
                await task
            assert isinstance(error.value.__cause__, LiveError)
            assert "unavailable financial owner" in str(error.value.__cause__)
            assert len(started) == 2 and len(account.calls) == 1
            with pytest.raises(BatchError, match="failed"):
                await gateway.dispatch_batch([commands[0]["id"]])
            value = owner.configuration
            await owner.close()
            owner = Owner(tmp_path / "state", value)
            status = await owner.call({"type": "status"})
            assert status["recovery_hold"] is True and status["working_orders"] == 18
            assert not await owner.call({"type": "commands"})
        finally:
            fail.set()
            finish_peer.set()
            with suppress(BatchError):
                await gateway.close()
            await owner.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["attempt", "transport"])
def test_cancelled_caller_and_close_retain_admitted_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    async def scenario() -> None:
        owner, accounts, commands = await ready(tmp_path)
        gateway = OfflineBatchGateway(owner, accounts)
        entered, writer_release = threading.Event(), threading.Event()
        send_entered, send_release = asyncio.Event(), asyncio.Event()
        account = next(iter(accounts.values()))
        original_place = account.place
        original_append = owner._runtime.store.append

        def append(record: dict[str, Any]) -> None:
            if phase == "attempt" and record.get("input", {}).get("type") == "attempt_batch":
                entered.set()
                assert writer_release.wait(5)
            original_append(record)

        async def send(command: dict[str, Any]) -> dict[str, Any]:
            if phase == "transport":
                send_entered.set()
                await send_release.wait()
            return await original_place(command)

        monkeypatch.setattr(owner._runtime.store, "append", append)
        monkeypatch.setattr(account, "place", send)
        try:
            caller = asyncio.create_task(gateway.dispatch_batch([c["id"] for c in commands]))
            if phase == "attempt":
                assert await asyncio.to_thread(entered.wait, 2)
            else:
                await asyncio.wait_for(send_entered.wait(), 2)
            caller.cancel()
            with pytest.raises(asyncio.CancelledError):
                await caller
            closing = asyncio.create_task(gateway.close())
            await asyncio.sleep(0)
            assert not closing.done()
            closing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await closing
            writer_release.set()
            send_release.set()
            await gateway.close()
            assert len(account.calls) == 18
            assert not await owner.call({"type": "commands"})
            assert (await owner.call({"type": "status"}))["markets"][0]["reconcile_reason"] is None
            with pytest.raises(BatchError, match="closed"):
                await gateway.dispatch_batch([commands[0]["id"]])
        finally:
            writer_release.set()
            send_release.set()
            await gateway.close()
            await owner.close()

    asyncio.run(scenario())


def test_duplicate_ids_bounds_and_explicit_fake_accounts(tmp_path: Path) -> None:
    async def scenario() -> None:
        owner, accounts, commands = await ready(tmp_path)
        gateway = OfflineBatchGateway(owner, accounts)
        before = (await owner.call({"type": "status"}))["sequence"]
        try:
            oversized = [str(i) for i in range(gateway.max_batch + 1)]
            for ids in ([], ["1", "1"], oversized, [True], "1", ["bad\n"]):
                with pytest.raises(BatchError):
                    await gateway.dispatch_batch(ids)  # type: ignore[arg-type]
            for fields in (
                {"concurrency": 0},
                {"concurrency": 257},
                {"concurrency": True},
                {"per_venue": 65},
                {"max_batch": 257},
                {"timeout_seconds": 0},
            ):
                with pytest.raises(BatchError):
                    OfflineBatchGateway(owner, accounts, **fields)
            with pytest.raises(BatchError, match="explicit offline"):
                OfflineBatchGateway(owner, {})
            assert (await owner.call({"type": "status"}))["sequence"] == before
            assert not any(account.calls for account in accounts.values())
            assert len(await gateway.dispatch_batch([commands[0]["id"]])) == 1
        finally:
            await gateway.close()
            await owner.close()

    asyncio.run(scenario())


def test_invalid_member_attempts_nothing_and_sends_nothing(tmp_path: Path) -> None:
    async def scenario() -> None:
        owner, accounts, commands = await ready(tmp_path)
        value = owner.configuration
        gateway = OfflineBatchGateway(owner, accounts)
        try:
            with pytest.raises(LiveError):
                await gateway.dispatch_batch([commands[0]["id"], "not-owned"])
            assert not any(account.calls for account in accounts.values())
            with suppress(LiveError):
                await gateway.close()
            await owner.close()
            owner = Owner(tmp_path / "state", value)
            assert [r["id"] for r in await owner.call({"type": "commands"})] == sorted(
                c["id"] for c in commands
            )
        finally:
            with suppress(LiveError):
                await gateway.close()
            await owner.close()
        assert not any(
            r.get("input", {}).get("type") == "attempt_batch" for r in records(tmp_path / "state")
        )

    asyncio.run(scenario())


@pytest.mark.parametrize("partial_sell", [False, True])
def test_aggregate_sell_replacement_requires_cancel_finality(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, partial_sell: bool
) -> None:
    async def scenario() -> None:
        owner, accounts, commands = await ready(tmp_path)
        gateway = OfflineBatchGateway(owner, accounts)
        cancel_entered, release = asyncio.Event(), asyncio.Event()
        try:
            await gateway.dispatch_batch([c["id"] for c in commands])
            first, second = commands[:2]
            await owner.call(
                observation(
                    first,
                    status="closed",
                    filled=first["amount"],
                    trades=[fill(first, "seed", NOW - 300)],
                )
            )
            sell = (await owner.call({"type": "commands"}))[0]
            await gateway.dispatch_batch([sell["id"]])
            if partial_sell:
                await owner.call(
                    observation(sell, filled=".4", trades=[fill(sell, "partial", NOW - 200, ".4")])
                )
            bridge: Any = owner
            await book(bridge, market(owner.configuration, asset="ASSET0"), "95")
            await owner.call(
                observation(
                    second,
                    status="closed",
                    filled=second["amount"],
                    trades=[fill(second, "addition", NOW - 100)],
                )
            )
            pending = await owner.call({"type": "commands"})
            assert len(pending) == 1 and pending[0]["kind"] == "Cancel"
            account = next(iter(accounts.values()))
            original_cancel = account.cancel

            async def cancel(command: dict[str, Any]) -> dict[str, Any]:
                cancel_entered.set()
                await release.wait()
                return await original_cancel(command)

            monkeypatch.setattr(account, "cancel", cancel)
            if partial_sell:
                # The zero-fill sender cannot explain an existing partial. The
                # owner must reject before marking or issuing that cancellation.
                with pytest.raises(LiveError, match="zero"):
                    await gateway.dispatch_batch([pending[0]["id"]])
                assert not cancel_entered.is_set()
            else:
                task = asyncio.create_task(gateway.dispatch_batch([pending[0]["id"]]))
                await asyncio.wait_for(cancel_entered.wait(), 2)
                assert not await owner.call({"type": "commands"})
                release.set()
                await task
                replacement = await owner.call({"type": "commands"})
                assert len(replacement) == 1 and replacement[0]["side"] == "sell"
                assert replacement[0]["order_id"] != sell["order_id"]
                assert account.orders[sell["client_id"]]["status"] == "canceled"
                await gateway.dispatch_batch([replacement[0]["id"]])
        finally:
            release.set()
            with suppress(LiveError):
                await gateway.close()
            await owner.close()

    asyncio.run(scenario())
