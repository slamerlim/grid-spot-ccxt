"""Whole-grid admission leaves room for every cancellation and aggregate SELL."""

import asyncio
from pathlib import Path
from typing import Any

import pytest

from grid.live.owner import LiveError, Owner
from grid.live.store import Store
from tests.live.test_fill_preflight import prepared
from tests.live.test_supervision import facts, service, settings
from tests.native.test_runtime import NOW, fill, observation


@pytest.mark.parametrize(("limit", "grids"), [(18, 0), (19, 1), (37, 1), (38, 2)])
def test_capacity_is_reserved_through_ack_and_reopen(
    tmp_path: Path, limit: int, grids: int
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("one", "two"))
        cfg["max_pending_commands"] = limit
        s = await service(tmp_path, cfg)
        try:
            for i, asset in enumerate(("AAA", "BBB")):
                await s.feed(facts(cfg, i, asset))
            await s.control("resume", "test", "competing grids", confirmed=True)
            status = await s.step()
            assert status["working_orders"] == 18 * grids and not status["commands"]
            for i, row in enumerate(status["markets"]):
                if i < grids:
                    assert row["reserved_quote"] != "0"
                else:
                    assert row["waiting"] == "waiting for complete grid command capacity"
                    assert row["reserved_quote"] == "0"
                    assert not s.accounts[cfg["venues"][i]["id"]].orders
            assert (await s.step())["working_orders"] == 18 * grids
            await s.control("backup", "test", "capacity", confirmed=True)
        finally:
            await s.close()
        s = await service(tmp_path, cfg)
        try:
            await s.control("resume", "test", "recheck", confirmed=True)
            assert (await s.step())["working_orders"] == 18 * grids
            halt = await s.control("emergency_halt", "test", "withdraw", confirmed=True)
            assert len(halt["commands"]) == 18 * grids
            assert all(c["kind"] == "Cancel" for c in halt["commands"].values())
            assert (await s.step())["working_orders"] == 0
        finally:
            await s.close()
        assert Store.verify(tmp_path / "state")["sequence"] > 0

    asyncio.run(run())


def test_partial_fill_and_cancel_reuse_capacity_only_after_finality(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        cfg["max_pending_commands"] = 19
        s = await service(tmp_path, cfg)
        try:
            await s.feed(facts(cfg))
            await s.control("resume", "test", "tight queue", confirmed=True)
            assert (await s.step())["working_orders"] == 18
            account = s.accounts["demo"]
            buy = next(k for k, v in account.orders.items() if v["amount"] == "2")
            await s.feed([dict(facts(cfg)[2], bid="80", ask="80.01", bids=[["80", "100"]])])
            account.match(buy, NOW - 2, amount="1")
            assert (await s.step())["working_orders"] == 19
            sell = next(k for k, v in account.orders.items() if v["side"] == "sell")
            account.delay_cancel.add(sell)
            account.match(buy, NOW - 1)
            assert (await s.step())["recovery_hold"]
            assert account.calls["place"] == 19
            assert (await s.step())["recovery_hold"]
            assert account.calls["cancel"] == 1
            account.finish_cancel(sell)
            assert not (await s.step())["recovery_hold"]
            await s.control("resume", "test", "final cancellation", confirmed=True)
            assert (await s.step())["working_orders"] == 18
            assert account.calls["place"] == 20
            assert (
                len(
                    (await s.control("emergency_halt", "test", "drain", confirmed=True))["commands"]
                )
                == 18
            )
            assert (await s.step())["working_orders"] == 0
        finally:
            await s.close()

    asyncio.run(run())


def test_full_fill_crash_cannot_strand_an_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        owner, command, cfg = await prepared(tmp_path)
        append = owner._runtime.store.append

        def interrupted(record: dict[str, Any]) -> None:
            append(record)
            if record.get("input", {}).get("type") == "fill":
                raise RuntimeError("after fill sync")

        try:
            monkeypatch.setattr(owner._runtime.store, "append", interrupted)
            with pytest.raises(LiveError, match="after fill sync"):
                await owner.call(
                    observation(
                        command,
                        status="closed",
                        filled=command["amount"],
                        trades=[fill(command, "complete", NOW)],
                    )
                )
        finally:
            await owner.close()
        owner = Owner(tmp_path / "state", cfg)
        try:
            state = await owner.call(dict(type="status"))
            assert state["recovery_hold"] and state["markets"][0]["owned"] == command["amount"]
            assert command["id"] not in state["commands"]
            assert len(state["commands"]) == state["working_orders"] == 17
        finally:
            await owner.close()

    asyncio.run(run())
