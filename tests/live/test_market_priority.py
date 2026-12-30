"""A throttled mock market must not hold up the emergency control lane."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from grid.exchange.spot import CCXTSpotTransport
from grid.live import listings
from grid.live.config import load_configuration, money, number
from grid.live.mr import HOUR
from grid.live.owner import Owner
from grid.live.store import restore
from grid.live.supervisor import PaperSupervisor
from tests.live.test_emergency_recovery import halt
from tests.live.test_listing_feed import spot
from tests.live.test_mr_c02 import PROFILE
from tests.live.test_mr_paper import bars
from tests.live.test_private_inspection import _watch_okx, posted
from tests.live.test_readiness import unified
from tests.live.test_seven_account_sync import _buy_replies
from tests.live.test_supervision import facts, launch, service, settings
from tests.native.test_runtime import NOW


@pytest.mark.parametrize("method", ["market", "book", "history"])
def test_halt_preempts_market_throttle_and_keeps_pending_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path, ("demo", "peer")))
        try:
            healthy = await launch(s)
            peer = s.accounts["peer"]
            source = s.sources["peer"]
            entered = asyncio.Event()
            pace = peer.pace

            async def throttle(kind: str, *, reserve_only: bool = False) -> None:
                if kind == method and not entered.is_set():
                    peer.throttle(60000)
                    entered.set()
                await pace(kind, reserve_only=reserve_only)

            monkeypatch.setattr(peer, "pace", throttle)
            await s.feed([unified("peer", "OTHER")])
            async with asyncio.timeout(3):
                active = asyncio.create_task(s.step())
                await entered.wait()
                halt(s)
                result = await active
            assert result["emergency"] and not result["working_orders"]
            assert healthy.calls["cancel"] == 18
            assert not peer._budget.locked() and not peer.calls[method]
            assert not source.failed and source.pending
            if method == "history":
                assert "OTHER/USDT" in peer.books
                assert not source.books and peer.calls["book"] == 1
            peer._next = 0  # Advance the invented venue's request budget.
            status = await s.step()
            assert not source.pending and not source.failed
            assert peer.calls["book"] == peer.calls["history"] == peer.calls["market"] == 1
            assert status["emergency"] and not status["working_orders"]
        finally:
            await s.close()

    asyncio.run(run())


def test_cancelled_step_drains_admitted_book_and_releases_history_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path))
        account, source = s.accounts["demo"], s.sources["demo"]
        pace, call = account.pace, s.owner.call
        waiting, committed, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def throttle(kind: str, *, reserve_only: bool = False) -> None:
            if kind == "history" and not waiting.is_set():
                account.throttle(60000)
                waiting.set()
            await pace(kind, reserve_only=reserve_only)

        async def delayed_receipt(request: dict[str, Any]) -> Any:
            result = await call(request)
            if request["type"] == "books":
                committed.set()
                await release.wait()
            return result

        monkeypatch.setattr(account, "pace", throttle)
        monkeypatch.setattr(s.owner, "call", delayed_receipt)
        await s.feed([unified("demo")])
        active = asyncio.create_task(s.step())
        try:
            async with asyncio.timeout(3):
                await waiting.wait()
                active.cancel()
                await committed.wait()
                active.cancel()
                await asyncio.sleep(0)
                assert not active.done() and not account._budget.locked()
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await active
            assert "COIN/USDT" in account.books
            assert list(source.pending) == [("history", "COIN/USDT")]
            account._next = 0
            await s.step()
            assert not source.pending and not source.failed
            assert account.calls["book"] == account.calls["history"] == 1
        finally:
            release.set()
            active.cancel()
            await asyncio.gather(active, return_exceptions=True)
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("action", ["emergency_halt", "cancel_buys"])
def test_step_dispatches_queued_cancels_before_throttled_market(
    tmp_path: Path, action: str
) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path, ("demo", "peer")))
        try:
            healthy = await launch(s)
            peer = s.accounts["peer"]
            source = s.sources["peer"]
            await s.feed([unified("peer", "OTHER")])
            peer.throttle(60000)
            s.gateway.timeout_seconds = 0.5
            if action == "emergency_halt":
                halt(s)
            else:
                await s.control(action, "test", "withdraw", confirmed=True)
            async with asyncio.timeout(3):
                result = await s.step()
            assert result["withdraw_buys"] and not result["working_orders"]
            assert result["recovery_hold"] and not result["running"]
            assert healthy.calls["cancel"] == 18
            assert source.pending and not source.failed and not peer.calls.get("market")
            peer._next = 0
            await s.step()
            assert not source.pending and not source.failed and peer.calls["market"] == 1
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.usefixtures("empty_conditional_inventory")
@pytest.mark.parametrize("cross", [False, True])
@pytest.mark.parametrize("backlog", [False, True])
def test_c02_keeps_current_paired_books_moving_during_account_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cross: bool, backlog: bool
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("okx", "gate"))
        profile = load_configuration(PROFILE)
        cfg.update(schema=profile["schema"], profile=profile["profile"])
        now = [NOW]
        s = PaperSupervisor(
            Owner(tmp_path / "state", cfg),
            tmp_path / "work",
            stream_proxies=(),
            clock=lambda: now[0],
        )
        minutes = s.minutes
        assert minutes is not None
        entered, release, book_written = (asyncio.Event() for _ in range(3))
        paired, peer = s.accounts["okx"], s.accounts["gate"]
        orders = CCXTSpotTransport("okx", paired.account, mock_responses=[])
        snapshot, call = peer.snapshot, s.owner.call
        store = s.owner._runtime.store
        append = store.append
        attempts = 0

        async def no_public_network(venue: str) -> None:
            await asyncio.Event().wait()

        async def stalled_wallet() -> dict[str, Any]:
            entered.set()
            await release.wait()
            return await snapshot()

        async def journal(request: dict[str, Any]) -> Any:
            result = await call(request)
            if request["type"] == "books" and request.get("response") == "cursor":
                book_written.set()
            return result

        def stage_order(record: dict[str, Any]) -> None:
            nonlocal attempts
            append(record)
            if record["input"]["type"] == "attempt_batch":
                for key in record["input"]["ids"]:
                    cmd = record["command_changes"][key]
                    assert cmd["venue"] == "okx" and cmd["side"] == "buy"
                    attempts += 1
                    orders.stage_mock_order(key, _buy_replies(cmd, str(attempts)))

        monkeypatch.setattr(minutes, "_venue", no_public_network)
        monkeypatch.setattr(store, "append", stage_order)
        try:
            await _watch_okx(s, orders, monkeypatch)
            await s.start()
            rows = []
            books = {}
            markets = {}
            for i, venue in enumerate(s.accounts):
                products = {"BTC/USDT": spot("BTC/USDT")}
                if venue == "okx":
                    products["OLD/USDT"] = spot("OLD/USDT")
                minutes.catalogues[venue] = listings.shape_catalogue(
                    venue, s.accounts[venue].account, set(), products, 4, NOW
                )
                for symbol in products:
                    asset = symbol.split("/")[0]
                    market, _, book = facts(cfg, i, asset)
                    market["market"]["raw_id"] = products[symbol]["id"]
                    await call(market)
                    markets[book["market"]] = market["market"]
                    rows.append([venue, symbol, asset, "USDT", NOW])
                    books[book["market"]] = dict(book, asks=[["100.01", "100"]])
            await call(dict(type="mr_listings", as_of_ms=NOW, rows=rows))
            fresh, stale, unrelated = "okx:BTC/USDT", "okx:OLD/USDT", "gate:BTC/USDT"
            history = bars(fresh)
            for i, candle in enumerate(history["rows"]):
                candle[1:] = [str((100, 90, 110, 100)[i // 15])] * 4
            await call(history)
            s.status = await call(dict(type="status"))
            await s.control("resume", "test", "paper", confirmed=True)
            minutes.books[fresh] = books[fresh]
            opened = (await s.step())["confirmed_open_orders"]
            assert opened == attempts == len(paired.orders) > 0
            now[0] += 100
            quote = dict(books[fresh], observed_ms=now[0])
            top = max(paired.orders.values(), key=lambda order: number(order["price"]))
            if cross:
                quote.update(
                    bid="93.99", ask="94", bids=[["93.99", "1"]], asks=[["94", top["amount"]]]
                )
            monkeypatch.setattr(peer, "snapshot", stalled_wallet)
            monkeypatch.setattr(s.owner, "call", journal)
            peer.dirty.set()
            active = asyncio.create_task(s.step())
            try:
                async with asyncio.timeout(3):
                    await entered.wait()
                    if backlog:
                        minutes.ends[unrelated] = NOW - HOUR
                        await minutes._page(bars(unrelated))
                        await minutes._emit(
                            dict(type="market", market=dict(markets[stale], observed_ms=now[0]))
                        )
                    minutes.books.update(
                        {
                            stale: dict(
                                books[stale],
                                observed_ms=now[0] if backlog else NOW - cfg["book_age_ms"],
                            ),
                            fresh: quote,
                            unrelated: dict(books[unrelated], observed_ms=now[0]),
                        }
                    )
                    await book_written.wait()
                    assert not active.done()
                    assert list(minutes.books) == ([stale, unrelated] if backlog else [unrelated])
                    assert minutes.events.qsize() == (2 if backlog else 0)
                    observed = {
                        r["market"]: r["book_ms"]
                        for r in (await call(dict(type="status")))["markets"]
                    }
                    assert observed == {fresh: now[0], stale: None, unrelated: None}
                    assert paired.books["BTC/USDT"]["at"] == now[0]
                    assert len(paired.trades) == int(cross) and not posted(tmp_path / "state")
                    release.set()
                    result = await active
                assert result["running"] is not cross and result["recovery_hold"] is cross
                assert set(result["reconciled_venues"]) == ({"gate"} if cross else {"okx", "gate"})
                assert result["working_orders"] == opened and not posted(tmp_path / "state")
                after = await s.step()
                assert not after["recovery_hold"]
                fills = posted(tmp_path / "state")
                assert len(fills) == int(cross) and attempts == opened
                if cross:
                    assert fills[0]["id"] == paired.trades[0]["id"]
                observed = {r["market"]: r["book_ms"] for r in after["markets"]}
                assert observed[unrelated] == now[0]
                assert observed[stale] == (now[0] if backlog else None)
            finally:
                release.set()
                await asyncio.gather(active, return_exceptions=True)
        finally:
            await s.close()

    asyncio.run(run())


def test_c02_checks_each_book_batch_after_waiting_for_the_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("gate", "okx"))
        profile = load_configuration(PROFILE)
        cfg.update(schema=profile["schema"], profile=profile["profile"])
        now = NOW
        s = PaperSupervisor(
            Owner(tmp_path / "state", cfg),
            tmp_path / "work",
            stream_proxies=(),
            clock=lambda: now,
        )
        minutes = s.minutes
        assert minutes is not None
        call = s.owner.call
        commits: list[list[str]] = []

        async def no_public_network(venue: str) -> None:
            await asyncio.Event().wait()

        monkeypatch.setattr(minutes, "_venue", no_public_network)
        try:
            await s.start()
            markets: dict[str, dict[str, Any]] = {}
            for i, asset in [(0, f"COIN{j}") for j in range(65)] + [
                (0, "EXPIRES"),
                (0, "RULES"),
                (1, "DISCONNECTED"),
                (0, "FRESH"),
            ]:
                event, _, book = facts(cfg, i, asset)
                symbol = book["market"]
                event["market"]["raw_id"] = asset + "USDT"
                await call(event)
                markets[symbol] = event["market"]
                minutes.books[symbol] = book
            for venue in s.accounts:
                rows = {key: row for key, row in markets.items() if row["venue"] == venue}
                minutes.catalogues[venue] = listings.Catalogue(venue, NOW, {}, rows, {}, {})

            first, *ready, stale, guarded, lost, fresh = markets
            minutes.books[first]["observed_ms"] = NOW - cfg["book_age_ms"] - 1
            minutes.books[stale]["observed_ms"] = NOW - cfg["book_age_ms"] + 1

            async def slow_receipt(request: dict[str, Any]) -> Any:
                nonlocal now
                result = await call(request)
                if request["type"] == "books":
                    commits.append([event["market"] for event in request["events"]])
                    if len(commits) == 1:
                        now += 2
                        s.accounts["okx"].disconnect()
                        await minutes._emit(
                            dict(type="market", market=dict(markets[guarded], observed_ms=now))
                        )
                return result

            monkeypatch.setattr(s.owner, "call", slow_receipt)
            await s._drain_minute_books()
            assert commits == [ready, [fresh]]
            status = await call(dict(type="status"))
            observed = {row["market"]: row["book_ms"] for row in status["markets"]}
            assert {key: observed[key] for key in (stale, guarded, lost, fresh)} == {
                stale: None,
                guarded: None,
                lost: None,
                fresh: NOW,
            }
            assert minutes.book_dependency_pending(guarded)
        finally:
            await s.close()

    asyncio.run(run())


def test_c02_ready_books_do_not_wait_for_unrelated_candle_backlog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("gate", "okx"))
        profile = load_configuration(PROFILE)
        cfg.update(schema=profile["schema"], profile=profile["profile"])
        now = NOW + 100
        s = PaperSupervisor(
            Owner(tmp_path / "state", cfg),
            tmp_path / "work",
            stream_proxies=(),
            clock=lambda: now,
        )
        minutes = s.minutes
        assert minutes is not None
        call = s.owner.call
        history_waiting, release_history = asyncio.Event(), asyncio.Event()

        async def no_public_network(venue: str) -> None:
            await asyncio.Event().wait()

        async def delayed_history(request: dict[str, Any]) -> Any:
            if request["type"] == "mr_minute_batch":
                history_waiting.set()
                await release_history.wait()
            return await call(request)

        async def stamps() -> dict[str, int | None]:
            status = await call({"type": "status"})
            return {row["market"]: row["book_ms"] for row in status["markets"]}

        monkeypatch.setattr(minutes, "_venue", no_public_network)
        try:
            await s.start()
            markets: dict[str, dict[str, Any]] = {}
            for i, asset in ((0, "READY"), (0, "GUARDED"), (1, "HISTORY")):
                event, _, book = facts(cfg, i, asset)
                row = event["market"]
                row["raw_id"] = asset + "USDT"
                await call(event)
                markets[row["id"]] = row
                if asset != "HISTORY":
                    minutes.books[row["id"]] = dict(book, observed_ms=now)
            for venue in s.accounts:
                rows = {key: row for key, row in markets.items() if row["venue"] == venue}
                minutes.catalogues[venue] = listings.Catalogue(venue, NOW, {}, rows, {}, {})

            ready, guarded, history = markets
            minutes.ends[history] = NOW - HOUR
            await minutes._page(bars(history))
            await minutes._emit(dict(type="market", market=dict(markets[guarded], observed_ms=now)))
            monkeypatch.setattr(s.owner, "call", delayed_history)
            active = asyncio.create_task(s._drain_streams())
            try:
                async with asyncio.timeout(3):
                    await history_waiting.wait()
                    assert await stamps() == {ready: now, guarded: None, history: None}
                    assert minutes.book_dependency_pending(guarded)
                    assert list(minutes.books) == [guarded]
            finally:
                release_history.set()
                await active
            assert await stamps() == {ready: now, guarded: now, history: None}
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(("crossing", "backlog"), [(False, 0), (True, 0), (True, 64)])
def test_c02_dispatch_admits_ready_book_before_reading_the_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, crossing: bool, backlog: int
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("gate",))
        profile = load_configuration(PROFILE)
        cfg.update(schema=profile["schema"], profile=profile["profile"])
        now = NOW
        s = PaperSupervisor(
            Owner(tmp_path / "state", cfg),
            tmp_path / "work",
            stream_proxies=(),
            clock=lambda: now,
        )
        minutes = s.minutes
        assert minutes is not None

        async def no_public_network(venue: str) -> None:
            await asyncio.Event().wait()

        monkeypatch.setattr(minutes, "_venue", no_public_network)
        try:
            await s.start()
            event, _, book = facts(cfg)
            row = event["market"]
            key = book["market"]
            await s.owner.call(event)
            await s.owner.call(facts(cfg, asset="IDLE")[0])
            roster = {key: row}
            pending = {}
            for i in range(backlog):
                other, _, other_book = facts(cfg, asset=f"TAIL{i:02}")
                other_key = other_book["market"]
                await s.owner.call(other)
                roster[other_key] = other["market"]
                pending[other_key] = other_book
            await s.owner.call(bars(key))
            await s.owner.call(
                dict(
                    type="mr_listings",
                    as_of_ms=NOW,
                    rows=[["gate", "COIN/USDT", "COIN", "USDT", NOW]],
                )
            )
            minutes.catalogues["gate"] = listings.Catalogue("gate", NOW, {}, roster, {}, {})
            minutes.books[key] = book
            await s._drain_minute_books()
            s.status = await s.owner.call({"type": "status"})
            await s.control("resume", "test", "fund C02", confirmed=True)

            a = s.accounts["gate"]
            s._placement_limits = {"gate": 1}
            place, snapshot = a.place, a.snapshot
            read_stamps: list[tuple[int, int]] = []
            remaining_buys: set[str] = set()

            async def place_then_quote(command: dict[str, Any]) -> dict[str, Any]:
                nonlocal now
                result = await place(command)
                remaining_buys.update(c["id"] for c in await s.owner.call({"type": "commands"}))
                now += 1
                ask = command["price"] if crossing else "110"
                bid = money(number(ask) - number("0.01")) if crossing else book["bid"]
                minutes.books.update({k: dict(b, observed_ms=now) for k, b in pending.items()})
                minutes.books[key] = dict(
                    book, bid=bid, ask=ask, bids=[[bid, "10"]], asks=[[ask, "10"]], observed_ms=now
                )
                return result

            async def read(**arguments: Any) -> dict[str, Any]:
                if a.orders:
                    status = await s.owner.call({"type": "status"})
                    read_stamps.append((status["markets"][0]["book_ms"], len(a.trades)))
                return await snapshot(**arguments)

            monkeypatch.setattr(a, "place", place_then_quote)
            monkeypatch.setattr(a, "snapshot", read)
            s._monitor_only = True
            status = await s.step()
            assert read_stamps == [(now, int(crossing))]
            full = await s.owner.call({"type": "status"})
            assert status["sequence"] == full["sequence"]
            assert status["markets"][0] == full["markets"][0]
            assert status["markets"][1]["market"] == "gate:IDLE/USDT"
            assert "realized" not in status["markets"][1]
            assert "realized" in full["markets"][1]
            assert status["markets"][0]["book_ms"] == now
            assert status["running"] and not status["recovery_hold"]
            assert a.calls["place"] == 1 and remaining_buys
            assert posted(tmp_path / "state") == a.trades
            assert set(status["commands"]) == remaining_buys
            if crossing:
                status = await s.owner.call({"type": "tick", "now_ms": now})
                sells = [c for c in status["commands"].values() if c["side"] == "sell"]
                assert len(sells) == 1 and sells[0]["amount"] == a.trades[0]["amount"]
                await s.backup()
                assert s.backup_path is not None
                recovered = tmp_path / "restored"
                assert restore(s.backup_path, recovered)["backup_verified"]
                assert posted(recovered) == a.trades
        finally:
            await s.close()

    asyncio.run(run())
