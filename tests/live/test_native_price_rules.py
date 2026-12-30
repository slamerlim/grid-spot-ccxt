"""Public spot permission sources. No account, credentials or external sockets."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from grid.exchange.market_stream import PublicMarketStream, SpotPrices
from grid.exchange.models import ReadError, map_market
from grid.exchange.price_limits import OKX_INDEX, okx_band
from grid.live import engine, runtime
from grid.live.config import number
from grid.live.feed import bind_price_rules, stream_event
from grid.live.owner import Owner
from tests.live.test_price_protection import book, profile
from tests.live.test_public_price_limits import ARG, S, T, okx, source
from tests.live.test_supervision import facts, settings
from tests.native.test_runtime import NOW, fill, observation, seed, start

type Row = dict[str, Any]
INDEX = dict(channel="index-tickers", instId="USDT-USD")


def fx(price: str = "0.99897", stamp: int = T - 2) -> Row:
    return dict(arg=INDEX, data=[dict(instId="USDT-USD", ts=str(stamp), idxPx=price)])


def test_okx_ccxt_subscribes_to_one_shared_usdt_usd_index(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        s = source("okx")
        c = s._client
        bind_price_rules(
            s,
            {sym: dict(reference_kind="okx_spot_limits", max_cost_usd="400") for sym in s.markets},
        )
        observations = []

        async def watch(url: str, key: str, frame: Row, subscription: str) -> Row:
            assert key == subscription and url == "wss://ws.okx.com:443/ws/v5/public"
            arg = frame["args"][0]
            observations.append(arg)
            message = fx() if arg == INDEX else dict(arg=arg, **okx(instId=arg["instId"]))
            received = []
            c.handle_message(
                SimpleNamespace(resolve=lambda msg, k: received.append((msg, k))), message
            )
            assert received == [(message, key)]
            return message

        monkeypatch.setattr(c, "watch", watch)
        assert isinstance(s.bands, SpotPrices)
        try:
            a, b = await asyncio.gather(*(s.bands.reference(sym, T, 100) for sym in s.markets))
            assert a and b and a == b and a["usd_per_usdt"] == "0.99897" and a["index_ms"] == T - 2
            assert observations.count(INDEX) == 1 and len(observations) == 3
            assert not s.bands.changed(S, a)
            c.handle_message(SimpleNamespace(resolve=lambda *_: None), fx("1.00001", T))
            assert s.bands.changed(S, a)
            assert not s.calls["direct"] and not s.calls["proxy"]
        finally:
            await s.close()

    asyncio.run(run())


def test_okx_index_recovery_has_exact_route_and_rejects_cross_market(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        s = source("okx")
        assert isinstance(s.bands, SpotPrices)
        seen = []

        async def http(url: str, method: str, proxy: str | None) -> Row:
            assert url == OKX_INDEX and method == "GET"
            seen.append(url)
            return dict(code="0", data=fx()["data"])

        monkeypatch.setattr(s, "_http", http)
        try:
            with pytest.raises(ReadError):
                await s._fetch(OKX_INDEX)
            s.usd_limits.add(S)
            for key in (OKX_INDEX + "&apiKey=test", OKX_INDEX.replace("USDT-USD", "BTC-USD")):
                with pytest.raises(ReadError):
                    await s._fetch(key)
            await s.bands._recover("USDT-USD")
            assert seen == [OKX_INDEX] and s.bands._latest["USDT-USD"]["usd_per_usdt"] == "0.99897"
            for frame in (fx("0"), fx("NaN"), dict(fx(), arg=ARG), dict(fx(), data=okx()["data"])):
                with pytest.raises(ReadError):
                    okx_band(frame, "USDT-USD", ws=True)
        finally:
            await s.close()

    asyncio.run(run())


def test_usd_limit_uses_both_clocks_and_rechecks_queued_order(tmp_path: Path) -> None:
    cfg, row = profile(tmp_path, "okx")
    row["max_cost_usd"] = "100"
    ctx = engine.make_context(row, cfg)
    ctx.now_ms = NOW

    def update(stamp: int, rate: str) -> Row:
        b = book("okx", NOW - 1)
        b["reference"].update(index_ms=stamp, usd_per_usdt=rate)
        return b

    ctx.set_book(book("okx"))
    with pytest.raises(engine.EngineError, match="USDT index"):
        ctx.validate_limit(number(100), number(1), True)
    ctx.set_book(update(NOW - ctx.max_source_age_ms - 1, "1"))
    with pytest.raises(engine.EngineError, match="stale"):
        ctx.validate_limit(number(100), number(1), False)
    ctx.set_book(update(NOW - 1, "1.000000000000000001"))
    for side in (True, False):
        with pytest.raises(engine.EngineError, match="USD LIMIT cap"):
            ctx.validate_limit(number(100), number(1), side)
    row["max_cost_usd"] = "200"

    async def run() -> None:
        owner = Owner(tmp_path / "owner", cfg)
        try:
            await seed(cast(Any, owner), row)
            await owner.call(update(NOW - 3, "1"))
            await start(cast(Any, owner))
            cmd = next(c for c in await owner.call(dict(type="commands")) if c["price"] == "100")
            await owner.call(dict(type="attempt", id=cmd["id"]))
            check = dict(type="send_check", id=cmd["id"])
            assert (await owner.call(check))["allowed"]
            await owner.call(update(NOW - 2, "2.00001"))
            assert not (await owner.call(check))["allowed"]
            await owner.call(update(NOW, "2"))
            assert (await owner.call(check))["allowed"]
        finally:
            await owner.close()

    asyncio.run(run())


def test_okx_rule_deadline_survives_missing_announcements_and_restart(tmp_path: Path) -> None:
    cfg, row = profile(tmp_path, "okx")
    row["max_cost_usd"] = "1000"
    scheduled = dict(
        row, observed_ms=NOW - 3, rules_change_ms=NOW, rules_change=dict(minSz="3", tickSz="0.001")
    )
    root = tmp_path / "state"

    def quote(at: int = NOW, stamp: int = NOW, index: int = NOW) -> Row:
        update = dict(book("okx", stamp), observed_ms=at)
        update["reference"].update(index_ms=index, usd_per_usdt="1")
        return update

    async def run() -> None:
        owner = Owner(root, cfg)
        try:
            await seed(cast(Any, owner), scheduled)
            await owner.call(quote())
            for early in (
                dict(row, observed_ms=NOW - 2),
                dict(scheduled, observed_ms=NOW - 1, rules_change_ms=NOW + 500),
            ):
                assert (await owner.call(dict(type="market", market=early)))["accepted"]
                status = (await owner.call(dict(type="status")))["markets"][0]
                assert status["eligible"] and status["rules_change_ms"] == NOW
            conflict = dict(scheduled, observed_ms=NOW - 1, rules_change=dict(minSz="4"))
            assert await owner.call(dict(type="market", market=conflict)) == {
                "accepted": False,
                "reason": "conflicting scheduled rules",
            }
        finally:
            await owner.close()

        owner = Owner(root, cfg)
        try:
            status = await owner.call(dict(type="rank", now_ms=NOW))
            assert status["recovery_hold"]
            held = status["markets"][0]
            assert not held["eligible"] and not held["selected"]
            assert held["rules_change_ms"] == NOW
            assert held["rule_readiness"] == "scheduled refresh required"
            for partial in ({}, dict(min_amount="3"), dict(price_tick="0.001")):
                stale = dict(row, rules={**row["rules"], **partial})
                assert await owner.call(dict(type="market", market=stale)) == {
                    "accepted": False,
                    "reason": "scheduled rules not confirmed",
                }
                assert not (await owner.call(dict(type="status")))["markets"][0]["eligible"]
            confirmed = dict(row, rules=dict(row["rules"], min_amount="3", price_tick="0.001"))
            assert (await owner.call(dict(type="market", market=confirmed)))["accepted"]
        finally:
            await owner.close()

        owner = Owner(root, cfg)
        try:
            await start(cast(Any, owner))
            current = (await owner.call(dict(type="status")))["markets"][0]
            assert current["eligible"] and "rules_change_ms" not in current
            assert current["rules_effective_ms"] == NOW
            assert current["book_ms"] is None and current["reference_ms"] is None
            for late in (
                quote(NOW - 1, NOW - 1, NOW - 1),
                quote(stamp=NOW - 1),
                quote(index=NOW - 1),
            ):
                assert await owner.call(late) == {
                    "accepted": False,
                    "reason": "book or reference predates effective rules",
                }
            assert not await owner.call(dict(type="commands"))
            await owner.call(quote())
            assert not (await owner.call(quote(NOW - 1, NOW - 1, NOW - 1)))["accepted"]
            await owner.call(dict(type="tick", now_ms=NOW))
            grid = await owner.call(dict(type="commands"))
            assert len(grid) == 18 and min(number(c["amount"]) for c in grid) == 3
            assert "85.737" in {c["price"] for c in grid}  # 100 × 0.95³ at the new tick
            cmd = await owner.call(dict(type="attempt", id=grid[0]["id"]))
            assert (await owner.call(dict(type="send_check", id=cmd["id"])))["allowed"]
        finally:
            await owner.close()

    asyncio.run(run())


def test_okx_late_books_do_not_block_other_venues_or_revive_on_replay(tmp_path: Path) -> None:
    cfg = settings(tmp_path, ("okx", "gate"))
    row = dict(facts(cfg, asset="A")[0]["market"], reference_kind="okx_spot_limits")
    scheduled = dict(row, observed_ms=NOW - 1, rules_change_ms=NOW, rules_change=dict(minSz="2"))
    confirmed = dict(row, rules=dict(row["rules"], min_amount="2"))
    peer, _, other_book = facts(cfg, 1, "B")
    root = tmp_path / "state"

    async def run() -> None:
        owner = Owner(root, cfg)
        try:
            for event in (
                dict(type="market", market=scheduled),
                dict(type="market", market=confirmed),
                peer,
            ):
                assert (await owner.call(event))["accepted"]
            late = book("okx", NOW - 1)
            result = await owner.call(dict(type="books", events=[late, other_book, late]))
            assert result == {"accepted": True, "dropped": [0, 2]}
        finally:
            await owner.close()
        owner = Owner(root, cfg)
        try:
            rows = (await owner.call(dict(type="status")))["markets"]
            assert {r["market"]: r["book_ms"] for r in rows} == {
                "okx:A/USDT": None,
                "gate:B/USDT": NOW,
            }
            assert await owner.call(dict(type="books", events=[book("okx")])) == {"accepted": True}
        finally:
            await owner.close()

    asyncio.run(run())


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_okx_rule_deadline_blocks_inflight_placements_but_keeps_cancels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, side: str
) -> None:
    cfg, row = profile(tmp_path, "okx")
    due = NOW + 500
    clock = NOW
    monkeypatch.setattr(runtime, "time", SimpleNamespace(monotonic_ns=lambda: clock * 1_000_000))

    async def run() -> None:
        nonlocal clock
        owner = Owner(tmp_path / "state", cfg)
        try:
            await seed(cast(Any, owner), row)
            await owner.call(book("okx"))
            await start(cast(Any, owner))
            cmd, acknowledged, *_ = await owner.call(dict(type="commands"))
            await owner.call(dict(type="attempt", id=acknowledged["id"]))
            await owner.call(observation(acknowledged))
            await owner.call(dict(type="attempt", id=cmd["id"]))
            if side == "sell":
                await owner.call(
                    observation(
                        cmd, status="closed", filled=cmd["amount"], trades=[fill(cmd, "exec", NOW)]
                    )
                )
                cmd = next(
                    c for c in await owner.call(dict(type="commands")) if c["side"] == "sell"
                )
                await owner.call(dict(type="attempt", id=cmd["id"]))
            scheduled = dict(row, rules_change_ms=due, rules_change=dict(tickSz="0.001"))
            assert (await owner.call(dict(type="market", market=scheduled)))["accepted"]
            check = dict(type="send_check", id=cmd["id"])
            clock = due - 1
            assert (await owner.call(check))["allowed"]
            # The actual slot clock reaches the deadline before the next strategy tick.
            clock = due
            assert not (await owner.call(check))["allowed"]
            status = await owner.call(dict(type="tick", now_ms=due))
            held = status["markets"][0]
            assert not held["eligible"] and number(held["reserved_quote"]) > 0
            (cancel,) = await owner.call(dict(type="commands"))
            assert cancel["kind"] == "Cancel" and cancel["order_id"] == acknowledged["order_id"]
            await owner.call(dict(type="attempt", id=cancel["id"]))
            batch = dict(type="send_check_batch", ids=[cmd["id"], cancel["id"]])
            assert await owner.call(batch) == {cmd["id"]: False, cancel["id"]: True}
            # The old order price is still valid at the new tick size.
            # A new book must never revive the previous attempt.
            new = dict(row, observed_ms=due, rules=dict(row["rules"], price_tick="0.001"))
            assert (await owner.call(dict(type="market", market=new)))["accepted"]
            await owner.call(dict(book("okx", due), observed_ms=due))
            status = await owner.call(dict(type="tick", now_ms=due))
            assert status["markets"][0]["eligible"]
            assert await owner.call(batch) == {cmd["id"]: False, cancel["id"]: True}
        finally:
            await owner.close()

    asyncio.run(run())


def test_gate_bounds_expire_on_rollover_and_after_five_seconds(tmp_path: Path) -> None:
    cfg, row = profile(tmp_path, "gate")
    ctx = engine.make_context(row, cfg)
    for stamp in (NOW - 1, NOW + 100):
        ctx.set_book(book("gate", stamp))
        ctx.now_ms = stamp
        ctx.validate_limit(number(100), number(1), True)
        ctx.now_ms = stamp + (1 if stamp < NOW else 5001)
        with pytest.raises(engine.EngineError, match="stale"):
            ctx.validate_limit(number(100), number(1), True)


def htx() -> PublicMarketStream:
    observation = map_market(
        dict(
            symbol=S,
            id="btcusdt",
            base="BTC",
            quote="USDT",
            baseId="btc",
            quoteId="usdt",
            active=True,
            spot=True,
            type="spot",
            contract=False,
            precision=dict(price="0.01", amount="0.000001"),
        ),
        "htx",
        4,
        1,
        1,
    )
    s = PublicMarketStream(
        "htx", {S: observation}, clock=lambda: T, proxies=("http://proxy.invalid:8080",)
    )
    bind_price_rules(s, {S: dict(reference_kind="htx_limit_reference")})
    return s


def test_htx_uses_native_last_not_midpoint_or_top_of_book(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        s = htx()
        c = s._client

        async def ticker(symbol: str) -> Row:
            assert c.options["watchTicker"]["name"] == "market.{marketId}.ticker"
            values = []
            c.handle_ticker(
                SimpleNamespace(resolve=lambda tick, key: values.append((tick, key))),
                dict(
                    ch="market.btcusdt.ticker",
                    ts=T - 1,
                    tick=dict(
                        open="100",
                        low="98",
                        high="105",
                        close="101.02",
                        lastPrice="101.02",
                        lastSize="0.1",
                        bid="99",
                        ask="100",
                        amount="20",
                        vol="2100",
                    ),
                ),
            )
            assert values[0][1] == "market.btcusdt.ticker"
            return dict(values[0][0])

        async def depth(symbol: str) -> Row:
            return dict(symbol=symbol, timestamp=T, bids=[["99", "1"]], asks=[["100", "1"]])

        monkeypatch.setattr(c, "watch_ticker", ticker)
        monkeypatch.setattr(c, "watch_order_book", depth)
        try:
            e = await stream_event(s, s.markets[S], s.clock, 1000)
            assert e["reference"] == dict(
                timestamp=T - 1, price="101.02", kind="htx_limit_reference"
            )
            assert not s.reference_changed(S, e["reference"])
            c.tickers[S]["last"] = "101.03"
            assert s.reference_changed(S, e["reference"])
            tick = await ticker(S)
            for bad in (
                dict(symbol="ETH/USDT"),
                dict(timestamp=T + 1),
                dict(timestamp=T - 1001),
                dict(info=dict(tick["info"], lastPrice="101.03")),
                dict(last=101.02),
            ):
                with pytest.raises(ReadError):
                    s._check_trade(S, dict(tick, **bad), ws=True, age=1000)
            assert not s.calls["proxy"]
        finally:
            await s.close()

    asyncio.run(run())


def test_htx_last_match_does_not_truncate_conflicting_fills(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        s = htx()
        first = {
            "trade-id": 12,
            "id": 101,
            "price": "99.91",
            "amount": "0.003",
            "direction": "buy",
            "ts": T - 5,
        }
        rows = [first, dict(first, **{"trade-id": 13, "id": 102})]
        frame = dict(
            ch="market.btcusdt.trade.detail", ts=T, status="ok", tick=dict(ts=T - 5, data=rows)
        )

        async def get(url: str, method: str, proxy: str | None) -> Row:
            assert url == "https://api.huobi.pro/market/trade?symbol=btcusdt" and method == "GET"
            return frame

        monkeypatch.setattr(s, "_http", get)
        try:
            assert s._check_trade(S, await s._recent_trade(S), ws=False, age=100) == (
                T - 5,
                "99.91",
            )
            rows[-1]["price"] = "99.92"
            with pytest.raises(ReadError):
                s._check_trade(S, await s._recent_trade(S), ws=False, age=100)
            frame["ch"] = "market.ethusdt.trade.detail"
            with pytest.raises(ReadError):
                await s._recent_trade(S)
            for suffix in ("ethusdt", "btcusdt&X=1"):
                with pytest.raises(ReadError):
                    await s._fetch("https://api.huobi.pro/market/trade?symbol=" + suffix)
        finally:
            await s.close()

    asyncio.run(run())
