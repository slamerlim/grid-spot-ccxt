"""Retiring paper history must not release inventory, cash or identity claims."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import pytest

from grid.exchange import pagination
from grid.live import store
from grid.live.__main__ import main
from grid.live.config import money
from grid.live.owner import LiveError, Owner
from grid.live.supervisor import PaperSupervisor
from tests.live.test_supervision import VENUES, facts, launch, service, settings
from tests.native.test_runtime import NOW


async def roll(
    root: Path, cfg: dict[str, Any], venue: str = "demo", **changes: Any
) -> dict[str, Any]:
    owner = Owner(root / "state", cfg)
    try:
        request = dict(
            type="roll_paper_history",
            workspace=str(root / "work"),
            venue=venue,
            actor="test",
            reason="settled",
            confirmed=True,
        )
        result: dict[str, Any] = await owner.call(request | changes)
        return result
    finally:
        await owner.close()


async def settled(root: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    s = await service(root, cfg)
    try:
        a = await launch(s)
        a.match(next(cid for cid, o in a.orders.items() if o["price"] == "100"), NOW - 3)
        assert (await s.step())["markets"][0]["owned"] == "1"
        a.match(next(cid for cid, o in a.orders.items() if o["side"] == "sell"), NOW - 2)
        await s.step()
        status = await s.step()
        assert status["markets"][0]["realized"] == "7.584"
        return status
    finally:
        await s.close()


def test_retire_traded_round_and_restore_next_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        monkeypatch.setattr(pagination, "MAX_ORDERS", 19)
        cfg = settings(tmp_path)
        initial = await settled(tmp_path, cfg)
        assert not initial["working_orders"]
        work = tmp_path / "work"
        old = store.venue_hash(work)
        result = await roll(tmp_path, cfg)
        assert (result["orders"], result["trades"], result["allocations"]) == (19, 2, 1)
        archive = Path(result["archive"])
        assert store.venue_hash(archive) == old
        assert store.Store.verify(archive, True) == result["backup"]
        assert (
            (tmp_path / "state/transactions.bin")
            .read_bytes()
            .startswith((archive / "transactions.bin").read_bytes())
        )
        s = await service(tmp_path, cfg)
        try:
            assert not s.status["recovery_hold"] and not s.status["running"]
            assert s.status["funds"] == initial["funds"]
            account = s.accounts["demo"]
            assert not account.orders and not account.trades
            assert account.last_trade == {"COIN/USDT": NOW - 2}
            rt = s.owner._runtime
            (a,) = rt.allocations.values()
            assert not a.state["fills"] and not a.bindings
            assert rt.store.trade_digest(rt._trade_key(a.market, "1"))
            assert rt._external_owner(a, "1") and rt._order_lookups(["demo"], NOW) == (
                {"demo": {}},
                {},
            )
            await s.control("resume", "test", "new grid", confirmed=True)
            assert (await s.step())["working_orders"] == 16
            assert min(int(o["id"]) for o in account.orders.values()) == 20
            account.match(next(iter(account.orders)), NOW - 1)
            assert not (await s.step())["recovery_hold"]
            assert account.trades[0]["id"] == "3"
            assert sum(o["side"] == "sell" for o in account.orders.values()) == 1
            assert min(a.bindings) == 20
        finally:
            await s.close()
        assert s.backup_path and store.restore(s.backup_path, tmp_path / "copy")["backup_verified"]
        clone = await service(tmp_path, cfg, state="copy")
        try:
            assert not clone.status["recovery_hold"] and not clone.status["running"]
            assert clone.status["markets"][0]["realized"] == "7.584"
            assert clone.accounts["demo"].trades == account.trades
            assert clone.accounts["demo"].orders == account.orders
        finally:
            await clone.close()

    asyncio.run(run())


def test_keep_working_round_inventory_and_tp(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        assert (await settled(tmp_path, cfg))["working_orders"] == 16
        s = await service(tmp_path, cfg)
        try:
            await s.control("resume", "test", "post next sell", confirmed=True)
            a = s.accounts["demo"]
            await s.feed([dict(facts(cfg)[2], bid="80", ask="80.01", bids=[["80", "100"]])])
            a.match(next(cid for cid, o in a.orders.items() if o["id"] == "20"), NOW - 1)
            status = await s.step()
            active = {cid: o for cid, o in a.orders.items() if int(o["id"]) > 19}
            assert sum(o["side"] == "sell" for o in active.values()) == 1
        finally:
            await s.close()
        assert (await roll(tmp_path, cfg))["orders"] == 19
        again = await service(tmp_path, cfg)
        try:
            assert again.accounts["demo"].orders == active
            assert again.accounts["demo"].trades == a.trades[2:]
            assert again.status["working_orders"] == status["working_orders"]
            assert again.status["funds"] == status["funds"]
            for field in ("owned", "cost", "realized", "reserved_quote"):
                assert again.status["markets"][0][field] == status["markets"][0][field]
            b = again.accounts["demo"]
            await again.control("resume", "test", "more fills", confirmed=True)
            b.match(
                next(cid for cid, o in b.orders.items() if o["id"] == "21"),
                NOW,
            )
            assert not (await again.step())["recovery_hold"]
            assert b.trades[-1]["id"] == "4"
            assert (
                sum(o["side"] == "sell" and o["status"] == "open" for o in b.orders.values()) == 1
            )
        finally:
            await again.close()

    asyncio.run(run())


def test_seven_independent_venues_withdraw_and_reuse_slots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        monkeypatch.setattr(pagination, "MAX_ORDERS", 19)
        cfg = settings(tmp_path, VENUES)
        s = await service(tmp_path, cfg)
        try:
            for i in range(len(VENUES)):
                await s.feed(facts(cfg, i, "COIN" + str(i)))
            await s.control("resume", "test", "all grids", confirmed=True)
            assert (await s.step())["working_orders"] == 126
            await s.control("cancel_buys", "test", "withdraw", confirmed=True)
            assert not (await s.step())["working_orders"]
        finally:
            await s.close()
        for i, v in enumerate(VENUES):
            result = await roll(tmp_path, cfg, v)
            assert result["orders"] == 18 and not result["trades"]
            rows = store.read_snapshot(tmp_path / "work", "venue.bin")["venues"]
            for j, key in enumerate(VENUES):
                assert len(rows[key]["orders"]) == (0 if j <= i else 18)
        again = await service(tmp_path, cfg)
        try:
            assert not again.status["running"] and not again.status["recovery_hold"]
            assert again.owner._runtime._order_lookups(list(VENUES), NOW) == (
                {v: {} for v in VENUES},
                {},
            )
            await again.control("resume", "test", "all grids", confirmed=True)
            assert (await again.step())["working_orders"] == 126
            for a in again.accounts.values():
                assert sorted(int(o["id"]) for o in a.orders.values()) == list(range(19, 37))
        finally:
            await again.close()

    asyncio.run(run())


@pytest.mark.parametrize("fault", ["before", "after", "stage", "archive", "backup", "stale"])
def test_switch_crash_and_corruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    async def run() -> None:
        monkeypatch.setattr(pagination, "MAX_ORDERS", 19)
        cfg = settings(tmp_path)
        await settled(tmp_path, cfg)
        work = tmp_path / "work"
        live = work / "venue.bin"
        old = live.read_bytes()
        if fault in ("before", "after", "stage"):

            def fail(*args: Any, **kwargs: Any) -> None:
                raise OSError("interrupted")

            with monkeypatch.context() as patch:
                if fault == "before":
                    patch.setattr(store.Store, "append", fail)
                else:
                    patch.setattr(store, "finish_rollover", fail)
                with pytest.raises(LiveError, match="interrupted"):
                    await roll(tmp_path, cfg)
            assert live.read_bytes() == old
        else:
            await roll(tmp_path, cfg)
        (archive,) = list((work / "rollovers").iterdir())
        if fault == "stale":
            live.write_bytes(old)
        if fault in ("archive", "backup", "stage"):
            bad = (
                archive
                / {"stage": "next/venue.bin", "archive": "venue.bin", "backup": "transactions.bin"}[
                    fault
                ]
            )
            original = bad.read_bytes()
            bad.write_bytes(original[:-1])
        prior = live.read_bytes()
        previous_monitor = store.read_snapshot(work, "monitor.bin")
        s = PaperSupervisor(Owner(tmp_path / "state", cfg), work, clock=lambda: NOW)
        try:
            if fault in ("before", "after"):
                state = await s.start()
                assert not state["recovery_hold"] and not state["running"]
                assert len(s.accounts["demo"].orders) == (19 if fault == "before" else 0)
            else:
                with pytest.raises((LiveError, ValueError)):
                    await s.start()
                assert live.read_bytes() == prior and not s.accounts["demo"].calls["place"]
                monitor = store.read_snapshot(work, "monitor.bin")
                assert monitor["session"] == s.session != previous_monitor["session"]
                assert monitor["status"]["recovery_hold"] and not monitor["status"]["running"]
                assert monitor["status"]["hold_reason"]
                if fault == "archive":
                    assert monitor["status"]["hold_reason"] == "paper archive mismatch"
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "fault", ["unconfirmed", "missing_order", "changed_fee", "balance", "disconnected", "other_run"]
)
def test_refuse_unreconciled_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        monkeypatch.setattr(pagination, "MAX_ORDERS", 19)
        await settled(tmp_path, cfg)
        work = tmp_path / "work"
        image = store.read_snapshot(work, "venue.bin")
        row = image["venues"]["demo"]
        if fault == "missing_order":
            row["orders"].popitem()
        if fault == "changed_fee":
            row["trades"][0]["fees"][0]["cost"] = "0"
        if fault == "balance":
            row["total"]["USDT"] = "99"
        if fault == "disconnected":
            row["connected"] = False
        if fault == "other_run":
            image["run_id"] = "wrong"
        store.prepare_venues(work, image["run_id"], image["venues"])()
        before = store.venue_hash(work)
        with pytest.raises(LiveError):
            await roll(tmp_path, cfg, confirmed=fault != "unconfirmed")
        assert store.venue_hash(work) == before and not (work / "rollovers").exists()

    asyncio.run(run())


@pytest.mark.parametrize("interruption", ["complete", "torn", "workspace_owned"])
def test_rollover_waits_for_interrupted_venue_recovery(tmp_path: Path, interruption: str) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        assert (await settled(tmp_path, cfg))["working_orders"] == 16
        work = tmp_path / "work"
        journal = tmp_path / "state/transactions.bin"
        pending = work / "venue.bin.partial"
        lease = None
        if interruption == "workspace_owned":
            lease = store.lock_paper_workspace(work)
            reason = "paper workspace already owned"
        else:
            s = await service(tmp_path, cfg)
            account = s.accounts["demo"]
            await s.close()
            cid = next(cid for cid, order in account.orders.items() if order["status"] == "open")
            account.match(cid, NOW - 1)
            image = store.read_snapshot(work, "venue.bin")
            image["venues"]["demo"].update(
                orders=account.orders,
                trades=account.trades,
                revision=account.revision,
                total={key: money(value) for key, value in account.total.items()},
            )
            stage = tmp_path / "stage"
            store.prepare_venues(stage, image["run_id"], image["venues"])()
            data = (stage / "venue.bin").read_bytes()
            pending.write_bytes(data if interruption == "complete" else data[:19])
            reason = "recover the interrupted venue image before rollover"
        raw = {file: file.read_bytes() for file in (work / "venue.bin", pending) if file.exists()}
        prior = journal.read_bytes()
        sequence = store.Store.verify(tmp_path / "state")["sequence"]
        try:
            with pytest.raises(LiveError, match=reason):
                await roll(tmp_path, cfg)
        finally:
            if lease is not None:
                os.close(lease.fd)
        assert journal.read_bytes().startswith(prior)
        assert store.Store.verify(tmp_path / "state")["sequence"] == sequence + 1
        assert all(file.read_bytes() == data for file, data in raw.items())
        assert not (work / "rollovers").exists()
        if interruption == "complete":
            recovered = await service(tmp_path, cfg)
            try:
                assert not recovered.status["recovery_hold"] and not recovered.status["running"]
                assert recovered.status["markets"][0]["owned"] == account.trades[-1]["amount"]
                assert recovered.accounts["demo"].trades == account.trades
                assert not recovered.accounts["demo"].calls["place"] and not pending.exists()
            finally:
                await recovered.close()
            result = await roll(tmp_path, cfg)
            assert (result["orders"], result["trades"]) == (19, 2)
            archive = Path(result["archive"])
            assert store.Store.verify(archive, True) == result["backup"]
            after_roll = await service(tmp_path, cfg)
            try:
                assert not after_roll.status["recovery_hold"] and not after_roll.status["running"]
                assert after_roll.accounts["demo"].trades == account.trades[2:]
                assert not after_roll.accounts["demo"].calls["place"]
            finally:
                await after_roll.close()
        elif interruption == "torn":
            recovered = PaperSupervisor(Owner(tmp_path / "state", cfg), work, clock=lambda: NOW)
            try:
                with pytest.raises(store.StoreError, match="interrupted venue snapshot"):
                    await recovered.start()
                assert not recovered.accounts["demo"].calls["place"]
                assert pending.read_bytes() == raw[pending]
            finally:
                await recovered.close()
        else:
            assert (await roll(tmp_path, cfg))["orders"] == 19

    asyncio.run(run())


def test_cli_twice_and_exclusive_owner(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = settings(tmp_path)
    config = tmp_path / "config.json"
    config.write_text(json.dumps(cfg))

    async def cancel(cycle: int) -> None:
        s = await service(tmp_path, cfg)
        try:
            if not cycle:
                await launch(s)
            else:
                await s.control("resume", "test", "more", confirmed=True)
                assert (await s.step())["working_orders"] == 18
            with pytest.raises(LiveError, match="cannot acquire/open binary store"):
                await roll(tmp_path, cfg)
            await s.control("cancel_buys", "test", "withdraw", confirmed=True)
            assert not (await s.step())["working_orders"]
        finally:
            await s.close()

    for cycle in range(2):
        asyncio.run(cancel(cycle))
        assert (
            main(
                [
                    "--state",
                    str(tmp_path / "state"),
                    "--config",
                    str(config),
                    "roll-paper-history",
                    "--workspace",
                    str(tmp_path / "work"),
                    "--actor",
                    "test",
                    "--reason",
                    "capacity",
                    "--venue",
                    "demo",
                    "--confirm",
                ]
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["orders"] == 18
        row = store.read_snapshot(tmp_path / "work", "venue.bin")["venues"]["demo"]
        assert row["archived"]["orders"] == 18 * (cycle + 1)


@pytest.mark.parametrize("cause", ["outside", "delayed", "pending", "fixture"])
def test_no_authority_to_retire_unsettled_or_external_activity(tmp_path: Path, cause: str) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg)
        try:
            if cause == "fixture":
                await s.owner.call(dict(type="bind_fixtures", venues=["demo"]))
            elif cause == "pending":
                await s.feed(facts(cfg))
                await s.control("resume", "test", "queue only", confirmed=True)
                assert (await s.owner.call(dict(type="tick", now_ms=NOW)))[
                    "queued_placements"
                ] == 18
            else:
                account = await launch(s)
                if cause == "outside":
                    for cid in account.orders:
                        account.finish_cancel(cid)
                    assert not (await s.step())["working_orders"]
                else:
                    account.delay_cancel.update(account.orders)
                    await s.control("cancel_buys", "test", "cancel pending", confirmed=True)
                    assert (await s.step())["working_orders"] == 18
        finally:
            await s.close()
        before = store.venue_hash(tmp_path / "work")
        with pytest.raises(LiveError):
            await roll(tmp_path, cfg)
        assert (
            store.venue_hash(tmp_path / "work") == before
            and not (tmp_path / "work/rollovers").exists()
        )

    asyncio.run(run())


def test_rolled_account_rejects_fresh_or_stale_gateway(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg)
        try:
            await launch(s)
            await s.control("cancel_buys", "test", "withdraw", confirmed=True)
            assert not (await s.step())["working_orders"]
        finally:
            await s.close()
        await roll(tmp_path, cfg)
        s = await service(tmp_path, cfg)
        try:
            assert not s.status["recovery_hold"]
            s.accounts["demo"].archive_marker = None
            held = await s.gateway.synchronize()
            assert held["recovery_hold"] and not held["running"]
        finally:
            await s.close()

    asyncio.run(run())
