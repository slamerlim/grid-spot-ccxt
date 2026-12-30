"""Exclusive runtime evaluations preserve snapshots, responses and recovery."""

from __future__ import annotations

import asyncio
import copy
from pathlib import Path
from typing import Any, cast

import pytest

from grid.live import engine
from grid.live.owner import LiveError, Owner
from grid.live.store import Store
from tests.live.test_fast_acknowledgements import financial
from tests.live.test_response_isolation import damage
from tests.native.test_runtime import NOW, config, market, seed


async def ready(directory: Path, configuration: dict[str, Any]) -> Owner:
    owner = Owner(directory, configuration)
    try:
        for index in range(len(configuration["venues"])):
            await seed(cast(Any, owner), market(configuration, index, f"ASSET{index}"))
        status = await owner.call({"type": "status"})
        status = await owner.call(
            {
                "type": "reconcile",
                "source": "synthetic_account",
                "complete": True,
                "expected_sequence": status["sequence"],
                "quote_balances": status["funds"],
                "base_balances": {},
                "open_clients": [],
                "unowned_orders": [],
            }
        )
        await owner.call(
            {
                "type": "resume",
                "actor": "test",
                "reason": "invented account",
                "confirmed": True,
                "expected_sequence": status["sequence"],
            }
        )
        return owner
    except BaseException:
        await owner.close()
        raise


def test_owned_evaluation_preserves_snapshot_and_response_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        configuration = config(tmp_path, venues=2)
        owner = await ready(tmp_path / "state", configuration)
        runtime = owner._runtime
        committed = dict(runtime.committed_allocations)
        expected = copy.deepcopy(committed)
        response = await owner.call({"type": "status"})
        response_before = copy.deepcopy(response)
        reducer, append = engine._reduce_owned, runtime.store.append
        calls: list[str] = []

        def owned(
            state: dict[str, Any], event: dict[str, Any], context: engine.Context, **proofs: Any
        ) -> engine.Transition:
            key = state["scope"]["allocation"]
            if event["type"] == "reconciled":
                assert state is runtime.allocations[key].state
                assert state is not committed[key]["state"]
                calls.append(key)
            return reducer(state, event, context, **proofs)

        def durable(record: dict[str, Any]) -> None:
            if record.get("input", {}).get("type") == "tick":
                assert committed == expected
                assert runtime.committed_allocations == expected
                assert len(record["allocations"]) == 2
            append(record)

        monkeypatch.setattr(engine, "_reduce_owned", owned)
        monkeypatch.setattr(runtime.store, "append", durable)
        try:
            tick = await owner.call({"type": "tick", "now_ms": NOW})
            assert len(calls) == 2
            assert committed == expected
            assert response == response_before
            commands = await owner.call({"type": "commands"})
            assert len(commands) == 36
            assert all(
                runtime.allocations[key].state is not runtime.committed_allocations[key]["state"]
                for key in calls
            )
            expected_status = await owner.call({"type": "status"})
            damage(tick)
            damage(commands)
            damage(committed)
            assert await owner.call({"type": "status"}) == expected_status
            saved = await financial(owner)
            backup = await owner.call({"type": "backup", "directory": str(tmp_path / "backup")})
            assert backup["backup_verified"]
        finally:
            await owner.close()
            monkeypatch.setattr(engine, "_reduce_owned", reducer)
        assert Store.verify(tmp_path / "backup", True)["backup_verified"]
        reopened = Owner(tmp_path / "state", configuration)
        try:
            after = await financial(reopened)
            after["status"]["recovery_hold"] = saved["status"]["recovery_hold"]
            assert after == saved
            status = await reopened.call({"type": "status"})
            await reopened.call(
                {
                    "type": "reconcile",
                    "source": "synthetic_account",
                    "complete": True,
                    "expected_sequence": status["sequence"],
                    "quote_balances": {
                        f"{venue['id']}:{venue['account']}": venue["allocated_usdt"]
                        for venue in configuration["venues"]
                    },
                    "base_balances": {},
                    "open_clients": [],
                    "unowned_orders": [],
                }
            )
            await reopened.call({"type": "tick", "now_ms": NOW})
            assert await financial(reopened) == saved
        finally:
            await reopened.close()

    asyncio.run(run())


class InjectedStop(BaseException):
    pass


@pytest.mark.parametrize("error_type", [RuntimeError, InjectedStop])
def test_late_owned_evaluation_failure_requires_reopen_without_partial_grid_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error_type: type[BaseException]
) -> None:
    async def run() -> None:
        configuration = config(tmp_path, venues=2)
        owner = await ready(tmp_path / "state", configuration)
        runtime = owner._runtime
        before = await financial(owner)
        committed = dict(runtime.committed_allocations)
        expected = copy.deepcopy(committed)
        reducer = engine._reduce_owned
        evaluated: list[str] = []

        def stop(
            state: dict[str, Any], event: dict[str, Any], context: engine.Context, **proofs: Any
        ) -> engine.Transition:
            result = reducer(state, event, context, **proofs)
            if event["type"] == "reconciled":
                evaluated.append(state["scope"]["allocation"])
                assert len(result.state["orders"]) == 18
                if len(evaluated) == 2:
                    raise error_type("injected after second grid planning")
            return result

        monkeypatch.setattr(engine, "_reduce_owned", stop)
        try:
            with pytest.raises((LiveError, InjectedStop), match="second grid planning"):
                await owner.call({"type": "tick", "now_ms": NOW})
            assert len(evaluated) == 2 and runtime.failed
            assert committed == expected == runtime.committed_allocations
            assert runtime.commands
            with pytest.raises(LiveError, match="reopen"):
                await owner.call({"type": "commands"})
        finally:
            await owner.close()
            monkeypatch.setattr(engine, "_reduce_owned", reducer)
        reopened = Owner(tmp_path / "state", configuration)
        try:
            after = await financial(reopened)
            after["status"]["recovery_hold"] = before["status"]["recovery_hold"]
            assert after == before
            receipt = await reopened.call({"type": "backup", "directory": str(tmp_path / "backup")})
            assert receipt["backup_verified"]
        finally:
            await reopened.close()
        assert Store.verify(tmp_path / "backup", True)["backup_verified"]

    asyncio.run(run())
