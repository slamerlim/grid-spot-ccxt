"""Offline XT account-wide recovery. The SDK signer and HTTP transport are intercepted."""

import asyncio
from typing import Any

import pytest

from grid.exchange import spot
from grid.exchange.models import Failure, ReadError
from grid.exchange.order_audit import market
from grid.exchange.spot import AccountRead, CCXTSpotTransport
from tests.live.test_private_spot import Interceptor
from tests.live.test_spot_snapshot import BTC
from tests.live.test_xt_orders import MID, partial, xt_order, xt_reply, xt_trade

type Row = dict[str, Any]
ETH = "ETH/USDT"
PAIR = {BTC: MID, ETH: "eth_usdt"}
BALANCE = xt_reply(
    dict(
        assets=[
            dict(currency="usdt", availableAmount="0", frozenAmount="360000", totalAmount="360000")
        ]
    )
)
EMPTY = xt_reply(dict(items=[], hasNext=False))
REJECTED = xt_order(
    symbol="eth_usdt",
    baseCurrency="eth",
    state="REJECTED",
    orderId="100005",
    clientOrderId="grid5",
    leavingQty="0",
)
EXPIRED = xt_order(state="EXPIRED", orderId="100003", clientOrderId="grid3")
WORKING = dict(partial(), closed=False, state="PARTIALLY_FILLED", leavingQty="0.5")


@pytest.mark.parametrize("fault", [dict(updatedTime=999), dict(createdTime=1001), dict(time=None)])
def test_account_snapshot_rejects_unproven_order_chronology(fault: Row) -> None:
    async def run() -> None:
        t = CCXTSpotTransport(
            "xt", "invented", mock_responses=[BALANCE, xt_reply([xt_order(**fault)]), EMPTY, EMPTY]
        )
        try:
            read = AccountRead(t, {BTC: MID}, revision=lambda: 1, xt_scope="account")
            with pytest.raises(ValueError, match="private spot request or response refused"):
                await read.advance(8)
            assert read.requests == 2 and t._replies and len(t._replies) == 2
        finally:
            await t.close()

    asyncio.run(run())


def test_account_history_preserves_raw_cursors_and_reconciles_all_states() -> None:
    async def run() -> None:
        filled = xt_order(
            state="FILLED",
            orderId="100002",
            clientOrderId="grid2",
            executedQty="1",
            leavingQty="0",
            tradeBase="1",
            tradeQuote="98",
            avgPrice="98",
        )
        replies = [
            BALANCE,
            xt_reply([]),
            xt_reply(
                dict(items=[dict(REJECTED, time=2000, updatedTime=2000), EXPIRED], hasNext=True)
            ),
            xt_reply(dict(items=[filled, partial()], hasNext=False)),
            EMPTY,
            xt_reply(
                dict(
                    items=[
                        xt_trade(
                            orderId="100002",
                            tradeId="800002",
                            time=2000,
                            quantity="1",
                            quoteQty="98",
                        ),
                        xt_trade(),
                    ]
                )
            ),
            EMPTY,
        ]
        t = CCXTSpotTransport("xt", "invented", mock_responses=replies)
        try:
            read = AccountRead(
                t,
                PAIR,
                revision=lambda: 1,
                xt_scope="account",
                required_terminal_ids={ETH: ("100005",)},
            )
            frames = []
            while True:
                snapshot = await read.advance(1)
                frame = t._sdk.recorder.frame
                assert frame and frame["method"] == "GET"
                frames.append((frame["path"], frame["params"]))
                if snapshot is not None:
                    break
            history = dict(direction="NEXT", limit=100, bizType="SPOT", hiddenCanceled="false")
            trade = dict(direction="NEXT", limit=100, bizType="SPOT")
            assert frames == [
                ("balances", {}),
                ("open-order", dict(bizType="SPOT")),
                ("history-order", history),
                ("history-order", dict(history, fromId="100003")),
                ("history-order", dict(history, fromId="100001")),
                ("trade", trade),
                ("trade", dict(trade, fromId="800001")),
            ]
            assert snapshot["complete"] and read.requests == len(replies) and not t._replies
            assert [(r["symbol"], r["status"]) for r in snapshot["closed"]] == [
                (ETH, "rejected"),
                (BTC, "expired"),
                (BTC, "closed"),
                (BTC, "canceled"),
            ]
            assert snapshot["closed"][-1]["remaining"] == "0.5"
            assert snapshot["trades"][-1]["cost"] == "49"
            assert snapshot["trades"][-1]["fees"] == [dict(currency="USDT", cost="0.01")]
        finally:
            await t.close()

    asyncio.run(run())


def test_single_market_all_states_and_missing_terminal_confirmation() -> None:
    async def run() -> None:
        replies = [
            BALANCE,
            xt_reply([]),
            xt_reply(dict(items=[EXPIRED])),
            EMPTY,
            xt_reply(partial()),
            xt_reply(dict(items=[xt_trade()])),
            EMPTY,
        ]
        t = CCXTSpotTransport("xt", "invented", mock_responses=replies)
        try:
            read = AccountRead(
                t,
                {BTC: MID},
                revision=lambda: 3,
                xt_scope="account",
                required_terminal_ids={BTC: ("100001",)},
            )
            assert await read.advance(3) is None
            frame = t._sdk.recorder.frame
            assert frame and frame["params"] == dict(
                direction="NEXT", limit=100, bizType="SPOT", hiddenCanceled="false"
            )
            assert await read.advance(2) is None
            frame = t._sdk.recorder.frame
            assert frame and frame["params"] == {"orderId": "100001"}
            assert await read.advance(1) is None
            snapshot = await read.advance(1)
            assert snapshot and snapshot["complete"] and not t._replies
            assert [r["status"] for r in snapshot["closed"]] == ["expired", "canceled"]
        finally:
            await t.close()

    asyncio.run(run())


def test_matching_partial_in_history_is_counted_once() -> None:
    async def run() -> None:
        replies = [
            BALANCE,
            xt_reply([WORKING]),
            xt_reply(dict(items=[WORKING])),
            EMPTY,
            xt_reply(dict(items=[xt_trade()])),
            EMPTY,
        ]
        t = CCXTSpotTransport("xt", "invented", mock_responses=replies)
        try:
            snapshot = await AccountRead(t, PAIR, revision=lambda: 1, xt_scope="account").advance()
            assert snapshot and len(snapshot["open"]) == 1 and not snapshot["closed"]
            assert len(snapshot["trades"]) == 1
        finally:
            await t.close()

    asyncio.run(run())


def test_full_pages_resume_past_short_tails_until_both_empty_probes() -> None:
    async def run() -> None:
        replies = [BALANCE, xt_reply([])]
        orders = [
            dict(partial(), orderId=str(n), clientOrderId=f"grid{n}") for n in range(101, 0, -1)
        ]
        trades = [xt_trade(orderId=str(n), tradeId=str(n + 200)) for n in range(101, 0, -1)]
        for rows in (orders, trades):
            replies.extend(
                [
                    xt_reply(dict(items=rows[:100], hasPrev=False, hasNext=True)),
                    xt_reply(dict(items=rows[100:], hasPrev=True, hasNext=False)),
                    EMPTY,
                ]
            )
        t = CCXTSpotTransport("xt", "invented", mock_responses=replies)
        try:
            read = AccountRead(t, PAIR, revision=lambda: 1, xt_scope="account")
            assert await read.advance(4) is None
            assert await read.advance(3) is None
            snapshot = await read.advance(1)
            assert snapshot and snapshot["complete"] and not t._replies
            assert [r["id"] for r in snapshot["closed"]] == [r["orderId"] for r in orders]
            assert [r["id"] for r in snapshot["trades"]] == [r["tradeId"] for r in trades]
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "pages",
    [
        [xt_reply([xt_order(symbol="other_usdt")])],
        [xt_reply([xt_order(baseCurrency="eth")])],
        [xt_reply([xt_order(), xt_order()])],
        [xt_reply([WORKING]), xt_reply(dict(items=[dict(WORKING, fee="0.02")])), EMPTY],
        [xt_reply([WORKING]), xt_reply(dict(items=[partial()])), EMPTY],
        [xt_reply([]), xt_reply(dict(items=[REJECTED] * 101))],
        [xt_reply([]), xt_reply(dict(items=[EXPIRED])), xt_reply(dict(items=[EXPIRED]))],
        [xt_reply([]), xt_reply(dict(items=[EXPIRED], hasNext=True)), EMPTY],
        [xt_reply([]), xt_reply(dict(items=[], hasNext=True))],
        [xt_reply([]), xt_reply(dict(items=[], hasPrev=True))],
        [xt_reply([]), xt_reply(dict(items=[EXPIRED], hasNext="false"))],
        [xt_reply([WORKING]), EMPTY, xt_reply(dict(items=[xt_trade(quoteQty="50")])), EMPTY],
        [xt_reply([WORKING]), EMPTY, xt_reply(dict(items=[xt_trade(symbol="ETH_USDT")])), EMPTY],
        [xt_reply([WORKING]), EMPTY, xt_reply(dict(items=[xt_trade(), xt_trade()])), EMPTY],
    ],
)
def test_account_read_rejects_malformed_or_inconsistent_pages(pages: list[Row]) -> None:
    async def run() -> None:
        t = CCXTSpotTransport("xt", "invented", mock_responses=[BALANCE, *pages])
        try:
            read = AccountRead(t, PAIR, revision=lambda: 1, xt_scope="account")
            with pytest.raises((ReadError, ValueError)):
                await read.advance()
            with pytest.raises(ValueError, match="finished"):
                await read.advance()
        finally:
            await t.close()

    asyncio.run(run())


def test_scope_budget_and_generation_guard() -> None:
    async def run() -> None:
        t = CCXTSpotTransport(
            "xt",
            "invented",
            mock_responses=[
                BALANCE,
                xt_reply([]),
                BALANCE,
                xt_reply([]),
                BALANCE,
                xt_reply([]),
                xt_reply(dict(items=[REJECTED])),
            ],
        )
        other = CCXTSpotTransport("okx", "invented", mock_responses=[])
        revision = 1

        def account(**opts: Any) -> AccountRead:
            return AccountRead(t, PAIR, revision=lambda: revision, xt_scope="account", **opts)

        try:
            with pytest.raises(ValueError, match="unsupported"):
                AccountRead(other, PAIR, revision=lambda: 1, xt_scope="account")
            with pytest.raises(ValueError, match="ambiguous"):
                account(required_terminal_ids={BTC: ("100005",), ETH: ("100005",)})
            with pytest.raises(ValueError, match="budget"):
                await account(max_requests=2).advance()
            read = account()
            assert await read.advance(2) is None
            revision += 1
            with pytest.raises(ValueError, match="changed"):
                await read.advance()
            with pytest.raises(ValueError, match="terminal order mismatch"):
                await account(required_terminal_ids={BTC: ("100005",)}).advance()
        finally:
            await t.close()
            await other.close()

    asyncio.run(run())


def intercept(
    monkeypatch: pytest.MonkeyPatch, markets: dict[str, str], *replies: Any
) -> Interceptor:
    stub = Interceptor(monkeypatch, *replies)

    def bind(venue: str, account: str, client: Any) -> None:
        stub.bind(venue, account, client)
        client.set_markets(
            [
                dict(
                    market(venue),
                    symbol=s,
                    id=mid,
                    base=s.partition("/")[0],
                    baseId=mid.partition("_")[0],
                    quote="USDT",
                    quoteId="usdt",
                )
                for s, mid in markets.items()
            ]
        )

    monkeypatch.setattr(spot, "_bind_account", bind)
    return stub


def test_stream_gap_during_open_page_invalidates_prefix() -> None:
    async def run() -> None:
        revision = 1
        rows = [xt_order(orderId=str(i), clientOrderId=f"grid{i}") for i in range(1, 150)]
        replies = [BALANCE, xt_reply(rows), EMPTY, EMPTY]
        t = CCXTSpotTransport("xt", "invented", mock_responses=replies)
        try:
            read = AccountRead(t, PAIR, revision=lambda: revision, xt_scope="account")
            assert await read.advance(1) is None
            pending = asyncio.create_task(read.advance(1))
            await asyncio.sleep(0)
            assert not pending.done() and t._replies and len(t._replies) == 2
            revision += 1
            with pytest.raises(ValueError, match="changed"):
                await pending
            with pytest.raises(ValueError, match="finished"):
                await read.advance()
            assert read.requests == 2
        finally:
            await t.close()

    asyncio.run(run())


def test_intercepted_xt_account_history_is_unfiltered_and_untrusted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        stub = intercept(
            monkeypatch,
            PAIR,
            BALANCE,
            xt_reply([]),
            xt_reply(dict(items=[REJECTED, partial()])),
            EMPTY,
            xt_reply(dict(items=[xt_trade()])),
            EMPTY,
            BALANCE,
        )
        t = CCXTSpotTransport("xt", "invented")
        try:
            read = AccountRead(t, PAIR, revision=lambda: 1, xt_scope="account")
            snapshot = await read.advance()
            assert snapshot and not snapshot["complete"] and snapshot["source"] == "private_rest"
            assert [r["status"] for r in snapshot["closed"]] == ["rejected", "canceled"]
            assert snapshot["trades"][0]["order"] == "100001"
            assert stub.frames[3]["params"] == dict(
                bizType="SPOT", limit=100, direction="NEXT", hiddenCanceled="false", fromId="100001"
            )
            assert stub.frames[5]["params"] == dict(
                bizType="SPOT", limit=100, direction="NEXT", fromId="800001"
            )
            assert read.requests == 7 and not stub.replies
        finally:
            await t.close()

    asyncio.run(run())


def test_200_symbols_untrusted_account_with_stock_rate_limiter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        markets = {f"COIN{i}/USDT": f"coin{i}_usdt" for i in range(200)}
        rows = [
            xt_order(
                orderId=str(n),
                clientOrderId=f"grid{n}",
                symbol=mid,
                baseCurrency=mid.partition("_")[0],
            )
            for i, mid in enumerate(markets.values())
            for n in range(i * 18 + 1, i * 18 + 19)
        ]
        stub = intercept(monkeypatch, markets, BALANCE, xt_reply(rows), EMPTY, EMPTY, BALANCE)
        assert len(stub.replies[1].body) < spot._MAX_RESPONSE
        t = CCXTSpotTransport("xt", "invented")
        try:
            read = AccountRead(t, markets, revision=lambda: 1, xt_scope="account", max_requests=5)
            assert t._client.enableRateLimit and t._client.rateLimit == 100
            assert await read.advance(4) is None
            snapshot = await read.advance(1)
            assert snapshot and not snapshot["complete"] and snapshot["source"] == "private_rest"
            assert {r["id"] for r in snapshot["open"]} == {str(i) for i in range(1, 3601)}
            assert {r["symbol"] for r in snapshot["open"]} == set(markets)
            assert read.requests == 5 and not stub.replies
            assert [f["path"] for f in stub.frames] == [
                "balances",
                "open-order",
                "history-order",
                "trade",
                "balances",
            ]
        finally:
            await t.close()

    asyncio.run(run())


def test_oversize_xt_response_never_becomes_empty_account(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        stub = intercept(monkeypatch, PAIR, BALANCE, b" " * (spot._MAX_RESPONSE + 1))
        t = CCXTSpotTransport("xt", "invented")
        try:
            read = AccountRead(t, PAIR, revision=lambda: 1, xt_scope="account")
            with pytest.raises(ReadError) as error:
                await read.advance()
            assert error.value.failure == Failure.BUDGET and not stub.replies
        finally:
            await t.close()

    asyncio.run(run())


def test_native_single_market_refresh_scopes_every_page(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        stub = intercept(
            monkeypatch,
            PAIR,
            BALANCE,
            xt_reply([]),
            xt_reply(dict(items=[EXPIRED])),
            EMPTY,
            EMPTY,
            BALANCE,
        )
        t = CCXTSpotTransport("xt", "invented")
        try:
            with pytest.raises(ValueError, match="unsupported"):
                AccountRead(t, PAIR, revision=lambda: 1, xt_scope="symbol")
            read = AccountRead(t, {BTC: MID}, revision=lambda: 1, xt_scope="symbol")
            result = await read.advance()
            assert result and not result["complete"] and len(result["closed"]) == 1
            assert not stub.replies and len(stub.frames) == 6
            for f in stub.frames[1:-1]:
                assert f["params"]["symbol"] == MID and f["params"]["bizType"] == "SPOT"
                assert "state" not in f["params"]
            assert stub.frames[3]["params"]["fromId"] == "100003"
        finally:
            await t.close()

    asyncio.run(run())
