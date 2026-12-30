"""Event-driven account recovery on all seven invented, independently funded venues."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest

from grid.exchange.account_sync import AccountSync
from grid.exchange.spot import CCXTSpotTransport
from grid.live.config import money, number
from grid.live.paper import PaperAccount, wire_id
from grid.live.store import restore
from tests.live.test_bingx_bitfinex_account import BFX
from tests.live.test_bingx_bitfinex_account import image as bb_image
from tests.live.test_gate_kucoin_account import image as gk_image
from tests.live.test_live_connections import ok
from tests.live.test_okx_htx_account import image as oh_image
from tests.live.test_private_spot import (
    bingx_spot,
    bitfinex_notification,
    gate_order,
    placement_replies,
)
from tests.live.test_readiness import top200
from tests.live.test_spot_snapshot import BTC, order
from tests.live.test_supervision import VENUES, facts, service, settings
from tests.live.test_xt_orders import xt_order, xt_reply
from tests.live.test_xt_sync_owner import image as xt_image
from tests.native.test_runtime import NOW

pytestmark = pytest.mark.usefixtures("empty_conditional_inventory")

type Row = dict[str, Any]


def native_id(venue: str, symbol: str) -> str:
    base = symbol.partition("/")[0]
    if venue == "xt":
        return base.lower() + "_usdt"
    if venue == "htx":
        return base.lower() + "usdt"
    if venue == "gate":
        return base + "_USDT"
    if venue == "bitfinex":
        return "t" + base + ":UST"
    return base + "-USDT"


async def image(a: PaperAccount, roster: dict[str, str]) -> list[Any]:
    if a.venue == "xt":
        return await xt_image(a, roster)
    if a.venue in ("htx", "okx"):
        return await oh_image(a, roster)
    if a.venue in ("gate", "kucoin"):
        replies = await gk_image(a, roster)
        if a.venue == "gate" and len(roster) == 1 and replies[1]:
            replies[1] = replies[1][0]["orders"]
        return replies
    return await bb_image(a, roster)


async def exercise(root: Path, count: int) -> list[Row]:
    cfg = settings(root, VENUES)
    top200(cfg)
    s = await service(root, cfg)
    accounts: dict[str, AccountSync] = {}
    history: list[Row] = []
    complete: dict[str, list[Any]] = {}
    rosters: dict[str, dict[str, str]] = {}

    async def step(name: str) -> Row:
        start = time.perf_counter()
        state = await s.step()
        duration = round((time.perf_counter() - start) * 1e3, 2)
        incomplete = set(VENUES) - set(state["reconciled_venues"])
        stats = {v: sync.status() for v, sync in accounts.items()}
        history.append(
            dict(
                phase=name,
                ms=duration,
                working=state["working_orders"],
                owned=sum(m["owned"] == "1" for m in state["markets"]),
                requests={v: f["requests"] for v, f in stats.items()},
            )
        )
        if name == "gap":
            assert state["recovery_hold"] and incomplete == set(VENUES)
            assert not any(row["requests"] for row in stats.values())
        else:
            assert not state["recovery_hold"] and not incomplete, (
                name,
                incomplete,
                state["hold_reason"],
                stats,
            )
            assert all(
                not sync.pending and not sync.transport._replies for sync in accounts.values()
            )
        return state

    try:
        for i in range(count):
            await s.feed(facts(cfg, i % 7, "TEST" + str(i)))
        await s.control("resume", "test", "invented", confirmed=True)
        assert (await step("grids"))["working_orders"] == count * 18
        notices = {}
        narrow = {}
        initial = {}
        for venue, a in s.accounts.items():
            roster = {o["symbol"]: native_id(venue, o["symbol"]) for o in a.orders.values()}
            assert len(roster) >= 2
            rosters[venue] = roster
            initial[venue] = await image(a, roster)
            buys = [k for k, r in a.orders.items() if r["price"] == "100"]
            a.match(buys.pop(), NOW - 1)
            trade = a.trades[0]
            notices[venue] = dict(trade, amount="999", cost="1", fees=[])
            sym = trade["symbol"]
            narrow[venue] = await image(a, {sym: roster[sym]})
            for i, cid in enumerate(buys):
                a.match(cid, NOW - 1 if venue != "bitfinex" else NOW - 2 - i)
            complete[venue] = await image(a, roster)

        async def attach(replies: dict[str, list[Any]]) -> None:
            for v, account in s.accounts.items():
                transport = CCXTSpotTransport(v, account.account, mock_responses=replies[v])
                accounts[v] = await s.watch_account(transport, rosters[v])

        await attach(initial)
        base = await step("baseline")
        assert not base["running"] and base["working_orders"] == count * 18
        for label in ("seven_fills", "duplicate"):
            for v, sync in accounts.items():
                sync.stream.inject("trades", [notices[v]])
                assert sync.transport._replies is not None
                sync.transport._replies.extend(narrow[v])
            filled = await step(label)
            assert history[-1]["owned"] == 7 and filled["working_orders"] == count * 18 - 7
            assert all(sync.status()["last_read"] == "symbols" for sync in accounts.values())
        for v, sync in accounts.items():
            sync.stream.inject("balance", {"total": {"USDT": "0"}})
            assert sync.transport._replies is not None
            sync.transport._replies.extend(complete[v])
        settled = await step("remaining_fills")
        assert history[-1]["owned"] == count and settled["working_orders"] == count * 17
        for sync in accounts.values():
            sync.stream.inject("gap")
        await step("gap")
        assert s.alerts["private_stream_degraded"] == 7
        for v, sync in accounts.items():
            # Simulate expiry of each independently jittered reconnect delay.
            assert sync.status()["retry_ms"] is not None
            sync._retry_at = time.monotonic() - 1
            assert sync.transport._replies is not None
            sync.transport._replies.extend(complete[v])
        recovered = await step("auto_reconnect")
        assert all(sync.epoch == 2 and sync.stream.ready for sync in accounts.values())
        assert not recovered["running"] and recovered["funds"] == settled["funds"]
        assert sum(a.calls["place"] for a in s.accounts.values()) == count * 18
        assert not await s.owner.call(dict(type="ready_commands"))
        await s.backup()
        assert s.backup_path and restore(s.backup_path, root / "copy")["backup_verified"]
    finally:
        await s.close()
    s = await service(root, cfg, state="copy")
    try:
        assert s.status["recovery_hold"] and not s.status["running"]
        await attach(complete)
        replay = await step("restore")
        assert replay["funds"] == settled["funds"] and not replay["running"]
        assert history[-1]["owned"] == count and replay["working_orders"] == count * 17
        return history
    finally:
        await s.close()


def test_seven_owners_replay_and_reconnect(tmp_path: Path) -> None:
    asyncio.run(exercise(tmp_path, 14))


def _buy_replies(cmd: Row, oid: str) -> list[Any]:
    """Native fixtures for unfilled BUYs and their subsequent withdrawals."""
    venue, cancel = cmd["venue"], cmd["kind"] == "Cancel"
    mid, cid = cmd["raw_id"], cmd["client_id"]
    price, qty = cmd["price"], cmd["amount"]
    if venue == "okx":
        raw = dict(order(int(oid)), clOrdId=cid, px=price, sz=qty, sCode="0", sMsg="")
        return [ok([dict(raw, state="canceled" if cancel else "live")])]
    if venue in ("htx", "kucoin"):
        ack, detail = placement_replies(venue, account="101")
        row = detail["data"]
        row.update(symbol=mid, price=price)
        if venue == "htx":
            ack["data"] = oid
            row.update(id=int(oid), amount=qty, **{"client-order-id": cid})
        else:
            ack["data"]["orderId"] = oid
            row.update(id=oid, size=qty, clientOid=cid)
        return [ack] if cancel else [ack, detail]
    if venue == "gate":
        raw = dict(gate_order(), id=oid, currency_pair=mid, text=wire_id(venue, cid))
        return [
            dict(raw, price=price, amount=qty, left=qty, status="cancelled" if cancel else "open")
        ]
    if venue == "xt":
        detail = xt_order(
            orderId=oid,
            clientOrderId=cid,
            price=price,
            origQty=qty,
            origQuoteQty=money(number(price) * number(qty)),
            state="CANCELED" if cancel else "NEW",
            leavingQty="0" if cancel else qty,
        )
        receipt = dict(cancelId="900" + oid) if cancel else dict(orderId=oid)
        return [xt_reply(receipt), xt_reply(detail)]
    if venue == "bingx":
        return [
            bingx_spot(
                "buy",
                orderId=int(oid),
                clientOrderId=cid,
                price=price,
                origQty=qty,
                status="CANCELED" if cancel else "PENDING",
            )
        ]
    assert venue == "bitfinex"
    notification = bitfinex_notification("buy", cancel)
    fields = notification[4] if cancel else notification[4][0]
    fields[0], fields[2], fields[3], fields[16] = int(oid), int(cid), mid, price
    fields[6] = fields[7] = qty
    return [notification]


@pytest.mark.parametrize("venue", VENUES)
def test_supervisor_grid_and_emergency_cancel_with_ccxt_replies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, venue: str
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, (venue,))
        s = await service(tmp_path, cfg)
        account = s.accounts[venue]
        transport = CCXTSpotTransport(venue, account.account, mock_responses=[])
        store = s.owner._runtime.store
        append = store.append
        placed: dict[str, str] = {}
        canceled: set[str] = set()

        def commit(record: Row) -> None:
            append(record)
            # A parser error could otherwise be hidden by successful account recovery.
            assert record["input"]["type"] not in ("unknown", "unsent_batch")
            if record["input"]["type"] != "attempt_batch":
                return
            for key in record["input"]["ids"]:
                cmd = record["command_changes"][key]
                cid = cmd["client_id"]
                assert cmd["status"] == "attempted" and cmd["side"] == "buy"
                if cmd["kind"] == "PlaceLimit":
                    assert cid not in placed
                    placed[cid] = str(len(placed) + 1)
                else:
                    assert cmd["kind"] == "Cancel" and cmd["external_id"] == placed[cid]
                    assert cid not in canceled
                    canceled.add(cid)
                transport.stage_mock_order(cmd["id"], _buy_replies(cmd, placed[cid]))

        try:
            await s.watch_paper_orders(transport)
            monkeypatch.setattr(store, "append", commit)
            events = facts(cfg, asset="BTC")
            events[0]["market"]["raw_id"] = BFX if venue == "bitfinex" else native_id(venue, BTC)
            await s.feed(events)
            await s.control("resume", "test", "grid", confirmed=True)
            opened = await s.step()
            assert opened["working_orders"] == opened["confirmed_open_orders"] == len(placed) == 18
            assert {cid: o["id"] for cid, o in account.orders.items()} == placed
            assert not opened["recovery_hold"]
            assert transport._mock_orders == {} and not transport._replies
            await s.control("emergency_halt", "test", "withdraw", confirmed=True)
            halted = await s.step()
            assert halted["emergency"] and not halted["running"] and not halted["recovery_hold"]
            assert halted["working_orders"] == halted["confirmed_open_orders"] == 0
            assert canceled == placed.keys()
            assert transport._mock_orders == {} and not transport._replies
            assert account.calls["place"] == account.calls["cancel"] == 18
            assert not halted["commands"] and not halted["attempted_commands"]
            assert all(o["status"] == "canceled" for o in account.orders.values())
        finally:
            await s.close()
        assert transport._closed

    asyncio.run(run())


def test_bad_xt_cancel_receipt_cannot_shift_the_next_reply_or_disrupt_peer_withdrawals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("xt", "htx"))
        s = await service(tmp_path, cfg)
        wires = {
            v: CCXTSpotTransport(v, a.account, mock_responses=[]) for v, a in s.accounts.items()
        }
        store = s.owner._runtime.store
        append = store.append
        damaged: list[tuple[str, int]] = []
        unknown: list[tuple[str, int]] = []

        def commit(record: Row) -> None:
            append(record)
            event = record["input"]
            if event["type"] == "unknown":
                unknown.append((event["market"], event["order_id"]))
            if event["type"] != "attempt_batch":
                return
            for key in event["ids"]:
                cmd = record["command_changes"][key]
                assert cmd["kind"] == "Cancel"
                replies = _buy_replies(cmd, cmd["external_id"])
                if cmd["venue"] == "xt" and not damaged:
                    # XT already took the cancellation. Its unread order lookup
                    # must never be used as the next cancellation's receipt.
                    replies[0]["result"]["cancelId"] = "invalid"
                    damaged.append((cmd["market"], cmd["order_id"]))
                wires[cmd["venue"]].stage_mock_order(cmd["id"], replies)

        try:
            for i, venue in enumerate(wires):
                events = facts(cfg, i, "BTC" if venue == "xt" else "ETH")
                market = events[0]["market"]
                market["raw_id"] = native_id(venue, market["symbol"])
                await s.feed(events)
            await s.control("resume", "test", "two grids", confirmed=True)
            assert (await s.step())["confirmed_open_orders"] == 36
            for wire in wires.values():
                await s.watch_paper_orders(wire)
            monkeypatch.setattr(store, "append", commit)
            await s.control("emergency_halt", "test", "withdraw", confirmed=True)
            halted = await s.step()
            assert len(damaged) == 1 and unknown == damaged
            assert halted["emergency"] and not halted["working_orders"] and not halted["commands"]
            assert not halted["attempted_commands"] and not halted["recovery_hold"]
            for v, wire in wires.items():
                assert wire._mock_orders == {} and not wire._replies
                assert s.accounts[v].calls["cancel"] == 18
                assert all(o["status"] == "canceled" for o in s.accounts[v].orders.values())
        finally:
            await s.close()

    asyncio.run(run())
