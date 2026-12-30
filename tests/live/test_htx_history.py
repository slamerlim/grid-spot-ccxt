"""Full, symbol and missing-ID HTX reads must agree before reconciliation."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from grid.exchange.spot import AccountRead, CCXTSpotTransport
from tests.live.test_account_short_pages import ROSTER, execution, page, terminal
from tests.live.test_account_sync import venue_replies
from tests.live.test_spot_snapshot import BTC

pytestmark = pytest.mark.usefixtures("empty_conditional_inventory")

type Row = dict[str, Any]


async def read(route: str, order: Row, *trades: Row) -> Row:
    if route == "unified":
        transport = CCXTSpotTransport("htx", "invented", mock_responses=[page(*trades)])
        try:
            return {"trades": await transport.page("trades", BTC, ROSTER[BTC])}
        finally:
            await transport.close()
    replies = [venue_replies("htx")[0]]
    if route == "lookup":
        replies += [page(), page(), dict(status="ok", data=order)]
    elif route == "open":
        replies += [page(order), page(), page()]
    else:
        replies += [page(), page(order)]
        if route == "symbol":
            replies.append(page())
    if trades:
        replies.append(page(*trades))
    replies.append(page())
    transport = CCXTSpotTransport("htx", "invented", mock_responses=replies)
    try:
        account = AccountRead(
            transport,
            {BTC: ROSTER[BTC]},
            revision=lambda: 1,
            known_orders={"1": BTC},
            native_scope="symbol" if route == "symbol" else "account",
        )
        try:
            result = await account.advance()
        except ValueError:
            with pytest.raises(ValueError, match="finished account read"):
                await account.advance()
            raise
        assert result and not transport._replies
        return result
    finally:
        await transport.close()


@pytest.mark.parametrize("route", ["account", "symbol", "lookup"])
@pytest.mark.parametrize(
    "change",
    [
        {"state": "partial-canceled"},
        {"field-amount": "0.5", "field-cash-amount": "50"},
        {"filled-amount": "0", "field-amount": "1"},
        {"filled-cash-amount": "0", "field-cash-amount": "100"},
        {"filled-fees": "0", "field-fees": "1"},
        {"volume": "2"},
    ],
)
def test_inconsistent_terminal_progress(route: str, change: Row) -> None:
    with pytest.raises(ValueError):
        asyncio.run(read(route, terminal(1) | change))


@pytest.mark.parametrize("route", ["account", "symbol", "lookup", "open"])
@pytest.mark.parametrize(
    "aliases",
    [
        {"id": 2, "algo_id": 1},
        {"order-id": 2},
        {"client-order-id": "foreign", "client_order_id": "client1"},
    ],
)
def test_htx_order_aliases_cannot_override_native_identities(route: str, aliases: Row) -> None:
    order = terminal(1) | aliases
    if route == "open":
        order["state"] = "submitted"
    with pytest.raises(ValueError) as refusal:
        asyncio.run(read(route, order))
    assert str(refusal.value.__context__ or refusal.value) == "conflicting HTX order identity"


@pytest.mark.parametrize("route", ["account", "symbol", "lookup", "open"])
def test_partial_execution_preserves_exact_cost_with_recurring_average(route: str) -> None:
    order = terminal(1, state="partial-canceled")
    order.update({"amount": "4", "field-amount": "3", "field-cash-amount": "100"})
    if route == "open":
        order["state"] = "partial-filled"
    first = execution(order) | {"filled-amount": "1", "price": "32"}
    second = first | {"id": 102, "trade-id": 202, "filled-amount": "2", "price": "34"}
    result = asyncio.run(read(route, order, first, second))
    (observed,) = result["open" if route == "open" else "closed"]
    assert (observed["filled"], observed["cost"], observed["average"]) == ("3", "100", None)
    assert [t["cost"] for t in result["trades"]] == ["32", "68"]


def test_supplied_average_must_still_agree_exactly() -> None:
    order = terminal(1, state="partial-canceled")
    order.update({"amount": "4", "field-amount": "3", "field-cash-amount": "100"})
    with pytest.raises(ValueError):
        asyncio.run(read("symbol", dict(order, trade_avg_price="33.333333333333333333")))


@pytest.mark.parametrize("route", ["account", "symbol", "lookup", "open"])
def test_matching_aliases_and_partial_execution(route: str) -> None:
    order = terminal(1, state="partial-canceled")
    order.update(
        {
            "filled-amount": "0.50",
            "filled-cash-amount": "50.0",
            "order-id": "1",
            "client_order_id": "client1",
        }
    )
    if route == "open":
        order["state"] = "partial-filled"
    result = asyncio.run(read(route, order, execution(order)))
    (observed,) = result["open" if route == "open" else "closed"]
    assert observed["status"] == ("open" if route == "open" else "canceled")
    assert result["trades"][0]["order"] == observed["id"] == "1"


@pytest.mark.parametrize(
    ("qty", "state"),
    [
        ("canceled", "partial-filled"),
        ("partial-canceled", "submitted"),
        ("filled", "partial-filled"),
    ],
)
def test_inconsistent_open_progress(qty: str, state: str) -> None:
    order = terminal(1, state=qty)
    order["state"] = state
    with pytest.raises(ValueError):
        asyncio.run(read("open", order))


@pytest.mark.parametrize(
    "fault", ["ongoing", "double", "no_state", "no_currency", "negative", "ok"]
)
def test_execution_deduction_requires_final_unambiguous_fee(fault: str) -> None:
    order = terminal(1, state="filled")
    trade = execution(order)
    trade.update(
        {
            "filled-fees": "0.01" if fault == "double" else "0",
            "filled-points": "-0.5" if fault == "negative" else "0.5",
            "fee-deduct-state": "ongoing" if fault == "ongoing" else "done",
            "fee-deduct-currency": "ht",
        }
    )
    if fault == "no_state":
        del trade["fee-deduct-state"]
    if fault == "no_currency":
        del trade["fee-deduct-currency"]
    if fault == "ok":
        result = asyncio.run(read("symbol", order, trade))
        assert result["trades"][0]["fee"] == {"cost": "0.5", "currency": "HT"}
    else:
        with pytest.raises(ValueError):
            asyncio.run(read("symbol", order, trade))


@pytest.mark.parametrize("route", ["account", "symbol", "lookup", "unified"])
def test_match_identity_and_time_are_not_cursor_or_contract_aliases(route: str) -> None:
    order = terminal(1, state="filled")
    native = execution(order) | {"match-id": 301}
    (trade,) = asyncio.run(read(route, order, native))["trades"]
    assert (trade["id"], trade["order"], trade["timestamp"]) == ("201", "1", native["created-at"])
    for change in ({"trade_id": 991}, {"trade-id": None}, {"ts": 22}, {"trade_volume": "2"}):
        with pytest.raises(ValueError):
            asyncio.run(read(route, order, native | change))


@pytest.mark.parametrize(
    "change",
    [
        {"trade-id": 0},
        {"trade-id": True},
        {"id": "101-1"},
        {"order-id": -1},
        {"created-at": 0},
        {"order_id": 666},
        {"trade_price": "33"},
        {"trade_turnover": "100"},
        {"type": "buy-market"},
        {"fee": "1"},
        {"trade_fee": "-1"},
        {"fee_asset": "btc"},
        {"filled-fees": None, "filled-points": "0", "fee-deduct-currency": "ht"},
        {"filled-amount": None, "amount": "1"},
    ],
)
def test_invalid_match_evidence_invalidates_the_entire_read(change: Row) -> None:
    order = terminal(1, state="filled")
    with pytest.raises(ValueError):
        asyncio.run(read("account", order, execution(order) | change))


def test_older_htx_fill_recovers_from_order_matches_once_across_restore(tmp_path: Path) -> None:
    from grid.live.store import Store, restore
    from tests.live.test_okx_htx_account import image
    from tests.live.test_supervision import facts, service, settings
    from tests.native.test_runtime import NOW

    async def run() -> None:
        now = NOW
        cfg = settings(tmp_path, ("htx",))
        worker = await service(tmp_path, cfg, clock=lambda: now)
        markets = {BTC: ROSTER[BTC]}
        try:
            await worker.feed(facts(cfg, 0, "BTC"))
            await worker.control("resume", "test", "mock", confirmed=True)
            assert (await worker.step())["working_orders"] == 18
            account = worker.accounts["htx"]
            cid = next(k for k, row in account.orders.items() if row["price"] == "100")
            account.match(cid, NOW - 1)
            wallet, opened, blank, closed, _, fills, _ = await image(account, markets)
            now += 3 * 86_400_000
            # The normal 48-hour pages lack both the order and its execution.
            # The owner already has a durable external ID for this BUY.
            lookup = dict(status="ok", data=closed["data"][0])
            pages = [wallet, opened, blank, blank, lookup, blank, fills]
            transport = CCXTSpotTransport("htx", account.account, mock_responses=pages)
            await worker.watch_account(transport, markets)
            current = await worker.gateway.synchronize()
            assert not current["recovery_hold"], current["hold_reason"]
            assert current["markets"][0]["owned"] == "1"
            assert not transport._replies
            assert transport._preflight()["params"] == {"order-id": account.orders[cid]["id"]}
            await worker.backup()
            assert worker.backup_path
            assert restore(worker.backup_path, tmp_path / "copy")["backup_verified"]
        finally:
            await worker.close()

        worker = await service(tmp_path, cfg, clock=lambda: now, state="copy")
        try:
            assert worker.status["recovery_hold"]
            transport = CCXTSpotTransport(
                "htx", worker.accounts["htx"].account, mock_responses=pages
            )
            await worker.watch_account(transport, markets)
            recovered = await worker.gateway.synchronize()
            assert not recovered["recovery_hold"] and not recovered["running"]
            assert recovered["markets"][0]["owned"] == "1" and not transport._replies
            assert recovered["funds"] == current["funds"]
        finally:
            await worker.close()
        records: list[Row] = []
        with Store(tmp_path / "copy") as journal:
            journal.replay(records.append)
        assert (
            sum(len(r.get("fill_receipts", {})) + (r["input"]["type"] == "fill") for r in records)
            == 1
        )

    asyncio.run(run())
