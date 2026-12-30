"""Finite paper-account history is shared only within an individual venue."""

import asyncio
from pathlib import Path

import pytest

from grid.exchange import pagination
from grid.live import engine, store
from grid.live.paper import PaperAccount
from grid.live.store import Store, restore
from tests.live.test_supervision import facts, service, settings
from tests.native.test_runtime import NOW


@pytest.mark.parametrize(("limit", "admitted"), [(18, 0), (19, 1), (37, 1), (38, 2)])
def test_shared_account_admits_whole_grids_and_holds_each_sell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: int, admitted: int
) -> None:
    async def run() -> None:
        monkeypatch.setattr(pagination, "MAX_ORDERS", limit)
        cfg = settings(tmp_path)
        events = facts(cfg, 0, "AAA") + facts(cfg, 0, "BBB")
        s = await service(tmp_path, cfg)
        try:
            await s.feed(events)
            await s.control("resume", "test", "admit grids", confirmed=True)
            state = await s.step()
            assert not state["recovery_hold"] and not state["commands"]
            assert state["working_orders"] == 18 * admitted
            assert s.accounts["demo"].calls["place"] == 18 * admitted
            for row in state["markets"][admitted:]:
                assert row["waiting"] == engine.ORDER_HISTORY_FULL
                assert row["reserved_quote"] == "0"
            assert s.alerts.get("order_history_full", 0) == 2 - admitted
        finally:
            await s.close()
        assert s.backup_path and restore(s.backup_path, tmp_path / "copy")["backup_verified"]
        s = await service(tmp_path, cfg, state="copy")
        try:
            await s.control("resume", "test", "recover claims", confirmed=True)
            account = s.accounts["demo"]
            for cid, o in list(account.orders.items()):
                if o["price"] == "100":
                    account.match(cid, NOW - 1)
            settled = await s.step()
            assert not settled["recovery_hold"] and not settled["commands"]
            assert len(account.orders) == 19 * admitted
            assert (
                sum(o["side"] == "sell" and o["status"] == "open" for o in account.orders.values())
                == admitted
            )
            assert (await s.step())["working_orders"] == 18 * admitted
            await s.control("emergency_halt", "test", "withdraw safely", confirmed=True)
            assert (await s.step())["working_orders"] == 0
        finally:
            await s.close()
        assert Store.verify(tmp_path / "copy")["sequence"] > 0

    asyncio.run(run())


def test_unsubmitted_rows_release_slots_but_attempted_withdrawals_do_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        monkeypatch.setattr(pagination, "MAX_ORDERS", 21)
        cfg = settings(tmp_path, ("okx", "xt"))
        s = await service(tmp_path, cfg)
        try:
            await s.feed(facts(cfg, 0, "AAA"))
            await s.control("resume", "test", "local grid", confirmed=True)
            assert (await s.owner.call(dict(type="tick", now_ms=NOW)))["queued_placements"] == 18
            await s.control("cancel_buys", "test", "withdraw local", confirmed=True)
            assert not s.accounts["okx"].orders
        finally:
            await s.close()
        s = await service(tmp_path, cfg)
        try:
            await s.control("resume", "test", "retry grid", confirmed=True)
            assert (await s.step())["confirmed_open_orders"] == 18
            await s.control("cancel_buys", "test", "withdraw submitted", confirmed=True)
            assert (await s.step())["working_orders"] == 0
            assert len(s.accounts["okx"].orders) == 18
        finally:
            await s.close()
        s = await service(tmp_path, cfg)
        try:
            await s.feed(facts(cfg, 1, "BBB"))
            await s.control("resume", "test", "venue independence", confirmed=True)
            state = await s.step()
            assert not state["recovery_hold"] and not state["commands"]
            assert state["markets"][0]["waiting"] == engine.ORDER_HISTORY_FULL
            assert state["markets"][0]["reserved_quote"] == "0"
            assert not s.accounts["okx"].calls["place"]
            assert s.accounts["xt"].calls["place"] == 18
            await s.control("emergency_halt", "test", "withdraw peer", confirmed=True)
            assert not (await s.step())["working_orders"]
            assert s.accounts["xt"].calls["cancel"] == 18
        finally:
            await s.close()

    asyncio.run(run())


def test_replacement_cannot_consume_another_grids_last_sell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        monkeypatch.setattr(pagination, "MAX_ORDERS", 38)
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg)
        try:
            await s.feed(facts(cfg, 0, "AAA") + facts(cfg, 0, "BBB"))
            await s.control("resume", "test", "two grids", confirmed=True)
            assert (await s.step())["confirmed_open_orders"] == 36
            a = s.accounts["demo"]
            for asset in ["AAA", "BBB"]:
                await s.feed(
                    [dict(facts(cfg, 0, asset)[2], bid="94", ask="94.01", bids=[["94", "100"]])]
                )
            first, second = [k for k, o in a.orders.items() if o["symbol"] == "AAA/USDT"][:2]
            peer = next(k for k, o in a.orders.items() if o["symbol"] == "BBB/USDT")
            a.match(first, NOW - 3)
            assert (await s.step())["working_orders"] == 36
            (original,) = [o for o in a.orders.values() if o["side"] == "sell"]
            a.match(second, NOW - 2)
            held = await s.step()
            assert not held["recovery_hold"] and not held["commands"]
            assert held["markets"][0]["waiting"] == engine.ORDER_HISTORY_FULL
            assert not a.calls["cancel"] and original["status"] == "open"
            a.match(peer, NOW - 1)
            assert not (await s.step())["recovery_hold"]
            assert {
                o["symbol"]
                for o in a.orders.values()
                if o["side"] == "sell" and o["status"] == "open"
            } == {"AAA/USDT", "BBB/USDT"}
            assert len(a.orders) == a.calls["place"] == 38
            await s.control("emergency_halt", "test", "cancel both", confirmed=True)
            assert not (await s.step())["working_orders"]
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("external_cancel", [False, True])
def test_spent_slot_cannot_be_reclaimed_after_sell_fill_or_external_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, external_cancel: bool
) -> None:
    async def run() -> None:
        monkeypatch.setattr(pagination, "MAX_ORDERS", 38)
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg)
        try:
            await s.feed(facts(cfg, 0, "AAA") + facts(cfg, 0, "BBB"))
            await s.control("resume", "test", "two grids", confirmed=True)
            assert (await s.step())["confirmed_open_orders"] == 36
            a = s.accounts["demo"]
            for asset in ["AAA", "BBB"]:
                await s.feed(
                    [dict(facts(cfg, 0, asset)[2], bid="80", ask="80.01", bids=[["80", "100"]])]
                )
            first, late = [k for k, o in a.orders.items() if o["symbol"] == "AAA/USDT"][:2]
            peer = next(k for k, o in a.orders.items() if o["symbol"] == "BBB/USDT")
            a.match(first, NOW - 4)
            await s.step()
            (sell,) = [cid for cid, o in a.orders.items() if o["side"] == "sell"]
            if external_cancel:
                a.finish_cancel(sell)
            else:
                a.match(sell, NOW - 3)
            a.match(late, NOW - 2)
            st = await s.step()
            assert not st["recovery_hold"]
            assert st["cycles"]["*"]["signals"] == 0
            assert len(a.orders) == 37
        finally:
            await s.close()
        s = await service(tmp_path, cfg)
        try:
            await s.control("resume", "test", "peer owns remaining slot", confirmed=True)
            a = s.accounts["demo"]
            a.match(peer, NOW - 1)
            st = await s.step()
            assert not st["recovery_hold"] and not st["commands"]
            assert len(a.orders) == 38
            assert [
                o["symbol"]
                for o in a.orders.values()
                if o["side"] == "sell" and o["status"] == "open"
            ] == ["BBB/USDT"]
            await s.control("emergency_halt", "test", "cancel", confirmed=True)
            assert not (await s.step())["working_orders"]
        finally:
            await s.close()

    asyncio.run(run())


def test_large_paper_rows_retain_exact_encoding_limits_and_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        account = PaperAccount(cfg, "demo")
        account.clock = lambda: NOW
        try:
            for i in range(12):
                cid = f"test{i}"
                await account.place(
                    dict(
                        client_id=cid,
                        order_type="limit",
                        symbol="AAA/USDT",
                        side="buy",
                        amount="1",
                        price="100",
                    )
                )
                account.match(cid, NOW - 30 + i)
            row = dict(
                account=account.account,
                books={},
                connected=True,
                orders=account.orders,
                trades=account.trades,
                revision=account.revision,
                total={"USDT": "0"},
            )
            rows = {"demo": row}
            snap = await account.snapshot()
            request = dict(type="account_sync", snapshots=[snap])
            digest = store.identity(snap)
            canonical = store.encode(request)
            image = store.encode(dict(run_id="test", digest=store.identity(rows), venues=rows))
            monkeypatch.setattr(store, "RECORD_LIMIT", 1500)
            monkeypatch.setattr(store, "_ACCOUNT_LIMIT", 3000)
            monkeypatch.setattr(store, "_PAPER_HISTORY_LIMIT", 12000)
            monkeypatch.setattr(store, "_PAPER_TOTAL_LIMIT", 20000)
            assert 3000 < len(canonical) < 12000 and 3000 < len(image) < 12000
            with pytest.raises(store.StoreError):
                store.encode(request)
            assert await account.snapshot() == snap and account.delivery_hash == digest
            wire = store.detach_account_sync(dict(request, delivery_hashes={"demo": digest}))
            assert isinstance(wire, bytes) and wire == canonical
            hashes: list[str] = []
            assert store.decode_account_sync(wire, hash_items=("snapshots", hashes)) == request
            assert hashes == [digest]
            work = tmp_path / "accounts"
            store.prepare_venues(work, "test", rows)()
            assert (work / "venue.bin").read_bytes() == image
            assert store.read_snapshot(work, "venue.bin")["venues"] == rows
            for bad in (
                dict(snap, ccxt_fixture=True),
                dict(snap, extra=True),
                dict(snap, trades=["bad"]),
                dict(snap, balances={"USDT": ["x" * 1000] * 2}),
            ):
                with pytest.raises(store.StoreError):
                    store.encode_account_sync(dict(request, snapshots=[bad]))
            with pytest.raises(store.StoreError):
                store.prepare_venues(work, "test", {"demo": dict(row, trades=[{}, {}])})
            monkeypatch.setattr(store, "_PAPER_HISTORY_LIMIT", 3500)
            with pytest.raises(store.StoreError):
                store.prepare_venues(work, "test", rows)
            with pytest.raises(store.StoreError):
                store.decode_account_sync(wire, hash_items=("snapshots", []))
            assert (work / "venue.bin").read_bytes() == image
        finally:
            await account.close()

    asyncio.run(run())
