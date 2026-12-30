"""XT CCXT Pro invalidation through account-wide REST fixtures to the binary owner."""

import asyncio
from pathlib import Path
from typing import Any

import pytest

from grid.exchange.spot import CCXTSpotTransport
from grid.live.config import money, number
from grid.live.paper import PaperAccount
from grid.live.store import read_snapshot, restore
from tests.live.test_supervision import facts, service, settings
from tests.live.test_xt_account_stream import push, session
from tests.live.test_xt_orders import xt_order, xt_reply, xt_trade
from tests.native.test_runtime import NOW

type Row = dict[str, Any]


async def image(account: PaperAccount, roster: dict[str, str]) -> list[Row]:
    """Translate only the invented one-execution BUY case into native XT spot pages."""
    balances = (await account.snapshot())["balances"]
    assets = [
        dict(
            currency=code.lower(),
            availableAmount=b["free"],
            frozenAmount=b["used"],
            totalAmount=b["total"],
        )
        for code, b in balances.items()
    ]
    opened, closed, trades = [], [], []
    for row in account.orders.values():
        if row["symbol"] not in roster:
            continue
        amount, price, filled = (number(row[k]) for k in ("amount", "price", "filled"))
        assert row["side"] == "buy" and filled in (0, amount)
        raw = xt_order(
            symbol=roster[row["symbol"]],
            baseCurrency=row["symbol"].partition("/")[0].lower(),
            orderId=row["id"],
            clientOrderId=row["clientOrderId"],
            price=row["price"],
            origQty=row["amount"],
            origQuoteQty=money(amount * price),
            executedQty=row["filled"],
            leavingQty=money(amount - filled),
            tradeBase=row["filled"],
            tradeQuote=money(filled * price),
            time=NOW - 2,
            updatedTime=NOW - 1,
        )
        if row["status"] == "open":
            opened.append(raw)
        else:
            assert row["status"] == "closed" and filled == amount
            closed.append(dict(raw, state="FILLED", avgPrice=row["price"]))
    for trade in account.trades:
        if trade["symbol"] not in roster:
            continue
        fee = trade["fees"][0]
        trades.append(
            xt_trade(
                symbol=roster[trade["symbol"]],
                tradeId=trade["id"],
                orderId=trade["order"],
                price=trade["price"],
                quantity=trade["amount"],
                quoteQty=trade["cost"],
                time=trade["timestamp"],
                fee=fee["cost"],
                feeCurrency=fee["currency"].lower(),
            )
        )
    replies = [xt_reply(dict(assets=assets)), xt_reply(opened)]
    for rows in (closed, trades):
        for i in range(0, len(rows), 100):
            replies.append(xt_reply(dict(items=rows[i : i + 100], hasNext=i + 100 < len(rows))))
        replies.append(xt_reply(dict(items=[], hasNext=False)))
    return replies


async def trade_notice(monkeypatch: pytest.MonkeyPatch, trade: Row) -> list[Row]:
    async with session(monkeypatch) as (client, peer, gap):

        def watch(url: str, key: str, request: Row, channel: str, sub: Row) -> Any:
            assert key == channel == "trade::spot"
            peer.subscriptions[key] = sub
            future = peer.future(key)
            peer.on_message_callback(peer, dict(id=sub["id"], code=0, msg="SUCCESS"))
            # A contradictory quantity in the private hint must never settle cash.
            peer.on_message_callback(
                peer,
                push(
                    "trade",
                    i=int(trade["id"]),
                    oi=int(trade["order"]),
                    t=trade["timestamp"],
                    p="100",
                    q="9",
                    v="900",
                ),
            )
            return future

        client.watch = watch
        async with asyncio.timeout(2):
            rows = await client.watch_my_trades()
        assert not gap.is_set() and rows[0]["symbol"] == trade["symbol"]
        assert number(rows[0]["amount"]) == 9
        return list(rows)


def test_xt_stream_to_owner_replays_one_fill_after_gap_and_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("xt",))
        roster = {"BTC/USDT": "btc_usdt"}
        s = await service(tmp_path, cfg)
        a = s.accounts["xt"]
        try:
            await s.feed(facts(cfg, 0, "BTC"))
            await s.control("resume", "test", "invented XT", confirmed=True)
            assert (await s.step())["working_orders"] == 18
            before = await image(a, roster)
            cid = next(cid for cid, row in a.orders.items() if row["price"] == "100")
            a.match(cid, NOW - 1)
            after = await image(a, roster)
            hints = await trade_notice(monkeypatch, a.trades[0])
            t = CCXTSpotTransport("xt", a.account, mock_responses=before + after * 3)
            sync = await s.watch_account(t, roster)
            first = await s.step()
            assert not first["recovery_hold"] and not first["running"], first["hold_reason"]
            assert first["working_orders"] == 18 and first["markets"][0]["owned"] == "0"
            assert first["fixture_venues"] == ["xt"] and sync.status()["requests"] == 4
            for _ in range(2):
                sync.stream.inject("trades", hints)
                state = await s.step()
                assert not state["recovery_hold"], state["hold_reason"]
                assert state["working_orders"] == state["confirmed_open_orders"] == 17
                assert state["markets"][0]["owned"] == "1"
                assert sync.status()["last_read"] == "full" and sync.status()["requests"] == 6
                assert not await s.owner.call(dict(type="ready_commands"))
            sync.stream.inject("gap")
            held = await s.step()
            assert held["recovery_hold"] and s.alerts["private_stream_degraded"] == 1
            await sync.reconnect()
            recovered = await s.step()
            assert not recovered["recovery_hold"] and not recovered["running"]
            assert recovered["working_orders"] == 17 and recovered["markets"][0]["owned"] == "1"
            assert recovered["funds"] == state["funds"] and a.calls["place"] == 18
            assert not t._replies
            assert read_snapshot(s.workspace, "monitor.bin")["private_streams"]["xt"]["epoch"] == 2
            await s.backup()
            assert s.backup_path and restore(s.backup_path, tmp_path / "copy")["backup_verified"]
        finally:
            await s.close()
        s = await service(tmp_path, cfg, state="copy")
        try:
            assert s.status["recovery_hold"] and not s.status["running"]
            assert s.status["markets"][0]["owned"] == "1"
            t = CCXTSpotTransport("xt", a.account, mock_responses=after)
            await s.watch_account(t, roster)
            replay = await s.step()
            assert not replay["recovery_hold"] and not replay["running"]
            assert replay["working_orders"] == 17 and replay["funds"] == state["funds"]
            assert not t._replies
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("backward_update", [False, True], ids=["working", "backward-update"])
def test_xt_supervisor_finds_missing_cancel_by_bound_order_after_gap(
    tmp_path: Path, backward_update: bool
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("xt",))
        roster = {"BTC/USDT": "btc_usdt"}
        s = await service(tmp_path, cfg)
        a = s.accounts["xt"]
        try:
            await s.feed(facts(cfg, 0, "BTC"))
            await s.control("resume", "test", "invented XT", confirmed=True)
            assert (await s.step())["working_orders"] == 18
            baseline = await image(a, roster)
            raw = baseline[1]["result"][0]
            a.finish_cancel(raw["clientOrderId"])
            wallet = (await a.snapshot())["balances"]["USDT"]
            after = xt_reply(
                dict(
                    assets=[
                        dict(
                            currency="usdt",
                            availableAmount=wallet["free"],
                            frozenAmount=wallet["used"],
                            totalAmount=wallet["total"],
                        )
                    ]
                )
            )
            # No row on either list. A fresh direct lookup is still required.
            prefix = [after, xt_reply(baseline[1]["result"][1:]), baseline[2]]
            canceled = dict(raw, state="CANCELED", closed=True, leavingQty="0")
            t = CCXTSpotTransport("xt", a.account, mock_responses=baseline)
            sync = await s.watch_account(t, roster)
            first = await s.step()
            assert first["working_orders"] == 18 and not first["recovery_hold"]
            sync.stream.inject("gap")
            assert (await s.step())["recovery_hold"]
            await sync.reconnect()
            assert t._replies is not None
            bad_detail = dict(canceled, updatedTime=raw["time"] - 1) if backward_update else raw
            t._replies.extend([*prefix, xt_reply(bad_detail)])
            if backward_update:
                t._replies.append(baseline[3])  # A complete trade page cannot rescue the bad order.
            bad = await s.step()
            assert bad["recovery_hold"] and bad["working_orders"] == 18
            assert bad["funds"] == first["funds"]
            if backward_update:
                assert t._replies.popleft() == baseline[3]
            assert not t._replies
            frame = t._sdk.recorder.frame
            assert frame and frame["params"] == {"orderId": raw["orderId"]}
            t._replies.extend([*prefix, xt_reply(canceled), baseline[3]])
            recovered = await s.step()
            assert not recovered["recovery_hold"] and not recovered["running"]
            assert recovered["working_orders"] == recovered["confirmed_open_orders"] == 17
            assert sync.status()["requests"] == 5 and not t._replies
            assert a.calls["place"] == 18
            await s.backup()
            assert s.backup_path and restore(s.backup_path, tmp_path / "copy")["backup_verified"]
            assert (tmp_path / "copy/transactions.bin").read_bytes() == (
                s.backup_path / "transactions.bin"
            ).read_bytes()
        finally:
            await s.close()

    asyncio.run(run())
