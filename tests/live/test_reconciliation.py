"""Incremental reconciliation still proves every working order and lock."""

import asyncio
from copy import deepcopy
from dataclasses import replace
from fractions import Fraction
from pathlib import Path

import pytest

from grid.live.config import money
from grid.live.owner import Owner
from grid.live.reconciliation import plan
from grid.live.supervisor import PaperSupervisor
from tests.live.test_mr_c02_config import configuration as c02_configuration
from tests.live.test_mr_paper import bars
from tests.live.test_private_inspection import posted
from tests.live.test_supervision import facts, service, settings
from tests.native.test_runtime import NOW


def test_sparse_account_proves_omitted_grid_and_partial_fill(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        supervisor = await service(tmp_path, cfg)
        try:
            for asset in ("ALPHA", "BETA"):
                await supervisor.feed(facts(cfg, asset=asset))
            await supervisor.control("resume", "operator", "two identical grids", confirmed=True)
            assert (await supervisor.step())["working_orders"] == 36
            account = supervisor.accounts["demo"]
            account.match(next(iter(account.orders)), NOW - 1, amount="0.25")
            assert not (await supervisor.gateway.synchronize())["recovery_hold"]
            delta = await account.snapshot()
            assert "since" in delta and not any(delta[k] for k in ("open", "closed", "trades"))

            def check() -> None:
                runtime = supervisor.owner._runtime
                allocations = list(runtime._items())
                reports, proof = plan(runtime, delta, allocations)
                assert reports == [] and len(proof["open_clients"]) == 36
                # Mix one explicit client, one external-only binding and omitted
                # orders. Reported clients precede the original allocation order.
                clients = proof["open_clients"]
                explicit, implicit = clients[-1], clients[-2]
                sparse = dict(
                    delta,
                    open=[
                        account.orders[explicit],
                        dict(account.orders[implicit], clientOrderId=None),
                    ],
                )
                reports, changed = plan(runtime, sparse, allocations)
                assert reports == []
                assert changed == dict(proof, open_clients=[explicit, implicit, *clients[:-2]])

                # Faults injected only into detached copies of the second grid.
                key, original = allocations[-1]
                second = replace(
                    original, bindings=deepcopy(original.bindings), state=deepcopy(original.state)
                )
                copies = [allocations[0], (key, second)]
                order = second.state["orders"][2]
                first = allocations[0][1].state["orders"][2]
                assert (order["amount"], order["price"]) == (first["amount"], first["price"])
                # Preserve the exact product at a different scale, including
                # an unusually long literal that must bypass scalar reuse.
                qty, price = order["amount"], order["price"]
                order.update(amount="1/3", price=str(3 * Fraction(qty) * Fraction(price)))
                assert plan(runtime, delta, copies) == ([], proof)
                order.update(amount=qty, price="0" * 129 + price)
                assert plan(runtime, delta, copies) == ([], proof)
                order["price"] = price
                # A changed lock cannot inherit an earlier successful proof
                # even if the total balance and every order are unchanged.
                drift = deepcopy(delta)
                usdt = drift["balances"]["USDT"]
                step = Fraction(1, 10**12)
                usdt["free"] = money(Fraction(usdt["free"]) + step)
                usdt["used"] = money(Fraction(usdt["used"]) - step)
                with pytest.raises(ValueError, match="unexplained account locks"):
                    plan(runtime, drift, copies)
                binding = second.bindings[order["id"]]
                for field, value in (("external_id", None), ("cancel_attempted", True)):
                    previous = binding[field]
                    binding[field] = value
                    with pytest.raises(ValueError, match="missing response"):
                        plan(runtime, sparse, copies)
                    binding[field] = previous
                external_id = binding["external_id"]
                binding["external_id"] = account.orders[implicit]["id"]
                with pytest.raises(ValueError, match="duplicate external order"):
                    plan(runtime, sparse, copies)
                binding["external_id"] = external_id
                order["unknown"] = True
                with pytest.raises(ValueError, match="missing response"):
                    plan(runtime, sparse, copies)
                order["unknown"] = False
                # Identical terms cannot cause a terminal order to inherit the
                # first grid's working status or explain its obsolete lock.
                order.update(terminal_proven=True, terminal_amount="0")
                with pytest.raises(ValueError, match="unexplained account locks"):
                    plan(runtime, delta, copies)
                binding["client_id"] = explicit
                with pytest.raises(ValueError, match="duplicate scoped client"):
                    plan(runtime, sparse, copies)

            await asyncio.get_running_loop().run_in_executor(supervisor.owner._worker, check)
        finally:
            await supervisor.close()

    asyncio.run(run())


def test_invalid_execution_fee_holds_only_its_account_on_reopen(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("demo", "peer"))
        cfg["venues"][0]["paper_buy_fee"] = dict(cfg["paper_buy_fee"], currency="BASE")
        state = tmp_path / "state"

        def supervisor() -> PaperSupervisor:
            return PaperSupervisor(
                Owner(state, cfg), tmp_path / "work", clock=lambda: NOW, resume_after_reboot=True
            )

        first = supervisor()
        try:
            await first.start()
            await first.feed(facts(cfg) + facts(cfg, i=1, asset="PEER"))
            await first.control("resume", "test", "invented independent venues", confirmed=True)
            assert (await first.step())["working_orders"] == 36
            account = first.accounts["demo"]
            account.match(next(iter(account.orders)), NOW - 1, fee_cost="1")
            # Each charge is below the fill quantity. Together they leave no net base.
            account.trades[0]["fees"] = [
                {"currency": "COIN", "cost": "0.4"},
                {"currency": "COIN", "cost": "0.6"},
            ]
            assert account.total["COIN"] == 0
        finally:
            await first.close()

        reopened = supervisor()
        try:
            status = await reopened.start()
            assert status["recovery_hold"] and not status["running"]
            assert status["reconciled_venues"] == ["peer"] and posted(state) == []
            await reopened.control("emergency_halt", "test", "withdraw peer", confirmed=True)
            assert (await reopened.step())["recovery_hold"]
            account, peer = reopened.accounts.values()
            assert peer.calls["cancel"] == 18 and account.calls["cancel"] == 0
            assert all(o["status"] == "canceled" for o in peer.orders.values())

            account.trades[0]["fees"] = [{"currency": "COIN", "cost": "0.002"}]
            account.total["COIN"] = Fraction("0.998")
            account._changed("COIN/USDT")
            status = await reopened.step()
            assert status["markets"][0]["owned"] == "0.998"
            assert account.calls["cancel"] == 17 and not status["running"]
            assert posted(state) == account.trades
        finally:
            await reopened.close()

        recovered = supervisor()
        try:
            status = await recovered.start()
            assert status["markets"][0]["owned"] == "0.998" and status["emergency"]
            assert posted(state) == recovered.accounts["demo"].trades
        finally:
            await recovered.close()

    asyncio.run(run())


def test_later_buy_cannot_cover_an_earlier_sell_fee_in_recovery(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("demo", "peer"))
        c02 = c02_configuration()
        cfg.update(schema=c02["schema"], profile=c02["profile"])
        cfg["venues"][0]["paper_sell_fee"] = dict(cfg["paper_sell_fee"], currency="BASE", rate="0")
        state = tmp_path / "state"
        first = await service(tmp_path, cfg)
        try:
            listings = []
            for i, asset in enumerate(("COIN", "OTHER")):
                item, _, book = facts(cfg, i, asset)
                await first.feed([item, bars(book["market"]), book])
                listings.append([cfg["venues"][i]["id"], f"{asset}/USDT", asset, "USDT", NOW])
            await first.feed([dict(type="mr_listings", as_of_ms=NOW, rows=listings)])
            await first.control("resume", "test", "fund C02", confirmed=True)
            assert (await first.step())["selected_count"] == 2
            demo, peer = first.accounts.values()
            initial_buy, later_buy, *_ = demo.orders
            demo.match(initial_buy, NOW - 4)
            await first.step()
            (sell,) = [cid for cid, order in demo.orders.items() if order["side"] == "sell"]
            demo.match(later_buy, NOW - 1)
            demo.match(sell, NOW - 2, fee_cost="0.01")
            peer.match(next(iter(peer.orders)), NOW - 3)
            # Final balances agree. The SELL fee would overdraw COIN at
            # execution time, before the later BUY is available to fund it.
            assert demo.total["COIN"] == Fraction("0.99")
            held = await first.gateway.synchronize()
            assert held["recovery_hold"] and held["reconciled_venues"] == ["peer"]
            assert posted(state) == [demo.trades[0], peer.trades[0]]

            demo.trades[-1]["fees"][0]["cost"] = "0"
            demo.total["COIN"] = Fraction(1)
            demo._changed("COIN/USDT")
            recovered = await first.gateway.synchronize()
            assert not recovered["recovery_hold"]
            assert sorted(recovered["reconciled_venues"]) == ["demo", "peer"]
            expected = {(t["symbol"], t["id"]): t for t in demo.trades + peer.trades}
        finally:
            await first.close()

        reopened = await service(tmp_path, cfg)
        try:
            assert not reopened.status["recovery_hold"]
            fills = posted(state)
            assert len(fills) == 4 and {(t["symbol"], t["id"]): t for t in fills} == expected
            durable = reopened.owner._runtime.allocations["demo:COIN/USDT"].state["fills"]
            assert [fill["trade_id"] for fill in durable] == ["1", "3", "2"]
        finally:
            await reopened.close()

    asyncio.run(run())
