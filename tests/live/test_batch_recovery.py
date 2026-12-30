"""A batch attempt is durable before any caller can dispatch its returned orders."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path

import pytest

from grid.live.owner import LiveError, Owner
from grid.live.store import Store, decode
from tests.native.test_runtime import config, market, seed, start

CHILD = r"""
import asyncio
import os
import struct
import sys
from pathlib import Path
import pytest_socket
from grid.live.owner import Owner
from grid.live.store import decode, encode
from tests.native.test_runtime import config, market, seed, start

pytest_socket.disable_socket(allow_unix_socket=True)

async def run():
    root, mode = Path(sys.argv[1]), sys.argv[2]
    configuration = config(root, venues=2)
    owner = Owner(root / "state", configuration)
    try:
        await seed(owner, market(configuration, 0, "A"))
        await seed(owner, market(configuration, 1, "B"))
        await start(owner)
        commands = sorted(await owner.call({"type":"commands"}), key=lambda c:int(c["id"]))
        assert len(commands) == 36 and all(c["side"] == "buy" for c in commands)
        selected = commands if mode == "all" else [commands[0], commands[18]]
        ids = [c["id"] for c in selected]
        before = await owner.call({"type":"status"})
        fixture = {"commands":commands, "ids":ids, "before":before}
        (root / "fixture.bin").write_bytes(encode(fixture))
        journal = (root / "state" / "transactions.bin").stat()
        original = os.fsync
        def synced(fd):
            original(fd)
            current = os.fstat(fd)
            if (current.st_dev, current.st_ino) == (journal.st_dev, journal.st_ino):
                header = os.pread(fd, 88, journal.st_size)
                count = struct.unpack_from("<Q", header, 8)[0]
                record = decode(os.pread(fd, count, journal.st_size + 88))
                if record.get("input", {}).get("type") != "attempt_batch":
                    os._exit(78)
                os._exit(79)
        os.fsync = synced
        returned = await owner.call({"type":"attempt_batch", "ids":ids})
        (root / "returned.bin").write_bytes(encode(returned))
        raise AssertionError("batch acknowledgement unexpectedly returned")
    finally:
        await owner.close()

asyncio.run(run())
"""


@pytest.mark.parametrize("mode", ["all", "cross_venue_subset"])
def test_crash_after_batch_sync_retains_every_attempt_and_backup(tmp_path: Path, mode: str) -> None:
    child = subprocess.run(
        [sys.executable, "-c", CHILD, str(tmp_path), mode],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert child.returncode == 79, child.stderr
    assert not (tmp_path / "returned.bin").exists()
    fixture = decode((tmp_path / "fixture.bin").read_bytes())
    attempted = set(fixture["ids"])
    queued = {command["id"] for command in fixture["commands"]} - attempted

    async def run() -> None:
        configuration = config(tmp_path, venues=2)
        owner = Owner(tmp_path / "state", configuration)
        try:
            recovered = await owner.call({"type": "status"})
            assert recovered["recovery_hold"] is True
            assert recovered["sequence"] == fixture["before"]["sequence"] + 1
            assert recovered["funds"] == fixture["before"]["funds"]
            assert recovered["markets"] == fixture["before"]["markets"]
            for cid, command in recovered["commands"].items():
                assert command["status"] == ("attempted" if cid in attempted else "queued")
                assert command["external_id"] is None
            assert {c["id"] for c in await owner.call({"type": "commands"})} == queued
            backup = await owner.call({"type": "backup", "directory": str(tmp_path / "backup")})
            assert backup["backup_verified"] is True and backup["activated"] is False
            assert backup["sequence"] == recovered["sequence"]
        finally:
            await owner.close()

        assert Store.verify(tmp_path / "backup", True)["backup_verified"] is True
        restored = Owner(tmp_path / "backup", configuration)
        try:
            status = await restored.call({"type": "status"})
            assert status["recovery_hold"] is True
            assert status["commands"] == recovered["commands"]
            assert status["funds"] == recovered["funds"]
            assert status["markets"] == recovered["markets"]
            assert {c["id"] for c in await restored.call({"type": "commands"})} == queued
            with pytest.raises(LiveError, match="reconciled"):
                await restored.call({"type": "attempt_batch", "ids": fixture["ids"]})
        finally:
            await restored.close()

    asyncio.run(run())


def test_invalid_later_command_cannot_leave_an_earlier_attempt_after_reopen(
    tmp_path: Path,
) -> None:
    async def run() -> None:
        configuration = config(tmp_path)
        owner = Owner(tmp_path / "state", configuration)
        try:
            await seed(owner, market(configuration))  # type: ignore[arg-type]
            await start(owner)  # type: ignore[arg-type]
            before = await owner.call({"type": "status"})
            commands = await owner.call({"type": "commands"})
            with pytest.raises(LiveError):
                await owner.call(
                    {"type": "attempt_batch", "ids": [commands[0]["id"], "missing-command"]}
                )
        finally:
            await owner.close()
        reopened = Owner(tmp_path / "state", configuration)
        try:
            recovered = await reopened.call({"type": "status"})
            assert recovered["recovery_hold"] is True
            assert recovered["commands"] == before["commands"]
            assert recovered["funds"] == before["funds"]
            assert recovered["markets"] == before["markets"]
            assert {c["id"] for c in await reopened.call({"type": "commands"})} == {
                c["id"] for c in commands
            }
        finally:
            await reopened.close()

    asyncio.run(run())
