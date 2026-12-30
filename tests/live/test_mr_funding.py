"""One issuer of paper orders, with scarce independent venue wallets."""

from __future__ import annotations

import asyncio
from fractions import Fraction as F
from pathlib import Path
from typing import Any, cast

import pytest

from grid.live.config import ConfigurationError, validate_configuration
from grid.live.mr import HOUR, MINUTE
from grid.live.owner import Owner
from grid.native.connection import OfflineGateway, SyntheticAccount
from tests.live.test_mr_decisions import filled, posted
from tests.live.test_mr_paper import bars, quote, settings
from tests.native.test_runtime import NOW, market, start
from tests.research.test_leader_prepost import _result
from tests.research.test_research_sweep_gap_policy import engine as engine
from tests.research.test_research_sweep_gap_policy import source
from tests.research.test_sweep_limit_orders import trades
from tests.research.test_sweep_mr_ladder import _plan
from tests.research.test_sweep_mr_windows import _windows
from tests.research.test_sweep_portfolio_selection import feature_file, observation

type Row = dict[str, Any]


@pytest.mark.parametrize(
    "overrides",
    [dict(spacing="ranked", max_step_pct=50), dict(spacing="ranked"), dict(wick_signal="up")],
)
def test_research_profiles_do_not_silently_fall_back(tmp_path: Path, overrides: Row) -> None:
    c = settings(tmp_path)
    c["profile"]["configuration"]["mr_v1"].update(overrides)
    with pytest.raises(ConfigurationError, match="unsupported MR paper"):
        validate_configuration(c)


@pytest.mark.parametrize("when", ["review", "restart", "after_sell"])
def test_last_free_grid_goes_to_best_eligible_market(tmp_path: Path, when: str) -> None:
    async def run() -> None:
        c = settings(tmp_path)
        c["venues"][0]["allocated_usdt"] = "3000"
        a, b = (market(c, asset=x)["id"] for x in ("A", "B"))
        owner = Owner(tmp_path / "paper", c)
        try:
            for symbol in ("A", "B"):
                m = market(c, asset=symbol)
                await owner.call(dict(type="market", market=m))
                await owner.call(bars(m["id"], spikes=m["id"] == a))
                if when == "review" or (when == "after_sell" and m["id"] == a):
                    await quote(owner, m["id"], "100", NOW)
            await start(cast(Any, owner))
            status = await owner.call(dict(type="status"))
            assert [r["mr_rank"] for r in status["markets"]] == [2, 1]
            if when == "restart":
                assert not await owner.call(dict(type="commands"))
                await owner.close()
                owner = Owner(tmp_path / "paper", c)
                restored = await owner.call(dict(type="status"))
                assert restored["recovery_hold"] and restored["markets"] == status["markets"]
                for key in (a, b):
                    await quote(owner, key, "100", NOW)
                await start(cast(Any, owner))
            elif when == "after_sell":
                # Only A had a quote. B is now eligible but must wait for
                # the old A grid's cancellation before it can use the funds.
                gateway = OfflineGateway(owner, SyntheticAccount())
                buys = await posted(owner, gateway)
                assert {o["market"] for o in buys} == {a}
                await filled(owner, buys[0], NOW)
                (sell,) = await owner.call(dict(type="commands"))
                assert sell["side"] == "sell"
                await gateway.dispatch(sell["id"])
                await quote(owner, b, "100", NOW + MINUTE)
                await quote(owner, a, "110", NOW + MINUTE)
                await owner.call(dict(type="tick", now_ms=NOW + MINUTE))
                await filled(owner, sell, NOW + MINUTE)
                cancels = await owner.call(dict(type="commands"))
                assert len(cancels) == len(buys) - 1
                for cancel in cancels:
                    assert cancel["kind"] == "Cancel"
                    await gateway.dispatch(cancel["id"])
                # A must not jump the queue on the final acknowledgement.
                assert not await owner.call(dict(type="commands"))
                await owner.call(dict(type="tick", now_ms=NOW + MINUTE))
            queued = await owner.call(dict(type="commands"))
            assert len(queued) == 22 and {o["market"] for o in queued} == {b}
            state = await owner.call(dict(type="status"))
            assert state["markets"][0]["reserved_quote"] == "0"
            assert F(state["markets"][1]["reserved_quote"]) > 2500
            assert all(F(v) >= 0 for v in state["funds"].values())
        finally:
            await owner.close()

    asyncio.run(run())


def test_review_reorders_waiting_members_without_changing_top(tmp_path: Path) -> None:
    async def run() -> None:
        c = settings(tmp_path)
        c["venues"][0]["allocated_usdt"] = "3000"
        owner = Owner(tmp_path / "paper", c)
        try:
            for asset in ("A", "B"):
                m = market(c, asset=asset)
                await owner.call(dict(type="market", market=m))
                await owner.call(bars(m["id"]))
            await start(cast(Any, owner))
            before = await owner.call(dict(type="status"))
            assert [r["mr_rank"] for r in before["markets"]] == [2, 1]
            assert not before["commands"]  # No current books.
            for pair in before["markets"]:
                key = pair["market"]
                data = bars(key, spikes=key == "v00:B/USDT")
                for row in data["rows"]:
                    row[0] += HOUR
                await owner.call(dict(data, observed_ms=NOW + HOUR))
                await quote(owner, key, "100", NOW + HOUR)
            after = await owner.call(dict(type="tick", now_ms=NOW + HOUR))
            assert [r["mr_rank"] for r in after["markets"]] == [1, 2]
            assert {o["market"] for o in after["commands"].values()} == {"v00:A/USDT"}
        finally:
            await owner.close()

    asyncio.run(run())


def test_hash_breaks_same_asset_ties_and_wallets_stay_separate(tmp_path: Path) -> None:
    async def run() -> None:
        c = settings(tmp_path, 2)
        c["venues"][0]["allocated_usdt"] = "3000"
        c["venues"][1]["allocated_usdt"] = "200"
        owner = Owner(tmp_path / "paper", c)
        try:
            for venue, symbol in ((0, "A"), (1, "A"), (0, "B")):
                m = market(c, venue, symbol)
                await owner.call(dict(type="market", market=m))
                await owner.call(bars(m["id"]))
                await quote(owner, m["id"], "100", NOW)
            await start(cast(Any, owner))
            state = await owner.call(dict(type="status"))
            # SHA256(v01:A/USDT) starts with 8b, SHA256(v00:A/USDT) with d3.
            selected = {r["market"] for r in state["markets"] if r["selected"]}
            assert selected == {"v01:A/USDT", "v00:B/USDT"}
            assert {o["market"] for o in await owner.call(dict(type="commands"))} == {"v00:B/USDT"}
            assert state["funds"]["v01:" + c["venues"][1]["account"]] == "200"
        finally:
            await owner.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("minimum_b", "spikes_b", "minimum_c", "winner"),
    [
        ("85", False, "85", "C"),  # Lower digest.
        ("80", False, "85", "B"),  # Cheaper ladder.
        ("80", True, "85", "C"),  # Higher post-penalty score.
        ("80", True, "150", "B"),  # C ranks first but cannot be fully funded.
    ],
)
def test_ranked_funding_matches_cpp(
    engine: Path, tmp_path: Path, minimum_b: str, spikes_b: bool, minimum_c: str, winner: str
) -> None:
    """Same raw score. Penalized score outranks cost, which outranks SHA256."""
    c = settings(tmp_path)
    c["venues"][0].update(id="gate", allocated_usdt="3000")
    cfg = c["profile"]["configuration"]
    markets = [market(c, asset=x) for x in ("B", "C")]
    markets[0]["rules"]["min_cost"] = minimum_b
    markets[1]["rules"]["min_cost"] = minimum_c
    archives = [
        dict(source(tmp_path / "prices", "gate", m["base"], [100, 20]), rules=m["rules"])
        for m in markets
    ]
    plan = _plan(tmp_path, archives, **cfg["mr_v1"])
    policy = dict(cfg, venue_funding_v1={"gate": "3000"}, tp_freshness_v1="last_known_capped")
    plan.update(
        configurations=[policy],
        wide_control_risk_v1=True,
        selection_features=feature_file(
            tmp_path / "prior.bin", archives, {m["id"]: [observation(0.2)] for m in markets}
        ),
    )
    _windows(tmp_path, plan, {markets[0]["id"]: bytes([4 if spikes_b else 0])}, bytes(2 * 24 * 16))
    _result(engine, plan, tmp_path / "full")
    crossed = trades(tmp_path / "full")
    assert {t["source_id"] for t in crossed} == {f"gate:{winner}/USDT"}

    async def paper() -> list[Row]:
        owner = Owner(tmp_path / "paper", c)
        try:
            for m in reversed(markets):
                await owner.call(dict(type="market", market=m))
                await owner.call(bars(m["id"], spikes=spikes_b and m["base"] == "B"))
                await quote(owner, m["id"], "100", NOW)
            await start(cast(Any, owner))
            return cast(list[Row], await owner.call(dict(type="commands")))
        finally:
            await owner.close()

    assert [(o["market"], F(o["price"]), F(o["amount"])) for o in asyncio.run(paper())] == [
        (t["source_id"], F(t["price"]), F(t["quantity"])) for t in crossed
    ]
