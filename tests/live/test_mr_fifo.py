"""MR partial SELL cost allocation, including replay of already open baskets."""

import asyncio
from fractions import Fraction as F
from pathlib import Path
from typing import Any, cast

import pytest

from grid.live.config import PairPolicy, number
from grid.live.engine import EngineError, mr_cost_method, validate_mr_inventory
from grid.live.owner import LiveError, Owner
from grid.native.connection import OfflineGateway, SyntheticAccount
from tests.live.test_engine import Run, context
from tests.live.test_mr_cpp_paper import pending
from tests.live.test_mr_paper import bars, quote, settings
from tests.native.test_runtime import NOW, fill, market, observation, start
from tests.research.test_leader_prepost import _job, _result
from tests.research.test_research_sweep_gap_policy import engine as engine
from tests.research.test_stability_ladder import fills
from tests.research.test_sweep_equity_tp import _fund


def _run(tmp_path: Path) -> Run:
    c = context()
    c.profile = PairPolicy(settings(tmp_path)["profile"]["configuration"])
    run = Run(c, start=False)
    run.state["mr_next"] = {"step": 4, "paths": 1, "wick_flags": 0}
    assert run.event("start").accepted
    run.acknowledge_buys()
    return run


def test_interleaved_buy_fills_release_in_execution_order(tmp_path: Path) -> None:
    run = _run(tmp_path)
    assert run.fill(1, "a", "0.5").accepted
    assert run.fill(2, "b", fees=[{"currency": "QUOTE", "amount": "0.000001"}]).accepted
    first = run.sells()[0]["id"]
    run.report(first)
    assert run.fill(1, "c", "0.5", price="88").accepted
    run.report(first, "canceled")
    assert [lot["order_id"] for lot in run.state["lots"]] == [1, 2, 1]
    sell = run.sells()[0]["id"]
    assert run.fill(sell, "partial", "1", price="110").accepted
    # 0.5 of order 1 plus 0.5 of order 2. Its indivisible fee stays on the remainder.
    assert run.state["position_principal"] == "90.08"
    assert run.state["position_cost"] == "90.080001"
    assert run.state["realized_pnl"] == "15.92"
    assert run.fill(sell, "final", "1", price="110").accepted
    assert run.state["position_cost"] == run.state["position_principal"] == "0"
    assert run.state["realized_pnl"] == "35.839999"
    assert number(run.state["quote_cash"]) == 10000 + number(run.state["realized_pnl"])


def test_legacy_open_inventory_switches_only_when_flat(tmp_path: Path) -> None:
    run = _run(tmp_path)
    assert run.fill(1, "first").accepted
    # Simulate the exact pre-FIFO snapshot shape.
    run.state.pop("mr_cost_method")
    for field in ("basis", "principal"):
        run.state["lots"][0].pop(field)
    first = run.sells()[0]["id"]
    run.report(first)
    assert run.fill(2, "second").accepted
    run.report(first, "canceled")
    sell = run.sells()[0]["id"]
    assert run.fill(sell, "partial", "1", price="110").accepted
    assert validate_mr_inventory(run.state) == "legacy_proportional"
    assert run.state["position_cost"] == run.state["position_principal"] == "94.08"
    assert run.fill(sell, "final", "1", price="110").accepted
    assert mr_cost_method(run.state) == "fifo_v1"
    assert run.state["realized_pnl"] == "31.84"
    # A confirmed BUY during draining starts fresh ownership.
    assert run.fill(3, "late").accepted
    assert validate_mr_inventory(run.state) == "fifo_v1"
    assert run.state["lots"][0]["principal"] == "88.47"


def test_mr_journal_rejects_a_different_implementation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def attempt() -> None:
        c = settings(tmp_path)
        root = tmp_path / "paper"
        owner = Owner(root, c)
        try:
            await owner.call({"type": "market", "market": market(c)})
        finally:
            await owner.close()
        journal = root / "transactions.bin"
        original = journal.read_bytes()
        with monkeypatch.context() as patch:
            patch.setattr("grid.live.owner.implementation_digest", lambda: "1" * 64)
            with pytest.raises(LiveError, match="configuration identity mismatch"):
                Owner(root, c)
        assert journal.read_bytes() == original
        owner = Owner(root, c)
        await owner.close()

    asyncio.run(attempt())


@pytest.mark.parametrize("error", ["untagged", "mixed", "totals", "unknown"])
def test_inconsistent_inventory_is_blocked(tmp_path: Path, error: str) -> None:
    run = _run(tmp_path)
    assert run.fill(1, "buy").accepted
    if error == "untagged":
        del run.state["mr_cost_method"]
    elif error == "mixed":
        del run.state["lots"][0]["basis"]
    elif error == "totals":
        run.state["lots"][0]["principal"] = "99"
    else:
        run.state["mr_cost_method"] = "unsupported"
    with pytest.raises(EngineError):
        validate_mr_inventory(run.state)
    assert not run.fill(run.sells()[0]["id"], "bad").accepted
    assert run.state["reconcile_reason"]
    assert len(run.state["fills"]) == 1


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
def test_cpp_full_sell_matches_completed_live_fills_after_restart(
    tmp_path: Path, engine: Path, order: str
) -> None:
    # The replay crosses the whole order. The owner must still handle partial venue fills.
    plan = _job(tmp_path, [(100,) * 4, (80,) * 4, (93, 97, 93, 93)])
    plan["intraminute_order_v1"] = order
    _fund(plan).update(
        step_pct="4",
        tp_pct="8",
        grid_depth_pct="60",
        venue_funding_v1={"gate": "10000"},
        mr_v1=dict(
            spacing="narrow",
            wick_minimum=True,
            lower_entry=True,
            carry_gaps=True,
            confirm_minutes=15,
            trail_minutes=5,
            trail_minimum=True,
        ),
    )
    result = _result(engine, plan, tmp_path / "full")
    recorded = fills(tmp_path / "full")
    assert [F(x["quantity"]) for x in recorded] == [1] * 5 + [5]
    assert not F(result["realized_metrics_v1"]["realized_loss"])

    async def replay() -> None:
        c = settings(tmp_path)
        c["venues"][0]["id"] = "gate"
        m = market(c)
        m["rules"]["min_cost"] = "0"
        root = tmp_path / "paper"
        owner = Owner(root, c)
        try:
            await owner.call({"type": "market", "market": m})
            await owner.call(bars(m["id"], True))
            await quote(owner, m["id"], "100", NOW)
            await start(cast(Any, owner))
            initial = await pending(owner)
            gateway = OfflineGateway(owner, SyntheticAccount())
            for buy in initial:
                await gateway.dispatch(buy["id"])
            await owner.call({"type": "tick", "now_ms": NOW + 10})
            for i, buy in enumerate(initial[:5]):
                assert F(buy["price"]) == F(recorded[i]["price"])
                trade = fill(buy, str(i), NOW + i + 1)
                await owner.call(observation(buy, status="closed", filled="1", trades=[trade]))
                if i:
                    (cancel,) = await pending(owner)
                    await gateway.dispatch(cancel["id"])
                (sell,) = await pending(owner)
                await gateway.dispatch(sell["id"])
            assert sell["amount"] == "5" and F(sell["price"]) == F(recorded[-1]["price"])
            partial = observation(sell, filled="1", trades=[fill(sell, "partial", NOW + 6, "1")])
            await owner.call(partial)
            await owner.call(partial)
            (row,) = (await owner.call({"type": "status"}))["markets"]
            assert row["mr_cost_method"] == "fifo_v1"
            assert row["owned"] == "4"
            assert F(row["spent"]) == F("347.09")
            assert F(row["cost"]) == F(row["spent"]) * F("1.002")
            assert F(row["realized"]) == -F("0.67342")
            await owner.close()
            owner = Owner(root, c)
            restored = await owner.call({"type": "status"})
            assert restored["recovery_hold"] and restored["markets"] == [row]
            final = observation(
                sell,
                status="closed",
                filled="5",
                trades=[*partial["trades"], fill(sell, "final", NOW + 7, "4")],
            )
            await owner.call(final)
            (closed,) = (await owner.call({"type": "status"}))["markets"]
            assert F(closed["spent"]) == F(result["total"]["spent"]) == 0
            assert F(closed["realized"]) == F(result["realized_metrics_v1"]["realized_profit"])
        finally:
            await owner.close()

    asyncio.run(replay())
