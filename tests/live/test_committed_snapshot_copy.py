from __future__ import annotations

import asyncio
import copy
import sys
import weakref
from pathlib import Path
from types import FrameType
from typing import Any, cast

import pytest

from grid.live import runtime
from grid.live.owner import Owner
from grid.live.runtime import _copy_committed
from tests.native.test_runtime import NOW, config, market, seed


def test_snapshot_copy_preserves_shared_containers_without_sharing_source() -> None:
    leaf: dict[str, Any] = {"price": "100", "fees": [{"currency": "QUOTE", "amount": "0.1"}]}
    shared = [leaf, leaf]
    value = {"orders": shared, "same": shared, "leaf": leaf}
    cloned = _copy_committed(value)
    assert cloned == copy.deepcopy(value)
    assert cloned["orders"] is cloned["same"]
    assert cloned["orders"][0] is cloned["orders"][1] is cloned["leaf"]
    cloned["leaf"]["fees"][0]["amount"] = "999"
    assert leaf["fees"][0]["amount"] == "0.1"


def test_sparse_snapshot_copy_keeps_scalar_types_and_detaches_changed_rows() -> None:
    row = {"id": 2, "unknown": False, "elapsed": 0.125, "external_id": None}
    value = [None, row, None, row, None]
    cloned = _copy_committed(value)
    assert cloned == value and cloned is not value
    assert cloned[1] is cloned[3] and cloned[1] is not row
    assert all(type(cloned[1][key]) is type(member) for key, member in row.items())

    class Statistic(float):
        def __deepcopy__(self, memo: dict[int, Any]) -> str:
            return "copied by hook"

    assert _copy_committed({"elapsed": Statistic(1)}) == {"elapsed": "copied by hook"}


def test_snapshot_copy_bounds_shared_dag_work_and_preserves_cycles() -> None:
    value: Any = []
    value.append(value)
    cloned = _copy_committed(value)
    assert cloned is cloned[0] and cloned is not value
    value = {"value": "100"}
    for _ in range(30):
        value = [value, value]
    cloned = _copy_committed(value)
    for _ in range(30):
        assert cloned is not value and cloned[0] is cloned[1]
        cloned, value = cloned[0], value[0]
    assert cloned == value and cloned is not value


@pytest.mark.parametrize("fail", [False, True])
def test_non_wire_fallback_preserves_hook_order_and_scalar_memo_overrides(fail: bool) -> None:
    calls: list[str] = []
    scalar = "shared immutable snapshot quantity"

    class Text(str):
        def __deepcopy__(self, memo: dict[int, Any]) -> Any:
            calls.append(str(self))
            if fail:
                raise LookupError("copy hook refused")
            memo[id(scalar)] = "hook override"
            return str(self)

    value = {Text("key"): [Text("value"), scalar], "later": scalar}
    outcomes = []
    for clone in (copy.deepcopy, _copy_committed):
        calls.clear()
        try:
            result: Any = clone(value)
        except LookupError as error:
            result = str(error)
        outcomes.append((result, list(calls)))
    assert outcomes[0] == outcomes[1]
    assert outcomes[1][1] == (["value"] if fail else ["value", "key"])


def test_snapshot_copy_releases_recursive_visitor_without_gc() -> None:
    visitors: list[weakref.ReferenceType[Any]] = []

    def profile(frame: FrameType, event: str, arg: Any) -> None:
        if (
            event == "call"
            and frame.f_code.co_filename == runtime.__file__
            and frame.f_code.co_name == "visit"
            and not visitors
        ):
            visitors.append(weakref.ref(frame.f_locals["visit"]))

    previous = sys.getprofile()
    sys.setprofile(profile)
    try:
        _copy_committed({"a": ["value"]})
    finally:
        sys.setprofile(previous)
    assert len(visitors) == 1 and visitors[0]() is None


@pytest.mark.parametrize("fatal", [False, True])
def test_copy_failure_after_append_keeps_durable_state_and_requires_reopen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fatal: bool
) -> None:
    class Abort(BaseException):
        pass

    async def run() -> None:
        configuration = config(tmp_path)
        row = market(configuration)
        directory = tmp_path / "state"
        owner = Owner(directory, configuration)
        try:
            await seed(cast(Any, owner), row)
            cache = owner._runtime.committed_allocations[row["id"]]
            original = copy.deepcopy(cache)
            before = owner._runtime.store.sequence

            def fail_copy(value: Any) -> Any:
                assert owner._runtime.store.sequence > before
                raise Abort("copy interrupted") if fatal else MemoryError("copy interrupted")

            with monkeypatch.context() as patch:
                patch.setattr(runtime, "_copy_committed", fail_copy)
                with pytest.raises((Abort, Exception), match="copy interrupted"):
                    await owner.call(
                        {
                            "type": "book",
                            "market": row["id"],
                            "bid": "101",
                            "ask": "101.01",
                            "observed_ms": NOW + 1,
                        }
                    )
            assert cache == original
            assert owner._runtime.failed
            with pytest.raises(Exception, match="requires reopen"):
                await owner.call({"type": "commands"})
        finally:
            await owner.close()
        restored = Owner(directory, configuration)
        try:
            assert restored._runtime.allocations[row["id"]].context.book == {
                "bid": "101",
                "ask": "101.01",
                "observed_ms": NOW + 1,
                "generation": 1,
            }
            assert (await restored.call({"type": "status"}))["recovery_hold"] is True
        finally:
            await restored.close()

    asyncio.run(run())
