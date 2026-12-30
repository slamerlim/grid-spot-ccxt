"""Resumable recovery from native pages, via CCXT with invented accounts only."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from grid.exchange.spot import AccountRead, CCXTSpotTransport
from tests.live.test_account_sync import venue_replies
from tests.live.test_bingx_bitfinex_account import BFX
from tests.live.test_private_spot import (
    BINGX_OCO_EMPTY,
    OKX_PENDING_QUERY,
    bingx_spot,
    bitfinex_notification,
    placement_replies,
)
from tests.live.test_spot_snapshot import BTC, MID, order
from tests.native.test_runtime import NOW

pytestmark = pytest.mark.usefixtures("empty_htx_conditional_inventory")

type Row = dict[str, Any]
ETH = "ETH/USDT"
ROSTER = {BTC: "btcusdt", ETH: "ethusdt"}


def page(*items: Row, **kwargs: Any) -> Row:
    return dict(status="ok", data=list(items), **kwargs)


def terminal(oid: int, symbol: str = BTC, state: str = "canceled") -> Row:
    row = placement_replies("htx", account="101")[1]["data"]
    qty, value = {
        "filled": ("1", "100"),
        "partial-canceled": ("0.5", "50"),
        "canceled": ("0", "0"),
    }[state]
    return dict(
        row,
        id=oid,
        symbol=ROSTER[symbol],
        state=state,
        **{
            "client-order-id": f"client{oid}",
            "field-amount": qty,
            "field-cash-amount": value,
            "created-at": NOW - 5000 + oid,
        },
    )


def execution(order: Row) -> Row:
    return {
        "id": order["id"] + 100,
        "trade-id": order["id"] + 200,
        "order-id": order["id"],
        "account-id": 101,
        "symbol": order["symbol"],
        "price": order["price"],
        "type": order["type"],
        "filled-amount": order["field-amount"],
        "filled-fees": "0.01",
        "fee-currency": "usdt",
        "created-at": NOW - 1,
    }


def test_htx_account_cursor_missing_terminal_and_execution_cursors() -> None:
    async def run() -> None:
        partial = terminal(3, BTC, "partial-canceled")
        filled = terminal(2, ETH, "filled")
        replies = [
            venue_replies("htx")[0],
            page(),
            page(terminal(4), partial, **{"next-time": NOW - 4998}),
            page(filled),
            dict(status="ok", data=terminal(1)),
            page(execution(partial)),
            page(),
            page(execution(filled)),
            page(),
        ]
        t = CCXTSpotTransport("htx", "invented", mock_responses=replies)
        try:
            read = AccountRead(
                t,
                ROSTER,
                revision=lambda: 1,
                required_terminal_ids={BTC: ("1", "3"), ETH: ("2",)},
                native_scope="account",
            )
            frames = []
            for _ in range(len(replies) + 1):
                result = await read.advance(1)
                if t._preflight()["path"] != "v2/algo-orders/opening":
                    frames.append(t._preflight())
                if result:
                    break
            assert result and read.requests == len(replies) + 1 and not t._replies
            assert frames[1]["params"] == {"account-id": "101", "size": 500}
            assert frames[2]["path"] == frames[3]["path"] == "v1/order/history"
            assert frames[2]["params"] == {"size": 1000, "direct": "next"}
            assert frames[3]["params"] == dict(frames[2]["params"], **{"end-time": NOW - 4998})
            assert frames[4]["params"] == {"order-id": "1"}
            for i, mid, anchor in ((5, "btcusdt", "103"), (7, "ethusdt", "102")):
                assert frames[i]["path"] == frames[i + 1]["path"] == "v1/order/matchresults"
                assert frames[i]["params"] == {"symbol": mid, "size": 500}
                assert frames[i + 1]["params"] == dict(
                    frames[i]["params"], direct="next", **{"from": anchor}
                )
            assert [(o["id"], o["status"]) for o in result["closed"]] == [
                ("4", "canceled"),
                ("3", "canceled"),
                ("2", "closed"),
                ("1", "canceled"),
            ]
            assert [
                (r["symbol"], r["order"], r["amount"], r["fee"]["cost"]) for r in result["trades"]
            ] == [(BTC, "3", "0.5", "0.01"), (ETH, "2", "1", "0.01")]
        finally:
            await t.close()

    asyncio.run(run())


def test_htx_native_page_limits_do_not_truncate_records() -> None:
    async def run() -> None:
        opened = [dict(terminal(i), state="submitted") for i in range(1500, 1000, -1)]
        filled = [terminal(i, BTC, "filled") for i in range(1000, 500, -1)]
        canceled = [terminal(i) for i in range(500, 0, -1)]
        replies = [
            venue_replies("htx")[0],
            page(*opened),
            page(),
            page(*filled, *canceled),
            page(*map(execution, filled)),
            page(),
        ]
        t = CCXTSpotTransport("htx", "invented", mock_responses=replies)
        try:
            read = AccountRead(t, {BTC: ROSTER[BTC]}, revision=lambda: 1, native_scope="account")
            assert await read.advance(6) is None
            result = await read.advance(1)
            assert result and not t._replies
            assert [len(result[k]) for k in ("open", "closed", "trades")] == [500, 1000, 500]
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("boundary", ["same_page", "later_page", "earlier_page"])
def test_htx_repeated_match_record_with_distinct_trade_ids_invalidates_read(boundary: str) -> None:
    async def run() -> None:
        orders = [terminal(i, state="filled") for i in (3, 2, 1)]
        first, second, third = map(execution, orders)
        third["id"] = first["id"]
        pages = {
            "same_page": [page(first, second, third)],
            "later_page": [page(first), page(third, second)],
            "earlier_page": [page(first), page(second), page(third)],
        }[boundary]
        replies = [venue_replies("htx")[0], page(), page(*orders), *pages, page()]
        t = CCXTSpotTransport("htx", "invented", mock_responses=replies)
        try:
            read = AccountRead(t, {BTC: ROSTER[BTC]}, revision=lambda: 1, native_scope="account")
            assert await read.advance(3 + len(pages)) is None
            with pytest.raises(ValueError, match="HTX match record"):
                await read.advance(1)
            with pytest.raises(ValueError, match="finished"):
                await read.advance(1)
            assert t._replies and len(t._replies) == 1
        finally:
            await t.close()

    asyncio.run(run())


def test_htx_match_record_cursors_are_nonsequential_and_symbol_scoped() -> None:
    async def run() -> None:
        orders = [terminal(i, symbol, "filled") for i, symbol in ((3, BTC), (2, BTC), (1, ETH))]
        first, second, third = map(execution, orders)
        first["id"], second["id"], third["id"] = 12, 97, 12
        replies = [
            venue_replies("htx")[0],
            page(),
            page(*orders),
            page(first),
            page(second),
            page(),
            page(third),
            page(),
        ]
        t = CCXTSpotTransport("htx", "invented", mock_responses=replies)
        try:
            read = AccountRead(t, ROSTER, revision=lambda: 1, native_scope="account")
            assert await read.advance(6) is None
            assert t._preflight()["params"]["from"] == "12"
            assert await read.advance(1) is None
            assert t._preflight()["params"]["from"] == "97"
            result = await read.advance(2)
            assert result and len(result["trades"]) == 3 and not t._replies
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("from_symbol", [False, True])
def test_htx_order_supplement_cannot_reuse_another_record(from_symbol: bool) -> None:
    async def run() -> None:
        orders = [terminal(i, state="filled") for i in (1, 2)]
        first, second = map(execution, orders)
        second["id"] = first["id"]
        # The first trade is either in the symbol window or a previous order lookup.
        pages = [page(first), page()] if from_symbol else [page(), page(first)]
        replies = [venue_replies("htx")[0], page(), page(*orders), *pages, page(second)]
        t = CCXTSpotTransport("htx", "invented", mock_responses=replies)
        try:
            read = AccountRead(
                t,
                {BTC: ROSTER[BTC]},
                revision=lambda: 1,
                native_scope="account",
                known_orders={"1": BTC, "2": BTC},
            )
            assert await read.advance(6) is None
            with pytest.raises(ValueError, match="HTX match record"):
                await read.advance(1)
            assert t._preflight()["params"] == {"order-id": "2"}
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("regress", [False, True])
def test_htx_open_order_continuation_checks_every_id_against_from(regress: bool) -> None:
    async def run() -> None:
        def opened(oid: int) -> Row:
            return dict(terminal(oid), state="submitted")

        replies = [
            venue_replies("htx")[0],
            page(opened(5)),
            page(opened(6 if regress else 4), opened(3)),
            page(),
            page(),
            page(),
        ]
        t = CCXTSpotTransport("htx", "invented", mock_responses=replies)
        try:
            read = AccountRead(t, {BTC: ROSTER[BTC]}, revision=lambda: 1, native_scope="account")
            assert await read.advance(3) is None
            if regress:
                with pytest.raises(ValueError, match="regressing HTX"):
                    await read.advance(1)
                with pytest.raises(ValueError, match="finished"):
                    await read.advance(1)
            else:
                assert await read.advance(1) is None
                assert t._preflight()["params"]["from"] == "5"
                result = await read.advance(3)
                assert result and [o["id"] for o in result["open"]] == ["5", "4", "3"]
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "bad",
    [
        page(),
        page(terminal(3)),
        page(terminal(2), **{"next-time": NOW - 4998}),
        page(terminal(2), **{"next-time": True}),
        page(terminal(2), nextTime=123),
        page(dict(terminal(2), **{"account-id": 102})),
        page(dict(terminal(2), source="margin-api")),
        page(dict(terminal(2), symbol="xrpusdt")),
        page(dict(terminal(2), state="submitted")),
        page(dict(terminal(2), state="partial-canceled")),
        page(dict(terminal(2), **{"filled-amount": "1"})),
    ],
)
def test_htx_contradictory_history_invalidates_the_whole_prefix(bad: Row) -> None:
    async def run() -> None:
        first = page(terminal(3), **{"next-time": NOW - 4998})
        replies = [venue_replies("htx")[0], page(), first, bad, page(), page()]
        t = CCXTSpotTransport("htx", "invented", mock_responses=replies)
        try:
            read = AccountRead(t, ROSTER, revision=lambda: 1, native_scope="account")
            assert await read.advance(4) is None
            with pytest.raises(ValueError):
                await read.advance(1)
            with pytest.raises(ValueError, match="finished"):
                await read.advance(1)
            assert read.requests == 5
        finally:
            await t.close()

    asyncio.run(run())


def test_htx_absent_cancellation_cannot_be_settled_from_another_account() -> None:
    async def run() -> None:
        wrong = dict(terminal(1), **{"account-id": 102})
        replies = [venue_replies("htx")[0], page(), page(), dict(status="ok", data=wrong)]
        t = CCXTSpotTransport("htx", "invented", mock_responses=replies)
        try:
            read = AccountRead(
                t,
                ROSTER,
                revision=lambda: 1,
                native_scope="account",
                required_terminal_ids={BTC: ("1",)},
            )
            with pytest.raises(ValueError):
                await read.advance(5)
            assert not t._replies
        finally:
            await t.close()

    asyncio.run(run())


def test_bitfinex_short_order_pages_still_require_exhaustion() -> None:
    async def run() -> None:
        latest = bitfinex_notification("buy", cancel=True)[4]
        latest[3] = BFX
        earlier = latest.copy()
        earlier[0], earlier[2], earlier[4] = 100000, 122, latest[4] - 2000
        replies = [venue_replies("bitfinex")[0], [], [latest], [earlier], [], []]
        t = CCXTSpotTransport("bitfinex", "invented", mock_responses=replies)
        try:
            read = AccountRead(t, {BTC: BFX}, revision=lambda: 1, native_scope="account")
            assert await read.advance(3) is None
            for row in (latest, earlier):
                assert await read.advance(1) is None
                assert t._preflight()["params"]["end"] == row[4] - 1
            result = await read.advance(1)
            assert result and not t._replies
            assert [o["id"] for o in result["closed"]] == ["100001", "100000"]
        finally:
            await t.close()

    asyncio.run(run())


def test_bitfinex_only_missing_known_order_uses_terminal_lookup() -> None:
    async def run() -> None:
        active = bitfinex_notification("buy")[4][0]
        active[3], active[10] = BFX, 0
        canceled = bitfinex_notification("sell", cancel=True)[4]
        canceled[0], canceled[2], canceled[3] = 100002, 124, BFX
        replies = [venue_replies("bitfinex")[0], [active], [], [canceled], [], [active]]
        t = CCXTSpotTransport("bitfinex", "invented", mock_responses=replies)
        try:
            read = AccountRead(
                t,
                {BTC: BFX},
                revision=lambda: 1,
                native_scope="account",
                known_orders={"100001": BTC, "100002": BTC},
            )
            assert await read.advance(3) is None
            assert await read.advance(1) is None
            assert t._preflight() == dict(
                path="auth/r/orders/{symbol}/hist",
                api=["private"],
                method="POST",
                params={"symbol": BFX, "id": [100002]},
            )
            result = await read.advance(1)
            assert result and read.requests == 5
            assert [row["id"] for row in result["open"]] == ["100001"]
            assert [(row["id"], row["status"]) for row in result["closed"]] == [
                ("100002", "canceled")
            ]
            assert (await t.order(BTC, BFX, "100001"))["status"] == "open"
            assert t._preflight()["path"] == "auth/r/orders/{symbol}" and not t._replies
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "fault",
    [
        "empty",
        "duplicate",
        "wrong id",
        "wrong symbol",
        "margin",
        "expiry",
        "flags",
        "open",
        "opposite remainder",
        "late creation",
        "executed with remainder",
    ],
)
def test_bitfinex_terminal_lookup_cannot_adopt_unproven_order(fault: str) -> None:
    async def run() -> None:
        raw = bitfinex_notification("buy", cancel=True)[4]
        raw[3] = BFX
        changed = {
            "wrong id": (0, 100002),
            "wrong symbol": (3, "tETHUST"),
            "margin": (8, "LIMIT"),
            "expiry": (10, raw[5] + 60_000),
            "flags": (12, 1024),
            "open": (13, "ACTIVE"),
            "opposite remainder": (6, "-1"),
            "late creation": (4, raw[5] + 1),
            "executed with remainder": (13, "EXECUTED @ 100"),
        }
        if fault in changed:
            index, value = changed[fault]
            raw[index] = value
        response = [raw] * {"empty": 0, "duplicate": 2}.get(fault, 1)
        replies = [venue_replies("bitfinex")[0], [], [], response]
        t = CCXTSpotTransport("bitfinex", "invented", mock_responses=replies)
        try:
            read = AccountRead(
                t,
                {BTC: BFX},
                revision=lambda: 1,
                native_scope="account",
                known_orders={"100001": BTC},
            )
            assert await read.advance(3) is None
            with pytest.raises(ValueError):
                await read.advance(1)
            with pytest.raises(ValueError, match="finished"):
                await read.advance(1)
            assert read.requests == 4 and not t._replies
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "fault", ["bingx_margin", "bingx_swap_alias", "bingx_missing_symbol", "okx_missing_symbol"]
)
def test_terminal_lookup_needs_native_spot_symbol(fault: str) -> None:
    async def run() -> None:
        venue = fault.split("_", 1)[0]
        if venue == "bingx":
            response = bingx_spot("buy", status="CANCELED", fee="0", feeAsset="USDT")
            if fault == "bingx_margin":
                response["data"]["positionSide"] = "LONG"
            elif fault == "bingx_swap_alias":
                response["data"]["ps"] = "LONG"
            else:
                del response["data"]["symbol"]
        else:
            item = dict(order(100001), state="canceled")
            del item["instId"]
            response = dict(code="0", data=[item])
        replies = [*venue_replies(venue)[:3], response]
        if venue == "okx":
            replies[1:1] = [dict(code="0", data=[]) for _ in OKX_PENDING_QUERY]
        else:
            replies[1:1] = [BINGX_OCO_EMPTY]
        t = CCXTSpotTransport(venue, "invented", mock_responses=replies)
        try:
            read = AccountRead(
                t,
                {BTC: MID},
                revision=lambda: 1,
                native_scope="account",
                known_orders={"100001": BTC},
            )
            with pytest.raises(ValueError):
                await read.advance(len(replies))
            assert read.requests == len(replies) and not t._replies
            assert t._preflight()["path"] == ("trade/query" if venue == "bingx" else "trade/order")
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("active", [True, False])
@pytest.mark.parametrize(
    ("index", "bad"), [(6, "-1"), (10, 1798508060000), (12, 1024), (6, "2"), (6, "0")]
)
def test_bitfinex_lists_cannot_hide_invalid_order_terms(
    active: bool, index: int, bad: object
) -> None:
    async def run() -> None:
        row = (
            bitfinex_notification("buy")[4][0] if active else bitfinex_notification("buy", True)[4]
        )
        row[3], row[index] = BFX, bad
        replies = venue_replies("bitfinex")[: 1 if active else 2] + [[row]]
        t = CCXTSpotTransport("bitfinex", "invented", mock_responses=replies)
        try:
            read = AccountRead(t, {BTC: BFX}, revision=lambda: 1, native_scope="account")
            assert await read.advance(len(replies) - 1) is None
            with pytest.raises(ValueError):
                await read.advance(1)
            assert not t._replies
        finally:
            await t.close()

    asyncio.run(run())
