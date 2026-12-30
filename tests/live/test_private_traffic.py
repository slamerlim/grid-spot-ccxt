"""A continuous quote stream must not starve private account inspections."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from grid.live.owner import LiveError
from tests.live.test_private_inspection import posted
from tests.live.test_private_recovery import (
    _native_account,
    _native_order_push,
    _native_pages,
    _queue_native_pages,
)
from tests.live.test_private_spot import OKX_PENDING_QUERY, PENDING_REQUESTS
from tests.live.test_seven_account_sync import native_id
from tests.live.test_supervision import VENUES, facts, service, settings
from tests.native.test_runtime import NOW


async def unpaced(cost: Any) -> None:
    pass


@pytest.mark.parametrize("venue", VENUES)
def test_quotes_and_idle_ticks_can_overlap_private_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, venue: str
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, (venue,))
        s = await service(tmp_path, cfg)
        a = s.accounts[venue]
        try:
            events = [facts(cfg, 0, asset) for asset in ("TEST1", "TEST2")]
            for batch in events:
                await s.feed(batch)
            await s.control("resume", "test", "invented", confirmed=True)
            assert (await s.step())["working_orders"] == 36
            roster = {r["symbol"]: native_id(venue, r["symbol"]) for r in a.orders.values()}
            symbol = next(iter(roster))
            pages = await _native_pages(a, roster)
            async with _native_account(
                monkeypatch, venue, False, account=a.account, roster=roster, replies=pages
            ) as (sync, peer, wire, _):
                monkeypatch.setattr(sync.transport._client, "throttle", unpaced)
                advance = sync.advance
                books = [dict(batch[-1], ask="100.02") for batch in events]

                async def overlap(*args: Any, **kwargs: Any) -> dict[str, Any] | None:
                    read = await advance(*args, **kwargs)
                    await s.owner.call(dict(type="books", events=books))
                    idle = await s.owner.call(dict(type="tick", now_ms=NOW, response="monitor"))
                    assert not idle["commands"]
                    return read

                monkeypatch.setattr(sync, "advance", overlap)
                start = (await s.owner.call({"type": "cursor"}))["sequence"]
                probes = PENDING_REQUESTS.get(venue, 0)
                full = await sync.inspect(s.owner, max_requests=len(pages) + 1 + probes)
                assert full["read_symbols"] is None and full["sequence"] > start
                assert not wire.replies
                await s.owner.call(dict(books[0], ask="100.03"))
                cid = next(
                    k for k, r in a.orders.items() if r["symbol"] == symbol and r["price"] == "100"
                )
                a.match(cid, NOW - 1)
                await _native_order_push(sync, peer, symbol)
                narrow = await _native_pages(a, {symbol: roster[symbol]}, scoped=True)
                _queue_native_pages(wire, venue, narrow)
                scoped_probes = probes if venue in ("bingx", "kucoin") else 0
                check = await sync.inspect(s.owner, max_requests=len(narrow) + 1 + scoped_probes)
                assert check["sequence"] == (await s.owner.call({"type": "cursor"}))["sequence"]
                assert check["sequence"] > full["sequence"] + 1
                assert check["read_symbols"] == [symbol] and check["new_executions"] == 1
                assert not wire.replies and check["complete"] is False
                assert not posted(tmp_path / "state")
                assert sync.pending and not sync.current and sync.status()["full_ms"] is None
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("action", ["ownership", "halt", "settle", "place"])
def test_quote_cannot_hide_an_intervening_account_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("okx",))
        s = await service(tmp_path, cfg)
        a = s.accounts["okx"]
        try:
            events = facts(cfg, 0, "TEST")
            await s.feed(events)
            await s.control("resume", "test", "invented", confirmed=True)
            if action != "place":
                assert (await s.step())["working_orders"] == 18
            roster = {"TEST/USDT": "TEST-USDT"}
            pages = await _native_pages(a, roster)
            async with _native_account(
                monkeypatch, "okx", False, account=a.account, roster=roster, replies=pages
            ) as (sync, _, wire, _):
                monkeypatch.setattr(sync.transport._client, "throttle", unpaced)
                advance = sync.advance

                async def overlap(*args: Any, **kwargs: Any) -> dict[str, Any] | None:
                    read = await advance(*args, **kwargs)
                    if read is None:
                        return None
                    if action == "ownership":
                        await s.owner.call(
                            dict(type="unknown", market=events[-1]["market"], order_id=1)
                        )
                    elif action == "halt":
                        await s.control("emergency_halt", "test", "withdraw", confirmed=True)
                    elif action == "settle":
                        a.match(next(iter(a.orders)), NOW - 1)
                        assert not (await s.gateway.synchronize())["recovery_hold"]
                    else:
                        assert (await s.owner.call(dict(type="tick", now_ms=NOW)))["commands"]
                    await s.owner.call(dict(type="books", events=[events[-1]]))
                    return read

                monkeypatch.setattr(sync, "advance", overlap)
                with pytest.raises(LiveError, match="private account inspection refused"):
                    await sync.inspect(
                        s.owner, max_requests=len(pages) + 1 + len(OKX_PENDING_QUERY)
                    )
                assert sync.pending and not sync.current and not wire.replies
                assert len(posted(tmp_path / "state")) == int(action == "settle")
                assert not s.owner._runtime.failed
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("venue", "case"),
    [(v, "fill") for v in VENUES]
    + [
        ("okx", reason)
        for reason in ("other", "wallet", "lost", "budget", "limit", "second", "gap", "expired")
    ],
)
def test_private_push_during_scoped_wallet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, venue: str, case: str
) -> None:
    """A newer push invalidates all rows but an intact notification range can restart."""
    from grid.exchange.spot import AccountRevisionChanged
    from tests.live.test_private_inspection import unchanged

    async def run() -> None:
        cfg = settings(tmp_path, (venue,))
        s = await service(tmp_path, cfg)
        a = s.accounts[venue]
        try:
            for asset in ("TEST1", "TEST2"):
                await s.feed(facts(cfg, 0, asset))
            await s.control("resume", "test", "invented", confirmed=True)
            assert (await s.step())["working_orders"] == 36
            roster = {r["symbol"]: native_id(venue, r["symbol"]) for r in a.orders.values()}
            target, other = roster
            full = await _native_pages(a, roster)
            before = unchanged(s.owner, tmp_path)
            async with _native_account(
                monkeypatch, venue, False, account=a.account, roster=roster, replies=full
            ) as (sync, peer, wire, balance):
                monkeypatch.setattr(sync.transport._client, "throttle", unpaced)
                probes = PENDING_REQUESTS.get(venue, 0)
                await sync.inspect(s.owner, max_requests=len(full) + 1 + probes)
                assert not wire.replies
                await _native_order_push(sync, peer, target)
                sent = len(wire.sent)
                interrupts = {"limit": 3, "second": 2}.get(case, 1)
                _queue_native_pages(wire, venue, full)
                wire.replies[:] = wire.replies[:1] * interrupts
                expanded = case in ("other", "wallet", "lost")
                symbol = other if case == "other" else target
                a.match(
                    next(
                        k
                        for k, r in a.orders.items()
                        if r["symbol"] == symbol and r["price"] == "100"
                    ),
                    NOW - 1,
                )
                fresh = await _native_pages(
                    a, roster if expanded else {target: roster[target]}, scoped=not expanded
                )
                _queue_native_pages(wire, venue, fresh)
                wallets = 0
                read = sync.transport.balances

                async def change(**kwargs: Any) -> dict[str, Any]:
                    nonlocal wallets
                    result = await read(**kwargs)
                    wallets += 1
                    if wallets <= interrupts:
                        if case == "wallet":
                            peer.on_message_callback(peer, balance)
                            await asyncio.wait_for(sync.stream.dirty.wait(), 1)
                        elif case == "gap":
                            sync.stream._invalidate()
                        else:
                            await _native_order_push(sync, peer, symbol)
                            if case == "lost":
                                sync.stream.drain()
                            if case == "expired":
                                sync._clock = lambda: NOW + 30001
                    return result

                monkeypatch.setattr(sync.transport, "balances", change)
                inventory_pages = probes if expanded or venue in ("bingx", "kucoin") else 0
                budget = interrupts + len(fresh) + 1 + inventory_pages
                if case in ("gap", "limit", "expired"):
                    with pytest.raises(AccountRevisionChanged):
                        await sync.inspect(s.owner, max_requests=budget)
                    assert len(wire.sent) - sent == interrupts and sync._checked is None
                elif case == "budget":
                    with pytest.raises(ValueError, match="budget exhausted"):
                        await sync.inspect(s.owner, max_requests=budget - 1)
                    assert len(wire.sent) - sent == budget - 1 and sync._checked is None
                else:
                    result = await sync.inspect(s.owner, max_requests=budget)
                    assert len(wire.sent) - sent == budget and not wire.replies
                    assert result["read_symbols"] == (None if expanded else [target])
                    assert result["open_orders"] == (35 if expanded else 17)
                    assert result["new_executions"] == result["closed_orders"] == 1
                    assert result["revision"] == interrupts + 1 and not result["complete"]
                    assert sync._checked is None  # The execution remains unposted.
                assert not sync.current and sync.pending and unchanged(s.owner, tmp_path) == before
        finally:
            await s.close()

    asyncio.run(run())
