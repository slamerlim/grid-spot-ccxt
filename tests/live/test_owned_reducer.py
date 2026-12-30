"""Owned candidates retain public isolation and atomic-group recovery.

Detached fill preflight isolation is covered in test_fill_preflight.py.
"""

from __future__ import annotations

import asyncio
import copy
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from grid.live import engine
from grid.live.owner import LiveError, Owner
from grid.live.store import Store
from tests.live.test_engine import SCOPE, Run
from tests.live.test_fast_acknowledgements import financial, prepared
from tests.native.test_runtime import config


@pytest.mark.parametrize("scope_matches", [True, False])
def test_public_reducer_keeps_deep_alias_isolation(scope_matches: bool) -> None:
    run = Run()
    before = copy.deepcopy(run.state)
    event = {
        "type": "report",
        "scope": SCOPE if scope_matches else {**SCOPE, "cycle": "other"},
        "order_id": run.state["orders"][0]["id"],
        "status": "open",
        "cumulative": "0",
        "reconciled": True,
    }
    result = engine.reduce(run.state, event, run.context)
    assert run.state == before
    result.state["orders"][0]["fee_rule"]["rate"] = "0.9"
    assert run.state["orders"][0]["fee_rule"] == before["orders"][0]["fee_rule"]
    copied_reserve = result.state["orders"][1]["reserves"][0]["amount"]
    run.state["orders"][1]["reserves"][0]["amount"] = "999"
    assert result.state["orders"][1]["reserves"][0]["amount"] == copied_reserve
    result.state["scope"]["cycle"] = "mutated-response"
    assert run.state["scope"] == before["scope"]


def test_zero_fill_reports_use_owned_helper_only_in_atomic_open_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        owner, reports = await prepared(tmp_path / "state", config(tmp_path))
        public, owned = engine.reduce, engine._reduce_owned
        public_depth = 0
        direct: list[str] = []

        def pure(
            state: dict[str, Any], event: dict[str, Any], context: engine.Context
        ) -> engine.Transition:
            nonlocal public_depth
            public_depth += 1
            try:
                return public(state, event, context)
            finally:
                public_depth -= 1

        def private(
            state: dict[str, Any],
            event: dict[str, Any],
            context: engine.Context,
            *,
            checked_quote_reserve: Fraction | None = None,
            **proofs: Any,
        ) -> engine.Transition:
            if not public_depth:
                assert event["type"] in ("report", "reconciled")
                if event["type"] == "report":
                    assert owner._runtime._ack_changes is not None
                    assert event["status"] == "open" and event["cumulative"] == "0"
                else:
                    key = state["scope"]["allocation"]
                    assert state is owner._runtime.allocations[key].state
                direct.append(event["type"])
            return owned(
                state, event, context, checked_quote_reserve=checked_quote_reserve, **proofs
            )

        monkeypatch.setattr(engine, "reduce", pure)
        monkeypatch.setattr(engine, "_reduce_owned", private)
        try:
            await owner.call(reports[0])
            assert direct == ["reconciled"]
            direct.clear()
            committed = copy.deepcopy(owner._runtime.committed_allocations)
            append = owner._runtime.store.append

            def check_commit(record: dict[str, Any]) -> None:
                if record.get("input", {}).get("type") == "open_acknowledgements":
                    assert owner._runtime.committed_allocations == committed
                append(record)

            monkeypatch.setattr(owner._runtime.store, "append", check_commit)
            await owner.call({"type": "open_acknowledgements", "reports": reports[1:3]})
            assert direct == ["report", "reconciled", "report", "reconciled"]
            assert owner._runtime.committed_allocations != committed
            direct.clear()
            await owner.call(reports[3])
            assert direct == ["reconciled"]
        finally:
            await owner.close()

    asyncio.run(run())


class InjectedStop(BaseException):
    pass


@pytest.mark.parametrize("error_type", [RuntimeError, InjectedStop])
def test_failure_after_private_mutation_poisoned_owner_replays_original_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error_type: type[BaseException]
) -> None:
    async def run() -> None:
        configuration = config(tmp_path)
        owner, reports = await prepared(tmp_path / "state", configuration)
        before = await financial(owner)
        original = engine._reduce_owned
        mutated = False

        def fail_after_mutation(
            state: dict[str, Any], event: dict[str, Any], context: engine.Context, **proofs: Any
        ) -> engine.Transition:
            nonlocal mutated
            result = original(state, event, context, **proofs)
            if owner._runtime._ack_changes is not None and event["type"] == "report":
                assert result.state is state
                assert state["orders"][0]["acknowledged"] is True
                mutated = True
                raise error_type("injected after private mutation")
            return result

        monkeypatch.setattr(engine, "_reduce_owned", fail_after_mutation)
        try:
            with pytest.raises((LiveError, InjectedStop), match="injected after private mutation"):
                await owner.call({"type": "open_acknowledgements", "reports": reports[:2]})
            assert mutated and owner._runtime.failed
            assert owner._runtime._ack_changes is None
            with pytest.raises(LiveError, match="reopen"):
                await owner.call({"type": "status"})
        finally:
            await owner.close()
            monkeypatch.setattr(engine, "_reduce_owned", original)

        reopened = Owner(tmp_path / "state", configuration)
        try:
            after = await financial(reopened)
            assert after["status"]["recovery_hold"] is True
            after["status"]["recovery_hold"] = before["status"]["recovery_hold"]
            assert after == before
            receipt = await reopened.call({"type": "backup", "directory": str(tmp_path / "backup")})
            assert receipt["backup_verified"]
        finally:
            await reopened.close()
        assert Store.verify(tmp_path / "backup", True)["backup_verified"]
        restored = Owner(tmp_path / "backup", configuration)
        try:
            after = await financial(restored)
            after["status"]["recovery_hold"] = before["status"]["recovery_hold"]
            assert after == before
        finally:
            await restored.close()

    asyncio.run(run())
