"""An allocation with no fills can still carry uncertain order ownership."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, cast

from grid.live.owner import Owner
from tests.native.test_runtime import NOW, config, fill, market, observation, seed, start


def test_unfilled_unknown_buy_blocks_global_tp_until_account_reconciliation(tmp_path: Path) -> None:
    async def run() -> None:
        configuration = config(tmp_path, venues=2)
        configuration["profile"]["configuration"]["exchange_tp_pct"] = None
        owner = Owner(tmp_path / "state", configuration)
        rows = [market(configuration, 0, "A"), market(configuration, 1, "B")]
        try:
            for row in rows:
                await seed(cast(Any, owner), row)
            await start(cast(Any, owner))
            commands = await owner.call({"type": "commands"})
            buys = [
                next(c for c in commands if c["market"] == row["id"] and c["price"] == "100")
                for row in rows
            ]
            await owner.call({"type": "attempt", "id": buys[0]["id"]})
            await owner.call(
                observation(
                    buys[0], status="closed", filled="1", trades=[fill(buys[0], "owned", NOW)]
                )
            )
            await owner.call({"type": "attempt", "id": buys[1]["id"]})
            await owner.call(
                {"type": "unknown", "market": rows[1]["id"], "order_id": buys[1]["order_id"]}
            )
            await owner.call(
                {
                    "type": "book",
                    "market": rows[0]["id"],
                    "bid": "104",
                    "ask": "104.01",
                    "observed_ms": NOW,
                }
            )
            blocked = await owner.call({"type": "tick", "now_ms": NOW})
            assert blocked["markets"][1]["owned"] == "0"
            assert blocked["markets"][1]["reconcile_reason"] is not None
            assert blocked["cycles"]["*"]["signals"] == 0

            proven = await owner.call(observation(buys[1]))
            await owner.call(
                {
                    "type": "reconcile",
                    "source": "synthetic_account",
                    "complete": True,
                    "expected_sequence": proven["sequence"],
                    "quote_balances": {
                        f"{row['venue']}:{row['account']}": "9899.8" if i == 0 else "10000"
                        for i, row in enumerate(rows)
                    },
                    "base_balances": {f"{rows[0]['venue']}:{rows[0]['account']}:A": "1"},
                    "open_clients": [buys[1]["client_id"]],
                    "unowned_orders": [],
                }
            )
            reached = await owner.call({"type": "tick", "now_ms": NOW})
            assert reached["cycles"]["*"]["signals"] == 1
            assert reached["cycles"]["*"]["completed"] == 0
        finally:
            await owner.close()

    asyncio.run(run())
