"""Batched paper snapshots and exact reservations against independent baselines."""

from __future__ import annotations

import asyncio
import multiprocessing
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from grid.live import owner, store
from grid.live.config import money, number
from grid.live.engine import reserved
from grid.live.store import StoreError, encode, identity, read_snapshot
from tests.live.test_engine import Run
from tests.live.test_supervision import facts, service, settings
from tests.native.test_runtime import NOW


def test_parallel_venue_snapshot_is_canonical_and_preserves_last_good_file(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("zulu", "alpha"))
        writer = owner.Owner(tmp_path / "state", cfg)
        work = tmp_path / "work"
        path = work / "venue.bin"
        # Reverse lexical order, unequal jobs, numeric-looking strings and nested fields.
        venues: dict[str, Any] = {
            "zulu": dict(
                trades=[dict(id=str(i), fees=[dict(cost="0.00001")]) for i in range(1023)],
                orders={},
                revision=1023,
            ),
            "alpha": dict(
                trades=[], orders={"id": dict(amount="0.10", price="100", label="€")}, revision=1
            ),
        }
        expected = encode(dict(run_id="123", digest=identity(venues), venues=venues))
        try:
            await writer.save_paper_accounts(work, "123", venues)
            assert path.read_bytes() == expected
            # Use the real bounded spawn and ordered starmap path without ranking a universe.
            calculations = writer._runtime._market_calculations
            calculations._pool = multiprocessing.get_context("spawn").Pool(2)
            await writer.save_paper_accounts(work, "123", venues)
            assert path.read_bytes() == expected
            assert read_snapshot(work, "venue.bin")["venues"] == venues
            invalid: dict[Any, Any] = {1: venues["alpha"], "zulu": venues["zulu"]}
            with pytest.raises(StoreError, match="object keys"):
                await writer.save_paper_accounts(work, "123", invalid)
            assert calculations.warm and path.read_bytes() == expected
            # A venue starts at depth two in the published envelope. A standalone
            # encoder starting it at zero would silently accept this invalid payload.
            nested: Any = "x"
            for _ in range(30):
                nested = [nested]
            venues["alpha"]["extra"] = nested
            with pytest.raises(StoreError, match="depth"):
                await writer.save_paper_accounts(work, "123", venues)
            assert not calculations.warm
            assert path.read_bytes() == expected and not (work / "venue.bin.partial").exists()
            with pytest.raises(StoreError, match="depth"):
                await writer.save_paper_accounts(work, "123", venues)
            assert path.read_bytes() == expected
        finally:
            await writer.close()

    asyncio.run(run())


def test_venue_image_can_exceed_one_record_only_across_venues(tmp_path: Path) -> None:
    blob = "x" * (store.RECORD_LIMIT // 2 + 1)
    venues = {v: dict(orders={}, trades=[dict(id=v, label=blob)]) for v in ("zulu", "alpha")}
    with pytest.raises(StoreError, match="binary record bound"):
        encode(venues)
    work = tmp_path / "work"
    store.prepare_venues(work, "run", venues)()
    path = work / "venue.bin"
    assert path.stat().st_size > store.RECORD_LIMIT
    assert read_snapshot(work, "venue.bin") == dict(
        run_id="run", digest=store.venue_digest(venues), venues=venues
    )
    with pytest.raises(StoreError, match="binary record bound"):
        store.decode(path.read_bytes())
    with pytest.raises(StoreError, match="bound"):
        store.prepare_venues(work, "run", {"alpha": dict(orders={}, trades=[blob, blob])})
    path.rename(work / "monitor.bin")
    with pytest.raises(StoreError, match="binary snapshot length"):
        read_snapshot(work, "monitor.bin")


def test_large_account_sync_delivers_detached_snapshots_and_exact_hashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        venues = ("zulu", "alpha")
        blob = "x" * (store.RECORD_LIMIT // 2 + 1)
        snapshots = [dict(venue=v, closed=[dict(id=v, label=blob)]) for v in venues]
        request = dict(
            type="account_sync",
            observed_ms=NOW,
            now_ms=NOW,
            expected_sequence=1,
            snapshots=snapshots,
            recovering=[],
        )
        with pytest.raises(StoreError, match="binary record bound"):
            encode(request)
        with pytest.raises(StoreError, match="bound"):
            store.encode_account_sync(dict(request, snapshots=[dict(closed=[blob, blob])]))

        def capture(decoded: dict[str, Any], hashes: list[str] | None) -> dict[str, Any]:
            assert decoded == request and decoded["snapshots"] is not snapshots
            assert hashes == [identity(s) for s in snapshots]
            return {"reconciled_venues": list(venues)}

        writer = owner.Owner(tmp_path / "state", settings(tmp_path, venues))
        try:
            monkeypatch.setattr(writer._runtime, "_sync_accounts", capture)
            assert await writer.call(request) == {"reconciled_venues": list(venues)}
            with pytest.raises(owner.LiveError, match="binary record bound"):
                await writer.call(dict(request, type="control"))
        finally:
            await writer.close()

    asyncio.run(run())


def test_failed_save_does_not_advance_saved_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path))
        path = s.workspace / "venue.bin"
        try:
            previous = path.read_bytes()
            s.accounts["demo"].disconnect()

            def fail(*args: Any, **kwargs: Any) -> None:
                raise OSError("injected publication failure")

            with monkeypatch.context() as patch:
                patch.setattr(owner, "prepare_venues", fail)
                with pytest.raises(OSError, match="injected"):
                    await s._save_accounts()
            assert path.read_bytes() == previous
            await s._save_accounts()
            saved = read_snapshot(s.workspace, "venue.bin")
            assert saved["digest"] == identity(saved["venues"])
            assert not saved["venues"]["demo"]["connected"]
            assert saved["venues"]["demo"]["revision"] == s.accounts["demo"].revision
        finally:
            await s.close()

    asyncio.run(run())


def test_incremental_account_locks_cover_identical_grids_and_partial_fills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        s = await service(tmp_path, cfg)
        try:
            await s.feed(facts(cfg, asset="AAA") + facts(cfg, asset="BBB"))
            await s.control("resume", "test", "grid", confirmed=True)
            status = await s.step()
            assert status["working_orders"] == 36
            a = s.accounts["demo"]
            first = next(
                cid
                for cid, r in a.orders.items()
                if r["symbol"] == "AAA/USDT" and r["price"] == "100"
            )
            a.match(first, NOW - 1, amount="0.5", price="99")
            status = await s.gateway.synchronize()
            assert not status["recovery_hold"]
            assert {m["market"]: m["owned"] for m in status["markets"]} == {
                "demo:AAA/USDT": "0.5",
                "demo:BBB/USDT": "0",
            }

            assert not (await s.gateway.synchronize())["recovery_hold"]
            snap = await a.snapshot()
            assert "since" in snap and not snap["open"] and not snap["trades"]
            lock = sum(
                (
                    (number(row["amount"]) - number(row["filled"])) * number(row["price"])
                    for row in a.orders.values()
                ),
                Fraction(0),
            )
            quote = snap["balances"]["USDT"]
            assert number(quote["used"]) == lock
            # Keep the total consistent while dropping the rest of the partial BUY.
            quote.update(used=money(lock - 50), free=money(number(quote["free"]) + 50))

            async def wrong_lock() -> dict[str, Any]:
                a.delivery_hash = identity(snap)
                return snap

            with monkeypatch.context() as patch:
                patch.setattr(a, "snapshot", wrong_lock)
                held = await s.gateway.synchronize()
                assert held["recovery_hold"] and "balance mismatch" in held["hold_reason"]
            assert a._cursor is None
            status = await s.gateway.synchronize()
            assert not status["recovery_hold"]
            assert sum(number(m["owned"]) for m in status["markets"]) == Fraction("0.5")
        finally:
            await s.close()

    asyncio.run(run())


def test_partial_fee_and_price_improvement_do_not_lower_remaining_principal() -> None:
    run = Run()
    initial = reserved(run.state, run.context, "QUOTE")
    paid = Fraction(0)
    for i in range(2):
        run.fill(
            1, f"partial-{i}", "0.2", price="90", fees=[dict(currency="QUOTE", amount="0.036")]
        )
        paid += Fraction("0.036")
        # Reserve remaining principal at the LIMIT, even after a better execution.
        assert reserved(run.state, run.context, "QUOTE") == initial - 20 * (i + 1) - paid
    run.fill(1, "last", "0.6", price="90", fees=[dict(currency="QUOTE", amount="0.108")])
    assert reserved(
        run.state, run.context, "QUOTE"
    ) == initial - 100 - run.context.buy_fee.estimate(Fraction(100), Fraction(1))
    assert reserved(run.state, run.context, "BASE") == 1


def test_aggregate_size_exception_cannot_be_used_for_unrelated_payloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A small record cap makes the adversarial wire cases inexpensive.
    large = "x" * 1024
    extra = dict(type="account_sync", snapshots=[], other=[large, large])
    malformed = dict(type="account_sync", snapshots={"a": large, "b": large})
    bad_venue = dict(run_id="run", venues={"alpha": dict(trades=[large, large])})
    cases: list[dict[str, Any]] = [extra, malformed, bad_venue]
    for data in cases:
        wire = encode(data)
        with monkeypatch.context() as patch:
            patch.setattr(store, "RECORD_LIMIT", 1500)
            if data is bad_venue:
                (tmp_path / "venue.bin").write_bytes(wire)
                with pytest.raises(StoreError, match="account record bound"):
                    read_snapshot(tmp_path, "venue.bin")
            else:
                with pytest.raises(StoreError):
                    store.encode_account_sync(data)
                with pytest.raises(StoreError):
                    store.decode_account_sync(wire, hash_items=("snapshots", []))


@pytest.mark.parametrize("corrupt", ["metadata", "binary"])
def test_peer_read_cannot_rewrite_a_finished_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, corrupt: str
) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path, ("alpha", "beta")))
        a, b = s.accounts.values()
        first, second = a.snapshot, b.snapshot
        done = asyncio.Event()
        response: dict[str, Any] = {}

        async def fast() -> dict[str, Any]:
            response.update(await first())
            done.set()
            return response

        async def slow() -> dict[str, Any]:
            await done.wait()
            response["extra"] = "different" if corrupt == "metadata" else object()
            return await second()

        try:
            with monkeypatch.context() as patch:
                patch.setattr(a, "snapshot", fast)
                patch.setattr(b, "snapshot", slow)
                held = await s.gateway.synchronize()
            assert held["recovery_hold"] and held["reconciled_venues"] == [b.venue]
            assert a._cursor is None
            assert not (await s.gateway.synchronize())["recovery_hold"]
        finally:
            await s.close()

    asyncio.run(run())


def test_invalid_immediate_execution_cannot_hide_an_admitted_order(tmp_path: Path) -> None:
    async def run() -> None:
        s = await service(tmp_path, settings(tmp_path))
        try:
            a = s.accounts["demo"]
            await s.feed(facts(s.cfg))
            await s.control("resume", "test", "grid", confirmed=True)
            await s.owner.call(dict(type="tick", now_ms=NOW))
            cmd = (await s.owner.call(dict(type="ready_commands")))[0]
            cid = cmd["client_id"]
            a.immediate[cid] = dict(timestamp=NOW, amount="0")
            await s.gateway.dispatch_batch([cmd["id"]])
            row = read_snapshot(s.workspace, "venue.bin")["venues"]["demo"]
            assert row["orders"][cid]["status"] == "open" and not row["trades"]
            assert a.calls["place"] == 1
            assert all(
                c["id"] != cmd["id"] for c in await s.owner.call(dict(type="ready_commands"))
            )
        finally:
            await s.close()

    asyncio.run(run())


def test_bound_snapshot_bytes_are_validated_independently_on_detach() -> None:
    a: dict[str, Any] = {"venue": "alpha", "trades": [{"id": "filled", "amount": "1"}]}
    b = {"venue": "bravo", "open": [], "revision": 2}
    seals = {"alpha": identity(a), "bravo": identity(b)}
    req = dict(type="account_sync", snapshots=[a, b], recovering=[], now_ms=NOW)
    sealed = dict(req, delivery_hashes=seals)
    assert store.encode_account_sync(sealed) == store.encode_account_sync(req)
    assert sealed["delivery_hashes"] is seals
    for fault in ("2", object(), 2**120):
        a["trades"][0]["amount"] = fault
        wire = store.encode_account_sync(sealed)
        assert wire == store.encode_account_sync(dict(req, snapshots=[b]))
        digests: list[str] = []
        assert store.decode_account_sync(wire, hash_items=("snapshots", digests))["snapshots"] == [
            b
        ]
        assert digests == [identity(b)]


def test_detached_mixed_accounts_keep_exact_grid_receipts_after_caller_mutation() -> None:
    a = dict(venue="xt", ccxt_fixture=True, trades=[dict(cost="1.000", info={"n": -1})])
    # Ordinary paper data can include GRID-specific signed values and tuples.
    b = dict(venue="paper", history=(store.decode(encode(-1)), "123.0001"))
    sealed: dict[str, Any] = dict(
        type="account_sync",
        snapshots=[a, b],
        delivery_hashes={"xt": store.private_seal(a), "paper": identity(b)},
        recovering=["xt"],
    )
    expected = dict(type="account_sync", snapshots=[a, b], recovering=["xt"])
    receipts: list[str] = []
    original = store.decode_account_sync(
        store.encode_account_sync(expected), hash_items=("snapshots", receipts)
    )
    frozen = store.detach_account_sync(sealed)
    assert isinstance(frozen, store.DetachedAccounts)
    sealed["recovering"].clear()
    a.clear()
    b.clear()
    assert frozen.unpack() == (original, receipts)
    assert [identity(row) for row in frozen.unpack()[0]["snapshots"]] == receipts


def test_changed_private_delivery_is_isolated_before_and_after_detach() -> None:
    bad: dict[str, Any] = dict(venue="gate", ccxt_fixture=True, info="old")
    good = dict(venue="htx", ccxt_fixture=True, trades=[{"id": "123"}])
    sealed = dict(
        type="account_sync",
        snapshots=[bad, good],
        delivery_hashes={"gate": store.private_seal(bad), "htx": store.private_seal(good)},
    )
    for fault in ("new", None, object(), 2**120, memoryview(b"012345")[::2], bad):
        bad["info"] = fault
        frozen = store.detach_account_sync(sealed)
        assert isinstance(frozen, store.DetachedAccounts)
        assert frozen.unpack() == (dict(type="account_sync", snapshots=[good]), [identity(good)])


def test_sdk_delivery_cannot_bypass_grid_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    deep: Any = 1
    for _ in range(30):
        deep = [deep]
    for value in (deep, float("inf"), b"invalid", {1: "bad key"}):
        bad = dict(venue="xt", ccxt_fixture=True, info=value)
        frozen = store.detach_account_sync(
            dict(
                type="account_sync",
                snapshots=[bad],
                delivery_hashes={"xt": store.private_seal(bad)},
            )
        )
        assert isinstance(frozen, store.DetachedAccounts)
        assert frozen.unpack() == (dict(type="account_sync", snapshots=[]), [])
    # The limit applies to GRID data too, even for cheap one-byte SDK numbers.
    monkeypatch.setattr(store, "RECORD_LIMIT", 512)
    bad = dict(venue="xt", ccxt_fixture=True, trades=[1] * 100)
    frozen = store.detach_account_sync(
        dict(type="account_sync", snapshots=[bad], delivery_hashes={"xt": store.private_seal(bad)})
    )
    assert isinstance(frozen, store.DetachedAccounts)
    assert frozen.unpack()[1] == []
    compact = dict(venue="xt", ccxt_fixture=True, trades=["1" * 200] * 4)
    assert store.private_seal(compact) == identity(compact)
    monkeypatch.setattr(store, "_ACCOUNT_LIMIT", 128)
    with pytest.raises(StoreError, match="binary record bound"):
        store.detach_account_sync(
            dict(
                type="account_sync",
                snapshots=[bad],
                delivery_hashes={"xt": store.private_seal(bad)},
            )
        )
