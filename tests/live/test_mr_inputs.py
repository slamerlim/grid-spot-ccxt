"""MR observation sources through the paper supervisor and binary replay."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from grid.live.__main__ import run
from grid.live.config import ConfigurationError, load_configuration, validate_configuration
from grid.live.mr import HOUR, MINUTE
from grid.live.owner import LiveError, Owner
from grid.live.store import encode
from grid.live.supervisor import PaperSupervisor
from tests.live.test_mr_paper import bars, prepare, settings, tick
from tests.live.test_supervision import facts, service
from tests.native.test_runtime import NOW, market

type Row = dict[str, Any]


def snapshot(venue: str, at: int = NOW) -> Row:
    return dict(
        type="mr_listings",
        as_of_ms=at,
        rows=[
            [venue, "A/USDT", "A", "USDT", at],
            [venue, "B/A", "B", "A", at],
        ],
    )


def supervised() -> Row:
    cfg = load_configuration(Path("research/python_mr_paper.example.json"))
    cfg["venues"] = [
        dict(cfg["venues"][0], id="demo", allocated_usdt="10000", requests_per_second=100000)
    ]
    return cfg


def test_only_the_mr_usdt_thirty_day_policy_is_admitted(tmp_path: Path) -> None:
    cfg = settings(tmp_path)
    options = cfg["profile"]["strategy_plan_options"]
    for extra in (
        {"listing_days_v1": 30},
        {"usdt_listings_v1": False},
        {"usdt_listings_v1": 1},
        {"usdt_listings_v1": True, "listing_days_v1": 7},
        {"usdt_listings_v1": True, "listing_days_v1": 90},
        {"usdt_listings_v1": True, "listing_days_v1": 30.0},
        {"usdt_listings_v1": True, "all_quote_listings_v1": True},
    ):
        cfg["profile"]["strategy_plan_options"] = options | extra
        with pytest.raises(ConfigurationError, match="strategy plan"):
            validate_configuration(cfg)
    cfg["profile"]["strategy_plan_options"] = dict(options, usdt_listings_v1=True)
    validate_configuration(cfg)
    p12 = load_configuration(Path("research/python_paper.example.json"))
    p12["profile"]["strategy_plan_options"]["usdt_listings_v1"] = True
    with pytest.raises(ConfigurationError, match="strategy plan"):
        validate_configuration(p12)


@pytest.mark.parametrize(("usdt_only", "paths", "step"), [(False, 2, 3), (True, 1, 4)])
def test_supervised_mr_waits_for_listings_and_keeps_step_after_restart(
    tmp_path: Path, usdt_only: bool, paths: int, step: int
) -> None:
    async def exercise() -> None:
        cfg = supervised()
        if usdt_only:
            cfg["profile"]["strategy_plan_options"].update(
                usdt_listings_v1=True, listing_days_v1=30
            )
        s = await service(tmp_path, cfg)
        try:
            row, hourly, book = facts(cfg, asset="A")
            stream = bars(book["market"], True)
            await s.feed([row, stream, book])
            await s.control("resume", "test", "offline", confirmed=True)
            result = await s.step()
            assert result["markets"][0]["waiting"] == "listings"
            assert result["working_orders"] == 0
            for event in (hourly, snapshot("demo", NOW + HOUR)):
                with pytest.raises(ValueError):
                    await s.feed([event])
            await s.feed([snapshot("demo")])
            result = await s.step()
            (pair,) = result["markets"]
            assert pair["mr_cycle"] == {"step": step, "paths": paths, "wick_flags": 2}
            assert result["confirmed_open_orders"] > 0
            assert result["working_orders"] == result["confirmed_open_orders"]
            assert max(float(o["price"]) for o in s.accounts["demo"].orders.values()) == 100 - step
        finally:
            await s.close()
        s = await service(tmp_path, cfg)
        try:
            assert s.status["listing_hour"] == NOW
            assert s.status["markets"][0]["mr_cycle"] == pair["mr_cycle"]
            assert s.status["confirmed_open_orders"] == result["confirmed_open_orders"]
        finally:
            await s.close()

    asyncio.run(exercise())


def test_replay_listing_frame_is_causal_and_expires(tmp_path: Path) -> None:
    cfg = settings(tmp_path)
    path, events = tmp_path / "paper.json", tmp_path / "input.bin"
    path.write_text(json.dumps(cfg))
    m = market(cfg)
    frame = snapshot(m["venue"])
    payload = [dict(type="market", market=m), bars(m["id"]), frame, dict(type="rank", now_ms=NOW)]
    events.write_bytes(encode(payload))
    args = argparse.Namespace(
        operation="replay", state=tmp_path / "state", config=path, events=events
    )
    status = asyncio.run(run(args))
    assert status["selected_count"] == 1
    assert status["markets"][0]["mr_next"]["step"] == 3

    async def exercise() -> None:
        owner = Owner(args.state, cfg)
        try:
            assert (await owner.call(dict(type="rank", now_ms=NOW)))["selected_count"] == 1
            stream = bars(m["id"])
            for row in stream["rows"]:
                row[0] += HOUR
            stream["observed_ms"] += HOUR
            await owner.call(stream)
            stale = await owner.call(dict(type="rank", now_ms=NOW + HOUR))
            assert stale["selected_count"] == 0 and stale["markets"][0]["waiting"] == "listings"
            assert stale["markets"][0]["mr_next"] is None
            await owner.call(snapshot(m["venue"], NOW + 2 * HOUR))
            assert (await owner.call(dict(type="rank", now_ms=NOW + HOUR)))["selected_count"] == 0
        finally:
            await owner.close()

    asyncio.run(exercise())


def test_delayed_snapshot_does_not_replace_existing_orders_or_change_cycle(tmp_path: Path) -> None:
    async def exercise() -> None:
        cfg = settings(tmp_path)
        owner = Owner(tmp_path / "state", cfg)
        try:
            venue = cfg["venues"][0]["id"]
            await owner.call(snapshot(venue))
            key = await prepare(owner, cfg)
            orders = await owner.call({"type": "commands"})
            assert orders
            await owner.call(
                dict(
                    bars(key), rows=[[NOW + n * MINUTE] for n in range(60)], observed_ms=NOW + HOUR
                )
            )
            boundary = await tick(owner, key, "100", 60)
            assert boundary["markets"][0]["selected"]
            assert await owner.call({"type": "commands"}) == orders
            evidence = snapshot(venue, NOW + HOUR)
            evidence["rows"] = [[venue, "A/USDT", "A", "USDT", NOW]]
            await owner.call(evidence)
            (pair,) = (await tick(owner, key, "100", 60))["markets"]
            assert pair["mr_cycle"]["step"] == 3 and pair["mr_next"]["step"] == 4
            assert await owner.call({"type": "commands"}) == orders
        finally:
            await owner.close()

    asyncio.run(exercise())


def test_different_projects_with_same_ticker_have_separate_risk(tmp_path: Path) -> None:
    async def exercise() -> None:
        cfg = settings(tmp_path, 2)
        owner = Owner(tmp_path / "state", cfg)
        try:
            rows = []
            for i in range(2):
                m = dict(market(cfg, i), asset=f"project-{i}")
                rows.append([m["venue"], m["symbol"], m["asset"], "USDT", NOW])
                await owner.call(dict(type="market", market=m))
                await owner.call(bars(m["id"]))
            await owner.call(dict(type="mr_listings", as_of_ms=NOW, rows=rows))
            assert (await owner.call(dict(type="rank", now_ms=NOW)))["selected_count"] == 2
            with pytest.raises(LiveError, match="identity changed"):
                await owner.call(dict(type="market", market=dict(m, asset="project-0")))
        finally:
            await owner.close()

    asyncio.run(exercise())


def test_automatic_feed_requires_explicit_opt_in_and_never_mixes_inputs(tmp_path: Path) -> None:
    async def exercise() -> None:
        owner = Owner(tmp_path / "state", supervised())
        try:
            assert PaperSupervisor(owner, tmp_path / "work").minutes is None
            paper = PaperSupervisor(owner, tmp_path / "work", stream_proxies=())
            assert paper.minutes and not paper.minutes.tasks
            with pytest.raises(ValueError, match="cannot mix"):
                await paper.feed([snapshot("demo")])
        finally:
            await owner.close()

    asyncio.run(exercise())


def test_seven_invented_accounts_do_not_share_ladder_cost(tmp_path: Path) -> None:
    async def exercise() -> None:
        cfg = load_configuration(Path("research/python_mr_paper.example.json"))
        for i, venue in enumerate(cfg["venues"]):
            venue.update(allocated_usdt="10000" if i else "1", requests_per_second=100000)
        s = await service(tmp_path, cfg)
        try:
            rows = []
            for i, venue in enumerate(cfg["venues"]):
                ticker = f"COIN{i}"
                item, _, book = facts(cfg, i, asset=ticker)
                await s.feed([item, bars(book["market"]), book])
                rows.append([venue["id"], ticker + "/USDT", ticker, "USDT", NOW])
            await s.feed([dict(type="mr_listings", as_of_ms=NOW, rows=rows)])
            await s.control("resume", "test", "offline", confirmed=True)
            status = await s.step()
            assert status["selected_count"] == 7
            assert status["working_orders"] == status["confirmed_open_orders"] == 132
            for i, venue in enumerate(cfg["venues"]):
                assert len(s.accounts[venue["id"]].orders) == (22 if i else 0)
        finally:
            await s.close()

    asyncio.run(exercise())


@pytest.mark.parametrize("spacing", ["narrow", "narrow5", "narrow6"])
@pytest.mark.parametrize("local", ["step", "recover"])
@pytest.mark.parametrize("cap", [True, False])
def test_current_paper_variants(spacing: str, local: str, cap: bool) -> None:
    cfg = supervised()
    mr = cfg["profile"]["configuration"]["mr_v1"]
    mr.update(spacing=spacing, local_tp=local)
    if not cap:
        del mr["cap_reentry"]
    validate_configuration(cfg)
