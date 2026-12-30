"""Working-order evaluation must preserve the complete durable order history."""

import asyncio
import copy
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from grid.live import engine
from grid.live.config import load_configuration
from grid.live.owner import Owner
from grid.live.runtime import Allocation
from grid.live.store import Store, encode, restore
from tests.live.test_mr_paper import bars
from tests.live.test_supervision import facts, launch, service, settings
from tests.live.test_working_reservations import _event
from tests.native.test_runtime import NOW, config, fill, market, observation, seed, start


def test_working_tail_keeps_partial_orders_and_recovers_every_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg)
        try:
            runtime = s.owner._runtime
            snapshot = runtime._allocation
            reused: list[int] = []

            def audited(
                a: Allocation,
                *,
                prior: dict[str, Any] | None = None,
                unchanged_orders: bool = False,
                binding_updates: Sequence[int] = (),
            ) -> dict[str, Any]:
                actual = snapshot(
                    a,
                    prior=prior,
                    unchanged_orders=unchanged_orders,
                    binding_updates=binding_updates,
                )
                if binding_updates:
                    assert encode(actual) == encode(snapshot(a))
                assert encode(actual) == encode(snapshot(a))
                if unchanged_orders:
                    assert (
                        prior is not None and not runtime.commands and not runtime.changed_commands
                    )
                    assert actual["state"]["orders"] is prior["state"]["orders"]
                    assert actual["bindings"] is prior["bindings"]
                    assert actual["state"]["orders"] is not a.state["orders"]
                    reused.append(len(a.state["fills"]))
                return actual

            monkeypatch.setattr(runtime, "_allocation", audited)
            await s.feed(facts(cfg))
            tick = dict(type="tick", now_ms=NOW)
            for _ in range(3):
                await s.control("resume", "test", "prime history", confirmed=True)
                assert (await s.owner.call(tick))["queued_placements"] == 18
                assert not (await s.control("cancel_buys", "test", "withdraw", confirmed=True))[
                    "working_orders"
                ]
            await s.control("resume", "test", "start", confirmed=True)
            assert (await s.step())["confirmed_open_orders"] == 18
            runtime = s.owner._runtime
            (a,) = runtime.allocations.values()
            assert a.order_start == 54
            seen: set[int] = set()
            terminal = engine.terminal

            def count(o: dict[str, Any]) -> bool:
                seen.add(o["id"])
                return terminal(o)

            with monkeypatch.context() as patch:
                patch.setattr(engine, "terminal", count)
                reused.clear()
                quiet = await s.owner.call(tick)
            assert seen == set(range(55, 73))
            assert reused == [0]
            assert not quiet["commands"] and quiet["working_orders"] == 18
            # A tick without order changes can still change allocation metadata.
            await s.control("pause_buys", "test", "keep existing orders", confirmed=True)
            paused = await s.step()
            assert not paused["commands"] and paused["working_orders"] == 18
            assert paused["markets"][0]["waiting"] == "risk blocks new exposure"
            assert encode(runtime.committed_allocations[a.market["id"]]) == encode(snapshot(a))
            await s.control("resume", "test", "continue", confirmed=True)
            account = s.accounts["demo"]
            # Mark below the two BUY prices so portfolio TP does not withdraw the grid.
            await s.feed([dict(facts(cfg)[2], bid="94", ask="94.01", bids=[["94", "100"]])])
            first, second = (a.bindings[i]["client_id"] for i in (55, 56))
            account.match(first, NOW - 3, "0.5")
            account.match(second, NOW - 2)
            status = await s.step()
            assert a.order_start == 54 and a.order_tail()[0]["filled"] == "0.5"
            assert status["markets"][0]["owned"] == "1.5"
            assert len([o for o in a.order_tail() if o["side"] == "sell" and not terminal(o)]) == 1
            reused.clear()
            assert not (await s.owner.call(tick))["commands"]
            assert reused == [2]
            event = _event(a.state, a.context)
            for defect in ("none", "unknown", "shortfall"):
                state = copy.deepcopy(a.state)
                if defect == "unknown":
                    state["orders"][54]["unknown"] = True
                elif defect == "shortfall":
                    state["quote_cash"] = "0"
                full = engine.reduce(state, event, a.context)
                fast = engine._reduce_owned(
                    state, event, a.context, owner_working_scan=True, order_start=a.order_start
                )
                assert fast == full and fast.accepted == (defect == "none")
                assert fast.checked_quote_reserve == full.checked_quote_reserve
            before_fill = a.state["orders"]
            account.match(first, NOW - 1)
            assert (await s.step())["markets"][0]["owned"] == "2"
            assert all(
                a.state["orders"][i] is before_fill[i] for i in range(54)
            )  # Final rows need no transactional copy.
            assert before_fill[54]["filled"] == "0.5"
            assert a.order_start == 56
            orders = copy.deepcopy(a.state["orders"])
            bindings = copy.deepcopy(a.bindings)
            fills = copy.deepcopy(a.state["fills"])
            assert len(fills) == 3
        finally:
            await s.close()
        assert s.backup_path and restore(s.backup_path, tmp_path / "copy")["backup_verified"]
        clone = await service(tmp_path, cfg, state="copy")
        try:
            (reopened,) = clone.owner._runtime.allocations.values()
            assert reopened.order_start == 56
            assert reopened.state["orders"] == orders and reopened.bindings == bindings
            assert reopened.state["fills"] == fills
            halt = await clone.control("emergency_halt", "test", "withdraw", confirmed=True)
            assert len(halt["commands"]) == 17
            assert not (await clone.step())["working_orders"]
            assert reopened.order_start == len(orders) and not reopened.order_tail()
        finally:
            await clone.close()
        assert Store.verify(tmp_path / "copy")["sequence"] > 0

    asyncio.run(run())


def test_checked_c02_tick_preserves_full_rows_and_reconciled_sell_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        source = Path(__file__).resolve().parents[2] / "research/python_mr_p12_c02_eqb.paper.json"
        paper = load_configuration(source)
        cfg.update(schema=paper["schema"], profile=paper["profile"])
        s = await service(tmp_path, cfg)
        try:
            runtime = s.owner._runtime
            snapshot = runtime._allocation
            reused: list[int] = []

            def audited(
                a: Allocation,
                *,
                prior: dict[str, Any] | None = None,
                unchanged_orders: bool = False,
                binding_updates: Sequence[int] = (),
            ) -> dict[str, Any]:
                actual = snapshot(
                    a,
                    prior=prior,
                    unchanged_orders=unchanged_orders,
                    binding_updates=binding_updates,
                )
                if binding_updates:
                    assert encode(actual) == encode(snapshot(a))
                if unchanged_orders:
                    assert encode(actual) == encode(snapshot(a))
                    reused.append(len(a.state["fills"]))
                return actual

            monkeypatch.setattr(runtime, "_allocation", audited)
            market_event, _, book_event = facts(cfg, asset="COIN")
            m = market_event["market"]
            await s.feed(
                [
                    market_event,
                    bars(m["id"]),
                    dict(
                        type="mr_listings",
                        as_of_ms=NOW,
                        rows=[["demo", "COIN/USDT", "COIN", "USDT", NOW]],
                    ),
                    book_event,
                ]
            )
            await s.control("resume", "test", "fund C02", confirmed=True)
            tick = dict(type="tick", now_ms=NOW)
            queued = (await s.owner.call(tick))["commands"]
            assert queued and all(row["status"] == "queued" for row in queued.values())
            reused.clear()
            assert (await s.owner.call(tick))["commands"] == queued
            assert reused == [0]
            inspected = runtime._inspection_sequence
            reused.clear()
            assert (await s.gateway.synchronize())["commands"] == queued
            assert reused == [0]
            assert inspected < runtime._inspection_sequence == runtime.store.sequence

            status = await s.step()
            assert status["confirmed_open_orders"] >= 2 and not status["commands"]
            reused.clear()
            assert not (await s.owner.call(tick))["commands"]
            assert reused == [0]

            account = s.accounts["demo"]
            first, second, *_ = account.orders
            account.match(first, NOW - 2)
            await s.step()
            first_sell = next(
                o["id"]
                for o in account.orders.values()
                if o["side"] == "sell" and o["status"] == "open"
            )
            account.match(second, NOW - 1)
            status = await s.step()
            assert status["markets"][0]["owned"] == "2" and not status["commands"]
            (replacement,) = [
                o for o in account.orders.values() if o["side"] == "sell" and o["status"] == "open"
            ]
            assert replacement["id"] != first_sell and replacement["amount"] == "2"
            reused.clear()
            assert not (await s.owner.call(tick))["commands"]
            assert reused == [2]
            live = encode(snapshot(runtime.allocations[m["id"]]))
            assert live == encode(runtime.committed_allocations[m["id"]])
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("limit", ["history", "replacements"])
@pytest.mark.parametrize("takeover", [False, True])
def test_exit_capacity_preserves_working_sell_until_deadline(
    tmp_path: Path, limit: str, takeover: bool
) -> None:
    async def run() -> None:
        now = NOW
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg, clock=lambda: now)
        try:
            account = await launch(s)
            (a,) = s.owner._runtime.allocations.values()
            account.match(next(iter(account.orders)), now)

            async def refresh(bid: str) -> dict[str, Any]:
                await s.feed(
                    [dict(facts(cfg)[2], bid=bid, ask="112", bids=[[bid, "2"]], observed_ms=now)]
                )
                return await s.step()

            if takeover:
                await s.step()
            else:
                assert (await refresh("110"))["cycles"]["*"]["signals"] == 1
            (sell,) = [
                o for o in account.orders.values() if o["side"] == "sell" and o["status"] == "open"
            ]
            if limit == "history":
                a.context.max_order_records = len(a.state["orders"])
                wait, alert = engine.ORDER_HISTORY_FULL, "order_history_full"
            else:
                a.context.max_replacements = a.state["replacements"]
                wait = alert = "exit_replacement_bound"
            now += 60000
            held = await refresh("111")
            assert held["cycles"]["*"]["signals"] == 1
            assert held["markets"][0]["waiting"] == wait and s.alerts[alert] == 1
            assert held["working_orders"] == 1 and sell["status"] == "open"
            assert not held["commands"]
            now += 120000
            expired = await refresh("111")
            assert expired["markets"][0]["waiting"] == "exit_deadline"
            assert not expired["working_orders"] and sell["status"] == "canceled"
        finally:
            await s.close()

    asyncio.run(run())


def test_bitfinex_late_closure_reaches_binary_binding_before_prefix_advances(
    tmp_path: Path,
) -> None:
    async def run() -> None:
        cfg = config(tmp_path)
        cfg["venues"][0]["id"] = "bitfinex"
        owner = Owner(tmp_path / "state", cfg)
        try:
            bridge: Any = owner
            await seed(bridge, market(cfg))
            await start(bridge)
            command = (await owner.call(dict(type="commands")))[0]
            assert command["order_id"] == 1
            await owner.call(dict(type="attempt", id=command["id"]))
            a = owner._runtime.allocations[command["market"]]
            report = observation(
                command, status="closed", filled="1", trades=[fill(command, "match", NOW - 1)]
            )
            await owner.call(dict(report, complete=False))
            assert engine.terminal(a.state["orders"][0])
            assert a.order_start == 0 and "final_ms" not in a.bindings[1]
            await owner.call(report)
            assert a.order_start == 1 and a.bindings[1]["final_ms"] == NOW
            await owner.call(report)
            assert len(a.state["fills"]) == 1
        finally:
            await owner.close()
        owner = Owner(tmp_path / "state", cfg)
        try:
            restored = owner._runtime.allocations[command["market"]]
            assert restored.order_start == 1 and restored.bindings[1]["final_ms"] == NOW
            assert len(restored.state["fills"]) == 1
        finally:
            await owner.close()

    asyncio.run(run())
