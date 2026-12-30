"""Order admission and actual dispatch both enforce current BUY risk facts."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, cast

import pytest

from grid.live.owner import LiveError, Owner
from tests.native.test_runtime import NOW, config, fill, market, observation, seed, start


def test_queued_buy_rechecks_spread_and_retains_reservation_on_refusal(tmp_path: Path) -> None:
    async def run() -> None:
        configuration = config(tmp_path)
        directory = tmp_path / "state"
        owner = Owner(directory, configuration)
        try:
            row = market(configuration)
            await seed(cast(Any, owner), row)
            await start(cast(Any, owner))
            before = await owner.call({"type": "status"})
            buy = (await owner.call({"type": "commands"}))[0]
            await owner.call(
                {
                    "type": "book",
                    "market": row["id"],
                    "bid": "100",
                    "ask": "102.00000001",
                    "observed_ms": NOW,
                }
            )
            with pytest.raises(LiveError, match="spread"):
                await owner.call({"type": "attempt", "id": buy["id"]})
        finally:
            await owner.close()
        restored = Owner(directory, configuration)
        try:
            status = await restored.call({"type": "status"})
            assert status["commands"] == before["commands"]
            assert status["funds"] == before["funds"]
            assert status["working_orders"] == 18
            assert status["recovery_hold"] is True
        finally:
            await restored.close()

    asyncio.run(run())


def test_spread_threshold_is_inclusive_and_does_not_block_owned_sell(tmp_path: Path) -> None:
    async def run() -> None:
        configuration = config(tmp_path)
        owner = Owner(tmp_path / "state", configuration)
        try:
            row = market(configuration)
            await seed(cast(Any, owner), row)
            await start(cast(Any, owner))
            buy = (await owner.call({"type": "commands"}))[0]
            await owner.call(
                {
                    "type": "book",
                    "market": row["id"],
                    "bid": "100",
                    "ask": "102",
                    "observed_ms": NOW,
                }
            )
            assert (await owner.call({"type": "attempt", "id": buy["id"]}))["status"] == "attempted"
            await owner.call(
                observation(
                    buy,
                    status="closed",
                    filled=buy["amount"],
                    trades=[fill(buy, "owned", NOW)],
                )
            )
            sell = next(c for c in await owner.call({"type": "commands"}) if c["side"] == "sell")
            await owner.call(
                {
                    "type": "book",
                    "market": row["id"],
                    "bid": "100",
                    "ask": "103",
                    "observed_ms": NOW,
                }
            )
            attempted = await owner.call({"type": "attempt", "id": sell["id"]})
            assert attempted["side"] == "sell" and attempted["order_type"] == "limit"
        finally:
            await owner.close()

    asyncio.run(run())
