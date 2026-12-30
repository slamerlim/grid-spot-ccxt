"""Account lock identity is checked before and after returning owner authority."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import pytest

from grid.live.owner import LiveError, Owner
from tests.native.test_runtime import config, market, seed, start


@pytest.mark.parametrize("damage", ["replace", "unlink", "symlink", "hardlink"])
@pytest.mark.parametrize("operation", ["status", "send_check", "attempt_batch"])
def test_changed_account_lock_blocks_even_read_only_dispatch_check(
    tmp_path: Path, damage: str, operation: str
) -> None:
    async def run() -> None:
        configuration = config(tmp_path, venues=2)
        owner = Owner(tmp_path / "state", configuration)
        link: Path | None = None
        try:
            bridge: Any = owner
            await seed(bridge, market(configuration))
            await start(bridge)
            command = (await owner.call({"type": "commands"}))[0]
            if operation == "send_check":
                await owner.call({"type": "attempt", "id": command["id"]})
            before = owner._runtime.store.sequence
            # Damage the other venue's lock: financial ownership is global to
            # the one writer even when this command targets an intact venue.
            path, _ = owner._runtime.account_locks[1]
            if damage == "hardlink":
                os.link(path, tmp_path / "lock-alias")
            else:
                path.unlink()
                if damage == "replace":
                    path.touch()
                elif damage == "symlink":
                    target = tmp_path / "replacement-lock"
                    target.touch()
                    path.symlink_to(target)
                    link = path
            request: dict[str, Any] = {"type": operation}
            if operation == "send_check":
                request["id"] = command["id"]
            elif operation == "attempt_batch":
                request["ids"] = [command["id"]]
            with pytest.raises(LiveError):
                await owner.call(request)
            assert owner._runtime.failed
            # At most the refusal audit was appended; no attempt was admitted.
            assert owner._runtime.store.sequence <= before + 1
            if operation != "send_check":
                assert owner._runtime.commands[command["id"]]["status"] == "queued"
            with pytest.raises(LiveError, match="requires reopen"):
                await owner.call({"type": "status"})
        finally:
            await owner.close()
            # The mock account path is outside pytest's base directory.
            # Retaining the failed run's directory must not damage a rerun.
            if damage == "hardlink":
                (tmp_path / "lock-alias").unlink(missing_ok=True)
            if (
                link is not None
                and link.is_symlink()
                and link.readlink() == tmp_path / "replacement-lock"
            ):
                link.unlink()

    asyncio.run(run())


def test_account_lock_replaced_during_fsync_returns_no_send_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        configuration = config(tmp_path)
        owner = Owner(tmp_path / "state", configuration)
        bridge: Any = owner
        await seed(bridge, market(configuration))
        await start(bridge)
        command = (await owner.call({"type": "commands"}))[0]
        path, _ = owner._runtime.account_locks[0]
        original = os.fsync
        changed = False

        def sync(fd: int) -> None:
            nonlocal changed
            original(fd)
            if fd == owner._runtime.store._journal and not changed:
                changed = True
                path.unlink()
                path.touch()

        monkeypatch.setattr(os, "fsync", sync)
        try:
            with pytest.raises(LiveError, match="account lock ownership changed"):
                await owner.call({"type": "attempt", "id": command["id"]})
            assert changed and owner._runtime.failed
        finally:
            monkeypatch.setattr(os, "fsync", original)
            await owner.close()
        owner = Owner(tmp_path / "state", configuration)
        try:
            assert (await owner.call({"type": "status"}))["recovery_hold"]
            # The commit succeeded before the lock changed. Reopen must retain
            # the attempted order despite the absent successful response.
            assert owner._runtime.commands[command["id"]]["status"] == "attempted"
            assert command["id"] not in {c["id"] for c in await owner.call({"type": "commands"})}
        finally:
            await owner.close()

    asyncio.run(run())
