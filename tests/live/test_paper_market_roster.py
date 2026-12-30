"""Market metadata reuse must never substitute for checking an order request."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from grid.domain.numbers import DomainError
from grid.live.paper import PaperAccount
from tests.live.test_supervision import settings
from tests.native.test_runtime import NOW


def test_grid_terms_survive_incremental_account_and_public_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        a = PaperAccount(settings(tmp_path, ("okx",)), "okx")
        b = a.sdk()
        try:
            commands = [
                dict(
                    venue="okx",
                    account=a.account,
                    kind="PlaceLimit",
                    order_type="limit",
                    symbol=s + "/USDT",
                    raw_id=s + "-USDT",
                    side="buy",
                    price="100.01",
                    amount="1",
                    price_tick="0.01",
                    amount_tick="1",
                    client_id="g" + str(i).zfill(26),
                )
                for i, s in enumerate(("AAA", "BBB", "CCC"), 1)
            ]
            for cmd in commands:
                await a.prepare(cmd)
                await a.place(cmd)
            a.acknowledge((await a.snapshot())["revision"])
            installed = b._client.set_markets
            calls: list[int] = []

            def count(rows: list[Any]) -> Any:
                calls.append(len(rows))
                return installed(rows)

            monkeypatch.setattr(b._client, "set_markets", count)

            first = commands[0]
            a.match(first["client_id"], NOW, amount="0.5")
            delta = await a.snapshot()
            assert "since" in delta and len(delta["open"]) == 1
            for cmd in commands:
                await b.public_read("book", cmd["symbol"], cmd["raw_id"])
                await a.prepare(dict(cmd, side="sell"))
                assert b.recorder.frame["params"]["instId"] == cmd["raw_id"]
            assert not calls

            with pytest.raises(DomainError):
                await a.prepare(dict(first, price_tick="0.1"))
            await a.prepare(first)
            assert b._client.market(first["symbol"])["precision"]["price"] == "0.01"
            changed = dict(first, price="101", raw_id="NEW-USDT", price_tick="0.1")
            await a.prepare(changed)
            assert b.recorder.frame["params"]["instId"] == "NEW-USDT"
            assert b._client.market(first["symbol"])["precision"]["price"] == "0.1"
            await b.public_read("book", first["symbol"], first["raw_id"])
            assert b._client.market(first["symbol"])["id"] == first["raw_id"]
            assert b._client.market(first["symbol"])["precision"]["price"] != "0.1"
        finally:
            await a.close()

    asyncio.run(run())
