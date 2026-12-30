"""Synchronous book batches retain the paper venue's exact event order."""

import asyncio
import copy
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from grid.live.paper import PaperAccount, match_books
from tests.live.test_readiness import simulation
from tests.live.test_supervision import settings
from tests.native.test_runtime import NOW

type Row = dict[str, Any]


def quote(venue: str, asset: str, elapsed: int, size: str = "1") -> Row:
    return dict(
        market=f"{venue}:{asset}/USDT",
        observed_ms=NOW + elapsed,
        ask="98",
        bids=[["97", "5"]],
        asks=[["98", size]],
    )


async def place(a: PaperAccount, cid: str, asset: str, price: str) -> Row:
    return await a.place(
        dict(
            client_id=cid,
            symbol=f"{asset}/USDT",
            order_type="limit",
            side="buy",
            price=price,
            amount="1",
        )
    )


def state(a: PaperAccount) -> tuple[Any, ...]:
    return (
        a.orders,
        a.trades,
        a.total,
        a.books,
        a.last_trade,
        a.revision,
        a._next_event,
        a.dirty.is_set(),
    )


def test_interleaved_quotes_keep_price_time_priority_and_cancel_finality(tmp_path: Path) -> None:
    async def exercise() -> None:
        venues = ("first", "second")
        cfg = settings(tmp_path, venues)
        simulation(cfg, placement=2, cancel=7)
        accounts = {v: PaperAccount(cfg, v) for v in venues}
        for a in accounts.values():
            a.clock = lambda: NOW
            await place(a, "low", "A", "99")
            await place(a, "other", "B", "100")
            await place(a, "head", "A", "100")
            await place(a, "next", "A", "100")
            await a.cancel(dict(client_id="low", external_id="1"))
            a.dirty.clear()
        events = [
            quote("first", "A", 4, "1.5"),
            quote("second", "B", 4),
            quote("first", "B", 5),
            quote("first", "A", 4, "5"),  # Equal timestamp cannot replenish liquidity.
            quote("second", "A", 7, "5"),
            quote("first", "A", 8, "2"),
            quote("first", "B", 9),  # Its only order has already filled.
        ]
        original = copy.deepcopy(events)
        sequential = copy.deepcopy(accounts)
        batched_calls: list[str] = []
        single_calls: list[str] = []

        def clock(venue: str, calls: list[str]) -> int:
            calls.append(venue)
            return NOW + 10

        for v in venues:
            accounts[v].clock = partial(clock, v, batched_calls)
            sequential[v].clock = partial(clock, v, single_calls)
        for event in events:
            sequential[event["market"].split(":")[0]].book(event)
        match_books(accounts, events)
        assert batched_calls == single_calls == ["first", "second", "first", "second", "first"]
        assert events == original
        for v in venues:
            assert state(accounts[v]) == state(sequential[v])
            assert accounts[v].orders["low"]["status"] == "canceled"
        assert [(t["order"], t["amount"]) for t in accounts["first"].trades] == [
            ("3", "1"),
            ("4", "0.5"),
            ("2", "1"),
            ("4", "0.5"),
        ]
        # A later batch must see a newly placed order and its activation timer.
        a = accounts["first"]
        await place(a, "new", "B", "101")
        match_books(accounts, [quote("first", "B", 10)])
        assert a.orders["new"]["status"] == "open"
        a.advance(NOW + 12)
        assert a.orders["new"]["status"] == "closed"
        assert a.trades[-1]["price"] == "98"

    asyncio.run(exercise())


def test_read_only_account_rejects_explicit_and_automatic_changes(tmp_path: Path) -> None:
    a = PaperAccount(settings(tmp_path), "demo")
    a.clock = lambda: NOW
    asyncio.run(place(a, "head", "A", "100"))
    a._mock_source = True
    before = copy.deepcopy(state(a))
    a.book(quote("demo", "A", 1))
    match_books({"demo": a}, [quote("demo", "A", 2)])
    a.advance(NOW + 3)
    with pytest.raises(ValueError, match="read-only"):
        a.match("head", NOW + 4)
    with pytest.raises(ValueError, match="read-only"):
        a.finish_cancel("head")
    assert state(a) == before


def test_resting_grid_quotes_keep_exact_limits_and_financial_revision(tmp_path: Path) -> None:
    async def exercise() -> None:
        account = PaperAccount(settings(tmp_path), "demo")
        assert account.financial_revision == account.revision == 0
        account.clock = lambda: NOW
        await place(account, "low", "A", "97")
        limit = "97.9999999999999999999"
        await place(account, "high", "A", limit)
        await place(account, "later", "A", limit)
        placed = account.revision
        account.dirty.clear()
        account.clock = lambda: NOW + 5
        match_books({"demo": account}, [quote("demo", "A", i) for i in range(1, 5)])
        assert account.revision == placed + 4
        assert account.financial_revision == placed
        assert not account.trades and not account.dirty.is_set()
        event = dict(quote("demo", "A", 5), asks=[[limit, "2"]], ask=limit)
        account.book(event)
        assert [row["order"] for row in account.trades] == ["2"]
        assert account.financial_revision == account.revision > placed
        assert event["asks"] == [[limit, "2"]]
        event["bids"][0][0] = "1"
        event["asks"][0][1] = "0"
        assert account.books["A/USDT"]["bids"] == [["97", "5"]]
        account.advance(NOW + 6)
        assert [row["order"] for row in account.trades] == ["2", "3"]
        assert account.financial_revision == account.revision

    asyncio.run(exercise())


def test_resting_grid_keeps_trade_timer_and_cancel_deadline(tmp_path: Path) -> None:
    async def exercise() -> None:
        cfg = settings(tmp_path)
        simulation(cfg, placement=2, cancel=7)
        account = PaperAccount(cfg, "demo")
        account.clock = lambda: NOW
        await place(account, "low", "A", "95")
        await place(account, "high", "A", "97")
        await account.cancel(dict(client_id="low", external_id="1"))
        account.book(quote("demo", "A", 0))
        account.advance(NOW)
        assert account._next_event == NOW + 2
        account.match("high", NOW + 2, amount="0.5")
        filled = account.financial_revision
        account.advance(NOW + 2)
        assert account._next_event == NOW + 3
        account.advance(NOW + 3)
        assert account._next_event == NOW + 7
        assert account.financial_revision == filled
        account.advance(NOW + 7)
        assert account.orders["low"]["status"] == "canceled"
        assert account.financial_revision == account.revision > filled
        account.revision += 2  # A missed update invalidates financial reuse.
        account.clock = lambda: NOW + 8
        account.book(quote("demo", "A", 8))
        assert account.financial_revision == account.revision
        account.revision += 2
        account.acknowledge(account.revision)
        assert account.financial_revision == account.revision

    asyncio.run(exercise())
