"""Pinned XT spot replies intercepted before signing or network access."""

import asyncio
from typing import Any

import pytest

from grid.exchange.models import ReadError
from grid.exchange.pagination import MAX_ORDERS, Cursor, page_count
from grid.exchange.spot import AccountRead, CCXTSpotTransport, HistoryRead
from grid.live.reconciliation import canonical_trade
from tests.live.test_private_spot import CANCEL, COMMAND, XT_CID
from tests.live.test_spot_snapshot import BTC

type Row = dict[str, Any]
MID = "btc_usdt"
xt_cancel = dict(CANCEL, venue="xt", raw_id=MID, client_id=XT_CID)


def xt_reply(result: Any) -> Row:
    return dict(rc=0, mc="SUCCESS", ma=[], result=result)


def xt_order(**fields: Any) -> Row:
    raw = dict(
        symbol="BTC_USDT",
        baseCurrency="btc",
        quoteCurrency="usdt",
        orderId="100001",
        clientOrderId=XT_CID,
        type="LIMIT",
        side="BUY",
        timeInForce="GTC",
        price="100",
        origQty="1",
        origQuoteQty="100",
        executedQty="0",
        leavingQty="1",
        tradeBase="0",
        tradeQuote="0",
        fee=None,
        feeCurrency=None,
        avgPrice=None,
        state="NEW",
        time=1000,
        updatedTime=1002,
    )
    return dict(raw, **fields)


def xt_trade(**fields: Any) -> Row:
    raw = dict(
        symbol="BTC_USDT",
        orderId="100001",
        tradeId="800001",
        orderSide="BUY",
        orderType="LIMIT",
        bizType="SPOT",
        time=1001,
        price="98",
        quantity="0.5",
        quoteQty="49",
        fee="0.01",
        feeCurrency="usdt",
    )
    return dict(raw, **fields)


def partial() -> Row:
    return xt_order(
        state="CANCELED",
        closed=True,
        executedQty="0.5",
        leavingQty="0",
        tradeBase="0.5",
        tradeQuote="49",
        avgPrice="98",
        fee="0.01",
        feeCurrency="usdt",
    )


@pytest.mark.parametrize("receipt", ["100001", "900002", 900002])
@pytest.mark.parametrize(
    "detail,status,remaining",
    [
        (xt_order(state="CANCELED", leavingQty="0"), "canceled", "1"),
        (partial(), "canceled", "0.5"),
        (
            xt_order(
                state="FILLED",
                leavingQty="0",
                executedQty="1",
                tradeBase="1",
                tradeQuote="99",
                avgPrice="99",
            ),
            "closed",
            "0",
        ),
    ],
)
def test_cancel_confirms_original_order_and_fill_race(
    receipt: str | int, detail: Row, status: str, remaining: str
) -> None:
    async def run() -> None:
        replies = [xt_reply(dict(cancelId=receipt)), xt_reply(detail)]
        t = CCXTSpotTransport("xt", "invented", mock_responses=replies)
        try:
            row = await t.execute(xt_cancel)
            assert row["status"] == status and row["id"] == "100001"
            assert row["remaining"] == remaining and row["filled"] == detail["executedQty"]
            assert row["info"]["leavingQty"] == "0"
            frame = t._sdk.recorder.frame
            assert frame and frame["method"] == "GET" and frame["params"] == {"orderId": "100001"}
            assert not t._replies
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "ack",
    [
        xt_reply({"cancelId": "0"}),
        xt_reply({"cancelId": True}),
        xt_reply({"orderId": "100001"}),
        xt_reply({"orderId": "100001", "cancelId": "123"}),
        dict(returnCode=0, msgInfo="success", result={"cancelId": "123"}),
        dict(xt_reply({"cancelId": "123"}), returnCode=1),
        dict(xt_reply({"cancelId": "123"}), error={"code": "rejected"}),
    ],
)
def test_cancel_requires_one_spot_receipt(ack: Row) -> None:
    async def run() -> None:
        t = CCXTSpotTransport("xt", "invented", mock_responses=[ack, xt_reply(partial())])
        try:
            with pytest.raises((ValueError, ReadError)):
                await t.execute(xt_cancel)
            assert t._replies and len(t._replies) == 1
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "detail",
    [
        xt_order(),
        dict(partial(), state="PARTIALLY_FILLED", leavingQty="0.5", closed=False),
        dict(partial(), orderId="9999"),
        dict(partial(), symbol="ETH_USDT"),
        dict(partial(), clientOrderId=None),
        dict(partial(), clientOrderId="foreign"),
        dict(partial(), leavingQty="0.5"),
        dict(partial(), tradeQuote="50"),
        dict(partial(), price="99", origQuoteQty="99"),
        dict(partial(), side="SELL", price="97", origQuoteQty="97"),
    ],
)
def test_ambiguous_cancel_does_not_repeat_delete(detail: Row) -> None:
    async def run() -> None:
        replies = [xt_reply({"cancelId": "900002"}), xt_reply(detail), xt_reply(partial())]
        t = CCXTSpotTransport("xt", "invented", mock_responses=replies)
        try:
            with pytest.raises((ValueError, ReadError)):
                await t.execute(xt_cancel)
            assert t._replies and len(t._replies) == 1
            frame = t._sdk.recorder.frame
            assert frame and frame["method"] == "GET"
        finally:
            await t.close()

    asyncio.run(run())


def test_uppercase_order_does_not_invent_a_fee_or_expose_ip() -> None:
    async def run() -> None:
        replies = [
            xt_reply(dict(orderId="100001", ip="192.0.2.1")),
            xt_reply(xt_order(ip="192.0.2.1")),
        ]
        t = CCXTSpotTransport("xt", "invented", mock_responses=replies)
        try:
            row = await t.execute(dict(COMMAND, venue="xt", client_id=XT_CID, raw_id=MID))
            assert row["symbol"] == BTC and row["status"] == "open"
            assert row["fee"] is None and row["fees"] == [] and "ip" not in row["info"]
        finally:
            await t.close()

    asyncio.run(run())


def test_price_improved_sell_preserves_native_cost_without_average() -> None:
    async def run() -> None:
        detail = dict(partial(), side="SELL", tradeQuote="51", avgPrice=None)
        replies = [xt_reply(dict(cancelId="8888")), xt_reply(detail)]
        t = CCXTSpotTransport("xt", "invented", mock_responses=replies)
        try:
            row = await t.execute(dict(xt_cancel, side="sell"))
            assert row["cost"] == "51" and row["average"] is None
            assert row["status"] == "canceled" and row["remaining"] == "0.5"
        finally:
            await t.close()

    asyncio.run(run())


def test_cancel_requires_chronological_terminal_details() -> None:
    async def run() -> None:
        t = CCXTSpotTransport(
            "xt",
            "invented",
            mock_responses=[
                xt_reply({"cancelId": "900002"}),
                xt_reply(dict(partial(), updatedTime=999)),
            ],
        )
        try:
            with pytest.raises(ValueError, match="XT spot order chronology"):
                await t.execute(xt_cancel)
            frame = t._sdk.recorder.frame
            assert frame and frame["method"] == "GET" and frame["params"] == {"orderId": "100001"}
            assert not t._replies
        finally:
            await t.close()

    asyncio.run(run())


def test_execution_client_echo_can_veto_ownership() -> None:
    async def run() -> None:
        trade = xt_trade(clientOrderId="foreign")
        t = CCXTSpotTransport("xt", "invented", mock_responses=[xt_reply(dict(items=[trade]))])
        try:
            row = (await t.page("trades", BTC, MID))[0]
            with pytest.raises(ValueError, match="identity"):
                canonical_trade(row, "buy", XT_CID)
        finally:
            await t.close()

    asyncio.run(run())


def test_wallet_requires_explicit_spot_components() -> None:
    async def run() -> None:
        asset = dict(currency="usdt", availableAmount="90", frozenAmount="10", totalAmount="100")
        bad = [
            dict(asset, bizType="LEVER"),
            dict(asset, totalAmount=None, walletBalance="100"),
            dict(asset, availableAmount=None, availableBalance="90"),
        ]
        replies = [xt_reply(dict(assets=[item])) for item in bad]
        t = CCXTSpotTransport("xt", "invented", mock_responses=replies)
        try:
            for _ in bad:
                with pytest.raises((ValueError, ReadError)):
                    await t.balances()
            assert not t._replies
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "bad",
    [
        dict(bizType="LEVER"),
        dict(symbol="ETH_USDT"),
        dict(symbol=None),
        dict(clientOrderId=None, clientModifyId=XT_CID),
        dict(orderType="MARKET"),
        dict(orderSide="SELL"),
        dict(timeInForce="IOC"),
        dict(origQty=None),
        dict(executedQty=None),
        dict(tradeBase="0.1"),
        dict(tradeQuote="1"),
        dict(closed=True),
        dict(leavingQty="0.99"),
        dict(state="PARTIALLY_FILLED"),
        dict(fee="1", feeCurrency=None),
    ],
)
def test_open_list_requires_native_terms_before_ccxt_defaults(bad: Row) -> None:
    async def run() -> None:
        t = CCXTSpotTransport("xt", "invented", mock_responses=[xt_reply([xt_order(**bad)])])
        try:
            with pytest.raises((ValueError, ReadError)):
                await t.page("open", BTC, MID)
        finally:
            await t.close()

    asyncio.run(run())


def test_xt_open_list_is_one_unsliced_spot_request() -> None:
    async def run() -> None:
        rows = [xt_order(orderId=str(i), clientOrderId=f"grid{i}") for i in range(1, 201)]
        t = CCXTSpotTransport("xt", "invented", mock_responses=[xt_reply(rows)])
        try:
            seen = await HistoryRead(t, "open", BTC, MID).advance(1)
            assert seen and {r["id"] for r in seen} == {r["orderId"] for r in rows}
            assert not t._replies
            assert t._sdk.recorder.frame == dict(
                path="open-order",
                api=["private", "spot"],
                method="GET",
                params=dict(symbol=MID, bizType="SPOT"),
            )
            with pytest.raises(ValueError, match="no continuation"):
                await t.page("open", BTC, MID, Cursor(2, "200", None))
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("venue", ["xt", "bingx", "bitfinex"])
def test_open_lists_are_bounded_before_the_sdk_parses_them(venue: str) -> None:
    rows = [None] * (MAX_ORDERS + 1)
    replies = {"xt": xt_reply(rows), "bingx": dict(data=dict(orders=rows)), "bitfinex": rows}
    with pytest.raises(ValueError, match="oversized"):
        page_count(venue, "open", replies[venue], 1)


def test_xt_open_roster_200_markets_consumes_one_list_per_symbol() -> None:
    async def run() -> None:
        markets = {f"COIN{i}/USDT": f"coin{i}_usdt" for i in range(200)}
        asset = dict(
            currency="usdt", availableAmount="0", frozenAmount="360000", totalAmount="360000"
        )
        replies = [xt_reply(dict(assets=[asset]))]
        for i, mid in enumerate(markets.values()):
            orders = [
                xt_order(
                    orderId=str(n),
                    clientOrderId=f"grid{n}",
                    symbol=mid,
                    baseCurrency=mid.split("_")[0],
                )
                for n in range(i * 18 + 1, i * 18 + 19)
            ]
            replies.extend([xt_reply(orders), xt_reply(dict(items=[])), xt_reply(dict(items=[]))])
        t = CCXTSpotTransport("xt", "invented", mock_responses=replies)
        try:
            read = AccountRead(t, markets, revision=lambda: 1, max_requests=601)
            while not (image := await read.advance(32)):
                assert read.requests % 32 == 0
            assert image["complete"] and read.requests == 601 and not t._replies
            assert {r["id"] for r in image["open"]} == {str(i) for i in range(1, 3601)}
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "bad",
    [
        dict(bizType="LEVER"),
        dict(orderType="MARKET"),
        dict(symbol="ETH_USDT"),
        dict(quoteQty="50"),
        dict(i="777"),
        dict(oi="888"),
        dict(q="1"),
        dict(t=1002),
        dict(feeCoin="ETH"),
        dict(fee=None),
        dict(feeCurrency="ETH"),
        dict(deductType="COUPON", deductFee="0.5"),
    ],
)
def test_execution_rejects_contradictions_discarded_by_ccxt(bad: Row) -> None:
    async def run() -> None:
        reply = xt_reply(dict(items=[xt_trade(**bad)]))
        t = CCXTSpotTransport("xt", "invented", mock_responses=[reply])
        try:
            with pytest.raises((ValueError, ReadError)):
                await t.page("trades", BTC, MID)
        finally:
            await t.close()

    asyncio.run(run())


def test_missing_canceled_order_requires_terminal_lookup_and_execution_pages() -> None:
    async def run() -> None:
        balances = [
            dict(currency="usdt", availableAmount="50.99", frozenAmount="0", totalAmount="50.99"),
            dict(currency="btc", availableAmount="0.5", frozenAmount="0", totalAmount="0.5"),
        ]
        replies = [
            xt_reply(dict(assets=balances)),
            xt_reply([]),
            xt_reply(dict(items=[])),
            xt_reply(partial()),
            xt_reply(dict(items=[xt_trade()])),
            xt_reply(dict(items=[])),
        ]
        t = CCXTSpotTransport("xt", "invented", mock_responses=replies)
        try:
            read = AccountRead(
                t, {BTC: MID}, revision=lambda: 1, required_terminal_ids={BTC: ("100001",)}
            )
            assert await read.advance(3) is None
            assert await read.advance(2) is None
            image = await read.advance(1)
            assert image and image["complete"] and not t._replies
            assert image["closed"][0]["remaining"] == "0.5"
            assert image["trades"][0]["order"] == image["closed"][0]["id"]
            assert image["trades"][0]["cost"] == "49"
            assert image["trades"][0]["fees"] == [{"currency": "USDT", "cost": "0.01"}]
        finally:
            await t.close()

    asyncio.run(run())
