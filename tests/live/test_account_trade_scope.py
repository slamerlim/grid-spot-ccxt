"""Execution identities are scoped exactly as the financial owner's receipts."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from grid.exchange.bingx_history import BingXHistory
from grid.exchange.spot import AccountRead, CCXTSpotTransport
from tests.live.test_account_sync import ROSTER, A, B, empty, image, venue_replies
from tests.live.test_bingx_bitfinex_account import BFX, TRADE
from tests.live.test_bingx_history import rows
from tests.live.test_live_connections import fill, ok
from tests.live.test_private_spot import bitfinex_notification
from tests.live.test_supervision import facts, service, settings
from tests.native.test_runtime import NOW

pytestmark = pytest.mark.usefixtures("empty_conditional_inventory")


def test_okx_same_trade_id_on_two_instruments_settles_both_once(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("okx",))
        supervisor = await service(tmp_path, cfg)
        account = supervisor.accounts["okx"]
        try:
            for asset in ("BTC", "ETH"):
                await supervisor.feed(facts(cfg, 0, asset))
            await supervisor.control("resume", "test", "invented", confirmed=True)
            assert (await supervisor.step())["working_orders"] == 36
            before = await image(account, [A, B])
            for client, order in account.orders.items():
                if order["price"] == "100":
                    account.match(client, NOW - 1)
            after = await image(account, [A, B])
            first, second = after[-2]["data"]
            assert first["instId"] != second["instId"] and first["billId"] != second["billId"]
            second["tradeId"] = first["tradeId"]
            transport = CCXTSpotTransport("okx", account.account, mock_responses=before + after * 2)
            sync = await supervisor.watch_account(transport, ROSTER)
            assert not (await supervisor.step())["recovery_hold"]
            for _ in range(2):
                sync.stream.inject("balance", {"total": {"USDT": "0"}})
                result = await supervisor.step()
                assert not result["recovery_hold"] and result["working_orders"] == 34
                assert [m["owned"] for m in result["markets"]] == ["1", "1"]
            assert not transport._replies and account.calls["place"] == 36
        finally:
            await supervisor.close()

    asyncio.run(run())


@pytest.mark.parametrize("duplicate", ["trade", "bill"])
def test_okx_repeated_trade_on_one_pair_or_account_bill_rejected(duplicate: str) -> None:
    async def run() -> None:
        first = fill(601)
        second = (
            dict(first, billId="3500")
            if duplicate == "trade"
            else dict(fill(602), instId=ROSTER[B], billId=first["billId"])
        )
        pages = [ok([first]), ok([second])] if duplicate == "trade" else [ok([first, second])]
        transport = CCXTSpotTransport("okx", "invented", mock_responses=empty()[:3] + pages)
        try:
            read = AccountRead(transport, ROSTER, revision=lambda: 1, native_scope="account")
            with pytest.raises(ValueError, match="repeated"):
                await read.advance(16)
            assert not transport._replies
        finally:
            await transport.close()

    asyncio.run(run())


def test_bitfinex_trade_overlap_still_requires_globally_distinct_ids() -> None:
    async def run() -> None:
        first = TRADE.copy()
        first[9:11] = ["-0.1", "UST"]
        second = first.copy()
        eth = "tETHUST"
        second[1] = eth
        transport = CCXTSpotTransport(
            "bitfinex", "invented", mock_responses=venue_replies("bitfinex")[:3] + [[first, second]]
        )
        try:
            read = AccountRead(
                transport, {A: BFX, B: eth}, revision=lambda: 1, native_scope="account"
            )
            with pytest.raises(ValueError, match="repeated"):
                await read.advance()
            assert not transport._replies
        finally:
            await transport.close()

    asyncio.run(run())


@pytest.mark.parametrize("corrupt", [False, True])
def test_bitfinex_full_trade_page_requires_an_exact_inclusive_anchor(corrupt: bool) -> None:
    async def run() -> None:
        order = bitfinex_notification("buy", cancel=True)[4]
        order[3], order[6], order[7], order[13], order[17] = BFX, 0, "10001", "EXECUTED", "100"
        order[4:6] = [NOW - 11_000, NOW]
        trades = [[i, BFX, NOW - i, *TRADE[3:9], "-0.1", "UST", 123] for i in range(1, 10002)]
        next_page = [trades[-2].copy(), trades[-1]]
        if corrupt:
            next_page[0][9] = "-0.2"
        replies = venue_replies("bitfinex")[:2] + [[order], [], trades[:-1], next_page, []]
        t = CCXTSpotTransport("bitfinex", "invented", mock_responses=replies)
        try:
            read = AccountRead(t, {A: BFX}, revision=lambda: 1, native_scope="account")
            assert await read.advance(3) is None
            assert t._preflight()["params"] == {"limit": 2500}
            assert await read.advance(2) is None
            assert t._preflight()["params"] == {"limit": 10000}
            if corrupt:
                with pytest.raises(ValueError, match="overlap"):
                    await read.advance(1)
                return
            assert await read.advance(1) is None
            assert t._preflight()["params"] == {"limit": 10000, "end": NOW - 10000}
            result = await read.advance(1)
            assert result and [int(r["id"]) for r in result["trades"]] == list(range(1, 10002))
            assert t._preflight()["params"] == {"limit": 10000, "end": NOW - 10002}
            assert not t._replies
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("scope", "side", "change"),
    [
        ("account", "buy", None),
        ("symbol", "sell", None),
        ("account", "buy", (11, 44555)),
        ("symbol", "sell", (11, 0)),
        ("symbol", "buy", (11, "123")),
        ("account", "sell", (7, "101")),
        ("symbol", "buy", (7, "99")),
        ("account", "buy", (2, NOW - 3)),
        ("symbol", "sell", (2, NOW)),
        ("account", "buy", (3, "100001")),
        ("account", "buy", (8, 0)),
        ("symbol", "sell", (4, "1")),
        ("account", "buy", (5, "101")),
        ("symbol", "sell", (5, "99")),
    ],
)
def test_bitfinex_execution_must_match_the_limit_order(
    scope: str, side: str, change: tuple[int, object] | None
) -> None:
    async def run() -> None:
        # A better fill price is valid. ORDER_PRICE must still be the original limit.
        order = bitfinex_notification(side, cancel=True)[4]
        price = "99" if side == "buy" else "101"
        order[3], order[6], order[13], order[17] = BFX, 0, "EXECUTED", price
        order[4:6] = [NOW - 2, NOW - 1]
        trade = TRADE.copy()
        # Both endpoints of the exchange's millisecond interval are inclusive.
        trade[2] = order[4] if side == "buy" else order[5]
        trade[4], trade[5], trade[7] = str(order[7]), price, "100.00"
        trade[9:11] = ["-0.1", "UST"]
        if change:
            trade[change[0]] = change[1]
        replies = venue_replies("bitfinex")[:2] + [[order], [], [trade], []]
        transport = CCXTSpotTransport("bitfinex", "invented", mock_responses=replies)
        try:
            read = AccountRead(transport, {A: BFX}, revision=lambda: 1, native_scope=scope)
            if change:
                with pytest.raises(ValueError, match="inconsistent Bitfinex execution"):
                    await read.advance()
                with pytest.raises(ValueError, match="finished"):
                    await read.advance()
            else:
                snapshot = await read.advance()
                assert snapshot and snapshot["trades"][0]["price"] == price
        finally:
            await transport.close()

    asyncio.run(run())


def test_bingx_scoped_recovery_preserves_both_markets_and_duplicate_checks() -> None:
    roster = {mid: (s, mid) for s, mid in ROSTER.items()}
    fills = rows(500, same_ms=True)
    a, b = fills[1::2], fills[::2]
    for first, second in zip(a, b, strict=True):
        second["id"] = first["id"]
    reader = BingXHistory("trades", roster, "", now_ms=fills[0]["timestamp"])
    assert reader.accept(fills) is None
    assert reader.accept(a) is None
    assert reader.accept(b) == a + b
    for stream, duplicate in (("trades", [a[0], a[0]]), ("open", [a[0], b[0]])):
        reader = BingXHistory(stream, roster, "", now_ms=fills[0]["timestamp"])
        with pytest.raises(ValueError, match="repeated"):
            reader.accept(duplicate)
