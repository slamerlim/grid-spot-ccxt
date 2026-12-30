"""Caller-owned responses cannot change orders, cash or durable recovery."""

from __future__ import annotations

import asyncio
import copy
from pathlib import Path
from typing import Any, cast

import pytest

from grid.live.owner import Owner
from grid.live.runtime import Runtime
from tests.native.test_runtime import NOW, config, market, observation, seed, start


def damage(value: Any) -> None:
    if isinstance(value, dict):
        for child in list(value.values()):
            damage(child)
        value.clear()
        value["caller-injected"] = "changed"
    elif isinstance(value, list):
        for child in list(value):
            damage(child)
        value.clear()


def test_mutating_returned_status_commands_and_attempt_cannot_change_owner(tmp_path: Path) -> None:
    async def run() -> None:
        configuration = config(tmp_path)
        directory = tmp_path / "state"
        owner = Owner(directory, configuration)
        try:
            await seed(cast(Any, owner), market(configuration))
            await start(cast(Any, owner))
            tick = await owner.call({"type": "tick", "now_ms": NOW})
            expected = copy.deepcopy(tick)
            commands = await owner.call({"type": "commands"})
            buy = dict(commands[0])
            damage(tick)
            damage(commands)
            assert await owner.call({"type": "status"}) == expected

            attempted = await owner.call({"type": "attempt", "id": buy["id"]})
            expected = await owner.call({"type": "status"})
            assert expected["commands"][buy["id"]]["status"] == "attempted"
            damage(attempted)
            assert await owner.call({"type": "status"}) == expected

            observed = await owner.call(observation(buy))
            expected = copy.deepcopy(observed)
            damage(observed)
            assert await owner.call({"type": "status"}) == expected

            checkpoint = await owner.call({"type": "checkpoint"})
            damage(checkpoint)
            assert await owner.call({"type": "status"}) == expected
        finally:
            await owner.close()
        restored = Owner(directory, configuration)
        try:
            recovered = await restored.call({"type": "status"})
            assert recovered["funds"] == expected["funds"]
            assert recovered["markets"] == expected["markets"]
            assert recovered["commands"] == expected["commands"]
            assert recovered["recovery_hold"] is True
        finally:
            await restored.close()

    asyncio.run(run())


def test_later_commits_cannot_mutate_earlier_responses(tmp_path: Path) -> None:
    async def run() -> None:
        owner = Owner(tmp_path / "state", config(tmp_path))
        try:
            await seed(cast(Any, owner), market(owner.configuration))
            await start(cast(Any, owner))
            status = await owner.call({"type": "status"})
            commands = await owner.call({"type": "commands"})
            original_status, original_commands = copy.deepcopy((status, commands))
            buy = commands[0]
            attempted = await owner.call({"type": "attempt", "id": buy["id"]})
            original_attempt = dict(attempted)
            await owner.call(observation(buy))
            assert status == original_status
            assert commands == original_commands
            assert attempted == original_attempt
        finally:
            await owner.close()

    asyncio.run(run())


def test_roster_growth_and_replay_observe_current_allocation_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        configuration = config(tmp_path, venues=2)
        directory = tmp_path / "state"
        owner = Owner(directory, configuration)
        try:
            assert (await owner.call({"type": "status"}))["market_count"] == 0
            for index in range(2):
                await seed(cast(Any, owner), market(configuration, index, f"ASSET{index}"))
                assert (await owner.call({"type": "status"}))["market_count"] == index + 1
            await start(cast(Any, owner))
            command = (await owner.call({"type": "commands"}))[0]
            await owner.call({"type": "attempt", "id": command["id"]})
            await owner.call(observation(command))
            await owner.call(
                {"type": "unknown", "market": command["market"], "order_id": command["order_id"]}
            )
            expected = await owner.call({"type": "status"})
            assert any(row["reconcile_reason"] for row in expected["markets"])
        finally:
            await owner.close()

        restore = Runtime._restore

        def inspect_each_replayed_record(runtime: Runtime, record: dict[str, Any]) -> None:
            # Exercise status before subsequent snapshots replace existing
            # allocations without changing the size of the recovered roster.
            restore(runtime, record)
            runtime.status()

        monkeypatch.setattr(Runtime, "_restore", inspect_each_replayed_record)
        restored = Owner(directory, configuration)
        try:
            recovered = await restored.call({"type": "status"})
            assert recovered["recovery_hold"] is True
            for field in ("funds", "markets", "commands", "working_orders", "selected_count"):
                assert recovered[field] == expected[field]
        finally:
            await restored.close()

    asyncio.run(run())
