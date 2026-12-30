"""Regressions for the offline launch review. No account or network access."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from grid.live.store import publish
from tests.live.test_supervision import facts, launch, service, settings
from tests.native.test_runtime import NOW


@pytest.mark.parametrize("depth", [False, True])
def test_buy_needs_all_marks_at_planning_and_send(tmp_path: Path, depth: bool) -> None:
    async def run() -> None:
        now = NOW
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg, lambda: now)
        try:
            first, second = facts(cfg), facts(cfg, asset="BBB")
            await s.feed(second[:2])
            a = await launch(s)
            a.match(next(iter(a.orders)), now)
            await s.step()
            now += 61000
            if depth:
                await s.feed([dict(first[2], observed_ms=now, bids=[["100", "0.01"]])])
            await s.feed([dict(second[2], observed_ms=now)])
            st = await s.step()
            assert s.alerts["valuation_unavailable"] == 1
            assert a.calls["place"] == 19 and not st["commands"]
            await s.feed([dict(first[2], observed_ms=now)])
            await s.owner.call(dict(type="tick", now_ms=now))
            ready = await s.owner.call({"type": "ready_commands"})
            assert len(ready) == 18
            cmd = ready[0]
            await s.owner.call({"type": "attempt", "id": cmd["id"]})
            await s.feed([dict(first[2], observed_ms=now, bids=[["100", "0.01"]])])
            assert not (await s.owner.call(dict(type="send_check", id=cmd["id"])))["allowed"]
            assert not await s.owner.call(dict(type="ready_commands"))
        finally:
            await s.close()

    asyncio.run(run())


def test_healthy_venue_posts_and_cancels_while_peer_offline(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("okx", "htx"))
        s = await service(tmp_path, cfg)
        try:
            await s.feed(facts(cfg, 0, "AAA") + facts(cfg, 1, "BBB"))
            await s.control("resume", "test", "drill", confirmed=True)
            await s.step()
            a, b = s.accounts.values()
            b.disconnect()
            assert (await s.step())["recovery_hold"]
            a.match(next(iter(a.orders)), NOW)
            st = await s.step()
            assert st["recovery_hold"] and not st["running"]
            assert next(m for m in st["markets"] if m["market"].startswith("okx:"))["owned"] == "1"
            await s.control("emergency_halt", "test", "outage", confirmed=True)
            st = await s.step()
            assert st["recovery_hold"] and a.calls["cancel"] == 17 and not b.calls["cancel"]
            assert a.calls["place"] == 18 and st["working_orders"] == 18
            b.reconnect()
            st = await s.step()
            assert st["emergency"] and not st["working_orders"] and not st["running"]
        finally:
            await s.close()

    asyncio.run(run())


def test_late_hour_and_rearm_flat_grid(tmp_path: Path) -> None:
    async def run() -> None:
        now = NOW
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg, lambda: now)
        try:
            a = await launch(s)
            _, page, book = facts(cfg)
            now += 3600000
            await s.feed([dict(book, observed_ms=now)])
            assert (await s.step())["working_orders"] == 18
            assert not a.calls["cancel"]
            now += 1000
            await s.feed([dict(page, observed_ms=now, rows=[[NOW, "100", "102", "98", "101"]])])
            st = await s.step()
            assert st["selected_count"] == 1 and st["working_orders"] == 18
            assert a.calls["place"] == 18
            await s.control("cancel_buys", "operator", "drill", confirmed=True)
            assert (await s.step())["working_orders"] == 0
            await s.control("resume", "operator", "ready", confirmed=True)
            assert (await s.step())["working_orders"] == 18
            assert a.calls["place"] == 36
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("control", ["emergency_halt", "cancel_buys"])
def test_halt_interrupts_paced_batch(tmp_path: Path, control: str) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        cfg["venues"][0]["requests_per_second"] = 50
        s = await service(tmp_path, cfg)
        a = s.accounts["demo"]
        try:
            await s.feed(facts(cfg))
            await s.control("resume", "operator", "drill", confirmed=True)

            async def interrupt() -> None:
                while not a.orders:
                    await asyncio.sleep(0.001)
                publish(
                    s.workspace,
                    "input.bin",
                    dict(
                        session=s.session,
                        sequence=1,
                        events=[facts(cfg)[2]] if control == "cancel_buys" else [],
                        control=dict(action=control, actor="test", reason="stop", confirmed=True),
                    ),
                )

            async with asyncio.timeout(5):
                await asyncio.gather(s.step(), interrupt())
            assert (
                s.status["emergency"] == (control == "emergency_halt")
                and not s.status["working_orders"]
            )
            assert 1 <= a.calls["place"] <= 3 and a.calls["place"] == a.calls["cancel"]
            assert not s.status["commands"] and not s.status["running"]
        finally:
            await s.close()

    asyncio.run(run())


def simulation(cfg: dict[str, Any], placement: int = 0, cancel: int = 0) -> None:
    cfg["simulation"] = dict(
        placement_delay_ms=placement, cancel_delay_ms=cancel, assumed_ask_size="10"
    )


def test_match_delay_partial_liquidity_and_cancel_race(tmp_path: Path) -> None:
    async def run() -> None:
        now = NOW
        cfg = settings(tmp_path)
        simulation(cfg, 100, 50)
        s = await service(tmp_path, cfg, lambda: now)
        try:
            a = await launch(s)
            first = next(iter(a.orders))

            def quote(size: str) -> dict[str, Any]:
                return dict(
                    facts(cfg)[2],
                    observed_ms=now,
                    bid="98.99",
                    ask="99",
                    bids=[["98.99", "10"]],
                    asks=[["99", size]],
                )

            now += 10
            tick = quote("0.4")
            await s.feed([tick])
            await s.step()
            assert not a.trades
            now += 90
            result = await s.step()
            assert a.orders[first]["filled"] == "0.4" and len(a.trades) == 1
            assert result["markets"][0]["owned"] == "0.4"
            await s.feed([tick])
            await s.step()
            assert len(a.trades) == 1
            await s.control("cancel_buys", "test", "race", confirmed=True)
            assert (await s.step())["recovery_hold"]
            now += 25
            await s.feed([quote("0.6")])
            assert (await s.step())["markets"][0]["owned"] == "1"
            assert a.orders[first]["status"] == "closed"
            now += 25
            final = await s.step()
            assert not final["recovery_hold"] and final["working_orders"] == 1
            assert sum(o["status"] == "canceled" for o in a.orders.values()) == 17
            assert list(a.orders.values())[-1]["side"] == "sell"
            now += 110
            await s.feed(
                [
                    dict(
                        facts(cfg)[2],
                        observed_ms=now,
                        bid="110",
                        ask="111",
                        bids=[["110", "1"]],
                        asks=[["111", "1"]],
                    )
                ]
            )
            final = await s.step()
            assert final["markets"][0]["owned"] == "0"
            assert len(a.trades) == 3 and a.trades[-1]["side"] == "sell"
        finally:
            await s.close()

    asyncio.run(run())


def test_mock_price_time_priority_and_final_cancel(tmp_path: Path) -> None:
    from grid.live.paper import PaperAccount

    async def run() -> None:
        cfg = settings(tmp_path)
        simulation(cfg, cancel=30)
        a = PaperAccount(cfg, "demo")
        now = NOW
        a.clock = lambda: now
        for i, price in enumerate(("99", "100", "100", "98")):
            await a.place(
                dict(
                    client_id=str(i),
                    symbol="COIN/USDT",
                    order_type="limit",
                    side="buy",
                    price=price,
                    amount="1",
                )
            )
        now += 10
        await a.cancel(dict(client_id="3", external_id="4"))
        now += 30
        a.book(
            dict(
                facts(cfg)[2],
                observed_ms=now,
                bid="96",
                ask="97",
                asks=[["97", "5"]],
                bids=[["96", "20"]],
            )
        )
        a.advance(now + 5)
        assert [t["order"] for t in a.trades] == ["2", "3", "1"]
        assert len({t["timestamp"] for t in a.trades}) == 3
        assert a.orders["3"]["status"] == "canceled"

    asyncio.run(run())


def test_crossing_uses_bounded_synthetic_liquidity(tmp_path: Path) -> None:
    async def run() -> None:
        now = NOW
        cfg = settings(tmp_path)
        simulation(cfg)
        s = await service(tmp_path, cfg, lambda: now)
        try:
            a = await launch(s)
            now += 5000
            await s.feed(
                [dict(facts(cfg)[2], bid="80", ask="80.01", bids=[["80", "100"]], observed_ms=now)]
            )
            now += 10
            st = await s.step()
            assert len(a.trades) == 5 and not st["recovery_hold"]
            assert (
                sum(o["side"] == "sell" and o["status"] == "open" for o in a.orders.values()) == 1
            )
        finally:
            await s.close()

    asyncio.run(run())


def test_restart_matches_delayed_fill_exactly_once(tmp_path: Path) -> None:
    async def run() -> None:
        now = NOW
        cfg = settings(tmp_path)
        simulation(cfg, 100)
        s = await service(tmp_path, cfg, lambda: now)
        try:
            await launch(s)
            now += 10
            await s.feed(
                [
                    dict(
                        facts(cfg)[2],
                        observed_ms=now,
                        bid="98",
                        ask="99",
                        bids=[["98", "10"]],
                        asks=[["99", "0.4"]],
                    )
                ]
            )
        finally:
            await s.close()
        now += 120
        for _ in range(2):
            s = await service(tmp_path, cfg, lambda: now)
            try:
                assert not s.status["recovery_hold"] and not s.status["running"]
                assert s.status["markets"][0]["owned"] == "0.4"
                assert len(s.accounts["demo"].trades) == 1
            finally:
                await s.close()

    asyncio.run(run())


def unified(venue: str, asset: str = "COIN", at: int = NOW) -> dict[str, Any]:
    sym = asset + "/USDT"
    mid = asset + "USDT"
    raw: dict[str, Any] = dict(
        id=mid,
        symbol=sym,
        base=asset,
        quote="USDT",
        baseId=asset,
        quoteId="USDT",
        spot=True,
        type="spot",
        contract=False,
        active=True,
        precision=dict(amount="1", price="0.01"),
        limits=dict(amount=dict(min="1"), cost=dict(min="85")),
    )
    cat: dict[str, Any] = dict(
        venue=venue,
        complete=True,
        markets=[raw],
        precision_mode=4,
        verified_spot_ids=[mid],
        observed_ms=at,
    )
    book: dict[str, Any] = dict(
        symbol=sym, timestamp=at, bids=[["100", "100"]], asks=[["100.01", "1"]]
    )
    if venue == "htx":
        raw["info"] = {
            "api-trading": "enabled",
            "limit-order-max-buy-amt": "20",
            "limit-order-max-sell-amt": "30",
            "buy-limit-must-less-than": "1.1",
            "sell-limit-must-greater-than": "0.9",
        }
        book["reference"] = dict(price="100", kind="htx_limit_reference", timestamp=at)
    elif venue == "gate":
        raw["info"] = dict(up_rate="0.1", down_rate="0.1")
        book["reference"] = dict(price="100", kind="gate_2m_trade_average", timestamp=at)
    elif venue == "xt":
        raw["info"] = dict(
            filters=[
                dict(filter="PRICE", tickSize="0.01"),
                dict(filter="QUANTITY", tickSize="1"),
                dict(filter="QUOTE_QTY", min="85"),
                dict(
                    filter="PROTECTION_LIMIT",
                    buyMaxDeviation="0.8",
                    buyPriceLimitCoefficient="4",
                    sellMaxDeviation="4",
                    sellPriceLimitCoefficient="0.8",
                ),
            ]
        )
        cat["rule_evidence"] = {
            mid: dict(
                venue=venue,
                raw_id=mid,
                observed_ms=at,
                symbol=sym,
                invented=True,
                online_restrictions_clear=True,
                buy_price_max_ratio="1.1",
                sell_price_min_ratio="0.9",
            )
        }
        book["reference"] = dict(price="100", kind="xt_limit_reference", timestamp=at)
    elif venue == "bitfinex":
        cat["precision_mode"] = 3
        raw["precision"] = dict(amount=0, price=5)
    return dict(
        type="ccxt",
        venue=venue,
        catalogue=cat,
        books={sym: book},
        ohlcv={
            sym: [
                [at - (3 - j) * 3600000, p, p, p, p, "100"]
                for j, p in enumerate(("100", "102", "100"))
            ]
        },
    )


def test_seven_venue_unified_stream_order_and_reconciliation(tmp_path: Path) -> None:
    from tests.live.test_supervision import VENUES

    async def run() -> None:
        now = NOW
        cfg = settings(tmp_path, VENUES)
        s = await service(tmp_path, cfg, lambda: now)
        try:
            packets = [unified(v, "COIN" + str(i)) for i, v in enumerate(VENUES)]
            publish(s.workspace, "input.bin", dict(session=s.session, sequence=1, events=packets))
            await s._poll()
            await s.step()
            assert not s.alerts, s.alerts
            await s.control("resume", "operator", "drill", confirmed=True)
            st = await s.step()
            assert not st["recovery_hold"], st["hold_reason"]
            assert st["working_orders"] == 126, [(r["market"], r["waiting"]) for r in st["markets"]]
            now += 100
            for i, v in enumerate(VENUES):
                sym = "COIN" + str(i) + "/USDT"
                quote = packets[i]["books"][sym]
                quote.update(timestamp=now, bids=[["99", "10"]], asks=[["99.01", "1"]])
                await s.feed([dict(type="ccxt", venue=v, books={sym: quote})])
            st = await s.step()
            assert all(m["owned"] == "1" for m in st["markets"])
            assert all(len(a.trades) == 1 and a.calls["place"] == 19 for a in s.accounts.values())
            await s.control("emergency_halt", "test", "withdraw", confirmed=True)
            st = await s.step()
            assert not st["working_orders"] and not st["recovery_hold"]
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("venue", ["okx", "htx", "gate", "xt", "bingx", "kucoin", "bitfinex"])
def test_guarded_private_sdk_calls(venue: str) -> None:
    from grid.exchange.order_audit import PaperBuilder, TransportReached

    async def run() -> None:
        sdk = PaperBuilder(venue)
        try:
            for op in ("balances", "open", "closed", "trades", "order", "cancel"):
                await sdk.private(
                    op,
                    "" if op == "balances" else "COIN/USDT",
                    "",
                    "123" if op in ("order", "cancel") else "",
                )
                frame = sdk.recorder.frame
                assert frame and "private" in frame["api"]
                assert not any(k in frame["params"] for k in ("apiKey", "secret", "signature"))
            assert not sdk._client.apiKey and not sdk._client.secret
            with pytest.raises(TransportReached):
                sdk._client.sign("forbidden")
            for forbidden in (sdk._client.fetch, sdk._client.fetch2):
                with pytest.raises(TransportReached):
                    await forbidden("forbidden")
            with pytest.raises(ValueError):
                await sdk.private("cancel", "COIN/USDT", "", "123.0")
            with pytest.raises(ValueError):
                await sdk.private("withdraw", "COIN/USDT")
            with pytest.raises(ValueError):
                await sdk.private("order", "COIN/BTC", "", "123")
            with pytest.raises(ValueError):
                sdk._check_private(frame, "cancel", "COINUSDT", "456")
        finally:
            await sdk.close()

    asyncio.run(run())


def test_feed_refuses_missing_limits_and_unbound_evidence() -> None:
    from grid.live.feed import market_row

    def normalize(packet: dict[str, Any]) -> dict[str, Any]:
        cat = packet["catalogue"]
        row = cat["markets"][0]
        result = market_row(
            cat["venue"],
            "invented",
            row,
            cat["precision_mode"],
            NOW,
            {row["id"]},
            cat.get("rule_evidence", {}).get(row["id"]),
        )
        assert result is not None
        return result[0]

    gate = unified("gate")
    cat = gate["catalogue"]
    raw = cat["markets"][0]
    del raw["limits"]["cost"]
    assert normalize(gate)["missing_limits"] == ["min_cost"]
    del raw["limits"]["amount"]
    assert not normalize(gate)["eligible"]
    raw["limits"]["amount"] = {"min": "1"}
    proof = dict(
        raw_id=raw["id"],
        venue="gate",
        observed_ms=NOW,
        symbol=raw["symbol"],
        invented=True,
        min_cost="85",
    )
    cat["rule_evidence"] = {raw["id"]: proof}
    assert normalize(gate)["eligible"]
    proof["observed_ms"] = NOW - 1
    with pytest.raises(ValueError, match="misbound"):
        normalize(gate)
    xt = unified("xt")
    xt["catalogue"]["markets"][0]["info"]["filters"][0]["offset"] = "0.001"
    assert not normalize(xt)["eligible"]
    htx = unified("htx")
    assert normalize(htx)["sell_max_amount"] == "30"
    del htx["catalogue"]["markets"][0]["info"]["api-trading"]
    assert not normalize(htx)["eligible"]
    assert normalize(unified("bitfinex"))["rules"]["max_price_decimals"] == 8


def test_reference_and_continuous_book_recovery(tmp_path: Path) -> None:
    async def run() -> None:
        now = NOW
        cfg = settings(tmp_path, ("gate",))
        s = await service(tmp_path, cfg, lambda: now)
        p = unified("gate")
        q = p["books"]["COIN/USDT"]
        ref = q.pop("reference")
        try:
            await s.feed([p])
            await s.step()
            await s.control("resume", "operator", "test", confirmed=True)
            assert (await s.step())["working_orders"] == 0

            async def tick() -> dict[str, Any]:
                nonlocal now
                now += 1000
                q["timestamp"] = now
                await s.feed([dict(type="ccxt", venue="gate", books=p["books"])])
                return await s.step()

            q["reference"] = dict(ref, price="80")
            assert (await tick())["working_orders"] == 0
            q["reference"] = dict(ref, timestamp=NOW - 61000)
            assert (await tick())["working_orders"] == 0
            q["reference"] = ref
            assert (await tick())["working_orders"] == 18
            q["asks"] = [["99", "10"]]
            assert not (await tick())["running"] and s.alerts["market_feed_error"]
            with pytest.raises(ValueError, match="market feed recovery"):
                await s.control("resume", "operator", "test", confirmed=True)
            q["asks"] = [["101", "10"]]
            assert not (await tick())["running"] and "market_feed_error" not in s.alerts
            await s.control("resume", "operator", "test", confirmed=True)
            assert (await s.step())["working_orders"] == 18
        finally:
            await s.close()

    asyncio.run(run())


def test_after_history_grace_reselects_when_data_arrives(tmp_path: Path) -> None:
    async def run() -> None:
        now = NOW
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg, lambda: now)
        try:
            a = await launch(s)
            now += 3661000
            _, bar, book = facts(cfg)
            await s.feed([dict(book, observed_ms=now)])
            assert (await s.step())["working_orders"] == 0
            await s.feed([dict(bar, observed_ms=now, rows=[[NOW, "100", "103", "97", "99"]])])
            st = await s.step()
            assert st["selected_count"] == 1 and st["working_orders"] == 18
            assert a.calls["cancel"] == 18 and a.calls["place"] == 36
        finally:
            await s.close()

    asyncio.run(run())


def test_feed_pages_and_in_progress_bar_do_not_fill_history_gap(tmp_path: Path) -> None:
    async def run() -> None:
        hour = 3600000
        now = 201 * hour
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg, lambda: now)
        try:
            packet = unified("demo", at=now)
            packet["ohlcv"]["COIN/USDT"] = [
                [i * hour, "100", "102", "98", str(100 + i % 3)] for i in range(202)
            ]
            await s.feed([packet])
            for count in (100, 200, 201):
                assert (await s.step())["markets"][0]["last_bar"] == count * hour
            now += hour
            assert (await s.step())["markets"][0]["last_bar"] == 201 * hour
            assert s.accounts["demo"].calls["history"] == 3
        finally:
            await s.close()

    asyncio.run(run())


def top200(cfg: dict[str, Any]) -> None:
    import json

    path = Path(__file__).resolve().parents[2] / "research" / "paper_profile_top200.json"
    reference = cfg["profile"]
    cfg["profile"] = json.loads(path.read_bytes())
    assert cfg["profile"]["strategy_plan_options"] == reference["strategy_plan_options"]
    assert cfg["profile"]["configuration"] == {
        **reference["configuration"],
        "id": "paper-P12-top200",
        "portfolio_selection_v1": {
            **reference["configuration"]["portfolio_selection_v1"],
            "top_k": 200,
        },
    }
    for v in cfg["venues"]:
        v["allocated_usdt"] = "1000000"


def test_supervised_top200_funds_3600_buys_and_200_aggregate_sells(tmp_path: Path) -> None:
    import time

    from grid.live.store import Store
    from tests.live.test_supervision import VENUES

    async def run() -> None:
        cfg = settings(tmp_path, VENUES)
        top200(cfg)
        start = time.monotonic_ns()

        def clock() -> int:
            return NOW + (time.monotonic_ns() - start) // 1000000

        s = await service(tmp_path, cfg, clock)
        try:
            for i in range(201):
                await s.feed(facts(cfg, i % 7, "TEST" + str(i)))
            await s.control("resume", "test", "top200", confirmed=True)
            st = await s.step()
            assert st["selected_count"] == 200 and not st["commands"] and not st["recovery_hold"]
            assert st["working_orders"] == 3600
            for a in s.accounts.values():
                assert a.calls["place"] % 18 == 0 and a.calls["place"] > 0
                assert all(o["side"] == "buy" and o["status"] == "open" for o in a.orders.values())
                for cid, o in list(a.orders.items()):
                    if o["price"] == "100":
                        a.match(cid, clock())
            st = await s.step()
            assert not st["commands"] and not st["recovery_hold"] and st["working_orders"] == 3600
            assert sum(m["owned"] == "1" for m in st["markets"]) == 200
            sells = {
                (a.venue, o["symbol"])
                for a in s.accounts.values()
                for o in a.orders.values()
                if o["side"] == "sell" and o["status"] == "open"
            }
            assert len(sells) == 200
        finally:
            await s.close()
        assert s.backup_path and Store.verify(s.backup_path, True)["backup_verified"]

    asyncio.run(run())
