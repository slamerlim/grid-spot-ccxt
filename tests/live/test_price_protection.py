"""Price bands gate reservation, depth valuation, durable attempts and replacement."""

import asyncio
from pathlib import Path
from typing import Any, cast

import pytest

from grid.live import engine
from grid.live.config import number
from grid.live.owner import LiveError, Owner
from grid.live.runtime import _liquidation
from tests.live.test_engine import Run
from tests.native.test_runtime import NOW, config, fill, market, observation, seed, start

type Row = dict[str, Any]


def profile(tmp_path: Path, venue: str) -> tuple[Row, Row]:
    cfg = config(tmp_path)
    cfg["venues"][0]["id"] = venue
    row = dict(market(cfg), reference_kind=venue + "_spot_limits", readiness="ready")
    if venue == "kucoin":
        row["price_limit_rate"] = "0.1"
    else:
        row["paper_min_cost_assumption"] = "okx_non_rpi"
    return cfg, row


def book(venue: str, stamp: int = NOW, buy: str = "150", sell: str = "50") -> Row:
    return dict(
        type="book",
        market=venue + ":A/USDT",
        observed_ms=NOW,
        bid="100",
        ask="100.01",
        bids=[["100", "1"], ["90", "1"], ["89.99", "3"]],
        asks=[["100.01", "1"], ["110.01", "1"], ["110.02", "3"]],
        reference=dict(kind=venue + "_spot_limits", timestamp=stamp, buy_max=buy, sell_min=sell),
    )


@pytest.mark.parametrize("venue", ["kucoin", "okx"])
def test_full_grid_and_protective_sell_wait_for_bounds(tmp_path: Path, venue: str) -> None:
    cfg, row = profile(tmp_path, venue)
    ctx = engine.make_context(row, cfg)
    ctx.now_ms = NOW
    for update in (book(venue, buy="99.99"), book(venue, NOW - ctx.max_source_age_ms - 1), {}):
        data = book(venue)
        data.pop("reference")
        ctx.set_book(update or data)
        run = Run(ctx, start=False)
        result = run.event("start")
        assert not result.commands and not result.state["orders"]
    ctx.set_book(book(venue, buy="100", sell="100"))
    run = Run(ctx)
    run.acknowledge_buys()
    ctx.set_book(book(venue, sell="140"))
    assert not run.fill(1, "first").commands and not run.sells()
    ctx.set_book(book(venue))
    run.reconcile()
    previous = run.sells()[0]["id"]
    run.report(previous)
    ctx.set_book(book(venue, sell="140"))
    assert not run.fill(2, "second").commands and not run.order(previous)["cancel_requested"]
    ctx.set_book(book(venue))
    assert [c["type"] for c in run.reconcile().commands] == ["Cancel"]


def test_kucoin_passive_vs_immediately_executable_depth(tmp_path: Path) -> None:
    cfg, row = profile(tmp_path, "kucoin")
    ctx = engine.make_context(row, cfg)
    ctx.now_ms = NOW
    ctx.set_book(book("kucoin"))
    ctx.validate_limit(number(45), number(3), True)
    ctx.validate_limit(number(145), number(3), False)
    for buy, boundary, outside in ((True, "110.01", "110.02"), (False, "90", "89.99")):
        ctx.validate_limit(number(boundary), number(3), buy)
        ctx.validate_limit(number(outside), number(2), buy)
        with pytest.raises(engine.EngineError, match="depth protection"):
            ctx.validate_limit(number(outside), number(3), buy)
    assert _liquidation(ctx, number(2), number(0)) == (number(190), number(90))
    assert _liquidation(ctx, number(1), number(0), average=True) == (number(100), number(100))
    assert _liquidation(ctx, number(2), number(0), average=True) == (number(95), number(90))
    assert _liquidation(ctx, number(3), number(0)) is None
    ctx.set_book(dict(book("kucoin"), asks=[["100.01", "1"]]))
    with pytest.raises(engine.EngineError, match="incomplete"):
        ctx.validate_limit(number("120"), number(3), True)
    ctx.set_book(book("kucoin", sell="90.01"))
    assert _liquidation(ctx, number(2), number(0)) is None
    assert _liquidation(ctx, number(2), number(0), average=True) is None


@pytest.mark.parametrize("venue", ["kucoin", "okx"])
@pytest.mark.parametrize("side", ["buy", "sell"])
def test_recheck_between_attempt_and_send(tmp_path: Path, venue: str, side: str) -> None:
    async def run() -> None:
        cfg, row = profile(tmp_path, venue)
        owner = Owner(tmp_path / "state", cfg)
        try:
            await seed(cast(Any, owner), row)
            await owner.call(book(venue, NOW - 5))
            await start(cast(Any, owner))
            ready = await owner.call(dict(type="commands"))
            assert len(ready) == 18
            cmd = ready[0]
            if side == "sell":
                await owner.call(dict(type="attempt", id=cmd["id"]))
                await owner.call(
                    observation(
                        cmd, status="closed", filled=cmd["amount"], trades=[fill(cmd, "exec", NOW)]
                    )
                )
                cmd = next(
                    c for c in await owner.call(dict(type="commands")) if c["side"] == "sell"
                )
            await owner.call(dict(type="attempt", id=cmd["id"]))
            check = dict(type="send_check", id=cmd["id"])
            assert (await owner.call(check))["allowed"]
            change = (
                book(venue, NOW - 4, buy="98")
                if side == "buy"
                else book(venue, NOW - 4, sell="140")
            )
            await owner.call(change)
            assert not (await owner.call(check))["allowed"]
            # Conflicting equal-time data is not permission to trade.
            await owner.call(book(venue, NOW - 4))
            assert not (await owner.call(check))["allowed"]
            await owner.call(book(venue, NOW - 4))
            assert not (await owner.call(check))["allowed"]
            await owner.call(book(venue, NOW - 3))
            assert (await owner.call(check))["allowed"]
            await owner.call(book(venue, NOW - 6))
            assert not (await owner.call(check))["allowed"]
            await owner.call(book(venue, NOW))
            status = (await owner.call(dict(type="status")))["markets"][0]
            assert status["reference_kind"] == row["reference_kind"]
            assert status["reference_ms"] == NOW
            assert status["rule_readiness"] == "ready"
            if venue == "okx":
                assert status["paper_min_cost_assumption"] == "okx_non_rpi"
            else:
                assert status["price_limit_rate"] == "0.1"
        finally:
            await owner.close()
        restored = Owner(tmp_path / "state", cfg)
        try:
            status = await restored.call(dict(type="status"))
            assert status["recovery_hold"]
            assert not (await restored.call(check))["allowed"]
            assert status["markets"][0]["reference_kind"] == row["reference_kind"]
        finally:
            await restored.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "change",
    [
        dict(sell_min="151"),
        dict(buy_max=0),
        dict(timestamp=NOW + 1),
        dict(timestamp=True),
        dict(price="100"),
        dict(kind="okx_spot_limits"),
    ],
)
def test_invalid_or_cross_venue_reference_never_authorizes(tmp_path: Path, change: Row) -> None:
    async def run() -> None:
        cfg, row = profile(tmp_path, "kucoin")
        owner = Owner(tmp_path / "state", cfg)
        try:
            await seed(cast(Any, owner), row)
            quote = book("kucoin")
            quote["reference"].update(change)
            with pytest.raises(LiveError):
                await owner.call(quote)
        finally:
            await owner.close()

    asyncio.run(run())
