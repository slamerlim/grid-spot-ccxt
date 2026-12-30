"""End-to-end invented accounts. Network sockets are disabled by conftest."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from grid.live.execution import OfflineBatchGateway
from grid.live.owner import Owner
from grid.live.paper import PaperAccount, wire_id
from grid.live.store import StoreError, read_snapshot, restore
from grid.live.supervisor import PaperSupervisor
from tests.native.test_runtime import NOW, config, market

VENUES = ("okx", "htx", "gate", "xt", "bingx", "kucoin", "bitfinex")


def settings(root: Path, venues: tuple[str, ...] = ("demo",)) -> dict[str, Any]:
    cfg = config(root, len(venues))
    for name, row in zip(venues, cfg["venues"], strict=True):
        row.update(id=name, requests_per_second=100000)
    cfg["supervision"] = {
        "exit_timeout_ms": 120000,
        "max_exit_deviation": "0.02",
        "account_age_ms": 30000,
        "backup_interval_ms": 60000,
    }
    return cfg


def facts(
    cfg: dict[str, Any], i: int = 0, asset: str = "COIN", at: int = NOW
) -> list[dict[str, Any]]:
    m = dict(market(cfg, i, asset), product_verified=True, observed_ms=at)
    return [
        dict(type="market", market=m),
        dict(
            type="ohlcv",
            market=m["id"],
            observed_ms=at,
            rows=[
                [at - (3 - j) * 3600000, p, p, p, p] for j, p in enumerate(["100", "102", "100"])
            ],
        ),
        dict(
            type="book",
            market=m["id"],
            bid="100",
            ask="100.01",
            bids=[["100", "100"]],
            observed_ms=at,
        ),
    ]


async def arm(owner: Owner, status: dict[str, Any]) -> None:
    assert not status["recovery_hold"], status["hold_reason"]
    await owner.call(
        dict(
            type="resume",
            confirmed=True,
            actor="test",
            reason="invented",
            expected_sequence=status["sequence"],
        )
    )


def test_seven_intercepted_builders_partial_fills_and_late_cancel(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, VENUES)
        owner = Owner(tmp_path / "state", cfg)
        accounts = {v: PaperAccount(cfg, v) for v in VENUES}
        gateway = OfflineBatchGateway(owner, accounts, clock=lambda: NOW)

        async def advance() -> list[dict[str, Any]]:
            await owner.call(dict(type="tick", now_ms=NOW))
            commands: list[dict[str, Any]] = await owner.call(dict(type="ready_commands"))
            return commands

        async def send(commands: list[dict[str, Any]]) -> None:
            results = await gateway.dispatch_batch([c["id"] for c in commands])
            assert all(r["outcome"] == "reconciled" and not r["error"] for r in results), [
                r for r in results if r["error"]
            ][:5]

        try:
            for i in range(len(VENUES)):
                for event in facts(cfg, i, "COIN" + str(i)):
                    await owner.call(event)
            await arm(owner, await gateway.synchronize())
            buys = await advance()
            assert len(buys) == 126
            bitfinex = [c for c in buys if c["venue"] == "bitfinex"]
            assert len(bitfinex) == 18
            assert all(c["id"] == c["client_id"] and 0 < int(c["id"]) < 1 << 44 for c in bitfinex)
            for v, a in accounts.items():
                first = next(c for c in buys if c["venue"] == v)
                a.immediate[first["client_id"]] = dict(timestamp=NOW - 3)
            await send(buys)
            # Reopen the binary journal before any SELL is created. The
            # numeric wire IDs must survive and the next sequence must advance.
            await gateway.close()
            await owner.close()
            owner = Owner(tmp_path / "state", cfg)
            gateway = OfflineBatchGateway(owner, accounts, clock=lambda: NOW)
            await arm(owner, await gateway.synchronize())
            sells = await advance()
            assert len(sells) == 7 and all(c["side"] == "sell" for c in sells)
            sell = next(c for c in sells if c["venue"] == "bitfinex")
            assert int(sell["client_id"]) > max(int(c["id"]) for c in buys)
            await send(sells)
            for v, a in accounts.items():
                s = next(c["client_id"] for c in sells if c["venue"] == v)
                assert a.orders[s]["clientOrderId"] == wire_id(v, s)
                second = next(c for c in buys if c["venue"] == v and c["amount"] == "2")
                await owner.call(
                    dict(
                        type="book",
                        market=second["market"],
                        bid="90",
                        ask="90.01",
                        bids=[["90", "100"]],
                        observed_ms=NOW,
                    )
                )
                a.match(second["client_id"], NOW - 2, amount="1")
                a.on_cancel[s] = dict(timestamp=NOW - 1, amount="0.5")
            status = await gateway.synchronize()
            assert not status["recovery_hold"]
            cancels = await advance()
            assert len(cancels) == 7 and all(c["kind"] == "Cancel" for c in cancels)
            cancel = next(c for c in cancels if c["venue"] == "bitfinex")
            assert cancel["client_id"] == sell["client_id"] != cancel["id"]
            await send(cancels)
            new = await advance()
            assert len(new) == 7 and all(c["side"] == "sell" and c["amount"] == "1" for c in new)
            replacement = next(c for c in new if c["venue"] == "bitfinex")
            assert int(replacement["client_id"]) > int(cancel["id"])
            await send(new)
            for a in accounts.values():
                assert (
                    sum(o["side"] == "sell" and o["status"] == "open" for o in a.orders.values())
                    == 1
                )
        finally:
            await gateway.close()
            await asyncio.gather(*(a.close() for a in accounts.values()))
            await owner.close()

    asyncio.run(run())


async def service(
    root: Path, cfg: dict[str, Any], clock: Callable[[], int] = lambda: NOW, state: str = "state"
) -> PaperSupervisor:
    worker = PaperSupervisor(Owner(root / state, cfg), root / "work", clock=clock)
    await worker.start()
    return worker


async def launch(worker: PaperSupervisor) -> PaperAccount:
    await worker.feed(facts(worker.cfg))
    await worker.control("resume", "operator", "paper drill", confirmed=True)
    status = await worker.step()
    assert status["working_orders"] == 18
    return worker.accounts["demo"]


def test_boot_waits_for_complete_reconciliation_before_resuming(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)

        def supervisor(state: str) -> PaperSupervisor:
            return PaperSupervisor(
                Owner(tmp_path / state, cfg),
                tmp_path / "work",
                resume_after_reboot=True,
                clock=lambda: NOW,
            )

        first = supervisor("state")
        try:
            assert not (await first.start())["running"]
            venue = await launch(first)
            venue.disconnect()
            venue.match(next(iter(venue.orders)), NOW - 1)
        finally:
            await first.close()

        restarted = supervisor("state")
        try:
            status = await restarted.start()
            assert status["restart_armed"] and status["recovery_hold"] and not status["running"]
            venue = restarted.accounts["demo"]
            assert not venue.calls["place"] and (await restarted.step())["recovery_hold"]
            venue.reconnect()
            status = await restarted.step()
            assert status["running"] and not status["recovery_hold"]
            assert status["markets"][0]["owned"] == "1"
            assert venue.calls.get("place") == 1
            await restarted.backup()
            assert restarted.backup_path is not None
            assert restore(restarted.backup_path, tmp_path / "copy")["backup_verified"]
        finally:
            await restarted.close()

        copy = supervisor("copy")
        try:
            status = await copy.start()
            assert not status["running"] and not status.get("restart_armed")
            assert not status["recovery_hold"] and status["markets"][0]["owned"] == "1"
            assert not copy.accounts["demo"].calls["place"]
            await copy.control("resume", "operator", "restored state accepted", confirmed=True)
        finally:
            await copy.close()
        rearmed = supervisor("copy")
        try:
            assert (await rearmed.start())["running"]
            assert not rearmed.accounts["demo"].calls["place"]
        finally:
            await rearmed.close()

    asyncio.run(run())


def test_disconnect_fill_reconnect_restore_and_controls(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg)
        try:
            a = await launch(s)
            a.disconnect()
            a.match(next(iter(a.orders)), NOW - 1)
            held = await s.step()
            assert (
                held["recovery_hold"] and not held["running"] and held["markets"][0]["owned"] == "0"
            )
            assert s.alerts["account_hold"] == 1
            a.reconnect()
            recovered = await s.step()
            assert not recovered["running"] and not recovered["recovery_hold"]
            assert recovered["markets"][0]["owned"] == "1"
            await s.control("resume", "operator", "rechecked", confirmed=True)
            assert (await s.step())["working_orders"] == 18
            await s.control("cancel_buys", "operator", "withdraw", confirmed=True)
            paused = await s.step()
            assert paused["buy_paused"] and paused["working_orders"] == 1
            assert (
                sum(o["side"] == "sell" and o["status"] == "open" for o in a.orders.values()) == 1
            )
        finally:
            await s.close()
        assert s.backup_path
        monitor = read_snapshot(tmp_path / "work", "monitor.bin")
        assert monitor["stopping"] and not monitor["status"]["running"]
        assert restore(s.backup_path, tmp_path / "copy")["backup_verified"]
        clone = await service(tmp_path, cfg, state="copy")
        try:
            assert not clone.status["running"] and not clone.status["recovery_hold"]
            assert clone.status["working_orders"] == 1 and clone.status["buy_paused"]
            await clone.control("emergency_halt", "operator", "drill", confirmed=True)
            halted = await clone.step()
            assert halted["emergency"] and not halted["working_orders"]
            assert halted["markets"][0]["owned"] == "1"
        finally:
            await clone.close()
        with pytest.raises(StoreError):
            restore(s.backup_path, tmp_path / "copy")

    asyncio.run(run())


@pytest.mark.parametrize(
    "defect",
    [
        "extra",
        "missing",
        "drift",
        "id",
        "fees",
        "same_time",
        "changed",
        "omitted",
        "oversize",
        "unknown",
    ],
)
def test_external_discrepancy_holds_without_duplicate_or_retry(tmp_path: Path, defect: str) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg)
        try:
            a = await launch(s)
            one, two = list(a.orders)[:2]
            if defect == "extra":
                a.orders["extra"] = dict(a.orders[one], clientOrderId="extra", id="300")
            elif defect == "missing":
                del a.orders[one]
            elif defect == "drift":
                a.total["USDT"] += 1
            elif defect == "id":
                a.orders[one]["clientOrderId"] = "bad"
            elif defect == "oversize":
                a.orders[one]["amount"] = "99"
            elif defect == "unknown":
                a.orders[one]["status"] = "unknown"
            else:
                a.match(one, NOW - 1)
                if defect == "same_time":
                    a.match(two, NOW - 1)
                elif defect == "fees":
                    a.trades[0]["fees"] = []
                elif defect == "omitted":
                    a.trades.clear()
                else:
                    assert not (await s.gateway.synchronize())["recovery_hold"]
                    a.trades[0]["price"] = "99"
                    a.trades[0]["cost"] = "99"
            state = await s.gateway.synchronize()
            assert state["recovery_hold"] and not state["running"]
            assert state["markets"][0]["owned"] == ("1" if defect == "changed" else "0")
            assert (await s.step())["recovery_hold"]
            assert a.calls["place"] == 18
        finally:
            await s.close()

    asyncio.run(run())


def test_lost_submit_and_cancel_resolved_only_from_account(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg)
        try:
            await s.feed(facts(cfg))
            await s.control("resume", "test", "paper", confirmed=True)
            await s.owner.call(dict(type="tick", now_ms=NOW))
            buy = (await s.owner.call(dict(type="ready_commands")))[0]
            a = s.accounts["demo"]
            client = buy["client_id"]
            a.lose_reply.add(client)
            result = await s.gateway.dispatch_batch([buy["id"]])
            assert result[0]["outcome"] == "reconciled" and result[0]["error"] == "TimeoutError"
            assert a.calls["place"] == 1
            await s.control("cancel_buys", "test", "drill", confirmed=True)
            a.lose_reply.add(client)
            a.on_cancel[client] = dict(timestamp=NOW)
            status = await s.step()
            assert status["markets"][0]["owned"] == "1" and not status["recovery_hold"]
            assert a.calls["place"] == 2 and a.calls["cancel"] == 1
            assert status["working_orders"] == 1
            assert (await s.step())["working_orders"] == 1
        finally:
            await s.close()

    asyncio.run(run())


def test_observed_fee_excess_is_recorded_and_holds(tmp_path: Path) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path))
        try:
            a = await launch(s)
            a.match(next(iter(a.orders)), NOW, fee_cost="1")
            state = await s.step()
            assert state["recovery_hold"] and state["markets"][0]["owned"] == "1"
            assert state["markets"][0]["reconcile_reason"] == "actual fee exceeds forecast"
            assert (await s.step())["recovery_hold"]
        finally:
            await s.close()

    asyncio.run(run())


def test_retire_on_rule_change_during_exposure(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg)
        try:
            a = await launch(s)
            changed = facts(cfg)[0]
            changed["market"]["rules"]["min_price"] = "95"
            await s.feed([changed])
            state = await s.step()
            assert state["markets"][0]["retired"]
            assert not state["working_orders"] and a.calls["cancel"] == 18
            assert a.calls["place"] == 18
        finally:
            await s.close()

    asyncio.run(run())


def test_catalogue_full_coverage_local_plus_pages_and_unknown_rules(tmp_path: Path) -> None:
    from tests.live.test_history_batches import inputs

    async def run() -> None:
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg)
        try:

            def raw(base: str) -> dict[str, Any]:
                return dict(
                    id=base + "-USDT",
                    symbol=base + "/USDT",
                    base=base,
                    quote="USDT",
                    baseId=base,
                    quoteId="USDT",
                    type="spot",
                    contract=False,
                    spot=True,
                    active=True,
                    precision=dict(price="0.01", amount="1"),
                    limits=dict(amount=dict(min="1"), cost=dict(min="85")),
                )

            rows = [raw("A" + str(i)) for i in range(48)]
            rows[-1]["limits"]["price"] = dict(min="95", max="110")
            rows[-2]["limits"].pop("cost")
            rows[-3]["active"] = False
            rows[-4]["quote"] = "BTC"
            rows[-6]["limits"].clear()
            rows[-7]["limits"].pop("amount")
            keys = await s.catalogue(
                dict(
                    venue="demo",
                    complete=True,
                    markets=rows,
                    observed_ms=NOW,
                    precision_mode=4,
                    verified_spot_ids=[r["id"] for r in rows if r != rows[-5]],
                )
            )
            assert len(keys) == 44
            assert {"demo:A46/USDT", "demo:A41/USDT"} <= keys
            assert "demo:A42/USDT" not in keys
            jobs = inputs(tmp_path, cfg)
            pages = []
            books = []
            for i in range(48):
                _, page, book = facts(cfg, asset="A" + str(i))
                if i in (44, 45):
                    continue
                if i >= 2:
                    pages.extend(
                        [dict(page, rows=page["rows"][:2]), dict(page, rows=page["rows"][2:])]
                    )
                books.append(book)
            await s.history(jobs, pages)
            await s.feed(books)
            await s.control("resume", "test", "broad", confirmed=True)
            result = await s.step()
            assert result["market_count"] == 46
            assert all(m["last_bar"] == NOW for m in result["markets"])
            reasons = {m["market"]: m["waiting"] for m in result["markets"]}
            assert reasons["demo:A47/USDT"] == "invalid_grid"
            assert reasons["demo:A42/USDT"] == reasons["demo:A43/USDT"] == "ineligible"
            missing = {m["market"]: m.get("missing_limits") for m in result["markets"]}
            assert missing["demo:A46/USDT"] == ["min_cost"]
            assert missing["demo:A41/USDT"] == ["min_amount"]
            assert result["selected_count"] == 40
            assert result["working_orders"] % 18 == 0
            assert s.accounts["demo"].calls["history"] == 88
        finally:
            await s.close()

    asyncio.run(run())


def test_stalled_tick_cannot_extend_placement_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    async def run() -> None:
        cfg = settings(tmp_path)
        cfg["book_age_ms"] = 25
        # Keep scheduler delays during setup outside the simulated quote age.
        now = time.monotonic_ns()
        monkeypatch.setattr(time, "monotonic_ns", lambda: now)
        s = await service(tmp_path, cfg)
        try:
            await s.feed(facts(cfg))
            await s.control("resume", "test", "stalled", confirmed=True)
            await s.owner.call(dict(type="tick", now_ms=NOW))
            first = (await s.owner.call(dict(type="ready_commands")))[0]
            await s.owner.call(dict(type="attempt", id=first["id"]))
            check = dict(type="send_check", id=first["id"])
            now += 24_000_000
            assert (await s.owner.call(check))["allowed"]
            now += 2_000_000
            assert not (await s.owner.call(check))["allowed"]
            await s.owner.call(dict(type="tick", now_ms=NOW))
            assert not (await s.owner.call(check))["allowed"]
            assert (await s.gateway.synchronize())["recovery_hold"]
            assert not s.accounts["demo"].orders
        finally:
            await s.close()

    asyncio.run(run())


def test_depth_valuation_marginal_limit_and_deadline(tmp_path: Path) -> None:
    async def run() -> None:
        now = NOW
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg, clock=lambda: now)
        try:
            a = await launch(s)
            a.match(next(iter(a.orders)), now)

            async def refresh(bids: list[list[str]]) -> dict[str, Any]:
                await s.feed(
                    [dict(facts(cfg)[2], bid="110", ask="111", bids=bids, observed_ms=now)]
                )
                return await s.step()

            for depth in ([["110", "0.5"]], [["110", "0.5"], ["107", "2"]]):
                assert (await refresh(depth))["cycles"]["*"]["signals"] == 0
            result = await refresh([["110", "0.5"], ["109", "1"]])
            assert result["cycles"]["*"]["signals"] == 1
            working = [o for o in a.orders.values() if o["status"] == "open"]
            assert (
                len(working) == 1 and working[0]["price"] == "109" and working[0]["side"] == "sell"
            )
            now += 120000
            expired = await refresh([["110", "2"]])
            assert expired["markets"][0]["waiting"] == "exit_deadline"
            assert expired["working_orders"] == 0 and s.alerts["exit_deadline"] == 1
        finally:
            await s.close()

    asyncio.run(run())


def test_actual_precision_guard_and_gate_encoding() -> None:
    from grid.exchange.order_audit import PaperBuilder

    async def run() -> None:
        for venue in ("gate", "bingx"):
            sdk = PaperBuilder(venue)
            try:
                cid = "g" + "a" * 26
                command = dict(
                    venue=venue,
                    client_id=cid,
                    symbol="CHECK/USDT",
                    order_type="limit",
                    side="buy",
                    price="123456789.12345677",
                    amount="0.00123456",
                )
                assert await sdk.prepare(command) == wire_id(venue, cid)
                assert (
                    sdk.recorder.frame
                    and "123456789.12345677" in sdk.recorder.frame["params"].values()
                )
            finally:
                await sdk.close()

    asyncio.run(run())


def test_event_packets_session_replay_and_periodic_backup(tmp_path: Path) -> None:
    from grid.live.store import Store, publish

    async def run() -> None:
        now = NOW
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg, clock=lambda: now)
        try:
            initial = s.backup_path
            packet = dict(
                session=s.session,
                sequence=1,
                events=facts(cfg),
                control=dict(action="resume", actor="test", reason="input", confirmed=True),
            )
            publish(s.workspace, "input.bin", packet)
            await s._poll()
            await s.step()
            await s._poll()
            assert s.last_input == 1 and s.accounts["demo"].calls["place"] == 18
            now += 60001
            await s.step()
            await s._collect_periodic_backup(wait=True)
            assert s.alerts["stale_book"] == 1
            assert (
                s.backup_path
                and s.backup_path != initial
                and Store.verify(s.backup_path, True)["backup_verified"]
            )
        finally:
            await s.close()
        s = await service(tmp_path, cfg, clock=lambda: now)
        try:
            await s._poll()
            assert s.last_input == 0 and not (await s.step())["running"]
        finally:
            await s.close()

    asyncio.run(run())


def test_independent_fees_and_minimum_funding(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("alpha", "beta"))
        for v in cfg["venues"]:
            v["allocated_usdt"] = "10000"
        cfg["venues"][0]["paper_buy_fee"] = dict(cfg["paper_buy_fee"], rate="0.01")
        s = await service(tmp_path, cfg)
        try:
            await s.feed(facts(cfg, 0, "AAA") + facts(cfg, 1, "BBB"))
            await s.control("resume", "test", "venue fees", confirmed=True)
            rows = (await s.step())["markets"]
            from fractions import Fraction

            assert Fraction(rows[0]["reserved_quote"]) > Fraction(rows[1]["reserved_quote"])
            for a in s.accounts.values():
                a.match(next(iter(a.orders)), NOW)
            assert not (await s.step())["recovery_hold"]
            assert s.accounts["alpha"].total["USDT"] == 9899
            assert s.accounts["beta"].total["USDT"] == Fraction("9899.8")
        finally:
            await s.close()
        cfg["venues"][0]["allocated_usdt"] = rows[1]["reserved_quote"]
        s = await service(tmp_path / "low", cfg)
        try:
            await s.feed(facts(cfg, 0, "AAA") + facts(cfg, 1, "BBB"))
            await s.control("resume", "test", "separate budgets", confirmed=True)
            status = await s.step()
            assert not s.accounts["alpha"].orders and len(s.accounts["beta"].orders) == 18
            assert status["markets"][0]["reserved_quote"] == "0"
        finally:
            await s.close()

    asyncio.run(run())


def test_pacing_and_cooldown_are_shared_only_within_venue(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("alpha", "beta"))
        cfg["venues"][0].update(requests_per_second=100, request_weights={"history": 3})
        a, b = (PaperAccount(cfg, v) for v in ("alpha", "beta"))
        loop = asyncio.get_running_loop()
        start = loop.time()
        await a.pace("history")
        await a.pace("cancel")
        assert loop.time() - start >= 0.028
        a.throttle(80)
        job = asyncio.create_task(a.pace("place"))
        await b.pace("place")
        assert not job.done()
        await job
        assert loop.time() - start >= 0.105
        assert a.calls["place"] == b.calls["place"] == 1

    asyncio.run(run())


def test_queued_cancel_removed_when_fill_wins(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg)
        try:
            a = await launch(s)
            await s.control("cancel_buys", "test", "withdraw", confirmed=True)
            first = next(iter(a.orders))
            a.match(first, NOW)
            status = await s.step()
            assert not status["commands"] and not status["recovery_hold"]
            assert a.calls["cancel"] == 17 and status["working_orders"] == 1
            assert a.orders[first]["status"] == "closed"
        finally:
            await s.close()

    asyncio.run(run())


def test_account_page_change_or_frozen_drift_stops_sends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path))
        try:
            a = await launch(s)
            old = a.snapshot

            async def unstable() -> dict[str, Any]:
                snapshot = await old()
                a.match(next(iter(a.orders)), NOW)
                return snapshot

            monkeypatch.setattr(a, "snapshot", unstable)
            assert (await s.gateway.synchronize())["recovery_hold"]

            async def frozen() -> dict[str, Any]:
                snapshot = await old()
                snapshot["balances"]["USDT"].update(free="9898.8", used="1")
                return snapshot

            monkeypatch.setattr(a, "snapshot", frozen)
            assert (await s.gateway.synchronize())["recovery_hold"]
            monkeypatch.setattr(a, "snapshot", old)
            state = await s.gateway.synchronize()
            assert not state["running"] and not state["recovery_hold"]
            assert state["markets"][0]["owned"] == "1"
        finally:
            await s.close()

    asyncio.run(run())


def test_sdk_refusal_does_not_send_any_grid_member(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from grid.exchange.order_audit import PaperBuilder

    async def run() -> None:
        cfg = settings(tmp_path, ("gate",))
        s = await service(tmp_path, cfg)
        old = PaperBuilder.prepare

        async def wrong(self: PaperBuilder, command: dict[str, Any]) -> str:
            return "bad" if command["order_id"] == 18 else await old(self, command)

        monkeypatch.setattr(PaperBuilder, "prepare", wrong)
        try:
            await s.feed(facts(cfg))
            await s.control("resume", "test", "unsupported", confirmed=True)
            state = await s.step()
            assert state["recovery_hold"] and state["hold_reason"] == "SDK preflight refused"
            assert all(c["status"] == "queued" for c in state["commands"].values())
            assert not s.accounts["gate"].orders and not s.accounts["gate"].calls["place"]
        finally:
            await s.close()

    asyncio.run(run())


def test_reopen_after_fill_commit_before_final_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from grid.live.owner import LiveError

    async def run() -> None:
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg)
        a = await launch(s)
        a.match(next(iter(a.orders)), NOW)
        await s._save_accounts()
        original = s.owner._runtime.store.append

        def crash(record: dict[str, Any]) -> None:
            original(record)
            if record.get("input", {}).get("type") == "fill":
                raise RuntimeError("lost reply after durable fill")

        monkeypatch.setattr(s.owner._runtime.store, "append", crash)
        try:
            with pytest.raises(LiveError, match="durable fill"):
                await s.gateway.synchronize()
        finally:
            await s.gateway.close()
            await a.close()
            await s.owner.close()
        recovered = await service(tmp_path, cfg)
        try:
            state = recovered.status
            assert not state["running"] and not state["recovery_hold"]
            assert state["markets"][0]["owned"] == "1"
            await recovered.control("resume", "test", "post-crash", confirmed=True)
            state = await recovered.step()
            assert state["working_orders"] == 18 and state["markets"][0]["owned"] == "1"
            assert recovered.accounts["demo"].calls["place"] == 1
        finally:
            await recovered.close()

    asyncio.run(run())


def test_open_cancel_ack_does_not_authorize_second_sell(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg)
        try:
            a = await launch(s)
            first, second = list(a.orders)[:2]
            a.match(first, NOW - 2)
            await s.step()
            sell = next(cid for cid, row in a.orders.items() if row["side"] == "sell")
            await s.feed([dict(facts(cfg)[2], bid="95", ask="95.01", bids=[["95", "10"]])])
            a.delay_cancel.add(sell)
            a.match(second, NOW - 1)
            status = await s.step()
            assert status["recovery_hold"] and a.calls["cancel"] == 1
            a.match(sell, NOW, amount="0.5")
            status = await s.step()
            assert status["markets"][0]["owned"] == "1.5"
            assert status["recovery_hold"] and a.calls["cancel"] == 1 and a.calls["place"] == 19
            a.finish_cancel(sell)
            status = await s.step()
            assert not status["running"] and not status["recovery_hold"]
            await s.control("resume", "test", "final", confirmed=True)
            await s.step()
            assert a.calls["place"] == 20 and a.calls["cancel"] == 1
            assert (
                sum(o["side"] == "sell" and o["status"] == "open" for o in a.orders.values()) == 1
            )
        finally:
            await s.close()

    asyncio.run(run())


def test_lost_first_reply_with_waiting_siblings_does_not_strand_grid(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg)
        try:
            s.gateway.per_venue = 1
            await s.feed(facts(cfg))
            await s.control("resume", "test", "delay", confirmed=True)
            await s.owner.call(dict(type="tick", now_ms=NOW))
            first = (await s.owner.call({"type": "ready_commands"}))[0]
            a = s.accounts["demo"]
            a.lose_reply.add(first["client_id"])
            result = await s.step()
            assert len(a.orders) == 1
            assert not result["running"] and not result["recovery_hold"]
            assert len(result["commands"]) == 17 and all(
                c["status"] == "queued" for c in result["commands"].values()
            )
            assert (await s.step())["working_orders"] == 18 and a.calls["place"] == 1
            await s.control("resume", "test", "rechecked", confirmed=True)
            status = await s.step()
            assert len(a.orders) == a.calls["place"] == 18 and not status["commands"]
        finally:
            await s.close()

    asyncio.run(run())


def test_interrupted_feed_skips_unavailable_data_and_needs_resume(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg)
        try:
            a = await launch(s)
            await s.feed(
                [
                    dict(type="disconnect", venue="demo"),
                    *facts(cfg),
                    dict(type="reconnect", venue="demo"),
                ]
            )
            state = await s.step()
            assert a.calls["feed_unavailable"] == 3
            assert not state["running"] and not state["recovery_hold"]
            before = s.backup_path
            await s.control("backup", "operator", "manual drill", confirmed=True)
            assert s.backup_path and s.backup_path != before
            assert a.calls["place"] == 18
        finally:
            await s.close()

    asyncio.run(run())


def test_unattended_tick_reports_new_selection_and_detached_idle_rows(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg)
        try:
            await s.feed([facts(cfg, asset="IDLE")[0], *facts(cfg)])
            await s.control("resume", "operator", "paper drill", confirmed=True)
            tick = dict(type="tick", now_ms=NOW, response="monitor")
            first = await s.owner.call(tick)
            selected, idle = first["markets"]
            assert selected["selected"] and selected["reserved_quote"] != "0"
            assert first["working_orders"] == 18 and first["selected_count"] == 1
            assert not idle["selected"] and first["history_waiting"] == 1
            current = await s.owner.call(tick)
            current["markets"][1].update(waiting="changed", selected=True)
            again = await s.owner.call(tick)
            assert again["markets"][1] == idle
            assert again["selected_count"] == again["history_waiting"] == 1
        finally:
            await s.close()

    asyncio.run(run())


def test_unattended_tick_preserves_monitor_and_full_status(tmp_path: Path) -> None:
    from grid.live.store import read_snapshot

    async def run() -> None:
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg)
        try:
            await launch(s)
            dormant = facts(cfg, asset="IDLE")[0]
            dormant["market"].update(eligible=False, rules=None, product_verified=False)
            await s.feed([dormant])
            s._monitor_only = True
            compact = await s.step()
            s._monitor_only = False
            first = read_snapshot(s.workspace, "monitor.bin")
            full = await s.owner.call({"type": "status"})
            assert full["sequence"] == compact["sequence"]
            assert compact["working_orders"] == full["working_orders"] == 18
            assert compact["market_count"] == full["market_count"] == 2
            idle = next(m for m in compact["markets"] if m["market"] == "demo:IDLE/USDT")
            assert "realized" not in idle and all("realized" in row for row in full["markets"])
            assert first["alerts"]["history_lag"] == 1
            assert first["alerts"]["unverified_product_or_rules"] == 1
            s.status = full
            s.monitor()
            second = read_snapshot(s.workspace, "monitor.bin")
            assert first["alerts"] == second["alerts"]
            assert first["status"] == second["status"]
            assert len(first["status"]["markets"]) == 1
            assert (await s.step())["markets"] == full["markets"]
        finally:
            await s.close()

    asyncio.run(run())
