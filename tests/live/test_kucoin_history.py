"""Classic HF account recovery using the pinned parser and intercepted private GETs."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from grid.exchange import kucoin_history as hf
from grid.exchange import spot
from grid.exchange.pagination import Cursor
from grid.exchange.spot import AccountRead, CCXTSpotTransport, HistoryRead
from tests.live.test_account_sync import venue_replies
from tests.live.test_private_spot import COMMAND, Interceptor, kucoin_empty_pending
from tests.live.test_spot_snapshot import BTC, MID

type Row = dict[str, Any]


def order(i: int, active: bool = True) -> Row:
    return dict(
        id=f"67{i:022x}",
        clientOid=f"5c{i:022x}",
        symbol=MID,
        tradeType="TRADE",
        type="limit",
        side="buy",
        price="70000",
        size="0.00001",
        dealSize="0" if active else "0.00001",
        dealFunds="0" if active else "0.677176",
        fee="0" if active else "0.000677176",
        feeCurrency="USDT",
        timeInForce="GTC",
        active=active,
        cancelExist=False,
        createdAt=1729577515444,
    )


def trade() -> Row:
    return dict(
        id=19814995255305,
        tradeId=11029373945659393,
        orderId=order(102)["id"],
        symbol=MID,
        side="buy",
        type="limit",
        tradeType="TRADE",
        liquidity="taker",
        price="67717.6",
        size="0.00001",
        funds="0.677176",
        fee="0.000677176",
        feeRate="0.001",
        feeCurrency="USDT",
        createdAt=1729577515473,
    )


def reply(*items: Row, **page: Any) -> Row:
    return dict(code="200000", data=dict(items=list(items), **page))


def active(total: int, page: int = 1) -> Row:
    start = (page - 1) * 50
    return reply(
        *(order(i + 1) for i in range(start, min(total, start + 50))),
        currentPage=page,
        pageSize=50,
        totalNum=total,
        totalPage=(total + 49) // 50,
    )


def test_current_hf_account_routes_and_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        wallet = venue_replies("kucoin")[0]
        api = Interceptor(
            monkeypatch,
            wallet,
            kucoin_empty_pending(),
            kucoin_empty_pending(),
            active(101),
            active(101, 2),
            active(101, 3),
            reply(
                dict(
                    order(102, False), hidden=False, iceberg=False, visibleSize="0", cancelAfter=0
                ),
                lastId=19814995255306,
            ),
            reply(),
            reply(trade(), lastId=19814995255305),
            reply(),
            wallet,
        )
        t = CCXTSpotTransport("kucoin", "invented")
        costs: list[int] = []

        async def throttle(cost: int) -> None:
            costs.append(cost)

        monkeypatch.setattr(t._client, "throttle", throttle)
        try:
            # Mirror the pinned SDK's private GET version resolution only.
            # Interceptor replaces signing itself before credentials can be read.
            options = t._client.options
            versions = options.get("versions", {}).get("private", {}).get("GET", {})
            assert all(versions.get(path, options["version"]) == "v1" for path in hf.PATHS.values())
            read = AccountRead(t, {BTC: MID}, revision=lambda: 1, native_scope="account")
            for _ in range(10):
                assert await read.advance(1) is None
            snapshot = await read.advance(1)
            assert snapshot and snapshot["complete"] is False
            assert snapshot["kucoin_pending_clear"] is True
            assert snapshot["source"] == "private_rest"
            assert len(snapshot["open"]) == 101
            assert snapshot["closed"][0]["id"] == order(102)["id"]
            (row,) = snapshot["trades"]
            assert row["id"] == "11029373945659393"
            assert row["order"] == order(102)["id"]
            assert row["fee"]["currency"] == "USDT" and row["fee"]["cost"] == "0.000677176"
            assert row["cost"] == "0.677176"
            assert all(f["api"] == ["private"] and f["method"] == "GET" for f in api.frames)
            assert [(f["path"], f["params"]) for f in api.frames[1:-1]] == [
                ("stop-order", dict(currentPage=1, pageSize=1)),
                ("oco/orders", dict(currentPage=1, pageSize=1, version="v3")),
                ("hf/orders/active/page", dict(symbol=MID, pageNum=1, pageSize=50)),
                ("hf/orders/active/page", dict(symbol=MID, pageNum=2, pageSize=50)),
                ("hf/orders/active/page", dict(symbol=MID, pageNum=3, pageSize=50)),
                ("hf/orders/done", dict(symbol=MID, limit=100)),
                ("hf/orders/done", dict(symbol=MID, limit=100, lastId=19814995255306)),
                ("hf/fills", dict(symbol=MID, limit=100)),
                ("hf/fills", dict(symbol=MID, limit=100, lastId=19814995255305)),
            ]
            assert not api.replies and costs == [5, 8, 2, *[2] * 7, 5]
        finally:
            await t.close()

    asyncio.run(run())


def test_28_markets_need_one_open_page_each_and_no_unscoped_calls() -> None:
    async def run() -> None:
        roster = {f"PAIR{i}/USDT": f"PAIR{i}-USDT" for i in range(28)}
        raw = [
            venue_replies("kucoin")[0],
            kucoin_empty_pending(),
            kucoin_empty_pending(),
            *[active(0)] * 28,
            *[reply()] * 56,
        ]
        t = CCXTSpotTransport("kucoin", "invented", mock_responses=raw)
        try:
            read = AccountRead(
                t, roster, revision=lambda: 1, native_scope="account", max_requests=87
            )
            assert await read.advance(3) is None
            for stream in ("open", "closed", "trades"):
                for mid in roster.values():
                    result = await read.advance(1)
                    frame = t._sdk.recorder.frame
                    assert frame and frame["path"] == hf.PATHS[stream]
                    assert frame["params"]["symbol"] == mid
            assert result and result["complete"] and read.requests == 87 and not t._replies
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("source", ["open", "closed", "lookup", "unified"])
@pytest.mark.parametrize(
    "extra",
    [dict(hidden=True), dict(iceberg=True), dict(visibleSize="0.00001"), dict(cancelAfter=9)],
)
def test_non_plain_kucoin_order_cannot_prove_account_history(source: str, extra: Row) -> None:
    async def run() -> None:
        is_open = source in ("open", "unified")
        different = dict(order(102, is_open), **extra)
        if source == "unified":
            t = CCXTSpotTransport("kucoin", "invented", mock_responses=[reply(different)])
            try:
                read = HistoryRead(t, "open", BTC, MID)
                with pytest.raises(ValueError, match="unexpected KuCoin spot execution policy"):
                    await read.advance(1)
            finally:
                await t.close()
            return

        raw = [venue_replies("kucoin")[0], kucoin_empty_pending(), kucoin_empty_pending()]
        terminal = {BTC: (different["id"],)} if source == "lookup" else {}
        match source:
            case "open":
                raw.append(reply(different, currentPage=1, pageSize=50, totalNum=1, totalPage=1))
            case "closed":
                raw.extend((active(0), reply(different, lastId=19814995255306)))
            case "lookup":
                raw.extend((active(0), reply(), dict(code="200000", data=different)))
        t = CCXTSpotTransport("kucoin", "invented", mock_responses=raw)
        try:
            read = AccountRead(
                t,
                {BTC: MID},
                revision=lambda: 1,
                native_scope="account",
                required_terminal_ids=terminal,
            )
            assert await read.advance(len(raw) - 1) is None
            with pytest.raises(ValueError) as refused:
                await read.advance(1)
            assert str(refused.value.__context__ or refused.value) == (
                "unexpected KuCoin spot execution policy"
            )
        finally:
            await t.close()

    asyncio.run(run())


def test_missing_terminal_uses_scoped_hf_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        wallet = venue_replies("kucoin")[0]
        canceled = dict(
            order(102), active=False, cancelExist=True, cancelledSize="0.00001", remainSize="0"
        )
        oid = canceled["id"]
        api = Interceptor(
            monkeypatch,
            wallet,
            kucoin_empty_pending(),
            kucoin_empty_pending(),
            active(0),
            reply(),
            dict(code="200000", data=canceled),
            reply(),
            wallet,
        )
        t = CCXTSpotTransport("kucoin", "invented")
        try:
            read = AccountRead(
                t,
                {BTC: MID},
                revision=lambda: 1,
                native_scope="account",
                required_terminal_ids={BTC: (oid,)},
            )
            assert await read.advance(5) is None
            assert await read.advance(1) is None
            assert api.sent[-1] == f"/api/v1/hf/orders/{oid}"
            assert api.frames[-1]["params"] == dict(orderId=oid, symbol=MID)
            snapshot = await read.advance(2)
            assert snapshot and not snapshot["complete"] and not api.replies
            (terminal,) = snapshot["closed"]
            assert terminal["id"] == oid and terminal["status"] == "canceled"
            hf.validate_order(terminal, MID)
            for bad in (
                dict(symbol="ETH-USDT"),
                dict(cancelExist=False),
                dict(active=True),
                dict(orderId="different"),
                dict(id="different"),
                dict(clientOid="another"),
                dict(tradeType="MARGIN_TRADE"),
                dict(remainSize="0.00001"),
                dict(cancelledSize="0"),
            ):
                with pytest.raises(ValueError):
                    hf.validate_order(dict(terminal, info=dict(canceled, **bad)), MID)
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("lookup", [False, True])
def test_classic_hf_multi_fill_uses_exact_cost_instead_of_rounded_average(lookup: bool) -> None:
    async def run() -> None:
        raw = dict(
            order(102, False), price="35", size="3", dealSize="3", dealFunds="100", fee="0.1"
        )
        first = dict(trade(), size="1", price="32", funds="32", fee="0.032")
        second = dict(
            first,
            id=first["id"] + 1,
            tradeId=first["tradeId"] + 1,
            createdAt=first["createdAt"] + 1,
            size="2",
            price="34",
            funds="68",
            fee="0.068",
        )
        history = (
            [reply(), dict(code="200000", data=raw)]
            if lookup
            else [reply(raw, lastId=101), reply()]
        )
        t = CCXTSpotTransport(
            "kucoin",
            "invented",
            mock_responses=[
                venue_replies("kucoin")[0],
                kucoin_empty_pending(),
                kucoin_empty_pending(),
                active(0),
                *history,
                reply(second, first, lastId=first["id"]),
                reply(),
            ],
        )
        try:
            result = await AccountRead(
                t,
                {BTC: MID},
                revision=lambda: 1,
                native_scope="account",
                known_orders={raw["id"]: BTC},
            ).advance()
            assert result and not t._replies
            (row,) = result["closed"]
            assert row["filled"] == "3" and row["cost"] == "100" and row["average"] is None
            assert [x["cost"] for x in result["trades"]] == ["68", "32"]
            parsed = t._client.parse_order(raw, t._client.market(BTC))
            assert parsed["average"] == "33.333333333333333333"
            # The legacy diagnostic has no validated HF cumulative fields.
            with pytest.raises(ValueError):
                t._check_read_order(parsed, BTC, MID)
            for bad in (
                dict(average="33.333333333333333334"),
                dict(cost="99", average="33"),
                dict(filled="2", average="50", remaining="1"),
                dict(info=dict(raw, avgDealPrice=parsed["average"])),
                dict(info=dict(raw, avgDealPrice="0")),
            ):
                with pytest.raises(ValueError):
                    t._check_read_order(dict(parsed, **bad), BTC, MID, native=True)
        finally:
            await t.close()

    asyncio.run(run())


def test_hf_order_ack_requires_verified_echo_and_preserves_trade_wallet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        intent = dict(COMMAND, venue="kucoin")
        detail = dict(order(102), clientOid=intent["client_id"], size="1", price="100")
        oid = detail["id"]
        ack = dict(orderId=oid, clientOid=intent["client_id"])
        api = Interceptor(
            monkeypatch,
            dict(code="200000", data=ack),
            dict(code="200000", data=detail),
            dict(code="200000", data=dict(orderId=oid)),
            venue_replies("kucoin")[0],
            dict(code="200000", data=ack),
        )
        monkeypatch.setattr(spot, "_authorize_order", lambda *args: None)
        t = CCXTSpotTransport("kucoin", "invented")
        try:
            assert (await t.execute(intent))["id"] == oid
            cancel = dict(intent, kind="Cancel", external_id=oid)
            assert (await t.execute(cancel))["id"] == oid
            await t.balances(markets={BTC: MID})
            # The second placement receives a replay of the earlier receipt.
            # It must stop before a lookup can adopt that order.
            with pytest.raises(ValueError, match="refused"):
                await t.execute(dict(intent, client_id="g" + "2" * 26))
            assert api.sent == [
                "/api/v1/hf/orders",
                f"/api/v1/hf/orders/{oid}",
                f"/api/v1/hf/orders/{oid}",
                "/api/v1/accounts",
                "/api/v1/hf/orders",
            ]
            assert [f["method"] for f in api.frames] == ["POST", "GET", "DELETE", "GET", "POST"]
            assert (
                api.frames[1]["params"] == api.frames[2]["params"] == dict(orderId=oid, symbol=MID)
            )
            assert api.frames[3]["params"] == dict(type="trade")
            assert not api.replies
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("invalid", [None, True, 0, -1, 1.25, "01", "1.0", 2**63])
def test_missing_or_ambiguous_hf_cursor_cannot_truncate_history(invalid: Any) -> None:
    with pytest.raises(ValueError):
        hf.rows("closed", reply(order(1, False), lastId=invalid), 1, {})
    with pytest.raises(ValueError):
        hf.params("trades", MID, Cursor(2, str(invalid), None))


def test_short_hf_pages_require_a_probe_and_cyclic_cursors_fail() -> None:
    totals: dict[str, int] = {}
    cursor = None
    for page, last in enumerate(("33", "21"), 1):
        row = order(page, False)
        assert hf.rows("closed", reply(row, lastId=last), page, totals) == ([row], None)
        cursor = hf.following("closed", cursor, totals)
        assert hf.params("closed", MID, cursor) == dict(symbol=MID, limit=100, lastId=int(last))
    with pytest.raises(ValueError, match="repeated"):
        hf.rows("closed", reply(order(3, False), lastId=33), 3, totals)


@pytest.mark.parametrize(
    "changes",
    [
        dict(currentPage=True),
        dict(currentPage=2),
        dict(totalPage=0),
        dict(totalNum=2),
        dict(pageSize=20),
        dict(pageSize=100),
        dict(items=[]),
        dict(hasNext=True),
        dict(lastId=10),
    ],
)
def test_inconsistent_page_cannot_prove_open_order_exhaustion(changes: Row) -> None:
    raw = active(1)
    raw["data"].update(changes)
    with pytest.raises(ValueError):
        hf.rows("open", raw, 1, {})


def test_exact_and_partial_fifty_order_pages_require_consistent_counts() -> None:
    rows, more = hf.rows("open", active(50), 1, {})
    assert len(rows) == 50 and more is False
    totals: dict[str, int] = {}
    full = active(51)
    rows, more = hf.rows("open", full, 1, totals)
    assert len(rows) == 50 and more is True
    truncated = active(51, 2)
    truncated["data"]["items"] = []
    with pytest.raises(ValueError):
        hf.rows("open", truncated, 2, totals)
    rows, more = hf.rows("open", active(51, 2), 2, totals)
    assert rows == [order(51)] and more is False
    full["data"]["items"].append(order(51))
    with pytest.raises(ValueError):
        hf.rows("open", full, 1, {})


@pytest.mark.parametrize("stream", ["closed", "trades"])
def test_kucoin_last_id_history_still_allows_one_hundred_rows(stream: str) -> None:
    rows = [
        order(i, False) if stream == "closed" else dict(trade(), id=i, tradeId=i)
        for i in range(100, 0, -1)
    ]
    assert hf.rows(stream, reply(*rows, lastId=1), 1, {}) == (rows, None)
    with pytest.raises(ValueError):
        hf.rows(stream, reply(*rows, rows[-1], lastId=1), 1, {})


def test_unstable_count_and_replayed_pages_fail() -> None:
    totals: dict[str, int] = {}
    assert hf.rows("open", active(101), 1, totals)[1] is True
    with pytest.raises(ValueError):
        hf.rows("open", active(102, 2), 2, totals)
    with pytest.raises(ValueError):
        hf.rows("open", active(101), 1, totals)
    with pytest.raises(ValueError):
        hf.params("open", "", None)
    with pytest.raises(ValueError):
        hf.rows("closed", active(0), 1, {})


@pytest.mark.parametrize(
    "field", ["feeCurrency", "fee", "funds", "tradeId", "tradeType", "price", "size", "createdAt"]
)
def test_ccxt_guesses_do_not_become_execution_evidence(field: str) -> None:
    row = trade()
    del row[field]
    with pytest.raises(ValueError):
        hf.rows("trades", reply(row, lastId=1), 1, {})


def test_foreign_product_or_legacy_active_flag_cannot_be_used() -> None:
    for bad in (
        dict(tradeType="MARGIN_TRADE"),
        dict(isActive=False),
        dict(active=False),
        dict(sizeUnit="BASE"),
    ):
        raw = active(1)
        raw["data"]["items"][0].update(bad)
        with pytest.raises(ValueError):
            hf.rows("open", raw, 1, {})


@pytest.mark.parametrize(
    "changes",
    [
        dict(
            liquidityRole="TAKER", value="0.677176", funds="9999", executionTime=1729577520123000000
        ),
        dict(ts=1729577520123000000),
        dict(time=1729577520123000000),
        dict(dealValue="0.677176"),
        dict(amount="400"),
        dict(value="400"),
        dict(dealPrice="400"),
        dict(createdAt=True),
    ],
)
def test_conflicting_classic_fill_cannot_change_parser_or_time(changes: Row) -> None:
    with pytest.raises(ValueError):
        hf.rows("trades", reply(dict(trade(), **changes), lastId=1), 1, {})


def test_terminal_partial_needs_confirmed_cancel_and_cumulative_cost() -> None:
    partial = dict(order(1, False), size="0.00002", cancelExist=True)
    assert hf.rows("closed", reply(partial, lastId=25), 1, {}) == ([partial], None)
    for bad in (dict(cancelExist=False), dict(dealFunds="0"), dict(dealSize="0.00003")):
        with pytest.raises(ValueError):
            hf.rows("closed", reply(dict(partial, **bad), lastId=25), 1, {})


def test_unsupported_tax_or_ambiguous_execution_identity_is_not_posted() -> None:
    for bad in (dict(tradeId=True), dict(feeCurrency=True), dict(tax="0.00001")):
        with pytest.raises(ValueError):
            hf.rows("trades", reply(dict(trade(), **bad), lastId=1), 1, {})


def test_large_page_gives_pending_private_callback_a_turn_before_ninth_order() -> None:
    async def run() -> None:
        transport = CCXTSpotTransport("kucoin", "invented", mock_responses=[active(17)])
        parsed: list[str] = []
        events: list[int] = []
        try:
            await transport._sdk.account_markets({BTC: MID})
            parse = transport._client.parse_order

            def observe(*args: Any, **kwargs: Any) -> Any:
                if not parsed:
                    asyncio.get_running_loop().call_soon(lambda: events.append(len(parsed)))
                row = parse(*args, **kwargs)
                parsed.append(row["id"])
                return row

            transport._client.parse_order = observe
            rows, _ = await transport._account_page("open", {MID: (BTC, MID)}, None, MID, {})
            assert len(rows) == len(parsed) == 17
            assert len(events) == 1 and 0 < events[0] <= 8
        finally:
            await transport.close()

    asyncio.run(run())
