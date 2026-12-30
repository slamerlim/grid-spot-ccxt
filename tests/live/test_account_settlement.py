"""Full-account settlement is atomic and every immutable fill remains independently provable."""

from __future__ import annotations

import asyncio
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from grid.live import engine, store
from grid.live.config import number
from grid.live.owner import LiveError
from grid.live.paper import PaperAccount
from grid.live.runtime import Allocation, _journal_rows
from grid.live.store import Store, StoreError, encode, identity
from tests.live.test_supervision import facts, launch, service, settings
from tests.native.test_runtime import NOW


def execute(account: PaperAccount) -> None:
    first, second = list(account.orders)[:2]
    account.match(first, NOW - 3, amount="0.25")
    account.match(second, NOW - 2)
    account.match(first, NOW - 1, amount="0.75")
    account.trades.reverse()  # Prove chronology independent of page order.


def test_grouped_fills_recompute_reserve_only_for_changed_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path))
        try:
            account = await launch(s)
            first, second, third = list(account.orders)[:3]
            account.match(first, NOW - 3, amount="0.25")
            account.match(second, NOW - 2)
            account.match(third, NOW - 1, amount="0.5")
            account.finish_cancel(third)
            await s._save_accounts()
            reserved = engine.reserved
            checks: list[Fraction] = []

            def counted(
                state: dict[str, Any], context: engine.Context, currency: str, *, start: int = 0
            ) -> Fraction:
                amount = reserved(state, context, currency, start=start)
                if currency == "QUOTE":
                    checks.append(amount)
                return amount

            with monkeypatch.context() as patch:
                patch.setattr(engine, "reserved", counted)
                settled = await s.gateway.synchronize()
            assert not settled["recovery_hold"] and settled["working_orders"] == 16
            # OPEN and fully filled reports preserve the reserve. The partial
            # cancellation releases the third BUY's remaining commitment.
            assert len(checks) == 4 and checks[3] < checks[2]
            a = next(iter(s.owner._runtime.allocations.values()))
            assert (
                number(a.state["quote_cash"]) == checks[-1] == reserved(a.state, a.context, "QUOTE")
            )
        finally:
            await s.close()

    asyncio.run(run())


def test_unchanged_account_checks_finances_without_rebuilding_committed_allocations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg)
        try:
            account = await launch(s)
            execute(account)
            await s._save_accounts()
            settled = await s.gateway.synchronize()
            assert settled["markets"][0]["owned"] == "2"
            runtime = s.owner._runtime
            key, allocation = next(iter(runtime.allocations.items()))
            expected = encode(runtime._allocation(allocation))
            assert encode(runtime.committed_allocations[key]) == expected

            original = runtime._allocation
            rebuilt = []

            def rebuild(a: Allocation) -> dict[str, Any]:
                rebuilt.append(a.market["id"])
                return original(a)

            with monkeypatch.context() as patch:
                patch.setattr(runtime, "_allocation", rebuild)
                full = await s.gateway.synchronize()
                assert full["markets"] == settled["markets"]
                assert full["sequence"] == settled["sequence"] + 1
                assert full["confirmed_open_orders"] == full["working_orders"] == 16
                receipt = await s.gateway._sync_idle(service_emergency=True, receipt=True)
                assert not receipt["recovery_hold"] and "markets" not in receipt
                assert runtime.store.sequence == full["sequence"] + 1
            assert not rebuilt
            # A balance-only change must still stop the account immediately.
            account.total["USDT"] += 1
            refused = await s.gateway.synchronize()
            assert refused["recovery_hold"] and not refused["running"]
            account.total["USDT"] -= 1
            recovered = await s.gateway.synchronize()
            assert not recovered["recovery_hold"] and not recovered["running"]
            assert encode(runtime.committed_allocations[key]) == expected
        finally:
            await s.close()
        restored = await service(tmp_path, cfg)
        try:
            assert restored.status["funds"] == recovered["funds"]
            assert restored.status["markets"] == recovered["markets"]
            assert restored.status["confirmed_open_orders"] == 16
        finally:
            await restored.close()

    asyncio.run(run())


@pytest.mark.parametrize("point", ["second_fill", "before_append", "after_sync", "index"])
def test_group_crash_reopens_all_or_none_then_posts_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg)
        account = await launch(s)
        execute(account)
        await s._save_accounts()
        runtime = s.owner._runtime
        original = runtime.store.append
        index = runtime.store._index_key
        reduce = engine._reduce_owned
        applied = 0
        indexed = 0

        def interrupt(
            state: dict[str, Any], event: dict[str, Any], context: engine.Context, **proofs: Any
        ) -> engine.Transition:
            nonlocal applied
            result = reduce(state, event, context, **proofs)
            if event["type"] == "fill":
                applied += 1
                if point == "second_fill" and applied == 2:
                    raise RuntimeError("settlement interruption")
            return result

        def publish(record: dict[str, Any]) -> None:
            batch = record.get("input", {}).get("type") == "account_reports"
            if batch:
                assert len(record["fill_receipts"]) == 3
                if point == "before_append":
                    raise RuntimeError("settlement interruption")
            original(record)
            if batch and point == "after_sync":
                raise RuntimeError("settlement interruption")

        def derive(*args: Any) -> None:
            nonlocal indexed
            index(*args)
            indexed += 1
            if point == "index" and indexed == 2:
                raise RuntimeError("settlement interruption")

        try:
            with monkeypatch.context() as patch:
                patch.setattr(engine, "_reduce_owned", interrupt)
                patch.setattr(runtime.store, "append", publish)
                patch.setattr(runtime.store, "_index_key", derive)
                with pytest.raises(LiveError, match="settlement interruption"):
                    await s.gateway.synchronize()
                assert runtime.failed
                with pytest.raises(LiveError, match="requires reopen"):
                    await s.owner.call({"type": "status"})
        finally:
            await s.gateway.close()
            await account.close()
            await s.owner.close()

        journal: list[dict[str, Any]] = []
        with Store(tmp_path / "state") as saved:
            saved.replay(journal.append)
            groups = [record for record in journal if "fill_receipts" in record]
            durable = point in ("after_sync", "index")
            assert len(groups) == int(durable)
            assert applied == (2 if point == "second_fill" else 3)
            for trade in account.trades:
                key = runtime._trade_key(
                    next(iter(runtime.allocations.values())).market, trade["id"]
                )
                assert saved.trade_digest(key) == (identity(trade) if durable else None)
                entry = saved.lookup(key)
                if durable:
                    assert entry is not None and entry["input"]["trade"] == trade
                else:
                    assert entry is None
        recovered = await service(tmp_path, cfg)
        try:
            for _ in range(3):
                status = await recovered.gateway.synchronize()
                assert not status["recovery_hold"] and not status["running"]
                assert status["markets"][0]["owned"] == "2"
                assert status["working_orders"] == 16 and not status["commands"]
            state = next(iter(recovered.owner._runtime.allocations.values())).state
            assert [f["trade_id"] for f in state["fills"]] == ["1", "2", "3"]
            assert recovered.accounts["demo"].calls["place"] == 0
        finally:
            await recovered.close()

    asyncio.run(run())


def test_repeated_account_receipts_and_compact_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg)
        try:
            account = await launch(s)
            runtime = s.owner._runtime
            execute(account)
            receipt = identity(await account.snapshot())
            before = runtime.store.sequence
            result = await s.gateway.synchronize()
            assert result["sequence"] == before + 2  # one group and one account proof
            assert result["markets"][0]["owned"] == "2"
            key, allocation = next(iter(runtime.allocations.items()))
            expected = encode(runtime._allocation(allocation))
            assert encode(runtime.committed_allocations[key]) == expected

            def redundant_read(*_: Any) -> None:
                pytest.fail("known trades should not decode whole journal frames")

            with monkeypatch.context() as patch:
                patch.setattr(store, "_frame", redundant_read)
                for _ in range(3):
                    assert not (await s.gateway.synchronize())["recovery_hold"]
                    assert encode(runtime._allocation(allocation)) == expected
            await s.backup()
            assert s.backup_path
            backup = s.backup_path
        finally:
            await s.close()

        records: list[dict[str, Any]] = []
        with Store(backup) as verified:
            verified.replay(records.append)
        transactions = [r for r in records if "fill_receipts" in r]
        assert len(transactions) == 1
        transaction = transactions[0]
        assert transaction["version"] == 3 and len(transaction["fill_receipts"]) == 3
        row = transaction["allocations"][key]
        assert row["state"]["orders"].count(None) == 16
        assert row["bindings"].count(None) == 16
        assert records[before + 1]["input"]["snapshot_hashes"] == [receipt]
        with pytest.raises(ValueError, match="missing prior"):
            _journal_rows(row, None, replay=True)
        assert store.restore(backup, tmp_path / "copy")["backup_verified"]
        restored = await service(tmp_path, cfg, state="copy")
        try:
            live = restored.owner._runtime
            assert encode(live._allocation(live.allocations[key])) == expected
            a = restored.accounts["demo"]
            # Change a fee field which has no effect on the reported balances.
            a.trades[0]["fees"][0]["cost"] += "0" if "." in a.trades[0]["fees"][0]["cost"] else ".0"
            held = await restored.gateway.synchronize()
            assert held["recovery_hold"] and not held["running"]
            assert encode(live._allocation(live.allocations[key])) == expected
        finally:
            await restored.close()

    asyncio.run(run())


@pytest.mark.parametrize("damage", ["old_slot", "index", "journal"])
def test_derived_receipt_rejects_offline_or_changed_evidence(tmp_path: Path, damage: str) -> None:
    trade = {"id": "t", "amount": "0.1", "fees": [{"currency": "USDT", "cost": "0.01"}]}
    directory = tmp_path / "state"
    with Store(directory) as writer:
        writer.replay(lambda _: None)
        writer.append({"fill_receipts": {"a": {"type": "fill", "trade": trade}}})
        assert writer.trade_digest("a") == identity(trade)
        old = (directory / "lookup.bin").read_bytes()
    with Store(directory) as reopened:
        reopened.replay(lambda _: None)
        assert reopened.trade_digest("a") == identity(trade)
        target = directory / ("transactions.bin" if damage == "journal" else "lookup.bin")
        with target.open("r+b") as handle:
            if damage == "old_slot":
                handle.write(old)
            else:
                handle.seek(-33, 2)
                byte = handle.read(1)[0]
                handle.seek(-1, 1)
                handle.write(bytes([byte ^ 1]))
        with pytest.raises(StoreError, match="changed|checksum"):
            reopened.trade_digest("a")
        assert not reopened.healthy
    if damage != "journal":
        with Store(directory) as rebuilt:
            rebuilt.replay(lambda _: None)
            assert rebuilt.trade_digest("a") == identity(trade)


def test_invalid_middle_account_cannot_shift_receipts_or_mix_funds(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("alpha", "beta", "gamma"))
        s = await service(tmp_path, cfg)
        try:
            for i in range(3):
                await s.feed(facts(cfg, i, "COIN" + str(i)))
            await s.control("resume", "operator", "separate funds", confirmed=True)
            assert (await s.step())["working_orders"] == 54
            accounts = list(s.accounts.values())
            for account in accounts:
                execute(account)
            accounts[1].total["USDT"] += 1
            expected = [identity(await a.snapshot()) for a in (accounts[0], accounts[2])]
            held = await s.gateway.synchronize()
            assert held["recovery_hold"] and held["reconciled_venues"] == ["alpha", "gamma"]
            assert [row["owned"] for row in held["markets"]] == ["2", "0", "2"]
            accounts[1].total["USDT"] -= 1
            complete = await s.gateway.synchronize()
            assert not complete["recovery_hold"] and not complete["running"]
            assert [row["owned"] for row in complete["markets"]] == ["2", "2", "2"]
            assert len(set(complete["funds"].values())) == 1
        finally:
            await s.close()
        records: list[dict[str, Any]] = []
        with Store(tmp_path / "state") as saved:
            saved.replay(records.append)
        partial = [
            r["input"] for r in records if r.get("input", {}).get("type") == "partial_account_sync"
        ]
        assert len(partial) == 1 and partial[0]["receipts"] == expected

    asyncio.run(run())


def test_incoming_wire_receipts_preserve_exact_item_bytes() -> None:
    values = [{"x": "1.000", "snapshots": [1, 2]}, {"x": "1.0"}, [1, 2], {"x": "1"}]
    request = {"a": {"snapshots": [1]}, "snapshots": values, "snapshot_hashes": ["forged"]}
    digests: list[str] = []
    assert store.decode(encode(request), hash_items=("snapshots", digests)) == request
    assert digests == [identity(item) for item in values]
    with pytest.raises(StoreError, match="incomplete"):
        store.decode(encode(request)[:-1], hash_items=("snapshots", []))
