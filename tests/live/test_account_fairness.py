"""Private account reads share slots by page and retain only clean prefixes."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from grid.exchange.account_sync import AccountSync
from grid.exchange.spot import AccountRead, CCXTSpotTransport
from grid.live.owner import Owner
from grid.live.paper import MarketRefresh
from grid.live.supervisor import PaperSupervisor
from tests.live.test_account_sync import ROSTER, A, B, notice, venue_replies
from tests.live.test_seven_account_sync import image, native_id
from tests.live.test_supervision import VENUES, arm, facts, service, settings
from tests.native.test_runtime import NOW

pytestmark = pytest.mark.usefixtures("empty_conditional_inventory")


def test_armed_boot_uses_slow_private_proof_until_its_hard_age(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, VENUES)
        now = NOW

        def reboot() -> PaperSupervisor:
            return PaperSupervisor(
                Owner(tmp_path / "state", cfg),
                tmp_path / "work",
                resume_after_reboot=True,
                clock=lambda: now,
            )

        seed = reboot()
        try:
            await seed.start()
            armed = await seed.control("resume", "test", "paper startup", confirmed=True)
            assert armed["running"] and armed["restart_armed"]
        finally:
            await seed.close()

        worker = reboot()
        account = worker.accounts["htx"]
        roster = {symbol: native_id("htx", symbol) for symbol in (A, B)}
        orders = CCXTSpotTransport("htx", account.account, mock_responses=[])
        replies = await image(account, roster)
        transport = CCXTSpotTransport("htx", account.account, mock_responses=replies)
        exchange = transport._exchange
        delayed = 0

        async def paced(*args: Any, **kwargs: Any) -> Any:
            nonlocal delayed, now
            if kwargs.get("stream") == "trades" and len(transport._replies or ()) == 1:
                delayed += 1
                await asyncio.sleep(0.3)  # Exceed this test's 0.2 s mutation deadline.
                now += 16_000  # Compress the full audit's logical age into the short test.
            return await exchange(*args, **kwargs)

        monkeypatch.setattr(transport, "_exchange", paced)
        worker.gateway.timeout_seconds = 0.2
        try:
            sync = await worker.watch_paper_account(orders, transport, roster)
            status = await worker.start()
            assert status["running"] and status["restart_armed"] and not status["recovery_hold"]
            assert set(status["reconciled_venues"]) == set(VENUES)
            assert status["funds"] == armed["funds"]
            assert delayed == 1 and not transport._replies and not orders._replies
            assert sync.pending and sync.proof_current
            assert await worker._allow_placement()

            assert transport._replies is not None
            transport._replies.extend(replies)
            assert (await worker.step())["running"]
            assert delayed == 2 and sync.pending and sync.proof_current
            assert not worker._boot_resume_pending

            now += 14_001
            assert sync.pending and not sync.proof_current
            with pytest.raises(MarketRefresh):
                await worker._allow_placement()
            assert all(a.calls["place"] == a.calls["cancel"] == 0 for a in worker.accounts.values())
        finally:
            await worker.close()

    asyncio.run(run())


@pytest.mark.parametrize("source", ["paper", "fixture"])
def test_throttled_account_releases_the_only_slot_for_a_private_peer(
    tmp_path: Path, source: str
) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path, ("bitfinex", "okx")))
        slow, peer = s.accounts.values()
        t = CCXTSpotTransport("bitfinex", slow.account, mock_responses=venue_replies("bitfinex"))
        try:
            if source == "fixture":
                slow.use_mock_read(
                    AccountRead(t, {A: native_id("bitfinex", A)}, revision=lambda: slow.revision)
                )
            okx = CCXTSpotTransport("okx", peer.account, mock_responses=venue_replies("okx"))
            sync = await s.watch_account(okx, ROSTER)
            s.gateway.concurrency = 1
            s.gateway.timeout_seconds = 0.25
            slow.throttle(30000)
            prior = slow.calls["account"]
            held = await s.gateway.synchronize()
            assert held["recovery_hold"] and held["reconciled_venues"] == ["okx"]
            assert not sync.pending and not okx._replies
            assert slow.calls["account"] == prior
        finally:
            slow._next = 0
            await t.close()
            await s.close()

    asyncio.run(run())


def test_throttled_emergency_read_cannot_block_peer_cancels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("bitfinex", "okx"))
        s = await service(tmp_path, cfg)
        slow, peer = s.accounts.values()
        try:
            await s.feed(facts(cfg) + facts(cfg, 1, "OTHER"))
            await s.control("resume", "test", "setup", confirmed=True)
            assert (await s.step())["working_orders"] == 36
            await s.control("emergency_halt", "test", "withdraw", confirmed=True)
            status = await s.owner.call({"type": "account_hold"})
            assert next(iter(status["commands"].values()))["venue"] == slow.venue
            order = []
            prove, cancel = slow.emergency_open, peer.cancel

            async def delayed(symbol: str, raw_id: str) -> dict[str, Any]:
                try:
                    return await prove(symbol, raw_id)
                finally:
                    order.append(slow.venue)

            async def withdraw(command: dict[str, Any]) -> dict[str, Any]:
                order.append(peer.venue)
                return await cancel(command)

            monkeypatch.setattr(slow, "emergency_open", delayed)
            monkeypatch.setattr(peer, "cancel", withdraw)
            s.gateway.concurrency = 1
            s.gateway.timeout_seconds = 0.5
            slow.throttle(30000)
            await s.gateway._withdraw(status, {slow.venue, peer.venue})
            assert order == [peer.venue] * 18 + [slow.venue]
            assert not slow.calls["cancel"] and peer.calls["cancel"] == 18
            slow._next = 0
            after = await s.gateway.synchronize()
            assert after["emergency"] and after["working_orders"] == 18
            assert {cmd["venue"] for cmd in after["commands"].values()} == {slow.venue}
        finally:
            slow._next = 0
            await s.close()

    asyncio.run(run())


def test_paused_throttle_before_first_page_yields_without_consuming_hints(tmp_path: Path) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path, ("bitfinex", "okx")))
        slow, peer = s.accounts.values()
        try:
            t = CCXTSpotTransport(
                "bitfinex", slow.account, mock_responses=venue_replies("bitfinex") * 2
            )
            pages = venue_replies("okx")
            okx = CCXTSpotTransport("okx", peer.account, mock_responses=pages * 2 + pages[:1])
            audit = await s.watch_account(t, {A: native_id("bitfinex", A)})
            scoped = await s.watch_account(okx, ROSTER)
            s.gateway.concurrency = 1
            assert not (await s.gateway.synchronize())["recovery_hold"]
            audit.stream.inject("balance", {"total": {"USDT": "10000"}})
            scoped.stream.inject("orders", [notice()])
            s.gateway.timeout_seconds = 0.5
            slow.throttle(30000)
            prior = slow.calls["account"]
            held = await s.gateway.synchronize()
            assert held["hold_reason"] == "account recovery in progress"
            assert held["reconciled_venues"] == ["okx"] and not scoped.pending
            assert audit.stream.dirty.is_set() and audit.pending and not audit.full_pending
            assert slow.calls["account"] == prior and t._replies and len(t._replies) == 4
            slow._next = 0
            healed = await s.gateway.synchronize()
            assert not healed["recovery_hold"] and not healed["running"]
            assert not t._replies and not okx._replies and not audit.pending
            assert audit.status()["last_read"] == "full" and scoped.status()["requests"] == 1
        finally:
            slow._next = 0
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("first_page", [True, False])
@pytest.mark.parametrize("event", ["gap", "disconnect", "reconnect"])
def test_private_disconnect_interrupts_throttled_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_page: bool, event: str
) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path, ("okx", "gate")))
        a = s.accounts["okx"]
        pages = venue_replies("okx")
        prefix = [] if first_page else pages[:1]
        t = CCXTSpotTransport("okx", a.account, mock_responses=pages + prefix + pages)
        try:
            sync = await s.watch_account(t, ROSTER)
            await arm(s.owner, await s.gateway.synchronize())
            prior = a.calls["account"]
            sync.stream.inject("orders", [notice()])
            waiting = asyncio.Event()
            check = sync.check_pacing

            def throttle() -> None:
                check()
                if first_page or sync.continuation is not None:
                    a.throttle(30_000)
                    waiting.set()

            with monkeypatch.context() as patch:
                patch.setattr(sync, "check_pacing", throttle)
                async with asyncio.timeout(2):
                    read = asyncio.create_task(s.gateway.synchronize())
                    await waiting.wait()
                    slot = a._next
                    # Both a queued hint and a clean symbol prefix must wake on loss.
                    if event == "gap":
                        sync.stream.inject("gap")
                    else:
                        a.disconnect()
                        if event == "reconnect":
                            a.reconnect()
                    held = await read
            assert held["recovery_hold"] and not held["running"]
            assert held["reconciled_venues"] == ["gate"] and held["account_checked_ms"] is None
            assert a._next == slot and a.calls["account"] == prior + len(prefix)
            assert sync.status()["requests"] == len(prefix)
            assert sync.pending and sync.continuation is None
            assert t._replies and len(t._replies) == len(pages)
            if event == "gap":
                assert sync.degraded and sync.status()["retry_ms"] is not None
            if not a.connected:
                a.reconnect()
            a._next = 0  # Simulate expiry of Retry-After.
            healed = await s.gateway.synchronize()
            assert not healed["recovery_hold"] and not healed["running"]
            assert sync.status()["last_read"] == "full" and not t._replies
        finally:
            a._next = 0
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("slots", [1, 2])
def test_private_pages_take_turns_within_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slots: int
) -> None:
    async def run() -> None:
        venues = ("htx", "okx", "gate")
        s = await service(tmp_path, settings(tmp_path, venues))
        order = []
        active = peak = 0
        original = AccountSync.advance

        async def counted(sync: AccountSync, **kwargs: Any) -> dict[str, Any] | None:
            nonlocal active, peak
            assert kwargs["max_pages"] == 1
            order.append(sync.venue)
            active += 1
            peak = max(peak, active)
            try:
                await asyncio.sleep(0)
                return await original(sync, **kwargs)
            finally:
                active -= 1

        try:
            for venue, account in s.accounts.items():
                t = CCXTSpotTransport(venue, account.account, mock_responses=venue_replies(venue))
                await s.watch_account(t, {A: ROSTER[A]})
            s.gateway.concurrency = slots
            monkeypatch.setattr(AccountSync, "advance", counted)
            status = await s.gateway.synchronize()
            assert not status["recovery_hold"]
            assert peak == slots and not active
            assert set(order[:3]) == set(venues) and len(order) == 21
            assert [order.count(v) for v in venues] == [5, 10, 6]
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["paced", "running", "immediate", "quiet"])
def test_only_a_slow_paused_audit_yields_to_a_changed_peer(tmp_path: Path, mode: str) -> None:
    async def run() -> None:
        now = NOW
        s = await service(tmp_path, settings(tmp_path, ("htx", "okx")), lambda: now)
        slow, peer = s.accounts.values()
        htx = CCXTSpotTransport("htx", slow.account, mock_responses=venue_replies("htx") * 2)
        pages = venue_replies("okx")
        okx = CCXTSpotTransport(
            "okx", peer.account, mock_responses=pages + (pages[:1] if mode == "quiet" else pages)
        )
        try:
            audit = await s.watch_account(htx, {A: "btcusdt"})
            scoped = await s.watch_account(okx, ROSTER)
            s.gateway.concurrency = 1
            initial = await s.gateway.synchronize()
            assert not initial["recovery_hold"]
            if mode == "running":
                await arm(s.owner, initial)
            if mode != "immediate":
                slow.rate = 10
            now += 100
            audit.stream.inject("balance", {"total": {"USDT": "10000"}})
            if mode != "quiet":
                scoped.stream.inject("orders", [notice()])
            outcome = await s.gateway.synchronize()
            assert not okx._replies and not scoped.pending
            if mode == "paced":
                assert outcome["hold_reason"] == "account recovery in progress"
                assert outcome["reconciled_venues"] == ["okx"]
                assert outcome["account_checked_ms"] is None and not outcome["running"]
                assert audit.full_pending and audit.status()["requests"] == 1
                assert htx._replies and len(htx._replies) == 3
                assert okx._replies is not None
                okx._replies.extend(pages[:1])
                now += 100
                outcome = await s.gateway.synchronize()
                assert scoped.status()["requests"] == 1 and not okx._replies
            assert not outcome["recovery_hold"] and outcome["running"] == (mode == "running")
            assert audit.status()["full_ms"] == NOW + 100
            assert audit.status()["requests"] == 5 and not audit.full_pending
            assert not htx._replies
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("venue", VENUES)
def test_running_scoped_read_restarts_during_slow_peer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, venue: str
) -> None:
    async def run() -> None:
        now = NOW
        s = await service(tmp_path, settings(tmp_path, (venue, "peer")), lambda: now)
        fast, slow = s.accounts.values()
        roster = {symbol: native_id(venue, symbol) for symbol in ROSTER}
        one = venue_replies(venue)
        full = one
        if venue == "htx":
            full = one + one[-1:]
        if venue == "kucoin":
            full = one[:1] + [p for page in one[1:] for p in (page, page)]
        t = CCXTSpotTransport(venue, fast.account, mock_responses=full + one * 3)
        try:
            sync = await s.watch_account(t, roster)
            await arm(s.owner, await s.gateway.synchronize())
            now += 100
            sync.stream.inject("orders", [notice()])
            original = slow.snapshot
            wallet = t.balances

            async def obsolete(**kwargs: Any) -> dict[str, Any]:
                result = await wallet(**kwargs)
                if sync.stream.revision < 3:
                    # Delivery with this wallet must never reach the writer.
                    return {}
                return result

            async def change() -> dict[str, Any]:
                for revision in (1, 2):
                    while not sync.current or sync.stream.revision != revision:
                        await asyncio.sleep(0.001)
                    sync.stream.inject("trades", [notice()])
                return await original()

            monkeypatch.setattr(slow, "snapshot", change)
            monkeypatch.setattr(t, "balances", obsolete)
            async with asyncio.timeout(3):
                result = await s.gateway.synchronize()
            assert result["running"] and not result["recovery_hold"]
            assert result["account_checked_ms"] == NOW
            assert sync.status()["requests"] == 12 + {"bingx": 3, "kucoin": 6}.get(venue, 0)
            assert sync.status()["last_read"] == "symbols"
            assert sync.stream.revision == 3 and not sync.pending and not t._replies
            assert slow.calls["account"] == 3  # startup, baseline and this read
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["other_market", "budget", "gap", "malformed", "limit"])
def test_running_retry_keeps_coverage_and_slice_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path, ("okx", "gate")))
        fast, slow = s.accounts.values()
        one = venue_replies("okx")
        t = CCXTSpotTransport("okx", fast.account, mock_responses=one + one)
        try:
            sync = await s.watch_account(t, ROSTER)
            await arm(s.owner, await s.gateway.synchronize())
            sync.stream.inject("orders", [notice()])
            assert t._replies is not None
            if change == "budget":
                fast.rate = 1
                fast.weights["account"] = 2  # Five pages total including the first four.

                async def pace(method: str) -> None:
                    assert method == "account"

                monkeypatch.setattr(fast, "pace", pace)
            t._replies.extend([{}] if change == "malformed" else one * 2)
            original = slow.snapshot

            async def change_while_paging() -> dict[str, Any]:
                for _ in range(3 if change == "limit" else 1):
                    while not sync.current:
                        await asyncio.sleep(0.001)
                    if change == "gap":
                        sync.stream.inject("gap")
                    else:
                        sync.stream.inject("orders", [notice(B if change == "other_market" else A)])
                return await original()

            monkeypatch.setattr(slow, "snapshot", change_while_paging)
            async with asyncio.timeout(3):
                status = await s.gateway.synchronize()
            if change == "other_market":
                assert status["running"] and not status["recovery_hold"]
                assert sync.status()["last_read"] == "full"
                assert len(t._replies) == 4
                return
            assert not status["running"] and status["recovery_hold"]
            assert status["reconciled_venues"] == ["gate"] and sync.pending
            assert status["account_checked_ms"] is None
            if change == "budget":
                assert len(t._replies) == 7 and sync.continuation == 0
                monkeypatch.setattr(slow, "snapshot", original)
                done = await s.gateway.synchronize()
                assert not done["recovery_hold"] and not done["running"]
                assert len(t._replies) == 4 and not sync.pending
            elif change == "gap":
                assert len(t._replies) == 8 and sync.degraded
            else:
                assert not t._replies and sync.continuation is None
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("running", [False, True])
def test_repeated_late_pushes_back_off_only_the_stale_venue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, running: bool
) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path, ("okx", "gate")))
        fast, slow = s.accounts.values()
        one = venue_replies("okx")
        t = CCXTSpotTransport("okx", fast.account, mock_responses=one * 5)
        try:
            sync = await s.watch_account(t, ROSTER)
            initial = await s.gateway.synchronize()
            assert not initial["recovery_hold"]
            if running:
                await arm(s.owner, initial)
                sync.stream.inject("orders", [notice()])
            else:
                sync.stream.inject("balance", {"total": {"USDT": "10000"}})

            original = slow.snapshot
            conflicts = []

            async def late_pushes() -> dict[str, Any]:
                # Running permits two scoped restarts. A paused full audit
                # discards its whole prefix and waits for the next round.
                for _ in range(3 if running else 1):
                    while not sync.current:
                        await asyncio.sleep(0.001)
                    conflicts.append(sync.status()["revision_conflicts"])
                    sync.stream.inject("orders", [notice()])
                    sync.stream.inject("trades", [notice()])
                return await original()

            ticks = time.monotonic_ns()
            with monkeypatch.context() as patch:
                patch.setattr(
                    "grid.exchange.account_sync.time",
                    SimpleNamespace(monotonic_ns=lambda: ticks, monotonic=time.monotonic),
                )
                patch.setattr(slow, "snapshot", late_pushes)
                async with asyncio.timeout(3):
                    for _ in range(1 if running else 3):
                        result = await s.gateway.synchronize()
                        assert result["recovery_hold"] and not result["running"]
                        assert result["reconciled_venues"] == ["gate"]
                        assert result["account_checked_ms"] is None
                assert conflicts == [0, 1, 2]
                assert sync.status()["revision_conflicts"] == 3
                assert sync.cooldown_ms() == sync.refresh_ms() == 25
                assert sync.pending and not sync.current and sync.continuation is None

                patch.setattr(slow, "snapshot", original)
                assert t._replies is not None and len(t._replies) == len(one)
                pending = await s.gateway.synchronize()
                assert pending["hold_reason"] == "account recovery in progress"
                assert pending["reconciled_venues"] == ["gate"] and len(t._replies) == len(one)
                ticks += 25_000_000
                recovered = await s.gateway.synchronize()
                assert not recovered["recovery_hold"] and not recovered["running"]
                assert sync.status()["last_read"] == "full" and not t._replies
                assert sync.status()["revision_conflicts"] == 0 and not sync.pending
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("accepted", [False, True])
def test_late_push_is_charged_once_even_if_the_writer_accepted(accepted: bool) -> None:
    async def run() -> None:
        t = CCXTSpotTransport("okx", "invented", mock_responses=venue_replies("okx") * 2)
        sync = AccountSync(t, ROSTER, max_age_ms=30000, clock=lambda: NOW)
        try:
            await sync.start()
            assert await sync.advance(16)
            sync.acknowledge(False)
            assert sync.status()["revision_conflicts"] == 0  # Stable rejection.
            assert await sync.advance(16)
            sync.stream.inject("orders", [notice()])
            sync.acknowledge(accepted)
            sync.acknowledge(False)
            assert sync.status()["revision_conflicts"] == 1 and not sync.cooldown_ms()
            assert sync.pending and sync.status()["full_ms"] is None
        finally:
            await sync.close()
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("end", ["quiet", "busy", "gap"])
def test_unscoped_burst_bounds_full_retries_without_holding_peer_cancels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, end: str
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("gate", "htx"))
        s = await service(tmp_path, cfg)
        peer, busy = s.accounts.values()
        s.gateway.concurrency = 1
        pages = venue_replies("htx")
        full = pages + pages[-1:]
        t = CCXTSpotTransport("htx", busy.account, mock_responses=full + pages[:1] * 3 + full)
        try:
            await s.feed(facts(cfg))
            await s.control("resume", "test", "setup", confirmed=True)
            assert (await s.step())["working_orders"] == 18
            sync = await s.watch_account(t, {A: "btcusdt", B: "ethusdt"})
            assert not (await s.gateway.synchronize())["recovery_hold"]
            assert not sync.pending
            before = busy.calls["account"]
            ticks = time.monotonic_ns()
            clock = SimpleNamespace(monotonic_ns=lambda: ticks, monotonic=time.monotonic)
            monkeypatch.setattr("grid.exchange.account_sync.time", clock)
            monkeypatch.setattr("grid.exchange.account_stream.time", clock)

            def push() -> None:
                sync.stream.inject("balance", {"total": {"USDT": "10000"}})

            wallet = t.balances

            async def superseded(**kwargs: Any) -> dict[str, Any]:
                result = await wallet(**kwargs)
                push()
                return result

            push()
            assert sync.pending and not sync.cooldown_ms()
            with monkeypatch.context() as patch:
                patch.setattr(t, "balances", superseded)
                for _ in range(3):
                    held = await s.gateway.synchronize()
                    assert held["recovery_hold"] and held["reconciled_venues"] == ["gate"]
            assert sync.cooldown_ms() == 25 and not sync.current
            ticks += 10_000_000
            push()
            ticks += 15_000_000  # The first retry would be due now.
            assert sync.refresh_ms() == sync.cooldown_ms() == 135
            await s.control("emergency_halt", "test", "withdraw", confirmed=True)
            halted = await s.step()
            assert halted["emergency"] and halted["recovery_hold"] and not halted["running"]
            assert peer.calls["cancel"] == 18 and not halted["working_orders"]
            assert busy.calls["account"] == before + 3 and sync.pending

            if end == "gap":
                sync.stream.inject("gap")
                assert sync.degraded and sync.cooldown_ms() == 0 and sync.refresh_ms() == 1
                assert (await s.gateway.synchronize())["recovery_hold"]
            else:
                if end == "busy":
                    # A stream that never goes quiet cannot keep moving the deadline.
                    for _ in range(9):
                        ticks += 100_000_000
                        push()
                    assert sync.cooldown_ms() == 75
                ticks += sync.cooldown_ms() * 1_000_000
                assert not sync.cooldown_ms() and sync.refresh_ms() == 1
            assert t._replies is not None and len(t._replies) == len(full)
            healed = await s.gateway.synchronize()
            assert not healed["recovery_hold"] and not healed["running"]
            assert sync.status()["last_read"] == "full" and not sync.pending
            assert busy.calls["account"] == before + 3 + 6 and not t._replies
        finally:
            await s.close()

    asyncio.run(run())
