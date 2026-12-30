"""Read-only MR warm start. A measured file digest records provenance, not certification."""

from __future__ import annotations

import asyncio
import math
import os
import struct
import time
from bisect import bisect_left
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from grid.live import history
from grid.live.history import HistoryError, _integer, _require
from grid.live.mr import MINUTE
from grid.live.store import MINUTE_RECORD, MinuteBlock

DEFAULT_ROOT = Path("/opt/datasets/crypto_1m")
_FIELDS = {"market", "epoch", "epoch_start_ms", "begin_ms", "end_ms", "observed_ms"}
type Row = dict[str, Any]
type Window = list[bytes | None]  # Raw local candle, b"" if confirmed empty, None if unknown.
type GapReader = Callable[[Row, int, int], AsyncIterator[Row]]
_READ_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOFOLLOW


def dataset_path(market: str, root: Path = DEFAULT_ROOT) -> Path:
    return history.dataset_path(market, root)


def _job(raw: Row, root: Path) -> Row:
    _require(
        type(raw) is dict
        and _FIELDS <= raw.keys() <= _FIELDS | {"path", "sha256", "cursor_ms", "known_empty"},
        "invalid minute history request",
    )
    epoch = raw["epoch"]
    _require(
        isinstance(epoch, str) and 0 < len(epoch.encode()) <= 256 and epoch.isprintable(),
        "invalid MR epoch",
    )
    default = dataset_path(raw["market"], root)
    path = raw.get("path", str(default))
    _require(
        isinstance(path, str) and Path(path).name == default.name and ".." not in Path(path).parts,
        "source path does not match the market",
    )
    request = history._request(
        dict(
            market=raw["market"],
            path=path,
            sha256=raw.get("sha256"),
            begin_ms=raw["begin_ms"],
            end_ms=raw["end_ms"],
            observed_ms=raw["observed_ms"],
        ),
        measured="path" not in raw,
    )
    begin, end = request["begin_ms"], request["end_ms"]
    cursor = 0 if raw.get("cursor_ms") is None else _integer(raw["cursor_ms"])
    _require(begin % MINUTE == end % MINUTE == cursor % MINUTE == 0, "unaligned minute history")
    # A minute spanning two identities cannot supply an opening price.
    epoch_begin = (_integer(raw["epoch_start_ms"]) + MINUTE - 1) // MINUTE * MINUTE
    begin = max(begin, epoch_begin)
    _require(not cursor or cursor >= begin, "unverified history before window or epoch")
    intervals = raw.get("known_empty", [])
    _require(type(intervals) is list and len(intervals) <= 1000, "empty interval count bound")
    empty = []
    previous = 0
    for interval in intervals:
        _require(isinstance(interval, list) and len(interval) == 2, "invalid empty interval")
        lo, hi = map(_integer, interval)
        _require(
            previous <= lo < hi <= request["observed_ms"] and lo % MINUTE == hi % MINUTE == 0,
            "unverified empty interval",
        )
        empty.append((lo, hi))
        previous = hi
    return dict(request=request, begin=max(begin, cursor), empty=empty, epoch=epoch)


def _identity(path: Path, cursor: int | None = None) -> list[int]:
    _require(path.resolve(strict=True) == path, "indirect minute source path")
    info = path.stat(follow_symlinks=False)
    history._source_size(info)
    expected = history._identity(info)
    if cursor is not None:
        # This shortcut can only reject a stale archive. Admission always needs
        # the complete validation and hash from the worker.
        fd = os.open(path, _READ_FLAGS)
        try:
            _require(history._identity(os.fstat(fd)) == expected, "minute source changed")
            tail = os.pread(fd, 8, info.st_size - MINUTE_RECORD.size)
            _require(
                len(tail) == 8
                and history._identity(os.fstat(fd)) == expected
                and history._identity(path.stat(follow_symlinks=False)) == expected,
                "minute source changed",
            )
            _require(struct.unpack("<q", tail)[0] >= cursor, "minute archive before cursor")
        finally:
            os.close(fd)
    return expected


def _window(job: Row, source: Row) -> Window:
    """Read only the selected range from the file verified by the worker."""
    path = Path(source["path"])
    begin, end = job["begin"], source["end_ms"]
    rows: Window = [None] * ((end - begin) // MINUTE)
    for lo, hi in job["empty"]:
        first = (max(lo, begin) - begin) // MINUTE
        stop = (min(hi, end) - begin) // MINUTE
        if first < stop:
            rows[first:stop] = [b""] * (stop - first)
    fd = os.open(path, _READ_FLAGS)
    try:
        _require(history._identity(os.fstat(fd)) == source["identity"], "minute source changed")

        width = MINUTE_RECORD.size

        def timestamp(index: int) -> int:
            return int(struct.unpack("<q", os.pread(fd, 8, index * width))[0])

        pos = bisect_left(range(source["bytes"] // width), begin, key=timestamp)
        # A resumed repair may request the previous close as its left anchor.
        # Compare that row even though it is outside the uncommitted window.
        if pos and timestamp(pos - 1) == begin - MINUTE:
            job["previous"] = os.pread(fd, width, (pos - 1) * width)
        size = min(source["bytes"] - pos * width, len(rows) * width)
        block = os.pread(fd, size, pos * width)
        _require(len(block) == size, "truncated minute source")
        for offset in range(0, size, width):
            at = struct.unpack_from("<q", block, offset)[0]
            if at >= end:
                break
            index = (at - begin) // MINUTE
            _require(rows[index] is None, "candle conflicts with confirmed empty minute")
            rows[index] = block[offset : offset + width]
        _require(history._identity(os.fstat(fd)) == source["identity"], "minute source changed")
    finally:
        os.close(fd)
    return rows


def _decimal(at: int, candle: bytes) -> list[Any]:
    # Nine significant digits round-trip any finite binary32 OHLC.
    if not candle:
        return [at]
    return [at, *(format(x, ".9g") for x in MINUTE_RECORD.unpack(candle)[1:])]


class MinuteConflict(HistoryError):
    """Both observations are retained in the owner's binary refusal evidence."""

    def __init__(self, event: Row):
        super().__init__(f"conflicting minute history at {event['at_ms']}")
        self.event = event


def conflict_prices(at: int, row: list[Any]) -> bytes:
    """Validate overlap observations at the original archive precision."""
    _require(
        isinstance(row, list)
        and len(row) in (1, 5)
        and _integer(row[0]) == at
        and all(isinstance(x, str) and len(x) <= 128 for x in row[1:]),
        "invalid overlapping candle",
    )
    if len(row) == 1:
        return b""
    try:
        remote = MINUTE_RECORD.pack(at, *map(float, row[1:]))
    except (OverflowError, ValueError, struct.error) as error:
        raise HistoryError("invalid overlapping candle") from error
    _, opening, high, low, close = MINUTE_RECORD.unpack(remote)
    _require(
        0 < low <= opening <= high and low <= close <= high and math.isfinite(high),
        "invalid overlapping candle",
    )
    return remote


def _compare(job: Row, source: Row, candle: bytes, row: list[Any], observed: int) -> None:
    if candle != conflict_prices(row[0], row):
        raise MinuteConflict(
            dict(
                type="mr_history_conflict",
                market=job["request"]["market"],
                epoch=job["epoch"],
                observed_ms=observed,
                at_ms=row[0],
                local_source_sha256=source["sha256"],
                local=_decimal(row[0], candle),
                exchange=row,
            )
        )


def _page(job: Row, source: Row, window: Window, offset: int) -> tuple[Row, int]:
    data: list[bytes] = []
    for candle in window[offset : offset + 1000]:
        if candle is None:
            break
        data.append(candle)
    _require(_identity(Path(source["path"])) == source["identity"], "minute source changed")
    event: Row = dict(
        type="mr_minutes",
        market=job["request"]["market"],
        epoch=job["epoch"],
        observed_ms=job["request"]["observed_ms"],
        source_sha256=source["sha256"],
        source_pinned=job["request"]["sha256"] is not None,
    )
    begin = job["begin"] + offset * MINUTE
    if job["binary"]:
        event.update(
            begin_ms=begin, end_ms=begin + len(data) * MINUTE, candles=MinuteBlock(b"".join(data))
        )
    else:
        event["rows"] = [_decimal(begin + i * MINUTE, bar) for i, bar in enumerate(data)]
    return event, offset + len(data)


def _gap_end(window: Window, start: int, last: int, size: int) -> int:
    """Join nearby complete holes only if they fit a single provider request."""
    end = start + 1
    while end < last and window[end] is None:
        end += 1
    limit = min(last, start + size)
    for i in range(limit, end, -1):
        if window[i] is not None and window[i - 1] is None:
            return i
    return end


def _merge(job: Row, source: Row, window: Window, start: int, stop: int, page: Row) -> Row:
    """Validate every overlapping observation before returning any of the page."""
    _require(
        isinstance(page, dict)
        and page.get("type") == "mr_minutes"
        and page.get("market") == job["request"]["market"]
        and page.get("epoch") == job["epoch"]
        and not {"reset", "candles", "local_ranges", "local_source_sha256"}.intersection(page),
        "gap page binding mismatch",
    )
    rows = page.get("rows")
    if not isinstance(rows, list) or not 1 <= len(rows) <= min(1000, stop - start):
        raise HistoryError("gap page size mismatch")
    observed = _integer(page.get("observed_ms"))
    if "anchors" in page:
        page = page.copy()
        anchors = page.pop("anchors")
        _require(isinstance(anchors, list) and len(anchors) <= 2, "invalid gap anchors")
        for row in anchors:
            _require(
                isinstance(row, list)
                and len(row) in (1, 5)
                and _integer(row[0]) % MINUTE == 0
                and row[0] + MINUTE <= observed
                and all(isinstance(price, str) for price in row[1:]),
                "invalid gap anchor",
            )
            index = (row[0] - job["begin"]) // MINUTE
            _require(index in (start - 1, stop) and index < len(window), "invalid gap anchor")
            anchor = window[index] if index >= 0 else job.get("previous")
            if anchor is not None:
                _compare(job, source, anchor, row, observed)
    merged = []
    ranges: list[list[int]] = []
    for i, row in enumerate(rows):
        _require(
            isinstance(row, list)
            and len(row) in (1, 5)
            and _integer(row[0]) == job["begin"] + (start + i) * MINUTE
            and row[0] + MINUTE <= observed
            and all(isinstance(price, str) for price in row[1:]),
            "invalid gap minute or cursor",
        )
        candle = window[start + i]
        if candle is None:
            merged.append(row)
        else:
            _compare(job, source, candle, row, observed)
            merged.append(_decimal(row[0], candle))
            if ranges and ranges[-1][1] == i:
                ranges[-1][1] += 1
            else:
                ranges.append([i, i + 1])
    if not ranges:
        return page
    _require(_identity(Path(source["path"])) == source["identity"], "minute source changed")
    return dict(
        page,
        rows=merged,
        local_ranges=ranges,
        local_source_sha256=source["sha256"],
        local_source_pinned=job["request"]["sha256"] is not None,
    )


async def _pages(
    job: Row, source: Row, window: Window, fill_gap: GapReader | None, gap_page_size: int
) -> AsyncIterator[Row]:
    last = next((i for i in reversed(range(len(window))) if window[i]), -1)
    market, begin = job["request"]["market"], job["begin"]
    offset = 0
    while offset < len(window):
        if window[offset] is not None:
            page, offset = await asyncio.to_thread(_page, job, source, window, offset)
            yield page
            continue
        if fill_gap is None or offset >= last:
            raise HistoryError("unconfirmed minute gap")
        stop = _gap_end(window, offset, last, gap_page_size)
        try:
            supplied = fill_gap(
                dict(market=market, epoch=job["epoch"]),
                begin + offset * MINUTE,
                begin + stop * MINUTE,
            )
            async for reply in supplied:
                page = await asyncio.to_thread(_merge, job, source, window, offset, stop, reply)
                offset += len(page["rows"])
                yield page
        except MinuteConflict:
            raise
        except Exception as error:
            # Do not expose adapter details. A cancellation still propagates.
            if offset >= stop:
                raise HistoryError(f"gap reader failed ({type(error).__name__})") from error
        if offset < stop:
            # An interrupted response can end just before a verified local run.
            if window[offset] is not None:
                page, offset = await asyncio.to_thread(_page, job, source, window, offset)
                yield page
            raise HistoryError("incomplete gap response")


async def minute_pages(
    requests: list[Row],
    *,
    root: Path = DEFAULT_ROOT,
    workers: int = 2,
    timeout: float = 120,
    on_unavailable: Callable[[str, str], None] | None = None,
    on_conflict: Callable[[Row], Awaitable[None]] | None = None,
    fill_gap: GapReader | None = None,
    gap_page_size: int = 100,
    binary: bool = False,
    verification_slots: asyncio.Semaphore | None = None,
) -> AsyncIterator[Row]:
    """Yield consecutive completed minutes per market after its committed cursor.

    The range and optional caller-confirmed empty intervals are half-open UTC
    milliseconds. Explicit file paths require a pinned SHA-256. Ordinary imports
    never infer hashes. Missing files and unconfirmed gaps stop only that market.
    The optional reader supplies contiguous pages for [start, end) before a
    later actual local candle. It receives the market and epoch. The live feed
    handles the trailing gap, including when the whole archive predates the cursor.
    Binary mode preserves verified local records byte-for-byte. Callback pages
    carry decimal rows with matching local overlap marked by half-open row
    offsets. Contradictory rows stop that market and report both observations.
    """
    _require(type(requests) is list and len(requests) <= history.MAX_JOBS, "minute job count bound")
    _require(type(workers) is int and 1 <= workers <= 4, "minute worker count bound")
    _require(type(gap_page_size) is int and 1 <= gap_page_size <= 1000, "gap page size bound")
    _require(type(binary) is bool, "invalid binary history option")
    _require(
        type(timeout) in (int, float) and math.isfinite(timeout) and 0 < timeout <= 120,
        "minute worker deadline bound",
    )
    jobs = [dict(_job(raw, root), binary=binary) for raw in requests]
    _require(len({j["request"]["market"] for j in jobs}) == len(jobs), "duplicate minute market")

    def unavailable(job: Row, reason: str) -> None:
        if on_unavailable:
            on_unavailable(job["request"]["market"], reason)

    pending = []
    for job in jobs:
        request = job["request"]
        if job["begin"] >= request["end_ms"]:
            continue
        try:
            cursor = job["begin"] if fill_gap is not None and not job["empty"] else None
            identity = await asyncio.to_thread(_identity, Path(request["path"]), cursor)
        except (HistoryError, OSError, RuntimeError) as error:
            unavailable(job, str(error))
            continue
        pending.append((job, identity))

    while pending:
        size = count = 0
        for _, identity in pending:
            size += identity[2] // MINUTE_RECORD.size
            if size > history.MAX_ROWS:
                break
            count += 1
        batch, pending = pending[:count], pending[count:]
        async with verification_slots or nullcontext():
            verified = await history._batch(
                [dict(j["request"], type="mr_source") for j, _ in batch],
                [identity for _, identity in batch],
                workers,
                time.monotonic() + timeout,
            )
        for (job, identity), receipt in zip(batch, verified, strict=True):
            if "unavailable" in receipt:
                unavailable(job, receipt["unavailable"])
                continue
            source = receipt["source"]
            _require(
                source["identity"] == identity and source["bytes"] == identity[2],
                "minute worker source binding mismatch",
            )
            try:
                window = await asyncio.to_thread(_window, job, source)
                async for page in _pages(job, source, window, fill_gap, gap_page_size):
                    yield page
            except MinuteConflict as error:
                if on_conflict is not None:
                    await on_conflict(error.event)
                elif on_unavailable is None:
                    raise
                unavailable(job, str(error))
            except (HistoryError, OSError, RuntimeError, struct.error) as error:
                unavailable(job, str(error))
