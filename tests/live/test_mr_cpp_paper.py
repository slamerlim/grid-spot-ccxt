"""Compare complete paper ladders to orders crossed in an actual offline MR sweep."""

from __future__ import annotations

import asyncio
import hashlib
from fractions import Fraction as F
from pathlib import Path
from typing import Any, cast

import pytest

from grid.live.mr import MINUTE
from grid.live.owner import Owner
from grid.native.connection import OfflineGateway, SyntheticAccount
from tests.live.test_mr_paper import bars, prepare, quote, settings, tick
from tests.native.test_runtime import NOW, fill, market, observation, start
from tests.research.test_leader_prepost import _result
from tests.research.test_research_sweep_gap_policy import engine as engine
from tests.research.test_research_sweep_gap_policy import source
from tests.research.test_sweep_limit_orders import trades
from tests.research.test_sweep_mr_ladder import _plan
from tests.research.test_sweep_mr_spacing import _flags
from tests.research.test_sweep_portfolio_selection import feature_file
from tests.research.test_sweep_portfolio_selection import observation as feature_observation

type Row = dict[str, Any]


async def pending(owner: Owner) -> list[Row]:
    return sorted(await owner.call({"type": "commands"}), key=lambda x: int(x["id"]))


def _reference(
    engine: Path, tmp_path: Path, c: Row, m: Row, prices: list[int], pairs: int = 1
) -> Row:
    cfg = c["profile"]["configuration"]
    # The final synthetic gap crosses every previously posted BUY in C++.
    # Python never sees the gap. Compare orders decided before that observation.
    archived = source(tmp_path / "prices", m["venue"], m["base"], [*prices, 20])
    archived["rules"] = m["rules"]
    plan = _plan(tmp_path, [archived], **cfg["mr_v1"])
    # Only one tradable USDT pair, all quotes fresh. The
    # invented feature fixture isolates the grid from ranking and stale marks.
    plan.update(
        configurations=[
            dict(
                cfg,
                venue_funding_v1={"gate": c["venues"][0]["allocated_usdt"]},
                tp_freshness_v1="last_known_capped",
            )
        ],
        wide_control_risk_v1=True,
        selection_features=feature_file(
            tmp_path / "prior.bin", [archived], {m["id"]: [feature_observation(0.2, pairs=pairs)]}
        ),
    )
    _flags(tmp_path, plan, {m["id"]: bytes([4])})
    path = Path(plan.pop("wick_features_v1")["path"])
    payload = b"GRIDWIN1" + path.read_bytes()[8:] + bytes(24 * 16)
    path.write_bytes(payload)
    plan["windows_features_v1"] = dict(path=str(path), sha256=hashlib.sha256(payload).hexdigest())
    result = _result(engine, plan, tmp_path / "full")
    return result


@pytest.mark.parametrize("depth", [30, 45, 60])
@pytest.mark.parametrize(
    "spacing,step",
    [
        ("narrow", 4),
        ("narrow5", 5),
        ("narrow6", 6),
        ("narrow7", 7),
        ("medium", 8),
        ("narrow9", 9),
        ("narrow10", 10),
    ],
)
def test_mr_step_and_depth_match_cpp(
    engine: Path, tmp_path: Path, depth: int, spacing: str, step: int
) -> None:
    """One listing. Compare every funded limit before the synthetic fall."""
    c = settings(tmp_path)
    c["venues"][0]["id"] = "gate"
    cfg = c["profile"]["configuration"]
    cfg["grid_depth_pct"] = str(depth)
    cfg["mr_v1"]["spacing"] = spacing
    _reference(engine, tmp_path, c, market(c), [100])
    expected = trades(tmp_path / "full")

    async def paper() -> list[Row]:
        owner = Owner(tmp_path / "paper", c)
        try:
            await prepare(owner, c)
            return await pending(owner)
        finally:
            await owner.close()

    orders = asyncio.run(paper())
    assert [(x["side"].upper(), F(x["price"]), F(x["amount"])) for x in orders] == [
        (x["side"], F(x["price"]), F(x["quantity"])) for x in expected
    ]
    assert F(orders[0]["price"]) == 100 - step
    assert all(x["side"] == "buy" and F(x["price"]) >= 100 - depth for x in orders)


@pytest.mark.parametrize(
    ("scenario", "prices", "head", "variant"),
    [
        (scenario, prices, head, None)
        for scenario, prices, head in [
            ("entry", [100], "96"),
            ("listings", [100], "97"),
            ("early", [100, 110, 104, 120, 120, 120], "96"),
            ("veto", [100, 110, 100, 110, 110, 110, 110], "96"),
            ("raise", [100, 110, 104, 120, 120, 120, 120, 120], "99.84"),
            ("sale", [100, 95, 110, 110], "99.53"),
        ]
    ]
    + [
        pytest.param(
            "sale",
            [100, 93, 110, 110],
            step_head if local == "step" else recover_head,
            (spacing, local, cap),
            id=f"{spacing}-{local}-cap{int(cap)}",
        )
        for spacing, step_head, recover_head in (
            ("narrow", "95.84", "96"),
            ("narrow5", "94.76", "95"),
            ("narrow6", "93.66", "94"),
        )
        for local in ("step", "recover")
        for cap in (False, True)
    ],
)
def test_mr_orders_match_cpp(
    engine: Path,
    tmp_path: Path,
    scenario: str,
    prices: list[int],
    head: str,
    variant: tuple[str, str, bool] | None,
) -> None:
    c = settings(tmp_path)
    c["venues"][0]["id"] = "gate"
    m = market(c)
    cfg = c["profile"]["configuration"]
    if variant:
        spacing, local, cap = variant
        cfg["mr_v1"].update(local_tp=local, spacing=spacing)
        if cap:
            cfg["mr_v1"]["cap_reentry"] = True
    result = _reference(engine, tmp_path, c, m, prices, 2 if scenario == "listings" else 1)
    assert result["grid_uplifts_v1"]["raised"] == int(scenario == "raise")
    recorded = trades(tmp_path / "full")

    async def paper() -> list[Row]:
        owner = Owner(tmp_path / "paper", c)
        try:
            if scenario == "listings":
                await owner.call(
                    dict(
                        type="mr_listings",
                        as_of_ms=NOW,
                        rows=[
                            ["gate", "A/USDT", "A", "USDT", NOW],
                            ["gate", "B/A", "B", "A", NOW],
                        ],
                    )
                )
            key = await prepare(owner, c)
            initial = await pending(owner)
            if scenario in ("entry", "listings"):
                return initial
            assert (
                F(initial[0]["price"])
                == {"narrow": 96, "narrow5": 95, "narrow6": 94}[cfg["mr_v1"]["spacing"]]
            )
            gateway = OfflineGateway(owner, SyntheticAccount())
            for buy in initial:
                await gateway.dispatch(buy["id"])
            closed = []
            if scenario in ("early", "veto", "raise"):
                end = 6 if scenario == "early" else 7
                for minute, price in enumerate(prices[1:end], 1):
                    if scenario == "veto" and minute == 2:
                        # During the pullback only a quote arrives on the Python side.
                        await quote(owner, key, str(price), NOW + minute * MINUTE)
                        continue
                    status = await tick(owner, key, str(price), minute)
                    if minute < 6:
                        assert not await pending(owner)
                if scenario in ("early", "veto"):
                    assert not await pending(owner)
                    return initial
                assert status["markets"][0]["mr_replace"] == "104"
            else:
                order = initial[0]
                for minute, price in enumerate(prices[1:-1], 1):
                    await tick(owner, key, str(price), minute)
                    if minute == 2:
                        (order,) = await pending(owner)
                        assert order["side"] == "sell"
                        await gateway.dispatch(order["id"])
                    await owner.call(
                        observation(
                            order,
                            status="closed",
                            filled=order["amount"],
                            trades=[fill(order, order["side"], NOW + minute * MINUTE)],
                        )
                    )
                    closed.append(order)
            cancels = await pending(owner)
            assert len(cancels) == len(initial) - (scenario == "sale")
            for cancel in cancels:
                assert cancel["kind"] == "Cancel"
                await gateway.dispatch(cancel["id"])
            await tick(owner, key, str(prices[-1]), len(prices) - 1)
            return closed + await pending(owner)
        finally:
            await owner.close()

    actual = asyncio.run(paper())
    assert [(x["side"].upper(), F(x["price"]), F(x["amount"])) for x in actual] == [
        (x["side"], F(x["price"]), F(x["quantity"])) for x in recorded
    ]
    ladder = actual[2:] if scenario == "sale" else actual
    assert F(ladder[0]["price"]) == F(head)
    assert all(x["side"] == "buy" for x in ladder)


@pytest.mark.parametrize("scope,cap", [("total", True), ("gate", True), ("total", False)])
def test_matched_post_exit_ladder(engine: Path, tmp_path: Path, scope: str, cap: bool) -> None:
    from tests.live.test_mr_decisions import filled, posted

    c = settings(tmp_path)
    c["venues"][0].update(id="gate", allocated_usdt="1600")
    m = market(c)
    m["rules"]["min_cost"] = "1"
    cfg = c["profile"]["configuration"]
    cfg["mr_v1"].update(local_tp="step")
    if cap:
        cfg["mr_v1"]["cap_reentry"] = True
    cfg["global_tp_pct" if scope == "total" else "exchange_tp_pct"] = "2"
    prices = [100, 39] + [67] * 17 + [80, 80]
    result = _reference(engine, tmp_path, c, m, prices)
    (episode,) = result["aggregate_cycles"]["tp_exit_episodes_v1"]
    assert episode["scope"] == scope
    recorded = trades(tmp_path / "full")

    async def paper() -> list[Row]:
        o = Owner(tmp_path / "paper", c)
        try:
            key = m["id"]
            await o.call(dict(type="market", market=m))
            await o.call(bars(key, True))
            await quote(o, key, "100", NOW)
            await start(cast(Any, o))
            gateway = OfflineGateway(o, SyntheticAccount())
            buys = await posted(o, gateway)
            assert len(buys) == 22
            await tick(o, key, "39", 1)
            for i, order in enumerate(buys):
                await filled(o, order, NOW + MINUTE - len(buys) + i + 1)
            for minute in range(2, 19):
                status = await tick(o, key, "67", minute)
                if minute in (2, 17):
                    (cmd,) = await pending(o)
                    assert cmd["kind"] == ("PlaceLimit" if minute == 2 else "Cancel")
                    await gateway.dispatch(cmd["id"])
            assert status["cycles"]["*" if scope == "total" else scope]["signals"] == 1
            (sell,) = await pending(o)
            assert sell["price"] == "67" and sell["amount"] == "22"
            await gateway.dispatch(sell["id"])
            # The fill is reported while the replacement cancellation is pending.
            await tick(o, key, "80", 19)
            await filled(o, sell, NOW + 19 * MINUTE)
            await tick(o, key, "80", 20)
            return buys + [sell] + await pending(o)
        finally:
            await o.close()

    actual = asyncio.run(paper())
    assert actual[23]["price"] == ("64.32" if cap else "76.8")
    assert [(x["side"].upper(), F(x["price"]), F(x["amount"])) for x in actual] == [
        (x["side"], F(x["price"]), F(x["quantity"])) for x in recorded
    ]
