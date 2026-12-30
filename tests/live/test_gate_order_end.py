"""Gate's dated execution query filters by the order end, not each fill time."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from grid.exchange.spot import AccountRead, AccountRevisionChanged, CCXTSpotTransport
from tests.live.test_private_spot import gate_order
from tests.live.test_spot_snapshot import BTC

pytestmark = pytest.mark.usefixtures("empty_conditional_inventory")

type Row = dict[str, Any]
MID = "BTC_USDT"
DAY = 86_400
NOW = 1_800_000_000
END = NOW - 8 * DAY
ORDER = "100001"


def history() -> tuple[Row, Row, Row]:
    opened = END - 40 * DAY
    order = dict(
        gate_order(),
        currency_pair=MID,
        status="closed",
        left="0",
        filled_amount="1",
        filled_total="100",
        create_time=str(opened),
        create_time_ms=opened * 1000,
        update_time=str(END),
        update_time_ms=END * 1000 + 100,
    )
    recent = dict(
        id="2",
        order_id=ORDER,
        currency_pair=MID,
        side="buy",
        create_time=str(END),
        create_time_ms=str(END * 1000),
        amount="0.4",
        price="100",
        fee="0",
        fee_currency="USDT",
    )
    older = dict(
        recent,
        id="1",
        create_time=str(opened + 1),
        create_time_ms=str((opened + 1) * 1000),
        amount="0.6",
    )
    return order, recent, older


def prefix(order: Row, recent: Row, *, listed: bool) -> list[Any]:
    closed = [[order], []] if listed else [[], order]
    return [[dict(currency="USDT", available="100", locked="0")], [], *closed, [recent], []]


@pytest.mark.parametrize("scope", ["account", "symbol"])
@pytest.mark.parametrize("listed", [False, True])
def test_older_known_gate_order_recovers_exact_fills(scope: str, listed: bool) -> None:
    async def run() -> None:
        order, recent, older = history()
        t = CCXTSpotTransport(
            "gate",
            "invented",
            mock_responses=[*prefix(order, recent, listed=listed), [older, recent], []],
        )
        try:
            read = AccountRead(
                t,
                {BTC: MID},
                revision=lambda: 1,
                native_scope=scope,
                known_orders={ORDER: BTC},
                now_ms=NOW * 1000,
            )
            assert await read.advance(8 if scope == "account" else 6) is None
            assert await read.advance(1) is None
            first = t._preflight()
            params = first["params"]
            assert first["path"] == "my_trades" and params["order_id"] == ORDER
            assert params["currency_pair"] == MID and "page" not in params
            assert int(older["create_time"]) < params["from"] <= END < params["to"]
            assert params["to"] - params["from"] <= 30 * DAY
            result = await read.advance(1)
            assert result and result["complete"] and not t._replies
            assert t._preflight()["params"] == dict(params, page=2)
            assert [(row["id"], row["amount"]) for row in result["trades"]] == [
                ("2", "0.4"),
                ("1", "0.6"),
            ]
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("condition", ["complete", "recent_end", "unbound"])
def test_gate_ordinary_history_ends_without_a_supplement(condition: str) -> None:
    async def run() -> None:
        order, recent, older = history()
        known = {} if condition == "unbound" else {ORDER: BTC}
        if condition == "recent_end":
            order.update(update_time=str(NOW - 1), update_time_ms=(NOW - 1) * 1000)
        pages = prefix(order, recent, listed=True)
        if condition == "complete":
            pages[-2].append(older)
        t = CCXTSpotTransport("gate", "invented", mock_responses=pages)
        try:
            read = AccountRead(
                t,
                {BTC: MID},
                revision=lambda: 1,
                native_scope="account",
                known_orders=known,
                now_ms=NOW * 1000,
            )
            result = await read.advance()
            assert result and read.requests == 8 and not t._replies
            assert len(result["trades"]) == (2 if condition == "complete" else 1)
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("fault", ["empty", "partial", "order", "overlap", "cost", "duplicate"])
def test_gate_incomplete_or_conflicting_supplement_never_delivers(fault: str) -> None:
    async def run() -> None:
        order, recent, older = history()
        bad = {
            "empty": [],
            "partial": [recent],
            "order": [dict(older, order_id="100002"), recent],
            "overlap": [older, dict(recent, fee="0.01")],
            "cost": [dict(older, price="99"), recent],
            "duplicate": [older, recent, recent],
        }[fault]
        t = CCXTSpotTransport(
            "gate",
            "invented",
            mock_responses=[
                *prefix(order, recent, listed=False),
                bad,
                [],
            ],
        )
        try:
            read = AccountRead(
                t,
                {BTC: MID},
                revision=lambda: 1,
                native_scope="account",
                known_orders={ORDER: BTC},
                now_ms=NOW * 1000,
            )
            assert await read.advance(8) is None
            with pytest.raises(ValueError):
                await read.advance()
            with pytest.raises(ValueError, match="finished"):
                await read.advance()
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("fault", ["budget", "revision", "none"])
def test_gate_supplement_pages_continue_under_account_fence(fault: str) -> None:
    async def run() -> None:
        order, recent, older = history()
        t = CCXTSpotTransport(
            "gate",
            "invented",
            mock_responses=[
                *prefix(order, recent, listed=True),
                [older],
                [recent],
                [],
            ],
        )
        try:
            revision = 1
            read = AccountRead(
                t,
                {BTC: MID},
                revision=lambda: revision,
                native_scope="account",
                known_orders={ORDER: BTC},
                now_ms=NOW * 1000,
                max_requests=9 if fault == "budget" else 11,
            )
            assert await read.advance(9) is None
            params = t._preflight()["params"]
            if fault == "budget":
                with pytest.raises(ValueError, match="budget"):
                    await read.advance(1)
            elif fault == "revision":
                revision += 1
                with pytest.raises(AccountRevisionChanged):
                    await read.advance(1)
            else:
                assert await read.advance(1) is None
                assert t._preflight()["params"] == dict(params, page=2)
                result = await read.advance(1)
                assert result and len(result["trades"]) == 2 and not t._replies
                assert t._preflight()["params"] == dict(params, page=3)
                return
            assert t._replies and len(t._replies) == 2
            with pytest.raises(ValueError, match="finished"):
                await read.advance(1)
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("changed_query", [False, True])
def test_gate_match_query_is_bound_before_direct_send(
    monkeypatch: pytest.MonkeyPatch, changed_query: bool
) -> None:
    from tests.live.test_xt_account_read import intercept

    async def run() -> None:
        order, recent, older = history()
        pages = prefix(order, recent, listed=True)
        stub = intercept(monkeypatch, {BTC: MID}, *pages, [older, recent], [], pages[0])
        t = CCXTSpotTransport("gate", "invented")
        original = t._client.sign

        def sign(path: str, api: list[str], method: str, params: Row) -> Row:
            request: Row = original(path, api, method, params)
            if path == "my_trades" and "order_id" in params:
                query = dict(params, order_id="100002") if changed_query else params
                request["url"] += "?" + t._client.urlencode(query, True)
            return request

        monkeypatch.setattr(t._client, "sign", sign)
        try:
            read = AccountRead(
                t,
                {BTC: MID},
                revision=lambda: 1,
                native_scope="symbol",
                known_orders={ORDER: BTC},
                now_ms=NOW * 1000,
            )
            assert await read.advance(6) is None
            if changed_query:
                with pytest.raises(PermissionError):
                    await read.advance(1)
                assert len(stub.sent) == 6 and len(stub.replies) == 3
                return
            result = await read.advance(3)
            assert result and not result["complete"] and result["source"] == "private_rest"
            assert len(result["trades"]) == 2 and not stub.replies
            assert stub.sent[-3:-1] == ["/api/v4/spot/my_trades"] * 2
        finally:
            await t.close()

    asyncio.run(run())


def test_gate_disconnected_order_fill_restores_once(tmp_path: Path) -> None:
    from grid.live.store import Store, restore
    from tests.live.test_gate_kucoin_account import image
    from tests.live.test_supervision import facts, service, settings
    from tests.native.test_runtime import NOW as PAPER_NOW

    async def run() -> None:
        now = PAPER_NOW
        cfg = settings(tmp_path, ("gate",))
        supervisor = await service(tmp_path, cfg, clock=lambda: now)
        markets = {BTC: MID}
        try:
            await supervisor.feed(facts(cfg, 0, "BTC"))
            await supervisor.control("resume", "test", "paper", confirmed=True)
            assert (await supervisor.step())["working_orders"] == 18
            account = supervisor.accounts["gate"]
            cid = next(k for k, order in account.orders.items() if order["price"] == "100")
            account.match(cid, now - 1)
            wallet, opened, _, closed, _, trades, _ = await image(account, markets)
            now += 8 * DAY * 1000
            pages = [wallet, opened, [], [], closed[0], [], trades, []]
            t = CCXTSpotTransport("gate", account.account, mock_responses=pages)
            await supervisor.watch_account(t, markets)
            current = await supervisor.gateway.synchronize()
            assert not current["recovery_hold"], current["hold_reason"]
            assert current["markets"][0]["owned"] == "1" and not t._replies
            assert t._preflight()["params"]["order_id"] == account.orders[cid]["id"]
            await supervisor.backup()
            assert supervisor.backup_path
            assert restore(supervisor.backup_path, tmp_path / "copy")["backup_verified"]
        finally:
            await supervisor.close()

        reopened = await service(tmp_path, cfg, clock=lambda: now, state="copy")
        try:
            assert reopened.status["recovery_hold"]
            t = CCXTSpotTransport("gate", reopened.accounts["gate"].account, mock_responses=pages)
            await reopened.watch_account(t, markets)
            recovered = await reopened.gateway.synchronize()
            assert not recovered["recovery_hold"] and not recovered["running"]
            assert recovered["funds"] == current["funds"] and not t._replies
        finally:
            await reopened.close()
        records: list[Row] = []
        with Store(tmp_path / "copy") as journal:
            journal.replay(records.append)
        assert (
            sum(len(r.get("fill_receipts", {})) + (r["input"]["type"] == "fill") for r in records)
            == 1
        )

    asyncio.run(run())


def test_gate_recovery_does_not_prove_spot_cancel_from_trigger_order(tmp_path: Path) -> None:
    from grid.live.store import restore
    from tests.live.test_gate_kucoin_account import image
    from tests.live.test_supervision import facts, service, settings

    async def run() -> None:
        cfg = settings(tmp_path, ("gate",))
        supervisor = await service(tmp_path, cfg)
        account = supervisor.accounts["gate"]
        markets = {BTC: MID}
        try:
            await supervisor.feed(facts(cfg, 0, "BTC"))
            await supervisor.control("resume", "test", "invented Gate", confirmed=True)
            assert (await supervisor.step())["working_orders"] == 18
            baseline = await image(account, markets)
            target, *remaining = baseline[1][0]["orders"]
            cid = next(cid for cid, row in account.orders.items() if row["id"] == target["id"])
            account.finish_cancel(cid)
            wallet = [dict(row) for row in baseline[0]]
            cash = account.balances()["USDT"]
            next(row for row in wallet if row["currency"] == "USDT").update(
                available=cash["free"], locked=cash["used"]
            )
            # An empty ordinary history has to fall back to the specific
            # order ID. A nested trigger cannot prove the result at that ID.
            opened = [dict(currency_pair=MID, total=len(remaining), orders=remaining)]
            prefix = [wallet, opened, [], []]
            canceled = dict(target, status="cancelled", finish_as="cancelled")
            ambiguous = dict(canceled, trigger=dict(price="108", rule=">="))
            ambiguous["trigger"]["text"] = ambiguous.pop("text")
            t = CCXTSpotTransport("gate", account.account, mock_responses=baseline)
            sync = await supervisor.watch_account(t, markets)
            first = await supervisor.step()
            assert not first["recovery_hold"] and first["working_orders"] == 18
            sync.stream.inject("gap")
            assert (await supervisor.step())["recovery_hold"]
            await sync.reconnect()
            assert t._replies is not None and not t._replies
            t._replies.extend([*prefix, ambiguous, []])
            held = await supervisor.step()
            assert (held["recovery_hold"], held["working_orders"]) == (True, 18)
            assert held["funds"] == first["funds"]
            assert t._replies.popleft() == [] and not t._replies
            frame = t._preflight()
            assert frame["path"] == "orders/{order_id}"
            assert frame["params"]["order_id"] == target["id"]

            t._replies.extend([*prefix, canceled, []])
            recovered = await supervisor.step()
            assert not recovered["recovery_hold"] and not recovered["running"]
            assert recovered["working_orders"] == recovered["confirmed_open_orders"] == 17
            assert account.calls["place"] == 18 and not t._replies
            await supervisor.backup()
            assert supervisor.backup_path
            assert restore(supervisor.backup_path, tmp_path / "copy")["backup_verified"]
        finally:
            await supervisor.close()

    asyncio.run(run())
