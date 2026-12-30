"""Locally rejected unsent legs preserve ownership and durable TP ordering."""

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
from tests.native.test_runtime import NOW, config, fill, market, observation, seed, start


async def prepared(directory: Path, configuration: dict[str, Any]) -> tuple[Owner, dict[str, Any]]:
    owner = Owner(directory, configuration)
    try:
        await seed(cast(Any, owner), market(configuration))
        await start(cast(Any, owner))
        buy = (await owner.call({"type": "commands"}))[0]
        await owner.call({"type": "attempt", "id": buy["id"]})
        await owner.call(
            observation(
                buy,
                status="closed",
                filled=buy["amount"],
                trades=[fill(buy, "initial-buy", NOW - 2)],
            )
        )
        sell = next(c for c in await owner.call({"type": "commands"}) if c["side"] == "sell")
        await owner.call({"type": "attempt", "id": sell["id"]})
        await owner.call(observation(sell))
        return owner, sell
    except BaseException:
        await owner.close()
        raise


def completion(sell: dict[str, Any]) -> dict[str, Any]:
    return observation(
        sell, status="closed", filled=sell["amount"], trades=[fill(sell, "complete-tp", NOW - 1)]
    )


def test_unsent_cancel_preserves_old_snapshots_and_full_tp_reentry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        configuration = config(tmp_path)
        owner, sell = await prepared(tmp_path / "state", configuration)
        runtime = owner._runtime
        a = runtime.allocations[sell["market"]]
        unsent = [
            o["id"] for o in a.state["orders"] if o["side"] == "buy" and not engine.terminal(o)
        ]
        assert len(unsent) == 17 and all(not a.bindings[oid]["attempted"] for oid in unsent)
        committed = dict(runtime.committed_allocations)
        expected = copy.deepcopy(committed)
        response = await owner.call({"type": "status"})
        old_response = copy.deepcopy(response)
        reducer = engine._reduce_owned
        seen: list[int] = []

        def owned(
            state: dict[str, Any], event: dict[str, Any], context: engine.Context, **proofs: Any
        ) -> engine.Transition:
            if event["type"] == "report" and event["status"] == "rejected":
                assert state is a.state
                assert not a.bindings[event["order_id"]]["attempted"]
                assert committed == expected
                seen.append(event["order_id"])
            return reducer(state, event, context, **proofs)

        monkeypatch.setattr(engine, "_reduce_owned", owned)
        try:
            await owner.call(completion(sell))
            assert seen == unsent
            assert committed == expected and response == old_response
            assert all(engine.terminal(o) for o in a.state["orders"] if o["id"] in unsent)
            assert len(a.state["fills"]) == 2
            assert engine.owned_base(a.state) == 0
            commands = await owner.call({"type": "commands"})
            assert commands and all(
                c["kind"] == "PlaceLimit" and c["side"] == "buy" for c in commands
            )
            assert all(c["order_id"] not in unsent for c in commands)
            saved = await financial(owner)
            damage(response)
            damage(committed)
            assert await financial(owner) == saved
        finally:
            await owner.close()
            monkeypatch.setattr(engine, "_reduce_owned", reducer)
        reopened = Owner(tmp_path / "state", configuration)
        try:
            after = await financial(reopened)
            after["status"]["recovery_hold"] = saved["status"]["recovery_hold"]
            assert after == saved
            receipt = await reopened.call({"type": "backup", "directory": str(tmp_path / "backup")})
            assert receipt["backup_verified"]
        finally:
            await reopened.close()
        assert Store.verify(tmp_path / "backup", True)["backup_verified"]

    asyncio.run(run())


class Interrupted(BaseException):
    pass


@pytest.mark.parametrize("error_type", [RuntimeError, Interrupted])
def test_interrupted_unsent_cancel_reopens_preceding_owned_sell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error_type: type[BaseException]
) -> None:
    async def run() -> None:
        configuration = config(tmp_path)
        owner, sell = await prepared(tmp_path / "state", configuration)
        runtime = owner._runtime
        before = await financial(owner)
        sequence = runtime.store.sequence
        committed = copy.deepcopy(runtime.committed_allocations)
        reducer = engine._reduce_owned
        seen = 0

        def interrupted(
            state: dict[str, Any], event: dict[str, Any], context: engine.Context, **proofs: Any
        ) -> engine.Transition:
            nonlocal seen
            result = reducer(state, event, context, **proofs)
            if event["type"] == "report" and event["status"] == "rejected":
                seen += 1
                if seen == 2:
                    assert engine.terminal(
                        next(o for o in result.state["orders"] if o["id"] == event["order_id"])
                    )
                    raise error_type("interrupted second unsent cancellation")
            return result

        monkeypatch.setattr(engine, "_reduce_owned", interrupted)
        try:
            with pytest.raises((LiveError, Interrupted), match="second unsent cancellation"):
                await owner.call(completion(sell))
            assert seen == 2 and runtime.failed
            assert runtime.committed_allocations == committed
            assert runtime.store.sequence == sequence + int(issubclass(error_type, Exception))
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
