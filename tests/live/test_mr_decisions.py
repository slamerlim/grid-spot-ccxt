"""MR quote timing, same-asset admission and held-grid withdrawal, offline only."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest

from grid.live.mr import HOUR, MINUTE
from grid.live.owner import LiveError, Owner
from grid.native.connection import OfflineGateway, SyntheticAccount
from tests.live.test_mr_paper import bars, prepare, quote, settings, tick
from tests.native.test_runtime import NOW, fill, market, observation, start

type Row = dict[str, Any]


async def posted(o: Owner, gateway: OfflineGateway) -> list[Row]:
    orders = await o.call({"type": "commands"})
    assert len(orders) > 10
    assert [int(c["id"]) for c in orders] == list(range(1, len(orders) + 1))
    for cmd in orders:
        await gateway.dispatch(cmd["id"])
    return cast(list[Row], orders)


async def filled(o: Owner, buy: Row, at: int) -> None:
    await o.call(
        observation(
            buy,
            status="closed",
            filled=buy["amount"],
            trades=[fill(buy, buy["client_id"], at)],
        )
    )


@pytest.mark.parametrize("dip", ["100", "104"])
def test_intervening_quote_interrupts_or_lowers_rise(tmp_path: Path, dip: str) -> None:
    async def run() -> None:
        c = settings(tmp_path)
        o = Owner(tmp_path / "state", c)
        try:
            key = await prepare(o, c)
            await posted(o, OfflineGateway(o, SyntheticAccount()))
            await tick(o, key, "110", 1)
            await tick(o, key, "110", 2)
            await quote(o, key, dip, NOW + 150_000)
            assert not await o.call({"type": "commands"})
            for minute in range(3, 7):
                status = await tick(o, key, "110", minute)
            m = status["markets"][0]
            if dip == "100":
                assert m["mr_rise"]["since"] == NOW + 3 * MINUTE
                assert not status["commands"]
            else:
                assert m["mr_replace"] == "104"
                assert all(x["kind"] == "Cancel" for x in status["commands"].values())
        finally:
            await o.close()

    asyncio.run(run())


def test_intervening_quote_interrupts_both_exit_holds(tmp_path: Path) -> None:
    async def run() -> None:
        c = settings(tmp_path)
        o = Owner(tmp_path / "state", c)
        try:
            key = await prepare(o, c)
            gateway = OfflineGateway(o, SyntheticAccount())
            buys = await posted(o, gateway)
            await filled(o, buys[0], NOW)
            for minute in (1, 2):
                before = await tick(o, key, "700", minute)
            assert all(x["since"] == NOW + MINUTE for x in before["cycles"].values())
            await quote(o, key, "95", NOW + 150_000)
            after = await o.call({"type": "status"})
            assert all(x["since"] is None for x in after["cycles"].values())
            assert after["commands"] == before["commands"]
            for minute in range(3, 18):
                status = await tick(o, key, "700", minute)
                assert not any(x["signals"] for x in status["cycles"].values())
            assert (await tick(o, key, "700", 18))["cycles"]["*"]["signals"] == 1
        finally:
            await o.close()

    asyncio.run(run())


@pytest.mark.parametrize("late", [False, True])
def test_reselection_resumes_only_remaining_levels(tmp_path: Path, late: bool) -> None:
    async def run() -> None:
        c = settings(tmp_path)
        o = Owner(tmp_path / "state", c)
        try:
            key = await prepare(o, c)
            gateway = OfflineGateway(o, SyntheticAccount())
            buys = await posted(o, gateway)
            await filled(o, buys[0], NOW)
            (sell,) = await o.call({"type": "commands"})
            await gateway.dispatch(sell["id"])
            await tick(o, key, "95", 61)
            cancels = await o.call({"type": "commands"})
            assert len(cancels) == len(buys) - 1
            data = bars(key)
            for row in data["rows"]:
                row[0] += HOUR
            await o.call(dict(data, observed_ms=NOW + 61 * MINUTE))
            selected = await tick(o, key, "95", 62)
            assert selected["markets"][0]["selected"]
            assert await o.call({"type": "commands"}) == cancels
            for n, cancel in enumerate(cancels):
                if n == 0 and late:
                    await filled(o, buys[1], NOW + 62 * MINUTE)
                else:
                    await gateway.dispatch(cancel["id"])
                if n + 1 < len(cancels):
                    assert not any(
                        x["side"] == "buy" and x["kind"] == "PlaceLimit"
                        for x in await o.call({"type": "commands"})
                    )
            if late:
                (cancel_sell,) = await o.call({"type": "commands"})
                assert cancel_sell["kind"] == "Cancel" and cancel_sell["side"] == "sell"
                await gateway.dispatch(cancel_sell["id"])
            await tick(o, key, "95", 63)
            queued = await o.call({"type": "commands"})
            expected = buys[2 if late else 1 :]
            assert [x["price"] for x in queued if x["side"] == "buy"] == [
                x["price"] for x in expected
            ]
            assert (await o.call({"type": "status"}))["working_orders"] == len(expected) + 1
        finally:
            await o.close()

    asyncio.run(run())


@pytest.mark.parametrize("result", ["cancel", "late", "unknown"])
def test_empty_ladder_does_not_win_rank_by_ownership(tmp_path: Path, result: str) -> None:
    async def run() -> None:
        c = settings(tmp_path, 2)
        o = Owner(tmp_path / "state", c)
        try:
            keys = [market(c, i)["id"] for i in range(2)]
            for i, key in enumerate(keys):
                m = market(c, i)
                # The cheaper grid wins initially. The next review's wick
                # penalty must override it, regardless of outstanding orders.
                if i == 0:
                    m["rules"]["min_cost"] = "80"
                await o.call(dict(type="market", market=m))
                await o.call(bars(key))
                await quote(o, key, "100", NOW)
            await start(cast(Any, o))
            gateway = OfflineGateway(o, SyntheticAccount())
            buys = await posted(o, gateway)
            assert all(x["market"] == keys[0] for x in buys)
            if result == "unknown":
                await o.call(
                    {"type": "unknown", "market": keys[0], "order_id": buys[0]["order_id"]}
                )
            for i, key in enumerate(keys):
                data = bars(key, spikes=i == 0)
                for row in data["rows"]:
                    row[0] += HOUR
                await o.call(dict(data, observed_ms=NOW + HOUR))
                await quote(o, key, "100", NOW + HOUR)
            status = await o.call({"type": "tick", "now_ms": NOW + HOUR})
            assert [x["selected"] for x in status["markets"]] == [False, True]
            assert status["markets"][1]["waiting"] == "owned_on_other_venue"
            cancels = await o.call({"type": "commands"})
            assert len(cancels) == len(buys) - (result == "unknown")
            assert all(x["kind"] == "Cancel" for x in cancels)
            for n, cancel in enumerate(cancels):
                if n == 0 and result == "late":
                    await filled(o, buys[0], NOW + HOUR)
                else:
                    await gateway.dispatch(cancel["id"])
            await tick(o, keys[1], "100", 61)
            if result == "unknown":
                assert not await o.call({"type": "commands"})
                await o.call(observation(buys[0]))
                (cancel,) = await o.call({"type": "commands"})
                assert cancel["kind"] == "Cancel" and cancel["order_id"] == buys[0]["order_id"]
                await gateway.dispatch(cancel["id"])
                await tick(o, keys[1], "100", 62)
            queued = await o.call({"type": "commands"})
            if result == "late":
                assert [(x["side"], x["market"]) for x in queued] == [("sell", keys[0])]
            else:
                assert len(queued) == len(buys) and all(x["market"] == keys[1] for x in queued)
        finally:
            await o.close()

    asyncio.run(run())


def test_sell_queued_before_remaining_unattempted_levels(tmp_path: Path) -> None:
    async def run() -> None:
        c = settings(tmp_path)
        o = Owner(tmp_path / "state", c)
        try:
            await prepare(o, c)
            buys = await o.call({"type": "commands"})
            await OfflineGateway(o, SyntheticAccount()).dispatch(buys[0]["id"])
            await filled(o, buys[0], NOW)
            sell, *queued = await o.call({"type": "commands"})
            assert sell["side"] == "sell" and queued == buys[1:]
        finally:
            await o.close()

    asyncio.run(run())


@pytest.mark.parametrize("price", ["95", "96"])
def test_first_buy_must_still_be_below_bid(tmp_path: Path, price: str) -> None:
    async def run() -> None:
        c = settings(tmp_path)
        o = Owner(tmp_path / "state", c)
        try:
            key = await prepare(o, c)
            first = (await o.call({"type": "commands"}))[0]
            assert Decimal(first["price"]) == 96
            await quote(o, key, price, NOW)
            before = await o.call({"type": "status"})
            with pytest.raises(LiveError, match="below the bid"):
                await o.call({"type": "attempt", "id": first["id"]})
            await o.close()
            o = Owner(tmp_path / "state", c)
            after = await o.call({"type": "status"})
            assert after["recovery_hold"]
            assert before["commands"] == after["commands"]
            assert before["funds"] == after["funds"]
        finally:
            await o.close()

    asyncio.run(run())
