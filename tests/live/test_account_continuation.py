"""A private read can span paced slices. Only a complete current delivery counts."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from grid.exchange.account_sync import AccountSync
from grid.exchange.spot import AccountRevisionChanged, CCXTSpotTransport
from grid.live.paper import PaperAccount, RecoveryPending
from tests.live.test_account_sync import ROSTER, A, empty, notice, venue_replies
from tests.live.test_seven_account_sync import native_id
from tests.live.test_supervision import VENUES, service, settings
from tests.native.test_runtime import NOW

pytestmark = pytest.mark.usefixtures("empty_conditional_inventory")


@pytest.mark.parametrize("running", [False, True])
@pytest.mark.parametrize("event", ["orders", "gap"])
def test_superseded_full_audit_releases_the_writer_before_next_venue_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, running: bool, event: str
) -> None:
    from tests.live.test_supervision import arm

    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path, ("okx", "gate")))
        a = s.accounts["okx"]
        t = CCXTSpotTransport("okx", a.account, mock_responses=empty() + empty()[:1] + empty())
        try:
            sync = await s.watch_account(t, ROSTER)
            baseline = await s.gateway.synchronize()
            if running:
                await arm(s.owner, baseline)
            sync.stream.inject("balance", {"total": {"USDT": "1"}})
            prior = a.calls["account"]
            wallet = t.balances

            async def delayed(**kwargs: Any) -> dict[str, Any]:
                result = await wallet(**kwargs)
                a.throttle(30000)
                return result

            with monkeypatch.context() as patch:
                patch.setattr(t, "balances", delayed)
                async with asyncio.timeout(2):
                    task = asyncio.create_task(s.gateway.synchronize())
                    while not sync.full_pending:
                        await asyncio.sleep(0.001)
                    slot = a._next
                    sync.stream.inject(event, [notice()])
                    held = await task
            assert held["recovery_hold"] and not held["running"]
            assert held["reconciled_venues"] == ["gate"] and held["account_checked_ms"] is None
            assert a._next == slot and a.calls["account"] == prior + 1
            assert sync.pending and not sync.full_pending and not sync.current
            assert t._replies is not None and len(t._replies) == 4
            if event == "gap":
                assert sync.degraded and sync.status()["retry_ms"] is not None
            else:
                assert sync.status()["revision_conflicts"] == 1
            a._next = 0  # Simulate expiry of the venue's Retry-After.
            healed = await s.gateway.synchronize()
            assert not healed["recovery_hold"] and not healed["running"]
            assert not t._replies and sync.status()["last_read"] == "full"
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("new_hint", ["none", "same", "balance", "gap"])
def test_paced_symbol_continuation_and_scope_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, new_hint: str
) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path, ("okx", "gate")))
        a = s.accounts["okx"]
        t = CCXTSpotTransport("okx", a.account, mock_responses=empty())
        assert t._replies is not None
        try:
            sync = await s.watch_account(t, ROSTER)
            assert not (await s.step())["recovery_hold"]

            async def pace(method: str) -> None:
                assert method == "account"

            monkeypatch.setattr(a, "pace", pace)
            a.rate = 1
            a.weights["account"] = 5
            sync.stream.inject("orders", [notice()])
            prefix = empty(total="1" if new_hint != "none" else "10000")[:2]
            t._replies.extend(prefix)
            held = await s.gateway.synchronize()
            assert held["hold_reason"] == "account recovery in progress"
            assert held["reconciled_venues"] == ["gate"] and held["account_checked_ms"] is None
            assert not await s.owner.call({"type": "ready_commands"})
            assert sync.pending and not sync.current and sync.continuation == 0
            assert sync.status()["requests"] == 2 and not t._replies
            if new_hint == "gap":
                sync.stream.inject("gap")
                gap = await s.gateway.synchronize()
                assert gap["recovery_hold"] and gap["reconciled_venues"] == ["gate"]
                assert sync.continuation is None and sync.degraded
                assert sync.status()["retry_ms"] is not None
            elif new_hint == "balance":
                sync.stream.inject("balance", {"total": {"USDT": "1"}})
            elif new_hint == "same":
                sync.stream.inject("trades", [notice()])
            t._replies.extend(empty()[2:] if new_hint == "none" else empty())
            remaining_slices = {"none": 0, "same": 1, "balance": 4, "gap": 4}[new_hint]
            for _ in range(remaining_slices):
                assert (await s.gateway.synchronize())["recovery_hold"]
            recovered = await s.gateway.synchronize()
            assert not recovered["recovery_hold"] and not recovered["running"]
            assert recovered["reconciled_venues"] == ["gate", "okx"]
            assert not t._replies and sync.continuation is None
            expected = "symbols" if new_hint in ("same", "none") else "full"
            assert sync.status()["last_read"] == expected
            assert (
                sync.status()["requests"]
                == {"none": 4, "same": 6, "balance": 12, "gap": 10}[new_hint]
            )
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("venue", VENUES)
def test_two_moving_wallets_restart_only_the_affected_symbol(
    venue: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        roster = {s: native_id(venue, s) for s in ROSTER}
        account = PaperAccount(settings(tmp_path, (venue,)), venue)
        one = venue_replies(venue)
        full = one
        if venue == "htx":
            full = one + one[-1:]
        if venue == "kucoin":
            full = one[:1] + [p for page in one[1:] for p in (page, page)]
        t = CCXTSpotTransport(venue, account.account, mock_responses=full + one[:1] * 2 + one)
        now = NOW
        sync = AccountSync(t, roster, max_age_ms=30000, clock=lambda: now)
        account._mock_source = True
        account.private_sync = sync
        try:
            await sync.start()
            account.acknowledge((await account.snapshot())["revision"])
            now += 1000
            initial = t.balances

            async def race(**kwargs: Any) -> dict[str, Any]:
                wallet = await initial(**kwargs)
                if sync.stream.revision < 2:
                    sync.stream.inject("trades", [notice()])
                return wallet

            # The first read was for a quiet peer. Both intervening
            # notifications must be accounted for before the writer can ACK.
            monkeypatch.setattr(t, "balances", race)
            delivery = await account.snapshot()
            assert delivery["read_symbols"] == [A] and delivery["since"] == 0
            assert delivery["revision"] == 2 and not t._replies
            assert delivery["stream_observed_ms"] == NOW
            assert sync.status()["requests"] == 6 + {"bingx": 1, "kucoin": 2}.get(venue, 0)
            assert sync.status()["revision_conflicts"] == 2
            assert sync.pending
            account.acknowledge(2)
            assert sync.status()["revision_conflicts"] == 0 and not sync.pending
        finally:
            await account.close()

    asyncio.run(run())


@pytest.mark.parametrize("during_pace", [True, False])
def test_continuous_updates_back_off_without_freezing_other_venues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, during_pace: bool
) -> None:
    async def run() -> None:
        a = PaperAccount(settings(tmp_path, ("okx",)), "okx")
        t = CCXTSpotTransport("okx", a.account, mock_responses=empty() + empty()[:1] * 3 + empty())
        wake = asyncio.Event()
        sync = AccountSync(t, ROSTER, max_age_ms=30000, clock=lambda: NOW, wake=wake)
        a._mock_source = True
        a.private_sync = sync
        try:
            await sync.start()
            a.acknowledge((await a.snapshot())["revision"])
            sync.stream.inject("orders", [notice()])
            initial = t.balances
            ticks = 123456
            with monkeypatch.context() as patch:
                patch.setattr("grid.exchange.account_sync.time.monotonic_ns", lambda: ticks)

                async def race(**kwargs: Any) -> dict[str, Any]:
                    wallet = await initial(**kwargs)
                    if not during_pace:
                        sync.stream.inject("trades", [notice()])
                    return wallet

                async def pace(method: str) -> None:
                    if during_pace and sync.status()["requests"] in (1, 2, 3):
                        sync.stream.inject("trades", [notice()])

                patch.setattr(t, "balances", race)
                patch.setattr(a, "pace", pace)
                with pytest.raises(AccountRevisionChanged):
                    await a.snapshot()
                assert sync.pending and not sync.current and sync.continuation is None
                assert sync.status()["requests"] == 3 and sync.status()["revision_conflicts"] == 3
                assert sync.refresh_ms() == 25
                wake.clear()
                sync.stream.inject("orders", [notice()])
                assert not wake.is_set()
                with pytest.raises(RecoveryPending):
                    await a.snapshot()
                assert t._replies is not None and len(t._replies) == 4
                ticks += 25_000_000
                assert sync.cooldown_ms() == 0 and sync.refresh_ms() == 1
            result = await a.snapshot()
            assert "since" not in result and not t._replies
            a.acknowledge(result["revision"])
            assert not sync.pending and sync.status()["revision_conflicts"] == 0
        finally:
            await a.close()

    asyncio.run(run())


def test_late_private_change_preserves_emergency_withdrawals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.live.test_emergency_recovery import halt

    async def run() -> None:
        from tests.live.test_supervision import facts

        cfg = settings(tmp_path, ("gate", "htx", "okx"))
        s = await service(tmp_path, cfg)
        healthy, interrupted, observed = s.accounts.values()
        t = CCXTSpotTransport("okx", observed.account, mock_responses=empty() * 2)
        entered = asyncio.Event()
        try:
            await s.feed(facts(cfg) + facts(cfg, 1, "OTHER"))
            await s.control("resume", "test", "setup", confirmed=True)
            assert (await s.step())["working_orders"] == 36
            sync = await s.watch_account(t, ROSTER)
            original = s.owner.call
            snapshot = interrupted.snapshot
            changed = False

            async def stall() -> dict[str, Any]:
                if not entered.is_set():
                    entered.set()
                    await asyncio.Event().wait()
                # Even the interrupted account has to re-prove open orders
                # before its cancellations. Both finish before this re-read.
                assert healthy.calls["cancel"] == interrupted.calls["cancel"] == 18
                return await snapshot()

            async def arriving(request: dict[str, Any]) -> Any:
                nonlocal changed
                result = await original(request)
                if request["type"] == "account_sync" and not changed:
                    assert result["hold_reason"] == "account recovery in progress"
                    assert result["reconciled_venues"] == ["gate", "okx"]
                    sync.stream.inject("orders", [notice()])
                    changed = True
                return result

            monkeypatch.setattr(interrupted, "snapshot", stall)
            monkeypatch.setattr(s.owner, "call", arriving)
            async with asyncio.timeout(5):
                task = asyncio.create_task(s.step())
                await entered.wait()
                while not sync.current:
                    await asyncio.sleep(0.001)
                halt(s)
                done = await task
            assert changed and done["emergency"] and not done["running"]
            assert not done["working_orders"] and not done["commands"]
            assert not observed.calls["cancel"] and not observed.calls["place"]
            assert healthy.calls["cancel"] == interrupted.calls["cancel"] == 18
            assert not t._replies and sync.status()["last_read"] == "full"
        finally:
            await s.close()

    asyncio.run(run())
