"""HTX API-canceled orders expire after two hours, before their match history.

https://huobiapi.github.io/docs/spot/v1/en/#search-historical-orders-within-48-hours
"""

from __future__ import annotations

import asyncio
import multiprocessing
from pathlib import Path
from typing import Any

import pytest
import pytest_socket

from grid.exchange.spot import CCXTSpotTransport
from grid.live.config import money, number
from grid.live.owner import Owner
from grid.live.store import Store, restore
from grid.live.supervisor import PaperSupervisor
from tests.live.test_account_short_pages import ROSTER, execution, page
from tests.live.test_okx_htx_account import image
from tests.live.test_private_spot import provide_htx_conditional_inventory
from tests.live.test_spot_snapshot import BTC
from tests.live.test_supervision import facts, service, settings
from tests.native.test_runtime import NOW

type Row = dict[str, Any]

MARKET = {BTC: ROSTER[BTC]}
HORIZON = 2 * 60 * 60 * 1000

pytestmark = pytest.mark.usefixtures("empty_conditional_inventory")


async def settle(
    root: Path, cfg: Row, *, leave_pending: bool = False
) -> tuple[Row, dict[str, Row], Row, Row]:
    s = await service(root, cfg)
    try:
        await s.feed(facts(cfg, 0, "BTC"))
        await s.control("resume", "test", "mock", confirmed=True)
        assert (await s.step())["working_orders"] == 18
        account = s.accounts["htx"]
        wallet, opened, *_ = await image(account, MARKET)
        partial = next(cid for cid, row in account.orders.items() if row["price"] == "100")
        account.on_cancel[partial] = dict(timestamp=NOW - 1, amount="0.5")
        if leave_pending:
            pending = next(cid for cid in account.orders if cid != partial)
            account.delay_cancel.add(pending)
        await s.control("cancel_buys", "test", "mock", confirmed=True)
        state = await s.step()
        assert state["working_orders"] == int(leave_pending)
        assert state["markets"][0]["owned"] == "0.5"

        raw = {str(r["id"]): r for r in opened["data"]}
        for row in account.orders.values():
            if row["status"] == "canceled":
                raw[row["id"]].update(
                    state="partial-canceled" if number(row["filled"]) else "canceled",
                    **{
                        "field-amount": row["filled"],
                        "field-cash-amount": money(number(row["price"]) * number(row["filled"])),
                        "canceled-at": NOW,
                    },
                )
        (posted,) = account.trades
        (fee,) = posted["fees"]
        trade = execution(raw[posted["order"]]) | {
            "id": int(posted["id"]),
            "trade-id": int(posted["id"]),
            "created-at": posted["timestamp"],
            "filled-fees": fee["cost"],
        }
        wallet["data"]["list"] = [
            dict(currency=currency.lower(), type=kind, balance=row[field])
            for currency, row in account.balances().items()
            for kind, field in (("trade", "free"), ("frozen", "used"))
        ]
        if not leave_pending:
            await s.backup()
            assert s.backup_path and restore(s.backup_path, root / "copy")["backup_verified"]
        return wallet, raw, trade, state
    finally:
        await s.close()


async def reopen(
    root: Path,
    cfg: Row,
    directory: str,
    wallet: Row,
    orders: dict[str, Row],
    matches: list[Row],
    age: int,
    *,
    report_missing: bool = False,
) -> tuple[Row, list[str]]:
    owner = Owner(root / directory, cfg)
    s = PaperSupervisor(owner, root / "work", clock=lambda: NOW + age)
    try:
        plan = await owner.call(
            dict(type="bind_fixtures", venues=["htx"], lookup_orders=True, lookup_ms=NOW + age)
        )
        known = plan["lookup_orders"]["htx"]
        details = [dict(status="ok", data=orders[oid]) for oid in known if oid in orders]
        if report_missing:
            details = [dict(status="error", **{"err-code": "order-orderid-error"})]
        pages = [wallet, page(), page(), *details, page(*matches)]
        if matches:
            pages.append(page())
        t = CCXTSpotTransport("htx", s.accounts["htx"].account, mock_responses=pages)
        order_lookup = t._order
        seen = []

        async def lookup(
            symbol: str, raw_id: str, external_id: str, *, terminal: bool = False
        ) -> Row:
            assert terminal
            seen.append(external_id)
            return await order_lookup(symbol, raw_id, external_id, terminal=terminal)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(t, "_order", lookup)
            await s.watch_account(t, MARKET)
            state = await s.start()
        assert not state["running"]
        if not state["recovery_hold"]:
            assert not t._replies
        return state, seen
    finally:
        await s.close()


def assert_balances(state: Row, previous: Row) -> None:
    assert state["funds"] == previous["funds"]
    for field in ("owned", "cost", "reserved_quote"):
        assert state["markets"][0][field] == previous["markets"][0][field]


def check_restored_process(root: Path, cfg: Row, wallet: Row, trade: Row, previous: Row) -> None:
    pytest_socket.disable_socket(allow_unix_socket=True)
    with pytest.MonkeyPatch.context() as patch:
        provide_htx_conditional_inventory(patch)
        state, calls = asyncio.run(reopen(root, cfg, "copy", wallet, {}, [trade], HORIZON + 1))
    assert not state["recovery_hold"] and not calls, state["hold_reason"]
    assert_balances(state, previous)


def test_htx_expired_cancellations_preserve_posted_inventory_and_skip_exact_gets(
    tmp_path: Path,
) -> None:
    async def run() -> tuple[Row, Row, Row, Row]:
        cfg = settings(tmp_path, ("htx",))
        wallet, orders, trade, previous = await settle(tmp_path, cfg)
        current, calls = await reopen(tmp_path, cfg, "state", wallet, orders, [trade], HORIZON)
        assert not current["recovery_hold"], current["hold_reason"]
        assert len(calls) == 18 and set(calls) == orders.keys()
        assert_balances(current, previous)
        current, calls = await reopen(tmp_path, cfg, "state", wallet, {}, [trade], HORIZON + 1)
        assert not current["recovery_hold"] and not calls, current["hold_reason"]
        assert_balances(current, previous)
        # The match's own 48-hour default window eventually expires, too.
        current, calls = await reopen(tmp_path, cfg, "state", wallet, {}, [], 48 * 60 * 60 * 1000)
        assert not current["recovery_hold"] and not calls, current["hold_reason"]
        assert_balances(current, previous)
        return cfg, wallet, trade, previous

    cfg, wallet, trade, previous = asyncio.run(run())
    child = multiprocessing.get_context("spawn").Process(
        target=check_restored_process, args=(tmp_path, cfg, wallet, trade, previous)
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
    for directory in ("state", "copy"):
        records: list[Row] = []
        with Store(tmp_path / directory) as journal:
            journal.replay(records.append)
        assert (
            sum(len(r.get("fill_receipts", {})) + (r["input"]["type"] == "fill") for r in records)
            == 1
        )


def test_htx_expiry_does_not_admit_unproven_fills_or_unresolved_orders(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("htx",))
        wallet, orders, trade, previous = await settle(tmp_path, cfg, leave_pending=True)
        (pending,) = [oid for oid, row in orders.items() if row["state"] == "submitted"]
        held, calls = await reopen(
            tmp_path, cfg, "state", wallet, {}, [trade], HORIZON + 1, report_missing=True
        )
        assert held["recovery_hold"] and calls == [pending] and held["working_orders"] == 1
        assert_balances(held, previous)

        clean = tmp_path / "canceled"
        clean.mkdir()
        cfg = settings(clean, ("htx",))
        wallet, _, trade, previous = await settle(clean, cfg)
        held, calls = await reopen(
            clean, cfg, "state", wallet, {}, [trade], HORIZON, report_missing=True
        )
        assert held["recovery_hold"] and len(calls) == 1
        assert_balances(held, previous)
        for change in (
            {"filled-fees": "0.2"},
            {"price": "99"},
            {"trade-id": 2, "id": 2, "created-at": NOW + 1},
            {"trade-id": 3, "id": 3, "order-id": 2},
        ):
            fault = trade | change
            held, calls = await reopen(clean, cfg, "state", wallet, {}, [fault], HORIZON + 1)
            assert held["recovery_hold"] and not calls, change
            assert_balances(held, previous)
        current, _ = await reopen(clean, cfg, "state", wallet, {}, [trade], HORIZON + 1)
        assert not current["recovery_hold"], current["hold_reason"]

    asyncio.run(run())
