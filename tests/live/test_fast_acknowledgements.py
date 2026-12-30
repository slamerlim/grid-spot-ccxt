"""Atomic zero-fill OPEN acknowledgements preserve sequential owner decisions."""

from __future__ import annotations

import asyncio
import copy
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from grid.live.owner import LiveError, Owner
from grid.live.store import Store, decode
from tests.native.test_runtime import NOW, config, fill, market, observation, seed, start


async def prepared(
    directory: Path, configuration: dict[str, Any], phase: str = "clean"
) -> tuple[Owner, list[dict[str, Any]]]:
    owner = Owner(directory, configuration)
    try:
        bridge: Any = owner
        for index in range(len(configuration["venues"])):
            await seed(bridge, market(configuration, index, f"ASSET{index}"))
        await start(bridge)
        commands = sorted(await owner.call({"type": "commands"}), key=lambda c: int(c["id"]))
        await owner.call({"type": "attempt_batch", "ids": [c["id"] for c in commands]})
        if phase == "owned":
            first = commands.pop(0)
            await owner.call(
                observation(
                    first,
                    status="closed",
                    filled=first["amount"],
                    trades=[fill(first, "before-open-acks", NOW)],
                )
            )
            sell = (await owner.call({"type": "commands"}))[0]
            assert sell["side"] == "sell"
            await owner.call({"type": "attempt", "id": sell["id"]})
            commands.append(sell)
        elif phase == "uncertain":
            await owner.call(
                {
                    "type": "unknown",
                    "market": commands[0]["market"],
                    "order_id": commands[0]["order_id"],
                }
            )
        elif phase == "paused":
            status = await owner.call({"type": "status"})
            await owner.call(
                {
                    "type": "pause",
                    "actor": "test",
                    "reason": "pause while reports arrive",
                    "expected_sequence": status["sequence"],
                }
            )
        reports = [
            {
                **observation(c),
                "response": "receipt",
                "symbol": c["symbol"],
                "side": c["side"],
                "order_type": "limit",
                "price": c["price"],
                "amount": c["amount"],
            }
            for c in commands
        ]
        return owner, reports
    except BaseException:
        await owner.close()
        raise


async def financial(owner: Owner) -> dict[str, Any]:
    status = await owner.call({"type": "status"})
    status.pop("sequence")
    runtime = owner._runtime
    identities = {runtime.run_id: "invented-run"}
    for key, allocation in runtime.allocations.items():
        for oid, binding in allocation.bindings.items():
            for field in ("internal_id", "client_id", "external_id"):
                value = binding[field]
                if value is not None:
                    identities[value] = f"{key}:{oid}:{field}"

    def normalized(value: Any) -> Any:
        if isinstance(value, str):
            return identities.get(value, value)
        if isinstance(value, list):
            return [normalized(item) for item in value]
        if isinstance(value, dict):
            return {key: normalized(item) for key, item in value.items()}
        return value

    result = normalized(
        {
            "status": status,
            "runtime": runtime._snapshot(),
            "allocations": {key: runtime._allocation(a) for key, a in runtime.allocations.items()},
        }
    )
    assert isinstance(result, dict)
    return result


@pytest.mark.parametrize("phase", ["clean", "owned", "uncertain", "paused"])
def test_atomic_open_reports_match_sequential_financial_state(tmp_path: Path, phase: str) -> None:
    async def run() -> None:
        configuration = config(tmp_path, venues=2)
        results = []
        for mode in ("sequential", "batch"):
            owner, reports = await prepared(tmp_path / mode, configuration, phase)
            try:
                before = (await owner.call({"type": "status"}))["sequence"]
                if mode == "batch":
                    await owner.call({"type": "open_acknowledgements", "reports": reports})
                    assert (await owner.call({"type": "status"}))["sequence"] == before + 1
                else:
                    for report in reports:
                        await owner.call(report)
                results.append(await financial(owner))
                # Repeated observations cannot alter quantities, ownership or decisions.
                if mode == "batch":
                    await owner.call({"type": "open_acknowledgements", "reports": reports})
                    assert await financial(owner) == results[-1]
                await owner.close()
                owner = Owner(tmp_path / mode, configuration)
                recovered = await financial(owner)
                assert recovered["status"]["recovery_hold"] is True
                recovered["status"]["recovery_hold"] = results[-1]["status"]["recovery_hold"]
                assert recovered == results[-1]
            finally:
                await owner.close()
        assert results[0] == results[1]

    asyncio.run(run())


@pytest.mark.parametrize(
    "invalid",
    [
        "empty",
        "over_bound",
        "duplicate",
        "filled",
        "trades",
        "canceled",
        "closed",
        "incomplete",
        "conflicting_terms",
        "duplicate_external",
    ],
)
def test_invalid_later_report_commits_no_acknowledgements(tmp_path: Path, invalid: str) -> None:
    async def run() -> None:
        configuration = config(tmp_path)
        owner, reports = await prepared(tmp_path / "state", configuration)
        before = await financial(owner)
        selected = copy.deepcopy(reports[:2])
        if invalid == "empty":
            selected = []
        elif invalid == "over_bound":
            selected = [copy.deepcopy(reports[0]) for _ in range(257)]
        elif invalid == "duplicate":
            selected[1] = copy.deepcopy(selected[0])
        elif invalid == "filled":
            selected[1]["filled"] = "1"
        elif invalid == "trades":
            selected[1]["trades"] = [{"id": "not-zero-fill"}]
        elif invalid in ("canceled", "closed"):
            selected[1]["status"] = invalid
        elif invalid == "incomplete":
            selected[1]["complete"] = False
        elif invalid == "conflicting_terms":
            selected[1]["amount"] = "999"
        else:
            selected[1]["external_id"] = selected[0]["external_id"]
        try:
            with pytest.raises(LiveError):
                await owner.call({"type": "open_acknowledgements", "reports": selected})
        finally:
            await owner.close()
        owner = Owner(tmp_path / "state", configuration)
        try:
            after = await financial(owner)
            assert after["status"]["recovery_hold"] is True
            after["status"]["recovery_hold"] = before["status"]["recovery_hold"]
            assert after == before
            assert not await owner.call({"type": "commands"})
        finally:
            await owner.close()
        records: list[dict[str, Any]] = []
        with Store(tmp_path / "state") as store:
            store.replay(records.append)
        assert not any(r.get("input", {}).get("type") == "open_acknowledgements" for r in records)

    asyncio.run(run())


def test_canceled_caller_cannot_abandon_final_acknowledgement_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        configuration = config(tmp_path)
        owner, reports = await prepared(tmp_path / "state", configuration)
        entered, release = threading.Event(), threading.Event()
        original = owner._runtime.store.append

        def append(record: dict[str, Any]) -> None:
            if record.get("input", {}).get("type") == "open_acknowledgements":
                entered.set()
                assert release.wait(5)
            original(record)

        monkeypatch.setattr(owner._runtime.store, "append", append)
        try:
            caller = asyncio.create_task(
                owner.call({"type": "open_acknowledgements", "reports": reports})
            )
            assert await asyncio.to_thread(entered.wait, 2)
            assert not caller.done()
            caller.cancel()
            with pytest.raises(asyncio.CancelledError):
                await caller
            closing = asyncio.create_task(owner.close())
            await asyncio.sleep(0)
            assert not closing.done()
            release.set()
            await closing
            owner = Owner(tmp_path / "state", configuration)
            status = await owner.call({"type": "status"})
            assert status["recovery_hold"] is True and not status["commands"]
            assert all(
                row["acknowledged"]
                for allocation in owner._runtime.allocations.values()
                for row in allocation.state["orders"]
            )
        finally:
            release.set()
            await owner.close()

    asyncio.run(run())


CHILD = r"""
import asyncio
import os
import sys
from pathlib import Path
import pytest_socket
from grid.live.owner import Owner
from grid.live.store import encode
from tests.native.test_runtime import config, market, observation, seed, start

pytest_socket.disable_socket(allow_unix_socket=True)

async def run():
    root = Path(sys.argv[1])
    configuration = config(root, venues=2)
    owner = Owner(root / "state", configuration)
    for i in range(2):
        await seed(owner, market(configuration, i, f"ASSET{i}"))
    await start(owner)
    commands = sorted(await owner.call({"type":"commands"}), key=lambda c:int(c["id"]))
    await owner.call({"type":"attempt_batch", "ids":[c["id"] for c in commands]})
    before = await owner.call({"type":"status"})
    reports = [observation(c) for c in commands]
    (root / "fixture.bin").write_bytes(encode({"before":before,"reports":reports}))
    journal = (root / "state/transactions.bin").stat()
    original = os.fsync
    def synced(fd):
        original(fd)
        current = os.fstat(fd)
        if (current.st_dev,current.st_ino)==(journal.st_dev,journal.st_ino):
            os._exit(81)
    os.fsync = synced
    await owner.call({"type":"open_acknowledgements", "reports":reports})
    raise AssertionError("acknowledgement returned before fault")

asyncio.run(run())
"""


def test_process_exit_after_acknowledgement_fsync_recovers_complete_batch(tmp_path: Path) -> None:
    child = subprocess.run(
        [sys.executable, "-c", CHILD, str(tmp_path)],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert child.returncode == 81, child.stderr
    fixture = decode((tmp_path / "fixture.bin").read_bytes())

    async def run() -> None:
        owner = Owner(tmp_path / "state", config(tmp_path, venues=2))
        try:
            status = await owner.call({"type": "status"})
            assert status["recovery_hold"] is True
            assert status["sequence"] == fixture["before"]["sequence"] + 1
            assert status["funds"] == fixture["before"]["funds"]
            assert status["working_orders"] == 36
            assert not status["commands"]
            for report in fixture["reports"]:
                allocation = owner._runtime.allocations[report["market"]]
                owned = next(o for o in allocation.state["orders"] if o["id"] == report["order_id"])
                assert owned["acknowledged"] is True and owned["filled"] == "0"
                assert (
                    allocation.bindings[report["order_id"]]["external_id"] == report["external_id"]
                )
            saved = await financial(owner)
            await owner.call({"type": "open_acknowledgements", "reports": fixture["reports"]})
            assert await financial(owner) == saved
        finally:
            await owner.close()
        assert Store.verify(tmp_path / "state")["sequence"] == fixture["before"]["sequence"] + 2

    asyncio.run(run())
