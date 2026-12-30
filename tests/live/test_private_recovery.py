"""Recovery deadlines and complete page guards for private account readers."""

from __future__ import annotations

import asyncio
import copy
import multiprocessing
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import aiohttp
import ccxt.pro as ccxt  # type: ignore[import-untyped]
import pytest
import pytest_socket

from grid.exchange import account_stream, spot
from grid.exchange.account_sync import AccountSync
from grid.exchange.models import Failure, ReadError
from grid.exchange.order_audit import market
from grid.exchange.pagination import PAGE_SIZE, account_rows, following
from grid.exchange.spot import AccountRevisionChanged, CCXTSpotTransport
from grid.live.owner import LiveError, Owner
from grid.live.paper import PaperAccount
from grid.live.store import Store
from tests.live.test_account_stream import Wire, bootstrap, subscribed
from tests.live.test_account_sync import ROSTER, A, empty, notice, venue_replies
from tests.live.test_okx_htx_account import confirm_business, confirmations, connection, pushes
from tests.live.test_private_spot import (
    BINGX_OCO_EMPTY,
    OKX_PENDING_QUERY,
    PENDING_REQUESTS,
    Response,
    bitfinex_notification,
    kucoin_empty_pending,
)
from tests.live.test_spot_snapshot import order
from tests.live.test_supervision import VENUES, service, settings
from tests.native.test_runtime import NOW

pytestmark = pytest.mark.usefixtures("empty_conditional_inventory")


@pytest.mark.parametrize("stage", ["after_ack", "before_submit", "during_write"])
@pytest.mark.parametrize("event", ["orders", "gap", "delivering"])
def test_private_resume_holds_a_changed_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str, event: str
) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path, ("okx", "demo")))
        t = CCXTSpotTransport("okx", s.accounts["okx"].account, mock_responses=empty())
        try:
            sync = await s.watch_account(t, ROSTER)
            original = s.owner.call
            synchronize = s.gateway.synchronize

            def changed() -> None:
                if event == "delivering":
                    sync.stream._arriving("orders")
                else:
                    sync.stream.inject(event, [notice()])

            async def before_submit() -> dict[str, Any]:
                status = await synchronize()
                asyncio.get_running_loop().call_soon(changed)
                return status

            async def race(request: dict[str, Any]) -> Any:
                if stage == "during_write" and request["type"] == "resume":
                    asyncio.get_running_loop().call_soon(changed)
                status = await original(request)
                if stage == "after_ack" and request["type"] == "account_sync":
                    # The gateway ACKs synchronously before releasing the caller.
                    asyncio.get_running_loop().call_soon(changed)
                return status

            with monkeypatch.context() as patch:
                patch.setattr(s.owner, "call", race)
                if stage == "before_submit":
                    patch.setattr(s.gateway, "synchronize", before_submit)
                result = await s.control("resume", "test", "private race", confirmed=True)
            held = await original({"type": "status"})
            assert held == result and held["recovery_hold"] and not held["running"]
            assert held["reconciled_venues"] == ["demo"] and held["account_checked_ms"] is None
            assert sync.pending and sync.status()["full_ms"] is None and not t._replies
            sequence = held["sequence"]
            if event == "orders":
                # Do not reuse the revoked cursor. Recovery alone never resumes.
                assert t._replies is not None
                t._replies.extend(empty() + empty()[:1])
                fresh = await s.gateway.synchronize()
                assert not fresh["recovery_hold"] and not fresh["running"]
                assert sync.status()["last_read"] == "full" and not sync.pending
                resumed = await s.control("resume", "test", "recovered", confirmed=True)
                assert resumed["running"] and not t._replies
        finally:
            await s.close()
        records: list[dict[str, Any]] = []
        with Store(tmp_path / "state") as store:
            store.replay(records.append)
        assert records[sequence - 1]["input"]["type"] == "account_hold"
        prior = records[sequence - 2]["input"]["type"]
        assert prior == ("resume" if stage == "during_write" else "reconcile")

    asyncio.run(run())


def _exit_before_private_hold(root: Path) -> None:
    assert multiprocessing.parent_process() is not None
    pytest_socket.disable_socket(allow_unix_socket=True)

    async def run() -> None:
        from tests.live.test_private_spot import provide_okx_algo_inventory

        s = await service(root, settings(root, ("okx",)))
        transport = CCXTSpotTransport("okx", s.accounts["okx"].account, mock_responses=empty())
        sync = await s.watch_account(transport, ROSTER)
        call = s.owner.call

        async def crash(request: dict[str, Any]) -> Any:
            if request["type"] == "account_hold":
                assert sync.pending and request["changed"] == ["okx"]
                os._exit(73)
            result = await call(request)
            if request["type"] == "resume":
                assert result["running"] and not result["recovery_hold"]
                sync.stream.inject("gap")
            return result

        with pytest.MonkeyPatch.context() as patch:
            provide_okx_algo_inventory(patch)
            patch.setattr(s.owner, "call", crash)
            await s.control("resume", "test", "crash window", confirmed=True)
        raise AssertionError("private hold was not requested")

    asyncio.run(run())


def test_process_exit_between_resume_and_private_hold_requires_recovery(tmp_path: Path) -> None:
    child = multiprocessing.get_context("spawn").Process(
        target=_exit_before_private_hold, args=(tmp_path,)
    )
    child.start()
    try:
        child.join(30)
        assert child.exitcode == 73
    finally:
        if child.is_alive():
            child.kill()
            child.join()
        child.close()

    records: list[dict[str, Any]] = []
    with Store(tmp_path / "state") as store:
        store.replay(records.append)
    assert records[-1]["input"]["type"] == "resume"

    async def run() -> None:
        owner = Owner(tmp_path / "state", settings(tmp_path, ("okx",)))
        try:
            status = await owner.call({"type": "status"})
            assert status["recovery_hold"] and not status["running"]
            assert status["account_checked_ms"] is None
            with pytest.raises(LiveError, match="complete reconciliation"):
                await owner.call(
                    dict(
                        type="resume",
                        expected_sequence=status["sequence"],
                        actor="test",
                        reason="stale proof",
                        confirmed=True,
                    )
                )
        finally:
            await owner.close()

    asyncio.run(run())


def test_cancelled_resume_finishes_the_private_hold_before_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path, ("okx",)))
        t = CCXTSpotTransport("okx", s.accounts["okx"].account, mock_responses=empty())
        sync = await s.watch_account(t, ROSTER)
        call = s.owner.call
        committed, checking = asyncio.Event(), asyncio.Event()
        release, publish = asyncio.Event(), asyncio.Event()

        async def delayed(request: dict[str, Any]) -> Any:
            if request["type"] == "account_hold":
                checking.set()
                await publish.wait()
            result = await call(request)
            if request["type"] == "resume":
                committed.set()
                await release.wait()
            return result

        monkeypatch.setattr(s.owner, "call", delayed)
        task = asyncio.create_task(s.control("resume", "test", "cancel race", confirmed=True))
        try:
            async with asyncio.timeout(3):
                await committed.wait()
                task.cancel()
                await asyncio.sleep(0)
                sync.stream.inject("gap")
                release.set()
                await checking.wait()
                task.cancel()
                closing = asyncio.create_task(s.close())
                await asyncio.sleep(0)
                assert not task.done() and not closing.done()
                publish.set()
                with pytest.raises(asyncio.CancelledError):
                    await task
                await closing
                assert not s.status["running"] and s.status["recovery_hold"]
        finally:
            release.set()
            publish.set()
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("venue", VENUES)
def test_reconnect_delay_stays_bounded_across_an_extended_outage(venue: str) -> None:
    async def run() -> None:
        t = CCXTSpotTransport(venue, "mock", mock_responses=[])
        assert t._replies is not None
        sync = AccountSync(t, {A: "btc_usdt" if venue == "xt" else "BTC-USDT"}, max_age_ms=30000)
        await sync.start()
        try:
            for retry in range(8):
                old = sync.stream
                old.inject("gap")
                with pytest.raises(ValueError, match="gap"):
                    await sync.advance(16)
                assert sync.degraded and sync.pending
                status = sync.status()
                assert status["channels"] == [] and status["reconnects"] == retry
                assert status["retry_ms"] is not None
                assert 0 < status["retry_ms"] <= 40001
                if retry >= 5:
                    assert status["retry_ms"] > 30000
                t._replies.extend(venue_replies(venue))
                fallback = await sync.advance(16)
                assert fallback and fallback["stream_degraded"] and "since" not in fallback
                sync.acknowledge(True)
                assert not sync.pending
                # Retry-After and token budgets override the retry timer.
                sync._retry_at = time.monotonic() - 1
                t._blocked_until = time.monotonic() + 50
                assert not sync.pending and sync.status()["retry_ms"] > 40000
                t._blocked_until = 0
                assert sync.pending
                t._replies.extend(venue_replies(venue))
                current = await sync.advance(16)
                assert current and "since" not in current and not current["stream_degraded"]
                assert current["stream_epoch"] == retry + 2 and sync.stream is not old
                sync.acknowledge(True)
                assert not sync.pending and not t._replies
                with pytest.raises(PermissionError):
                    old.inject("orders", [notice()])
            assert sync.status()["reconnects"] == 8
            await sync.reconnect()
            assert sync.status()["reconnects"] == 0
        finally:
            await sync.close()
            await t.close()

    asyncio.run(run())


def test_ping_without_subscriptions_never_confirms_coverage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        monkeypatch.setattr(account_stream, "_HEALTH_POLL_SECONDS", 0.005)
        async with connection(monkeypatch, "okx") as (stream, client, peer):
            peer.on_message_callback(peer, confirmations("okx")[0])
            assert stream.running and stream.channels and not stream.ready
            peer.last_message_at = client.milliseconds()
            monkeypatch.setattr(account_stream, "_SUBSCRIBE_MS", 1)
            await asyncio.wait_for(stream.dirty.wait(), 1)
            assert stream.gap and not stream.channels and not stream.ready

    asyncio.run(run())


def test_ack_after_first_read_requires_fresh_baseline(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        responses = empty() + empty(count=0)
        wire = Wire(monkeypatch, "okx", *(responses * 2))
        wire.okx_pending = {kind: {"code": "0", "data": []} for kind in OKX_PENDING_QUERY}
        t = CCXTSpotTransport("okx", "invented")
        sync = AccountSync(t, {A: ROSTER[A]}, max_age_ms=30000)
        try:
            await sync.start()
            async with asyncio.timeout(2):
                while len(wire.channels) < 4:
                    await asyncio.sleep(0.001)
            peer = wire.sessions[-1].clients["wss://ws.okx.com:443/ws/v5/private"]
            initial = await sync.advance(16)
            assert initial and initial["stream_degraded"] and not initial["complete"]
            sync.acknowledge(True)
            assert not sync.pending
            confirm_business(wire.sessions[-1])
            for frame in confirmations("okx"):
                peer.on_message_callback(peer, frame)
            assert sync.pending and sync.stream.ready
            result = await sync.advance(16)
            assert result and "since" not in result and not result["stream_degraded"]
            assert not result["complete"] and not wire.replies
        finally:
            await sync.close()
            await t.close()

    asyncio.run(run())


def test_xt_explicit_subscription_receipts(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        wire = Wire(monkeypatch, "xt", *bootstrap("xt"))
        t = CCXTSpotTransport("xt", "invented")
        stream = account_stream.PrivateAccountStream(t, {A: "btc_usdt"})
        try:
            _, peer = await subscribed(wire, stream)
            for channel in ("order", "trade", "balance"):
                assert not stream.ready
                key = peer.subscriptions[channel + "::spot"]["id"]
                peer.on_message_callback(peer, dict(id=key, code=0, msg="SUCCESS"))
            assert stream.ready and stream.channels == ["balance", "orders", "trades"]
            assert not stream.dirty.is_set()
        finally:
            await stream.close()
            await t.close()

    asyncio.run(run())


def test_gate_pagination_counts_each_pair_and_rejects_missing_groups() -> None:
    totals: dict[str, int] = {}

    def group(mid: str, size: int, n: int) -> dict[str, object]:
        return dict(currency_pair=mid, total=size, orders=[dict(currency_pair=mid)] * n)

    first = [group("BTC_USDT", 101, 100), group("ETH_USDT", 75, 75)]
    rows, _ = account_rows("gate", "open", first, 1, totals, scoped=False)
    assert len(rows) == 175
    for bad in ([], [group("BTC_USDT", 102, 2)], [group("BTC_USDT", 101, 0)]):
        with pytest.raises(ValueError):
            account_rows("gate", "open", bad, 2, totals, scoped=False)
    rows, _ = account_rows("gate", "open", [group("BTC_USDT", 101, 1)], 2, totals, scoped=False)
    assert len(rows) == 1


@pytest.mark.parametrize(
    ("stream", "collection", "count"), [("open", "orders", 2000), ("trades", "fills", PAGE_SIZE)]
)
def test_bingx_saturation_is_never_empty_history(stream: str, collection: str, count: int) -> None:
    with pytest.raises(ValueError, match="saturated"):
        account_rows("bingx", stream, dict(data={collection: [{}] * count}), 1, {}, scoped=False)


def test_kucoin_changed_total_requires_restart() -> None:
    totals: dict[str, int] = {}
    from tests.live.test_kucoin_history import active

    reply = active(51)
    with pytest.raises(ValueError):
        account_rows("kucoin", "open", reply, 1, totals, scoped=False)
    assert account_rows("kucoin", "open", reply, 1, totals, scoped=True)[1]
    with pytest.raises(ValueError):
        account_rows("kucoin", "open", active(52, 2), 2, totals, scoped=True)


def test_bitfinex_tied_history_boundary_is_never_split() -> None:
    rows = [
        dict(symbol=f"T{i}/USDT", timestamp=NOW, info=[0, 0, 0, 0, NOW, NOW], id=str(i + 1))
        for i in range(PAGE_SIZE)
    ]
    following("bitfinex", "closed", rows[:2], None)
    for bad in (rows, [rows[0], dict(rows[0], id="999")]):
        with pytest.raises(ValueError, match="ambiguous"):
            following("bitfinex", "closed", bad, None)


async def _native_pages(
    account: PaperAccount, roster: dict[str, str], *, scoped: bool = False
) -> list[Any]:
    """Build intercepted pages for the seven-venue, one-fill-per-BUY workload."""
    from tests.live.test_gate_kucoin_account import image as gate_image
    from tests.live.test_seven_account_sync import image

    # The shared image treats one symbol as a scoped read. Full reads still
    # use Gate's grouped list and HTX's next-time closed-order pagination.
    single_full = len(roster) == 1 and not scoped
    if single_full and account.venue == "gate":
        return await gate_image(account, roster)
    pages = await image(account, roster)
    if single_full and account.venue == "htx":
        closed = next(i + 1 for i, page in enumerate(pages[1:], 1) if not page["data"])
        if pages[closed]["data"]:
            assert not pages[closed + 1]["data"]
            del pages[closed + 1]
    return pages


def _queue_native_pages(
    wire: Wire, venue: str, pages: list[Any], *, interrupted: bool = False
) -> None:
    """Match the subscribed account and close each REST read with a second wallet."""
    if venue == "htx":
        pages = copy.deepcopy(pages)
        if pages[0]["data"].get("id") == 101:
            pages[0]["data"]["id"] = 87654
        for page in pages[1:]:
            data = page["data"]
            for row in data if isinstance(data, list) else [data]:
                if isinstance(row, dict) and row.get("account-id") == 101:
                    row["account-id"] = 87654
    if interrupted:
        wire.replies.append(Response(pages[0]))
    wire.replies.extend(Response(row) for row in (*pages, pages[0]))


async def _native_order_push(sync: AccountSync, peer: Any, symbol: str) -> None:
    """Deliver one symbol hint through the subscribed SDK peer, leaving it queued."""
    from tests.live.test_bingx_bitfinex_account import report
    from tests.live.test_gate_kucoin_account import gate_order, kucoin_order
    from tests.live.test_xt_account_stream import push

    venue = sync.venue
    mid = sync.stream.markets[symbol]
    event: Any
    if venue == "okx":
        event = pushes(venue)[0]
        event["arg"]["instId"] = mid
        event["data"] = [dict(order(100001), instId=mid)]
    elif venue == "htx":
        event = pushes(venue)[0]
        event["ch"] = f"orders#{mid}"
        event["data"]["symbol"] = mid
    elif venue == "gate":
        event = gate_order(currency_pair=mid)
    elif venue == "kucoin":
        event = kucoin_order(symbol=mid)
    elif venue == "xt":
        event = push("order", s=mid)
    elif venue == "bingx":
        event = report(s=mid, x="NEW", X="PENDING", t=0, l="0", z="0")
    else:
        assert venue == "bitfinex"
        row = bitfinex_notification("buy")[4][0]
        row[3] = mid
        event = [0, "on", row]
        async with asyncio.timeout(1):
            while "orders" not in peer.futures:
                await asyncio.sleep(0)
    stream = sync.stream
    before = stream.revision
    peer.on_message_callback(peer, event)
    async with asyncio.timeout(1):
        while stream.running and (stream.revision == before or stream.delivering):
            await asyncio.sleep(0)
    assert stream.ready and stream.revision == before + 1 and stream.dirty.is_set()
    await asyncio.sleep(0)  # Allow the SDK watcher to subscribe for the next order.


@asynccontextmanager
async def _native_account(
    monkeypatch: pytest.MonkeyPatch,
    venue: str,
    quiet_peer: bool,
    *,
    account: str = "invented",
    roster: dict[str, str] | None = None,
    replies: list[Any] | None = None,
) -> AsyncIterator[tuple[AccountSync, Any, Wire, object]]:
    """Intercept both sessions. Supplied pages omit the final matching wallet."""
    from tests.live import test_bingx_bitfinex_account as bb
    from tests.live import test_gate_kucoin_account as gk
    from tests.live import test_okx_htx_account as oh
    from tests.live.test_xt_account_stream import push

    pages = venue_replies(venue) if replies is None else replies
    adapter = {
        "bitfinex": bb.AccountWire,
        "bingx": bb.AccountWire,
        "gate": gk.BoundWire,
        "htx": oh.NativeWire,
    }.get(venue, Wire)
    wire = adapter(monkeypatch, venue, *bootstrap(venue))
    if venue == "okx":
        wire.okx_pending = {kind: {"code": "0", "data": []} for kind in OKX_PENDING_QUERY}
    elif venue == "gate":
        wire.gate_pending = []
    elif venue == "htx":
        wire.htx_pending = {"code": 200, "data": []}
    elif venue == "kucoin":
        wire.kucoin_pending = {
            kind: kucoin_empty_pending() for kind in ("stop-order", "oco/orders")
        }
    elif venue == "bingx":
        wire.bingx_pending = BINGX_OCO_EMPTY
    if replies is None and quiet_peer:
        _queue_native_pages(wire, venue, pages)
    _queue_native_pages(wire, venue, pages, interrupted=replies is None)

    def bind(name: str, identity: str, client: Any) -> None:
        assert (name, identity) == (venue, account)
        # The shared interceptor uses this sentinel only to install the stubs.
        wire.bind(name, "invented", client)
        if roster is not None:
            rows = []
            for symbol, mid in roster.items():
                base = symbol.partition("/")[0]
                lower = name in ("xt", "htx")
                rows.append(
                    dict(
                        market(name),
                        symbol=symbol,
                        id=mid,
                        lowercaseId=mid.lower(),
                        base=base,
                        baseId=base.lower() if lower else base,
                        quote="USDT",
                        quoteId="UST" if name == "bitfinex" else "usdt" if lower else "USDT",
                    )
                )
            client.set_markets(rows)

    monkeypatch.setattr(spot, "_bind_account", bind)
    t = CCXTSpotTransport(venue, account)
    markets = {A: t._client.market(A)["id"]} if roster is None else roster
    if replies is None:
        sync = AccountSync(t, markets, max_age_ms=30000)
    else:
        sync = AccountSync(t, markets, max_age_ms=30000, clock=lambda: NOW)
    try:
        await sync.start()
        async with asyncio.timeout(3):
            while len(wire.channels) < {"bitfinex": 1, "gate": 4, "okx": 4, "kucoin": 4}.get(
                venue, 3
            ):
                await asyncio.sleep(0.001)
        sdk = wire.sessions[-1]
        peer = next(v for k, v in sdk.clients.items() if k.startswith("wss://"))
        if venue == "okx":
            peer = sdk.clients["wss://ws.okx.com:443/ws/v5/private"]
            confirm_business(sdk)
        if venue in ("okx", "htx"):
            ack = oh.confirmations(venue)
            event: object = oh.pushes(venue)[-1]
        elif venue in ("gate", "kucoin"):
            ack = gk.acks(peer, venue)
            event = gk.balance(venue)
        elif venue == "bitfinex":
            ack = [bb.AUTH]
            event = [0, "wu", bb.WALLET]
        else:
            keys = (
                ("spot:balance", "spot:private")
                if venue == "bingx"
                else ("order::spot", "trade::spot", "balance::spot")
            )
            ack = [dict(id=peer.subscriptions[k]["id"], code=0, msg="SUCCESS") for k in keys]
            event = bb.BINGX_BALANCE if venue == "bingx" else push("balance")
        for frame in ack:
            peer.on_message_callback(peer, frame)
        assert sync.stream.ready and sync.stream.revision == 0 and not sync.stream.delivering
        yield sync, peer, wire, event
    finally:
        await sync.close()
        await t.close()


@pytest.mark.parametrize("venue", VENUES)
@pytest.mark.parametrize("failure", ["closing", "closed", "receive_error"])
def test_native_disconnect_revokes_private_read_immediately(
    monkeypatch: pytest.MonkeyPatch, venue: str, failure: str
) -> None:
    async def run() -> None:
        async with _native_account(monkeypatch, venue, True) as (sync, peer, wire, _):
            first = await sync.advance(16)
            assert first and not first["complete"] and sync.current
            if failure != "closing":
                sync.acknowledge(True)
                assert not sync.pending
            remaining = len(wire.replies)
            if failure == "receive_error":
                peer.reject(ConnectionError("invented receive failure"))
            else:
                kind = (
                    aiohttp.WSMsgType.CLOSING if failure == "closing" else aiohttp.WSMsgType.CLOSED
                )
                peer.handle_message(aiohttp.WSMessage(kind, None, None))
            # No yield to a watch task or CCXT's next receive loop.
            assert sync.stream.gap and sync.pending and not sync.current
            assert sync.stream.dirty.is_set() and not sync.stream.channels
            if failure == "closing":
                sync.acknowledge(True)
            peer.handle_message(aiohttp.WSMessage(aiohttp.WSMsgType.CLOSED, None, None))
            assert sync.stream.revision == 1
            with pytest.raises(ValueError, match="stream gap"):
                await sync.advance(16)
            assert len(wire.replies) == remaining and sync.status()["full_ms"] is None

    asyncio.run(run())


@pytest.mark.parametrize("venue", VENUES)
@pytest.mark.parametrize("quiet_peer", [False, True])
def test_native_push_discards_inflight_private_rest_pages(
    monkeypatch: pytest.MonkeyPatch, venue: str, quiet_peer: bool
) -> None:
    """Drive both CCXT boundaries on one account, without network or signatures."""

    async def run() -> None:
        async with _native_account(monkeypatch, venue, quiet_peer) as (sync, peer, wire, event):
            t = sync.transport
            if quiet_peer:
                first = await sync.advance(16)
                assert first and not first["complete"] and first["source"] == "private_rest"
                sync.acknowledge(True)
                assert not sync.pending
                original = t.balances

                async def changing() -> dict[str, Any]:
                    wallet = await original()
                    peer.on_message_callback(peer, event)
                    # Return without yielding to the SDK watch coroutine.
                    assert sync.stream.delivering and not sync.stream.dirty.is_set()
                    return wallet

                with monkeypatch.context() as patch:
                    patch.setattr(t, "balances", changing)
                    assert await sync.advance(1, restart_on_hint=True) is None
                assert sync.status()["revision_conflicts"] == 1
            else:
                assert await sync.advance(1) is None
                peer.on_message_callback(peer, event)
                assert sync.stream.delivering and not sync.stream.dirty.is_set()
                with pytest.raises(ValueError, match="changed"):
                    await sync.advance(1)
            assert not sync.stream.delivering
            assert sync.stream.ready and sync.stream.revision == 1
            assert sync.pending and not sync.current and len(wire.replies) == 5
            observed = await sync.advance(16)
            assert observed and observed["revision"] == 1 and "since" not in observed
            assert not observed["complete"] and observed["source"] == "private_rest"
            assert observed["balances"]["USDT"]["total"] == "10000" and not wire.replies
            assert sync.current and sync.status()["last_read"] == "full"
            assert sync.status()["requests"] == (6 if quiet_peer else 5) + PENDING_REQUESTS.get(
                venue, 0
            )
            if quiet_peer:
                sync.acknowledge(True)
                assert not sync.pending
            peer.on_message_callback(peer, event)
            assert sync.stream.delivering and sync.pending and not sync.current
            if not quiet_peer:
                sync.acknowledge(True)
                assert sync.pending and sync.status()["full_ms"] is None
            await asyncio.wait_for(sync.stream.dirty.wait(), 1)
            assert not sync.stream.delivering and sync.stream.revision == 2

    asyncio.run(run())


@pytest.mark.parametrize("venue", VENUES)
@pytest.mark.parametrize("stage", ["wallet", "orders", "closing_wallet", "quiet"])
def test_native_push_interrupts_unsigned_private_reads(
    monkeypatch: pytest.MonkeyPatch, venue: str, stage: str
) -> None:
    async def run() -> None:
        initial = stage in ("quiet", "closing_wallet")
        async with _native_account(monkeypatch, venue, initial) as (sync, peer, wire, event):
            t = sync.transport
            waiting, released, grant = asyncio.Event(), asyncio.Event(), asyncio.Event()

            async def immediate(cost: Any) -> None:
                pass

            async def blocked(cost: Any) -> None:
                waiting.set()
                try:
                    if stage == "orders":
                        peer.on_message_callback(peer, event)
                        assert sync.stream.delivering and not sync.stream.dirty.is_set()
                        return  # The SDK slot and the native frame arrive together.
                    await grant.wait()
                finally:
                    released.set()

            monkeypatch.setattr(t._client, "throttle", immediate)
            if stage == "quiet":
                assert await sync.advance(16)
                sync.acknowledge(True)
            elif stage == "orders":
                assert await sync.advance(1 + PENDING_REQUESTS.get(venue, 0)) is None
            elif stage == "closing_wallet":
                assert await sync.advance(4 + PENDING_REQUESTS.get(venue, 0)) is None
            before = len(wire.frames), len(wire.sent), len(wire.replies)
            with monkeypatch.context() as patch:
                patch.setattr(t._client, "throttle", blocked)
                async with asyncio.timeout(2):
                    work = asyncio.create_task(sync.advance(1, restart_on_hint=True))
                    await waiting.wait()
                    if stage != "orders":
                        peer.on_message_callback(peer, event)
                    if stage == "quiet":
                        assert await work is None  # Retain only a restart, no facts.
                    else:
                        with pytest.raises(AccountRevisionChanged):
                            await work
            assert not t._lock.locked()
            grant.set()
            await asyncio.wait_for(released.wait(), 1)
            assert (len(wire.frames), len(wire.sent), len(wire.replies)) == before
            assert sync.status()["revision_conflicts"] == 1 and sync.pending and not sync.current
            del wire.replies[:-5]  # Drop unused wallet fixtures, then read independently.
            fresh = await sync.advance(16)
            assert fresh and "since" not in fresh and fresh["revision"] == 1
            assert not fresh["complete"] and sync.current and not wire.replies
            sync.acknowledge(True)
            assert not sync.pending and not sync.status()["revision_conflicts"]

    asyncio.run(run())


@pytest.mark.parametrize("reason", ["cancel", "gap", "expiry", "rate_limit", "unresolved"])
def test_private_wait_releases_the_lock_without_bypassing_other_guards(
    monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    async def run() -> None:
        async with _native_account(monkeypatch, "okx", False) as (sync, peer, wire, event):
            t = sync.transport
            waiting, done = asyncio.Event(), asyncio.Event()

            async def wait(cost: Any) -> None:
                waiting.set()
                try:
                    if reason == "rate_limit":
                        t._blocked_until = time.monotonic() + 60
                    else:
                        await asyncio.Event().wait()
                finally:
                    done.set()

            monkeypatch.setattr(t._client, "throttle", wait)
            if reason == "expiry":
                sync._age = 100
            async with asyncio.timeout(2):
                work = asyncio.create_task(sync.advance(1))
                await waiting.wait()
                if reason == "cancel":
                    work.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await work
                elif reason == "rate_limit":
                    with pytest.raises(ReadError) as error:
                        await work
                    assert error.value.failure == Failure.RATE_LIMIT
                else:
                    if reason == "gap":
                        peer.reject(ConnectionError("invented disconnect"))
                    elif reason == "unresolved":
                        # The watch consumer is stalled. No hint is queued.
                        monkeypatch.setattr(peer.futures["account"], "resolve", lambda _: None)
                        peer.on_message_callback(peer, event)
                        assert sync.stream.delivering and not sync.stream.dirty.is_set()
                    with pytest.raises(ValueError):
                        await work
            assert not t._lock.locked()
            assert done.is_set() == (reason not in ("gap", "unresolved"))
            assert not wire.sent and not wire.frames
            assert sync.pending and not sync.current and not sync.full_pending
            if reason == "gap":
                with pytest.raises(ValueError, match="stream gap"):
                    await sync.advance(16)
        assert done.is_set()  # Transport shutdown reaps any pending charge.

    asyncio.run(run())


@pytest.mark.parametrize("next_read", ["pending", "granted", "different_cost"])
def test_only_a_still_pending_equal_weight_charge_can_follow_a_push(
    monkeypatch: pytest.MonkeyPatch, next_read: str
) -> None:
    async def run() -> None:
        async with _native_account(monkeypatch, "okx", False) as (sync, peer, wire, event):
            t = sync.transport
            waiting, grant, spent = asyncio.Event(), asyncio.Event(), asyncio.Event()
            costs = []

            async def throttle(cost: Any) -> None:
                costs.append(cost)
                waiting.set()
                await grant.wait()
                spent.set()

            monkeypatch.setattr(t._client, "throttle", throttle)
            weight = 1
            monkeypatch.setattr(t._client, "calculate_rate_limiter_cost", lambda *a: weight)
            async with asyncio.timeout(2):
                for _ in range(10):
                    work = asyncio.create_task(sync.advance(1))
                    await waiting.wait()
                    while sync.stream.dirty.is_set():
                        await asyncio.sleep(0)
                    peer.on_message_callback(peer, event)
                    with pytest.raises(AccountRevisionChanged):
                        await work
                    assert sync.pending and not wire.sent and not wire.frames
                    assert costs == [1] and not t._lock.locked()
                if next_read == "granted":
                    grant.set()
                    await spent.wait()
                if next_read == "different_cost":
                    weight = 2
                work = asyncio.create_task(sync.advance(1))
                while sync.stream.dirty.is_set():
                    await asyncio.sleep(0)
                grant.set()
                assert await work is None
                expected = {"pending": [1], "granted": [1, 1], "different_cost": [1, 2]}
                assert costs == expected[next_read] and len(wire.sent) == 1
                assert t._read_slot is None and not t._lock.locked()

    asyncio.run(run())


def test_bitfinex_idle_credit_preserves_queued_and_cancelled_charges() -> None:
    async def run() -> None:
        limiter = spot._BitfinexThrottler({"refillRate": 0.004})
        limiter.config["tokens"] = -2.7
        limiter._idle_at = time.monotonic() - 3
        queued = limiter(2.7)
        assert limiter._idle_at is None and limiter.config["tokens"] == 0
        queued.cancel()
        newer = limiter(2.7)
        limiter.response_completed()
        assert limiter._idle_at is None and len(limiter.queue) == 2
        await asyncio.sleep(0)
        assert queued.cancelled() and not newer.done() and limiter.config["tokens"] == -2.7
        await asyncio.wait_for(newer, timeout=3)

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["success", "revoked", "rate_limit"])
def test_bitfinex_idle_credit_requires_a_current_joined_response(
    monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    async def run() -> None:
        venue = "bitfinex"
        pages = venue_replies(venue)
        async with _native_account(monkeypatch, venue, False, replies=pages) as (
            sync,
            peer,
            wire,
            event,
        ):
            transport = sync.transport
            limiter = transport._client.throttler
            assert limiter is wire.sessions[-1].throttler

            # The socket is fully exited while _direct still owns the request.
            class Wallet(Response):
                async def __aexit__(self, *args: Any) -> None:
                    assert limiter._idle_at is None
                    if outcome == "revoked":
                        peer.on_message_callback(peer, event)

            reply = Wallet(pages[0])
            if outcome == "rate_limit":
                reply.status = 429
            wire.replies[0] = reply
            if outcome == "revoked":
                with pytest.raises(AccountRevisionChanged):
                    await sync.advance(1)
                assert limiter._idle_at is None and sync.pending and not sync.current
            elif outcome == "rate_limit":
                with pytest.raises(ReadError) as failure:
                    await sync.advance(1)
                assert failure.value.failure is Failure.RATE_LIMIT
                assert limiter._idle_at is None and transport._blocked_until > time.monotonic()
            else:
                assert await sync.advance(1) is None
                assert limiter._idle_at is not None
            assert len(wire.sent) == 1

    asyncio.run(run())


@pytest.mark.parametrize("status", [418, 429])
def test_push_after_signing_preserves_the_longer_rate_limit(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    async def run() -> None:
        async with _native_account(monkeypatch, "okx", False) as (sync, peer, wire, event):
            t = sync.transport
            deadline = time.monotonic() + 180
            send = aiohttp.ClientSession._request

            async def limited(*args: Any, **kwargs: Any) -> Any:
                response: Any = await send(*args, **kwargs)
                peer.on_message_callback(peer, event)
                t._blocked_until = deadline  # A concurrent token request was limited.
                response.status = status
                response.headers = {"Retry-After": "5"}
                await asyncio.sleep(0)
                return response

            monkeypatch.setattr(aiohttp.ClientSession, "_request", limited)
            for _ in range(2):
                with pytest.raises(ReadError) as failure:
                    await sync.advance(1)
                assert failure.value.failure == Failure.RATE_LIMIT
                assert t._blocked_until == deadline and len(wire.sent) == 1
                assert sync.pending and not sync.current

    asyncio.run(run())


def test_sdk_rate_limit_does_not_shorten_a_concurrent_cooldown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        async with _native_account(monkeypatch, "okx", False) as (sync, _, wire, _):
            t = sync.transport
            deadline = time.monotonic() + 180

            def limited(*args: Any) -> None:
                t._blocked_until = deadline
                raise ccxt.RateLimitExceeded("fixture")

            monkeypatch.setattr(t._client, "handle_errors", limited)
            for _ in range(2):
                with pytest.raises(ReadError) as failure:
                    await sync.advance(1)
                assert failure.value.failure == Failure.RATE_LIMIT
                assert t._blocked_until == deadline and len(wire.sent) == 1
                assert sync.pending and not sync.current

    asyncio.run(run())


def test_private_push_stops_parsing_the_obsolete_page(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.live.test_live_connections import ok
    from tests.live.test_spot_snapshot import order

    async def run() -> None:
        replies = [empty()[0], ok([order(i) for i in range(100, 0, -1)]), *empty()]
        t = CCXTSpotTransport("okx", "invented", mock_responses=replies)
        sync = AccountSync(t, ROSTER, max_age_ms=30000, clock=lambda: NOW)
        parsed = []
        parse = t._client.parse_order

        def count(*args: Any) -> Any:
            parsed.append(args[0]["ordId"])
            if len(parsed) == 1:
                asyncio.get_running_loop().call_soon(sync.stream.inject, "orders", [notice()])
            return parse(*args)

        try:
            await sync.start()
            monkeypatch.setattr(t._client, "parse_order", count)
            with pytest.raises(AccountRevisionChanged):
                await sync.advance(16)
            assert len(parsed) == 8 and sync.pending and not sync.current
            assert t._replies is not None and len(t._replies) == 4
            fresh = await sync.advance(16)
            assert fresh and not fresh["open"] and "since" not in fresh and not t._replies
        finally:
            await sync.close()
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["complete", "malformed", "stuck", "close", "coalesced"])
def test_native_push_inflight_channels_finish_or_fail_closed(
    monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    async def run() -> None:
        monkeypatch.setattr(account_stream, "_HEALTH_POLL_SECONDS", 0.005)
        async with connection(monkeypatch, "okx") as (stream, _, peer):
            for frame in confirmations("okx"):
                peer.on_message_callback(peer, frame)
            assert stream.ready and not stream.delivering
            orders, balance = pushes("okx")
            # Delay the SDK balance consumer independently of orders and trades.
            held: list[Any] = []
            release = peer.futures["account"].resolve
            monkeypatch.setattr(peer.futures["account"], "resolve", held.append)
            peer.on_message_callback(peer, balance)
            assert stream.delivering and not stream.dirty.is_set()
            peer.on_message_callback(peer, orders)
            async with asyncio.timeout(1):
                while stream.running and stream.revision < 2:
                    await asyncio.sleep(0)
            assert stream.delivering and {h.stream for h in stream.drain()} == {"orders", "trades"}
            if outcome == "close":
                await stream.close()
                assert not stream.delivering
                return
            if outcome == "stuck":
                monkeypatch.setattr(account_stream, "_SUBSCRIBE_MS", 1)
            else:
                if outcome == "coalesced":
                    peer.on_message_callback(peer, balance)
                    assert stream.delivering and [h.stream for h in stream.drain()] == ["unscoped"]
                release(None if outcome == "malformed" else held.pop())
            await asyncio.wait_for(stream.dirty.wait(), 1)
            failed = outcome in ("stuck", "malformed")
            assert not stream.delivering and stream.gap == failed
            assert [h.stream for h in stream.drain()] == ["gap" if failed else "balance"]

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["headers", "body"])
@pytest.mark.parametrize(
    ("venue", "event"),
    [(v, "update") for v in VENUES] + [("okx", "cancel"), ("okx", "gap")],
)
def test_stalled_private_read_is_closed_on_invalidation(
    monkeypatch: pytest.MonkeyPatch, venue: str, event: str, stage: str
) -> None:
    async def run() -> None:
        async with _native_account(monkeypatch, venue, False) as (sync, peer, wire, push):
            waiting, stopped = asyncio.Event(), asyncio.Event()
            sent = len(wire.sent)
            cleared = asyncio.Event()
            request = aiohttp.ClientSession._request
            sessions = []

            async def track(session: Any, *args: Any, **kwargs: Any) -> Any:
                sessions.append(session)
                response = await request(session, *args, **kwargs)
                if stage == "headers":
                    await wait()
                return response

            async def wait() -> None:
                try:
                    waiting.set()
                    await cleared.wait()
                finally:
                    stopped.set()

            async def stall(size: int) -> AsyncIterator[bytes]:
                yield b"{"
                await wait()

            monkeypatch.setattr(wire.replies[0], "iter_chunked", stall)
            monkeypatch.setattr(aiohttp.ClientSession, "_request", track)
            work = asyncio.create_task(sync.advance(1))
            try:
                async with asyncio.timeout(2):
                    await waiting.wait()
                    if event == "cancel":
                        work.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await work
                    else:
                        if event == "gap":
                            peer.handle_message(
                                aiohttp.WSMessage(aiohttp.WSMsgType.CLOSED, None, None)
                            )
                        else:
                            peer.on_message_callback(peer, push)
                        with pytest.raises(AccountRevisionChanged):
                            await work
                    assert stopped.is_set() and not sync.transport._lock.locked()
                    assert len(sessions) == 1 and sessions[0].closed
                    assert len(wire.sent) == sent + 1 and sync.pending and not sync.current
            finally:
                cleared.set()
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)

    asyncio.run(run())
