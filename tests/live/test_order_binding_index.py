"""Indexed external identities retain scope and ownership through recovery."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from grid.live.owner import LiveError, Owner
from tests.native.test_runtime import config, market, observation, seed, start


@pytest.mark.parametrize("terminal", [False, True])
@pytest.mark.parametrize("reopen", [False, True])
def test_external_id_cannot_be_reclaimed_in_its_account(
    tmp_path: Path, terminal: bool, reopen: bool
) -> None:
    async def run() -> None:
        configuration = config(tmp_path, venues=2)
        owner = Owner(tmp_path / "state", configuration)
        rows = [
            market(configuration, 0, "Z"),
            market(configuration, 0, "A"),
            market(configuration, 1, "B"),
        ]
        try:
            bridge: Any = owner
            for row in rows:
                await seed(bridge, row)
            await start(bridge)
            commands = await owner.call({"type": "commands"})
            buys = [next(c for c in commands if c["market"] == row["id"]) for row in rows]
            await owner.call({"type": "attempt_batch", "ids": [c["id"] for c in buys]})
            first = observation(buys[0], status="canceled" if terminal else "open")
            first["external_id"] = "same-exchange-order-id"
            await owner.call(first)
            if reopen:
                await owner.close()
                owner = Owner(tmp_path / "state", configuration)
            other_venue = observation(buys[2])
            other_venue["external_id"] = first["external_id"]
            await owner.call(other_venue)
            status = await owner.call({"type": "status"})
            assert [row["market"] for row in status["markets"]] == sorted(r["id"] for r in rows)
            same_account = observation(buys[1])
            same_account["external_id"] = first["external_id"]
            with pytest.raises(LiveError, match="duplicate external order claim"):
                await owner.call(same_account)
        finally:
            await owner.close()

    asyncio.run(run())
