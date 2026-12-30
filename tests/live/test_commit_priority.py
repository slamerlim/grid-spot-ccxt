"""Operator controls at account proof, owner tick and SDK preflight boundaries."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any

import pytest

from grid.exchange.spot import CCXTSpotTransport
from grid.live.store import Store
from tests.live.test_account_sync import ROSTER, empty, notice
from tests.live.test_emergency_recovery import halt
from tests.live.test_supervision import facts, launch, service, settings
from tests.native.test_runtime import NOW

pytestmark = pytest.mark.usefixtures("empty_conditional_inventory")

type Row = dict[str, Any]


def test_halt_during_account_commit_with_new_private_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("demo", "okx"))
        s = await service(tmp_path, cfg)
        entered, release = threading.Event(), threading.Event()
        try:
            healthy = await launch(s)
            observed = s.accounts["okx"]
            transport = CCXTSpotTransport("okx", observed.account, mock_responses=empty() * 2)
            sync = await s.watch_account(transport, ROSTER)
            runtime = s.owner._runtime
            commit = runtime._sync_accounts

            def busy(request: Row, hashes: list[str] | None) -> Row:
                entered.set()
                assert release.wait(4)
                return commit(request, hashes)

            monkeypatch.setattr(runtime, "_sync_accounts", busy)
            async with asyncio.timeout(5):
                task = asyncio.create_task(s.step())
                while not entered.is_set():
                    await asyncio.sleep(0.001)
                assert sync.current
                sync.stream.inject("orders", [notice()])
                halt(s)
                assert not healthy.calls.get("cancel")
                release.set()
                done = await task
            assert s.last_input == 1 and done["emergency"] and not done["running"]
            assert healthy.calls["cancel"] == 18 and done["working_orders"] == 0
            assert not observed.calls["cancel"] and not observed.calls["place"]
            assert sync.status()["last_read"] == "full" and not transport._replies
        finally:
            release.set()
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["resume", "tick", "ready_commands"])
def test_halt_supersedes_owner_result_in_same_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg)
        try:
            account = s.accounts["demo"]
            if stage == "tick":
                await launch(s)
            elif stage == "ready_commands":
                await s.feed(facts(cfg))
                await s.control("resume", "test", "setup", confirmed=True)
            call = s.owner.call
            written = False

            async def arriving(request: Row) -> Any:
                nonlocal written
                result = await call(request)
                if (
                    request["type"] == ("account_sync" if stage == "resume" else stage)
                    and not written
                ):
                    if stage == "ready_commands":
                        assert len(result) == 18
                    elif stage == "tick":
                        assert not result["commands"]
                    halt(s)
                    written = True
                return result

            monkeypatch.setattr(s.owner, "call", arriving)
            if stage == "resume":
                done = await s.control("resume", "test", "competing request", confirmed=True)
            else:
                done = await s.step()
            assert written and s.last_input == 1 and done["emergency"] and not done["running"]
            assert not done["working_orders"] and not done["commands"]
            assert (
                account.calls["place"] == account.calls["cancel"] == (18 if stage == "tick" else 0)
            )
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("packet", [True, False])
def test_durable_halt_preempts_only_unattempted_placement_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, packet: bool
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("okx", "htx", "gate"))
        s = await service(tmp_path, cfg)
        healthy, stalled, peer = s.accounts.values()
        entered, release, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def wait_for_sdk(command: Row) -> None:
            assert command["kind"] == "PlaceLimit"
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                assert s.status["emergency"] and not healthy.calls["cancel"]
                stopped.set()
                raise

        try:
            await s.feed(facts(cfg) + facts(cfg, 1, "OTHER") + facts(cfg, 2, "THIRD"))
            await s.control("resume", "test", "three grids", confirmed=True)
            await s.owner.call(dict(type="tick", now_ms=NOW))
            queued = await s.owner.call(dict(type="ready_commands"))
            await s.gateway.dispatch_batch([c["id"] for c in queued if c["venue"] == "okx"])
            assert len(healthy.orders) == 18 and not stalled.orders and not peer.orders
            monkeypatch.setattr(stalled, "prepare", wait_for_sdk)
            async with asyncio.timeout(4):
                active = asyncio.create_task(s.step())
                await entered.wait()
                if packet:
                    halt(s)
                else:
                    await s.control("emergency_halt", "test", "withdraw", confirmed=True)
                done = await active
            assert stopped.is_set() and not release.is_set()
            assert done["emergency"] and not done["recovery_hold"] and not done["running"]
            assert not done["working_orders"] and not done["commands"]
            assert not stalled.calls["place"] and not peer.calls["place"]
            assert healthy.calls["place"] == healthy.calls["cancel"] == 18
        finally:
            release.set()
            await s.close()

        records: list[Row] = []
        with Store(tmp_path / "state") as journal:
            journal.replay(records.append)
        placed, stop, withdrawn = [
            r
            for r in records
            if r["input"]["type"] == "attempt_batch" or r["input"].get("action") == "emergency_halt"
        ]
        assert placed["input"]["type"] == "attempt_batch"
        assert stop["input"]["action"] == "emergency_halt"
        assert len(withdrawn["input"]["ids"]) == 18
        for cid in withdrawn["input"]["ids"]:
            command = withdrawn["command_changes"][cid]
            assert (command["venue"], command["kind"], command["status"]) == (
                "okx",
                "Cancel",
                "attempted",
            )

    asyncio.run(run())


@pytest.mark.parametrize("venues", [("demo",), ("demo", "peer")])
def test_halt_during_stalled_cancel_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, venues: tuple[str, ...]
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, venues)
        s = await service(tmp_path, cfg)
        entered, release = asyncio.Event(), asyncio.Event()
        try:
            for i in range(len(venues)):
                await s.feed(facts(cfg, i, f"TEST{i}"))
            await s.control("resume", "test", "setup", confirmed=True)
            assert (await s.step())["working_orders"] == 18 * len(venues)
            await s.control("cancel_buys", "test", "withdraw", confirmed=True)
            slow = s.accounts["demo"]
            prepare = slow.prepare

            async def waiting(order: Row) -> None:
                entered.set()
                await release.wait()
                await prepare(order)

            monkeypatch.setattr(slow, "prepare", waiting)
            async with asyncio.timeout(5):
                active = asyncio.create_task(s.step())
                await entered.wait()
                if "peer" in venues:
                    while s.accounts["peer"].calls["cancel"] != 18:
                        await asyncio.sleep(0.001)
                halt(s)
                while not s.status["emergency"]:
                    await asyncio.sleep(0.001)
                assert not active.done() and s.last_input == 1 and not slow.calls["cancel"]
                release.set()
                done = await active
            assert done["emergency"] and not done["working_orders"] and not done["commands"]
            assert all(a.calls["place"] == a.calls["cancel"] == 18 for a in s.accounts.values())
        finally:
            release.set()
            await s.close()

    asyncio.run(run())
