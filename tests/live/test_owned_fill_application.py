"""Owned durable application keeps rollback copies and exact committed prefixes."""

from __future__ import annotations

import asyncio
import copy
from pathlib import Path
from typing import Any

import pytest

from grid.live import engine
from grid.live.owner import LiveError, Owner
from grid.live.store import Store
from tests.live.test_fill_preflight import prepared
from tests.live.test_response_isolation import damage
from tests.native.test_runtime import NOW, fill, observation


def capture(owner: Owner, key: str) -> tuple[dict[str, Any], dict[str, Any]]:
    return copy.deepcopy(
        (owner._runtime._snapshot(), owner._runtime._allocation(owner._runtime.allocations[key]))
    )


@pytest.mark.parametrize("fee_breach", [False, True])
def test_owned_fill_application_preserves_inner_rollback_and_old_snapshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fee_breach: bool
) -> None:
    async def run() -> None:
        owner, command, configuration = await prepared(tmp_path)
        runtime = owner._runtime
        allocation = runtime.allocations[command["market"]]
        reducer, append = engine._reduce_owned, runtime.store.append
        actual: list[str] = []
        retained: list[dict[str, Any]] = []

        def owned(
            state: dict[str, Any], event: dict[str, Any], context: engine.Context, **proofs: Any
        ) -> engine.Transition:
            durable = state is allocation.state and event["type"] in ("fill", "report")
            before = copy.deepcopy(state) if durable and event["type"] == "fill" else None
            committed = copy.deepcopy(runtime.committed_allocations)
            result = reducer(state, event, context, **proofs)
            if durable:
                actual.append(event["type"])
                assert runtime.committed_allocations == committed
                if event["type"] == "fill":
                    assert state == before
                    assert result.state is not state
                else:
                    assert result.state is state
            return result

        def durable(record: dict[str, Any]) -> None:
            retained.append(runtime.committed_allocations[command["market"]])
            append(record)

        monkeypatch.setattr(engine, "_reduce_owned", owned)
        monkeypatch.setattr(runtime.store, "append", durable)
        trades = [fill(command, f"part-{i}", NOW - 2 + i, ".5") for i in range(2)]
        if fee_breach:
            trades[-1]["fees"][0]["cost"] = "1"
        try:
            await owner.call(observation(command, status="closed", filled="1", trades=trades))
            assert actual == ["fill", "fill", "report"]
            assert len(allocation.state["fills"]) == 2 and engine.owned_base(allocation.state) == 1
            assert allocation.state["reconcile_reason"] == (
                "actual fee exceeds forecast" if fee_breach else None
            )
            expected = capture(owner, command["market"])
            cached = copy.deepcopy(runtime.committed_allocations)
            for snapshot in retained:
                if snapshot is not runtime.committed_allocations[command["market"]]:
                    damage(snapshot)
            assert capture(owner, command["market"]) == expected
            assert runtime.committed_allocations == cached
        finally:
            await owner.close()
            monkeypatch.setattr(engine, "_reduce_owned", reducer)
        reopened = Owner(tmp_path / "state", configuration)
        try:
            assert capture(reopened, command["market"]) == expected
            assert (await reopened.call({"type": "status"}))["recovery_hold"]
            receipt = await reopened.call({"type": "backup", "directory": str(tmp_path / "backup")})
            assert receipt["backup_verified"]
        finally:
            await reopened.close()
        assert Store.verify(tmp_path / "backup", True)["backup_verified"]

    asyncio.run(run())


class Interrupted(BaseException):
    pass


@pytest.mark.parametrize(
    "point",
    ["before_first", "after_first_fsync", "during_second", "during_report", "after_report_fsync"],
)
@pytest.mark.parametrize("error_type", [RuntimeError, Interrupted])
def test_owned_application_failure_reopens_exact_durable_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, point: str, error_type: type[BaseException]
) -> None:
    async def run() -> None:
        owner, command, configuration = await prepared(tmp_path)
        runtime = owner._runtime
        allocation = runtime.allocations[command["market"]]
        reducer, append = engine._reduce_owned, runtime.store.append
        expected = capture(owner, command["market"])
        durable_fills = applications = 0

        def owned(
            state: dict[str, Any], event: dict[str, Any], context: engine.Context, **proofs: Any
        ) -> engine.Transition:
            nonlocal applications
            actual = state is allocation.state and event["type"] in ("fill", "report")
            if actual and event["type"] == "fill":
                applications += 1
                if point == "before_first" and applications == 1:
                    raise error_type("injected application interruption")
            result = reducer(state, event, context, **proofs)
            if actual and (
                (point == "during_second" and event["type"] == "fill" and applications == 2)
                or (point == "during_report" and event["type"] == "report")
            ):
                raise error_type("injected application interruption")
            return result

        def durable(record: dict[str, Any]) -> None:
            nonlocal expected, durable_fills
            append(record)
            kind = record.get("input", {}).get("type")
            if kind in ("fill", "observation"):
                expected = capture(owner, command["market"])
                durable_fills += kind == "fill"
                if (point == "after_first_fsync" and kind == "fill" and durable_fills == 1) or (
                    point == "after_report_fsync" and kind == "observation"
                ):
                    raise error_type("injected application interruption")

        monkeypatch.setattr(engine, "_reduce_owned", owned)
        monkeypatch.setattr(runtime.store, "append", durable)
        trades = [fill(command, f"part-{i}", NOW - 2 + i, ".5") for i in range(2)]
        try:
            with pytest.raises((LiveError, Interrupted), match="application interruption"):
                await owner.call(observation(command, status="closed", filled="1", trades=trades))
            assert runtime.failed
            assert (
                durable_fills
                == {
                    "before_first": 0,
                    "after_first_fsync": 1,
                    "during_second": 1,
                    "during_report": 2,
                    "after_report_fsync": 2,
                }[point]
            )
            with pytest.raises(LiveError, match="reopen"):
                await owner.call({"type": "commands"})
        finally:
            await owner.close()
            monkeypatch.setattr(engine, "_reduce_owned", reducer)
        reopened = Owner(tmp_path / "state", configuration)
        try:
            assert capture(reopened, command["market"]) == expected
            assert (
                len(reopened._runtime.allocations[command["market"]].state["fills"])
                == durable_fills
            )
            assert (await reopened.call({"type": "status"}))["recovery_hold"]
            receipt = await reopened.call({"type": "backup", "directory": str(tmp_path / "backup")})
            assert receipt["backup_verified"]
        finally:
            await reopened.close()
        assert Store.verify(tmp_path / "backup", True)["backup_verified"]

    asyncio.run(run())
