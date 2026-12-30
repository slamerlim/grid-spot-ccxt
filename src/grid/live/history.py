"""Bounded, read-only binary history preparation outside the financial owner."""

from __future__ import annotations

import asyncio
import hashlib
import math
import multiprocessing
import os
import re
import stat
import struct
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from multiprocessing.connection import Connection
from multiprocessing.process import BaseProcess
from pathlib import Path
from typing import Any

from grid.live.store import decode, encode

HOUR = 3_600_000
DAY = 86_400_000
MAX_TIMESTAMP_MS = 253402300740000
MAX_ROWS = 20_000_000
MAX_JOBS = 64
_INPUT_LIMIT = 8192
_RESULT_LIMIT = 65536
_FIELDS = {"market", "path", "sha256", "begin_ms", "end_ms", "observed_ms"}


class HistoryError(ValueError):
    """Invalid, changed or unavailable history; no financial state was changed."""


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise HistoryError(reason)


def _integer(value: Any) -> int:
    _require(
        type(value) is int and 0 <= value <= MAX_TIMESTAMP_MS,
        "bounded nonnegative integer required",
    )
    return int(value)


def _digest(value: Any) -> bool:
    return (
        isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)
    )


def dataset_path(market: str, root: Path) -> Path:
    """One unambiguous spot market per canonical archive name."""
    _require(isinstance(market, str) and len(market.encode()) <= 256, "invalid minute market")
    venue, _, symbol = market.partition(":")
    base, _, quote = symbol.partition("/")
    _require(
        venue.isascii()
        and venue.isalnum()
        and bool(base)
        and quote == "USDT"
        and base.isprintable()
        and not any(c in base for c in ":\\ ")
        and root.is_absolute()
        and ".." not in root.parts,
        "invalid minute market or dataset root",
    )
    return root / f"{venue}_USDT_{base}.bin"


def _binding(market: str, path: Path, source_market: Any) -> None:
    expected = dataset_path(market, path.parent)
    # An explicit mapping is for custom filenames only. Never let it relabel
    # a standard venue_QUOTE_BASE archive, including an unsupported quote.
    _require(
        (path == expected and source_market in (None, market))
        or (
            source_market == market
            and not re.fullmatch(r"[A-Za-z0-9]+_[A-Z0-9]+_.+\.bin", path.name)
        ),
        "source path does not match the market or lacks explicit source_market",
    )


def _request(request: dict[str, Any], *, measured: bool = False) -> dict[str, Any]:
    _require(
        type(request) is dict
        and _FIELDS <= request.keys() <= _FIELDS | {"type", "source_market"}
        and request.get("type", "import_history") == "import_history",
        "explicit bounded history request required",
    )
    market, path, sha = request["market"], request["path"], request["sha256"]
    _require(
        isinstance(market, str)
        and 0 < len(market.encode()) <= 256
        and not any(c in market for c in "\r\n\t\x00"),
        "invalid runtime identity",
    )
    _require(
        isinstance(path, str)
        and 0 < len(path.encode()) <= 4096
        and "\x00" not in path
        and Path(path).is_absolute()
        and (_digest(sha) or (measured and sha is None)),
        "explicit immutable binary source required",
    )
    begin, end, observed = (
        _integer(request[name]) for name in ("begin_ms", "end_ms", "observed_ms")
    )
    _require(begin < end <= observed and end - begin <= 31 * DAY, "history window bound")
    _binding(market, Path(path), request.get("source_market"))
    return {
        **{key: request[key] for key in sorted(_FIELDS)},
        "path": str(Path(path)),
        "source_market": market,
    }


def _identity(s: os.stat_result) -> list[int]:
    return [s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns]


def _source_size(s: os.stat_result) -> int:
    _require(
        stat.S_ISREG(s.st_mode) and s.st_size % 24 == 0 and 0 < s.st_size // 24 <= MAX_ROWS,
        "history source record bound/layout",
    )
    return s.st_size


def verify_source(prepared: dict[str, Any]) -> None:
    """Recheck the full-file verification receipt against the current source."""
    source = prepared["source"]
    path = Path(source["path"])
    _binding(prepared["market"], path, source["market"])
    _require(path.resolve() == path, "indirect history source path")
    current = path.stat(follow_symlinks=False)
    _require(
        _source_size(current) == source["bytes"] and _identity(current) == source["identity"],
        "binary history source identity mismatch",
    )


def _check(deadline: float, stopped: threading.Event | None = None) -> None:
    if time.monotonic() >= deadline or (stopped is not None and stopped.is_set()):
        raise TimeoutError("history preparation deadline or cancellation")


def _prepare(
    request: dict[str, Any],
    deadline: float,
    stopped: threading.Event | None = None,
    expected_identity: list[int] | None = None,
) -> dict[str, Any]:
    # Only the private minute-source scheduler can submit a measured digest.
    # Both public import entry points strictly validate pinned requests first.
    minutes = request.get("type") == "mr_source"
    path = Path(request["path"])
    _require(path.resolve() == path, "indirect history source path")
    bars: list[list[int]] = []
    begin, end = request["begin_ms"], request["end_ms"]
    # Only hourly close instants in [begin, end] can contribute observations.
    # Validate/hash all source rows, but skip unused hour rounding outside the
    # equivalent half-open interval of source timestamps.
    source_begin = ((begin + HOUR - 1) // HOUR - 1) * HOUR
    source_end = end // HOUR * HOUR
    pending_hour, pending_close = -1, 0.0
    previous = -1
    digest = hashlib.sha256()
    _check(deadline, stopped)
    # Nonblocking open rejects a FIFO/device without waiting for an external writer.
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK
    descriptor = os.open(path, flags | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as source:
        before = os.fstat(source.fileno())
        _source_size(before)
        _require(
            expected_identity is None or _identity(before) == expected_identity,
            "binary history source identity mismatch",
        )
        scanned_bytes = 0
        for chunk in iter(lambda: source.read(24 * 4096), b""):
            _check(deadline, stopped)
            scanned_bytes += len(chunk)
            _require(scanned_bytes <= before.st_size, "binary history source grew during scan")
            _require(len(chunk) % 24 == 0, "history source record bound/layout")
            digest.update(chunk)
            for at, opening, high, low, close in struct.iter_unpack("<qffff", chunk):
                # struct guarantees an int64 timestamp. Keep its domain checks
                # inline instead of rechecking/converting its Python type.
                if not 0 <= at <= MAX_TIMESTAMP_MS:
                    raise HistoryError("bounded nonnegative integer required")
                # A positive low and finite high bound every OHLC value. NaNs
                # fail the ordered comparisons; infinities cannot fit the range.
                if not (
                    at > previous
                    and at % 60000 == 0
                    and 0 < low <= opening <= high
                    and low <= close <= high
                    and math.isfinite(high)
                ):
                    raise HistoryError("binary history rejected records")
                previous = at
                if not minutes and source_begin <= at < source_end:
                    available = (at // HOUR + 1) * HOUR
                    if available != pending_hour and pending_hour >= 0:
                        bars.append(
                            [pending_hour, struct.unpack("<I", struct.pack("<f", pending_close))[0]]
                        )
                    pending_hour, pending_close = available, close
        after, current = os.fstat(source.fileno()), path.stat(follow_symlinks=False)
    _check(deadline, stopped)
    _require(
        _identity(before) == _identity(after) == _identity(current)
        and (digest.hexdigest() == request["sha256"] or (minutes and request["sha256"] is None)),
        "binary history SHA256 or source identity mismatch",
    )
    # A later source record proves a sparse hour has passed. At EOF the
    # archive itself must reach the last minute, regardless of wall time.
    if pending_hour >= 0 and previous + 60000 >= pending_hour:
        bars.append([pending_hour, struct.unpack("<I", struct.pack("<f", pending_close))[0]])
    return {
        "type": "bars",
        "market": request["market"],
        "bars": bars,
        "observed_ms": request["observed_ms"],
        "source": {
            "market": request["market"],
            "path": str(path),
            "sha256": digest.hexdigest(),
            "bytes": before.st_size,
            "rejected": 0,
            "begin_ms": request["begin_ms"],
            "end_ms": request["end_ms"],
            "identity": _identity(before),
        },
    }


def prepare_history(request: dict[str, Any]) -> dict[str, Any]:
    """Validate the entire source and return its requested hourly observations.

    No last-bar filtering occurs here. Only the owner can admit these observations
    against its current history, and this receipt never grants financial authority.
    """
    return _prepare(_request(request), math.inf)


def _read_job(
    request: dict[str, Any], deadline: float, stopped: threading.Event | None, identity: list[int]
) -> dict[str, Any]:
    try:
        return _prepare(request, deadline, stopped, identity)
    except (HistoryError, OSError) as error:
        # Each MR market warms independently. The ordinary import remains atomic.
        if request.get("type") != "mr_source" or isinstance(error, TimeoutError):
            raise
        return {"market": request["market"], "unavailable": str(error)[:512]}


def _worker(connection: Connection, deadline: float) -> None:
    try:
        while True:
            try:
                message = connection.recv_bytes(_INPUT_LIMIT)
            except EOFError:
                return
            try:
                job = decode(message)
                result = _read_job(job["request"], deadline, None, job["identity"])
                payload = encode({"ok": True, "result": result})
                _require(len(payload) <= _RESULT_LIMIT, "history result byte bound")
            except Exception as error:
                payload = encode({"ok": False, "error": str(error)[:512]})
                connection.send_bytes(payload)
                return
            connection.send_bytes(payload)
    finally:
        connection.close()


def _stop_workers(workers: list[tuple[BaseProcess, Connection]]) -> None:
    for process, _ in workers:
        if process.is_alive():
            process.terminate()
    unreaped = False
    for process, _ in workers:
        process.join(timeout=1)
        if process.is_alive():
            process.kill()
            process.join(timeout=1)
        if process.is_alive():
            unreaped = True
        else:
            process.close()
    _require(not unreaped, "history worker could not be reaped")


def _exchange(connection: Connection, request: bytes) -> bytes:
    connection.send_bytes(request)
    return connection.recv_bytes(_RESULT_LIMIT)


async def _reap_workers(
    workers: list[tuple[BaseProcess, Connection]],
    jobs: list[Future[bytes]],
    executor: ThreadPoolExecutor,
) -> None:
    def finish() -> None:
        # Termination closes child endpoints, releasing blocked/partial frame I/O.
        # Keep parent descriptors open until the retained I/O threads finish.
        try:
            _stop_workers(workers)
            for job in jobs:
                with suppress(Exception):
                    job.result()
        finally:
            for _, connection in workers:
                connection.close()

    # A reserved executor slot is independent of blocked pipe I/O and the event
    # loop's default pool. A Future is not canceled by cancel-all-task shutdown.
    cleanup = asyncio.wrap_future(executor.submit(finish))
    canceled = False
    try:
        while True:
            try:
                await asyncio.shield(cleanup)
                break
            except asyncio.CancelledError:
                if cleanup.cancelled():
                    raise HistoryError("history cleanup was canceled") from None
                canceled = True
    finally:
        executor.shutdown(wait=True)
    if canceled:
        raise asyncio.CancelledError


def _accept(request: dict[str, Any], result: Any) -> dict[str, Any]:
    _require(type(result) is dict, "invalid history worker result")
    minutes = request.get("type") == "mr_source"
    if minutes and result.get("market") == request["market"] and "unavailable" in result:
        return dict(result)
    source = result.get("source", {})
    _require(
        result.get("type") == "bars"
        and result.get("market") == request["market"]
        and result.get("observed_ms") == request["observed_ms"]
        and isinstance(source, dict)
        and source.get("market") == request["market"]
        and all(source.get(k) == request[k] for k in ("path", "begin_ms", "end_ms"))
        and _digest(source.get("sha256"))
        and (source["sha256"] == request["sha256"] or (minutes and request["sha256"] is None))
        and source.get("rejected") == 0,
        "history worker request binding mismatch",
    )
    bars = result.get("bars")
    _require(isinstance(bars, list) and len(bars) <= 745, "history result bar bound")
    previous = -1
    for row in bars:
        _require(isinstance(row, list) and len(row) == 2, "invalid history worker bar")
        at, bits = _integer(row[0]), row[1]
        _require(
            request["begin_ms"] <= at <= request["end_ms"]
            and at > previous
            and at % HOUR == 0
            and type(bits) is int
            and 0 < bits < 0x7F800000,
            "invalid history worker bar",
        )
        previous = at
    if not minutes:  # MR verifies the same identity again as each minute page is read.
        verify_source(result)
    return dict(result)


async def _serial(
    requests: list[dict[str, Any]], identities: list[list[int]], deadline: float
) -> list[dict[str, Any]]:
    stopped = threading.Event()

    def scan() -> list[dict[str, Any]]:
        return [
            _read_job(request, deadline, stopped, expected_identity)
            for request, expected_identity in zip(requests, identities, strict=True)
        ]

    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="grid-history-reader")
    future = asyncio.get_running_loop().run_in_executor(executor, scan)
    try:
        return await asyncio.wait_for(asyncio.shield(future), max(0, deadline - time.monotonic()))
    finally:
        stopped.set()
        # Join admitted read work even when the caller is canceled repeatedly.
        while not future.done():
            try:
                await asyncio.shield(future)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        with suppress(Exception):
            future.result()
        executor.shutdown(wait=True)


async def prepare_histories(
    requests: list[dict[str, Any]], workers: int = 2, timeout: float = 120
) -> list[dict[str, Any]]:
    """Prepare one bounded batch; return all results in the original request order.

    Spawn workers receive and return only bounded encoded binary messages. There
    is one outstanding job per worker; no owner, ledger or exchange object enters
    a child. Failure, deadline or cancellation returns no partial result.
    """
    _require(type(workers) is int and 1 <= workers <= 4, "history worker count must be 1..4")
    _require(
        type(timeout) in (int, float) and math.isfinite(timeout) and 0 < timeout <= 120,
        "history deadline must be finite and at most 120 seconds",
    )
    _require(type(requests) is list and 1 <= len(requests) <= MAX_JOBS, "history job count bound")
    deadline = time.monotonic() + timeout
    normalized = [_request(request) for request in requests]
    _require(
        len({request["market"] for request in normalized}) == len(normalized),
        "distinct history markets required",
    )
    sources = [Path(request["path"]).stat() for request in normalized]
    _require(
        len({(s.st_dev, s.st_ino) for s in sources}) == len(sources),
        "a history source cannot serve multiple markets",
    )
    identities = [_identity(source) for source in sources]
    _require(
        sum(_source_size(source) // 24 for source in sources) <= MAX_ROWS,
        "aggregate history source record bound",
    )
    return await _batch(normalized, identities, workers, deadline)


async def _batch(
    normalized: list[dict[str, Any]], identities: list[list[int]], workers: int, deadline: float
) -> list[dict[str, Any]]:
    """Run a preflighted batch through the same bounded worker and cleanup paths."""
    encoded = [
        encode({"request": request, "identity": identity})
        for request, identity in zip(normalized, identities, strict=True)
    ]
    _require(all(len(item) <= _INPUT_LIMIT for item in encoded), "history request byte bound")
    if workers == 1 or len(normalized) == 1:
        results = await _serial(normalized, identities, deadline)
    else:
        context = multiprocessing.get_context("spawn")
        processes: list[tuple[BaseProcess, Connection]] = []
        active: dict[asyncio.Future[bytes], tuple[int, int]] = {}
        jobs: list[Future[bytes]] = []
        executor = ThreadPoolExecutor(
            max_workers=min(workers, len(normalized)) + 1, thread_name_prefix="grid-history-io"
        )
        results = [{} for _ in normalized]
        next_job = 0
        try:
            for slot in range(min(workers, len(normalized))):
                parent, child = context.Pipe()
                process: BaseProcess = context.Process(target=_worker, args=(child, deadline))
                try:
                    process.start()
                except BaseException:
                    parent.close()
                    process.close()
                    raise
                finally:
                    child.close()
                processes.append((process, parent))
                job = executor.submit(_exchange, parent, encoded[next_job])
                jobs.append(job)
                active[asyncio.wrap_future(job)] = (slot, next_job)
                next_job += 1
            while active:
                _check(deadline)
                done, _ = await asyncio.wait(
                    active,
                    timeout=max(0, deadline - time.monotonic()),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                _check(deadline)
                for completed in done:
                    slot, index = active.pop(completed)
                    _, connection = processes[slot]
                    try:
                        response = decode(completed.result())
                    except (EOFError, OSError) as error:
                        raise HistoryError("history worker failed before result") from error
                    _require(isinstance(response, dict), "invalid history worker response")
                    _require(
                        response.get("ok") is True, str(response.get("error", "worker failed"))
                    )
                    results[index] = _accept(normalized[index], response.get("result"))
                    if next_job < len(normalized):
                        next_task = executor.submit(_exchange, connection, encoded[next_job])
                        jobs.append(next_task)
                        active[asyncio.wrap_future(next_task)] = (slot, next_job)
                        next_job += 1
        finally:
            try:
                await _reap_workers(processes, jobs, executor)
            finally:
                # Consume exceptions on the asyncio wrappers as well as their
                # underlying retained executor futures after worker failure.
                for pending in active:
                    if pending.done() and not pending.cancelled():
                        pending.exception()
    _check(deadline)
    # Recheck all completed sources, including those whose workers finished first.
    return [_accept(request, result) for request, result in zip(normalized, results, strict=True)]
