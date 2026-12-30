"""Complete invented accounts through pinned CCXT methods, with sockets denied."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from grid.exchange.models import ReadError
from grid.exchange.order_audit import OKX_PENDING_TYPES
from grid.exchange.spot import AccountRead, CCXTSpotTransport, HistoryRead, _balance_rows
from grid.live.config import money, number
from tests.live.test_live_connections import fill, ok
from tests.live.test_supervision import facts, service, settings
from tests.native.test_runtime import NOW

type Row = dict[str, Any]
BTC = "BTC/USDT"
MID = "BTC-USDT"


def balance() -> Row:
    return ok([dict(details=[dict(ccy="USDT", eq="100", availBal="97", frozenBal="3")])])


def order(i: int) -> Row:
    return dict(
        instType="SPOT",
        instId=MID,
        ordId=str(i),
        clOrdId=f"g{i}",
        side="buy",
        ordType="limit",
        tdMode="cash",
        state="live",
        sz="1",
        px="100",
        accFillSz="0",
        cTime=str(NOW - 3),
        uTime=str(NOW - 2),
    )


@pytest.mark.parametrize("scope", [None, "account", "symbol"])
@pytest.mark.parametrize(
    "raw",
    [
        dict(state="live", accFillSz="0.5", avgPx="100"),
        dict(state="partially_filled", accFillSz="0"),
        dict(state="live", tradeQuoteCcy="USDC"),
    ],
)
def test_okx_account_read_refuses_contradictory_working_order(scope: str | None, raw: Row) -> None:
    async def run() -> None:
        start = [balance()]
        if scope == "account":
            start.extend(ok([]) for _ in OKX_PENDING_TYPES)
        empty_tail = [ok([]) for _ in range(3)]
        good_order = dict(
            order(100001),
            state="partially_filled",
            accFillSz="0.5",
            avgPx="100",
            tradeQuoteCcy="USDT",
        )
        executions = [ok([dict(fill(1), fillSz="0.5")]), ok([])]
        t = CCXTSpotTransport(
            "okx",
            "invented",
            mock_responses=[*start, ok([dict(order(100001), **raw)]), *empty_tail],
        )
        good = CCXTSpotTransport(
            "okx",
            "invented",
            mock_responses=[
                *start,
                ok([good_order]),
                *empty_tail[:2],
                *executions,
            ],
        )
        try:
            read = AccountRead(t, {BTC: MID}, revision=lambda: 1, native_scope=scope)
            assert await read.advance(len(start)) is None
            with pytest.raises(ValueError, match="OKX|response refused"):
                await read.advance()
            with pytest.raises(ValueError, match="finished"):
                await read.advance()
            assert t._replies and len(t._replies) == len(empty_tail)

            complete = AccountRead(good, {BTC: MID}, revision=lambda: 1, native_scope=scope)
            snapshot = await complete.advance(16)
            assert snapshot and snapshot["complete"] and not good._replies
            assert snapshot["open"][0]["filled"] == snapshot["trades"][0]["amount"] == "0.5"
        finally:
            await t.close()
            await good.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "bad",
    [
        dict(state="order_failed"),
        dict(state="mmp_canceled"),
        dict(state="effective", accFillSz="1", avgPx="100"),
        dict(state="filled", accFillSz="0.5", avgPx="100"),
        dict(state="canceled", tradeQuoteCcy="USDC"),
    ],
)
def test_okx_terminal_lookup_requires_native_spot_finality(bad: Row) -> None:
    async def run() -> None:
        good = dict(order(100001), state="canceled", accFillSz="0.5", avgPx="100")
        t = CCXTSpotTransport(
            "okx",
            "invented",
            mock_responses=[
                ok([]),
                ok([dict(order(100001), **bad)]),
                ok([]),
                ok([good]),
            ],
        )
        try:
            args = t, "closed", BTC, MID
            read = HistoryRead(*args, required_terminal_ids=("100001",))
            with pytest.raises(ValueError, match="OKX|response refused"):
                await read.advance(2)
            with pytest.raises(ValueError, match="finished"):
                await read.advance()
            retry = HistoryRead(*args, required_terminal_ids=("100001",))
            rows = await retry.advance(2)
            assert rows and rows[0]["status"] == "canceled" and rows[0]["filled"] == "0.5"
            assert not t._replies
        finally:
            await t.close()

    asyncio.run(run())


def test_account_pages_stay_private_until_exhausted() -> None:
    async def run() -> None:
        rows = [order(i) for i in range(101, 0, -1)]
        # Including both pages and the last empty result catches false exhaustion.
        raw = [balance(), ok(rows[:100]), ok(rows[100:]), ok([]), ok([]), ok([])]
        t = CCXTSpotTransport("okx", "invented", mock_responses=raw)
        try:
            markets = {BTC: MID}
            h = AccountRead(t, markets, revision=lambda: 2)
            markets.clear()
            assert await h.advance(2) is None
            assert await h.advance(1) is None
            frame = t._sdk.recorder.frame
            assert frame and frame["params"]["after"] == "2"
            assert await h.advance(2) is None
            result = await h.advance(1)
            assert result and h.requests == 6 and not t._replies
            assert h.markets == {BTC: MID}
            assert result["complete"] and result["revision"] == 2
            assert result["balances"] == {"USDT": dict(free="97", used="3", total="100")}
            assert len(result["open"]) == 101
            assert not result["closed"] and not result["trades"]
            with pytest.raises(ValueError, match="finished"):
                await h.advance()
        finally:
            await t.close()

    asyncio.run(run())


def test_200_market_read_installs_the_whole_roster_once(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        markets = {f"C{i}/USDT": f"C{i}-USDT" for i in range(200)}
        raw = [balance(), *[ok([])] * (3 * len(markets))]
        t = CCXTSpotTransport("okx", "invented", mock_responses=raw)
        install = t._client.set_markets
        calls = []

        def counted(rows: Any) -> Any:
            calls.append(len(rows))
            return install(rows)

        monkeypatch.setattr(t._client, "set_markets", counted)
        try:
            h = AccountRead(t, markets, revision=lambda: 2, max_requests=len(raw))
            while not (result := await h.advance(16)):
                assert h.requests % 16 == 0
            assert result["complete"] and h.requests == 601
            assert not t._replies and calls == [200]
        finally:
            await t.close()

    asyncio.run(run())


def test_cancelled_slice_cannot_publish_or_resume() -> None:
    async def run() -> None:
        t = CCXTSpotTransport("okx", "invented", mock_responses=[balance()])
        try:
            read = AccountRead(t, {BTC: MID}, revision=lambda: 1)
            async with t._lock:
                started = asyncio.create_task(read.advance(1))
                await asyncio.sleep(0)
                with pytest.raises(ValueError, match="finished"):
                    await read.advance()
                started.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await started
            with pytest.raises(ValueError, match="finished"):
                await read.advance()
            assert t._replies and read.requests == 1
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "failure", ["generation", "request_bound", "missing_page", "foreign_trade", "overlap"]
)
def test_invalid_accounts_never_publish_a_prefix(failure: str) -> None:
    async def run() -> None:
        rev = 1
        raw = [balance(), ok([]), ok([]), ok([])]
        if failure == "missing_page":
            raw[1] = {"code": "0"}
        if failure == "foreign_trade":
            raw[-1:] = [ok([fill(1)]), ok([])]
        if failure == "overlap":
            raw[1:3] = [ok([order(1)]), ok([]), ok([dict(order(1), state="canceled")]), ok([])]
        t = CCXTSpotTransport("okx", "invented", mock_responses=raw)
        try:
            read = AccountRead(
                t,
                {BTC: MID},
                revision=lambda: rev,
                max_requests=1 if failure == "request_bound" else 8,
            )
            assert await read.advance(1) is None
            if failure == "generation":
                rev += 1
            with pytest.raises(ValueError):
                await read.advance()
            with pytest.raises(ValueError, match="finished"):
                await read.advance()
            if failure in ("generation", "request_bound"):
                assert read.requests == 1
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "field", ["free", "total", "debt", "unexpected", "incomplete", "contradictory"]
)
def test_all_currencies_and_aggregate_metadata_are_checked(field: str) -> None:
    row = dict(free="1", used="0", total="1")
    cash = dict(free="100", used="0", total="100")
    reply: Row = dict(USDT=cash, BTC=row, info=[], timestamp=None, datetime=None)
    assert _balance_rows(reply) == {"USDT": cash, "BTC": row}
    if field == "incomplete":
        row.pop("used")
    elif field == "contradictory":
        row["total"] = "0"
    elif field == "unexpected":
        reply["free"] = {"USDT": "100", "BTC": "1", "ETH": "1"}
    else:
        reply[field] = {"USDT": "100", "BTC": "2"}
    with pytest.raises((ReadError, ValueError)):
        _balance_rows(reply)


@pytest.mark.parametrize("size", [1, 101])
def test_bitfinex_active_order_array_has_no_history_cursor(size: int) -> None:
    async def run() -> None:
        # The SDK normally truncates this non-paged endpoint to the local limit.
        active: list[list[Any]] = [
            [
                i,
                None,
                i + 500,
                "tBTCUST",
                NOW - 2,
                NOW - 1,
                "1",
                "1",
                "EXCHANGE LIMIT",
                None,
                None,
                None,
                0,
                "ACTIVE",
                None,
                None,
                "100",
                "0",
                "0",
                "0",
                None,
                None,
                None,
                0,
                0,
                None,
                None,
                None,
                "API>BFX",
                None,
                None,
                {},
            ]
            for i in range(1, size + 1)
        ]
        t = CCXTSpotTransport("bitfinex", "invented", mock_responses=[active])
        try:
            rows = await HistoryRead(t, "open", BTC, "tBTCUST").advance(1)
            assert rows and {r["id"] for r in rows} == {str(i) for i in range(1, size + 1)}
            assert not t._replies
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "venue,reply",
    [
        ("okx", ok([])),
        ("htx", {"status": "ok", "data": []}),
        ("gate", []),
        ("bitfinex", []),
        ("xt", {"rc": 0, "mc": "SUCCESS", "result": {"items": []}}),
        ("bingx", {"code": 0, "msg": "", "data": {"orders": [], "fills": []}}),
        ("kucoin", {"code": "200000", "data": {"items": [], "totalPage": 0, "currentPage": 1}}),
    ],
)
def test_seven_sdk_order_and_trade_envelopes(venue: str, reply: Any) -> None:
    async def run() -> None:
        first = dict(reply, result=[]) if venue == "xt" else reply
        t = CCXTSpotTransport(venue, "invented", mock_responses=[first, reply, reply])
        try:
            for stream in ("open", "closed", "trades"):
                assert await HistoryRead(t, stream, BTC, "BTCUSDT").advance(1) == []
            assert not t._replies
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("foreign_balance", [False, True])
def test_complete_sdk_snapshot_reaches_owner_once(tmp_path: Path, foreign_balance: bool) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("okx",))
        s = await service(tmp_path, cfg)
        try:
            await s.feed(facts(cfg))
            await s.control("resume", "test", "launch", confirmed=True)
            await s.step()
            account = s.accounts["okx"]
            first = next(iter(account.orders))
            account.match(first, NOW - 1)
            trade = account.trades[0]
            symbol = trade["symbol"]
            raw_id = account.sdk()._client.market(symbol)["id"]
            balances = (await account.snapshot())["balances"]
            details = [
                dict(ccy=code, eq=bal["total"], availBal=bal["free"], frozenBal=bal["used"])
                for code, bal in balances.items()
            ]
            if foreign_balance:
                details.append(dict(ccy="ETH", eq="1", availBal="1", frozenBal="0"))
            opened = []
            for cid, row in account.orders.items():
                item = dict(
                    order(int(row["id"])),
                    instId=raw_id,
                    clOrdId=cid,
                    side=row["side"],
                    sz=row["amount"],
                    px=row["price"],
                    accFillSz=row["filled"],
                )
                if cid != first:
                    opened.append(item)
            fee = money(-number(trade["fees"][0]["cost"]))
            execution = dict(
                fill(1),
                instId=raw_id,
                ordId=trade["order"],
                clOrdId=first,
                ts=str(NOW),
                fillTime=str(NOW - 1),
                fee=fee,
                fillPx=trade["price"],
                fillSz=trade["amount"],
            )
            done = dict(
                execution,
                state="filled",
                tdMode="cash",
                px=trade["price"],
                sz=trade["amount"],
                accFillSz=trade["amount"],
                avgPx=trade["price"],
                cTime=str(NOW - 3),
                uTime=str(NOW - 1),
            )
            raw = [
                ok([dict(details=details)]),
                ok(opened),
                ok([]),
                ok([done]),
                ok([]),
                ok([execution]),
                ok([]),
            ]
            before = account.calls["account"]
            for _ in range(2):
                t = CCXTSpotTransport("okx", account.account, mock_responses=raw)
                try:
                    read = AccountRead(t, {symbol: raw_id}, revision=lambda: account.revision)
                    account.use_mock_read(read)
                    status = await s.gateway.synchronize()
                    if foreign_balance:
                        assert status["recovery_hold"] and status["markets"][0]["owned"] == "0"
                        return
                    assert not status["recovery_hold"], status["hold_reason"]
                    assert status["markets"][0]["owned"] == "1"
                    assert read.requests == len(raw)
                finally:
                    await t.close()
            assert account.calls["account"] - before == 2 * len(raw)
            # An exhausted account fixture cannot fall back to simulated deltas.
            assert (await s.gateway.synchronize())["recovery_hold"]
        finally:
            await s.close()

    asyncio.run(run())


def test_failed_read_stays_read_only_after_restart_and_restore(tmp_path: Path) -> None:
    from grid.live.store import restore

    async def run() -> None:
        cfg = settings(tmp_path, ("okx",))
        s = await service(tmp_path, cfg)
        account = s.accounts["okx"]
        t = CCXTSpotTransport("okx", account.account, mock_responses=[{}])
        try:
            await s.feed(facts(cfg))
            await s.control("resume", "test", "invented", confirmed=True)
            assert (await s.step())["working_orders"] == 18
            # The previously good venue.bin must not silently reenable
            # the synthetic source, even when the SDK read fails immediately.
            original = (s.workspace / "venue.bin").read_bytes()
            account.use_mock_read(
                AccountRead(t, {"COIN/USDT": "COIN-USDT"}, revision=lambda: account.revision)
            )
            held = await s.gateway.synchronize()
            assert held["recovery_hold"] and held["fixture_venues"] == ["okx"]
            assert (s.workspace / "venue.bin").read_bytes() == original
            await s.backup()
            assert s.backup_path
            assert restore(s.backup_path, tmp_path / "copy")["backup_verified"]
        finally:
            await t.close()
            await s.close()
        for state in ("state", "copy"):
            s = await service(tmp_path, cfg, state=state)
            try:
                assert s.status["recovery_hold"] and not s.status["running"]
                assert s.status["fixture_venues"] == ["okx"]
                assert s.accounts["okx"]._mock_source
                with pytest.raises(ValueError, match="reconciled resume"):
                    await s.control("resume", "test", "no SDK evidence", confirmed=True)
                await s.control("emergency_halt", "test", "read only", confirmed=True)
                assert (await s.step())["working_orders"] == 18
                assert not s.accounts["okx"].calls["cancel"]
                assert not await s.owner.call(dict(type="ready_commands"))
            finally:
                await s.close()

    asyncio.run(run())
