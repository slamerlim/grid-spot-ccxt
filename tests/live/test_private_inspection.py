"""Cross the intercepted private boundary without granting settlement authority."""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import Any

import pytest

from grid.exchange.account_stream import PrivateAccountStream
from grid.exchange.account_sync import AccountSync
from grid.exchange.spot import AccountRevisionChanged, CCXTSpotTransport
from grid.live.owner import LiveError, Owner
from grid.live.paper import PaperAccount
from grid.live.store import _ZERO, Store, _frame, identity, restore
from grid.live.supervisor import PaperSupervisor
from tests.live.test_live_connections import ok
from tests.live.test_okx_htx_account import image as okx_image
from tests.live.test_private_recovery import (
    _native_account,
    _native_order_push,
    _native_pages,
    _queue_native_pages,
)
from tests.live.test_private_spot import PENDING_REQUESTS
from tests.live.test_seven_account_sync import native_id
from tests.live.test_spot_snapshot import order
from tests.live.test_supervision import VENUES, facts, service, settings
from tests.native.test_runtime import NOW

pytestmark = pytest.mark.usefixtures("empty_conditional_inventory")

type Row = dict[str, Any]


def posted(path: Path) -> list[Row]:
    fills = []
    with (path / "transactions.bin").open("rb") as handle:
        fd = handle.fileno()
        size, offset, seq, prior = os.fstat(fd).st_size, 0, 0, _ZERO
        while offset < size:
            seq += 1
            record, offset, prior = _frame(fd, offset, seq, prior, size)
            if record["input"]["type"] == "fill":
                fills.append(record["input"]["trade"])
            fills.extend(item["trade"] for item in record.get("fill_receipts", {}).values())
        assert offset == size
    return fills


def unchanged(owner: Owner, root: Path) -> tuple[Any, ...]:
    r = owner._runtime
    return (
        r.store.sequence,
        r.now,
        r._clock_anchor,
        r.running,
        r.recovery,
        r.failed,
        dict(r.funds),
        dict(r.cancel_evidence),
        dict(r.account_revisions),
        set(r.observed),
        set(r.fixture_venues),
        identity(r.commands),
        identity([a.state for a in r.allocations.values()]),
        (root / "state/transactions.bin").read_bytes(),
    )


async def _watch_okx(
    supervisor: PaperSupervisor,
    outbound: CCXTSpotTransport,
    monkeypatch: pytest.MonkeyPatch,
    *,
    observed: PaperAccount | None = None,
) -> AccountSync:
    account = observed or supervisor.accounts["okx"]
    roster = {"BTC/USDT": "BTC-USDT"}
    wire = CCXTSpotTransport("okx", account.account, mock_responses=[])
    balances = wire.balances

    async def wallet(*, markets: dict[str, str] | None = None) -> Row:
        # Freeze one independent venue image per read. The SDK still has to
        # consume each native page, including the empty ends of the histories.
        assert wire._replies is not None and not wire._replies
        pages = await okx_image(account, roster)
        wire._replies.extend(pages if markets else pages[:1])
        return await balances(markets=markets)

    monkeypatch.setattr(wire, "balances", wallet)
    return await supervisor.watch_paper_account(outbound, wire, roster)


@pytest.mark.parametrize("attached", [False, True])
def test_okx_supervisor_attempts_precede_ccxt_replies_and_cancel_waits_for_finality(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, attached: bool
) -> None:
    """The SDK parses finite mutation replies. Only the invented account supplies settlement."""

    async def run() -> None:
        cfg = settings(tmp_path, ("okx",))
        s = await service(tmp_path, cfg)
        a = s.accounts["okx"]
        s.gateway.per_venue = 1  # Assign the invented venue's next ID in wire order.
        transport = CCXTSpotTransport("okx", a.account, mock_responses=[])
        store = s.owner._runtime.store
        append = store.append
        attempts: list[Row] = []
        unknown: list[int] = []
        next_id = 1

        def commit(record: Row) -> None:
            nonlocal next_id
            append(record)  # The real binary append and sync must return first.
            event = record["input"]
            if event["type"] == "unknown":
                unknown.append(event["order_id"])
            if event["type"] != "attempt_batch":
                return
            # No mutation reply is available until the exact attempt has committed.
            assert transport._mock_orders == {} and not transport._replies
            for key in event["ids"]:
                cmd = dict(record["command_changes"][key])
                assert cmd["status"] == "attempted" and len(attempts) < 21
                attempts.append(cmd)
                placing = cmd["kind"] == "PlaceLimit"
                raw = dict(
                    order(next_id if placing else int(cmd["external_id"])),
                    clOrdId=cmd["client_id"],
                    side=cmd["side"],
                    sz=cmd["amount"],
                    px=cmd["price"],
                    state="live" if placing else "canceled",
                    sCode="0",
                    sMsg="",
                )
                if placing:
                    next_id += 1
                if len(attempts) == 21:
                    # The venue accepted the replacement but its reply contradicts the ID.
                    raw["clOrdId"] = "gunexpected"
                transport.stage_mock_order(cmd["id"], [ok([raw])])

        try:
            sync = None
            if attached:
                sync = await _watch_okx(s, transport, monkeypatch)
                assert not (await s.step())["recovery_hold"] and not sync.pending
            else:
                await s.watch_paper_orders(transport)
            monkeypatch.setattr(store, "append", commit)
            events = facts(cfg, asset="BTC")
            events[0]["market"]["raw_id"] = "BTC-USDT"
            await s.feed(events)
            await s.control("resume", "test", "invented OKX", confirmed=True)
            assert (await s.step())["confirmed_open_orders"] == 18
            if sync:
                # No private push has arrived. A wallet read cannot prove these placements.
                assert sync.stream.revision == 0 and sync.status()["last_read"] == "full"
            buy = next(cid for cid, row in a.orders.items() if row["amount"] == "2")
            await s.feed([dict(events[2], bid="80", ask="80.01", bids=[["80", "100"]])])
            a.match(buy, NOW - 3, amount="1")
            if sync:
                # A push may repeat or disagree. Only the fetched trade settles.
                hint = dict(a.trades[-1], amount="999")
                sync.stream.inject("trades", [hint, hint])
                assert sync.pending and not posted(tmp_path / "state")
            assert (await s.step())["confirmed_open_orders"] == 19
            (sell,) = [cid for cid, row in a.orders.items() if row["side"] == "sell"]
            assert a.orders[sell]["amount"] == "1"
            a.delay_cancel.add(sell)
            a.match(buy, NOW - 2)
            assert (await s.step())["recovery_hold"]
            assert [c["kind"] for c in attempts] == ["PlaceLimit"] * 19 + ["Cancel"]
            assert transport._mock_orders == {} and not transport._replies and not unknown
            assert a.orders[sell]["status"] == "open" and (await s.step())["recovery_hold"]
            assert a.calls["cancel"] == 1 and a.calls["place"] == 19
            assert len(posted(tmp_path / "state")) == 2
            if sync:
                sync.stream.inject("gap")
                assert (await s.step())["recovery_hold"] and sync.degraded
                a.match(sell, NOW - 1, amount="0.25")
            a.finish_cancel(sell)
            if sync:
                # REST can settle the late execution while the stream is down.
                # It must not open the replacement slot for a new submission.
                degraded = await s.step()
                assert degraded["recovery_hold"] and not degraded["running"]
                assert degraded["hold_reason"] == "private account stream unavailable"
                assert posted(tmp_path / "state") == a.trades and a.calls["place"] == 19
                await sync.reconnect()
                assert sync.pending and sync.epoch == 2
            settled = await s.step()
            assert not settled["recovery_hold"] and a.calls["place"] == 19
            if sync:
                assert settled["markets"][0]["owned"] == "1.75"
                assert sync.status()["last_read"] == "full" and not sync.pending
                assert posted(tmp_path / "state") == a.trades
            await s.control("resume", "test", "final cancellation", confirmed=True)
            assert (await s.step())["confirmed_open_orders"] == 18
            (replacement,) = [
                o for o in a.orders.values() if o["side"] == "sell" and o["status"] == "open"
            ]
            assert replacement["amount"] == ("1" if sync else "2")
            assert replacement["id"] != a.orders[sell]["id"]
            assert unknown == [attempts[-1]["order_id"]]
            assert transport._mock_orders == {} and not transport._replies
            assert not (await s.step())["attempted_commands"]
            assert len(attempts) == 21 and a.calls["place"] == 20 and a.calls["cancel"] == 1
            if sync:
                assert not sync.transport._replies and not sync.pending
                await s.backup()
                assert (
                    s.backup_path and restore(s.backup_path, tmp_path / "copy")["backup_verified"]
                )
        finally:
            await s.close()

        if attached:
            records: list[Row] = []
            with Store(tmp_path / "copy") as journal:
                journal.replay(records.append)
            reads = [r for row in records for r in row["input"].get("private_reads", ())]
            assert {(r["epoch"], r["degraded"]) for r in reads if r.get("okx_pending_clear")} == {
                (1, False),
                (1, True),
                (2, False),
            }
            clone = await service(tmp_path, cfg, state="copy")
            try:
                assert clone.status["recovery_hold"] and not clone.status["running"]
                outbound = CCXTSpotTransport("okx", a.account, mock_responses=[])
                replay = await _watch_okx(clone, outbound, monkeypatch)
                recovered = await clone.step()
                assert not recovered["recovery_hold"] and not recovered["running"]
                assert recovered["confirmed_open_orders"] == 18 and not replay.pending
                assert recovered["markets"][0]["owned"] == "1.75"
                assert posted(tmp_path / "copy") == a.trades
                assert not clone.accounts["okx"].calls["place"]
            finally:
                await clone.close()

    asyncio.run(run())


@pytest.mark.parametrize("late_fill", [False, True])
def test_paired_reopen_holds_stale_seller_even_with_authoritative_cancel_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, late_fill: bool
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("okx",))
        s = await service(tmp_path, cfg)
        venue = s.accounts["okx"]
        try:
            events = facts(cfg, asset="BTC")
            events[0]["market"]["raw_id"] = "BTC-USDT"
            await s.feed(events)
            await s.control("resume", "test", "invented OKX", confirmed=True)
            assert (await s.step())["confirmed_open_orders"] == 18
            buy = next(cid for cid, row in venue.orders.items() if row["amount"] == "2")
            await s.feed([dict(events[2], bid="80", ask="80.01", bids=[["80", "100"]])])
            venue.match(buy, NOW - 3, amount="1")
            assert (await s.step())["confirmed_open_orders"] == 19
            (sell,) = [cid for cid, row in venue.orders.items() if row["side"] == "sell"]
            venue.delay_cancel.add(sell)
            venue.match(buy, NOW - 2)
            assert (await s.step())["recovery_hold"] and venue.calls["cancel"] == 1
        finally:
            await s.close()

        # The independent venue advances while this sender is offline. Even
        # with no late fill, the same order and trade IDs hide a status change.
        if late_fill:
            venue.match(sell, NOW - 1, amount="0.25")
        venue.finish_cancel(sell)
        reopened = await service(tmp_path, cfg)
        local = reopened.accounts["okx"]
        try:
            assert local.orders.keys() == venue.orders.keys()
            assert local.orders[sell]["status"] == "open"
            transport = CCXTSpotTransport("okx", local.account, mock_responses=[])
            await _watch_okx(reopened, transport, monkeypatch, observed=venue)
            held = await reopened.step()
            assert held["recovery_hold"] and not held["running"]
            assert held["hold_reason"] == "paper venue image disagrees with private evidence"
            assert not held["reconciled_venues"] and held["account_checked_ms"] is None
            assert held["markets"][0]["owned"] == ("1.75" if late_fill else "2")
            assert posted(tmp_path / "state") == venue.trades
            with pytest.raises(ValueError, match="reconciled resume"):
                await reopened.control("resume", "test", "stale sender", confirmed=True)
            assert not local.calls["place"] and not local.calls["cancel"]
            assert posted(tmp_path / "state") == venue.trades
        finally:
            await reopened.close()

    asyncio.run(run())


def _stage_buy_replies(wire: CCXTSpotTransport, commands: list[Row]) -> dict[str, list[Row]]:
    staged = {}
    for oid, cmd in enumerate(commands, 1):
        raw = dict(ordId=str(oid), clOrdId=cmd["client_id"], sCode="0", sMsg="")
        staged[cmd["id"]] = [ok([raw])]
        wire.stage_mock_order(cmd["id"], staged[cmd["id"]])
    return staged


@pytest.mark.parametrize("boot_gap", ["none", "recover", "operator_pause", "extended_outage"])
def test_armed_reboot_rebinds_paired_ccxt_before_first_reconciliation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boot_gap: str
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("okx",))

        def supervisor() -> PaperSupervisor:
            return PaperSupervisor(
                Owner(tmp_path / "state", cfg),
                tmp_path / "work",
                resume_after_reboot=True,
                clock=lambda: NOW,
            )

        first = supervisor()
        try:
            await first.start()
            events = facts(cfg, asset="BTC")
            events[0]["market"]["raw_id"] = "BTC-USDT"
            await first.feed(events)
            await first.control("resume", "operator", "invented OKX", confirmed=True)
            assert (await first.step())["confirmed_open_orders"] == 18
            venue = first.accounts["okx"]
            sender = CCXTSpotTransport("okx", venue.account, mock_responses=[])
            await _watch_okx(first, sender, monkeypatch)
            assert (await first.control("resume", "operator", "paired fixture", confirmed=True))[
                "restart_armed"
            ]
            venue.match(next(iter(venue.orders)), NOW - 1)
        finally:
            await first.close()

        assert not posted(tmp_path / "state")

        async def reboot(places: int) -> None:
            restarted = supervisor()
            venue = restarted.accounts["okx"]
            sender = CCXTSpotTransport("okx", venue.account, mock_responses=[])
            try:
                sync = await _watch_okx(restarted, sender, monkeypatch)
                assert not sync.stream.running and not venue.calls
                assert not restarted.owner._runtime._fixture_senders
                store = restarted.owner._runtime.store
                append = store.append

                def stage_after_attempt(record: Row) -> None:
                    append(record)
                    event = record["input"]
                    if event["type"] != "attempt_batch":
                        return
                    (key,) = event["ids"]
                    command = record["command_changes"][key]
                    assert command["kind"] == "PlaceLimit" and command["side"] == "sell"
                    raw = dict(
                        order(19),
                        clOrdId=command["client_id"],
                        side="sell",
                        sz=command["amount"],
                        px=command["price"],
                        state="live",
                        sCode="0",
                        sMsg="",
                    )
                    sender.stage_mock_order(key, [ok([raw])])

                monkeypatch.setattr(store, "append", stage_after_attempt)
                boot = await restarted.start()
                assert boot["running"] and not boot["recovery_hold"], boot["hold_reason"]
                assert boot["reconciled_venues"] == ["okx"] and not sync.pending
                assert len(posted(tmp_path / "state")) == 1 and not venue.calls.get("place")
                if places and boot_gap != "none":
                    sync.stream.inject("gap")
                    interrupted = await restarted.step()
                    assert interrupted["recovery_hold"] and not interrupted["running"]
                    assert not venue.calls.get("place") and not venue.calls.get("cancel")
                    if boot_gap == "operator_pause":
                        paused = await restarted.control("pause", "operator", "hold during boot")
                        assert not paused.get("restart_armed")
                    if boot_gap == "extended_outage":
                        new_stream = sync._new_stream

                        def interrupted_stream() -> PrivateAccountStream:
                            stream = new_stream()
                            start = stream.start

                            async def drop() -> None:
                                await start()
                                stream.inject("gap")

                            patch.setattr(stream, "start", drop)
                            return stream

                        with monkeypatch.context() as patch:
                            patch.setattr(sync, "_new_stream", interrupted_stream)
                            for retry in range(1, 8):
                                assert sync.status()["retry_ms"] is not None
                                sync._retry_at = time.monotonic() - 1
                                interrupted = await restarted.step()
                                assert interrupted["recovery_hold"] and not interrupted["running"]
                                assert interrupted["restart_armed"]
                                assert sync.status()["reconnects"] == retry
                                assert not venue.calls.get("place")
                                assert not venue.calls.get("cancel")
                        assert sync.status()["retry_ms"] is not None
                        sync._retry_at = time.monotonic() - 1
                    else:
                        await sync.reconnect()
                    if boot_gap == "operator_pause":
                        paused = await restarted.step()
                        assert not paused["running"] and not paused["recovery_hold"]
                        assert not venue.calls.get("place")
                        await restarted.control(
                            "resume", "operator", "reconciled after review", confirmed=True
                        )
                tick = await restarted.step()
                assert tick["running"] and tick["confirmed_open_orders"] == 18, tick["hold_reason"]
                assert (
                    len(posted(tmp_path / "state")) == 1 and venue.calls.get("place", 0) == places
                )
                assert (
                    sum(
                        o["side"] == "sell" and o["status"] == "open" for o in venue.orders.values()
                    )
                    == 1
                )
                if boot_gap == "recover":
                    sync.stream.inject("gap")
                    interrupted = await restarted.step()
                    assert interrupted["recovery_hold"] and not interrupted["running"]
                    await sync.reconnect()
                    established = await restarted.step()
                    assert not established["recovery_hold"] and not established["running"]
                    assert established["restart_armed"] and venue.calls.get("place", 0) == places
            finally:
                await restarted.close()

        await reboot(1)
        await reboot(0)

    asyncio.run(run())


@pytest.mark.parametrize("change", ["hint", "gap", "fill"])
def test_okx_account_change_after_approval_stops_the_unsent_part_of_a_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("okx",))
        s = await service(tmp_path, cfg)
        a = s.accounts["okx"]
        wire = CCXTSpotTransport("okx", a.account, mock_responses=[])
        call = s.owner.call
        staged: dict[str, list[Row]] = {}
        changed = False

        async def observe(request: Row) -> Any:
            nonlocal changed
            result = await call(request)
            if request["type"] == "attempt_batch":
                staged.update(_stage_buy_replies(wire, result))
            elif request["type"] == "send_check_batch" and a.calls["place"] == 1:
                # The second order already passed owner validation. Change the
                # private evidence immediately before its final transport check.
                assert result and all(result.values()) and not changed
                (cid,) = a.orders
                if change == "fill":
                    a.match(cid, NOW - 1)
                elif change == "hint":
                    sync.stream.inject("orders", [a.orders[cid]])
                else:
                    sync.stream.inject("gap")
                changed = True
            return result

        try:
            sync = await _watch_okx(s, wire, monkeypatch)
            assert not (await s.step())["recovery_hold"]
            events = facts(cfg, asset="BTC")
            events[0]["market"]["raw_id"] = "BTC-USDT"
            await s.feed(events)
            await s.control("resume", "test", "invented OKX", confirmed=True)
            await call(dict(type="tick", now_ms=NOW))
            ids = [cmd["id"] for cmd in (await call(dict(type="ready_commands")))[:2]]
            monkeypatch.setattr(s.owner, "call", observe)
            sent, refused = await s.gateway.dispatch_batch(ids)
            assert changed and sent["error"] is None and refused["outcome"] == "deferred"
            assert a.calls["place"] == len(a.orders) == 1
            assert wire._mock_orders == {ids[1]: staged[ids[1]]} and not wire._replies
            assert posted(tmp_path / "state") == a.trades
            assert len(a.trades) == int(change == "fill")
            if change == "gap":
                assert sync.degraded and sent["outcome"] == "held"
                assert (await s.gateway.synchronize())["recovery_hold"]
            else:
                assert not sync.pending and sync.status()["last_read"] == "full"
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("when", ["sdk_preflight", "after_send_check"])
def test_halt_during_ccxt_preflight_revokes_admitted_grid_before_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("okx",))
        s = await service(tmp_path, cfg)
        a = s.accounts["okx"]
        transport = CCXTSpotTransport("okx", a.account, mock_responses=[])
        prepare, call = transport._sdk.prepare, s.owner.call
        staged: dict[str, list[Row]] = {}
        admitted: list[int] = []

        async def observe(request: Row) -> Any:
            result = await call(request)
            if request["type"] == "attempt_batch":
                staged.update(_stage_buy_replies(transport, result))
            elif (
                when == "after_send_check"
                and request["type"] == "send_check_batch"
                and not admitted
            ):
                assert result and all(result.values())
                # Commit the halt before the event loop delivers an older positive check.
                await halt()
            return result

        async def halt() -> None:
            status = await s.control("emergency_halt", "test", when, confirmed=True)
            admitted.append(status["attempted_commands"])

        async def halt_after_prepare(cmd: Row) -> str:
            wire = await prepare(cmd)
            if not admitted:
                await halt()
            return wire

        try:
            await s.watch_paper_orders(transport)
            monkeypatch.setattr(s.owner, "call", observe)
            if when == "sdk_preflight":
                monkeypatch.setattr(transport._sdk, "prepare", halt_after_prepare)
            events = facts(cfg, asset="BTC")
            events[0]["market"]["raw_id"] = "BTC-USDT"
            await s.feed(events)
            await s.control("resume", "test", "invented OKX", confirmed=True)
            async with asyncio.timeout(5):
                state = await s.step()
            assert admitted == [18] and state["emergency"] and not state["running"]
            assert not state["attempted_commands"] and not state["working_orders"]
            assert len(staged) == 18 and transport._mock_orders == staged and not transport._replies
            assert not a.orders and not a.calls["place"] and not a.calls["cancel"]
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "fault",
    ["retire", "spread", "expired_book", "expired_receipt", "changed_receipt", "queued_book"],
)
def test_ccxt_placement_requires_current_financial_approval_at_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    async def run() -> None:
        now = time.monotonic_ns()
        monkeypatch.setattr(time, "monotonic_ns", lambda: now)
        cfg = settings(tmp_path, ("okx",))
        cfg["book_age_ms"] = 25
        s = await service(tmp_path, cfg)
        a = s.accounts["okx"]
        transport = CCXTSpotTransport("okx", a.account, mock_responses=[])
        call = s.owner.call
        changed = False
        delayed = fault in ("expired_receipt", "changed_receipt", "queued_book")
        queued = asyncio.Event()
        pending: asyncio.Task[None] | None = None

        async def submit_book() -> None:
            # Owner.call enqueues before its first await. Let the check return as
            # soon as the writer has the update, without awaiting its response.
            queued.set()
            assert (await call(wide))["accepted"]

        async def observe(request: Row) -> Any:
            nonlocal changed, now, pending
            result = await call(request)
            if request["type"] == "attempt_batch":
                (attempt,) = result
                assert attempt["status"] == "attempted"
                transport.stage_mock_order(attempt["id"], [reply])
            elif request["type"] == "send_check_batch" and delayed and not changed:
                # Delay delivery of an already approved check to the transport.
                assert result and all(result.values())
                if fault == "expired_receipt":
                    now += 26_000_000
                elif fault == "changed_receipt":
                    await s.feed([wide])
                else:
                    pending = asyncio.create_task(submit_book())
                    await queued.wait()
                changed = True
            return result

        async def final_poll() -> bool:
            nonlocal changed, now
            permitted = await s._allow_placement()
            if transport._lock.locked() and not changed and not delayed:
                # Only delay the final asynchronous poll inside SDK dispatch, never pacing.
                if fault == "retire":
                    await s.control("retire", "test", fault, market=cmd["market"], confirmed=True)
                elif fault == "spread":
                    await s.feed([wide])
                else:
                    now += 26_000_000
                changed = True
            return permitted

        try:
            await s.watch_paper_orders(transport)
            events = facts(cfg, asset="BTC")
            events[0]["market"]["raw_id"] = "BTC-USDT"
            wide = dict(events[2], ask="170")
            await s.feed(events)
            await s.control("resume", "test", "invented OKX", confirmed=True)
            await call(dict(type="tick", now_ms=NOW))
            cmd = (await call(dict(type="ready_commands")))[0]
            reply = ok([dict(ordId="1", clOrdId=cmd["client_id"], sCode="0", sMsg="")])
            monkeypatch.setattr(s.owner, "call", observe)
            monkeypatch.setattr(a, "allow_placement", final_poll)
            async with asyncio.timeout(5):
                (receipt,) = await s.gateway.dispatch_batch([cmd["id"]])
                if pending is not None:
                    await pending
            assert changed and receipt["outcome"] == "deferred"
            assert transport._mock_orders == {cmd["id"]: [reply]} and not transport._replies
            assert not a.orders and not a.calls["place"] and not a.calls["cancel"]
            assert not (await call(dict(type="status")))["attempted_commands"]
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("venue", VENUES)
def test_private_roster_must_cover_idle_markets_before_account_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, venue: str
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, (venue,))
        s = await service(tmp_path, cfg)
        try:
            for asset in ("TEST1", "TEST2"):
                await s.feed(facts(cfg, 0, asset))
            a = s.accounts[venue]
            assert not a.orders and len(s.owner._runtime.allocations) == 2
            roster = {"TEST1/USDT": native_id(venue, "TEST1/USDT")}
            before = unchanged(s.owner, tmp_path)
            async with _native_account(
                monkeypatch, venue, False, account=a.account, roster=roster
            ) as (sync, _, wire, _):
                sent = len(wire.sent)
                with pytest.raises(ValueError, match="roster"):
                    await sync.inspect(s.owner, max_requests=1)
                assert len(wire.sent) == sent and not sync.current
            assert unchanged(s.owner, tmp_path) == before
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("venue", VENUES)
def test_only_clean_inspections_may_narrow_the_next_native_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, venue: str
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, (venue,))
        s = await service(tmp_path, cfg)
        a = s.accounts[venue]
        try:
            for asset in ("TEST1", "TEST2"):
                await s.feed(facts(cfg, 0, asset))
            await s.control("resume", "test", "invented", confirmed=True)
            assert (await s.step())["working_orders"] == 36
            roster = {r["symbol"]: native_id(venue, r["symbol"]) for r in a.orders.values()}
            first, second = roster
            pages = await _native_pages(a, roster)
            before = unchanged(s.owner, tmp_path)
            async with _native_account(
                monkeypatch, venue, False, account=a.account, roster=roster, replies=pages
            ) as (sync, peer, wire, _):

                async def unpaced(cost: Any) -> None:
                    pass

                monkeypatch.setattr(sync.transport._client, "throttle", unpaced)
                audit_pages = 1 + PENDING_REQUESTS.get(venue, 0)
                scoped_pages = audit_pages if venue in ("bingx", "kucoin") else 1
                check = await sync.inspect(s.owner, max_requests=len(pages) + audit_pages)
                assert check["read_symbols"] is None and check["open_orders"] == 36
                for symbol in (second, first):
                    if symbol == first:
                        cid = next(
                            k
                            for k, r in a.orders.items()
                            if r["symbol"] == first and r["price"] == "100"
                        )
                        a.match(cid, NOW - 1)
                    await _native_order_push(sync, peer, symbol)
                    pages = await _native_pages(a, {symbol: roster[symbol]}, scoped=True)
                    _queue_native_pages(wire, venue, pages)
                    check = await sync.inspect(s.owner, max_requests=len(pages) + scoped_pages)
                    assert check["read_symbols"] == [symbol]
                    assert check["open_orders"] == 18 - int(symbol == first)
                    assert check["new_executions"] == check["executions"] == int(symbol == first)
                    assert check["complete"] is False and not wire.replies
                    assert sync.pending and not sync.current and sync.status()["full_ms"] is None
                    assert not posted(tmp_path / "state")
                # An observed execution is unposted. Even an unrelated notification
                # now needs a full recheck including that same execution.
                await _native_order_push(sync, peer, second)
                pages = await _native_pages(a, roster)
                _queue_native_pages(wire, venue, pages)
                again = await sync.inspect(s.owner, max_requests=len(pages) + audit_pages)
                assert again["read_symbols"] is None and again["open_orders"] == 35
                assert again["new_executions"] == 1 and not wire.replies
                assert again["execution_digest"] == check["execution_digest"]
            assert unchanged(s.owner, tmp_path) == before
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("venue", VENUES)
def test_only_the_independent_invented_account_posts_the_checked_fill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, venue: str
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, (venue,))
        s = await service(tmp_path, cfg)
        a = s.accounts[venue]
        try:
            for asset in ("TEST1", "TEST2"):
                await s.feed(facts(cfg, 0, asset))
            await s.control("resume", "test", "invented", confirmed=True)
            assert (await s.step())["working_orders"] == 36
            roster = {r["symbol"]: native_id(venue, r["symbol"]) for r in a.orders.values()}
            a.match(next(cid for cid, r in a.orders.items() if r["price"] == "100"), NOW - 1)
            pages = await _native_pages(a, roster)
            before = unchanged(s.owner, tmp_path)
            with monkeypatch.context() as patch:
                async with _native_account(
                    patch, venue, False, account=a.account, roster=roster, replies=pages
                ) as (sync, _, wire, _):
                    check = await sync.inspect(
                        s.owner,
                        max_requests=len(pages) + (1 + PENDING_REQUESTS.get(venue, 0)),
                    )
                    assert not wire.replies and sync.pending and not sync.current
                    assert sync.status()["full_ms"] is None and sync.stream.ready
                    assert check["sequence"] == before[0] and check["venue"] == venue
                    assert check["complete"] is False and check["open_orders"] == 35
                    assert (
                        check["executions"]
                        == check["new_executions"]
                        == check["closed_orders"]
                        == 1
                    )
                    assert "commands" not in check and "trades" not in check
            assert unchanged(s.owner, tmp_path) == before and not posted(tmp_path / "state")
            source = CCXTSpotTransport(venue, a.account, mock_responses=pages)
            await s.watch_account(source, roster)
            settled = await s.gateway.synchronize()
            assert not settled["recovery_hold"] and settled["working_orders"] == 35
            fills = posted(tmp_path / "state")
            assert len(fills) == 1 and identity(fills) == check["execution_digest"]
            before = unchanged(s.owner, tmp_path)
            with monkeypatch.context() as patch:
                async with _native_account(
                    patch, venue, False, account=a.account, roster=roster, replies=pages
                ) as (sync, _, wire, _):
                    again = await sync.inspect(
                        s.owner,
                        max_requests=len(pages) + (1 + PENDING_REQUESTS.get(venue, 0)),
                    )
                    assert not wire.replies and again["complete"] is False
                    assert again["executions"] == 1 and again["new_executions"] == 0
                    assert again["execution_digest"] == identity([])
            assert unchanged(s.owner, tmp_path) == before and posted(tmp_path / "state") == fills
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "case", ["ordered", "changed", "progress", "regress", "equal", "missing", "contradictory"]
)
def test_gate_native_execution_precision_survives_settlement_and_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    async def run() -> None:
        # Gate's pinned SDK expects 13 digits before the fractional millisecond.
        now = 1_800_000_000_000
        stamp = now - 1
        cfg = settings(tmp_path, ("gate",))
        roster = {"BTC/USDT": "BTC_USDT"}
        s = await service(tmp_path, cfg, clock=lambda: now)
        try:
            events = facts(cfg, asset="BTC", at=now)
            events[1]["rows"][:0] = [[now - h * 3_600_000] + ["100"] * 4 for h in range(720, 3, -1)]
            await s.feed(events)
            await s.control("resume", "test", "invented Gate", confirmed=True)
            assert (await s.step())["working_orders"] == 18
            a = s.accounts["gate"]
            for cid in list(a.orders)[:2]:
                a.match(cid, stamp)

            async def image(*fractions: str) -> list[Any]:
                replies = await _native_pages(a, roster)
                for row, suffix in zip(replies[-2], fractions, strict=True):
                    row.update(create_time=str(stamp // 1000), create_time_ms=f"{stamp}{suffix}")
                return replies

            # Both order IDs and page order run opposite to execution time.
            later = {"equal": ".123000", "missing": ""}.get(case, ".456")
            pages = await image(later, ".123")
            replay = pages
            if case == "changed":
                replay = await image(later, ".123001")
            if case in {"progress", "regress"}:
                # The second independent venue image contains one new execution.
                a.match(list(a.orders)[2], stamp)
                replay = await image(later, ".123", ".456001" if case == "progress" else ".455999")
            source = CCXTSpotTransport("gate", a.account, mock_responses=pages)
            sync = await s.watch_account(source, roster)
            if case == "contradictory":
                advance = sync.advance

                async def disagree(*args: Any, **kwargs: Any) -> Row | None:
                    result = await advance(*args, **kwargs)
                    if result is not None:
                        result["trades"][0]["timestamp"] -= 1
                    return result

                monkeypatch.setattr(sync, "advance", disagree)
            status = await s.gateway.synchronize()
            assert not source._replies
            fills = posted(tmp_path / "state")
            if case in {"equal", "missing", "contradictory"}:
                assert status["recovery_hold"] and status["markets"][0]["owned"] == "0"
                assert not fills
                return
            assert not status["recovery_hold"] and status["markets"][0]["owned"] == "2"
            (allocation,) = s.owner._runtime.allocations.values()
            assert [f["trade_id"] for f in allocation.state["fills"]] == ["2", "1"]
            assert sorted(
                (f["id"], f["order"], f["timestamp"], f["sub_ms_ns"], f["cost"]) for f in fills
            ) == [("1", "1", stamp, 456000, "100"), ("2", "2", stamp, 123000, "95")]
            await s.backup()
            assert s.backup_path and restore(s.backup_path, tmp_path / "copy")["backup_verified"]
        finally:
            await s.close()

        clone = await service(tmp_path, cfg, clock=lambda: now, state="copy")
        try:
            assert clone.status["recovery_hold"]
            (recovered,) = clone.owner._runtime.allocations.values()
            assert (recovered.last_fill_ms, recovered.last_fill_sub_ms_ns) == (stamp, 456000)
            source = CCXTSpotTransport("gate", a.account, mock_responses=replay)
            await clone.watch_account(source, roster)
            replayed = await clone.gateway.synchronize()
            assert not source._replies and replayed["recovery_hold"] is (
                case in {"changed", "regress"}
            )
            receipts = posted(tmp_path / "copy")
            if case == "progress":
                assert replayed["markets"][0]["owned"] == "3" and receipts[:-1] == fills
                assert (receipts[-1]["id"], receipts[-1]["sub_ms_ns"]) == ("3", 456001)
            else:
                assert (
                    replayed["markets"][0]["owned"] == "2" and replayed["funds"] == status["funds"]
                )
                assert receipts == fills
        finally:
            await clone.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "fault",
    [
        "lock",
        "balance",
        "foreign",
        "uncovered",
        "term",
        "fee",
        "timestamp",
        "order",
        "cost",
        "complete",
        "scope",
        "source",
        "degraded",
        "account",
        "sequence",
        "late_push",
        "budget",
        "late_ack",
        "epoch",
        "stale",
        "delivery",
        "expired",
        "cancel",
    ],
)
def test_inconsistent_or_stale_private_data_never_changes_the_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("okx",))
        s = await service(tmp_path, cfg)
        a = s.accounts["okx"]
        try:
            await s.feed(facts(cfg, 0, "TEST"))
            await s.control("resume", "test", "invented", confirmed=True)
            assert (await s.step())["working_orders"] == 18
            a.match(next(cid for cid, row in a.orders.items() if row["price"] == "100"), NOW - 1)
            roster = {"TEST/USDT": "TEST-USDT"}
            pages = await _native_pages(a, roster)
            before = unchanged(s.owner, tmp_path)
            async with _native_account(
                monkeypatch, "okx", False, account=a.account, roster=roster, replies=pages
            ) as (sync, peer, wire, event):
                original = sync.advance
                inspect = s.owner._inspect_private

                async def unpaced(cost: Any) -> None:
                    pass

                async def changed(*args: Any, **kwargs: Any) -> Row | None:
                    result = await original(*args, **kwargs)
                    if result is None:
                        return None
                    row = result["open"][0]
                    trade = result["trades"][0]
                    balance = result["balances"]["USDT"]
                    if fault == "lock":
                        balance.update(used=balance["free"], free=balance["used"])
                    if fault == "balance":
                        result["balances"]["OTHER"] = {"total": "1", "free": "1", "used": "0"}
                    if fault == "foreign":
                        row["clientOrderId"] = "untrusted-sensitive-field"
                    if fault == "uncovered":
                        result["open"].pop()
                    if fault == "term":
                        row["price"] = "101"
                    if fault == "fee":
                        trade["fees"] = []
                        trade["fee"] = None
                    if fault == "timestamp":
                        trade["info"]["fillTime"] = str(NOW + 1)
                    if fault == "order":
                        trade["order"] = row["id"]
                    if fault == "cost":
                        trade["cost"] = "0.1"
                    if fault == "complete":
                        result["complete"] = True
                    if fault == "scope":
                        result.update(since=0, read_symbols=list(roster))
                    if fault == "source":
                        result.update(ccxt_fixture=True)
                    if fault == "degraded":
                        result["stream_degraded"] = True
                    if fault == "account":
                        result["account"] = "another"
                    if fault == "sequence":
                        await s.owner.call(dict(type="audit", event="interleaved operator action"))
                    if fault == "epoch":
                        result["stream_epoch"] += 1
                    if fault == "stale":
                        result["stream_observed_ms"] -= 30001
                    if fault == "delivery":
                        sync.stream._arriving("orders")
                    return result

                async def race(*args: Any, **kwargs: Any) -> Row:
                    result = await inspect(*args, **kwargs)
                    if "execution_digest" in result:
                        if fault == "late_push":
                            peer.on_message_callback(peer, event)
                        if fault == "late_ack":
                            sync.acknowledge(True)
                        if fault == "cancel":
                            raise asyncio.CancelledError()
                        if fault == "expired":
                            sync._clock = lambda: NOW + 30001
                    return result

                monkeypatch.setattr(sync.transport._client, "throttle", unpaced)
                monkeypatch.setattr(sync, "advance", changed)
                monkeypatch.setattr(s.owner, "_inspect_private", race)
                if fault == "cancel":
                    with pytest.raises(asyncio.CancelledError):
                        await sync.inspect(s.owner, max_requests=32)
                elif fault in {"epoch", "stale", "delivery", "late_push", "expired"}:
                    with pytest.raises(AccountRevisionChanged):
                        await sync.inspect(s.owner, max_requests=32)
                elif fault == "late_ack":
                    with pytest.raises(ValueError, match="cannot acknowledge"):
                        await sync.inspect(s.owner, max_requests=32)
                elif fault == "budget":
                    with pytest.raises(ValueError, match="budget exhausted"):
                        await sync.inspect(s.owner, max_requests=2)
                    assert len(wire.sent) == 2
                else:
                    with pytest.raises(LiveError, match="^private account inspection refused$"):
                        await sync.inspect(s.owner, max_requests=32)
                assert sync.pending and not sync.current and sync.status()["full_ms"] is None
                assert sync._inspection is None and not sync.full_pending
            after = unchanged(s.owner, tmp_path)
            if fault == "sequence":
                assert after[0] == before[0] + 1 and after[1:-1] == before[1:-1]
            else:
                assert after == before
            assert not posted(tmp_path / "state")
            assert (await s.owner.call({"type": "cursor"}))["sequence"] == after[0]
            assert b"untrusted-sensitive-field" not in after[-1]
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("fault", ["account", "roster", "pending", "busy", "mock", "deadline"])
def test_private_inspection_refuses_before_first_account_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("okx",))
        s = await service(tmp_path, cfg)
        a = s.accounts["okx"]
        try:
            await s.feed(facts(cfg, 0, "TEST"))
            await s.control("resume", "test", "invented", confirmed=True)
            assert (await s.step())["working_orders"] == 18
            roster = {"TEST/USDT": "TEST-USDT"}
            pages = await _native_pages(a, roster)
            before = unchanged(s.owner, tmp_path)
            if fault == "mock":
                from grid.exchange.account_sync import AccountSync

                t = CCXTSpotTransport("okx", a.account, mock_responses=pages)
                mock = AccountSync(t, roster, max_age_ms=30000)
                try:
                    await mock.start()
                    with pytest.raises(ValueError):
                        await mock.inspect(s.owner, max_requests=32)
                    assert t._replies and len(t._replies) == len(pages)
                finally:
                    await mock.close()
                    await t.close()
                return
            if fault == "roster":
                roster = {"OTHER/USDT": "OTHER-USDT"}
            async with _native_account(
                monkeypatch,
                "okx",
                False,
                account="another" if fault == "account" else a.account,
                roster=roster,
                replies=pages,
            ) as (sync, _, wire, _):
                if fault == "pending":
                    sync.stream._confirmed.clear()
                if fault in ("deadline", "busy"):
                    entered = asyncio.Event()

                    async def stall(*args: Any) -> Row:
                        entered.set()
                        await asyncio.Event().wait()
                        raise AssertionError

                    monkeypatch.setattr(s.owner, "_inspect_private", stall)
                    if fault == "deadline":
                        sync._age = 5
                        with pytest.raises(TimeoutError):
                            await sync.inspect(s.owner, max_requests=32)
                    else:
                        work = asyncio.create_task(sync.inspect(s.owner, max_requests=32))
                        await asyncio.wait_for(entered.wait(), 1)
                        with pytest.raises(ValueError):
                            await sync.inspect(s.owner, max_requests=32)
                        with pytest.raises(ValueError):
                            await sync.advance()
                        with pytest.raises(ValueError):
                            await sync.reconnect()
                        work.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await work
                else:
                    with pytest.raises(LiveError if fault == "account" else ValueError):
                        await sync.inspect(s.owner, max_requests=32)
                assert not wire.sent and not wire.frames and sync._inspection is None
            assert unchanged(s.owner, tmp_path) == before
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "case",
    [
        "explicit",
        "quiet",
        "wallet",
        "lost_hint",
        "sequence",
        "epoch",
        "age",
        "mono",
        "since",
        "symbols",
        "omitted",
        "balance",
        "late_push",
        "cancel",
        "budget",
        "decimal",
        "unresolved_cancel",
        "unresolved_terminal",
        "unknown",
        "overfill",
        "backward",
    ],
)
def test_private_incremental_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """No event or error can pass a private cursor into normal delivery or extend its age."""
    from copy import deepcopy
    from dataclasses import replace

    from grid.live import reconciliation

    async def run() -> None:
        cfg = settings(tmp_path, ("okx",))
        s = await service(tmp_path, cfg)
        a = s.accounts["okx"]
        try:
            for asset in ("TEST1", "TEST2"):
                await s.feed(facts(cfg, 0, asset))
            await s.control("resume", "test", "invented", confirmed=True)
            assert (await s.step())["working_orders"] == 36
            roster = {r["symbol"]: native_id("okx", r["symbol"]) for r in a.orders.values()}
            target = next(iter(roster))
            pages = await _native_pages(a, roster)
            before = unchanged(s.owner, tmp_path)
            async with _native_account(
                monkeypatch, "okx", False, account=a.account, roster=roster, replies=pages
            ) as (sync, peer, wire, event):

                async def unpaced(cost: Any) -> None:
                    pass

                monkeypatch.setattr(sync.transport._client, "throttle", unpaced)
                prior = reconciliation.inspect_private

                def pending(*args: Any) -> Row:
                    runtime, snapshot, allocations, now, scope = args
                    key, original = allocations[0]
                    changed = replace(
                        original,
                        state=deepcopy(original.state),
                        bindings=deepcopy(original.bindings),
                    )
                    order = changed.state["orders"][0]
                    if case == "unresolved_cancel":
                        changed.bindings[order["id"]]["cancel_attempted"] = True
                    elif case == "unknown":
                        order["unknown"] = True
                    else:
                        order["terminal_amount"] = order["filled"]
                    return prior(runtime, snapshot, [(key, changed), *allocations[1:]], now, scope)

                if case in ("unresolved_cancel", "unresolved_terminal", "unknown"):
                    monkeypatch.setattr(reconciliation, "inspect_private", pending)
                first = await sync.inspect(s.owner, max_requests=32)
                assert first["read_symbols"] is None and not first["new_executions"]
                monkeypatch.setattr(reconciliation, "inspect_private", prior)
                if case != "quiet":
                    await _native_order_push(sync, peer, target)
                if case == "wallet":
                    peer.on_message_callback(peer, event)
                    async with asyncio.timeout(1):
                        while sync.stream.revision != 2:
                            await asyncio.sleep(0)
                if case == "lost_hint":
                    sync.stream.drain()
                    await _native_order_push(sync, peer, target)
                if case == "sequence":
                    await s.owner.call(dict(type="audit", event="account inspection intervened"))
                    before = unchanged(s.owner, tmp_path)
                if case == "epoch":
                    sync.epoch += 1
                if case == "age":
                    sync._clock = lambda: NOW + 15000
                if case == "mono":
                    sync._full_until -= 15_000_000_000
                if case in (
                    "explicit",
                    "quiet",
                    "wallet",
                    "lost_hint",
                    "sequence",
                    "epoch",
                    "age",
                    "mono",
                    "unresolved_cancel",
                    "unresolved_terminal",
                    "unknown",
                ):
                    _queue_native_pages(wire, "okx", pages)
                    check = await sync.inspect(s.owner, max_requests=32, full=case == "explicit")
                    assert check["read_symbols"] is None and check["open_orders"] == 36
                else:
                    narrow = await _native_pages(a, {target: roster[target]}, scoped=True)
                    _queue_native_pages(wire, "okx", narrow)
                    advance = sync.advance

                    async def change(*args: Any, **kwargs: Any) -> Row | None:
                        obs = await advance(*args, **kwargs)
                        if obs is None:
                            return None
                        assert obs["read_symbols"] == [target]
                        row = obs["open"][0]
                        if case == "since":
                            obs["since"] += 1
                        if case == "symbols":
                            obs["read_symbols"] = sorted(roster)
                        if case == "omitted":
                            obs["open"].pop()
                        if case == "balance":
                            bal = obs["balances"]["USDT"]
                            bal["free"], bal["used"] = bal["used"], bal["free"]
                        if case == "late_push":
                            await _native_order_push(sync, peer, target)
                        if case == "cancel":
                            raise asyncio.CancelledError
                        if case == "decimal":
                            for key in ("amount", "filled", "remaining", "price"):
                                row[key] += "0" if "." in row[key] else ".0"
                        if case in ("overfill", "backward"):
                            row["filled"] = "900000" if case == "overfill" else "-0.1"
                        return obs

                    monkeypatch.setattr(sync, "advance", change)
                    if case == "decimal":
                        check = await sync.inspect(s.owner, max_requests=32)
                        assert check["read_symbols"] == [target] and check["open_orders"] == 18
                        assert not check["new_executions"]
                        # A scoped refresh cannot roll the original deadline forward.
                        sync._clock = lambda: NOW + 15000
                    else:
                        errors = {
                            "cancel": asyncio.CancelledError,
                            "late_push": AccountRevisionChanged,
                            "budget": ValueError,
                        }
                        with pytest.raises(errors.get(case, LiveError)):
                            await sync.inspect(s.owner, max_requests=1 if case == "budget" else 32)
                        assert sync._checked is None
                    if case == "budget":
                        wire.replies.clear()
                    monkeypatch.setattr(sync, "advance", advance)
                    await _native_order_push(sync, peer, target)
                    _queue_native_pages(wire, "okx", pages)
                    check = await sync.inspect(s.owner, max_requests=32)
                    assert check["read_symbols"] is None and check["open_orders"] == 36
                assert not wire.replies and sync.pending and sync.status()["full_ms"] is None
                assert unchanged(s.owner, tmp_path) == before
        finally:
            await s.close()

    asyncio.run(run())
