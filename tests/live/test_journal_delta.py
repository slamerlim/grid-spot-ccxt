"""Raw allocation deltas must reconstruct exact, independent financial images."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from grid.live.owner import LiveError, Owner
from grid.live.runtime import _journal_rows
from grid.live.store import Store, decode, encode
from tests.live.test_supervision import facts, service, settings


def image() -> dict[str, Any]:
    return dict(
        market=dict(id="demo:COIN/USDT"),
        book=dict(bid="100", ask="100.01"),
        bindings=[[1, dict(external_id="A")], [2, dict(external_id="B")]],
        state=dict(
            orders=[dict(id=1, filled="1"), dict(id=2, filled="0")],
            fills=[dict(id="trade1", amount="1")],
        ),
        selected=True,
        mr_rank=2,
        history_conflict_ms=123,
    )


@pytest.mark.parametrize("bulk", [False, True], ids=["v3", "v4"])
def test_binary_deltas_replay_changes_additions_and_removed_flags(bulk: bool) -> None:
    prior = image()
    current = image()
    current.pop("mr_rank")
    current.pop("history_conflict_ms")
    current["selected"] = False
    current["bindings"].pop()
    current["state"]["orders"][1]["filled"] = "0.25"
    current["state"]["fills"].append(dict(id="trade2", amount="0.25"))
    expected = encode(current)
    delta = decode(encode(_journal_rows(current, prior, bulk=bulk)))
    assert delta["bindings"] == [None]
    assert delta["state"]["orders"] == [None, current["state"]["orders"][1]]
    assert delta["state"]["fills"] == [None, current["state"]["fills"][1]]
    assert ("market" in delta, "book" in delta) == (not bulk, not bulk)
    assert encode(_journal_rows(delta, prior, replay=True, bulk=bulk)) == expected
    assert encode(current) == expected and prior == image()
    with pytest.raises(ValueError, match="missing prior"):
        _journal_rows(delta, None, replay=True, bulk=bulk)
    # A prior image alone is insufficient if a referenced row is missing.
    prior["state"]["fills"].clear()
    with pytest.raises(ValueError, match="missing prior allocation row"):
        _journal_rows(delta, prior, replay=True, bulk=bulk)


def test_bulk_reuses_only_mandatory_fields() -> None:
    prior = image()
    current = image()
    current.pop("history_conflict_ms")
    current.pop("mr_rank")
    current["selected"] = False
    delta = _journal_rows(current, prior, bulk=True)
    assert delta == {"selected": False}
    assert encode(_journal_rows(delta, prior, replay=True, bulk=True)) == encode(current)
    current["book"] = None
    current["market"]["id"] = "demo:NEW/USDT"
    returned = _journal_rows(current, prior, bulk=True)
    assert returned["book"] is None and returned["market"] == current["market"]
    assert encode(_journal_rows(returned, prior, replay=True, bulk=True)) == encode(current)
    with pytest.raises(ValueError, match="missing prior bulk allocation"):
        _journal_rows(current, None, bulk=True)


def test_single_market_attempt_and_deferral_reuse_the_verified_order_image(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path)
        worker = await service(tmp_path, cfg)
        try:
            await worker.feed(facts(cfg))
            await worker.control("resume", "test", "paper", confirmed=True)
            status = await worker.owner.call({"type": "tick", "now_ms": worker.clock()})
            first, *_, last = status["commands"].values()
            key = first["market"]
            ids = [first["id"], last["id"]]
            runtime = worker.owner._runtime
            original = runtime.committed_allocations[key]
            assert original["bindings"][0][1]["attempted"] is False
            assert await worker.owner.call({"type": "attempt_batch", "ids": ids})
            attempted = runtime.committed_allocations[key]
            assert attempted["state"]["orders"] is original["state"]["orders"]
            assert attempted["bindings"][0][1]["attempted"] is True
            assert original["bindings"][0][1]["attempted"] is False

            await worker.owner.call({"type": "unsent_batch", "ids": ids, "refresh_only": True})
            assert runtime.committed_allocations[key] == original
            assert attempted["bindings"][0][1]["attempted"] is True
            assert not worker.accounts["demo"].calls["place"]
            assert (await worker.gateway.synchronize())["commands"] == status["commands"]
            expected = encode(runtime._allocation(runtime.allocations[key]))
            assert expected == encode(runtime.committed_allocations[key])
            await worker.backup()
            assert worker.backup_path is not None
        finally:
            await worker.close()

        records: list[dict[str, Any]] = []
        with Store(tmp_path / "state") as journal:
            journal.replay(records.append)
        for kind in ("attempt_batch", "unsent_batch"):
            record = next(row for row in records if row["input"]["type"] == kind)
            assert record["version"] == 4
            delta = record["allocations"][key]
            assert set(delta) >= {"bindings"} and not {"state", "market", "book"}.intersection(
                delta
            )
            assert [row[0] for row in delta["bindings"] if row is not None] == [
                first["order_id"],
                last["order_id"],
            ]
        from grid.live.store import restore

        assert restore(worker.backup_path, tmp_path / "restored")["backup_verified"]
        owner = Owner(tmp_path / "restored", cfg)
        try:
            resumed = await owner.call({"type": "status"})
            assert resumed["commands"] == status["commands"]
            assert encode(owner._runtime.committed_allocations[key]) == expected
        finally:
            await owner.close()

    asyncio.run(run())


def test_owner_replays_mixed_binary_journal_and_refuses_orphan_batch(tmp_path: Path) -> None:
    async def run() -> None:
        cfg = settings(tmp_path, ("demo", "alpha"))
        worker = await service(tmp_path, cfg)
        try:
            await worker.feed(facts(cfg) + facts(cfg, 1, "OTHER"))
            await worker.control("resume", "operator", "paper drill", confirmed=True)
            assert (await worker.step())["working_orders"] == 36
            runtime = worker.owner._runtime
            expected = encode({k: runtime._allocation(a) for k, a in runtime.allocations.items()})
            assert encode(runtime.committed_allocations) == expected
        finally:
            await worker.close()

        records: list[dict[str, Any]] = []
        with Store(tmp_path / "state") as store:
            store.replay(records.append)
        assert any(r["version"] == 3 and r["allocations"] for r in records)
        attempt = next(r for r in records if r["input"]["type"] == "attempt_batch")
        assert attempt["version"] == 4 and len(attempt["allocations"]) == 2
        for row in attempt["allocations"].values():
            assert not {"book", "market", "state"}.intersection(row)
            assert len(row["bindings"]) == 18

        # Before the first tick there are no commands or repeated order rows.
        # Re-encode those baselines in the two pre-delta layouts under the
        # same configuration identity, then replay the original batches.
        legacy = tmp_path / "legacy"
        with Store(legacy) as store:
            store.replay(lambda _: None)
            for record in records:
                kind = record["input"]["type"]
                if kind == "market":
                    record = dict(record, version=1, runtime=dict(record["runtime"], commands={}))
                    assert not record["command_changes"]
                    del record["command_changes"]
                elif kind == "book":
                    record = dict(record, version=2)
                store.append(record)
        for directory in (tmp_path / "state", legacy):
            reopened = Owner(directory, cfg)
            try:
                runtime = reopened._runtime
                assert encode(runtime.committed_allocations) == expected
                actual = {k: runtime._allocation(a) for k, a in runtime.allocations.items()}
                assert encode(actual) == expected
                assert (await reopened.call({"type": "status"}))["recovery_hold"]
            finally:
                await reopened.close()

        # This journal has a valid raw hash chain but lacks its allocation baselines.
        orphan = tmp_path / "orphan"
        with Store(orphan) as store:
            store.replay(lambda _: None)
            store.append(records[0])
            store.append(attempt)
        with pytest.raises(LiveError, match="missing prior bulk allocation"):
            Owner(orphan, cfg)

    asyncio.run(run())
