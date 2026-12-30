"""Detached validation preserves durable fill ordering and candidate isolation."""

from __future__ import annotations

import asyncio
import copy
from pathlib import Path
from typing import Any

import pytest

from grid.live import engine
from grid.live.config import money, number
from grid.live.owner import LiveError, Owner
from grid.live.store import Store
from tests.native.test_runtime import NOW, config, fill, market, observation, seed, start


async def prepared(path: Path) -> tuple[Owner, dict[str, Any], dict[str, Any]]:
    configuration = config(path)
    owner = Owner(path / "state", configuration)
    try:
        bridge: Any = owner
        await seed(bridge, market(configuration))
        await start(bridge)
        command = (await owner.call({"type": "commands"}))[0]
        await owner.call({"type": "attempt", "id": command["id"]})
        return owner, command, configuration
    except BaseException:
        await owner.close()
        raise


@pytest.mark.parametrize("fee_breach", [False, True])
def test_multiple_fills_keep_discarded_candidates_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fee_breach: bool
) -> None:
    async def run() -> None:
        owner, command, configuration = await prepared(tmp_path)
        allocation = owner._runtime.allocations[command["market"]]
        old = allocation.state
        nested = {key: copy.deepcopy(old[key]) for key in ("orders", "fills", "lots", "scope")}
        trades = [fill(command, f"partial-{i}", NOW - 4 + i, ".25") for i in range(4)]
        if fee_breach:
            trades[-1]["fees"][0]["cost"] = "1"
        request = observation(command, status="closed", filled="1", trades=trades)
        request_before = copy.deepcopy(request)
        public, owned = engine.reduce, engine._reduce_owned
        depth = 0
        candidates: list[dict[str, Any]] = []

        def pure(
            state: dict[str, Any], event: dict[str, Any], context: engine.Context
        ) -> engine.Transition:
            nonlocal depth
            depth += 1
            try:
                return public(state, event, context)
            finally:
                depth -= 1

        def private(
            state: dict[str, Any], event: dict[str, Any], context: engine.Context, **proofs: Any
        ) -> engine.Transition:
            result = owned(state, event, context, **proofs)
            if not depth and event["type"] in ("fill", "report") and state is not allocation.state:
                assert state["orders"] is not allocation.state["orders"]
                candidates.append(result.state)
            return result

        monkeypatch.setattr(engine, "reduce", pure)
        monkeypatch.setattr(engine, "_reduce_owned", private)
        try:
            before = (await owner.call({"type": "status"}))["sequence"]
            after = await owner.call(request)
            assert after["sequence"] == before + 6
            assert request == request_before and len(candidates) == 5
            assert {key: old[key] for key in nested} == nested
            assert len(allocation.state["fills"]) == 4
            assert engine.owned_base(allocation.state) == 1
            assert allocation.state["orders"][0]["filled"] == "1"
            sells = [c for c in await owner.call({"type": "commands"}) if c["side"] == "sell"]
            assert len(sells) == (0 if fee_breach else 1)
            if fee_breach:
                assert allocation.state["reconcile_reason"] == "actual fee exceeds forecast"
            committed = copy.deepcopy(owner._runtime.committed_allocations)
            current = copy.deepcopy(allocation.state)
            for candidate in candidates:
                candidate["orders"][0]["price"] = "999"
                candidate["orders"][0]["reserves"][0]["amount"] = "999"
                candidate["fills"][0]["amount"] = "999"
                candidate["lots"][0]["quantity"] = "999"
                candidate["scope"]["cycle"] = "hostile-discarded-candidate"
            assert allocation.state == current
            assert owner._runtime.committed_allocations == committed
        finally:
            await owner.close()
            monkeypatch.setattr(engine, "reduce", public)
            monkeypatch.setattr(engine, "_reduce_owned", owned)
        reopened = Owner(tmp_path / "state", configuration)
        try:
            assert reopened._runtime.allocations[command["market"]].state == current
            assert (await reopened.call({"type": "status"}))["recovery_hold"]
        finally:
            await reopened.close()

    asyncio.run(run())


@pytest.mark.parametrize("defect", ["second_fill", "final_report"])
def test_late_preflight_refusal_keeps_original_durable_state(tmp_path: Path, defect: str) -> None:
    async def run() -> None:
        owner, command, configuration = await prepared(tmp_path)
        allocation = owner._runtime.allocations[command["market"]]
        original = copy.deepcopy(allocation.state)
        bindings = copy.deepcopy(allocation.bindings)
        commands = copy.deepcopy(owner._runtime.commands)
        committed = copy.deepcopy(owner._runtime.committed_allocations)
        before = await owner.call({"type": "status"})
        trades = [fill(command, f"partial-{i}", NOW - 2 + i, ".25") for i in range(2)]
        status = "open"
        if defect == "second_fill":
            price = number(command["price"]) + 1
            trades[1]["price"] = money(price)
            trades[1]["cost"] = money(price * number(trades[1]["amount"]))
        else:
            status = "closed"
        try:
            with pytest.raises(LiveError, match="validation refused"):
                await owner.call(observation(command, status=status, filled=".5", trades=trades))
            assert owner._runtime.failed
            assert owner._runtime.committed_allocations == committed
            assert allocation.bindings == bindings and owner._runtime.commands == commands
            for key in ("orders", "fills", "lots", "scope", "fee_balances"):
                assert allocation.state[key] == original[key]
            # Preserve the original pool transfer before validation. This owner
            # is poisoned; replay restores its original durable balances.
            account = allocation.market["venue"] + ":" + allocation.market["account"]
            assert owner._runtime.funds[account] == 0
            assert number(allocation.state["quote_cash"]) == number(
                original["quote_cash"]
            ) + number(before["funds"][account])
            with pytest.raises(LiveError, match="reopen"):
                await owner.call({"type": "status"})
        finally:
            await owner.close()
        reopened = Owner(tmp_path / "state", configuration)
        try:
            after = await reopened.call({"type": "status"})
            assert after["sequence"] == before["sequence"] + 1
            assert after["funds"] == before["funds"] and after["markets"] == before["markets"]
            assert after["recovery_hold"]
            assert reopened._runtime.allocations[command["market"]].state == original
            assert reopened._runtime.allocations[command["market"]].bindings == bindings
            receipt = await reopened.call({"type": "backup", "directory": str(tmp_path / "backup")})
            assert receipt["backup_verified"]
        finally:
            await reopened.close()
        assert Store.verify(tmp_path / "backup", True)["backup_verified"]

    asyncio.run(run())
