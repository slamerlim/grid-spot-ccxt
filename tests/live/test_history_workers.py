"""Whole-source history validation and bounded reader-process lifecycle."""

from __future__ import annotations

import asyncio
import hashlib
import math
import multiprocessing
import os
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any

import pytest

from grid.live import history
from grid.live.store import decode, encode

HOUR = 3_600_000


def source(
    tmp_path: Path, name: str, records: list[tuple[int, float]] | None = None
) -> dict[str, Any]:
    path = tmp_path / f"v00_USDT_{name}.bin"
    rows = records or [(0, 100.0), (60000, 102.0), (HOUR, 103.0), (4 * HOUR - 60000, 98.0)]
    path.write_bytes(b"".join(struct.pack("<qffff", at, p, p, p, p) for at, p in rows))
    return {
        "type": "import_history",
        "market": f"v00:{name}/USDT",
        "path": str(path),
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "begin_ms": 0,
        "end_ms": 4 * HOUR,
        "observed_ms": 4 * HOUR,
    }


def _hang(connection: Connection, deadline: float) -> None:
    del connection, deadline
    time.sleep(60)


def _exit(connection: Connection, deadline: float) -> None:
    del connection, deadline
    os._exit(7)


def _oversized(connection: Connection, deadline: float) -> None:
    del deadline
    connection.send_bytes(bytes(65537))
    connection.close()


def _partial_frame(connection: Connection, deadline: float) -> None:
    del deadline
    connection.recv_bytes(8192)
    os.write(connection.fileno(), struct.pack("!i", 128))
    time.sleep(60)


def _wrong_binding(connection: Connection, deadline: float) -> None:
    del deadline
    job = decode(connection.recv_bytes(8192))
    result = history.prepare_history(job["request"])
    result["market"] = "unowned:WRONG/USDT"
    connection.send_bytes(encode({"ok": True, "result": result}))
    connection.close()


def children() -> set[int | None]:
    return {process.pid for process in multiprocessing.active_children()}


def test_full_source_preparation_preserves_gaps_and_last_minute(tmp_path: Path) -> None:
    request = source(tmp_path, "A")
    result = history.prepare_history(request)
    prices = [(at, struct.unpack("<f", struct.pack("<I", bits))[0]) for at, bits in result["bars"]]
    assert prices == [(HOUR, 102.0), (2 * HOUR, 103.0), (4 * HOUR, 98.0)]
    assert result["observed_ms"] == request["observed_ms"]
    assert result["source"]["bytes"] == 96
    assert result["source"]["rejected"] == 0
    assert len(result["source"]["identity"]) == 5
    history.verify_source(result)
    assert decode(encode(result)) == result


@pytest.mark.parametrize("price", [0.0, float("nan"), float("inf"), -1.0])
def test_invalid_record_outside_requested_window_is_rejected(tmp_path: Path, price: float) -> None:
    request = source(tmp_path, "A", [(0, 100.0), (5 * HOUR, price)])
    request["end_ms"] = HOUR
    with pytest.raises(history.HistoryError, match="rejected records"):
        history.prepare_history(request)


@pytest.mark.parametrize("column", [0, 1, 2, 3, None])
@pytest.mark.parametrize(
    "price_bits",
    [
        0,
        0x80000000,
        1,
        0x007FFFFF,
        0x00800000,
        0x42C80000,
        0x7F7FFFFF,
        0x7F800000,
        0xFF800000,
        0x7FC00001,
        0x7F800001,
        0xBF800000,
    ],
)
def test_ohlc_binary_edge_values_preserve_validation_and_close_bits(
    tmp_path: Path, column: int | None, price_bits: int
) -> None:
    request = source(tmp_path, "A")
    bits = [0x42C80000] * 4
    if column is None:
        bits = [price_bits] * 4
    else:
        bits[column] = price_bits
    raw = struct.pack("<qIIII", HOUR - 60000, *bits)
    _, opening, high, low, close = struct.unpack("<qffff", raw)
    # Original full-source predicate, including positivity of every OHLC field.
    valid = (
        all(math.isfinite(v) and v > 0 for v in (opening, high, low, close))
        and low <= min(opening, close) <= max(opening, close) <= high
    )
    Path(request["path"]).write_bytes(raw)
    request["sha256"] = hashlib.sha256(raw).hexdigest()
    if valid:
        assert history.prepare_history(request)["bars"] == [[HOUR, bits[3]]]
    else:
        with pytest.raises(history.HistoryError, match="rejected records"):
            history.prepare_history(request)


def test_hour_close_crosses_read_chunk_and_retains_last_valid_observation(tmp_path: Path) -> None:
    # Chunk size is 4096 minute records, which is inside rather than at an hour.
    records = [(minute * 60000, 100.0 + minute % 13) for minute in range(4201)]
    request = source(tmp_path, "A", records)
    request["begin_ms"] = 68 * HOUR
    request["end_ms"] = request["observed_ms"] = 72 * HOUR
    result = history.prepare_history(request)
    expected = {}
    for at, price in records:
        end = (at // HOUR + 1) * HOUR
        if request["begin_ms"] <= end <= min(request["end_ms"], records[-1][0] + 60000):
            expected[end] = struct.unpack("<I", struct.pack("<f", price))[0]
    assert result["bars"] == [[at, bits] for at, bits in sorted(expected.items())]


@pytest.mark.parametrize("defect", ["layout", "order", "minute", "range", "hash"])
def test_source_corruption_is_rejected(tmp_path: Path, defect: str) -> None:
    request = source(tmp_path, "A")
    path = Path(request["path"])
    if defect == "layout":
        path.write_bytes(path.read_bytes() + b"x")
    elif defect == "order":
        path.write_bytes(struct.pack("<qffff", 0, 100, 100, 100, 100) * 2)
    elif defect == "minute":
        path.write_bytes(struct.pack("<qffff", 1, 100, 100, 100, 100))
    elif defect == "range":
        path.write_bytes(struct.pack("<qffff", 0, 100, 99, 100, 100))
    else:
        request["sha256"] = "0" * 64
    with pytest.raises(history.HistoryError):
        history.prepare_history(request)


@pytest.mark.parametrize("workers", [1, 2, 4])
def test_serial_and_spawn_return_identical_ordered_binary_results(
    tmp_path: Path, workers: int
) -> None:
    requests = [source(tmp_path, name) for name in ("D", "A", "C", "B", "E")]
    expected = [history.prepare_history(request) for request in requests]
    before = children()
    result = asyncio.run(history.prepare_histories(requests, workers=workers))
    assert encode(result) == encode(expected)
    assert children() == before


@pytest.mark.parametrize("worker", [_exit, _oversized, _wrong_binding])
def test_failed_child_reaps_all_workers_without_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worker: Any
) -> None:
    requests = [source(tmp_path, name) for name in ("A", "B", "C")]
    monkeypatch.setattr(history, "_worker", worker)
    before = children()
    with pytest.raises(history.HistoryError):
        asyncio.run(history.prepare_histories(requests, timeout=5))
    assert children() == before


def test_child_deadline_reaps_hung_workers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    requests = [source(tmp_path, name) for name in ("A", "B")]
    monkeypatch.setattr(history, "_worker", _hang)
    before = children()
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        asyncio.run(history.prepare_histories(requests, timeout=0.1))
    assert time.monotonic() - started < 5
    assert children() == before


@pytest.mark.parametrize("default_threads", [1, 4])
def test_partial_frame_cannot_block_event_loop_or_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, default_threads: int
) -> None:
    requests = [source(tmp_path, name) for name in ("A", "B")]
    monkeypatch.setattr(history, "_worker", _partial_frame)
    before = children()

    async def run() -> None:
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(default_threads))
        task = asyncio.create_task(history.prepare_histories(requests, timeout=0.3))
        heartbeats = 0
        while not task.done():
            await asyncio.sleep(0.01)
            heartbeats += 1
        with pytest.raises(TimeoutError):
            await task
        assert heartbeats >= 5
        assert children() == before

    asyncio.run(run())


def test_canceled_coordinator_reaps_children(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests = [source(tmp_path, name) for name in ("A", "B")]
    monkeypatch.setattr(history, "_worker", _hang)
    stopping = threading.Event()
    original_stop = history._stop_workers

    def slow_stop(workers: Any) -> None:
        stopping.set()
        time.sleep(0.05)
        original_stop(workers)

    monkeypatch.setattr(history, "_stop_workers", slow_stop)
    before = children()

    async def run() -> None:
        task = asyncio.create_task(history.prepare_histories(requests))
        for _ in range(200):
            if children() != before:
                break
            await asyncio.sleep(0.005)
        assert children() != before
        task.cancel()
        while not stopping.is_set():
            await asyncio.sleep(0.001)
        task.cancel()
        await asyncio.sleep(0.005)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert children() == before

    asyncio.run(run())


def test_event_loop_shutdown_joins_worker_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests = [source(tmp_path, name) for name in ("A", "B")]
    monkeypatch.setattr(history, "_worker", _hang)
    before = children()

    async def run() -> None:
        task = asyncio.create_task(history.prepare_histories(requests))
        for _ in range(200):
            if children() != before:
                break
            await asyncio.sleep(0.005)
        assert children() != before and not task.done()
        # asyncio.run cancels every remaining Task on return. Cleanup must remain
        # joined even during that shutdown, without a canceled-Task busy loop.

    asyncio.run(run())
    assert children() == before


@pytest.mark.parametrize("cancel", [False, True])
def test_serial_cancellation_and_deadline_join_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    request = source(tmp_path, "A")
    entered, left = threading.Event(), threading.Event()

    def wait(request: dict[str, Any], deadline: float, stopped: Any, identity: Any) -> Any:
        entered.set()
        try:
            while True:
                history._check(deadline, stopped)
                time.sleep(0.001)
        finally:
            left.set()

    monkeypatch.setattr(history, "_prepare", wait)

    async def run() -> None:
        task = asyncio.create_task(history.prepare_histories([request], timeout=0.1))
        while not entered.is_set():
            await asyncio.sleep(0.001)
        if cancel:
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
            await task
        assert left.is_set()
        assert not any(t.name.startswith("grid-history-reader") for t in threading.enumerate())

    asyncio.run(run())


def test_changed_source_receipt_and_preflight_identity_are_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = source(tmp_path, "A")
    prepared = history.prepare_history(request)
    path = Path(request["path"])
    original = history._source_size
    mutated = False

    def change_after_stat(s: os.stat_result) -> int:
        nonlocal mutated
        result = original(s)
        if not mutated:
            mutated = True
            path.write_bytes(struct.pack("<qffff", 0, 99, 99, 99, 99))
        return result

    monkeypatch.setattr(history, "_source_size", change_after_stat)
    with pytest.raises(history.HistoryError, match="identity"):
        asyncio.run(history.prepare_histories([request]))
    with pytest.raises(history.HistoryError, match="identity"):
        history.verify_source(prepared)


def test_aggregate_source_limit_before_any_scan(tmp_path: Path) -> None:
    requests = [source(tmp_path, name) for name in ("A", "B")]
    for request in requests:
        with Path(request["path"]).open("r+b") as stream:
            stream.truncate((history.MAX_ROWS // 2 + 1) * 24)
    with pytest.raises(history.HistoryError, match="aggregate"):
        asyncio.run(history.prepare_histories(requests))


@pytest.mark.parametrize(
    "field,value",
    [
        ("begin_ms", True),
        ("end_ms", 32 * 86400000),
        ("market", "a" * 257),
        ("path", "relative.bin"),
        ("sha256", "0" * 63),
        ("extra", 1),
    ],
)
def test_request_bounds(tmp_path: Path, field: str, value: Any) -> None:
    request = source(tmp_path, "A")
    request[field] = value
    with pytest.raises(history.HistoryError):
        history.prepare_history(request)


@pytest.mark.parametrize(
    "workers,timeout", [(0, 1), (5, 1), (True, 1), (2, 0), (2, float("nan")), (2, 601)]
)
def test_coordinator_bounds(tmp_path: Path, workers: int, timeout: float) -> None:
    with pytest.raises(history.HistoryError):
        asyncio.run(history.prepare_histories([source(tmp_path, "A")], workers, timeout))


def test_job_count_and_distinct_market_bounds(tmp_path: Path) -> None:
    request = source(tmp_path, "A")
    for requests in ([], [request, request], [request] * 65):
        with pytest.raises(history.HistoryError):
            asyncio.run(history.prepare_histories(requests))
