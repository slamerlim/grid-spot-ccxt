"""Untriggered OKX orders are invisible to an ordinary spot order audit."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from grid.exchange.spot import (
    PENDING_INVENTORY_FIELDS,
    AccountRead,
    AccountRevisionChanged,
    CCXTSpotTransport,
)
from grid.live.store import Store, private_seal
from tests.live.test_live_connections import ok
from tests.live.test_private_recovery import _native_pages
from tests.live.test_private_spot import OKX_PENDING_QUERY, Interceptor
from tests.live.test_spot_snapshot import BTC, MID, balance
from tests.live.test_supervision import facts, service, settings
from tests.native.test_runtime import NOW

PATH = "trade/orders-algo-pending"


def test_native_okx_pending_requests_are_account_wide_paced_and_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        wire = Interceptor(monkeypatch, balance(), *[ok([]) for _ in range(9)], balance())
        t = CCXTSpotTransport("okx", "invented")
        costs: list[float] = []

        async def throttle(cost: float) -> None:
            costs.append(cost)

        try:
            monkeypatch.setattr(t._client, "throttle", throttle)
            read = AccountRead(t, {BTC: MID}, native_scope="account", revision=lambda: 2)
            assert await read.advance(1) is None
            for kind in OKX_PENDING_QUERY:
                assert await read.advance(1) is None
                assert wire.frames[-1] == dict(
                    method="GET",
                    api=["private"],
                    path=PATH,
                    params=dict(instType="SPOT", ordType=kind, limit=1),
                )
                assert costs[-1] == 1 and wire.sent[-1] == "/api/v5/" + PATH
            assert await read.advance(3) is None
            result = await read.advance(1)
            assert result and result["okx_pending_clear"] is True
            assert result["source"] == "private_rest" and result["complete"] is False
            assert read.requests == len(wire.sent) == len(costs) == 11 and not wire.replies
        finally:
            await t.close()

    asyncio.run(run())


def test_symbol_read_cannot_refresh_pending_inventory() -> None:
    async def run() -> None:
        t = CCXTSpotTransport("okx", "invented", mock_responses=[balance(), *[ok([])] * 3])
        try:
            read = AccountRead(t, {BTC: MID}, native_scope="symbol", revision=lambda: 2)
            result = await read.advance(4)
            assert result and "okx_pending_clear" not in result
            assert read.requests == 4 and not t._replies
        finally:
            await t.close()

    asyncio.run(run())


def test_revision_during_pending_pacing_aborts_before_signing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        wire = Interceptor(monkeypatch, balance(), ok([]))
        t = CCXTSpotTransport("okx", "invented")
        changed = asyncio.Event()

        def guard() -> tuple[asyncio.Event, float]:
            if changed.is_set():
                raise AccountRevisionChanged("new account event")
            return changed, 5.0

        async def interrupted(cost: float) -> None:
            changed.set()
            await asyncio.Event().wait()

        token = t._read_guard.set(guard)
        try:
            read = AccountRead(t, {BTC: MID}, native_scope="account", revision=lambda: 1)
            assert await read.advance(1) is None
            monkeypatch.setattr(t._client, "throttle", interrupted)
            with pytest.raises(AccountRevisionChanged):
                await asyncio.wait_for(read.advance(1), timeout=1)
            assert read.requests == 2 and len(wire.frames) == len(wire.sent) == 1
        finally:
            t._read_guard.reset(token)
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("fault", ["preflight", "signed_query"])
def test_pending_probe_cannot_use_an_ordinary_route_or_lose_a_filter(
    monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    async def run() -> None:
        wire = Interceptor(monkeypatch, balance(), ok([]))
        t = CCXTSpotTransport("okx", "invented")
        try:
            read = AccountRead(t, {BTC: MID}, native_scope="account", revision=lambda: 1)
            assert await read.advance(1) is None
            if fault == "preflight":
                client = t._sdk._client
                monkeypatch.setattr(
                    client, "privateGetTradeOrdersAlgoPending", client.privateGetTradeOrdersPending
                )
            else:
                sign = t._client.sign

                def changed(*args: Any) -> dict[str, Any]:
                    request: dict[str, Any] = sign(*args)
                    request["url"] = request["url"].split("?")[0] + "?instType=SPOT"
                    return request

                monkeypatch.setattr(t._client, "sign", changed)
            with pytest.raises((ValueError, PermissionError)):
                await read.advance(1)
            assert read.requests == 2 and len(wire.sent) == 1 and len(wire.replies) == 1
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "reply",
    [
        ok([dict(instId="ETH-USDT", algoId="13", ordType="smart_iceberg")]),
        ok([{}]),
        {"code": "0", "data": {}},
        {"code": "0", "msg": "incomplete", "data": []},
        {"code": "0", "error": "partial", "data": []},
        {"code": "51000", "data": []},
        {"data": []},
    ],
)
def test_any_pending_row_or_failed_probe_invalidates_the_entire_read(reply: Any) -> None:
    async def run() -> None:
        t = CCXTSpotTransport(
            "okx", "invented", mock_responses=[balance(), *[ok([])] * 5, reply, ok([])]
        )
        try:
            read = AccountRead(t, {BTC: MID}, native_scope="account", revision=lambda: 4)
            with pytest.raises(ValueError):
                await read.advance(8)
            assert read.requests == 7 and t._replies and len(t._replies) == 1
            with pytest.raises(ValueError, match="finished"):
                await read.advance()
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("fault", ["budget", "revision"])
def test_interrupted_probe_prefix_never_carries_over_to_the_next_audit(fault: str) -> None:
    async def run() -> None:
        version = 1
        roster = {BTC: MID, "ETH/USDT": "ETH-USDT"}
        replies = [balance(), ok([]), ok([]), balance(), *[ok([])] * 9]
        t = CCXTSpotTransport("okx", "invented", mock_responses=replies)
        try:
            read = AccountRead(
                t, roster, native_scope="account", revision=lambda: version, max_requests=3
            )
            assert await read.advance(3) is None
            if fault == "revision":
                version += 1
                with pytest.raises(AccountRevisionChanged):
                    await read.advance(1)
            else:
                with pytest.raises(ValueError, match="budget exhausted"):
                    await read.advance(1)
            assert read.requests == 3
            fresh = AccountRead(t, roster, native_scope="account", revision=lambda: version)
            assert await fresh.advance(8) is None
            result = await fresh.advance(2)
            assert fresh.requests == 10 and not t._replies
            assert result and result["okx_pending_clear"] is True and result["complete"] is True
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("fault", ["foreign_order", "stripped_proof"])
@pytest.mark.parametrize("venue", ["okx", "gate", "htx"])
def test_gateway_requires_clear_inventory_before_posting_a_fill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str, venue: str
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, (venue, "demo"))
        field = PENDING_INVENTORY_FIELDS[venue]
        roster = {BTC: {"okx": MID, "gate": "BTC_USDT", "htx": "btcusdt"}[venue]}
        supervisor = await service(tmp_path, cfg)
        account = supervisor.accounts[venue]
        try:
            await supervisor.feed(facts(cfg, 0, "BTC"))
            await supervisor.control("resume", "test", "invented account", confirmed=True)
            initial = await supervisor.step()
            assert initial["working_orders"] == 18
            account.match(next(iter(account.orders)), NOW - 1)
            pages = await _native_pages(account, roster)
            empty_by_venue: dict[str, list[Any]] = {
                "okx": [ok([]) for _ in OKX_PENDING_QUERY],
                "gate": [[], []],
                "htx": [dict(code=200, data=[])],
            }
            empty = empty_by_venue[venue]
            pending = list(empty)
            if fault == "foreign_order":
                pending[-1] = {
                    "okx": ok([dict(instId="ETH-USDT", algoId="19", ordType="smart_iceberg")]),
                    "gate": [dict(id="19", currency_pair="ETH_USDT", status="CREATED")],
                    "htx": dict(code=200, data=[dict(accountId=101, symbol="ethusdt")]),
                }[venue]
            transport = CCXTSpotTransport(
                venue, account.account, mock_responses=[pages[0], *pending, *pages[1:]]
            )
            sync = await supervisor.watch_account(transport, roster)
            call = supervisor.owner.call

            async def without_proof(request: dict[str, Any]) -> Any:
                if request["type"] == "account_sync":
                    snapshot = next(row for row in request["snapshots"] if row["venue"] == venue)
                    assert snapshot.pop(field) is True
                    request["delivery_hashes"][venue] = private_seal(snapshot)
                return await call(request)

            with monkeypatch.context() as patch:
                if fault == "stripped_proof":
                    patch.setattr(supervisor.owner, "call", without_proof)
                held = await supervisor.gateway.synchronize()
            assert held["recovery_hold"] and not held["running"]
            assert held["reconciled_venues"] == ["demo"]
            assert held["markets"][0]["owned"] == "0" and sync.pending

            assert transport._replies is not None
            assert len(transport._replies) == (len(pages) - 1 if fault == "foreign_order" else 0)
            transport._replies.clear()
            transport._replies.extend([pages[0], *empty, *pages[1:]])
            recovered = await supervisor.gateway.synchronize()
            assert not recovered["recovery_hold"] and recovered["markets"][0]["owned"] == "1"
            assert not transport._replies and not sync.pending
        finally:
            await supervisor.close()
        records: list[dict[str, Any]] = []
        with Store(tmp_path / "state") as journal:
            journal.replay(records.append)
        audits = [
            read
            for record in records
            for read in record["input"].get("private_reads", ())
            if read["venue"] == venue
        ]
        assert len(audits) == 1 and audits[0][field] is True
        assert sum(len(record.get("fill_receipts", ())) for record in records) == 1 or any(
            record["input"].get("type") == "fill" for record in records
        )

    asyncio.run(run())
