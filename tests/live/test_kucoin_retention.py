"""Classic KuCoin HF expires canceled orders at two days and filled orders at seven."""

from __future__ import annotations

import asyncio
import multiprocessing
from pathlib import Path
from typing import Any

import pytest
import pytest_socket

from grid.exchange.spot import CCXTSpotTransport
from grid.live import engine
from grid.live.config import money, number
from grid.live.owner import LiveError, Owner
from grid.live.store import Store, restore
from grid.live.supervisor import PaperSupervisor
from tests.live.test_private_recovery import _native_account
from tests.live.test_private_spot import placement_replies, provide_kucoin_conditional_inventory
from tests.live.test_private_traffic import unpaced
from tests.live.test_spot_snapshot import BTC, MID
from tests.live.test_supervision import facts, service, settings
from tests.native.test_runtime import NOW, config, fill, market, observation, seed, start

type Row = dict[str, Any]

ROSTER = {BTC: MID}
DAY = 86_400_000
pytestmark = pytest.mark.usefixtures("empty_conditional_inventory")


def reply(**data: Any) -> Row:
    return dict(code="200000", data=data)


async def settle(
    root: Path,
    cfg: Row,
    *,
    leave_pending: bool = False,
    leave_active: bool = False,
    finish_after_checkpoint: bool = False,
) -> tuple[Row, dict[str, Row], list[Row], Row]:
    supervisor = await service(root, cfg)
    try:
        events = facts(cfg, 0, "BTC")
        events[0]["market"]["raw_id"] = MID
        await supervisor.feed(events)
        await supervisor.control("resume", "test", "mock", confirmed=True)
        assert (await supervisor.step())["working_orders"] == 18
        account = supervisor.accounts["kucoin"]
        full, partial, pending, *_ = account.orders
        await supervisor.control("pause", "test", "mock", confirmed=True)
        account.match(partial, NOW - 1, amount="0.5")
        account.match(full, NOW)
        if leave_pending:
            account.delay_cancel.add(pending)
        if not leave_active:
            await supervisor.control("cancel_buys", "test", "mock", confirmed=True)
        status = await supervisor.step()
        assert status["working_orders"] == (17 if leave_active else int(leave_pending))
        assert status["markets"][0]["owned"] == "1.5"
        if finish_after_checkpoint:
            # Advance the independent paper venue after the writer's checkpoint.
            assert leave_active
            account.finish_cancel(partial)
        wallet = dict(
            code="200000",
            data=[
                dict(
                    type="trade",
                    currency=asset,
                    balance=b["total"],
                    available=b["free"],
                    holds=b["used"],
                )
                for asset, b in account.balances().items()
            ],
        )
        trades = [
            dict(
                id=1_000_000_000 - i,
                tradeId=t["id"],
                orderId=t["order"],
                symbol=MID,
                type="limit",
                tradeType="TRADE",
                side=t["side"],
                price=t["price"],
                size=t["amount"],
                funds=t["cost"],
                createdAt=t["timestamp"],
                liquidity="maker",
                fee=t["fees"][0]["cost"],
                feeCurrency=t["fees"][0]["currency"],
            )
            for i, t in enumerate(reversed(account.trades))
        ]
        by_order = {t["orderId"]: t for t in trades}
        orders = {}
        for order in account.orders.values():
            oid = order["id"]
            trade = by_order.get(oid)
            open_, canceled = order["status"] == "open", order["status"] == "canceled"
            remainder = money(number(order["amount"]) - number(order["filled"]))
            template = placement_replies("kucoin")[1]["data"]
            orders[oid] = dict(
                template,
                id=oid,
                clientOid=order["clientOrderId"],
                price=order["price"],
                size=order["amount"],
                dealSize=order["filled"],
                dealFunds=trade["funds"] if trade else "0",
                fee=trade["fee"] if trade else "0",
                feeCurrency="USDT",
                active=open_,
                cancelExist=canceled,
                remainSize=remainder if open_ else "0",
                cancelledSize=remainder if canceled else "0",
                createdAt=NOW - 2,
                lastUpdatedAt=NOW,
                timeInForce="GTC",
            )
        if not leave_pending and not leave_active:
            await supervisor.backup()
            assert supervisor.backup_path
            assert restore(supervisor.backup_path, root / "copy")["backup_verified"]
            original = (root / "state" / "transactions.bin").read_bytes()
            restored = (root / "copy" / "transactions.bin").read_bytes()
            assert restored and original.startswith(restored)
        return wallet, orders, trades, status
    finally:
        await supervisor.close()


def pages(wallet: Row, opened: list[Row], details: list[Row], trades: list[Row]) -> list[Row]:
    return [
        wallet,
        reply(
            currentPage=1,
            totalPage=int(bool(opened)),
            totalNum=len(opened),
            pageSize=50,
            items=opened,
        ),
        reply(items=[]),
        *details,
        *([reply(items=trades, lastId=trades[-1]["id"])] if trades else []),
        reply(items=[]),
    ]


async def reopen(
    root: Path,
    cfg: Row,
    folder: str,
    wallet: Row,
    orders: dict[str, Row],
    trades: list[Row],
    age: int,
    *,
    missing: str | None = None,
) -> tuple[Row, list[str], Row]:
    owner = Owner(root / folder, cfg)
    supervisor = PaperSupervisor(owner, root / "work", clock=lambda: NOW + age)
    try:
        account = supervisor.accounts["kucoin"]
        plan = await owner._inspect_private("kucoin", account.account, NOW + age)
        opened = [row for oid, row in orders.items() if row["active"] and oid != missing]
        details = [
            dict(code="400100", msg="Order not found") if oid == missing else reply(**orders[oid])
            for oid in plan["known"]
            if not orders[oid]["active"] or oid == missing
        ]
        transport = CCXTSpotTransport(
            "kucoin", account.account, mock_responses=pages(wallet, opened, details, trades)
        )
        order = transport._order
        lookups: list[str] = []

        async def lookup(symbol: str, raw: str, oid: str, *, terminal: bool = False) -> Row:
            assert terminal and (symbol, raw) == (BTC, MID)
            lookups.append(oid)
            return await order(symbol, raw, oid, terminal=terminal)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(transport, "_order", lookup)
            await supervisor.watch_account(transport, ROSTER)
            status = await supervisor.start()
        assert not status["running"]
        if not status["recovery_hold"]:
            assert not transport._replies
        assert account.calls["place"] == account.calls["cancel"] == 0
        return status, lookups, plan
    finally:
        await supervisor.close()


def assert_balance(current: Row, prior: Row) -> None:
    assert current["funds"] == prior["funds"]
    for field in ("owned", "cost", "reserved_quote"):
        assert current["markets"][0][field] == prior["markets"][0][field]


def restored_process(root: Path, cfg: Row, wallet: Row, orders: dict[str, Row], prior: Row) -> None:
    pytest_socket.disable_socket(allow_unix_socket=True)
    with pytest.MonkeyPatch.context() as patch:
        provide_kucoin_conditional_inventory(patch)
        status, lookups, plan = asyncio.run(
            reopen(root, cfg, "copy", wallet, orders, [], 7 * DAY + 1)
        )
    assert not status["recovery_hold"], status["hold_reason"]
    assert not lookups and plan["archived"] == dict.fromkeys(orders, BTC)
    assert_balance(status, prior)


def test_kucoin_canceled_and_filled_only_age_out_after_their_own_cutoffs(tmp_path: Path) -> None:
    async def run() -> tuple[Row, Row, dict[str, Row], Row]:
        cfg = settings(tmp_path, ("kucoin",))
        wallet, orders, trades, prior = await settle(tmp_path, cfg)
        filled, partial_cancel = trades
        assert orders[partial_cancel["orderId"]]["cancelExist"] is True
        for age, expected, matches in (
            (2 * DAY, set(orders), trades),
            (2 * DAY + 1, {filled["orderId"]}, trades),
            (7 * DAY, {filled["orderId"]}, [filled]),
            (7 * DAY + 1, set(), []),
        ):
            status, lookups, plan = await reopen(
                tmp_path, cfg, "state", wallet, orders, matches, age
            )
            assert not status["recovery_hold"], (age, status["hold_reason"])
            assert set(lookups) == plan["known"].keys() == expected
            assert plan["archived"] == {oid: BTC for oid in orders.keys() - expected}
            assert len(lookups) == len(expected) and not status["working_orders"]
            assert_balance(status, prior)
        return cfg, wallet, orders, prior

    cfg, wallet, orders, prior = asyncio.run(run())
    child = multiprocessing.get_context("spawn").Process(
        target=restored_process, args=(tmp_path, cfg, wallet, orders, prior)
    )
    child.start()
    try:
        child.join(30)
        assert child.exitcode == 0
    finally:
        if child.is_alive():
            child.kill()
            child.join()
        child.close()
    for folder in ("state", "copy"):
        records: list[Row] = []
        with Store(tmp_path / folder) as journal:
            journal.replay(records.append)
        assert (
            sum(
                len(row.get("fill_receipts", {})) + (row["input"]["type"] == "fill")
                for row in records
            )
            == 2
        )


@pytest.mark.parametrize("pending", [False, True])
def test_old_kucoin_order_still_requires_live_evidence(tmp_path: Path, pending: bool) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("kucoin",))
        wallet, orders, trades, prior = await settle(
            tmp_path, cfg, leave_pending=pending, leave_active=not pending
        )
        active = {oid: BTC for oid, row in orders.items() if row["active"]}
        missing = next(iter(active))
        if not pending:
            retained = [trade for trade in trades if trade["orderId"] in active]
            current, confirmed, _ = await reopen(
                tmp_path, cfg, "state", wallet, orders, retained, 8 * DAY
            )
            assert not current["recovery_hold"] and not confirmed
            assert_balance(current, prior)
        held, lookups, plan = await reopen(
            tmp_path, cfg, "state", wallet, orders, [], 8 * DAY, missing=missing
        )
        assert plan["known"] == active and missing not in plan["archived"]
        assert held["recovery_hold"] and lookups == [missing]
        assert held["working_orders"] == prior["working_orders"]
        assert_balance(held, prior)

    asyncio.run(run())


def test_private_kucoin_retained_fill_must_match_the_exact_committed_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("kucoin",))
        wallet, orders, trades, _ = await settle(tmp_path, cfg)
        filled, partial_cancel = trades
        owner = Owner(tmp_path / "state", cfg)
        journal = tmp_path / "state" / "transactions.bin"
        prior = journal.read_bytes()
        now = NOW + 2 * DAY + 1
        account = cfg["venues"][0]["account"]
        try:
            for change in (None, {"fee": "0.2"}, {"tradeId": "989898989"}):
                matches = [filled, partial_cancel if change is None else partial_cancel | change]
                packets = pages(wallet, [], [reply(**orders[filled["orderId"]])], matches)
                with monkeypatch.context() as patch:
                    async with _native_account(
                        patch, "kucoin", False, roster=ROSTER, replies=packets, account=account
                    ) as (sync, _, wire, _):
                        patch.setattr(sync, "_clock", lambda: now)
                        patch.setattr(sync.transport._client, "throttle", unpaced)
                        budget = (
                            len(packets) + 3
                        )  # Both conditional inventories and closing wallet.
                        if change is None:
                            result = await sync.inspect(owner, max_requests=budget)
                            assert not result["complete"] and sync._checked is not None
                            assert result["executions"] == 2 and result["new_executions"] == 0
                            assert len(wire.sent) == budget + 1 and not wire.replies  # WS token.
                        else:
                            with pytest.raises(
                                LiveError, match="private account inspection refused"
                            ):
                                await sync.inspect(owner, max_requests=budget)
                        assert [p for p in wire.sent if p.startswith("/api/v1/hf/orders/")] == [
                            "/api/v1/hf/orders/active/page",
                            "/api/v1/hf/orders/done",
                            f"/api/v1/hf/orders/{filled['orderId']}",
                        ]
                        assert journal.read_bytes() == prior
        finally:
            await owner.close()

    asyncio.run(run())


def test_kucoin_already_posted_full_fill_needs_a_later_definitive_order_report(
    tmp_path: Path,
) -> None:
    async def run() -> None:
        cfg = config(tmp_path)
        cfg["venues"][0]["id"] = "kucoin"
        owner = Owner(tmp_path / "state", cfg)
        oid = "6717422bd51c29000775ea03"
        try:
            bridge: Any = owner
            await seed(bridge, market(cfg))
            await start(bridge)
            command = (await owner.call(dict(type="commands")))[0]
            await owner.call(dict(type="attempt", id=command["id"]))
            allocation = owner._runtime.allocations[command["market"]]
            t = fill(command, "1", NOW - 1) | {"order": oid}
            report = observation(command, status="closed", filled="1", trades=[t]) | {
                "external_id": oid
            }
            await owner.call(dict(report, complete=False))
            assert engine.terminal(allocation.state["orders"][0])
            assert owner._runtime._order_lookups(["kucoin"], NOW + 8 * DAY)[0]["kucoin"] == {
                oid: command["symbol"]
            }
            await owner.call(report)
            assert len(allocation.state["fills"]) == 1
        finally:
            await owner.close()
        reopened = Owner(tmp_path / "state", cfg)
        try:
            known, archived = reopened._runtime._order_lookups(["kucoin"], NOW + 7 * DAY)
            assert known["kucoin"] == {oid: command["symbol"]} and not archived
            known, archived = reopened._runtime._order_lookups(["kucoin"], NOW + 7 * DAY + 1)
            assert not known["kucoin"] and archived["kucoin"] == {oid: command["symbol"]}
        finally:
            await reopened.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "case",
    [
        "expired",
        "still_retained",
        "changed_cost",
        "changed_fee",
        "missing_fee",
        "unposted",
        "new_fill",
    ],
)
def test_current_kucoin_cancellation_using_retained_receipts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("kucoin",))
        wallet, orders, trades, _ = await settle(tmp_path, cfg, leave_active=True)
        full, old_partial = trades
        oid = old_partial["orderId"]
        now = NOW + (7 * DAY - 1 if case == "still_retained" else 8 * DAY)
        row = orders[oid]
        assert row["active"] and row["dealSize"] == "0.5"
        released = number(row["remainSize"]) * number(row["price"])
        row.update(
            active=False,
            cancelExist=True,
            cancelledSize=row["remainSize"],
            remainSize="0",
            lastUpdatedAt=now - 1,
        )
        cash = next(balance for balance in wallet["data"] if balance["currency"] == "USDT")
        cash["holds"] = money(number(cash["holds"]) - released)
        cash["available"] = money(number(cash["available"]) + released)
        returned = [full] if case == "still_retained" else []
        if case == "changed_cost":
            row["dealFunds"] = "47.51"
        elif case == "changed_fee":
            row["fee"] = "0.096"
        elif case == "missing_fee":
            del row["fee"]
        elif case in ("unposted", "new_fill"):
            amount, cost, fee = map(number, ("0.1", "9.5", "0.019"))
            row.update(
                dealSize=money(number(row["dealSize"]) + amount),
                dealFunds=money(number(row["dealFunds"]) + cost),
                fee=money(number(row["fee"]) + fee),
                cancelledSize=money(number(row["cancelledSize"]) - amount),
            )
            # Both variants have the same exact account totals. Only one has a fill receipt.
            for field in ("balance", "available"):
                cash[field] = money(number(cash[field]) - cost - fee)
                base = next(b for b in wallet["data"] if b["currency"] == "BTC")
                base[field] = money(number(base[field]) + amount)
            if case == "new_fill":
                returned = [
                    dict(
                        old_partial,
                        id=1_000_000_001,
                        tradeId="3",
                        size="0.1",
                        funds="9.5",
                        fee="0.019",
                        createdAt=now - 2,
                    )
                ]
        owner = Owner(tmp_path / "state", cfg)
        account = cfg["venues"][0]["account"]
        journal = tmp_path / "state" / "transactions.bin"
        prior = journal.read_bytes()
        try:
            plan = await owner._inspect_private("kucoin", account, now)
            assert plan["known"][oid] == BTC and oid not in plan["archived"]
            opened = [r for r in orders.values() if r["active"]]
            details = [reply(**orders[k]) for k in plan["known"] if not orders[k]["active"]]
            packets = pages(wallet, opened, details, returned)
            async with _native_account(
                monkeypatch, "kucoin", False, roster=ROSTER, replies=packets, account=account
            ) as (sync, _, wire, _):
                monkeypatch.setattr(sync, "_clock", lambda: now)
                monkeypatch.setattr(sync.transport._client, "throttle", unpaced)
                budget = len(packets) + 3
                if case in ("expired", "new_fill"):
                    result = await sync.inspect(owner, max_requests=budget)
                    assert result["closed_orders"] == 1 and not result["complete"]
                    assert (
                        result["executions"] == result["new_executions"] == int(case == "new_fill")
                    )
                    assert sync._checked is None  # A newly observed terminal is unsettled.
                else:
                    with pytest.raises(LiveError, match="private account inspection refused"):
                        await sync.inspect(owner, max_requests=budget)
                assert f"/api/v1/hf/orders/{oid}" in wire.sent
                assert len(wire.sent) == budget + 1 and not wire.replies
                assert journal.read_bytes() == prior
        finally:
            await owner.close()

    asyncio.run(run())


def test_paired_kucoin_boot_settles_current_terminal_over_expired_execution(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("kucoin",))
        wallet, orders, trades, before = await settle(
            tmp_path, cfg, leave_active=True, finish_after_checkpoint=True
        )
        _, old_partial = trades
        oid = old_partial["orderId"]
        now = NOW + 8 * DAY
        row = orders[oid]
        assert not row["active"] and row["cancelExist"] and row["dealSize"] == "0.5"
        row["lastUpdatedAt"] = now - 1
        opened = [r for r in orders.values() if r["active"]]
        journal = tmp_path / "state" / "transactions.bin"
        prior = journal.read_bytes()
        owner = Owner(tmp_path / "state", cfg)
        supervisor = PaperSupervisor(owner, tmp_path / "work", clock=lambda: now)
        account = supervisor.accounts["kucoin"]
        reader = CCXTSpotTransport(
            "kucoin", account.account, mock_responses=pages(wallet, opened, [reply(**row)], [])
        )
        sender = CCXTSpotTransport("kucoin", account.account, mock_responses=[])
        try:
            await supervisor.watch_paper_account(sender, reader, ROSTER)
            status = await supervisor.start()
            assert not status["recovery_hold"], status["hold_reason"]
            assert status["reconciled_venues"] == ["kucoin"]
            assert status["working_orders"] == status["confirmed_open_orders"] == 16
            assert status["markets"][0]["owned"] == before["markets"][0]["owned"] == "1.5"
            assert status["markets"][0]["cost"] == before["markets"][0]["cost"]
            scope = f"kucoin:{account.account}"
            released = number(before["markets"][0]["reserved_quote"]) - number(
                status["markets"][0]["reserved_quote"]
            )
            assert released > 0
            assert number(status["funds"][scope]) - number(before["funds"][scope]) == released
            assert not reader._replies and not sender._replies
            assert account.calls["place"] == account.calls["cancel"] == 0
            assert journal.read_bytes().startswith(prior)
            plan = await owner._inspect_private("kucoin", account.account, now + 2 * DAY + 1)
            assert plan["archived"][oid] == BTC and oid not in plan["known"]
        finally:
            await supervisor.close()
        records: list[Row] = []
        with Store(tmp_path / "state") as reopened:
            reopened.replay(records.append)
        assert (
            sum(
                len(row.get("fill_receipts", {})) + (row["input"]["type"] == "fill")
                for row in records
            )
            == 2
        )

    asyncio.run(run())
