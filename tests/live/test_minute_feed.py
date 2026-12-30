"""Automatic minute observations through the paper supervisor. No sockets."""

import asyncio
import struct
from collections import Counter
from decimal import Decimal
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import pytest

from grid.exchange.market_stream import PublicMarketStream
from grid.exchange.models import Failure, ReadError
from grid.live import listings, minute_feed
from grid.live.mr import HOUR, MINUTE
from grid.live.owner import Owner
from grid.live.supervisor import PaperSupervisor
from tests.live.test_listing_feed import spot
from tests.live.test_mr_inputs import supervised
from tests.native.test_runtime import NOW

type Row = dict[str, Any]
COIN = "COIN/USDT"
KEY = "gate:" + COIN


@pytest.mark.parametrize(
    ("days", "wicks", "minutes"),
    [(7, 7, 43200), (30, 30, 43215), (90, 30, 129615), (90, 180, 259200)],
)
def test_warm_window_includes_first_return_and_full_wicks(
    days: int, wicks: int, minutes: int
) -> None:
    cfg = supervised()
    cfg["profile"]["configuration"]["mr_v1"].update(sigma_days=days, wick_days=wicks)
    assert minute_feed.MinuteFeed(cfg, lambda: NOW, ()).window == minutes * MINUTE


def test_archive_recovery_to_paper_and_cursor_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = supervised()
    cfg["venues"][0].update(id="gate", account="paper-gate")
    now = [NOW]
    calls: list[int] = []
    closed: list[bool] = []

    async def catalogue(venue: str, account: str, **kwargs: Any) -> listings.Catalogue:
        return listings.shape_catalogue(
            venue, account, set(), {sym: spot(sym) for sym in (COIN, "COIN/BTC")}, 4, now[0]
        )

    class Stream:
        def __init__(self, venue: str, observations: Row, **kwargs: Any) -> None:
            assert venue == "gate" and list(observations) == [COIN]
            self.calls: Counter[str] = Counter()

        async def minutes(self, sym: str, since: int, *, backfill: bool) -> list[list[Any]]:
            assert sym == COIN
            calls.append(since)
            if len(calls) == 1:
                raise ReadError(Failure.UNAVAILABLE)
            return [[t, *(["101"] * 4)] for t in range(since, now[0], MINUTE)]

        async def book(self, symbol: str, *, continuous: bool = False) -> Row:
            return dict(
                symbol=symbol, timestamp=now[0], bids=[["100", "100"]], asks=[["100.01", "100"]]
            )

        async def close(self) -> None:
            closed.append(True)

    monkeypatch.setattr(listings, "read_catalogue", catalogue)
    monkeypatch.setattr(minute_feed, "PublicMarketStream", Stream)
    (tmp_path / "gate_USDT_COIN.bin").write_bytes(
        b"".join(
            struct.pack("<qffff", i * MINUTE, *([100 + (i // 15) % 2] * 4))
            for i in range(NOW // MINUTE - 1)
        )
    )

    async def exercise(restarted: bool) -> None:
        s = PaperSupervisor(
            Owner(tmp_path / "state", cfg),
            tmp_path / "work",
            stream_proxies=(),
            minute_root=tmp_path,
            clock=lambda: now[0],
            paper_products={KEY: ["COIN-USDT", "COIN"]},
        )
        try:
            await s.start()
            assert s.minutes is not None
            if not restarted:
                with pytest.raises(ValueError, match="listing snapshot"):
                    await s.control("resume", "test", "paper", confirmed=True)
            async with asyncio.timeout(12):
                while True:
                    result = await s.step()
                    assert not s.minutes.counters["refresh_error"]
                    if (
                        result["listing_hour"] == NOW
                        and result["markets"][0]["minute_end"] == now[0]
                    ):
                        break
                    await asyncio.sleep(0.025)
                assert result["markets"][0]["minute_observed_ms"] == now[0]
                if not restarted:
                    await s.control("resume", "test", "paper", confirmed=True)
                    while not (result := await s.step())["confirmed_open_orders"]:
                        await asyncio.sleep(0.025)
                assert result["markets"][0]["mr_cycle"]["paths"] == 1
                assert result["working_orders"] == result["confirmed_open_orders"] > 0
        finally:
            await s.close()
        assert not s.minutes.tasks

    asyncio.run(exercise(False))
    assert calls == [NOW - MINUTE] * 2
    now[0] += MINUTE
    asyncio.run(exercise(True))
    assert calls == [NOW - MINUTE, NOW - MINUTE, NOW]
    assert closed == [True, True]
    journal = (tmp_path / "state" / "transactions.bin").read_bytes()
    assert journal.count((tmp_path / "gate_USDT_COIN.bin").read_bytes()) == 1
    for at in (NOW - MINUTE, NOW):
        assert journal.count(struct.pack("<qffff", at, 101, 101, 101, 101)) == 1
    assert not list(tmp_path.rglob("*.partial"))


def test_all_seven_catalogues_required_and_hour_boundary_is_causal() -> None:
    from grid.live.config import load_configuration
    from grid.live.mr import listing_counts

    async def exercise() -> None:
        cfg = load_configuration(Path("research/python_mr_paper.example.json"))
        feed = minute_feed.MinuteFeed(cfg, lambda: NOW + MINUTE, ())
        # Only the closed candle on the left of the review boundary counts.
        # A pair need not be approved for trading to supply listing evidence.
        no_more_requests: Any = object()
        for venue, account in feed.accounts.items():
            product = spot(COIN)
            if venue == "bitfinex":
                product["precision"]["amount"] = 8
            cat = listings.shape_catalogue(venue, account, set(), {COIN: product}, 4, NOW)
            key = venue + ":" + COIN
            feed.ends[key] = NOW - MINUTE
            await feed._page(
                dict(
                    type="mr_minutes",
                    market=key,
                    observed_ms=NOW + MINUTE,
                    rows=[[t, "10", "10", "10", "10"] for t in (NOW - MINUTE, NOW)],
                )
            )
            assert feed.events.get_nowait()["type"] == "mr_minutes"
            await feed._listing_frame(cat, no_more_requests)
            if len(feed.frames) < 7:
                assert feed.events.empty()
        frame = feed.events.get_nowait()
        assert listing_counts(frame, feed.accounts)["COIN"] == 7
        assert all(row[-1] == NOW for row in frame["rows"])
        assert feed.events.empty() and feed.published == NOW

    asyncio.run(exercise())


def test_all_quote_frame_waits_for_close_and_reuses_exact_listing_receipts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def exercise() -> None:
        from grid.live.mr import listing_counts

        cfg = supervised()
        mock = cfg["venues"][0]
        cfg["venues"] = [dict(mock, id=v, account=f"paper-{v}") for v in ("gate", "okx")]
        cfg["profile"]["strategy_plan_options"]["all_quote_listings_v1"] = True
        now = NOW
        feed = minute_feed.MinuteFeed(cfg, lambda: now, ())
        cross = "COIN/BTC"
        calls: list[tuple[str, str, int]] = []
        entered, ready = asyncio.Event(), asyncio.Event()

        async def wait(delay: int) -> None:
            assert delay == 60
            entered.set()
            await ready.wait()

        monkeypatch.setattr(asyncio, "sleep", wait)

        class Stream:
            def __init__(self, venue: str) -> None:
                self.venue = venue

            async def latest_close(self, symbol: str, hour: int) -> int | None:
                assert symbol == cross
                calls.append((self.venue, symbol, hour))
                return None if self.venue == "okx" and not ready.is_set() else hour - 2 * MINUTE

        def catalogue(venue: str, **route: str) -> listings.Catalogue:
            return listings.shape_catalogue(
                venue,
                feed.accounts[venue],
                set(),
                {COIN: spot(COIN), cross: spot(cross, **route)},
                4,
                now,
                all_quote_listings=True,
            )

        for venue in feed.accounts:
            feed.observed[f"{venue}:{COIN}"] = NOW
        await feed._listing_frame(catalogue("gate"), cast(PublicMarketStream, Stream("gate")))
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(
                feed._listing_frame(catalogue("okx"), cast(PublicMarketStream, Stream("okx")))
            )
            await entered.wait()
            assert feed.events.empty() and (f"okx:{cross}", "listing") in feed.failed
            ready.set()
        event = feed.events.get_nowait()
        assert listing_counts(event, feed.accounts) == {"COIN": 4, "BTC": 2, "USDT": 2}
        assert calls == [("gate", cross, NOW), ("okx", cross, NOW), ("okx", cross, NOW)]

        now += HOUR
        await feed._listing_frame(catalogue("gate"), cast(PublicMarketStream, Stream("gate")))
        await feed._listing_frame(
            catalogue("okx", id="new-native-id"), cast(PublicMarketStream, Stream("okx"))
        )
        event = feed.events.get_nowait()
        assert listing_counts(event, feed.accounts) == {"COIN": 4, "BTC": 2, "USDT": 2}
        assert calls[-1] == ("okx", cross, now) and len(calls) == 4
        assert (f"okx:{cross}", "listing") not in feed.failed

    asyncio.run(exercise())


def test_all_quote_rollover_reuses_witnesses_from_an_incomplete_hour(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def exercise() -> None:
        cfg = supervised()
        cfg["venues"][0].update(id="gate", account="paper-gate")
        cfg["profile"]["strategy_plan_options"]["all_quote_listings_v1"] = True
        first = minute_feed.MONTH + NOW
        now = first
        feed = minute_feed.MinuteFeed(cfg, lambda: now, ())
        venue, account = next(iter(feed.accounts.items()))
        crosses = [f"ASSET{i:03}/BTC" for i in range(200)]
        changed, removed, expired, slow = crosses[:4]
        calls: list[tuple[int, str]] = []
        waiting, rollover = asyncio.Event(), asyncio.Event()

        async def wait(delay: int) -> None:
            assert delay == 60
            waiting.set()
            await rollover.wait()

        monkeypatch.setattr(asyncio, "sleep", wait)

        class Stream:
            async def latest_close(self, symbol: str, hour: int) -> int | None:
                assert symbol != COIN
                calls.append((hour, symbol))
                if symbol == slow and hour == first:
                    return None
                if symbol == expired and hour == first:
                    return first - minute_feed.MONTH + MINUTE
                return hour - MINUTE

        def catalogue() -> listings.Catalogue:
            products = {sym: spot(sym) for sym in (COIN, *crosses)}
            if now > first:
                products[changed]["id"] += "-NEW"
                del products[removed]
            return listings.shape_catalogue(
                venue, account, set(), products, 4, now, all_quote_listings=True
            )

        feed.observed[f"{venue}:{COIN}"] = first
        stream = cast(PublicMarketStream, Stream())
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(feed._listing_frame(catalogue(), stream))
            await waiting.wait()
            assert feed.events.empty() and feed.published is None
            now += HOUR
            rollover.set()
        assert feed.events.empty()
        assert calls == [(first, symbol) for symbol in crosses]

        await feed._listing_frame(catalogue(), stream)
        event = feed.events.get_nowait()
        assert event["as_of_ms"] == now
        assert len(event["rows"]) == len(crosses)
        assert calls[len(crosses) :] == [(now, symbol) for symbol in (changed, expired, slow)]
        assert removed not in feed.listing_closes[venue]
        assert (f"{venue}:{slow}", "listing") not in feed.failed

    asyncio.run(exercise())


def test_all_quote_frame_requires_a_minute_started_in_the_current_epoch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def exercise() -> None:
        cfg = supervised()
        cfg["venues"][0].update(id="gate", account="paper-gate")
        cfg["profile"]["strategy_plan_options"]["all_quote_listings_v1"] = True
        feed = minute_feed.MinuteFeed(cfg, lambda: NOW, ())
        venue, account = next(iter(feed.accounts.items()))
        cross = "COIN/BTC"
        epoch = NOW - 2 * MINUTE + 1
        calls: list[int] = []

        async def wait(delay: int) -> None:
            assert delay == 60
            assert feed.events.empty() and (f"{venue}:{cross}", "listing") in feed.failed

        monkeypatch.setattr(asyncio, "sleep", wait)

        class Stream:
            async def latest_close(self, symbol: str, hour: int) -> int:
                assert symbol == cross and hour == NOW
                # The first candle closes after the relisting timestamp but started before it.
                calls.append(NOW - MINUTE if not calls else NOW)
                return calls[-1]

        cat = listings.shape_catalogue(
            venue,
            account,
            set(),
            {COIN: spot(COIN), cross: spot(cross)},
            4,
            NOW,
            all_quote_listings=True,
        )
        cat.epoch_starts[cross] = epoch
        feed.observed[f"{venue}:{COIN}"] = NOW
        await feed._listing_frame(cat, cast(PublicMarketStream, Stream()))
        event = feed.events.get_nowait()
        assert [venue, cross, "COIN", "BTC", NOW] in event["rows"]
        assert calls == [NOW - MINUTE, NOW]

    asyncio.run(exercise())


@pytest.mark.parametrize("witness", ["minute", "empty_hour", "pre_epoch"])
def test_kucoin_listing_tail_miss_needs_a_closed_minute_in_the_current_epoch(
    witness: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def exercise() -> None:
        cfg = supervised()
        cfg["venues"][0].update(id="kucoin", account="paper-kucoin")
        cfg["profile"]["strategy_plan_options"]["all_quote_listings_v1"] = True
        hour = 1_795_939_200_000 // HOUR * HOUR
        now = hour
        start = hour - 12 * HOUR
        minute = start + 23 * MINUTE
        cross = "COIN/BTC"
        market = {sym: spot(sym) for sym in (COIN, cross)}
        feed = minute_feed.MinuteFeed(cfg, lambda: now, ())

        def catalogue() -> listings.Catalogue:
            result = listings.shape_catalogue(
                "kucoin", "paper-kucoin", set(), market, 4, now, all_quote_listings=True
            )
            if witness == "pre_epoch":
                result.epoch_starts[cross] = minute + MINUTE
            return result

        cat = catalogue()
        stream = PublicMarketStream(
            "kucoin",
            cat.observations,
            listing_markets={cross: cat.listing_observations[cross]},
            clock=lambda: now,
        )
        requests: list[tuple[str, int, int]] = []

        async def http(url: str, method: str, proxy: str | None) -> Row:
            parts = urlsplit(url)
            q = parse_qs(parts.query)
            assert method == "GET" and proxy is None
            assert parts.path == "/api/v1/market/candles" and q["symbol"] == ["COIN-BTC"]
            kind = q["type"][0]
            left, right = int(q["startAt"][0]) * 1000, int(q["endAt"][0]) * 1000
            requests.append((kind, left, right))
            at = start if kind == "1hour" else minute
            rows = (
                [[str(at // 1000), "1", "2", "2", "1", "3", "6"]]
                if witness != "empty_hour" and left <= at <= right
                else []
            )
            return {"code": "200000", "data": rows}

        monkeypatch.setattr(stream, "_http", http)
        feed.observed[f"kucoin:{COIN}"] = hour
        try:
            if witness == "minute":
                await feed._listing_frame(cat, stream)
                event = feed.events.get_nowait()
                assert event["as_of_ms"] == hour
                assert ["kucoin", cross, "COIN", "BTC", minute + MINUTE] in event["rows"]
                # A later frame reuses the exact witness without another range request.
                now += HOUR
                await feed._listing_frame(catalogue(), stream)
                assert feed.events.get_nowait()["as_of_ms"] == now
            else:
                waiting = asyncio.Event()
                sleep = asyncio.sleep

                async def retry(delay: float, *args: Any, **kwargs: Any) -> Any:
                    if delay == 60:
                        waiting.set()
                        await asyncio.Future()
                    return await sleep(delay, *args, **kwargs)

                monkeypatch.setattr(asyncio, "sleep", retry)
                task = asyncio.create_task(feed._listing_frame(cat, stream))
                try:
                    await asyncio.wait_for(waiting.wait(), 2)
                    assert feed.events.empty() and (f"kucoin:{cross}", "listing") in feed.failed
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        finally:
            await stream.close()

        assert requests[0] == ("1min", hour - 100 * MINUTE, hour - 1000)
        window = start if witness == "pre_epoch" else hour - 30 * 24 * HOUR
        assert requests[1] == ("1hour", window, hour - 1000)
        if witness != "empty_hour":
            left = minute + MINUTE if witness == "pre_epoch" else start
            assert requests[2:] == [("1min", left, start + HOUR - 1000)]
        else:
            assert len(requests) == 2

    asyncio.run(exercise())


def test_changed_product_never_inherits_previous_book_or_history() -> None:
    async def exercise() -> None:
        cfg = supervised()
        cfg["venues"][0]["id"] = "gate"
        feed = minute_feed.MinuteFeed(cfg, lambda: NOW, ())
        feed.products_seen[KEY] = ("PREVIOUS_ID", "COIN")
        feed.books[KEY] = {"bid": "999"}
        cat = listings.shape_catalogue("gate", "paper", set(), {COIN: spot(COIN)}, 4, NOW)
        assert (await feed._install(cat)) == ([], [])
        feed.catalogues["gate"] = cat
        assert (KEY, "identity") in feed.failed
        assert not feed.current(KEY) and KEY not in feed.books
        assert feed.events.empty() and not feed.ends

    asyncio.run(exercise())


def test_equal_timestamp_conflict_holds_mr_until_newer_book(tmp_path: Path) -> None:
    async def exercise() -> None:
        cfg = supervised()
        cfg["venues"][0].update(id="gate", account="paper-gate")
        now = NOW
        worker = PaperSupervisor(
            Owner(tmp_path / "state", cfg),
            tmp_path / "work",
            stream_proxies=(),
            clock=lambda: now,
        )
        feed = worker.minutes
        assert feed is not None
        cat = listings.shape_catalogue("gate", "paper-gate", set(), {COIN: spot(COIN)}, 4, NOW)
        feed.catalogues["gate"] = cat
        feed.watched.add(KEY)
        frames: asyncio.Queue[Row] = asyncio.Queue()
        consumed = asyncio.Event()

        class Stream:
            async def book(self, symbol: str, *, continuous: bool) -> Row:
                assert symbol == COIN and continuous
                row = await frames.get()
                consumed.set()
                return row

        async def provide(row: Row) -> None:
            consumed.clear()
            frames.put_nowait(row)
            await asyncio.wait_for(consumed.wait(), 2)

        initial = dict(symbol=COIN, timestamp=NOW, bids=[["100", "5"]], asks=[["100.01", "5"]])
        conflicting = dict(initial, bids=[["107", "5"]], asks=[["107.01", "5"]])
        stream: Any = Stream()
        subscription = asyncio.create_task(feed._books(cat, stream))
        try:
            await provide(initial)
            accepted = feed.take_books()[KEY]
            assert accepted["bid"] == "100" and not worker._pending_quote("gate", COIN)
            feed.wake.clear()

            await provide(
                dict(
                    initial,
                    bids=[[Decimal("100.0"), "5.00"]],
                    asks=[["100.010", "5.0"]],
                    reference=dict(kind="gate_spot_limits", timestamp=NOW),
                )
            )
            assert not feed.failed and not worker._pending_quote("gate", COIN)
            assert not feed.wake.is_set() and not feed.books

            await provide(conflicting)
            assert (KEY, "book") in feed.failed and worker._pending_quote("gate", COIN)
            assert feed.wake.is_set() and not feed.books
            feed.wake.clear()

            await provide(initial)
            assert (KEY, "book") in feed.failed and worker._pending_quote("gate", COIN)
            assert not feed.wake.is_set() and not feed.books

            now += 1
            await provide(dict(conflicting, timestamp=now))
            assert (KEY, "book") not in feed.failed and worker._pending_quote("gate", COIN)
            recovered = feed.take_books()[KEY]
            assert recovered["observed_ms"] == now and recovered["bid"] == "107"
            assert not worker._pending_quote("gate", COIN) and feed.events.empty()
        finally:
            subscription.cancel()
            await asyncio.gather(subscription, return_exceptions=True)
            await worker.close()

    asyncio.run(exercise())


@pytest.mark.parametrize("restart", [False, True])
def test_first_book_after_stream_refresh_must_advance_committed_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restart: bool
) -> None:
    from grid.live.config import load_configuration

    async def exercise() -> None:
        cfg = load_configuration(Path("research/python_mr_p12_c02_eqb.paper.json"))
        cfg["venues"] = [v for v in cfg["venues"] if v["id"] == "gate"]
        rollover = (NOW // HOUR + 1) * HOUR
        now = rollover - 2
        floor = now - 1
        feed = minute_feed.MinuteFeed(cfg, lambda: now, ())
        owner = Owner(tmp_path / "state", cfg)
        frames: asyncio.Queue[Row] = asyncio.Queue()

        def quote(stamp: int, bid: str) -> Row:
            return dict(symbol=COIN, timestamp=stamp, bids=[[bid, "5"]], asks=[["111", "5"]])

        async def read(*rows: Row) -> Row:
            cat = listings.shape_catalogue("gate", "paper-gate", set(), {COIN: spot(COIN)}, 4, now)
            stream = PublicMarketStream("gate", cat.observations, clock=lambda: now)

            async def watch(symbol: str) -> Row:
                assert symbol == COIN
                return await frames.get()

            monkeypatch.setattr(stream._client, "watch_order_book", watch)
            feed.catalogues["gate"] = cat
            feed.watched.add(KEY)
            await owner.call(dict(type="market", market=cat.markets[KEY]))
            feed.wake.clear()
            for row in rows:
                frames.put_nowait(row)
            task = asyncio.create_task(feed._books(cat, stream))
            try:
                await asyncio.wait_for(feed.wake.wait(), 2)
                event = feed.take_books()[KEY]
                await owner.call(dict(type="books", events=[event]))
                return event
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                await stream.close()

        try:
            assert (await read(quote(floor, "100")))["observed_ms"] == floor
            if restart:
                await owner.close()
                owner = Owner(tmp_path / "state", cfg)
                status = await owner.call(dict(type="status"))
                assert status["markets"][0]["book_ms"] == floor
                feed = minute_feed.MinuteFeed(cfg, lambda: now, ())

                async def idle(_venue: str) -> None:
                    await asyncio.Future()

                monkeypatch.setattr(feed, "_venue", idle)
                feed.start(status)
            now = rollover + 1
            # Both replays are fresh enough to pass normal quote age checks.
            event = await read(quote(floor - 1, "108"), quote(floor, "109"), quote(now, "102"))
            assert event["observed_ms"] == now and event["bid"] == "102"
            assert (await owner.call(dict(type="status")))["markets"][0]["book_ms"] == now
        finally:
            await feed.close()
            await owner.close()

    asyncio.run(exercise())


def test_incomplete_product_rules_do_not_retire_a_protective_sell(tmp_path: Path) -> None:
    from tests.live.test_mr_inputs import snapshot
    from tests.live.test_mr_paper import bars
    from tests.live.test_supervision import facts, service

    async def exercise() -> None:
        cfg = supervised()
        s = await service(tmp_path, cfg)
        try:
            row, _, book = facts(cfg, asset="A")
            await s.feed([row, bars(book["market"]), snapshot("demo"), book])
            await s.control("resume", "test", "paper", confirmed=True)
            await s.step()
            account = s.accounts["demo"]
            account.match(next(iter(account.orders)), NOW - 1)
            await s.step()
            sell = next(oid for oid, order in account.orders.items() if order["side"] == "sell")
            incomplete = dict(row["market"], rules=None, eligible=False)
            await s.owner.call(dict(type="market", market=incomplete))
            held = await s.step()
            assert not held["markets"][0]["retired"]
            assert not held["markets"][0]["eligible"]
            assert account.orders[sell]["status"] == "open"
            assert held["working_orders"] == 1
            await s.owner.call(row)
            restored = await s.step()
            assert restored["markets"][0]["eligible"]
            assert account.orders[sell]["status"] == "open"
        finally:
            await s.close()

    asyncio.run(exercise())


def test_sparse_backfill_preserves_raw_local_rows_and_leaves_no_scratch(tmp_path: Path) -> None:
    from grid.live.mr import Minutes
    from grid.live.store import MINUTE_RECORD, MinuteBlock, decode, encode

    total = 4320
    gaps = {7, 11, 120, 220, 3800} | set(range(1500, 3500))
    source = tmp_path / "gate_USDT_COIN.bin"

    def candle(i: int) -> bytes:
        return MINUTE_RECORD.pack(i * MINUTE, *([20 if i in gaps else 10] * 4))

    original = b"".join(candle(i) for i in range(total) if i not in gaps)
    source.write_bytes(original)
    requests: list[tuple[int, int]] = []

    class Stream:
        async def minutes(
            self, sym: str, start: int, *, backfill: bool, until_ms: int
        ) -> list[list[Any]]:
            assert sym == COIN and backfill and 0 < until_ms - start <= 1000 * MINUTE
            requests.append((start // MINUTE, until_ms // MINUTE))
            return [
                [t, *(["20" if t // MINUTE in gaps else "10"] * 4)]
                for t in range(start, until_ms, MINUTE)
            ]

    async def run() -> None:
        feed = minute_feed.MinuteFeed(supervised(), lambda: total * MINUTE, (), root=tmp_path)
        feed.ends[KEY] = 0
        job = dict(
            market=KEY,
            begin_ms=0,
            end_ms=total * MINUTE,
            observed_ms=total * MINUTE,
            epoch="a",
            epoch_start_ms=0,
        )
        stream: Any = Stream()
        await feed._warm([job], stream)
        assert feed.ends[KEY] == total * MINUTE
        assert len(requests) == 5
        assert requests[0] == (6, 222)
        assert requests[-1] == (3799, 3802)
        output = bytearray()
        history = Minutes("a", 30)

        async def accept(batch: Row) -> None:
            for page in decode(encode(batch))["pages"]:
                assert "rows" not in page and type(page["candles"]) is MinuteBlock
                history.append_block(
                    page["candles"], page["begin_ms"], page["end_ms"], page["observed_ms"]
                )
                output.extend(page["candles"])

        while not feed.events.empty():
            await feed.drain(accept)
        assert history.end == total * MINUTE
        assert output == b"".join(candle(i) for i in range(total))
        assert len(output) == total * 24
        assert list(tmp_path.iterdir()) == [source] and source.read_bytes() == original

    asyncio.run(run())


def test_binary_minutes_preserve_gaps_and_reject_malformed_input() -> None:
    from grid.live.mr import Minutes
    from grid.live.store import MINUTE_RECORD, MinuteBlock, StoreError, decode, encode

    fields = ["100", "105", "95", "103"]
    rows = [[t, *fields] if t % (3 * MINUTE) else [t] for t in range(0, NOW, MINUTE)]
    b = minute_feed._pack_page(dict(rows=rows))
    assert len(b["candles"]) == 120 * 24
    direct, packed = Minutes("a", 30), Minutes("a", 30)
    direct.append(rows, NOW)
    packed.append_block(decode(encode(b["candles"])), 0, NOW, NOW)
    assert (
        packed.flags,
        packed.last_close,
        packed.observed_end,
        packed.end,
        packed.closes.at(NOW),
    ) == (direct.flags, direct.last_close, direct.observed_end, direct.end, direct.closes.at(NOW))
    for malformed in (
        b"bad",
        b["candles"] * 2,
        MINUTE_RECORD.pack(0, 1, 2, 3, 4),
        MINUTE_RECORD.pack(0, 1, float("inf"), 1, 1),
    ):
        with pytest.raises(ValueError):
            Minutes("b", 30).append_block(MinuteBlock(malformed), 0, NOW, NOW)
    with pytest.raises(StoreError):
        decode(encode(b["candles"])[:-1])
    with pytest.raises(StoreError):
        encode(MinuteBlock(b"invalid"))


def test_initial_sparse_window_trims_earlier_anchor_and_retains_local_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from grid.live.store import MINUTE_RECORD
    from tests.live.test_live_connections import source

    async def run() -> None:
        start = 100 * MINUTE
        end = start + 3 * MINUTE
        local = MINUTE_RECORD.pack(end - MINUTE, 9, 9, 9, 9)
        (tmp_path / "gate_USDT_COIN.bin").write_bytes(
            MINUTE_RECORD.pack(start - 2 * MINUTE, 10, 10, 10, 10) + local
        )
        feed = minute_feed.MinuteFeed(supervised(), lambda: end, (), root=tmp_path)
        feed.ends[KEY] = start
        stream = source("gate")
        stream.clock = lambda: end
        calls = []

        async def rest(symbol: str, since: int, until: int) -> list[list[Any]]:
            calls.append((since, until))
            return [[start - 2 * MINUTE, *(["10"] * 4)], [end - MINUTE, *(["9"] * 4)]]

        monkeypatch.setattr(stream, "_rest_minutes", rest)
        try:
            await feed._warm(
                [
                    dict(
                        market=KEY,
                        epoch="test",
                        epoch_start_ms=start - 4 * MINUTE,
                        begin_ms=start,
                        end_ms=end,
                        observed_ms=end,
                    )
                ],
                stream,
            )
            assert calls == [(start - 4 * MINUTE, end), (start - 2 * MINUTE, end)]
            assert feed.ends[KEY] == feed.observed[KEY] == end
            gap = feed.events.get_nowait()
            assert (gap["begin_ms"], gap["end_ms"], gap["candles"]) == (start, end - MINUTE, b"")
            assert feed.events.get_nowait()["candles"] == local
            assert feed.events.empty()
        finally:
            await stream.close()

    asyncio.run(run())


@pytest.mark.parametrize("conflict", [0, 2, 4])
def test_conflicting_repair_quarantines_both_prices_through_restart(
    tmp_path: Path, conflict: int
) -> None:
    import hashlib

    from grid.live.store import Store, restore

    cfg = supervised()
    cfg["venues"][0].update(
        id="gate", account="test-" + hashlib.sha256(str(tmp_path).encode()).hexdigest()[:16]
    )
    end = 5 * MINUTE
    path = tmp_path / "gate_USDT_COIN.bin"
    local = b"".join(struct.pack("<qffff", i * MINUTE, *([10] * 4)) for i in (0, 2, 4))
    path.write_bytes(local)
    cat = listings.shape_catalogue(
        "gate", cfg["venues"][0]["account"], set(), {COIN: spot(COIN)}, 4, end
    )
    calls = []

    class Stream:
        async def minutes(
            self, sym: str, since: int, *, backfill: bool, until_ms: int
        ) -> list[list[Any]]:
            calls.append((sym, since, until_ms))
            return [
                [at, *(["11" if at == conflict * MINUTE else "10"] * 4)]
                for at in range(since, until_ms, MINUTE)
            ]

    async def exercise() -> None:
        stream: Any = Stream()
        owner = Owner(tmp_path / "state", cfg)
        feed = minute_feed.MinuteFeed(cfg, lambda: end, (), root=tmp_path)
        try:
            symbols, jobs = await feed._install(cat)
            await feed._warm(jobs, stream)
            assert calls == [(COIN, 0, end)]
            assert feed.ends[KEY] == MINUTE and (KEY, "history_conflict") in feed.failed
            evidence = []

            async def accept(event: Row) -> None:
                if event["type"] == "mr_history_conflict":
                    evidence.append(event)
                await owner.call(event)

            await feed.drain(accept)
            (event,) = evidence
            assert event["local"] == [conflict * MINUTE, *(["10"] * 4)]
            assert event["exchange"] == [conflict * MINUTE, *(["11"] * 4)]
            assert event["local_source_sha256"] == hashlib.sha256(local).hexdigest()
            state = await owner.call(dict(type="status"))
            assert state["markets"][0]["history_conflict_ms"] == conflict * MINUTE
            assert state["markets"][0]["minute_end"] == MINUTE
            assert not state["selected_count"]
            await owner.call(dict(type="backup", directory=str(tmp_path / "backup")))
        finally:
            await owner.close()
        assert path.read_bytes() == local
        path.unlink()
        assert Store.verify(tmp_path / "backup", True) == restore(
            tmp_path / "backup", tmp_path / "restored"
        )
        owner = Owner(tmp_path / "restored", cfg)
        try:
            recovered = await owner.call(dict(type="status"))
            assert recovered["markets"] == state["markets"]
            feed = minute_feed.MinuteFeed(cfg, lambda: end, (), root=tmp_path)
            feed.accounts = {}  # Drive the isolated saved-market fixture by hand.
            feed.start(recovered)
            assert (KEY, "history_conflict") in feed.failed
            await feed._warm(jobs, stream)
            task = asyncio.create_task(feed._history(cat, stream, symbols))
            await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert calls == [(COIN, 0, end)] and feed.events.empty()
        finally:
            await owner.close()

    asyncio.run(exercise())


def test_scheduled_change_interrupts_long_warmup(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        cfg = supervised()
        cfg["venues"][0]["id"] = "okx"
        now = NOW
        feed = minute_feed.MinuteFeed(cfg, lambda: now, ())
        first = asyncio.Event()
        refreshed = asyncio.Event()
        closed = []
        due = NOW + 20
        key = "okx:" + COIN

        async def catalogue(venue: str, account: str, **kwargs: Any) -> listings.Catalogue:
            cat = listings.shape_catalogue(venue, account, set(), {COIN: spot(COIN)}, 4, now)
            if now < due:
                cat.markets[key]["rules_change_ms"] = due
            else:
                refreshed.set()
            return cat

        class Stream:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                self.calls: Counter[str] = Counter()

            async def close(self) -> None:
                closed.append(True)

        async def warm(*args: Any) -> None:
            first.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(listings, "read_catalogue", catalogue)
        monkeypatch.setattr(minute_feed, "PublicMarketStream", Stream)
        monkeypatch.setattr(feed, "_warm", warm)
        monkeypatch.setattr(feed, "_history", warm)
        task = asyncio.create_task(feed._venue("okx"))
        try:
            async with asyncio.timeout(2):
                await first.wait()
                assert feed.current(key)
                now = due
                assert not feed.current(key)
                await refreshed.wait()
                assert closed == [True] and feed.current(key)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert closed == [True, True] and not feed.warming and not feed.active_streams
        assert not feed.counters["refresh_error"]

    asyncio.run(run())
