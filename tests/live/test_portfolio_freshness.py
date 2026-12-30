"""Live global TP requires a complete fresh valuation of owned positions."""

from __future__ import annotations

import asyncio
import os
from fractions import Fraction
from pathlib import Path
from typing import Any, cast

import pytest

from grid.live.engine import Fee
from grid.live.owner import Owner
from grid.live.runtime import _mark_totals
from grid.live.selection import MarketCalculations
from tests.native.test_runtime import NOW, config, fill, market, observation, seed, start


def test_inline_mark_rechecks_quantity_fee_price_and_freshness(tmp_path: Path) -> None:
    async def scenario() -> None:
        configuration = config(tmp_path)
        row = market(configuration)
        owner = Owner(tmp_path / "state", configuration)
        try:
            await seed(cast(Any, owner), row)
            runtime = owner._runtime

            def compare() -> None:
                runtime.now = NOW
                allocation = runtime.allocations[row["id"]]
                context = allocation.context
                allocation.state["lots"] = [{"quantity": "1"}]
                context.sell_fee = Fee("QUOTE", Fraction(".01"), Fraction(".01"), None, 1)
                items = runtime._items()

                def marked() -> tuple[Fraction, Fraction, bool]:
                    total = runtime._portfolio_values(items, None, False)["*"]
                    return total["value"], total["fees"], total["complete"]

                assert marked() == marked() == (Fraction(100), Fraction(1), True)
                allocation.state["lots"][0]["quantity"] = "2"
                assert marked() == (Fraction(200), Fraction(2), True)
                assert context.book is not None
                context.set_book(dict(context.book, bid="102", ask="102.01"))
                assert marked() == (Fraction(204), Fraction("2.04"), True)
                context.sell_fee = Fee("QUOTE", Fraction(".02"), Fraction(".01"), None, 1)
                assert marked() == (Fraction(204), Fraction("4.08"), True)
                runtime.now += configuration["book_age_ms"] + 1
                assert marked() == (Fraction(0), Fraction(0), False)

            await asyncio.get_running_loop().run_in_executor(owner._worker, compare)
        finally:
            await owner.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("parallel", [False, True])
def test_global_tp_waits_for_every_owned_position_to_have_a_fresh_mark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parallel: bool
) -> None:
    async def scenario() -> None:
        configuration = config(tmp_path, venues=2)
        policy = configuration["profile"]["configuration"]
        policy["exchange_tp_pct"] = None
        policy["global_tp_pct"] = "2"
        rows = [market(configuration, 0, "A"), market(configuration, 1, "B")]
        owner = Owner(tmp_path / "python", configuration)
        try:
            for row in rows:
                await seed(cast(Any, owner), row)
            await start(cast(Any, owner))
            initial_buys = await owner.call({"type": "commands"})
            for buy in initial_buys:
                if buy["price"] != "100":
                    continue
                await owner.call({"type": "attempt", "id": buy["id"]})
                await owner.call(
                    observation(
                        buy,
                        status="closed",
                        filled=buy["amount"],
                        trades=[fill(buy, "seed", NOW - 100)],
                    )
                )
            before = await owner.call({"type": "status"})
            assert len(before["markets"]) == 2
            assert all(row["owned"] == "1" for row in before["markets"])
            assert before["cycles"]["*"]["signals"] == 0
            mark_batches: list[int] = []
            if parallel:
                monkeypatch.setattr(os, "sched_getaffinity", lambda pid: {0, 1})
                runtime = owner._runtime
                workers = runtime._market_calculations
                context = runtime.allocations[rows[0]["id"]].context
                rules = context.rules
                assert rules is not None
                runtime._parallel_mark_minimum = 2

                def warm() -> None:
                    workers.calculate(
                        {(i,): (context.profile, rules, Fraction(i)) for i in range(1, 257)}
                    )

                await asyncio.get_running_loop().run_in_executor(owner._worker, warm)
                batch = workers.parallel

                def counted(operation: Any, jobs: Any) -> Any:
                    if operation is _mark_totals:
                        mark_batches.append(sum(len(chunk) for (chunk,) in jobs))
                    return batch(operation, jobs)

                monkeypatch.setattr(workers, "parallel", counted)

            now = NOW + configuration["book_age_ms"] + 1
            await owner.call(
                {
                    "type": "book",
                    "market": rows[0]["id"],
                    "bid": "250",
                    "ask": "250.01",
                    "observed_ms": now,
                }
            )
            blocked = await owner.call({"type": "tick", "now_ms": now})
            assert blocked == await owner.call({"type": "status"})
            # Even assigning zero value to the stale position produces enough
            # apparent profit here. This specifically distinguishes completeness
            # from the old simulator's conservative incomplete lower bound.
            cost = sum((Fraction(row["cost"]) for row in blocked["markets"]), Fraction(0))
            sell_fee = Fraction(".5") + Fraction(".00000001") * 63
            assert Fraction(250) - sell_fee - cost > Fraction(200) * Fraction(".02")
            assert blocked["cycles"]["*"]["signals"] == 0
            assert not mark_batches
            assert all(
                not row["global_exit"] and not row["venue_exit"] for row in blocked["markets"]
            )
            assert all(row["owned"] == "1" for row in blocked["markets"])
            assert not any(
                command["kind"] == "Cancel" for command in await owner.call({"type": "commands"})
            )

            await owner.call(
                {
                    "type": "book",
                    "market": rows[1]["id"],
                    "bid": "100",
                    "ask": "100.01",
                    "observed_ms": now,
                }
            )
            reached = await owner.call({"type": "tick", "now_ms": now})
            # Exit cancelled the unattempted BUYs after the tick's reserve
            # scan. Compare its report with an independent full order count.
            assert reached == await owner.call({"type": "status"})
            assert mark_batches == ([2] if parallel else [])
            assert reached["cycles"]["*"]["signals"] == 1
            assert reached["cycles"]["*"]["completed"] == 0
            assert all(row["global_exit"] and row["owned"] == "1" for row in reached["markets"])
            commands = await owner.call({"type": "commands"})
            assert {(row["market"], row["kind"], row["side"]) for row in commands} == {
                (row["id"], "PlaceLimit", "sell") for row in rows
            }
            again = await owner.call({"type": "tick", "now_ms": now})
            assert again["cycles"]["*"]["signals"] == 1
        finally:
            await owner.close()

    asyncio.run(scenario())


def test_deferred_valuation_preserves_first_invalid_fact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        configuration = config(tmp_path, venues=2)
        owner = Owner(tmp_path / "state", configuration)
        try:
            rows = [market(configuration, i, f"A{i}") for i in range(2)]
            for row in rows:
                await seed(cast(Any, owner), row)
            await owner.call({"type": "tick", "now_ms": NOW})
            monkeypatch.setattr(MarketCalculations, "warm", property(lambda self: True))

            def compare() -> None:
                runtime = owner._runtime
                first, second = (runtime.allocations[row["id"]] for row in rows)
                first.state["lots"] = [{"quantity": "1"}]
                assert first.context.book is not None
                first.context.book["bid"] = "é"
                second.state["position_cost"] = None
                runtime.active_allocations.update(row["id"] for row in rows)
                runtime._parallel_mark_minimum = 2
                with pytest.raises(ValueError, match="ASCII exact numeric string required"):
                    runtime._portfolio()
                assert all(
                    cycle.peak == 0 and cycle.signals == 0 for cycle in runtime.cycles.values()
                )

            await asyncio.get_running_loop().run_in_executor(owner._worker, compare)
        finally:
            await owner.close()

    asyncio.run(scenario())


def test_spawned_venue_subtotals_match_inline_valuation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        monkeypatch.setattr(os, "sched_getaffinity", lambda pid: {0, 1})
        configuration = config(tmp_path, venues=2)
        owner = Owner(tmp_path / "state", configuration)
        rows = [market(configuration, i % 2, f"ASSET{i:04}") for i in range(280)]
        try:
            for row in rows:
                await owner.call({"type": "market", "market": row})
            runtime = owner._runtime

            def compare() -> None:
                runtime.now = NOW
                for i, row in enumerate(rows):
                    a = runtime.allocations[row["id"]]
                    a.state.update(
                        lots=[{"quantity": str(i)}, {"quantity": "1"}]
                        if i % 3 == 0
                        else [{"quantity": str(i + 1)}],
                        position_principal=str(i + 2),
                        position_cost=str(i + 3),
                        realized_pnl=str(i + 4),
                    )
                    a.context.book = {
                        "bid": f"{99 + i}.25",
                        "observed_ms": NOW - 60000 if i % 31 == 0 else NOW,
                    }
                    a.venue_exit = i % 7 == 0
                    a.global_exit = i % 43 == 0
                    runtime.cycles["*"].baseline[row["id"]] = Fraction(1, 4)
                    runtime.cycles[row["venue"]].baseline[row["id"]] = Fraction(-1, 2)
                    runtime.active_allocations.add(row["id"])
                context = runtime.allocations[rows[0]["id"]].context
                rules = context.rules
                assert rules is not None
                workers = runtime._market_calculations
                workers.calculate(
                    {(i,): (context.profile, rules, Fraction(i)) for i in range(1, 257)}
                )
                dispatch = workers.parallel
                operations: list[Any] = []

                def observed(operation: Any, jobs: Any) -> Any:
                    operations.append(operation)
                    return dispatch(operation, jobs)

                monkeypatch.setattr(workers, "parallel", observed)
                items = runtime._items()
                inline = runtime._portfolio_values(items, None, False)
                assert runtime._portfolio_values(items, None, True) == inline
                assert operations == [_mark_totals]
                scoped = [a for _, a in items if not a.global_exit]
                assert inline["*"]["cash"] == Fraction(3, 4) * len(scoped)
                for venue in configuration["venues"]:
                    count = sum(
                        a.market["venue"] == venue["id"] and not a.venue_exit for a in scoped
                    )
                    assert inline[venue["id"]]["cash"] == Fraction(3, 2) * count

                # An incomplete result must never be folded into the peaks.
                with monkeypatch.context() as patch:
                    patch.setattr(workers, "parallel", lambda operation, jobs: [])
                    with pytest.raises(ValueError, match="incomplete portfolio mark batches"):
                        runtime._portfolio()
                assert all(cycle.peak == 0 for cycle in runtime.cycles.values())

                # The two errors are in different chunks. The first invalid
                # financial fact must win regardless of worker completion order.
                fresh = [
                    a
                    for _, a in items
                    if not a.global_exit and a.context.book and a.context.book["observed_ms"] == NOW
                ]
                fresh[0].state["position_principal"] = "invalid"
                fresh[-1].state["realized_pnl"] = "é"
                with pytest.raises(ValueError, match="invalid decimal"):
                    runtime._portfolio()
                assert operations == [_mark_totals, _mark_totals]
                assert not workers.warm
                assert all(
                    cycle.peak == 0 and cycle.signals == 0 for cycle in runtime.cycles.values()
                )

            await asyncio.get_running_loop().run_in_executor(owner._worker, compare)
        finally:
            await owner.close()

    asyncio.run(scenario())


def test_tick_projection_keeps_dormant_baselines_and_rechecks_changes(tmp_path: Path) -> None:
    async def scenario() -> None:
        cfg = config(tmp_path)
        owner = Owner(tmp_path / "tick", cfg)
        rows = [
            market(cfg, 0, base)
            for base in ("EMPTY", "PNL", "GLOBAL", "VENUE", "EXIT", "WALLET", "SELECTED", "HELD")
        ]
        try:
            for row in rows:
                await owner.call({"type": "market", "market": row})
            runtime = owner._runtime

            def compare() -> None:
                runtime.now = NOW
                empty, pnl, glob, venue, exiting, cash, selected, held = [r["id"] for r in rows]
                runtime.allocations[pnl].state["realized_pnl"] = "2"
                runtime.cycles["*"].baseline[glob] = Fraction(3)
                runtime.cycles["v00"].baseline[venue] = Fraction(-1)
                runtime.allocations[exiting].venue_exit = True
                runtime.allocations[cash].state["position_principal"] = "7"
                runtime.allocations[selected].selected = True
                runtime.allocations[held].state["reconcile_reason"] = "unknown"
                for changed in (False, True):
                    if changed:
                        runtime.allocations[empty].state["position_cost"] = "3"
                    work, items = runtime._tick_working_keys()
                    assert set(work) == {selected, held, exiting}
                    assert [k for k, _ in items] == [
                        k for k in runtime._keys() if changed or k != empty
                    ]
                    assert runtime._portfolio_values(
                        items, None, False
                    ) == runtime._portfolio_values(runtime._items(), None, False)

            await asyncio.get_running_loop().run_in_executor(owner._worker, compare)
        finally:
            await owner.close()

    asyncio.run(scenario())
