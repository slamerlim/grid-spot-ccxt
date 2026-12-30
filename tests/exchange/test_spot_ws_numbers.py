"""Exercise real pinned WS handlers with invented frames and socket access denied."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from grid.exchange.market_stream import PublicMarketStream
from grid.exchange.models import MarketObservation, ObservedLimits, ReadError

pytestmark = pytest.mark.usefixtures("async_sockets")
S = "BTC/USDT"
T = 1798505648351
PRICE = "99.999999999999999999"


def stream(v: str, raw: str) -> PublicMarketStream:
    limits = ObservedLimits(None, None)
    market = MarketObservation(
        v,
        S,
        raw,
        "BTC",
        "USDT",
        "btc",
        "usdt",
        1,
        1,
        True,
        None,
        None,
        limits,
        limits,
        limits,
        limits,
        limits,
        None,
        None,
        (),
    )
    return PublicMarketStream(v, {S: market}, clock=lambda: T)


def test_xt_buffered_and_live_deltas_use_numeric_indices() -> None:
    async def run() -> None:
        feed = stream("xt", "btc_usdt")
        c = feed._client
        try:
            client = SimpleNamespace(resolve=lambda *_: None, subscriptions={})
            ob = c.order_book(dict(symbol=S, nonce=1, timestamp=T, asks=[], bids=[]), 20)
            c.orderbooks[S] = ob
            c.handle_book_delta(ob, dict(i=2, b=[[PRICE, "1"]], a=[["101", "3"]]))
            update = dict(
                event="depth_update@btc_usdt",
                data=dict(s="btc_usdt", t=T, i=3, a=[], b=[[PRICE, "2"]]),
            )
            c.handle_order_book(client, update)
            assert feed._book(S, ob, ws=True)["bids"] == [[PRICE, "2"]]
            c.handle_book_delta(ob, dict(i=4, b=[[PRICE, "0"]]))
            assert not ob["bids"]
            for amount in (-1, 0.1, "NaN"):
                with pytest.raises(ReadError):
                    c.handle_book_delta(ob, dict(i=5, b=[[PRICE, amount]]))
                assert c.safe_number(["2"], 0) == c.parse_number("2") == "2"
        finally:
            await feed.close()

    asyncio.run(run())


def test_gate_deletions_only_allowed_on_updates() -> None:
    async def run() -> None:
        feed = stream("gate", "BTC_USDT")
        c = feed._client
        try:
            client = SimpleNamespace(resolve=lambda *_: None)

            def change(full: bool, seq: int, size: str) -> None:
                result = dict(
                    s="ob.BTC_USDT.50", t=T, full=full, u=seq, a=[["101", "1"]], b=[[PRICE, size]]
                )
                c.handle_new_spot_order_book(client, dict(result=result))

            change(True, 1, "1")
            change(False, 2, "0")
            assert not c.orderbooks[S]["bids"]
            change(False, 3, "1")
            assert feed._book(S, c.orderbooks[S], ws=True)["bids"] == [[PRICE, "1"]]
            with pytest.raises(ReadError):
                change(False, 4, "-1")
            with pytest.raises(ReadError):
                change(True, 5, "0")
            with pytest.raises(ReadError):
                c.parse_order_book_bid_ask([PRICE, "0"])
        finally:
            await feed.close()

    asyncio.run(run())


@pytest.mark.parametrize("venue,raw", [("htx", "btcusdt"), ("bitfinex", "tBTCUST")])
def test_unquoted_ws_levels_are_exact_and_source_time_is_still_required(
    venue: str, raw: str
) -> None:
    async def run() -> None:
        feed = stream(venue, raw)
        c = feed._client
        try:
            # Initialize only the SDK event loop. No HTTP session or connection.
            c.asyncio_loop = asyncio.get_running_loop()
            c.open = lambda: None
            ws = c.client("wss://invented.invalid")
            assert ws is c.client("wss://invented.invalid")
            received: list[Any] = []
            ws.on_message_callback = lambda _, msg: received.append(msg)
            ws.handle_text_or_binary_message(b"[1,[[99.999999999999999999,1,1],[100.1,1,-1]]]")
            msg = received.pop()
            assert msg[1][0][0] == PRICE
            with pytest.raises(ReadError):
                ws.handle_text_or_binary_message('{"a":1,"a":2}')
            if venue == "htx":
                book = c.order_book(dict(symbol=S, nonce=1, timestamp=T, asks=[], bids=[]), 20)
                for side, row in zip(("bids", "asks"), msg[1], strict=True):
                    c.handle_delta(book[side], row[:2])
                assert feed._book(S, book, ws=True)["bids"] == [[PRICE, "1"]]
                return
            sub = dict(symbol=raw, prec="P0")
            c.handle_order_book(ws, msg, sub)
            c.handle_order_book(ws, [1, [PRICE, 3, "0.5"]], sub)
            book = c.orderbooks[S]
            assert book["bids"][0][:2] == [Decimal(PRICE), Decimal("0.5")]
            assert book["asks"][0][:2] == [Decimal("100.1"), Decimal("1")]
            checksum = c.crc32(PRICE + ":0.5:100.1:-1", True)
            c.handle_checksum(ws, [1, "cs", checksum], sub)
            with pytest.raises(ValueError, match="stale"):
                feed._book(S, book, ws=True)
            with pytest.raises(ValueError, match="stale"):
                feed._book(S, dict(book, timestamp=T), ws=False)
            assert c.parse_number("2") == "2"
        finally:
            await feed.close()

    asyncio.run(run())
