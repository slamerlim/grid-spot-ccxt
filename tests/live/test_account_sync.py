"""Private WS notifications invalidate facts. Only independently checked reads settle them."""

from __future__ import annotations

import asyncio
import copy
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from grid.exchange.account_sync import AccountSync
from grid.exchange.spot import CCXTSpotTransport
from grid.live.config import money, number
from grid.live.owner import Owner
from grid.live.paper import MarketRefresh, PaperAccount
from grid.live.store import read_snapshot, restore
from grid.live.supervisor import PaperSupervisor
from tests.live.test_account_stream import Wire
from tests.live.test_live_connections import fill, ok
from tests.live.test_private_spot import OKX_PENDING_QUERY
from tests.live.test_spot_snapshot import order
from tests.live.test_supervision import VENUES, facts, service, settings
from tests.native.test_runtime import NOW

pytestmark = pytest.mark.usefixtures("empty_conditional_inventory")

type Row = dict[str, Any]
A, B = "BTC/USDT", "ETH/USDT"
ROSTER = {A: "BTC-USDT", B: "ETH-USDT"}


def empty(*, count: int = 1, total: str = "10000") -> list[Row]:
    balance = dict(ccy="USDT", eq=total, availBal=total, frozenBal="0")
    return [ok([dict(details=[balance])]), *[ok([]) for _ in range(3 * count)]]


def notice(symbol: str = A) -> Row:
    return dict(id="101", symbol=symbol, order="1", amount="99999", fee=None)


def test_paper_account_binding_requires_distinct_matching_unused_sessions(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("okx",))
        s = await service(tmp_path, cfg)
        account = s.accounts["okx"]
        orders = CCXTSpotTransport("okx", account.account, mock_responses=[])
        read = CCXTSpotTransport("okx", account.account, mock_responses=[])
        foreign = CCXTSpotTransport("okx", "foreign", mock_responses=[])
        try:
            for pair in ((orders, orders), (orders, foreign)):
                with pytest.raises(ValueError, match="distinct invented sessions"):
                    await s.watch_paper_account(*pair, ROSTER)
            assert orders._mock_orders is None and not s.owner._runtime.fixture_venues
            await s.watch_account(read, ROSTER)
            with pytest.raises(ValueError, match="already attached"):
                await s.watch_paper_account(orders, read, ROSTER)
            assert orders._mock_orders is None and not s.owner._runtime._fixture_senders
            assert not account.simulates_orders and account.private_sync is not None
        finally:
            await s.close()
            for transport in (orders, read, foreign):
                await transport.close()

    asyncio.run(run())


@pytest.mark.parametrize("handoff", ["read-only", "closed stream", "closed sender"])
def test_incomplete_paired_boot_keeps_venue_held_and_withdraws_healthy_peer(
    tmp_path: Path, handoff: str
) -> None:
    from tests.live.test_okx_htx_account import image as okx_image

    async def run() -> None:
        cfg = settings(tmp_path, ("okx", "peer"))
        roster = {A: ROSTER[A]}

        def supervisor() -> PaperSupervisor:
            return PaperSupervisor(
                Owner(tmp_path / "state", cfg),
                tmp_path / "work",
                clock=lambda: NOW,
                resume_after_reboot=True,
            )

        first = supervisor()
        venue = first.accounts["okx"]
        try:
            await first.start()
            market = facts(cfg, asset="BTC")
            market[0]["market"]["raw_id"] = ROSTER[A]
            await first.feed(market + facts(cfg, i=1, asset="ETH"))
            await first.control("resume", "test", "initial invented accounts", confirmed=True)
            assert (await first.step())["working_orders"] == 36
            outbound = CCXTSpotTransport("okx", venue.account, mock_responses=[])
            inbound = CCXTSpotTransport(
                "okx", venue.account, mock_responses=await okx_image(venue, roster)
            )
            await first.watch_paper_account(outbound, inbound, roster)
            armed = await first.control("resume", "test", "paired account", confirmed=True)
            assert armed["restart_armed"] and armed["fixture_venues"] == ["okx"]
            venue.match(next(iter(venue.orders)), NOW - 1)
            complete = await okx_image(venue, roster)
        finally:
            await first.close()

        reopened = supervisor()
        inbound = CCXTSpotTransport("okx", venue.account, mock_responses=complete + complete[:1])
        try:
            if handoff == "read-only":
                await reopened.watch_account(inbound, roster)
            else:
                outbound = CCXTSpotTransport("okx", venue.account, mock_responses=[])
                await reopened.watch_paper_account(outbound, inbound, roster)
                await (inbound if handoff == "closed stream" else outbound).close()

            boot = await reopened.start()
            assert not boot["running"] and boot["restart_armed"]
            assert boot["fixture_venues"] == boot["missing_fixture_senders"] == ["okx"]
            account, peer = reopened.accounts.values()
            assert account._mock_source and not account.simulates_orders
            if handoff == "read-only":
                assert boot["reconciled_venues"] == ["okx", "peer"]
                position = next(m for m in boot["markets"] if m["market"] == "okx:BTC/USDT")
                assert position["owned"] == "1"
            else:
                assert boot["recovery_hold"] and boot["reconciled_venues"] == ["peer"]
                assert account.private_sync is None and account._order_wire is None
                assert inbound._closed and outbound._closed
            status = read_snapshot(reopened.workspace, "monitor.bin")["status"]
            assert not status["running"] and status["missing_fixture_senders"] == ["okx"]

            await reopened.control("emergency_halt", "test", "withdraw peer", confirmed=True)
            status = await reopened.step()
            assert status["emergency"] and not status["running"]
            assert all(o["status"] == "canceled" for o in peer.orders.values())
            assert peer.calls["cancel"] == 18
            assert not account.calls["place"] and not account.calls["cancel"]
        finally:
            await reopened.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "handoff", ["stale", "missing initial", "changed raw ID", "exact", "larger"]
)
def test_reboot_requires_full_persisted_paired_roster(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, handoff: str
) -> None:
    from tests.live.test_okx_htx_account import image as okx_image

    async def run() -> None:
        cfg = settings(tmp_path, ("okx", "peer"))
        initial = {A: ROSTER[A], "ADA/USDT": "ADA-USDT"}
        expanded = initial | {B: ROSTER[B]}
        candidates = {
            "stale": initial,
            "missing initial": ROSTER,
            "changed raw ID": expanded | {B: "WRONG-ETH-USDT"},
            "exact": expanded,
            "larger": expanded | {"SOL/USDT": "SOL-USDT"},
        }
        candidate = candidates[handoff]
        accepted = handoff in ("exact", "larger")

        def supervisor() -> PaperSupervisor:
            return PaperSupervisor(
                Owner(tmp_path / "state", cfg),
                tmp_path / "work",
                clock=lambda: NOW,
                resume_after_reboot=True,
            )

        async def attach(
            worker: PaperSupervisor, markets: dict[str, str]
        ) -> tuple[CCXTSpotTransport, CCXTSpotTransport]:
            venue = worker.accounts["okx"]
            sender = CCXTSpotTransport("okx", venue.account, mock_responses=[])
            reader = CCXTSpotTransport("okx", venue.account, mock_responses=[])
            wallet = reader.balances

            async def load_wallet(*, markets: dict[str, str] | None = None) -> Row:
                assert reader._replies is not None and not reader._replies
                pages = await okx_image(venue, markets or expanded)
                reader._replies.extend(pages if markets else pages[:1])
                return await wallet(markets=markets)

            monkeypatch.setattr(reader, "balances", load_wallet)
            await worker.watch_paper_account(sender, reader, markets)
            return sender, reader

        first = supervisor()
        try:
            await first.start()
            market = facts(cfg, asset="BTC")
            market[0]["market"]["raw_id"] = ROSTER[A]
            await first.feed(market + facts(cfg, i=1, asset="LINK"))
            await first.control("resume", "test", "funded accounts", confirmed=True)
            assert (await first.step())["working_orders"] == 36
            await attach(first, initial)
            await first.control("resume", "test", "paired fixture", confirmed=True)
            await first.expand_paper_account("okx", expanded)
            armed = await first.step()
            assert armed["running"] and armed["restart_armed"] and not armed["recovery_hold"]
            # Both dormant OKX symbols must survive despite never appearing in
            # the public catalogue, financial orders or fill evidence.
            assert armed["market_count"] == 2 and armed["working_orders"] == 36
            prior_orders = {venue: copy.deepcopy(a.orders) for venue, a in first.accounts.items()}
        finally:
            await first.close()

        reopened = supervisor()
        try:
            sender, reader = await attach(reopened, candidate)
            boot = await reopened.start()
            assert boot["restart_armed"] and boot["fixture_venues"] == ["okx"]
            assert boot["running"] is accepted and boot["recovery_hold"] is not accepted
            assert boot["reconciled_venues"] == (["okx", "peer"] if accepted else ["peer"])
            monitor = read_snapshot(reopened.workspace, "monitor.bin")["status"]
            assert monitor.get("missing_fixture_senders", []) == ([] if accepted else ["okx"])
            assert sender._closed is not accepted and reader._closed is not accepted
            if accepted:
                tick = await reopened.step()
                assert tick["running"] and tick["confirmed_open_orders"] == 36
            assert {venue: a.orders for venue, a in reopened.accounts.items()} == prior_orders
            assert all(
                not a.calls["place"] and not a.calls["cancel"] for a in reopened.accounts.values()
            )
        finally:
            await reopened.close()

    asyncio.run(run())


@pytest.mark.parametrize("fault", ["close", "cancel", "writer"])
def test_refused_boot_pair_joins_both_transports_and_isolates_close_fault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    from tests.live.test_okx_htx_account import image as okx_image

    async def run() -> None:
        cfg = settings(tmp_path, ("gate", "okx"))
        worker = PaperSupervisor(
            Owner(tmp_path / "state", cfg),
            tmp_path / "work",
            clock=lambda: NOW,
        )
        gate, okx = worker.accounts["gate"], worker.accounts["okx"]
        gate_sender = CCXTSpotTransport("gate", gate.account, mock_responses=[])
        gate_reader = CCXTSpotTransport("gate", gate.account, mock_responses=[])
        okx_sender = CCXTSpotTransport("okx", okx.account, mock_responses=[])
        okx_reader = CCXTSpotTransport("okx", okx.account, mock_responses=[])
        reader_close, sender_close, wallet = (
            gate_reader.close,
            gate_sender.close,
            okx_reader.balances,
        )

        async def close_with_failure() -> None:
            await reader_close()
            if fault == "cancel":
                raise asyncio.CancelledError
            raise OSError("invented reader cleanup fault")

        async def close_sender_with_failure() -> None:
            await sender_close()
            raise OSError("invented sender cleanup fault")

        async def bind_failure(venue: str, account: str, markets: dict[str, str]) -> bool:
            raise PermissionError("invented writer lock failure")

        async def load_wallet(*, markets: dict[str, str] | None = None) -> Row:
            assert okx_reader._replies is not None and not okx_reader._replies
            pages = await okx_image(okx, markets or ROSTER)
            okx_reader._replies.extend(pages if markets else pages[:1])
            return await wallet(markets=markets)

        try:
            await worker.watch_paper_account(gate_sender, gate_reader, {A: "BTC_USDT"})
            await worker.watch_paper_account(okx_sender, okx_reader, ROSTER)
            monkeypatch.setattr(okx_reader, "balances", load_wallet)
            with monkeypatch.context() as patch:
                if fault == "writer":
                    patch.setattr(worker.owner, "_bind_fixture_sender", bind_failure)
                    with pytest.raises(PermissionError, match="writer lock failure"):
                        await worker.start()
                    assert not worker.owner._runtime._fixture_senders
                    return
                gate_sender._client.verbose = True  # Refuse this sender at the boot fence.
                patch.setattr(gate_reader, "close", close_with_failure)
                if fault == "cancel":
                    patch.setattr(gate_sender, "close", close_sender_with_failure)
                    with pytest.raises(asyncio.CancelledError):
                        await worker.start()
                else:
                    status = await worker.start()
                    assert status["recovery_hold"] and not status["running"]
                    assert status["fixture_venues"] == ["gate", "okx"]
                    assert status["missing_fixture_senders"] == ["gate"]
                    assert status["reconciled_venues"] == ["okx"]
                    assert gate.calls["private_close_failed"] == 1
                    assert gate.private_sync is None and not gate.simulates_orders
                assert gate_reader._closed and gate_sender._closed
                assert not any(
                    a.calls["place"] or a.calls["cancel"] for a in worker.accounts.values()
                )
        finally:
            await worker.close()

    asyncio.run(run())


@pytest.mark.parametrize("wrong_raw_id", [False, True])
def test_paired_market_requires_exact_account_roster_before_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wrong_raw_id: bool
) -> None:
    from tests.live.test_okx_htx_account import image as okx_image
    from tests.live.test_seven_account_sync import _buy_replies

    async def run() -> None:
        cfg = settings(tmp_path, ("okx", "gate"))
        service = PaperSupervisor(
            Owner(tmp_path / "state", cfg), tmp_path / "work", clock=lambda: NOW
        )
        account, peer = service.accounts.values()
        outgoing = {
            venue: CCXTSpotTransport(venue, a.account, mock_responses=[])
            for venue, a in service.accounts.items()
        }
        inbound = CCXTSpotTransport("okx", account.account, mock_responses=[])
        wallet = inbound.balances
        roster = {A: ROSTER[A]}
        if wrong_raw_id:
            roster[B] = "WRONG-ETH-USDT"

        async def load_wallet(*, markets: dict[str, str] | None = None) -> Row:
            assert inbound._replies is not None and not inbound._replies
            pages = await okx_image(account, ROSTER)
            inbound._replies.extend(pages if markets else pages[:1])
            return await wallet(markets=markets)

        store = service.owner._runtime.store
        append = store.append
        next_order: Counter[str] = Counter()
        placed: dict[tuple[str, str], str] = {}
        canceled = set()

        def commit(record: Row) -> None:
            append(record)
            event = record["input"]
            assert event["type"] not in ("unsent_batch", "unknown")
            if event["type"] != "attempt_batch":
                return
            for command_id in event["ids"]:
                command = record["command_changes"][command_id]
                venue = command["venue"]
                identity = venue, command["client_id"]
                assert command["symbol"] == {"okx": A, "gate": "ADA/USDT"}[venue]
                assert command["side"] == "buy"
                if command["kind"] == "PlaceLimit":
                    next_order[venue] += 1
                    placed[identity] = str(next_order[venue])
                else:
                    assert command["kind"] == "Cancel"
                    assert command["external_id"] == placed[identity]
                    canceled.add(identity)
                replies = _buy_replies(command, placed[identity])
                outgoing[venue].stage_mock_order(command_id, replies)

        try:
            service.gateway.per_venue = 1
            monkeypatch.setattr(inbound, "balances", load_wallet)
            monkeypatch.setattr(store, "append", commit)
            await service.watch_paper_account(outgoing["okx"], inbound, roster)
            await service.watch_paper_orders(outgoing["gate"])
            await service.start()
            unapproved = facts(cfg, asset="ETH")
            unapproved[0]["market"]["raw_id"] = ROSTER[B]
            covered = facts(cfg, asset="BTC")
            covered[0]["market"]["raw_id"] = ROSTER[A]
            other = facts(cfg, i=1, asset="ADA")
            other[0]["market"]["raw_id"] = "ADA_USDT"
            await service.feed(unapproved + covered + other)
            await service.control("resume", "test", "covered account markets", confirmed=True)
            status = await service.step()
            assert status["running"] and not status["recovery_hold"]
            assert status["market_count"] == 3 and status["confirmed_open_orders"] == 36
            market = next(m for m in status["markets"] if m["market"] == "okx:ETH/USDT")
            assert not market["selected"] and market["reserved_quote"] == "0"
            assert market["waiting"] == "private_market_scope"
            assert not any(command["symbol"] == B for command in status["commands"].values())
            assert next_order == {"okx": 18, "gate": 18}
            await service.control("emergency_halt", "test", "withdraw bound orders", confirmed=True)
            status = await service.step()
            assert not status["recovery_hold"] and status["working_orders"] == 0
            assert canceled == placed.keys()
            assert account.calls["cancel"] == peer.calls["cancel"] == 18
        finally:
            await service.close()

    asyncio.run(run())


@pytest.mark.parametrize("old_epoch", [False, True])
def test_expand_paired_market_roster_fences_old_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old_epoch: bool
) -> None:
    from grid.live.store import Store
    from tests.live.test_okx_htx_account import image as okx_image
    from tests.live.test_seven_account_sync import _buy_replies

    async def run() -> None:
        cfg = settings(tmp_path, ("okx",))
        supervisor = PaperSupervisor(
            Owner(tmp_path / "state", cfg), tmp_path / "work", clock=lambda: NOW
        )
        account = supervisor.accounts["okx"]
        orders = CCXTSpotTransport("okx", account.account, mock_responses=[])
        reader = CCXTSpotTransport("okx", account.account, mock_responses=[])
        wallet = reader.balances
        store = supervisor.owner._runtime.store
        append = store.append
        placed = 0

        async def load_wallet(*, markets: dict[str, str] | None = None) -> Row:
            assert reader._replies is not None and not reader._replies
            pages = await okx_image(account, markets or {A: ROSTER[A]})
            reader._replies.extend(pages if markets else pages[:1])
            return await wallet(markets=markets)

        def stage(record: Row) -> None:
            nonlocal placed
            append(record)
            if record["input"]["type"] != "attempt_batch":
                return
            for cid in record["input"]["ids"]:
                command = record["command_changes"][cid]
                assert command["symbol"] == A and command["kind"] == "PlaceLimit"
                placed += 1
                orders.stage_mock_order(cid, _buy_replies(command, str(placed)))

        try:
            supervisor.gateway.per_venue = 1
            monkeypatch.setattr(reader, "balances", load_wallet)
            monkeypatch.setattr(store, "append", stage)
            sync = await supervisor.watch_paper_account(orders, reader, {A: ROSTER[A]})
            await supervisor.start()
            for asset, native_id in ROSTER.items():
                events = facts(cfg, asset=asset.partition("/")[0])
                events[0]["market"]["raw_id"] = native_id
                await supervisor.feed(events)
            await supervisor.control("resume", "test", "funded", confirmed=True)
            initial = await supervisor.step()
            assert initial["running"] and initial["confirmed_open_orders"] == placed == 18
            present = dict(account.orders)
            original = sync.stream
            with pytest.raises(ValueError, match="preserve existing market IDs"):
                await supervisor.expand_paper_account("okx", ROSTER | {A: "WRONG-BTC"})
            with pytest.raises(ValueError, match="preserve existing market IDs"):
                await supervisor.expand_paper_account("okx", {B: ROSTER[B]})
            assert sync.stream is original and store.sequence == initial["sequence"]

            if old_epoch:
                assert await supervisor.expand_paper_account("okx", ROSTER) is sync
            else:
                admitted, release = asyncio.Event(), asyncio.Event()
                expand = supervisor.owner._expand_fixture_scope

                async def wait_after_write(*args: Any) -> Row:
                    status = await expand(*args)
                    admitted.set()
                    await release.wait()
                    return status

                with monkeypatch.context() as patch:
                    patch.setattr(supervisor.owner, "_expand_fixture_scope", wait_after_write)
                    task = asyncio.create_task(supervisor.expand_paper_account("okx", ROSTER))
                    try:
                        async with asyncio.timeout(3):
                            await admitted.wait()
                        task.cancel()
                        await asyncio.sleep(0)
                        assert not task.done() and sync.stream is original
                    finally:
                        release.set()
                        result = await asyncio.gather(task, return_exceptions=True)
                    assert isinstance(result[0], asyncio.CancelledError)
            pending = supervisor.status
            assert pending["recovery_hold"] and pending["pending_fixture_rosters"] == ["okx"]
            assert pending["account_checked_ms"] is None and sync.epoch == 2 and sync.pending
            assert not original.running and sync.stream.ready and sync.stream.markets == ROSTER
            assert not await supervisor.owner.call({"type": "ready_commands"})
            with monkeypatch.context() as patch:
                advance = sync.advance

                async def obsolete(*args: Any, **kwargs: Any) -> Row | None:
                    snapshot = await advance(*args, **kwargs)
                    if snapshot is not None:
                        snapshot["stream_epoch"] = 1
                    return snapshot

                if old_epoch:
                    patch.setattr(sync, "advance", obsolete)
                status = await supervisor.step()
            if old_epoch:
                assert status["recovery_hold"] and not status["running"]
                assert status["pending_fixture_rosters"] == ["okx"]
                status = await supervisor.step()
            assert not status["recovery_hold"] and status["running"] is not old_epoch
            assert not status.get("pending_fixture_rosters") and not sync.pending
            assert account.orders == present and placed == 18
            assert status["confirmed_open_orders"] == 18 and status["funds"] == initial["funds"]
            assert (await supervisor.backup())["backup_verified"]
            assert supervisor.backup_path and Store.verify(supervisor.backup_path, True)
        finally:
            await supervisor.close()

    asyncio.run(run())


def test_bounded_reads_and_gap_recovery() -> None:
    async def run() -> None:
        now = NOW
        t = CCXTSpotTransport("okx", "mock", mock_responses=[])
        assert t._replies is not None
        wake = asyncio.Event()
        sync = AccountSync(t, ROSTER, max_age_ms=30000, clock=lambda: now, capacity=2, wake=wake)
        try:
            await sync.start()
            t._replies.extend(empty())
            assert await sync.advance(1) is None
            assert not sync.current and sync.pending
            result = await sync.advance(9)
            assert result and "since" not in result and sync.current
            with pytest.raises(ValueError):
                await sync.advance(16)
            sync.acknowledge(True)
            assert not sync.pending
            now += 200
            sync.stream.inject("orders", [notice(), notice()])
            sync.stream.inject("trades", [notice()])
            assert wake.is_set() and sync.pending
            t._replies.extend(empty(count=1))
            result = await sync.advance(16)
            assert result and result["read_symbols"] == [A] and result["since"] == 0
            assert not t._replies and result["stream_observed_ms"] == NOW
            assert result["trades"] == [] and result["open"] == []
            sync.acknowledge(True)
            sync.stream.inject("balance", {"free": {"USDT": "0"}})
            t._replies.extend(empty())
            result = await sync.advance(16)
            assert result and "since" not in result and sync.observed_ms == now
            sync.acknowledge(True)
            now += 15001
            assert sync.pending
            sync.stream.inject("trades", [notice(B)])
            t._replies.extend(empty())
            result = await sync.advance(16)
            assert result and "since" not in result
            sync.acknowledge(True)
            for _ in range(3):
                sync.stream.inject("trades", [notice()])
            with pytest.raises(ValueError, match="gap"):
                await sync.advance(16)
            assert sync.degraded and sync.pending
            t._replies.extend(empty())
            result = await sync.advance(16)
            assert result and result["stream_degraded"] and "since" not in result
            sync.acknowledge(True)
            old = sync.stream
            await sync.reconnect()
            assert sync.pending and not sync.degraded and sync.epoch == 2
            with pytest.raises(PermissionError):
                old.inject("orders", [notice()])
            sync.stream.inject("orders", [notice(B)])
            t._replies.extend(empty())
            result = await sync.advance(16)
            assert result and result["stream_epoch"] == 2 and "since" not in result
            assert not t._replies
        finally:
            await sync.close()
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("hinted", [A, B, None])
def test_local_changes_require_complete_hints_for_a_scoped_read(hinted: str | None) -> None:
    async def run() -> None:
        t = CCXTSpotTransport("okx", "mock", mock_responses=empty())
        assert t._replies is not None
        sync = AccountSync(t, ROSTER, max_age_ms=30000, clock=lambda: NOW)
        try:
            await sync.start()
            assert await sync.advance(16)
            sync.acknowledge(True)
            if hinted is not None:
                sync.stream.inject("orders", [notice(hinted)])
            t._replies.extend(empty())
            result = await sync.advance(16, required_symbols={A})
            assert result and not t._replies
            if hinted == A:
                assert result["read_symbols"] == [A] and "okx_pending_clear" not in result
                assert sync.status()["requests"] == 4
            else:
                assert "since" not in result and result["okx_pending_clear"] is True
                assert sync.status()["requests"] == 4 + len(OKX_PENDING_QUERY)
        finally:
            await sync.close()
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("race", ["page", "commit", "expired", "read", "cancel"])
def test_changed_observation_cannot_advance_an_old_baseline(
    race: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        t = CCXTSpotTransport("okx", "mock", mock_responses=empty())
        assert t._replies is not None
        now = NOW
        sync = AccountSync(t, ROSTER, max_age_ms=30000, clock=lambda: now)
        try:
            await sync.start()
            assert await sync.advance(16)
            sync.acknowledge(True)
            sync.stream.inject("orders", [notice()])
            t._replies.extend(empty(count=1))
            if race == "commit":
                assert await sync.advance(16)
                sync.stream.inject("trades", [notice(B)])
                assert not sync.current
                sync.acknowledge(True)
            elif race in ("page", "expired"):
                assert await sync.advance(2) is None
                if race == "page":
                    sync.stream.inject("orders", [notice(B)])
                else:
                    now += 30001
                with pytest.raises(ValueError):
                    await sync.advance(16)
            else:
                original = t.balances

                async def changed(**kwargs: Any) -> Row:
                    if race == "cancel":
                        raise asyncio.CancelledError
                    sync.stream.inject("trades", [notice()])
                    return await original(**kwargs)

                with monkeypatch.context() as patch:
                    patch.setattr(t, "balances", changed)
                    with pytest.raises(asyncio.CancelledError if race == "cancel" else ValueError):
                        await sync.advance(16)
            assert sync.pending and not sync.current
            t._replies.clear()
            t._replies.extend(empty())
            result = await sync.advance(16)
            assert result and "since" not in result and not t._replies
        finally:
            await sync.close()
            await t.close()

    asyncio.run(run())


async def image(a: PaperAccount, symbols: list[str]) -> list[Row]:
    balances = (await a.snapshot())["balances"]
    details = [
        dict(ccy=code, eq=b["total"], availBal=b["free"], frozenBal=b["used"])
        for code, b in balances.items()
    ]
    result = [ok([dict(details=details)])]
    opened, closed, trades = [], [], []
    for symbol in symbols:
        for cid, row in a.orders.items():
            if row["symbol"] != symbol:
                continue
            raw = dict(
                order(int(row["id"])),
                instId=ROSTER[symbol],
                clOrdId=cid,
                px=row["price"],
                sz=row["amount"],
                accFillSz=row["filled"],
            )
            if row["status"] == "open":
                opened.append(raw)
            else:
                closed.append(dict(raw, state="filled", avgPx=row["price"]))
            for tr in a.trades:
                if tr["order"] == row["id"]:
                    trades.append(
                        dict(
                            fill(int(tr["id"])),
                            instId=ROSTER[symbol],
                            ordId=row["id"],
                            clOrdId=cid,
                            ts=str(tr["timestamp"]),
                            fillTime=str(tr["timestamp"]),
                            fee=money(-number(tr["fees"][0]["cost"])),
                            fillPx=tr["price"],
                            fillSz=tr["amount"],
                        )
                    )
    for page in (opened, closed, trades):
        if page:
            result.append(ok(page))
        result.append(ok([]))
    return result


def test_stream_to_binary_owner_settles_once_and_requires_recovery_after_restart(
    tmp_path: Path,
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("okx",))
        s = await service(tmp_path, cfg)
        a = s.accounts["okx"]
        try:
            for asset in ("BTC", "ETH"):
                await s.feed(facts(cfg, 0, asset))
            await s.control("resume", "test", "mock", confirmed=True)
            assert (await s.step())["working_orders"] == 36
            before = await image(a, [A, B])
            cid = next(
                cid for cid, o in a.orders.items() if o["symbol"] == A and o["price"] == "100"
            )
            a.match(cid, NOW - 1)
            changed = await image(a, [A])
            complete = await image(a, [A, B])
            # A silent omission on a touched market cannot be filled in
            # from a cached order, even when balances still agree.
            omitted = copy.deepcopy(changed)
            missing = omitted[1]["data"].pop()
            # Open and closed endpoints omit it. The lookup still says open,
            # invalidating this read before it can ask for executions.
            omitted[5:] = [ok([missing])]
            t = CCXTSpotTransport(
                "okx", a.account, mock_responses=before + changed * 2 + omitted + complete * 2
            )
            sync = await s.watch_account(t, ROSTER)
            first = await s.step()
            assert not first["recovery_hold"] and not first["running"]
            assert first["fixture_venues"] == ["okx"] and first["working_orders"] == 36
            for _ in range(2):
                sync.stream.inject("trades", [notice()])
                state = await s.step()
                assert not state["recovery_hold"], state["hold_reason"]
                assert state["working_orders"] == state["confirmed_open_orders"] == 35
                assert [m["owned"] for m in state["markets"]] == ["1", "0"]
                assert sync.status()["last_read"] == "symbols"
                assert not await s.owner.call(dict(type="ready_commands"))
            sync.stream.inject("orders", [notice()])
            bad = await s.step()
            assert bad["recovery_hold"] and sync.pending and bad["funds"] == state["funds"]
            assert not (await s.step())["recovery_hold"]
            assert sync.status()["last_read"] == "full"
            sync.stream.inject("gap")
            held = await s.step()
            assert held["recovery_hold"] and s.alerts["private_stream_degraded"] == 1
            await sync.reconnect()
            recovered = await s.step()
            assert not recovered["recovery_hold"] and not recovered["running"]
            assert recovered["funds"] == state["funds"] and not t._replies
            assert recovered["working_orders"] == 35 and a.calls["place"] == 36
            assert read_snapshot(s.workspace, "monitor.bin")["private_streams"]["okx"]["epoch"] == 2
            await s.backup()
            assert s.backup_path and restore(s.backup_path, tmp_path / "copy")["backup_verified"]
        finally:
            await s.close()
        for folder in ("state", "copy"):
            s = await service(tmp_path, cfg, state=folder)
            try:
                assert s.status["recovery_hold"] and not s.status["running"]
                assert s.status["markets"][0]["owned"] == "1"
                assert s.accounts["okx"]._mock_source
                t = CCXTSpotTransport("okx", a.account, mock_responses=complete)
                await s.watch_account(t, ROSTER)
                recovered = await s.step()
                assert not recovered["recovery_hold"] and not recovered["running"]
                assert recovered["funds"] == state["funds"] and not t._replies
            finally:
                await s.close()

    asyncio.run(run())


def test_supervisor_wakes_for_private_updates_with_long_heartbeat(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("okx",))
        s = PaperSupervisor(Owner(tmp_path / "state", cfg), tmp_path / "work", clock=lambda: NOW)
        account = s.accounts["okx"]
        t = CCXTSpotTransport("okx", account.account, mock_responses=empty() + empty(count=1))
        sync = await s.watch_account(t, ROSTER)
        worker = asyncio.create_task(s.run(interval_ms=60000, cycles=2))
        try:
            async with asyncio.timeout(5):
                while not s._monitor_only or not s.status or s.status["sequence"] < 3:
                    await asyncio.sleep(0.005)
                sync.stream.inject("orders", [notice()])
                assert (await worker)["cycles"] == 2
            assert not t._replies and not sync.pending and sync.status()["requests"] == 4
            assert account.calls["account"] == 8 + len(OKX_PENDING_QUERY)
        finally:
            s.stop.set()
            await asyncio.gather(worker, return_exceptions=True)
            await s.close()
        assert t._closed and not sync.stream.running

    asyncio.run(run())


def test_quiet_peer_balances_preserve_age_and_gap_survives_early_reconnect() -> None:
    async def run() -> None:
        now = NOW
        t = CCXTSpotTransport(
            "okx", "mock", mock_responses=empty() + empty(count=0) + empty() + empty()
        )
        sync = AccountSync(t, ROSTER, max_age_ms=30000, clock=lambda: now)
        try:
            await sync.start()
            assert await sync.advance(16)
            sync.acknowledge(True)
            now += 14900
            peer = await sync.advance(16)
            assert peer and peer["since"] == 0 and peer["stream_observed_ms"] == NOW
            assert sync.status()["requests"] == 1
            sync.acknowledge(True)
            assert 1 <= sync.refresh_ms() <= 100
            now += 101
            assert sync.pending
            sync.stream.inject("gap")
            await sync.reconnect()
            with pytest.raises(ValueError, match="gap"):
                await sync.advance(16)
            full = await sync.advance(16)
            assert full and "since" not in full and sync.observed_ms == now
            sync.acknowledge(True)
            sync.stream.inject("gap")
            with pytest.raises(ValueError, match="gap"):
                await sync.advance(16)
            assert await sync.advance(16)
            sync.acknowledge(True)
            assert sync.degraded and not sync.pending
            await t.close()
            assert sync.pending
        finally:
            await sync.close()
            await t.close()

    asyncio.run(run())


def test_observation_transport_cannot_give_the_financial_owner_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        before = empty(count=1)
        wire = Wire(monkeypatch, "okx", *before, before[0])
        wire.okx_pending = {kind: ok([]) for kind in OKX_PENDING_QUERY}
        t = CCXTSpotTransport("okx", "invented")
        sync = AccountSync(t, {A: ROSTER[A]}, max_age_ms=30000)
        s = PaperSupervisor(
            Owner(tmp_path / "state", settings(tmp_path, ("okx",))),
            tmp_path / "work",
            clock=lambda: NOW,
        )
        try:
            await sync.start()
            result = await sync.advance(16)
            assert result and result["source"] == "private_rest" and result["complete"] is False
            assert not wire.replies and len(wire.channels) == 4
            with pytest.raises(ValueError, match="idle invented"):
                await s.watch_account(t, ROSTER)
            with pytest.raises(AttributeError):
                sync.transport = t  # type: ignore[misc]
            with pytest.raises(AttributeError):
                sync.stream = sync.stream  # type: ignore[misc]
            assert sync.current
            await t.close()
            assert not sync.current
            sync.acknowledge(True)
            assert sync.pending
        finally:
            await sync.close()
            await t.close()
            await s.close()

    asyncio.run(run())


def venue_replies(venue: str) -> list[Any]:
    # Distinct spot balances and native empty order/trade pages.
    if venue == "okx":
        return empty(count=1)
    if venue == "xt":
        xt_balance = dict(
            currency="usdt", availableAmount="10000", frozenAmount="0", totalAmount="10000"
        )
        xt = dict(rc=0, mc="SUCCESS")
        end = dict(xt, result=dict(items=[]))
        return [dict(xt, result=dict(assets=[xt_balance])), dict(xt, result=[]), end, end]
    if venue == "htx":
        htx_balance = dict(
            id=101,
            type="spot",
            list=[
                dict(currency="usdt", type="trade", balance="10000"),
                dict(currency="usdt", type="frozen", balance="0"),
            ],
        )
        return [dict(status="ok", data=htx_balance), *[dict(status="ok", data=[])] * 3]
    if venue == "bingx":
        bingx_balance = dict(balances=[dict(asset="USDT", free="10000", locked="0")])
        return [
            dict(code=0, data=bingx_balance),
            *[dict(code=0, msg="", data=dict(orders=[], fills=[]))] * 3,
        ]
    if venue == "kucoin":
        kucoin_balance = dict(
            type="trade", currency="USDT", balance="10000", available="10000", holds="0"
        )
        return [
            dict(code="200000", data=[kucoin_balance]),
            dict(
                code="200000",
                data=dict(items=[], totalPage=0, currentPage=1, pageSize=50, totalNum=0),
            ),
            *[dict(code="200000", data=dict(items=[]))] * 2,
        ]
    if venue == "gate":
        return [[dict(currency="USDT", available="10000", locked="0")], [], [], []]
    assert venue == "bitfinex"
    return [[["exchange", "UST", "10000", "0", "10000"]], [], [], []]


def test_seven_separate_accounts_and_gap_isolation(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, VENUES)
        s = PaperSupervisor(Owner(tmp_path / "state", cfg), tmp_path / "work", clock=lambda: NOW)
        sessions = {}
        try:
            for name, account in s.accounts.items():
                t = CCXTSpotTransport(name, account.account, mock_responses=venue_replies(name))
                sessions[name] = await s.watch_account(
                    t, {A: "btc_usdt" if name == "xt" else ROSTER[A]}
                )
            result = await s.start()
            assert set(result["reconciled_venues"]) == set(VENUES)
            assert not result["recovery_hold"] and not result["running"]
            for n, sync in sessions.items():
                assert not sync.pending and sync.transport._replies is not None
                sync.transport._replies.extend(
                    venue_replies(n) if n == "xt" else venue_replies(n)[:1]
                )
            sessions["xt"].stream.inject("orders", [notice()])
            with pytest.raises(MarketRefresh):
                await s._allow_placement()
            updated = await s.step()
            assert not updated["recovery_hold"]
            for n, sync in sessions.items():
                assert sync.status()["requests"] == (4 if n == "xt" else 1)
                assert not sync.pending and not sync.transport._replies
                assert sync.transport._replies is not None
                sync.transport._replies.extend(
                    venue_replies(n) if n == "okx" else [] if n == "xt" else venue_replies(n)[:1]
                )
            sessions["xt"].stream.inject("gap")
            sessions["okx"].stream.inject("orders", [notice()])
            held = await s.step()
            assert held["recovery_hold"] and set(held["reconciled_venues"]) == set(VENUES) - {"xt"}
            assert s.alerts["private_stream_degraded"] == 1
            for n, sync in sessions.items():
                assert sync.transport._replies is not None
                sync.transport._replies.extend(
                    venue_replies(n) if n == "xt" else venue_replies(n)[:1]
                )
            recovered = await s.step()
            assert not recovered["recovery_hold"] and not recovered["running"]
            assert all(not sync.transport._replies for sync in sessions.values())
            assert s.alerts["private_stream_degraded"] == 1
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["peer", "owner"])
def test_change_during_last_await_forces_full_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path, ("okx", "gate")))
        a = s.accounts["okx"]
        t = CCXTSpotTransport("okx", a.account, mock_responses=empty() + empty(count=1) + empty())
        try:
            sync = await s.watch_account(t, ROSTER)
            assert not (await s.step())["recovery_hold"]
            sync.stream.inject("orders", [notice()])
            with monkeypatch.context() as patch:
                if stage == "owner":
                    send = s.owner.call

                    async def while_writing(request: Row) -> Any:
                        result = await send(request)
                        if request["type"] == "account_sync":
                            assert sync.current
                            sync.stream.inject("orders", [notice(B)])
                        return result

                    patch.setattr(s.owner, "call", while_writing)
                else:
                    peer = s.accounts["gate"]
                    fetch = peer.snapshot

                    async def while_reading() -> Row:
                        async with asyncio.timeout(2):
                            while not sync.current:
                                await asyncio.sleep(0)
                        sync.stream.inject("orders", [notice(B)])
                        return await fetch()

                    patch.setattr(peer, "snapshot", while_reading)
                held = await s.gateway.synchronize()
            assert held["recovery_hold"] and sync.pending
            assert held["reconciled_venues"] == ["gate"]
            assert held["account_checked_ms"] is None and not held["running"]
            assert not (await s.gateway.synchronize())["recovery_hold"]
            assert sync.status()["last_read"] == "full" and not t._replies and not sync.pending
        finally:
            await s.close()

    asyncio.run(run())


def test_private_sync_journals_only_canonical_grid_receipts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from grid.live import paper, store

    sealed: list[str] = []

    def capture(snapshot: Row) -> str:
        sealed.append(store.identity(snapshot))
        transient = store.private_seal(snapshot)
        assert transient.startswith("sdk:")
        return transient

    monkeypatch.setattr(paper, "private_seal", capture)

    async def run() -> None:
        cfg = settings(tmp_path, ("okx",))
        s = PaperSupervisor(Owner(tmp_path / "state", cfg), tmp_path / "work", clock=lambda: NOW)
        t = CCXTSpotTransport("okx", s.accounts["okx"].account, mock_responses=empty())
        try:
            await s.watch_account(t, ROSTER)
            assert not (await s.start())["recovery_hold"]
        finally:
            await s.close()
        records: list[Row] = []
        with store.Store(tmp_path / "state") as journal:
            journal.replay(records.append)
        assert len(sealed) == 1
        assert [h for r in records for h in r["input"].get("snapshot_hashes", [])] == sealed

    asyncio.run(run())
