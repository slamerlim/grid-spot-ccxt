"""Listing-based BUY spacing with the unpenalized 90-day protected score."""

import asyncio
import struct
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from grid.live.config import ConfigurationError, PairPolicy, validate_configuration
from grid.live.minute_feed import MinuteFeed
from grid.live.mr import HOUR, QUARTER, cycle_inputs
from grid.live.owner import Owner
from tests.live.test_config import rules
from tests.live.test_engine import Run, context, places
from tests.live.test_mr_buy_only import comparison
from tests.live.test_mr_paper import bars
from tests.native.test_runtime import NOW, market
from tests.research.test_leader_prepost import _result
from tests.research.test_research_sweep_gap_policy import engine as engine
from tests.research.test_research_sweep_gap_policy import source
from tests.research.test_stability_ladder import fills
from tests.research.test_sweep_mr_ranked_funding import _funded
from tests.research.test_sweep_mr_windows import _windows


def listing_profile(path: Path, spacing: str = "narrow9", tp: int = 8) -> dict[str, Any]:
    cfg = comparison(path, "F03")
    row = cfg["profile"]["configuration"]
    row["tp_pct"] = str(tp)
    mr = row["mr_v1"]
    mr.update(spacing=spacing, lift_open_grid=True)
    for key in ("wick_rank", "wick_signal", "wick_days"):
        del mr[key]
    return cfg


def test_listing_profile_accepts_only_explicit_usdt_control(tmp_path: Path) -> None:
    cfg = listing_profile(tmp_path)
    assert MinuteFeed(cfg, lambda: NOW, ()).window == 90 * 24 * HOUR + QUARTER
    for bad in (
        dict(wick_days=60),
        dict(wick_rank=False),
        dict(wick_signal="none"),
        dict(sigma_days=7),
        dict(spacing="ranked"),
        dict(local_tp="step"),
    ):
        cfg = listing_profile(tmp_path)
        cfg["profile"]["configuration"]["mr_v1"].update(bad)
        with pytest.raises(ConfigurationError):
            validate_configuration(cfg)
    cfg = listing_profile(tmp_path)
    options = cfg["profile"]["strategy_plan_options"]
    del options["usdt_listings_v1"]
    del options["listing_days_v1"]
    with pytest.raises(ConfigurationError):
        validate_configuration(cfg)
    options["all_quote_listings_v1"] = True
    with pytest.raises(ConfigurationError, match="only USDT"):
        validate_configuration(cfg)


@pytest.mark.parametrize("legacy", [True, False])
def test_repeated_shadows_change_only_historical_rank(tmp_path: Path, legacy: bool) -> None:
    async def check() -> None:
        cfg = listing_profile(tmp_path, "narrow")
        row = cfg["profile"]["configuration"]
        row["portfolio_selection_v1"]["top_k"] = 1
        if legacy:
            row["mr_v1"].update(wick_rank=True, wick_signal="either", wick_days=60)
        owner = Owner(tmp_path / "state", cfg)
        try:
            listings = []
            for asset, offset in (("AAA", 0), ("BBB", 20)):
                m = market(cfg, asset=asset)
                await owner.call(dict(type="market", market=m))
                # AAA has slightly higher close volatility and two upper shadows.
                await owner.call(bars(m["id"], asset == "AAA", offset))
                listings.append([m["venue"], m["symbol"], asset, "USDT", NOW])
            if not legacy:
                assert (await owner.call(dict(type="rank", now_ms=NOW)))["selected_count"] == 0
            await owner.call(dict(type="mr_listings", rows=listings, as_of_ms=NOW))
            rank = dict(type="rank", now_ms=NOW)
            rows = (await owner.call(rank))["markets"]
            assert [r["selected"] for r in rows] == [not legacy, legacy]
            assert rows[0]["mr_next"] == (
                dict(step=4, paths=1, wick_flags=2) if legacy else dict(step=4, paths=1)
            )
            await owner.close()
            owner = Owner(tmp_path / "state", cfg)
            assert (await owner.call(rank))["markets"] == rows
        finally:
            await owner.close()

    asyncio.run(check())


@pytest.mark.parametrize("spacing,ceiling", [("narrow", 4), ("narrow9", 9)])
@pytest.mark.parametrize("tp", [6, 8])
def test_unpenalized_choice_grid_and_sell_match_cpp(
    tmp_path: Path, engine: Path, spacing: str, ceiling: int, tp: int
) -> None:
    row = validate_configuration(listing_profile(tmp_path, spacing, tp))["profile"]["configuration"]
    policy = PairPolicy(row)
    mr = row["mr_v1"]
    for paths in range(1, 8):
        step = cycle_inputs(mr, paths, 0)["step"]
        assert step == max(3, ceiling + 1 - paths)
        assert policy.with_step(step).tp_factor == 1 + Fraction(tp, 100)

    # The 7-day score and a penalty on AAA would both favour BBB.
    scores = {"AAA": [0.2], "BBB": [0.5]}
    markets = [source(tmp_path / "prices", "gate", k, [100, 99 - ceiling, 120]) for k in scores]
    plan = _funded(tmp_path, markets, scores, half=False)
    cpp = plan["configurations"][0]
    cpp.update(mr_v1=mr, tp_pct=str(tp), venue_funding_v1={"gate": "10000"})
    cpp["portfolio_selection_v1"]["top_k"] = 1
    sigmas = b"".join(struct.pack("<dd", 0.1, x) * 24 for x in (0.9, 0.7))
    _windows(tmp_path, plan, {markets[0]["id"]: bytes([63])}, sigmas)
    _result(engine, plan, tmp_path / "full")
    buy, sell = fills(tmp_path / "full")
    assert buy["source_id"] == sell["source_id"] == markets[0]["id"]
    ctx = context()
    ctx.profile = policy
    ctx.rules = rules(min_cost="0")
    run = Run(ctx, start=False)
    run.state["mr_next"] = cycle_inputs(mr, 1, 0)
    head = places(run.event("start"), "buy")[0]
    assert Fraction(head["price"]) == Fraction(buy["price"]) == 100 - ceiling
    run.acknowledge_buys()
    assert run.fill(head["id"], "first").accepted
    target = Fraction(100 - ceiling) * (1 + Fraction(tp, 100))
    assert Fraction(run.sells()[0]["price"]) == Fraction(sell["price"]) == target
