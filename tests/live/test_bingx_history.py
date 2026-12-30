"""BingX account pagination through offline CCXT spot fixtures."""

import asyncio
import time
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest

from grid.exchange import bingx_history
from grid.exchange.bingx_history import LOOKBACK_MS, BingXHistory, FillWindow
from grid.exchange.models import ReadError
from grid.exchange.spot import AccountRead, AccountRevisionChanged, CCXTSpotTransport
from grid.live.config import money, number
from grid.live.owner import LiveError, Owner
from grid.live.reconciliation import canonical_trade
from grid.live.store import restore
from tests.live.test_bingx_bitfinex_account import image
from tests.live.test_mr_c02_config import configuration as c02_configuration
from tests.live.test_mr_paper import bars
from tests.live.test_private_inspection import posted
from tests.live.test_private_spot import BINGX_OCO_EMPTY, Interceptor, bingx_spot
from tests.live.test_spot_snapshot import BTC, MID
from tests.live.test_supervision import facts, service, settings
from tests.native.test_runtime import NOW as C02_NOW

type Row = dict[str, Any]
MARKETS = {"BTC/USDT": "BTC-USDT", "ETH/USDT": "ETH-USDT"}
ROSTER = {mid: (s, mid) for s, mid in MARKETS.items()}
NOW = 1_798_508_000_000
BALANCE = dict(code=0, data=dict(balances=[dict(asset="USDT", free="10000", locked="0")]))
EMPTY = dict(code=0, msg="", data=dict(orders=[]))
BINGX_OCO_ROUTE = "/openApi/spot/v1/oco/openOrderList"


@pytest.mark.usefixtures("empty_conditional_inventory")
@pytest.mark.parametrize("condition", ["expired", "closed", "recent", "unposted_old", "wrong_cost"])
def test_c02_bingx_recovers_committed_prefix_beyond_fill_window(
    tmp_path: Path, condition: str
) -> None:
    async def run() -> None:
        now = C02_NOW
        cfg = settings(tmp_path, ("bingx",))
        c02 = c02_configuration()
        cfg.update(schema=c02["schema"], profile=c02["profile"])
        worker = await service(tmp_path, cfg, lambda: now)
        try:
            venue = worker.accounts["bingx"]
            market, _, book = facts(cfg, asset="BTC")
            market["market"]["raw_id"] = MID
            await worker.feed([market, bars(book["market"]), book])
            await worker.feed(
                [dict(type="mr_listings", as_of_ms=now, rows=[["bingx", BTC, "BTC", "USDT", now]])]
            )
            await worker.control("resume", "test", "fund C02", confirmed=True)
            assert (await worker.step())["working_orders"] > 1
            cid = next(iter(venue.orders))
            venue.match(cid, now - 1, amount="0.25")
            initial = await worker.gateway.synchronize()
            assert initial["markets"][0]["owned"] == "0.25" and not initial["recovery_hold"]

            if condition == "unposted_old":
                venue.match(cid, now, amount="0.25")
            now += LOOKBACK_MS + (-10_000 if condition == "recent" else 10_000)
            venue.match(cid, now - 1, amount="0.25")
            roster = {BTC: MID}
            replies = await image(venue, roster)
            fills = replies[-1]["data"]["fills"]
            first = fills.pop(0)
            if condition == "unposted_old":
                fills.pop(0)
            assert len(fills) == 1 and first["time"] == C02_NOW - 1
            opened = replies[1]["data"]["orders"]
            partial = next(row for row in opened if row["executedQty"] != "0")
            if condition == "closed":
                venue.finish_cancel(cid)
                opened.remove(partial)
                replies.insert(
                    2, dict(code=0, data=dict(orders=[dict(partial, status="CANCELED")]))
                )
                replies[0]["data"]["balances"] = [
                    dict(asset=c, free=b["free"], locked=b["used"])
                    for c, b in venue.balances().items()
                ]
            elif condition == "wrong_cost":
                partial["cummulativeQuoteQty"] = money(number(partial["cummulativeQuoteQty"]) + 1)
            elif condition == "recent":
                # An order update timestamp cannot move the fill request's cutoff.
                partial["updateTime"] = now + LOOKBACK_MS
            transport = CCXTSpotTransport("bingx", venue.account, mock_responses=replies)
            sender = CCXTSpotTransport("bingx", venue.account, mock_responses=[])
            sync = await worker.watch_paper_account(sender, transport, roster)
            reconciled = await worker.gateway.synchronize()
            assert not transport._replies
            if condition not in ("expired", "closed"):
                assert reconciled["recovery_hold"] and reconciled["reconciled_venues"] == []
                assert reconciled["markets"][0]["owned"] == "0.25"
                assert len(posted(tmp_path / "state")) == 1
                return
            assert not reconciled["recovery_hold"] and reconciled["reconciled_venues"] == ["bingx"]
            assert reconciled["working_orders"] == initial["working_orders"] - (
                condition == "closed"
            )
            assert reconciled["markets"][0]["owned"] == "0.5"
            sync.stream.inject("gap")
            assert (await worker.gateway.synchronize())["recovery_hold"]
            sync._retry_at = time.monotonic() - 1
            assert transport._replies is not None
            transport._replies.extend(deepcopy(replies))
            reread = await worker.gateway.synchronize()
            assert sync.epoch == 2 and sync.status()["last_read"] == "full"
            assert not reread["recovery_hold"] and reread["markets"][0]["owned"] == "0.5"
            assert reread["working_orders"] == reconciled["working_orders"]
            await worker.backup()
            assert worker.backup_path is not None
            recovered = tmp_path / "restored"
            assert restore(worker.backup_path, recovered)["backup_verified"]
            assert (recovered / "transactions.bin").read_bytes() == (
                worker.backup_path / "transactions.bin"
            ).read_bytes()
            assert [trade["id"] for trade in posted(recovered)] == [
                str(first["id"]),
                str(fills[0]["id"]),
            ]
        finally:
            await worker.close()

    asyncio.run(run())


@pytest.mark.parametrize("scope", ["account", "symbol"])
def test_oco_clear_requires_signed_account_wide_probe_and_cannot_admit_private_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    async def run() -> None:
        config = settings(tmp_path, ("bingx",))
        config["venues"][0]["account"] = "invented"
        owner = Owner(tmp_path / "state", config)
        replies = [
            BALANCE,
            BINGX_OCO_EMPTY,
            EMPTY,
            EMPTY,
            dict(code=0, data=dict(fills=[])),
            BALANCE,
        ]
        wire = Interceptor(monkeypatch, *replies)
        transport = CCXTSpotTransport("bingx", "invented")
        request = aiohttp.ClientSession._request
        probes: list[tuple[str, dict[str, str]]] = []

        async def record(session: Any, method: str, url: Any, **kwargs: Any) -> Any:
            if url.path == BINGX_OCO_ROUTE:
                probes.append((method, dict(url.query)))
            return await request(session, method, url, **kwargs)

        try:
            monkeypatch.setattr(aiohttp.ClientSession, "_request", record)
            read = AccountRead(transport, {BTC: MID}, native_scope=scope, revision=lambda: 6)
            assert await read.advance(2) is None
            assert wire.sent[1:] == [BINGX_OCO_ROUTE]
            assert probes == [
                (
                    "GET",
                    dict(pageIndex="1", pageSize="1", timestamp="1234567890", signature="fixture"),
                )
            ]
            snapshot = await read.advance(4)
            assert snapshot and snapshot["bingx_pending_clear"] is True
            assert snapshot["source"] == "private_rest" and snapshot["complete"] is False
            assert read.requests == len(wire.sent) == len(replies) and not wire.replies

            journal = tmp_path / "state" / "transactions.bin"
            prior, owner_status = journal.read_bytes(), await owner.call({"type": "status"})
            plan = await owner._inspect_private("bingx", "invented", NOW)
            observation = dict(
                snapshot, stream_epoch=1, stream_degraded=False, stream_observed_ms=NOW
            )
            read_scope = None
            if scope == "symbol":
                observation.update(since=5, read_symbols=[BTC])
                read_scope = (5, (BTC,))
            result = await owner._inspect_private(
                "bingx", "invented", NOW, plan["inspection_sequence"], observation, read_scope
            )
            assert result["bingx_pending_clear"] is True and result["complete"] is False
            del observation["bingx_pending_clear"]
            with pytest.raises(LiveError, match="private account inspection refused"):
                await owner._inspect_private(
                    "bingx", "invented", NOW, plan["inspection_sequence"], observation, read_scope
                )
            assert await owner.call({"type": "status"}) == owner_status
            assert journal.read_bytes() == prior
        finally:
            await transport.close()
            await owner.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "reply",
    [
        dict(code=0, msg="", data=[dict(symbol="OTHER-USDT", orderId=7, status="PENDING")]),
        dict(code=0, msg="", data=[]),
        dict(code=0, msg="", data=dict(orders=[])),
        dict(code=0, msg=""),
        dict(msg="", data={}),
    ],
)
def test_oco_foreign_or_unproven_inventory_stops_before_regular_orders(
    monkeypatch: pytest.MonkeyPatch, reply: Row
) -> None:
    async def run() -> None:
        wire = Interceptor(monkeypatch, BALANCE, reply)
        transport = CCXTSpotTransport("bingx", "invented")
        try:
            read = AccountRead(transport, {BTC: MID}, native_scope="symbol", revision=lambda: 1)
            with pytest.raises(
                ValueError,
                match="unproven empty BingX OCO inventory|private spot request or response refused",
            ):
                await read.advance()
            assert read.requests == len(wire.sent) == 2 and wire.sent[1:] == [BINGX_OCO_ROUTE]
            with pytest.raises(ValueError, match="finished"):
                await read.advance()
        finally:
            await transport.close()

    asyncio.run(run())


def test_oco_probe_with_changed_signed_page_is_refused_before_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        wire = Interceptor(monkeypatch, BALANCE)
        transport = CCXTSpotTransport("bingx", "invented")
        sign = transport._client.sign

        def changed_page(*args: Any) -> Row:
            request: Row = sign(*args)
            if BINGX_OCO_ROUTE in request["url"]:
                request["url"] = request["url"].replace("pageIndex=1", "pageIndex=2")
            return request

        try:
            monkeypatch.setattr(transport._client, "sign", changed_page)
            read = AccountRead(transport, {BTC: MID}, native_scope="account", revision=lambda: 1)
            with pytest.raises(PermissionError, match="private execution disabled or proxy/route"):
                await read.advance()
            assert read.requests == len(wire.frames) == 2 and len(wire.sent) == 1
            assert wire.frames[-1]["path"] == "oco/openOrderList"
        finally:
            await transport.close()

    asyncio.run(run())


def test_oco_probe_invalidated_by_revision_change_during_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        revision = 1
        wire = Interceptor(monkeypatch, BALANCE, BINGX_OCO_EMPTY)
        transport = CCXTSpotTransport("bingx", "invented")
        request = aiohttp.ClientSession._request

        async def changed_revision(session: Any, method: str, url: Any, **kwargs: Any) -> Any:
            nonlocal revision
            reply = await request(session, method, url, **kwargs)
            if url.path == BINGX_OCO_ROUTE:
                revision += 1
            return reply

        try:
            monkeypatch.setattr(aiohttp.ClientSession, "_request", changed_revision)
            read = AccountRead(
                transport, {BTC: MID}, native_scope="account", revision=lambda: revision
            )
            with pytest.raises(AccountRevisionChanged):
                await read.advance()
            assert read.requests == 2 and wire.sent[1:] == [BINGX_OCO_ROUTE]
            with pytest.raises(ValueError, match="finished"):
                await read.advance()
        finally:
            await transport.close()

    asyncio.run(run())


def order(i: int) -> Row:
    raw: Row = bingx_spot(
        "buy",
        symbol="BTC-USDT" if i % 2 else "ETH-USDT",
        orderId=i,
        clientOrderId=f"c{i}",
        price="100",
        origQty="1",
    )["data"]
    return raw


def fill(i: int) -> Row:
    return dict(
        symbol="BTC-USDT",
        id=i,
        orderId=1,
        price="100",
        qty="1",
        quoteQty="100",
        commission="-0.1",
        commissionAsset="USDT",
        time=NOW - 501 + i,
        isBuyer=True,
        isMaker=True,
    )


@pytest.mark.parametrize(
    ("order_fields", "fill_fields"),
    [
        (dict(marginMode="ISOLATED"), {}),
        (dict(i="9989"), {}),
        (dict(origClientOrderId="foreign"), {}),
        (dict(orderStatus="PENDING"), {}),
        (dict(reduceOnly=False, ro=True), {}),
        (dict(fee="0.1", commission="0.2", feeAsset="USDT"), {}),
        ({}, dict(clientOrderId="foreign")),
        ({}, dict(side="SELL")),
        ({}, dict(amount="5")),
        ({}, dict(tradePrice="99")),
        ({}, dict(n="-0.3")),
        ({}, dict(N="BTC")),
        ({}, dict(isBuyer="true")),
        ({}, dict(tradeId=2)),
        ({}, dict(fillId="3")),
        ({}, dict(t=5)),
        ({}, dict(T=NOW)),
        ({}, dict(tradeTime=NOW)),
    ],
)
def test_bingx_history_refuses_contradictory_native_evidence(
    order_fields: Row, fill_fields: Row
) -> None:
    async def run() -> None:
        closed = dict(order(1), executedQty="1", cummulativeQuoteQty="100", status="FILLED")
        replies = [
            BALANCE,
            BINGX_OCO_EMPTY,
            EMPTY,
            dict(code=0, data=dict(orders=[{**closed, **order_fields}])),
            EMPTY,
            dict(code=0, data=dict(fills=[{**fill(1), **fill_fields}])),
        ]
        t = CCXTSpotTransport("bingx", "invented", mock_responses=replies)
        try:
            read = AccountRead(t, MARKETS, revision=lambda: 1, native_scope="account", now_ms=NOW)
            with pytest.raises(ValueError):
                await read.advance(8)
            with pytest.raises(ValueError, match="finished"):
                await read.advance(1)
        finally:
            await t.close()

    asyncio.run(run())


def test_bingx_history_preserves_execution_identity_when_order_lacks_client_echo() -> None:
    async def run() -> None:
        partial = dict(order(1), origQty="2", executedQty="1", cummulativeQuoteQty="100")
        del partial["clientOrderId"]
        trade = dict(
            fill(1),
            clientOrderId="c1",
            side="BUY",
            amount="1.0",
            n="-0.10",
            tradeId="1",
            t=1,
            fillId=1,
            T=NOW - 500,
            tradeTime=str(NOW - 500),
        )
        replies = [
            BALANCE,
            BINGX_OCO_EMPTY,
            dict(code=0, data=dict(orders=[partial])),
            EMPTY,
            dict(code=0, data=dict(fills=[trade])),
        ]
        t = CCXTSpotTransport("bingx", "invented", mock_responses=replies)
        try:
            read = AccountRead(t, MARKETS, revision=lambda: 1, native_scope="account", now_ms=NOW)
            snapshot = await read.advance()
            assert snapshot and snapshot["open"][0]["clientOrderId"] is None
            (execution,) = snapshot["trades"]
            assert execution["clientOrderId"] == "c1"
            assert canonical_trade(execution, "buy", "c1")["cost"] == "100"
            with pytest.raises(ValueError, match="trade identity"):
                canonical_trade(execution, "buy", "foreign")
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("commission", "asset", "expected"),
    [
        ("-0.1", "USDT", "0.1"),
        ("0", "USDT", "0"),
        ("0.1", "USDT", None),
        (None, "USDT", None),
        ("-0.1", None, None),
    ],
)
def test_bingx_fill_requires_explicit_fee_debit(
    commission: str | None, asset: str | None, expected: str | None
) -> None:
    async def run() -> None:
        closed = dict(order(1), executedQty="1", cummulativeQuoteQty="100", status="FILLED")
        trade = fill(1)
        for key, value in (("commission", commission), ("commissionAsset", asset)):
            if value is None:
                del trade[key]
            else:
                trade[key] = value
        replies = [
            BALANCE,
            BINGX_OCO_EMPTY,
            EMPTY,
            dict(code=0, data=dict(orders=[closed])),
            EMPTY,
            dict(code=0, data=dict(fills=[trade])),
        ]
        transport = CCXTSpotTransport("bingx", "invented", mock_responses=replies)
        try:
            read = AccountRead(
                transport, MARKETS, revision=lambda: 1, native_scope="account", now_ms=NOW
            )
            if expected is None:
                with pytest.raises((ValueError, ReadError)):
                    await read.advance(8)
                with pytest.raises(ValueError, match="finished"):
                    await read.advance(1)
            else:
                snapshot = await read.advance(8)
                assert snapshot is not None
                (execution,) = snapshot["trades"]
                assert canonical_trade(execution, "buy", "c1")["fees"] == [
                    {"currency": "USDT", "cost": expected}
                ]
        finally:
            await transport.close()

    asyncio.run(run())


def test_bingx_ignored_native_order_fee_currency_vetoes_sdk_currency_guess() -> None:
    async def run() -> None:
        raw = dict(order(1), commission="-0.1", commissionAsset="USDT")
        transport = CCXTSpotTransport("bingx", "invented", mock_responses=[dict(code=0, data=raw)])
        try:
            with pytest.raises(ValueError, match="BingX commission"):
                await transport.order("BTC/USDT", "BTC-USDT", "1")
        finally:
            await transport.close()

    asyncio.run(run())


def test_bingx_history_rejects_conflicting_single_symbol_pages_and_lookups() -> None:
    async def run() -> None:
        t = CCXTSpotTransport(
            "bingx",
            "invented",
            mock_responses=[
                dict(code=0, data=dict(fills=[dict(fill(1), side="SELL")])),
                dict(code=0, data=dict(order(1), clientOrderID="foreign")),
            ],
        )
        try:
            with pytest.raises(ValueError):
                await t.page("trades", "BTC/USDT", "BTC-USDT")
            with pytest.raises(ValueError):
                await t.order("BTC/USDT", "BTC-USDT", "1")
            assert not t._replies
        finally:
            await t.close()

    asyncio.run(run())


def test_saturated_open_and_burst_recover_with_one_sdk_call_per_advance() -> None:
    async def run() -> None:
        orders = [order(i) for i in range(1, 2002)]
        orders[0].update(origQty="502", executedQty="501", cummulativeQuoteQty="50100")
        fills = [fill(i) for i in range(1, 502)]
        replies = [
            BALANCE,
            BINGX_OCO_EMPTY,
            *[
                dict(code=0, msg="", data=dict(orders=part))
                for part in (orders[:2000], orders[::2], orders[1::2])
            ],
            EMPTY,
            *[
                dict(code=0, msg="", data=dict(fills=part))
                for part in (fills[:500], fills[:251], fills[250:])
            ],
        ]
        t = CCXTSpotTransport("bingx", "invented", mock_responses=replies)
        try:
            read = AccountRead(t, MARKETS, revision=lambda: 1, native_scope="account", now_ms=NOW)
            frames = []
            while True:
                snapshot = await read.advance(1)
                frame = t._sdk.recorder.frame
                assert frame and frame["method"] == "GET"
                frames.append((frame["path"], frame["params"]))
                if snapshot is not None:
                    break
            assert len(replies) == read.requests == 9 and not t._replies
            assert frames[1] == ("oco/openOrderList", {"pageIndex": 1, "pageSize": 1})
            assert frames[2:5] == [
                ("trade/openOrders", {}),
                ("trade/openOrders", {"symbol": "BTC-USDT"}),
                ("trade/openOrders", {"symbol": "ETH-USDT"}),
            ]
            start, split = NOW - (7 * 86_400_000 - 300_000) + 1, NOW - 250
            assert frames[6:] == [
                ("trade/myTrades", dict(limit=500, startTime=a, endTime=b))
                for a, b in ((start, NOW), (start, split), (split, NOW))
            ]
            assert {r["id"] for r in snapshot["open"]} == {str(i) for i in range(1, 2002)}
            assert [r["id"] for r in snapshot["trades"]] == [str(i) for i in range(1, 502)]
            assert snapshot["trades"][250]["fees"] == [dict(currency="USDT", cost="0.1")]
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["budget", "revision"])
def test_saturated_read_cannot_publish_a_prefix(failure: str) -> None:
    async def run() -> None:
        revision = 1
        replies = [
            BALANCE,
            BINGX_OCO_EMPTY,
            EMPTY,
            EMPTY,
            dict(code=0, data=dict(fills=[fill(i) for i in range(1, 501)])),
        ]
        t = CCXTSpotTransport("bingx", "invented", mock_responses=replies)
        try:
            read = AccountRead(
                t,
                MARKETS,
                revision=lambda: revision,
                native_scope="account",
                now_ms=NOW,
                max_requests=5,
            )
            assert await read.advance(5) is None
            revision += int(failure == "revision")
            with pytest.raises(ValueError, match="changed" if revision == 2 else "budget"):
                await read.advance(1)
            with pytest.raises(ValueError, match="finished"):
                await read.advance(1)
        finally:
            await t.close()

    asyncio.run(run())


def rows(n: int, *, same_ms: bool = False) -> list[Row]:
    return [
        dict(
            id=str(i),
            symbol="BTC/USDT" if i % 2 else "ETH/USDT",
            timestamp=NOW if same_ms else NOW - n + i,
        )
        for i in range(n)
    ]


def test_same_millisecond_fallback_includes_every_market_and_retains_the_window() -> None:
    read = BingXHistory("trades", ROSTER, "", now_ms=NOW)
    fills = rows(700, same_ms=True)
    assert read.accept(fills[:500]) is None and read.raw_id == "BTC-USDT"
    assert read.accept(fills[1::2]) is None and read.raw_id == "ETH-USDT"
    assert read.window and read.window.params("bingx", "trades") == dict(
        startTime=NOW - LOOKBACK_MS + 1, endTime=NOW
    )
    assert read.accept(fills[::2]) == fills[1::2] + fills[::2]
    with pytest.raises(ValueError, match="finished"):
        read.accept([])


@pytest.mark.parametrize("stream, limit", [("open", 2000), ("trades", 500)])
def test_saturated_single_instrument_remains_ambiguous(stream: str, limit: int) -> None:
    read = BingXHistory(stream, ROSTER, "BTC-USDT", now_ms=NOW)
    with pytest.raises(ValueError, match="saturated"):
        read.accept(rows(limit * 2, same_ms=True)[1::2])


def test_open_order_change_during_symbol_recovery_requires_restart() -> None:
    read = BingXHistory("open", ROSTER, "")
    orders = rows(2000)
    assert read.accept(orders) is None
    assert read.accept(orders[1::2]) is None
    with pytest.raises(ValueError, match="anchor"):
        read.accept([dict(orders[0], filled="1"), *orders[2::2]])


@pytest.mark.parametrize("fault", ["omission", "mutation", "boundary", "duplicate", "range"])
def test_contradictory_or_incomplete_fill_children(fault: str) -> None:
    read = BingXHistory("trades", ROSTER, "", now_ms=NOW)
    fills = rows(501)
    assert read.accept(fills[:500]) is None
    assert read.accept(fills[:251]) is None
    tail = fills[250:]
    if fault == "omission":
        del tail[1]
    elif fault == "mutation":
        tail[1] = dict(tail[1], cost="500")
    elif fault == "boundary":
        del tail[0]
    elif fault == "duplicate":
        tail.append(tail[1])
    else:
        tail.append(fills[1])
    with pytest.raises(ValueError):
        read.accept(tail)


def test_window_validation() -> None:
    window = FillWindow(1, "", NOW, start_ms=NOW - LOOKBACK_MS + 1)
    for args in (("bingx", "open"), ("bitfinex", "trades")):
        with pytest.raises(ValueError):
            window.params(*args)
    for start in (0, NOW - LOOKBACK_MS, NOW + 1):
        with pytest.raises(ValueError):
            FillWindow(1, "", NOW, start_ms=start).params("bingx", "trades")


def test_window_age_counts_earlier_reads_and_time_in_flight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start_ns = 100
    now_ns = start_ns + 299_999_999_999
    monkeypatch.setattr(bingx_history, "time", SimpleNamespace(monotonic_ns=lambda: now_ns))
    read = BingXHistory("trades", ROSTER, "", now_ms=10_800_000, start_ns=start_ns)
    assert read.window and read.window.params("bingx", "trades") == dict(
        startTime=1, endTime=10_800_000
    )
    now_ns += 1
    with pytest.raises(ValueError, match="expired"):
        read.window.params("bingx", "trades")
    with pytest.raises(ValueError, match="expired"):
        read.accept([])
