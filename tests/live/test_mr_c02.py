"""C02 counts all observed quote paths and trades a single USDT market per asset."""

from __future__ import annotations

import asyncio
import hashlib
import struct
from fractions import Fraction
from pathlib import Path
from typing import Any, cast

from grid.live.config import PairPolicy, load_configuration, money
from grid.live.mr import eqb_cycle_points
from grid.live.owner import Owner
from grid.native.connection import OfflineGateway, SyntheticAccount
from tests.live.test_config import rules
from tests.live.test_engine import Run, context, places
from tests.live.test_mr_decisions import filled
from tests.live.test_mr_paper import bars, quote
from tests.native.test_runtime import NOW, config, market, start
from tests.research.test_leader_prepost import _result
from tests.research.test_research_sweep_gap_policy import START
from tests.research.test_research_sweep_gap_policy import engine as engine
from tests.research.test_sweep_limit_orders import trades

PROFILE = Path(__file__).resolve().parents[2] / "research" / "python_mr_p12_c02_eqb.paper.json"


def test_c02_hourly_eqb_paths_preserve_fixed_sell_after_binary_reopen(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = config(tmp_path, 2)
        profile = load_configuration(PROFILE)
        cfg["schema"] = profile["schema"]
        cfg["profile"] = profile["profile"]
        cfg["profile"]["configuration"]["portfolio_selection_v1"]["top_k"] = 1
        markets = [
            market(cfg, venue, asset)
            for venue, asset in (
                (0, "AAA"),
                (1, "AAA"),
                (0, "BBB"),
                (1, "BBB"),
                (0, "CCC"),
                (0, "DDD"),
            )
        ]
        winner = min(
            (m["id"] for m in markets if m["base"] == "BBB"),
            key=lambda key: hashlib.sha256(key.encode()).digest(),
        )
        state = tmp_path / "state"
        owner = Owner(state, cfg)
        try:
            rows = []
            for m in markets:
                await owner.call(dict(type="market", market=m))
                page = bars(m["id"], spikes=m["base"] == "BBB")
                if m["base"] == "BBB":
                    for i, bar in enumerate(page["rows"]):
                        bar[1:] = [str((100, 90, 110, 100)[i // 15])] * 4
                await owner.call(page)
                await quote(owner, m["id"], "100", NOW)
                rows.append([m["venue"], m["symbol"], m["base"], "USDT", NOW])
            rank = dict(type="rank", now_ms=NOW)
            assert not (await owner.call(rank))["selected_count"]
            venue = cfg["venues"][0]["id"]
            rows.extend(
                [
                    [venue, "BBB/ETH", "BBB", "ETH", NOW],
                    [venue, "CCC/BTC", "CCC", "BTC", NOW],
                    [venue, "DDD/BTC", "DDD", "BTC", NOW],
                    [venue, "GHOST/BTC", "GHOST", "BTC", NOW],
                ]
            )
            await owner.call(dict(type="mr_listings", as_of_ms=NOW, rows=rows))
            status = await owner.call(rank)
            (selected,) = [row for row in status["markets"] if row["selected"]]
            assert selected["market"] == winner
            # AAA occurs at both venues but its two USDT paths occupy one slot.
            # BBB reaches three paths only through the extra ETH listing.
            assert selected["mr_next"] == dict(paths=3, less=3, greater=0, step=4)
            await start(cast(Any, owner))
            buys = await owner.call(dict(type="commands"))
            assert buys and {x["side"] for x in buys} == {"buy"}
            assert {x["market"] for x in buys} == {winner}
            head = max(buys, key=lambda cmd: Fraction(cmd["price"]))
            assert Fraction(head["price"]) == 96
            gateway = OfflineGateway(owner, SyntheticAccount())
            for cmd in buys:
                await gateway.dispatch(cmd["id"])
            await filled(owner, head, NOW)
            (sell,) = await owner.call(dict(type="commands"))
            assert sell["side"] == "sell" and Fraction(sell["price"]) == Fraction("103.68")
            await owner.close()
            owner = Owner(state, cfg)
            recovered = await owner.call(dict(type="status"))
            (position,) = [row for row in recovered["markets"] if row["owned"] != "0"]
            assert recovered["recovery_hold"]
            assert position["market"] == winner and position["mr_cycle"] == selected["mr_next"]
            assert recovered["commands"][sell["id"]] == sell
        finally:
            await owner.close()

    asyncio.run(run())


def test_c02_smoothed_buy_and_fixed_sell_match_pinned_cpp(engine: Path, tmp_path: Path) -> None:
    from tests.research.test_sweep_listing_study import _plan
    from tests.research.test_sweep_mr_windows import _windows

    plan = _plan(tmp_path, "base", "eqb", many=True)
    plan.update(start_ms=START, end_ms=START + 180_000)
    row = plan["configurations"][0]
    row["mr_v1"]["listing_study_v1"]["ceiling"] = 5
    row["id"] = "P12-C02-buy5-eqb-base-sell8"
    scores = [0.9, 1.0, 0.5, 0.1] + [0.01] * 253
    _windows(
        tmp_path,
        plan,
        {"gate:BBB/USDT": b"\x3f"},
        b"".join(struct.pack("<dd", 0.1, sig) * 24 for sig in scores),
    )
    folder = tmp_path / "cpp"
    plan["output_dir"] = str(folder / "engine")
    result = _result(engine, plan, folder)
    comparison = result["portfolio_selection"]
    (selected,) = comparison["end_selected"]
    assert selected["source_id"] == "gate:BBB/USDT"
    # C02 would jump to 3% without distinct-bucket smoothing.
    evidence = eqb_cycle_points([1] * 254 + [2, 7, 500])[2]
    assert evidence == dict(paths=2, less=254, greater=2, step=4)
    assert comparison["selected_by_step"][evidence["step"]] == 1
    policy = context()
    policy.profile = PairPolicy(load_configuration(PROFILE)["profile"]["configuration"])
    policy.rules = rules(min_cost="0")
    owner = Run(policy, start=False)
    owner.state["mr_next"] = evidence
    buys = places(owner.event("start"), "buy")
    owner.acknowledge_buys()
    settled = trades(folder)
    assert settled and all(r["config_id"] == row["id"] for r in settled)
    existing = {Fraction(row["price"]): row for row in buys}
    for i, reported in enumerate(settled[:-1]):
        assert reported["side"] == "BUY"
        order = existing[Fraction(reported["price"])]
        previous = owner.sells()[0] if owner.sells() else None
        if previous is not None:
            assert owner.report(previous["id"]).accepted
        amount = money(Fraction(reported["quantity"]))
        assert owner.fill(order["id"], f"execution-{i}", amount).accepted
        if previous is not None:
            assert owner.order(previous["id"])["cancel_requested"]
            assert owner.report(previous["id"], "canceled").accepted
    (sell,) = owner.sells()
    assert settled[-1]["side"] == "SELL"
    assert Fraction(sell["price"]) == Fraction(settled[-1]["price"])
    assert Fraction(sell["amount"]) == Fraction(settled[-1]["quantity"])
