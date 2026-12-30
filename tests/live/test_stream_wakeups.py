"""Socket-denied public recovery, bounded delivery and supervisor wakeups."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from grid.exchange.market_stream import PublicMarketStream
from grid.exchange.models import Failure, ReadError
from grid.exchange.spot import CCXTSpotTransport
from grid.live.listings import shape_catalogue
from grid.live.minute_feed import MinuteFeed
from grid.live.owner import Owner
from grid.live.selection import P12_HOURS
from grid.live.stream import Subscriptions
from grid.live.supervisor import PaperSupervisor
from tests.live.test_emergency_recovery import halt
from tests.live.test_listing_feed import spot
from tests.live.test_live_connections import source
from tests.live.test_mr_inputs import supervised
from tests.live.test_private_inspection import posted
from tests.live.test_private_recovery import _native_pages
from tests.live.test_readiness import unified
from tests.live.test_supervision import facts, service, settings
from tests.native.test_runtime import NOW

HOUR = 3_600_000
SYMBOL = "COIN/USDT"


def quote(stamp: int = NOW) -> dict[str, Any]:
    return dict(symbol=SYMBOL, timestamp=stamp, bids=[["100", "1"]], asks=[["101", "2"]])


@pytest.mark.parametrize(
    "mode",
    ["fast", "future", "policy", "rate", "gap", "cancel", "cleanup", "http", "both", "failures"],
)
def test_watch_during_snapshot_recovery(mode: str) -> None:
    async def exercise() -> None:
        s = source()
        started, forever = asyncio.Event(), asyncio.Event()
        opened, closed = [], []
        s._nonces[SYMBOL] = 100

        async def ws(sym: str) -> dict[str, Any]:
            await started.wait()
            if mode in ("cancel", "http"):
                await forever.wait()
            if mode in ("policy", "failures"):
                raise ReadError(Failure.POLICY)
            if mode == "rate":
                raise ReadError(Failure.RATE_LIMIT)
            if mode == "gap":
                return dict(quote(), previousNonce=98, nonce=101)
            return quote(NOW + int(mode == "future"))

        async def rest(sym: str, limit: int) -> dict[str, Any]:
            try:
                opened.append(sym)
                started.set()
                if mode == "failures":
                    await asyncio.sleep(0)
                    raise ConnectionError
                if mode == "both":
                    await asyncio.sleep(0)
                    raise ReadError(Failure.RATE_LIMIT)
                if mode in ("gap", "future", "http"):
                    await asyncio.sleep(0.005)
                    return quote(NOW - 1)
                await forever.wait()
                raise AssertionError("unreleased HTTP")
            finally:
                closed.append(sym)
                if mode == "cleanup":
                    raise ReadError(Failure.POLICY)

        s._client.watch_order_book = ws
        s._client.fetch_order_book = rest
        try:
            async with asyncio.timeout(2):
                call = asyncio.create_task(s.book(SYMBOL, continuous=True))
                await started.wait()
                if mode == "cancel":
                    call.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await call
                elif mode in ("rate", "policy", "cleanup", "both", "failures"):
                    with pytest.raises(ReadError) as err:
                        await call
                    assert err.value.failure == (
                        Failure.RATE_LIMIT if mode in ("rate", "both") else Failure.POLICY
                    )
                else:
                    row = await call
                    assert row["timestamp"] == (NOW if mode == "fast" else NOW - 1)
                if mode == "fast":
                    assert s.calls["ws_book_during_http"] == 1
                    assert not s._pending_books
        finally:
            await s.close()
        assert opened == closed == [SYMBOL] and not s._pending_books

    asyncio.run(exercise())


def test_minute_feed_releases_ready_symbol_without_waiting_for_slow_peer() -> None:
    async def exercise() -> None:
        cfg = supervised()
        cfg["venues"][0].update(id="gate", account="invented")
        feed = MinuteFeed(cfg, lambda: NOW, ())
        names = (SYMBOL, "SLOW/USDT")
        cat = shape_catalogue("gate", "invented", set(), {sym: spot(sym) for sym in names}, 4, NOW)
        feed.catalogues["gate"] = cat
        feed.watched = set(cat.markets)
        blocked, lost = asyncio.Event(), asyncio.Event()
        events: asyncio.Queue[int] = asyncio.Queue()

        class Stream:
            async def book(self, sym: str, *, continuous: bool) -> dict[str, Any]:
                assert continuous
                if sym != SYMBOL:
                    blocked.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        lost.set()
                return quote(await events.get())

        task = asyncio.create_task(feed._books(cat, cast(PublicMarketStream, Stream())))
        try:
            async with asyncio.timeout(2):
                await blocked.wait()
                for at in (NOW - 1, NOW - 1, NOW):
                    events.put_nowait(at)
                for at in (NOW - 1, NOW):
                    await feed.wake.wait()
                    feed.wake.clear()
                    await asyncio.sleep(0)
                    assert feed.take_books()["gate:" + SYMBOL]["observed_ms"] == at
                    assert not lost.is_set()
                feed.watch({"markets": []})
                await lost.wait()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert not feed.books

    asyncio.run(exercise())


def test_public_history_yields_to_other_venue_quotes_and_emergency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def exercise() -> None:
        now = NOW
        cfg = settings(tmp_path, ("okx", "gate"))
        s = await service(tmp_path, cfg, clock=lambda: now)
        wanted = [f"BACK{i}/USDT" for i in range(12)]
        admitted: list[str] = []
        batches: list[list[str]] = []

        class Pending:
            def __init__(self, venue: str, symbols: list[str]) -> None:
                self.source = SimpleNamespace(venue=venue)
                self.books: dict[str, dict[str, Any]] = {}
                self.bars = {sym: [[NOW - HOUR, "100", "100", "100", "100"]] for sym in symbols}
                self.failed: set[tuple[str, str]] = set()

            def take_books(self) -> dict[str, dict[str, Any]]:
                books, self.books = self.books, {}
                return books

            def accept_bars(self, symbol: str, cursor: int) -> None:
                assert 0 <= cursor <= now
                admitted.append(self.source.venue + ":" + symbol)
                del self.bars[symbol]

            async def close(self) -> None:
                pass

        try:
            seeds = facts(cfg, 0, "AAA") + facts(cfg, 1, "BBB")
            await s.feed(seeds)
            for symbol in wanted:
                await s.feed([facts(cfg, 0, symbol.partition("/")[0])[0]])
            await s.control("resume", "operator", "fixture", confirmed=True)
            assert (await s.step())["working_orders"] == 36

            now += 1
            gate = Pending("gate", ["BBB/USDT"])
            gate.books["BBB/USDT"] = dict(
                seeds[-1], observed_ms=now, ask="101", asks=[["101", "100"]]
            )
            okx = Pending("okx", wanted)
            okx.books["AAA/USDT"] = dict(seeds[2], observed_ms=now)
            okx.books[wanted[-1]] = dict(
                seeds[2], market="okx:" + wanted[-1], observed_ms=now - cfg["book_age_ms"] - 1
            )
            s.streams.update(okx=cast(Subscriptions, okx), gate=cast(Subscriptions, gate))
            started, release = asyncio.Event(), asyncio.Event()
            owner_call = s.owner.call

            async def delay_first_history(request: dict[str, Any]) -> Any:
                if request["type"] == "books":
                    batches.append([event["market"] for event in request["events"]])
                if request["type"] == "ohlcv" and not started.is_set():
                    started.set()
                    await release.wait()
                return await owner_call(request)

            with monkeypatch.context() as patch:
                patch.setattr(s.owner, "call", delay_first_history)
                tick = asyncio.create_task(s.step())
                try:
                    async with asyncio.timeout(4):
                        await started.wait()
                        status = await owner_call({"type": "status"})
                        books = {m["market"]: m["book_ms"] for m in status["markets"]}
                        assert books["okx:AAA/USDT"] == books["gate:BBB/USDT"] == now
                        assert books["okx:" + wanted[-1]] is None and not admitted
                        assert batches == [["okx:AAA/USDT", "gate:BBB/USDT"]]
                        halt(s)
                finally:
                    release.set()
                    await asyncio.gather(tick, return_exceptions=True)
                stopped = tick.result()
            assert stopped["emergency"] and not stopped["working_orders"]
            assert admitted == ["okx:BACK0/USDT"]
            assert sum(account.calls["cancel"] for account in s.accounts.values()) == 36

            s._wake.clear()
            await s.step()
            assert not gate.bars and okx.bars and s._wake.is_set()
            await s.step()
            assert not okx.bars
            assert len(admitted) == len(set(admitted)) == len(wanted) + 1
            assert sum(account.calls["place"] for account in s.accounts.values()) == 36

            await s.control("resume", "operator", "fixture resumed", confirmed=True)
            now += 1
            okx.failed.add(("AAA/USDT", "book"))
            gate.books["BBB/USDT"] = dict(seeds[-1], observed_ms=now)
            held = await s.step()
            healthy = next(m for m in held["markets"] if m["market"] == "gate:BBB/USDT")
            assert healthy["book_ms"] == now and not held["running"]
            assert sum(account.calls["place"] for account in s.accounts.values()) == 36
        finally:
            await s.close()

    asyncio.run(exercise())


@pytest.mark.usefixtures("empty_conditional_inventory")
@pytest.mark.parametrize("crossing", [False, True])
def test_public_book_commits_during_paired_account_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, crossing: bool
) -> None:
    async def exercise() -> None:
        now = NOW
        cfg = settings(tmp_path, ("okx", "gate"))
        supervisor = await service(tmp_path, cfg, clock=lambda: now)
        account = supervisor.accounts["okx"]
        roster = {SYMBOL: "COIN-USDT"}
        orders = CCXTSpotTransport("okx", account.account, mock_responses=[])
        reader = CCXTSpotTransport("okx", account.account, mock_responses=[])
        entered, release, committed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        books: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        armed = False
        balances = reader.balances
        owner_call = supervisor.owner.call

        async def wallet(*, markets: dict[str, str] | None = None) -> dict[str, Any]:
            if armed and not entered.is_set():
                entered.set()
                await release.wait()
            assert reader._replies is not None and not reader._replies
            pages = await _native_pages(account, markets or roster)
            reader._replies.extend(pages if markets else pages[:1])
            return await balances(markets=markets)

        async def watch_book(symbol: str, *, continuous: bool) -> dict[str, Any]:
            assert symbol == SYMBOL and continuous
            return await books.get()

        async def record(request: dict[str, Any], **kwargs: Any) -> Any:
            result = await owner_call(request, **kwargs)
            if request["type"] == "books":
                committed.set()
            return result

        try:
            seed = facts(cfg)
            seed[0]["market"]["raw_id"] = roster[SYMBOL]
            await supervisor.feed(seed + facts(cfg, 1, "PEER"))
            await supervisor.control("resume", "operator", "fixture", confirmed=True)
            assert (await supervisor.step())["confirmed_open_orders"] == 36
            monkeypatch.setattr(reader, "balances", wallet)
            sync = await supervisor.watch_paper_account(orders, reader, roster)
            paired = await supervisor.step()
            assert not paired["recovery_hold"]
            await supervisor.control("resume", "operator", "paired fixture", confirmed=True)
            assert supervisor.status["running"]
            public = source("okx")
            public.clock = lambda: now
            monkeypatch.setattr(public, "book", watch_book)
            stream = Subscriptions(public, {SYMBOL: NOW}, wake=supervisor._wake)
            supervisor.streams["okx"] = stream
            books.put_nowait(quote())
            async with asyncio.timeout(4):
                while not stream.books:
                    await asyncio.sleep(0)
            assert (await supervisor.step())["running"]
            monkeypatch.setattr(supervisor.owner, "call", record)
            armed = True
            sync.stream.inject("balance", {"total": {"USDT": "0"}})
            step = asyncio.create_task(supervisor.step())
            try:
                async with asyncio.timeout(4):
                    await entered.wait()
                    now += 1
                    books.put_nowait(
                        dict(
                            symbol=SYMBOL,
                            timestamp=now,
                            bids=[["99.99", "1"]],
                            asks=[["100" if crossing else "100.01", "1"]],
                        )
                    )
                    await committed.wait()
                    assert not step.done()
                    assert len(account.trades) == int(crossing)
                    assert not posted(tmp_path / "state")
            finally:
                release.set()
                await asyncio.gather(step, return_exceptions=True)
            result = step.result()
            row = next(m for m in result["markets"] if m["market"] == "okx:" + SYMBOL)
            assert row["book_ms"] == now
            assert not posted(tmp_path / "state")
            assert account.calls["place"] == 18
            if crossing:
                assert result["recovery_hold"] and result["reconciled_venues"] == ["gate"]
                assert not account.calls["cancel"]
            else:
                assert not result["recovery_hold"] and result["confirmed_open_orders"] == 36
        finally:
            await supervisor.close()

    asyncio.run(exercise())


@pytest.mark.skipif(sys.platform != "linux", reason="Linux atomic-publication notifications")
def test_new_control_wakes_idle_supervisor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def exercise() -> None:
        service = PaperSupervisor(
            Owner(tmp_path / "state", settings(tmp_path)), tmp_path / "work", clock=lambda: NOW
        )
        ready, step = asyncio.Event(), service.step

        async def first() -> dict[str, Any]:
            result = await step()
            ready.set()
            return result

        monkeypatch.setattr(service, "step", first)
        run = asyncio.create_task(service.run(60000, cycles=2))
        try:
            async with asyncio.timeout(5):
                await ready.wait()
                await asyncio.sleep(0.03)
                assert not run.done()
                halt(service)
                result = await run
                assert result["cycles"] == 2
                assert service.status["emergency"] and service.last_input == 1
        finally:
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)
            await service.close()

    asyncio.run(exercise())


def test_market_update_during_step_and_stop_both_wake_without_heartbeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def exercise() -> None:
        service = PaperSupervisor(
            Owner(tmp_path / "state", settings(tmp_path)), tmp_path / "work", clock=lambda: NOW
        )
        step = service.step
        steps = 0
        ready = asyncio.Event()

        async def tick() -> dict[str, Any]:
            nonlocal steps
            result = await step()
            steps += 1
            if steps == 1:
                service._wake.set()
            else:
                ready.set()
            return result

        monkeypatch.setattr(service, "step", tick)
        run = asyncio.create_task(service.run(60000))
        try:
            async with asyncio.timeout(5):
                await ready.wait()
                await asyncio.sleep(0)
                service.stop.set()
                assert (await run)["cycles"] == 2
        finally:
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)
            await service.close()

    asyncio.run(exercise())


def test_p12_restart_reuses_committed_identity_and_fills_older_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def exercise() -> None:
        cfg = settings(tmp_path, ("okx",))
        now = 800 * HOUR
        market = "okx:" + SYMBOL
        state, work = tmp_path / "state", tmp_path / "work"
        s = PaperSupervisor(Owner(state, cfg), work, clock=lambda: now)
        calls = []

        def page(start: int) -> list[list[Any]]:
            return [
                [t, "100", "101", "99", str(100 + t // HOUR % 2)]
                for t in range(start, min(now, start + 100 * HOUR), HOUR)
            ]

        try:
            await s.start()
            cat = unified("okx", at=now)["catalogue"]
            cat["markets"][0]["baseId"] = "RAWCOIN"
            await s.catalogue(cat)
            await s.history([], [dict(market=market, observed_ms=now, rows=page(now - 100 * HOUR))])
            saved = await s.owner.call({"type": "status"})
            assert saved["markets"][0]["history_hours"] == 100
        finally:
            await s.close()

        async def bars(self: PublicMarketStream, sym: str, since: int) -> list[list[Any]]:
            assert self.markets[sym].base_id == "RAWCOIN"
            calls.append(since)
            return page(since)

        async def book(self: PublicMarketStream, sym: str, *, continuous: bool) -> dict[str, Any]:
            return quote(now)

        monkeypatch.setattr(PublicMarketStream, "bars", bars)
        monkeypatch.setattr(PublicMarketStream, "book", book)
        # Without explicit public opt-in even saved identities cannot start I/O.
        disabled = PaperSupervisor(Owner(state, cfg), work, clock=lambda: now)
        try:
            await disabled.start()
            assert not disabled.streams
        finally:
            await disabled.close()

        recovered = PaperSupervisor(Owner(state, cfg), work, clock=lambda: now, stream_proxies=())
        try:
            await recovered.start()
            assert set(recovered.streams) == {"okx"}
            async with asyncio.timeout(5):
                while True:
                    await recovered._wake.wait()
                    recovered._wake.clear()
                    status = await recovered.step()
                    row = status["markets"][0]
                    if row["history_hours"] == P12_HOURS:
                        break
            assert calls == [h * HOUR for h in range(80, 700, 100)]
            assert row["rules_ms"] == now
            assert row["history_since_ms"] == row["last_bar"] == now
            assert not status["running"] and not status["working_orders"]
        finally:
            await recovered.close()

    asyncio.run(exercise())
