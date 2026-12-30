"""MR confirmation clocks use fresh, causal observations across UTC boundaries."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, cast

import pytest

from grid.live.execution import OfflineBatchGateway
from grid.live.mr import MINUTE
from grid.live.owner import Owner
from grid.live.paper import PaperAccount
from grid.native.connection import OfflineGateway, SyntheticAccount
from tests.live import test_supervision as supervised
from tests.live.test_mr_cpp_paper import _reference
from tests.live.test_mr_decisions import filled, posted
from tests.live.test_mr_open_lift import profile as lift_profile
from tests.live.test_mr_paper import bars, prepare, quote, settings, tick
from tests.live.test_mr_scope_alignment import two_grids
from tests.native.test_runtime import NOW, market, start
from tests.research.test_research_sweep_gap_policy import START
from tests.research.test_research_sweep_gap_policy import engine as engine


@pytest.mark.parametrize("scope", ["total", "gate"])
def test_fresh_bid_just_before_the_minute_preserves_sweep_signal(
    engine: Path, tmp_path: Path, scope: str
) -> None:
    c = settings(tmp_path)
    c["venues"][0].update(id="gate", allocated_usdt="1600")
    m = market(c)
    m["rules"]["min_cost"] = "1"
    cfg = c["profile"]["configuration"]
    cfg["mr_v1"].update(local_tp="step", cap_reentry=True)
    cfg["global_tp_pct" if scope == "total" else "exchange_tp_pct"] = "2"
    prices = [100, 39] + [67] * 17 + [80, 80]
    result = _reference(engine, tmp_path, c, m, prices)
    (episode,) = result["aggregate_cycles"]["tp_exit_episodes_v1"]
    assert episode["scope"] == scope and episode["start_ms"] == START + 17 * MINUTE

    async def run() -> None:
        o = Owner(tmp_path / "paper", c)
        try:
            key = m["id"]
            await o.call(dict(type="market", market=m))
            await o.call(bars(key, True))
            await quote(o, key, "100", NOW)
            await start(cast(Any, o))
            gateway = OfflineGateway(o, SyntheticAccount())
            buys = await posted(o, gateway)
            await tick(o, key, "39", 1)
            for i, order in enumerate(buys):
                await filled(o, order, NOW + MINUTE - len(buys) + i + 1)
            name = "*" if scope == "total" else scope
            for minute in range(2, 18):
                at = NOW + minute * MINUTE
                await quote(o, key, "67", at - 500)
                status = await o.call(dict(type="tick", now_ms=at))
                if at < NOW + episode["start_ms"] - START:
                    assert status["cycles"][name]["since"] == NOW + 2 * MINUTE
                    assert not any(x["signals"] for x in status["cycles"].values())
                else:
                    assert status["cycles"][name]["signals"] == 1
                if minute == 2:
                    (sell,) = await o.call(dict(type="commands"))
                    await gateway.dispatch(sell["id"])
        finally:
            await o.close()

    asyncio.run(run())


def test_out_of_order_markets_preserve_a_hold_but_a_dip_still_vetoes(tmp_path: Path) -> None:
    async def run() -> None:
        c = settings(tmp_path)
        o = Owner(tmp_path / "state", c)
        try:
            gateway = OfflineGateway(o, SyntheticAccount())
            a, b = await two_grids(o, c, gateway)
            for buy in (a, b):
                await filled(o, buy, NOW)
            first = NOW + MINUTE // 2
            for at in (first, NOW + MINUTE):
                await quote(o, a["market"], "700", at)
                await quote(o, b["market"], "700", at - 100)
                status = await o.call(dict(type="tick", now_ms=at))
                assert all(x["since"] == first for x in status["cycles"].values())
            await quote(o, a["market"], "100", NOW + MINUTE + 2000)
            await quote(o, b["market"], "100", NOW + MINUTE + 1500)
            await quote(o, b["market"], "700", NOW + MINUTE + 1700)
            after = await o.call(dict(type="status"))
            assert all(x["since"] is None for x in after["cycles"].values())
            assert after["commands"] == status["commands"]
        finally:
            await o.close()

    asyncio.run(run())


@pytest.mark.parametrize("owns_lots", [False, True])
def test_gap_between_quotes_cannot_hide_behind_frequent_ticks(
    tmp_path: Path, owns_lots: bool
) -> None:
    async def run() -> None:
        c = settings(tmp_path)
        o = Owner(tmp_path / "state", c)
        try:
            key = await prepare(o, c)
            buys = await posted(o, OfflineGateway(o, SyntheticAccount()))
            if owns_lots:
                await filled(o, buys[0], NOW)
            price = "700" if owns_lots else "110"

            async def since(at: int) -> int | None:
                result = await o.call(dict(type="tick", now_ms=at))
                if owns_lots:
                    return cast(int | None, result["cycles"]["*"]["since"])
                rise = result["markets"][0]["mr_rise"]
                return None if rise is None else int(rise["since"])

            at = NOW + 1000
            await quote(o, key, price, at)
            assert await since(at) == at
            assert await since(at + MINUTE) == at
            # The previous book expired before this new one arrived, without
            # an intervening stale tick. Neither confirmation may bridge it.
            restart = at + MINUTE + 1
            await quote(o, key, price, restart)
            assert await since(restart) == restart
            assert await since(restart + MINUTE) == restart
            assert await since(restart + MINUTE + 1) is None
            await quote(o, key, price, restart + MINUTE + 10)
            assert await since(restart + MINUTE + 9) is None  # future quote
        finally:
            await o.close()

    asyncio.run(run())


@pytest.mark.parametrize("fault", ["expired_bid", "expired_reference", "thin_book"])
def test_supervised_lift_depends_on_executable_fresh_inventory(tmp_path: Path, fault: str) -> None:
    async def run() -> None:
        c = supervised.settings(tmp_path)
        c.update(schema="grid-python-runtime-v1", profile=settings(tmp_path)["profile"])
        c["supervision"]["account_age_ms"] = 3 * MINUTE
        o = Owner(tmp_path / "state", c)
        account = PaperAccount(c, "demo")
        gateway = OfflineBatchGateway(o, {"demo": account}, clock=lambda: NOW)
        try:
            books = []
            for symbol in ("A", "B"):
                initial, _, book = supervised.facts(c, asset=symbol)
                if symbol == "B":
                    initial["market"].update(
                        reference_kind="last", buy_price_max_ratio="2", sell_price_min_ratio="0.1"
                    )
                    book["reference"] = dict(kind="last", price="100", timestamp=NOW)
                await o.call(initial)
                await o.call(bars(book["market"]))
                await o.call(book)
                books.append(book)
            rows = [["demo", f"{s}/USDT", s, "USDT", NOW] for s in ("A", "B")]
            await o.call(dict(type="mr_listings", as_of_ms=NOW, rows=rows))
            await supervised.arm(o, await gateway.synchronize())
            await o.call(dict(type="tick", now_ms=NOW))
            buys = await o.call(dict(type="ready_commands"))
            # A's admission checks the mark on B before B evaluates its own tick.
            first = next(x for x in buys if x["market"] == books[1]["market"])
            account.immediate[first["client_id"]] = dict(timestamp=NOW - 1)
            reports = await gateway.dispatch_batch([x["id"] for x in buys])
            assert all(x["outcome"] == "reconciled" for x in reports)
            at = NOW + MINUTE
            held = dict(
                books[1],
                bid="700",
                ask="701",
                bids=[["700", "1"]],
                observed_ms=at - 1,
                reference=dict(kind="last", price="700", timestamp=at - 1),
            )
            flat = dict(books[0], bid="110", ask="111", bids=[["110", "1"]], observed_ms=at)
            await o.call(dict(type="books", events=[flat, held]))
            active = await o.call(dict(type="tick", now_ms=at))
            assert active["markets"][0]["mr_rise"]["since"] == at
            assert active["cycles"]["*"]["since"] == at
            if fault != "expired_bid":
                held["observed_ms"] += MINUTE
                if fault == "thin_book":
                    held["reference"]["timestamp"] += MINUTE
                    held["bids"] = [["700", "0.5"]]
                await o.call(held)
            await o.call(dict(flat, observed_ms=at + MINUTE))
            stale = await o.call(dict(type="tick", now_ms=at + MINUTE))
            assert stale["markets"][0]["mr_rise"] is None
            assert stale["cycles"]["*"]["since"] is None
            assert stale["markets"][1]["valuation_wait"] == "valuation_unavailable"
        finally:
            await gateway.close()
            await account.close()
            await o.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "kind,offset,ttl",
    [
        ("last", 0, MINUTE - 1),
        ("gate_spot_limits", 10000, 4999),
        ("gate_spot_limits", MINUTE - 1000, 999),
    ],
)
@pytest.mark.parametrize("late", [0, 1])
def test_reference_expiry_between_ticks_interrupts_lift_and_both_exit_holds(
    tmp_path: Path, kind: str, offset: int, ttl: int, late: int
) -> None:
    async def run() -> None:
        cfg = lift_profile(tmp_path)
        cfg["venues"][0]["id"] = "gate"
        o = Owner(tmp_path / "state", cfg)
        try:
            gateway = OfflineGateway(o, SyntheticAccount())
            a, b = market(cfg), market(cfg, asset="B")
            a["reference_kind"] = kind
            if kind == "last":
                a.update(buy_price_max_ratio="2", sell_price_min_ratio="0.1")
            for m in (a, b):
                await o.call(dict(type="market", market=m))
                await o.call(bars(m["id"], True))

            async def protected(at: int, bid: str, lag: int = 0) -> None:
                ref = dict(price=bid) if kind == "last" else dict(buy_max="200", sell_min="1")
                await o.call(
                    dict(
                        type="book",
                        market=a["id"],
                        bid=bid,
                        ask=bid,
                        bids=[[bid, "1"]],
                        observed_ms=at,
                        reference=dict(kind=kind, timestamp=at - lag, **ref),
                    )
                )

            await protected(NOW, "100")
            await quote(o, b["id"], "100", NOW)
            await start(cast(Any, o))
            buys = await posted(o, gateway)
            for m in (a, b):
                await filled(o, next(x for x in buys if x["market"] == m["id"]), NOW)
                (sell,) = await o.call(dict(type="commands"))
                await gateway.dispatch(sell["id"])

            # A can lift its BUY tail and SELL. B puts both scopes above target.
            # Only the reference expires. Both books meet the 60-second limit.
            first = NOW + MINUTE + offset
            for at in (first, first + ttl + late):
                await protected(at, "102", lag=1 if at == first else 0)
                await quote(o, b["id"], "700", at)
                status = await o.call(dict(type="tick", now_ms=at))
                expected = at if late else first
                assert (
                    status["markets"][0]["mr_rise"]["since"],
                    status["cycles"]["gate"]["since"],
                    status["cycles"]["*"]["since"],
                ) == (expected, expected, expected)
                assert not status["commands"]
        finally:
            await o.close()

    asyncio.run(run())
