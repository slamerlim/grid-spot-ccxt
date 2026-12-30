"""Current journal ownership is required even for read-only send permission."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from grid.live.owner import LiveError, Owner
from tests.native.test_runtime import config, market, seed, start


@pytest.mark.parametrize("damage", ["replace", "truncate"])
@pytest.mark.parametrize("grouped", [False, True])
def test_send_check_refuses_journal_change_after_durable_attempt(
    tmp_path: Path, damage: str, grouped: bool
) -> None:
    async def run() -> None:
        configuration = config(tmp_path)
        owner = Owner(tmp_path / "state", configuration)
        journal = tmp_path / "state" / "transactions.bin"
        preserved = tmp_path / "preserved-transactions.bin"
        try:
            await seed(owner, market(configuration))  # type: ignore[arg-type]
            await start(owner)  # type: ignore[arg-type]
            command = (await owner.call({"type": "commands"}))[0]
            await owner.call({"type": "attempt", "id": command["id"]})
            check, field = (
                ({"type": "send_check_batch", "ids": [command["id"]]}, command["id"])
                if grouped
                else ({"type": "send_check", "id": command["id"]}, "allowed")
            )
            assert await owner.call(check) == {field: True}
            original = journal.read_bytes()
            preserved.write_bytes(original)
            if damage == "replace":
                journal.rename(tmp_path / "original-transactions.bin")
                journal.write_bytes(original)
            else:
                with journal.open("r+b") as output:
                    output.truncate(0)
            with pytest.raises(LiveError):
                await owner.call(check)
            assert not owner._runtime.store.healthy
            with pytest.raises(LiveError):
                await owner.call({"type": "status"})
            assert preserved.read_bytes() == original
        finally:
            await owner.close()

        # Preserve the failed runtime and replay a separate copy of the full
        # pre-fault journal. A recovered attempt never permits an automatic send.
        recovered_path = tmp_path / "recovered"
        recovered_path.mkdir()
        (recovered_path / "transactions.bin").write_bytes(preserved.read_bytes())
        recovered = Owner(recovered_path, configuration)
        try:
            status = await recovered.call({"type": "status"})
            assert status["recovery_hold"] is True
            assert status["commands"][command["id"]]["status"] == "attempted"
            assert await recovered.call(check) == {field: False}
        finally:
            await recovered.close()

    asyncio.run(run())
