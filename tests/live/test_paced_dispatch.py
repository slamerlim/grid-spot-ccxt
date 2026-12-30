"""Run the paced supervisor against independent invented accounts only."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from grid.live.execution import BatchError
from grid.live.paper import MarketRefresh, PaperAccount
from grid.live.store import Store, publish, restore
from tests.live.test_mr_c02_config import configuration as c02_configuration
from tests.live.test_mr_paper import bars
from tests.live.test_private_inspection import posted
from tests.live.test_supervision import VENUES, facts, launch, service, settings
from tests.native.test_runtime import NOW


def test_rotating_dispatch_and_slow_venue_do_not_occupy_only_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, VENUES)
        s = await service(tmp_path, cfg)
        try:
            for i in range(len(VENUES)):
                await s.feed(facts(cfg, i, "COIN" + str(i)))
            await s.control("resume", "test", "fair turns", confirmed=True)
            await s.owner.call(dict(type="tick", now_ms=NOW))
            ready = await s.owner.call(dict(type="ready_commands", limit=10))
            venues = [c["venue"] for c in ready]
            assert set(venues[:7]) == set(VENUES) and venues[7:] == venues[:3]
            small_turn = await s.owner.call(
                {
                    "type": "ready_commands",
                    "limit": 10,
                    "placement_limits": dict.fromkeys(VENUES, 1),
                }
            )
            assert small_turn == ready[:7]
            slow = s.accounts[venues[0]]
            peer = s.accounts[venues[1]]
            original = slow.pace
            s.gateway.concurrency = 1

            async def stalled(
                method: str, *, reserve_only: bool = False, symbol: str | None = None
            ) -> None:
                if method == "place":
                    async with asyncio.timeout(2):
                        while not peer.orders:
                            await asyncio.sleep(0.001)
                await original(method, reserve_only=reserve_only, symbol=symbol)

            monkeypatch.setattr(slow, "pace", stalled)
            results = await s.gateway.dispatch_batch([c["id"] for c in ready])
            assert all(r["outcome"] == "reconciled" for r in results)
            more = await s.owner.call(dict(type="ready_commands", limit=4))
            assert [c["venue"] for c in more] == venues[3:7]
            status = await s.owner.call(dict(type="status"))
            assert status["confirmed_open_orders"] == 10
            assert status["queued_placements"] == 116 and not status["attempted_commands"]
            await s.control("cancel_buys", "test", "exercise withdrawal priority", confirmed=True)
            withdraw = await s.owner.call(
                {
                    "type": "ready_commands",
                    "limit": 10,
                    "placement_limits": dict.fromkeys(VENUES, 0),
                }
            )
            assert len(withdraw) == 10 and all(c["kind"] == "Cancel" for c in withdraw)
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("venue_count", [1, 2])
def test_only_one_remaining_buy_venue_expands_the_wave(
    tmp_path: Path, venue_count: int
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, VENUES)
        s = await service(tmp_path, cfg)
        try:
            for i in range(venue_count):
                await s.feed(facts(cfg, i, f"COIN{i}"))
            await s.control("resume", "test", "verify final BUY scheduling", confirmed=True)
            await s.owner.call(dict(type="tick", now_ms=NOW))
            limits = dict.fromkeys(VENUES, 4)
            budgets = dict.fromkeys(VENUES, 100)
            request = dict(
                type="ready_commands", limit=100, placement_limits=limits, venue_limits=budgets
            )
            regular = await s.owner.call(request)
            expanded = await s.owner.call(dict(request, expand_buy_tail=True))
            assert len(regular) == 4 * venue_count
            assert len(expanded) == (6 if venue_count == 1 else 8)
            assert expanded[: len(regular)] == regular
            budgets[VENUES[0]] = 0
            assert all(
                c["venue"] != VENUES[0]
                for c in await s.owner.call(dict(request, expand_buy_tail=True))
            )
        finally:
            await s.close()

    asyncio.run(run())


def test_pending_book_releases_a_waiting_placement_without_spending_rate_slot(
    tmp_path: Path,
) -> None:
    async def run() -> None:
        account = PaperAccount(settings(tmp_path), "demo")
        account.rate = 10
        loop = asyncio.get_running_loop()
        booked = loop.time() + 5
        account._next = booked
        checked = asyncio.Event()
        pending: set[str] = set()

        async def allowed() -> bool:
            checked.set()
            return True

        account.allow_placement = allowed
        account.pending_quote = lambda venue, symbol: symbol in pending
        task = asyncio.create_task(account.pace("place", reserve_only=True, symbol="COIN/USDT"))
        async with asyncio.timeout(1):
            await checked.wait()
            pending.add("COIN/USDT")
            with pytest.raises(MarketRefresh):
                await task
        assert account._next == booked and not account.calls

        account._next = 0
        await account.pace("place", reserve_only=True, symbol="OTHER/USDT")
        assert account._next > loop.time() and not account.calls

    asyncio.run(run())


def test_mid_batch_book_preempts_and_rechecks_unsent_placements(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        now = NOW
        s = await service(tmp_path, cfg, lambda: now)
        try:
            await s.feed(facts(cfg))
            await s.control("resume", "test", "refresh", confirmed=True)
            account = s.accounts["demo"]
            account.rate = 20

            async def widen() -> None:
                nonlocal now
                while not account.orders:
                    await asyncio.sleep(0.001)
                now += 1
                book = dict(facts(cfg, at=now)[2], ask="110")
                publish(
                    s.workspace, "input.bin", dict(session=s.session, sequence=1, events=[book])
                )

            async with asyncio.timeout(4):
                await asyncio.gather(s.step(), widen())
            status = await s.step()
            assert s.last_input == 1 and status["markets"][0]["book_ms"] == now
            assert account.calls["place"] == status["confirmed_open_orders"] == 1
            assert status["queued_placements"] == 17 and status["running"]
            now += 1
            account.rate = 100000
            await s.feed([facts(cfg, at=now)[2]])
            status = await s.step()
            assert account.calls["place"] == status["confirmed_open_orders"] == 18
            assert not status["commands"] and not status["recovery_hold"]
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("when", ["queued", "paced"])
def test_c02_independent_fill_revokes_waiting_placements(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("demo", "peer"))
        c02 = c02_configuration()
        cfg.update(schema=c02["schema"], profile=c02["profile"])
        s = await service(tmp_path, cfg)
        state = tmp_path / "state"
        try:
            listings = []
            for i, asset in enumerate(("COIN", "OTHER")):
                item, _, book = facts(cfg, i, asset)
                await s.feed([item, bars(book["market"]), book])
                listings.append([cfg["venues"][i]["id"], f"{asset}/USDT", asset, "USDT", NOW])
            await s.feed([dict(type="mr_listings", as_of_ms=NOW, rows=listings)])
            await s.control("resume", "test", "fund C02", confirmed=True)
            await s.owner.call(dict(type="tick", now_ms=NOW))
            commands = await s.owner.call(dict(type="ready_commands", limit=2))
            assert {c["venue"] for c in commands} == {"demo", "peer"}
            assert all(
                outcome["outcome"] == "reconciled"
                for outcome in await s.gateway.dispatch_batch([c["id"] for c in commands])
            )
            demo, peer = s.accounts.values()
            ready = await s.owner.call(
                {"type": "ready_commands", "limit": 2, "placement_limits": {"peer": 0}}
            )
            assert len(ready) == 2 and all(c["venue"] == "demo" for c in ready)
            initial = next(iter(peer.orders))
            original = demo.pace
            prepare = demo.prepare
            prepared = []
            demo.rate = peer.rate = 20
            s.gateway.per_venue = 1

            async def track(command: dict[str, Any]) -> None:
                prepared.append(command["id"])
                await prepare(command)

            monkeypatch.setattr(demo, "prepare", track)

            async def pace(
                method: str, *, reserve_only: bool = False, symbol: str | None = None
            ) -> None:
                await original(method, reserve_only=reserve_only, symbol=symbol)
                if method == "place" and not peer.trades:
                    peer.match(initial, NOW - 1)

            if when == "queued":
                peer.match(initial, NOW - 1)
            else:
                monkeypatch.setattr(demo, "pace", pace)
            ids = [cmd["id"] for cmd in ready]
            results = await s.gateway.dispatch_batch(ids)
            assert [(r["outcome"], r["error"]) for r in results] == [
                ("deferred", "MarketRefresh")
            ] * 2
            assert prepared == ([] if when == "queued" else ids)
            assert demo.calls["place"] == peer.calls["place"] == 1
            status = await s.owner.call(dict(type="status"))
            assert status["running"] and not status["recovery_hold"]
            assert all(status["commands"][cid]["status"] == "queued" for cid in ids)
            assert [m["owned"] for m in status["markets"]] == ["0", "1"]
            assert posted(state) == peer.trades
            await s.backup()
            assert s.backup_path is not None
            destination = tmp_path / "restored"
            assert restore(s.backup_path, destination)["backup_verified"]
            assert (destination / "transactions.bin").read_bytes() == (
                s.backup_path / "transactions.bin"
            ).read_bytes()
            assert posted(destination) == peer.trades
        finally:
            await s.close()

        records: list[dict[str, Any]] = []
        with Store(state) as journal:
            journal.replay(records.append)
        attempts = [
            r["input"]
            for r in records
            if r["input"]["type"] in ("attempt_batch", "unsent_batch") and r["input"]["ids"] == ids
        ]
        assert attempts == (
            []
            if when == "queued"
            else [
                {"type": "attempt_batch", "ids": ids, "zero_fill_only": False},
                {"type": "unsent_batch", "ids": ids, "refresh_only": True},
            ]
        )

    asyncio.run(run())


def test_incremental_fills_gap_recovery_and_torn_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path))
        try:
            a = await launch(s)
            cursor = a.revision
            before = a.calls["account"]
            empty = await a.snapshot()
            assert empty["since"] == cursor and a.calls["account"] == before + 1
            assert not (empty["open"] or empty["closed"] or empty["trades"])
            cid = next(iter(a.orders))
            a.match(cid, NOW - 2, "0.4")
            delta = await a.snapshot()
            assert delta["since"] == cursor and len(delta["open"]) == len(delta["trades"]) == 1
            assert (await s.gateway.synchronize())["markets"][0]["owned"] == "0.4"
            a.match(cid, NOW - 1, "0.6")
            original = a.snapshot

            async def truncated() -> dict[str, Any]:
                page = await original()
                assert len(page["closed"]) == len(page["trades"]) == 1
                page["trades"].clear()
                return page

            monkeypatch.setattr(a, "snapshot", truncated)
            st = await s.gateway.synchronize()
            assert st["recovery_hold"] and st["markets"][0]["owned"] == "0.4"
            monkeypatch.setattr(a, "snapshot", original)
            full = await a.snapshot()
            assert "since" not in full and len(full["open"]) == 17 and len(full["trades"]) == 2
            st = await s.gateway.synchronize()
            assert (
                not st["recovery_hold"] and not st["running"] and st["markets"][0]["owned"] == "1"
            )
            assert not (await a.snapshot())["trades"]
            a.revision += 2
            assert "since" not in await a.snapshot()
            assert (await s.gateway.synchronize())["markets"][0]["owned"] == "1"
            a.trades[0]["fees"][0]["cost"] = "999"
            assert "since" not in await a.snapshot()
            st = await s.gateway.synchronize()
            assert st["recovery_hold"] and st["markets"][0]["owned"] == "1"
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("remaining", ["0", "999", "-1", "NaN"])
def test_reject_contradictory_open_remaining(tmp_path: Path, remaining: str) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path))
        try:
            account = await launch(s)
            row = next(iter(account.orders.values()))
            row["remaining"] = remaining
            account._changed()
            st = await s.gateway.synchronize()
            assert st["recovery_hold"] and not st["running"] and not st["reconciled_venues"]
            row["remaining"] = row["amount"]
            account._changed()
            assert not (await s.gateway.synchronize())["recovery_hold"]
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "field,value",
    [
        ("id", "foreign"),
        ("clientOrderId", "foreign"),
        ("status", "closed"),
        ("remaining", "0"),
        ("price", "1"),
    ],
)
def test_corrupt_replies_recover_only_from_independent_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: str
) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path))
        try:
            a: PaperAccount = s.accounts["demo"]
            await s.feed(facts(s.cfg))
            await s.control("resume", "test", "corrupt reply", confirmed=True)
            await s.owner.call(dict(type="tick", now_ms=NOW))
            cmd = (await s.owner.call(dict(type="ready_commands", limit=1)))[0]
            original = a.place

            async def corrupt(command: dict[str, Any]) -> dict[str, Any]:
                return {**await original(command), field: value}

            monkeypatch.setattr(a, "place", corrupt)
            result = (await s.gateway.dispatch_batch([cmd["id"]]))[0]
            assert result["error"] == "BatchError" and result["outcome"] == "reconciled"
            status = await s.owner.call(dict(type="status"))
            assert status["confirmed_open_orders"] == 1 and a.calls["place"] == 1
            assert cmd["id"] not in status["commands"]
        finally:
            await s.close()

    asyncio.run(run())


def test_canceled_read_retains_ownership_and_peers_keep_their_cursors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("okx", "htx"))
        s = await service(tmp_path, cfg)
        try:
            await s.feed(facts(cfg) + facts(cfg, 1, "OTHER"))
            await s.control("resume", "test", "independent recovery", confirmed=True)
            await s.step()
            good, failed = s.accounts.values()
            failed.disconnect()
            good.match(next(iter(good.orders)), NOW)
            status = await s.step()
            assert status["recovery_hold"] and status["reconciled_venues"] == [good.venue]
            delta = await good.snapshot()
            assert not delta["trades"] and not delta["open"] and "since" in delta
            failed.reconnect()
            assert "since" not in await failed.snapshot()
            entered, release = asyncio.Event(), asyncio.Event()
            read = good.snapshot

            async def slow() -> dict[str, Any]:
                entered.set()
                await release.wait()
                return await read()

            monkeypatch.setattr(good, "snapshot", slow)
            first = asyncio.create_task(s.gateway.synchronize())
            async with asyncio.timeout(5):
                await entered.wait()
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
                with pytest.raises(BatchError):
                    await s.gateway.synchronize()
                with pytest.raises(BatchError):
                    await s.gateway.dispatch_batch(["blocked"])
                release.set()
                await s.gateway.close()
            status = await s.owner.call(dict(type="status"))
            assert not status["recovery_hold"] and not status["running"]
            assert sum(m["owned"] == "1" for m in status["markets"]) == 1
        finally:
            await s.close()

    asyncio.run(run())


def test_lost_cancel_reply_consumes_inspection_but_waits_for_final_fills(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("okx",))
        cfg["simulation"] = dict(placement_delay_ms=0, cancel_delay_ms=30, assumed_ask_size="10")
        now = NOW
        s = await service(tmp_path, cfg, lambda: now)
        try:
            await s.feed(facts(cfg))
            await s.control("resume", "test", "start", confirmed=True)
            await s.step()
            a = s.accounts["okx"]
            cid = next(iter(a.orders))
            a.lose_reply.add(cid)
            await s.control("cancel_buys", "test", "withdraw", confirmed=True)
            status = await s.step()
            assert status["recovery_hold"] and not a.lose_reply and not a._inspect
            assert a.calls["cancel"] == 18 and a.calls["place"] == 18
            now += 10
            a.match(cid, now)
            status = await s.step()
            assert status["recovery_hold"] and status["markets"][0]["owned"] == "1"
            assert a.calls["place"] == 18
            now += 21
            status = await s.step()
            assert not status["recovery_hold"] and status["working_orders"] == 1
            assert a.calls["cancel"] == 18 and a.calls["place"] == 19
            assert [o["side"] for o in a.orders.values() if o["status"] == "open"] == ["sell"]
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("fault", ["none", "refused", "halt", "lost_cancel"])
def test_slow_placement_preflight_cannot_delay_peer_withdrawals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("okx", "htx", "gate"))
        s = await service(tmp_path, cfg)
        retiring, blocked, peer = s.accounts.values()
        entered, release, withdrawn = (asyncio.Event() for _ in range(3))
        try:
            first = facts(cfg)
            await s.feed(first + facts(cfg, 1, "OTHER") + facts(cfg, 2, "THIRD"))
            await s.control("resume", "test", "three grids", confirmed=True)
            await s.owner.call(dict(type="tick", now_ms=NOW))
            initial = await s.owner.call(dict(type="ready_commands"))
            await s.gateway.dispatch_batch([c["id"] for c in initial if c["venue"] == "okx"])
            assert len(retiring.orders) == 18 and not blocked.orders and not peer.orders
            changed = facts(cfg)[0]
            changed["market"]["rules"]["min_price"] = "95"
            await s.feed([changed])
            ready = await s.owner.call(dict(type="ready_commands"))
            ids = [c["id"] for c in ready]
            assert [c["kind"] for c in ready] == ["Cancel"] * 18 + ["PlaceLimit"] * 36
            if fault == "none":
                ids.reverse()
            if fault == "lost_cancel":
                retiring.lose_reply.add(next(iter(retiring.orders)))
            prepare, cancel = blocked.prepare, retiring.cancel

            async def pause(c: dict[str, Any]) -> None:
                entered.set()
                await release.wait()
                if fault == "refused":
                    raise ValueError("SDK refusal")
                await prepare(c)

            async def withdraw(c: dict[str, Any]) -> dict[str, Any]:
                try:
                    return await cancel(c)
                finally:
                    if retiring.calls["cancel"] == 18:
                        withdrawn.set()

            monkeypatch.setattr(blocked, "prepare", pause)
            monkeypatch.setattr(retiring, "cancel", withdraw)
            s.gateway.concurrency = 1
            task = asyncio.create_task(s.gateway.dispatch_batch(ids))
            try:
                async with asyncio.timeout(4):
                    await entered.wait()
                    await withdrawn.wait()
                    assert not blocked.calls["place"] and not peer.calls["place"]
                    assert all(o["status"] == "canceled" for o in retiring.orders.values())
                    if fault == "halt":
                        await s.control("emergency_halt", "test", "interrupt", confirmed=True)
            finally:
                release.set()
                results = await task
            assert [r["id"] for r in results] == ids
            status = await s.owner.call(dict(type="status"))
            assert retiring.calls["cancel"] == 18 and not status["attempted_commands"]
            assert blocked.calls["place"] == peer.calls["place"] == (18 if fault == "none" else 0)
            if fault == "none":
                assert status["confirmed_open_orders"] == 36 and not status["commands"]
                assert all(r["outcome"] == "reconciled" for r in results)
            else:
                assert all(r["outcome"] == "held" for r in results[18:])
                if fault == "refused":
                    assert status["recovery_hold"]
                if fault == "halt":
                    assert status["emergency"] and not status["running"]
        finally:
            release.set()
            await s.close()

    asyncio.run(run())
