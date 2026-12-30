"""Spawned history preparation integrates with the sole binary owner."""

from __future__ import annotations

import asyncio
import hashlib
import struct
from pathlib import Path
from typing import Any

import pytest

from grid.live import __main__ as console
from grid.live import owner as owner_module
from grid.live.history import prepare_histories
from grid.live.owner import LiveError, Owner
from grid.live.store import encode
from tests.native.test_runtime import NOW, config, market


def inputs(root: Path, configuration: dict[str, Any], count: int = 2) -> list[dict[str, Any]]:
    jobs = []
    for index in range(count):
        path = root / f"prices-{index}.bin"
        data = b"".join(
            struct.pack("<qffff", (hour + 1) * 3_600_000 - 60000, price, price, price, price)
            for hour, price in enumerate((100, 102 + index, 100))
        )
        path.write_bytes(data)
        jobs.append(
            {
                "market": market(configuration, asset=f"A{index}")["id"],
                "source_market": market(configuration, asset=f"A{index}")["id"],
                "path": str(path),
                "sha256": hashlib.sha256(data).hexdigest(),
                "begin_ms": 0,
                "end_ms": NOW,
                "observed_ms": NOW,
            }
        )
    return jobs


async def roster(owner: Owner, count: int = 2) -> None:
    for index in range(count):
        await owner.call(
            {"type": "market", "market": market(owner.configuration, asset=f"A{index}")}
        )


def test_spawned_history_matches_serial_owner_and_binary_reopen(tmp_path: Path) -> None:
    configuration = config(tmp_path)
    jobs = inputs(tmp_path, configuration)

    async def run(workers: int) -> tuple[dict[str, Any], list[Any]]:
        directory = tmp_path / f"owner-{workers}"
        owner = Owner(directory, configuration)
        try:
            await roster(owner)
            receipts = await owner.import_histories(jobs, workers=workers)
            assert receipts == [{"accepted": True, "last_bar": NOW}] * 2
            result = await owner.call({"type": "rank", "now_ms": NOW + 1})
            features = [a.review_feature for a in owner._runtime.allocations.values()]
        finally:
            await owner.close()
        reopened = Owner(directory, configuration)
        try:
            recovered = await reopened.call({"type": "rank", "now_ms": NOW + 2})
            assert recovered["markets"] == result["markets"]
            assert recovered["funds"] == result["funds"]
            assert recovered["recovery_hold"] is True
            assert [a.review_feature for a in reopened._runtime.allocations.values()] == features
        finally:
            await reopened.close()
        return result, features

    serial, serial_features = asyncio.run(run(1))
    parallel, parallel_features = asyncio.run(run(2))
    assert serial["markets"] == parallel["markets"]
    assert serial["funds"] == parallel["funds"]
    assert serial_features == parallel_features


def test_one_bad_source_admits_no_history_and_keeps_owner_usable(tmp_path: Path) -> None:
    async def run() -> None:
        owner = Owner(tmp_path / "owner", config(tmp_path))
        try:
            await roster(owner)
            jobs = inputs(tmp_path, owner.configuration)
            jobs[1]["sha256"] = "0" * 64
            before = await owner.call({"type": "status"})
            with pytest.raises(ValueError, match="SHA256"):
                await owner.import_histories(jobs, workers=2)
            assert await owner.call({"type": "status"}) == before
            assert all(a.last_bar == 0 for a in owner._runtime.allocations.values())
        finally:
            await owner.close()

    asyncio.run(run())


def test_stale_worker_result_commits_no_batch_and_does_not_halt_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        owner = Owner(tmp_path / "owner", config(tmp_path))
        entered, release = asyncio.Event(), asyncio.Event()
        original = prepare_histories

        async def delayed(*args: Any, **kwargs: Any) -> Any:
            entered.set()
            await release.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(owner_module, "prepare_histories", delayed)
        try:
            await roster(owner)
            jobs = inputs(tmp_path, owner.configuration)
            importing = asyncio.create_task(owner.import_histories(jobs, workers=1))
            await entered.wait()
            # Live observations remain serviceable while CPU preparation runs.
            await owner.call(
                {
                    "type": "bars",
                    "market": jobs[0]["market"],
                    "observed_ms": NOW,
                    "bars": [[3_600_000, struct.unpack("<I", struct.pack("<f", 100))[0]]],
                }
            )
            before = await owner.call({"type": "status"})
            release.set()
            with pytest.raises(LiveError, match="advanced during preparation"):
                await importing
            assert await owner.call({"type": "status"}) == before
            assert owner._runtime.allocations[jobs[1]["market"]].last_bar == 0
        finally:
            release.set()
            await owner.close()

    asyncio.run(run())


def test_canceled_importer_and_close_retain_admitted_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        configuration = config(tmp_path)
        directory = tmp_path / "owner"
        owner = Owner(directory, configuration)
        entered, release = asyncio.Event(), asyncio.Event()
        original = prepare_histories

        async def delayed(*args: Any, **kwargs: Any) -> Any:
            entered.set()
            await release.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(owner_module, "prepare_histories", delayed)
        await roster(owner)
        jobs = inputs(tmp_path, configuration)
        importing = asyncio.create_task(owner.import_histories(jobs, workers=2))
        await entered.wait()
        importing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await importing
        assert owner._pending == 1
        with pytest.raises(LiveError, match="already active"):
            await owner.import_histories(jobs)
        closing = asyncio.create_task(owner.close())
        await asyncio.sleep(0)
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        release.set()
        await owner.close()
        assert owner._pending == 0
        reopened = Owner(directory, configuration)
        try:
            assert all(a.last_bar == NOW for a in reopened._runtime.allocations.values())
            assert (await reopened.call({"type": "status"}))["recovery_hold"] is True
        finally:
            await reopened.close()

    asyncio.run(run())


def test_storage_failure_replays_only_the_durable_history_prefix(tmp_path: Path) -> None:
    async def run() -> None:
        configuration = config(tmp_path)
        directory = tmp_path / "owner"
        owner = Owner(directory, configuration)
        jobs = inputs(tmp_path, configuration)
        try:
            await roster(owner)
            append = owner._runtime.store.append
            batches = 0

            def fail_second(record: dict[str, Any]) -> Any:
                nonlocal batches
                if record.get("input", {}).get("type") == "bars":
                    batches += 1
                    if batches == 2:
                        raise OSError("injected history commit failure")
                return append(record)

            owner._runtime.store.append = fail_second  # type: ignore[method-assign]
            with pytest.raises(LiveError, match="injected history commit failure"):
                await owner.import_histories(jobs, workers=2)
            assert owner._runtime.failed
        finally:
            await owner.close()
        reopened = Owner(directory, configuration)
        try:
            assert reopened._runtime.allocations[jobs[0]["market"]].last_bar == NOW
            assert reopened._runtime.allocations[jobs[1]["market"]].last_bar == 0
            assert (await reopened.call({"type": "status"}))["recovery_hold"] is True
        finally:
            await reopened.close()

    asyncio.run(run())


def test_binary_history_batch_cli_uses_existing_owner(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import json

    configuration = config(tmp_path)
    path = tmp_path / "configuration.json"
    path.write_text(json.dumps(configuration))

    async def initialize() -> None:
        owner = Owner(tmp_path / "owner", configuration)
        try:
            await roster(owner)
        finally:
            await owner.close()

    asyncio.run(initialize())
    jobs = tmp_path / "jobs.bin"
    jobs.write_bytes(encode(inputs(tmp_path, configuration)))
    assert (
        console.main(
            [
                "--state",
                str(tmp_path / "owner"),
                "--config",
                str(path),
                "import-history-batch",
                str(jobs),
                "--workers",
                "2",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == [{"accepted": True, "last_bar": NOW}] * 2


@pytest.mark.parametrize("local", [False, True])
def test_supervised_p12_requires_full_window_and_rebuilds_older_pages(
    tmp_path: Path, local: bool
) -> None:
    from grid.live.history import HOUR
    from grid.live.selection import P12_HOURS
    from tests.live.test_supervision import settings

    cfg = settings(tmp_path)
    end = 500_000 * HOUR
    start = end - P12_HOURS * HOUR
    first = dict(market(cfg, asset="A"), product_verified=True, observed_ms=end)
    second = dict(market(cfg, asset="B"), product_verified=True, observed_ms=end)
    prices = [200, 91, *(100 + i % 3 for i in range(P12_HOURS - 2))]
    rows = [[start + i * HOUR, *([str(p)] * 4)] for i, p in enumerate(prices)]
    path = tmp_path / "demo_USDT_A.bin"
    data = b"".join(
        struct.pack("<qffff", start + (i + 1) * HOUR - 60000, *([price] * 4))
        for i, price in enumerate(prices)
    )
    path.write_bytes(data)
    job = dict(
        market=first["id"],
        path=str(path),
        sha256=hashlib.sha256(data).hexdigest(),
        begin_ms=start + HOUR,
        end_ms=end,
        observed_ms=end,
    )

    async def run() -> None:
        state = tmp_path / "state"
        owner = Owner(state, cfg)
        try:
            for m in (first, second):
                await owner.call(dict(type="market", market=m))
            page = dict(type="ohlcv", market=first["id"], observed_ms=end)
            reply = await owner.call(dict(page, rows=rows[-100:]))
            assert reply["last_bar"] == end and reply["history_since_ms"] == start
            await owner.call(dict(page, market=second["id"], rows=rows))
            status = await owner.call(dict(type="rank", now_ms=end))
            a, b = status["markets"]
            assert not a["selected"] and a["waiting"] == "history"
            assert a["history_hours"] == 100 and a["history_required"] == 720
            assert a["history_since_ms"] == start and b["selected"]
            await owner.close()
            owner = Owner(state, cfg)
            assert (await owner.call(dict(type="status")))["markets"] == status["markets"]
            if local:
                await owner.import_histories([job])
            else:
                partial = await owner.call(dict(page, rows=rows[:40] + rows[41:]))
                assert partial["history_since_ms"] == start + 40 * HOUR
                assert (await owner.call(dict(type="rank", now_ms=end)))["selected_count"] == 1
                filled = await owner.call(dict(page, rows=rows[39:42]))
                assert filled["history_since_ms"] == end
            complete = await owner.call(dict(type="rank", now_ms=end))
            assert complete["selected_count"] == 2 and complete["history_waiting"] == 0
            a, b = complete["markets"]
            assert a["history_hours"] == b["history_hours"] == 720
            assert a["history_since_ms"] == b["history_since_ms"] == end
            expected = owner._runtime.allocations[second["id"]].review_feature
            assert owner._runtime.allocations[first["id"]].review_feature == expected
            # Conflicting historical overlap cannot replace a prior observation.
            changed = struct.pack("<qffff", start + HOUR - 60000, *([300] * 4)) + data[24:]
            path.write_bytes(changed)
            with pytest.raises(LiveError, match="changed closed observation"):
                await owner.import_histories(
                    [dict(job, sha256=hashlib.sha256(changed).hexdigest())]
                )
            assert (await owner.call(dict(type="status")))["markets"] == complete["markets"]
            path.unlink()
            await owner.close()
            owner = Owner(state, cfg)
            reopened = await owner.call(dict(type="rank", now_ms=end))
            assert reopened["markets"] == complete["markets"]
            assert owner._runtime.allocations[first["id"]].review_feature == expected
        finally:
            await owner.close()

    asyncio.run(run())
