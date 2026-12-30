"""Only a complete HTX order match list can supply an older missing fill."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from grid.exchange.spot import AccountRead, AccountRevisionChanged, CCXTSpotTransport
from tests.live.test_account_short_pages import ROSTER, execution, page, terminal
from tests.live.test_account_sync import venue_replies
from tests.live.test_spot_snapshot import BTC

pytestmark = pytest.mark.usefixtures("empty_conditional_inventory")

type Row = dict[str, Any]
MARKET = {BTC: ROSTER[BTC]}
DAY = 86_400_000
START = 1_800_000_000_000


def partial() -> tuple[Row, Row, Row]:
    order = terminal(1, state="partial-canceled") | {
        "state": "partial-filled",
        "created-at": START,
    }
    recent = execution(order) | {"filled-amount": "0.2", "created-at": START + 3 * DAY}
    older = recent | {"id": 91, "trade-id": 191, "filled-amount": "0.3", "created-at": START + 1}
    return order, recent, older


def prefix(order: Row, recent: Row) -> list[Row]:
    return [venue_replies("htx")[0], page(order), page(), page(), page(recent), page()]


def frame(oid: str) -> Row:
    return dict(
        path="v1/order/orders/{order-id}/matchresults",
        api=["spot", "private"],
        method="GET",
        params={"order-id": oid},
    )


@pytest.mark.parametrize("scope", ["account", "symbol"])
def test_supplement_follows_symbol_exhaustion_and_merges_exact_overlap(scope: str) -> None:
    async def run() -> None:
        order, recent, older = partial()
        replies = prefix(order, recent) + [page(older, recent)]
        t = CCXTSpotTransport("htx", "invented", mock_responses=replies)
        try:
            read = AccountRead(
                t, MARKET, revision=lambda: 1, native_scope=scope, known_orders={"1": BTC}
            )
            extra = int(scope == "account")
            assert await read.advance(5 + extra) is None
            assert t._preflight()["path"] == "v1/order/matchresults"
            assert await read.advance(1) is None
            assert t._preflight()["params"]["from"] == "101"
            assert read.requests == 6 + extra and t._replies and len(t._replies) == 1
            result = await read.advance(1)
            assert result and result["complete"] and not t._replies
            assert t._preflight() == frame("1") and read.requests == 7 + extra
            assert sorted((r["id"], r["amount"], r["cost"]) for r in result["trades"]) == [
                ("191", "0.3", "30"),
                ("201", "0.2", "20"),
            ]
            with pytest.raises(ValueError, match="finished"):
                await read.advance(1)
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("reuse_trade_id", [False, True])
def test_terminal_lookup_and_listed_order_each_spend_one_supplement(reuse_trade_id: bool) -> None:
    async def run() -> None:
        first, second = terminal(1, state="filled"), terminal(2, state="filled")
        first_fill, second_fill = execution(first), execution(second)
        if reuse_trade_id:
            second_fill["trade-id"] = first_fill["trade-id"]
        replies = [
            venue_replies("htx")[0],
            page(),
            page(first),
            dict(status="ok", data=second),
            page(),
            page(first_fill),
            page(second_fill),
        ]
        t = CCXTSpotTransport("htx", "invented", mock_responses=replies)
        try:
            read = AccountRead(
                t,
                MARKET,
                revision=lambda: 2,
                native_scope="account",
                known_orders={"1": BTC, "2": BTC},
            )
            assert await read.advance(6) is None and read.requests == 6
            assert await read.advance(1) is None and t._preflight() == frame("1")
            if reuse_trade_id:
                with pytest.raises(ValueError):
                    await read.advance(1)
            else:
                result = await read.advance(1)
                assert result and sorted(r["order"] for r in result["trades"]) == ["1", "2"]
            assert t._preflight() == frame("2") and read.requests == 8 and not t._replies
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("case", ["complete", "unbound", "excess", "cost"])
def test_only_a_quantity_shortfall_on_a_bound_order_can_trigger_a_request(case: str) -> None:
    async def run() -> None:
        order, recent, _ = partial()
        if case != "unbound":
            recent["filled-amount"] = "0.6" if case == "excess" else "0.5"
        if case == "cost":
            recent["price"] = "99"
        t = CCXTSpotTransport("htx", "invented", mock_responses=prefix(order, recent))
        try:
            read = AccountRead(
                t,
                MARKET,
                revision=lambda: 1,
                native_scope="account",
                known_orders={} if case == "unbound" else {"1": BTC},
            )
            if case in ("excess", "cost"):
                with pytest.raises(ValueError):
                    await read.advance()
            else:
                result = await read.advance()
                assert result and len(result["trades"]) == 1
            assert read.requests == 7 and not t._replies
        finally:
            await t.close()

    asyncio.run(run())


def invalid_matches() -> dict[str, Row]:
    _, recent, older = partial()
    return {
        "empty": page(),
        "malformed": dict(status="ok", data=older),
        "cursor": page(recent, older, **{"next-time": START}),
        "short": page(recent),
        "duplicate": page(older, recent, recent),
        "missing_overlap": page(older | {"filled-amount": "0.5"}),
        "quantity": page(recent, older | {"filled-amount": "0.4", "price": "75"}),
        "cost": page(recent, older | {"price": "99"}),
        "symbol": page(recent, older | {"symbol": "ethusdt"}),
        "account": page(recent, older | {"account-id": 102}),
        "order": page(recent, older | {"order-id": 2}),
        "side": page(recent, older | {"type": "sell-limit"}),
        "trade_id": page(older, recent | {"trade-id": 900}),
        "record_id": page(older, recent | {"id": 900}),
        "time": page(older, recent | {"created-at": recent["created-at"] - 1}),
        "fee": page(older, recent | {"filled-fees": "0.02"}),
        "pending": page(recent, older | {"fee-deduct-state": "ongoing"}),
    }


@pytest.mark.parametrize("bad", [pytest.param(v, id=k) for k, v in invalid_matches().items()])
def test_unproven_supplement_discards_the_staged_prefix(bad: Row) -> None:
    async def run() -> None:
        order, recent, older = partial()
        replies = prefix(order, recent) + [bad, page(older, recent)]
        t = CCXTSpotTransport("htx", "invented", mock_responses=replies)
        try:
            read = AccountRead(
                t, MARKET, revision=lambda: 1, native_scope="account", known_orders={"1": BTC}
            )
            assert await read.advance(7) is None
            with pytest.raises(ValueError):
                await read.advance(1)
            with pytest.raises(ValueError, match="finished"):
                await read.advance()
            assert read.requests == 8 and t._replies and len(t._replies) == 1
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("fault", ["revision", "budget", "timeout"])
def test_supplement_respects_revision_request_budget_and_deadline(fault: str) -> None:
    async def run() -> None:
        order, recent, older = partial()
        t = CCXTSpotTransport(
            "htx", "invented", mock_responses=prefix(order, recent) + [page(older, recent)]
        )
        try:
            revision = 1
            read = AccountRead(
                t,
                MARKET,
                revision=lambda: revision,
                native_scope="account",
                known_orders={"1": BTC},
                max_requests=7 if fault == "budget" else 8,
            )
            assert await read.advance(7) is None
            if fault == "revision":
                revision += 1
                with pytest.raises(AccountRevisionChanged):
                    await read.advance(1)
            elif fault == "budget":
                with pytest.raises(ValueError, match="budget"):
                    await read.advance(1)
            else:
                async with t._lock:
                    with pytest.raises(TimeoutError):
                        async with asyncio.timeout(0):
                            await read.advance(1)
            with pytest.raises(ValueError, match="finished"):
                await read.advance()
            assert t._replies and len(t._replies) == 1
        finally:
            await t.close()

    asyncio.run(run())


def test_order_matches_use_exact_intercepted_private_route(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.live.test_xt_account_read import intercept

    async def run() -> None:
        order, recent, older = partial()
        for row in (order, recent, older):
            row["account-id"] = 87654
        pages = prefix(order, recent)
        pages[0]["data"]["id"] = 87654
        stub = intercept(monkeypatch, MARKET, *pages, page(recent, older), pages[0])
        stub.htx_pending = {"code": 200, "data": []}
        t = CCXTSpotTransport("htx", "invented")
        try:
            read = AccountRead(
                t, MARKET, revision=lambda: 1, native_scope="account", known_orders={"1": BTC}
            )
            snapshot = await read.advance(9)
            assert snapshot and not snapshot["complete"] and snapshot["source"] == "private_rest"
            assert len(snapshot["trades"]) == 2 and not stub.replies
            assert stub.frames[-2] == frame("1")
            assert stub.sent[-2] == "/v1/order/orders/1/matchresults"
        finally:
            await t.close()

    asyncio.run(run())
