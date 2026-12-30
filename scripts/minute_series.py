"""Exact GMR1 minute data. Resolve a card against a verified, immutable packet index."""

from __future__ import annotations

import ctypes
import hashlib
import json
import multiprocessing
import os
import re
import struct
import subprocess
import tempfile
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from fractions import Fraction
from functools import lru_cache, partial
from pathlib import Path
from typing import Any, BinaryIO, cast

import msgpack  # type: ignore[import-untyped]

from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.research_sweep_binary import engine_results
from scripts.results_accounting import DAY, METRICS, verified

Row = dict[str, Any]
BalanceBars = list[tuple[int, tuple[tuple[Fraction, ...], ...]]]
MINUTE = 60_000
FILE = "minutes.bin.zst"
HEADER = struct.Struct("<II4sIIqIHHII32s")
LIMIT = 16 << 20
FORMAT = "grid-minute-v1"


@lru_cache(maxsize=1)
def _library() -> ctypes.CDLL:
    lib = ctypes.CDLL("libzstd.so.1")
    lib.ZSTD_findFrameCompressedSize.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
    lib.ZSTD_findFrameCompressedSize.restype = ctypes.c_size_t
    lib.ZSTD_getFrameContentSize.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
    lib.ZSTD_getFrameContentSize.restype = ctypes.c_ulonglong
    lib.ZSTD_decompress.argtypes = [
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_size_t,
    ]
    lib.ZSTD_decompress.restype = ctypes.c_size_t
    return lib


def _decompress(
    data: bytes, size: int, scratch: ctypes.Array[ctypes.c_char] | None = None
) -> ctypes.Array[ctypes.c_char]:
    lib = _library()
    require(
        0 < size <= LIMIT
        and 6 <= len(data) <= LIMIT
        and data[:4] == b"\x28\xb5\x2f\xfd"
        and bool(data[4] & 4)
        and lib.ZSTD_findFrameCompressedSize(data, len(data)) == len(data)
        and lib.ZSTD_getFrameContentSize(data, len(data)) == size,
        "expected one checksummed minute frame of declared size",
    )
    buf = scratch if scratch is not None else ctypes.create_string_buffer(size)
    require(len(buf) >= size, "minute buffer too small")
    actual = lib.ZSTD_decompress(buf, size, data, len(data))
    require(actual == size, "corrupt minute Zstandard frame")
    return buf


def _unpack(data: bytes, size: int) -> bytes:
    return _decompress(data, size).raw


def _index_file(path: Path, doc: Row) -> str:
    raw = msgpack.packb(doc, use_bin_type=True)
    require(0 < len(raw) <= LIMIT, "minute index too large")
    compressed = subprocess.run(
        [
            "zstd",
            "--ultra",
            "-22",
            "--check",
            "--single-thread",
            "-qc",
            f"--stream-size={len(raw)}",
        ],
        input=raw,
        stdout=subprocess.PIPE,
        check=True,
    ).stdout
    require(_unpack(compressed, len(raw)) == raw, "minute index verification")
    # Zstd skippable frame contains the index length. The whole file is zstd -t compatible.
    with path.open("xb") as stream:
        stream.write(struct.pack("<III", 0x184D2A50, 4, len(raw)))
        stream.write(compressed)
        stream.flush()
        os.fsync(stream.fileno())
    path.chmod(0o644)
    return run.sha256(path)


def _index(path: Path, expected_format: str = FORMAT) -> Row:
    require(
        path.is_file() and not path.is_symlink() and 12 < path.stat().st_size <= LIMIT, path.name
    )
    data = path.read_bytes()
    magic, width, size = struct.unpack_from("<III", data)
    require((magic, width) == (0x184D2A50, 4), "invalid minute index")
    doc = msgpack.unpackb(_unpack(data[12:], size), raw=False)
    require(isinstance(doc, dict) and doc.get("format") == expected_format, "unknown minute format")
    return cast(Row, doc)


def _header(raw: bytes) -> tuple[int, int, int, int, int, int, int, int, bytes]:
    require(len(raw) == HEADER.size, "truncated minute header")
    magic, length, tag, cid, scope, stamp, n, twos, fives, size, packed, digest = HEADER.unpack(raw)
    require(
        (magic, length, tag) == (0x184D2A50, HEADER.size - 8, b"GMR1")
        and stamp >= 0
        and stamp % MINUTE == 0
        and 0 < n <= 1440
        and stamp % DAY + n * MINUTE <= DAY
        and 0 < packed <= LIMIT
        and 0 < size <= LIMIT,
        "invalid minute header",
    )
    return cid, scope, stamp, n, twos, fives, size, packed, digest


def _columns(data: bytes, n: int, take: int, *, activity_only: bool = False) -> list[list[int]]:
    """Validate all column bounds but decode only the required prefix of deltas."""
    require(0 < take <= n, "invalid minute prefix")
    columns = []
    at = 0
    for k in range(len(METRICS) * 4 + 3):
        require(at + 2 <= len(data), "missing minute column")
        width = int.from_bytes(data[at : at + 2], "little")
        at += 2
        stop = at + n * width
        require(width <= 256 and stop <= len(data), "invalid minute column width")
        if activity_only and k < len(METRICS) * 4 + 1:
            at = stop
            continue
        if width == 1:
            columns.append(memoryview(data)[at : at + take].cast("b").tolist())
            at = stop
            continue
        columns.append(
            [
                int.from_bytes(data[i : i + width], "little", signed=True)
                for i in range(at, at + take * width, width)
            ]
            if width
            else [0] * take
        )
        at = stop
    require(at == len(data), "unexpected trailing minute values")
    return columns


def _frame(
    stream: BinaryIO,
    pos: list[Any],
    config: int,
    scope: int,
    take: int,
    *,
    activity_only: bool = False,
) -> tuple[int, list[list[int]]]:
    start, count, offset, checksum = pos
    stream.seek(offset)
    header = stream.read(HEADER.size)
    ci, si, stamp, n, twos, fives, size, length, digest = _header(header)
    require(
        (ci, si, stamp, n) == (config, scope, start, count)
        and hashlib.sha256(header).digest() == checksum,
        "minute block identity mismatch",
    )
    data = stream.read(length)
    require(
        len(data) == length and hashlib.sha256(data).digest() == digest, "minute payload changed"
    )
    return (1 << twos) * 5**fives, _columns(
        _unpack(data, size), n, take, activity_only=activity_only
    )


def _folder(root: Path, digest: str) -> Path:
    require(bool(re.fullmatch("[a-f0-9]{64}", digest)), "invalid minute study digest")
    return root.parent / "results-viewer-ssh" / "minutes" / digest


def _select(folder: Path, digest: str, cid: str, period: str) -> Row | None:
    if not folder.exists():
        return None
    manifest = _index(folder / "catalog.msgpack.zst")
    require(manifest["source"] == digest, "minute catalogue belongs to another run")
    item = manifest["cases"][period][cid]
    require(re.fullmatch(r"[a-f0-9]{64}", item) is not None, "invalid minute index digest")
    path = verified(folder / (item + ".msgpack.zst"), item)
    doc = _index(path)
    require(
        (doc["source"], doc["cid"], doc["period"]) == (digest, cid, period)
        and re.fullmatch("[A-Za-z0-9_-]+", doc["packet"]) is not None,
        "minute scenario mismatch",
    )
    return doc


def has_minutes(root: Path, digest: str, cid: str, period: str) -> bool:
    return _select(_folder(root, digest), digest, cid, period) is not None


def supplemental_digest(root: Path, digest: str, cid: str, period: str) -> str | None:
    """A checked minute replay can augment selected daily cards without duplicating them."""
    link = _folder(root, digest).with_suffix(".supplement.msgpack.zst")
    if not link.exists():
        return None
    doc = _index(link, "grid-minute-supplement-v1")
    require(doc["source"] == digest, "unrelated minute supplement")
    extra = doc["cases"].get(period, {}).get(cid)
    if extra is None:
        return None
    require(extra != digest and has_minutes(root, extra, cid, period), "invalid minute supplement")
    return str(extra)


def read_minutes(
    root: Path,
    digest: str,
    cid: str,
    period: str,
    scope: str,
    lo_ms: int,
    hi_ms: int,
    capital: Fraction,
) -> Row:
    """Read only intersecting frames. Each frame resets its delta baseline."""
    folder = _folder(root, digest)
    doc = _select(folder, digest, cid, period)
    if doc is None:
        raise ValueError("no verified minute series for this card")
    return _read(folder, doc, scope, lo_ms, hi_ms, capital)


def _read(folder: Path, doc: Row, scope: str, lo_ms: int, hi_ms: int, capital: Fraction) -> Row:
    require(lo_ms % MINUTE == hi_ms % MINUTE == 0 and lo_ms < hi_ms, "invalid minute range")
    info = doc["scopes"][scope]
    require(
        info["start_ms"] <= lo_ms < hi_ms <= info["end_ms"]
        and Fraction(info["capital"]) == capital,
        "minute scope coverage or capital mismatch",
    )
    bars: list[tuple[int, tuple[tuple[Fraction, ...], ...]]] = []
    profit, buys, sells = [], [], []
    path = folder / (doc["packet"] + ".bin.zst")
    require(
        not path.is_symlink() and path.stat().st_size == doc["bytes"], "minute tape size changed"
    )
    with path.open("rb") as stream:
        for pos in info["positions"]:
            start, count = pos[:2]
            if start >= hi_ms:
                break
            if start + count * MINUTE <= lo_ms:
                continue
            take = min(count, (hi_ms - start) // MINUTE)
            den, cols = _frame(stream, pos, doc["config"], info["scope"], take)
            last = [0] * len(METRICS)
            for i in range(take):
                stamp = start + i * MINUTE
                vals = []
                for k in range(len(METRICS)):
                    j = 4 * k
                    o = last[k] + cols[j][i]
                    c = o + cols[j + 3][i]
                    last[k] = c
                    if stamp < lo_ms:
                        continue
                    h, low = max(o, c) + cols[j + 1][i], min(o, c) - cols[j + 2][i]
                    require(h >= max(o, c) and low <= min(o, c), "invalid minute extrema")
                    prices = tuple(Fraction(x, den) for x in (o, h, low, c))
                    if k in (2, 3):
                        prices = tuple(x + capital for x in prices)
                    vals.append(prices)
                if stamp < lo_ms:
                    continue
                require(
                    stamp == lo_ms + len(bars) * MINUTE and min(col[i] for col in cols[-3:]) >= 0,
                    "missing minute or negative realized gains/trade count",
                )
                bars.append((stamp, tuple(vals)))
                profit.append(Fraction(cols[-3][i], den))
                buys.append(cols[-2][i])
                sells.append(cols[-1][i])
    require(lo_ms + len(bars) * MINUTE == hi_ms, "incomplete minute range")
    return dict(bars=bars, profit=profit, buys=buys, sells=sells)


def _chart_frames(
    root: Path,
    digest: str,
    cid: str,
    period: str,
    scope: str,
    lo_ms: int,
    hi_ms: int,
    capital: Fraction,
    *,
    activity_only: bool = False,
) -> Iterator[tuple[int, int, list[list[int]]]]:
    """Read only the requested UTC days, including the first day's baseline."""
    require(
        type(lo_ms) is int
        and type(hi_ms) is int
        and lo_ms % MINUTE == hi_ms % MINUTE == 0
        and lo_ms < hi_ms,
        "invalid minute range",
    )
    folder = _folder(root, digest)
    doc = _select(folder, digest, cid, period)
    if doc is None:
        raise ValueError("no verified minute series for this card")
    info = doc["scopes"][scope]
    require(
        info["start_ms"] <= lo_ms < hi_ms <= info["end_ms"]
        and Fraction(info["capital"]) == capital,
        "minute scope coverage or capital mismatch",
    )
    path = folder / (doc["packet"] + ".bin.zst")
    require(
        not path.is_symlink() and path.stat().st_size == doc["bytes"], "minute tape size changed"
    )
    first = max(info["start_ms"], lo_ms - lo_ms % DAY)
    if activity_only:
        require(
            first == lo_ms and (hi_ms % DAY == 0 or hi_ms == info["end_ms"]),
            "expected whole UTC days clipped to scope",
        )
    cursor = first
    with path.open("rb") as stream:
        for pos in info["positions"]:
            start, count = pos[:2]
            if start >= hi_ms or start + count * MINUTE <= first:
                continue
            require(start == cursor, "missing or duplicate minute")
            take = min(count, (hi_ms - start) // MINUTE)
            den, cols = _frame(
                stream, pos, doc["config"], info["scope"], take, activity_only=activity_only
            )
            require(all(min(col) >= 0 for col in cols[-3:]), "negative realized gains/trade count")
            yield start, den, cols
            cursor = start + take * MINUTE
    require(cursor == hi_ms, "incomplete minute range")


def read_daily_activity(
    root: Path,
    digest: str,
    cid: str,
    period: str,
    scope: str,
    lo_ms: int,
    hi_ms: int,
    capital: Fraction,
) -> dict[str, list[int]]:
    """Count fills by covered UTC day without decoding the financial columns."""
    buys: list[int] = []
    sells: list[int] = []
    last_day = -1
    for stamp, _, (buy, sell) in _chart_frames(
        root, digest, cid, period, scope, lo_ms, hi_ms, capital, activity_only=True
    ):
        day = stamp // DAY
        if day != last_day:
            buys.append(0)
            sells.append(0)
            last_day = day
        buys[-1] += sum(buy)
        sells[-1] += sum(sell)
    return {"buys": buys, "sells": sells}


def read_chart_window(
    root: Path,
    digest: str,
    cid: str,
    period: str,
    scope: str,
    lo_ms: int,
    hi_ms: int,
    capital: Fraction,
    step_ms: int,
) -> Row:
    """Fold [lo_ms, hi_ms) into UTC OHLC buckets, including clipped first and last bars."""
    require(
        type(step_ms) is int and step_ms > 0 and step_ms % MINUTE == 0 and DAY % step_ms == 0,
        "invalid balance interval",
    )
    bars: BalanceBars = []
    profit: list[Fraction] = []
    buys: list[int] = []
    sells: list[int] = []
    prefix_profit = Fraction()
    previous_close = None
    for start, den, cols in _chart_frames(root, digest, cid, period, scope, lo_ms, hi_ms, capital):
        take = len(cols[0])
        i = min(take, max(0, (lo_ms - start) // MINUTE))
        # Deltas restart at zero in each frame. Recover the preceding close
        # without letting a prefix outside the request affect the extrema.
        fields = [cols[k : k + 4] for k in range(0, 4 * len(METRICS), 4)]
        previous = [sum(o[:i]) + sum(c[:i]) for o, _, _, c in fields]
        require(
            all(min(h) >= 0 and min(low) >= 0 for _, h, low, _ in fields),
            "invalid minute extrema",
        )
        if i:
            prefix_profit += Fraction(sum(cols[-3][:i]), den)
            previous_close = Fraction(previous[METRICS.index("rp")], den)
        while i < take:
            stamp = (start + i * MINUTE) // step_ms * step_ms
            end = min(take, (stamp + step_ms - start) // MINUTE)
            values = []
            for k, (gap, above, below, change) in enumerate(fields):
                close = previous[k]
                opening = high = low = close + gap[i]
                for j in range(i, end):
                    o = close + gap[j]
                    close = o + change[j]
                    minute_high = (close if close > o else o) + above[j]
                    minute_low = (close if close < o else o) - below[j]
                    if minute_high > high:
                        high = minute_high
                    if minute_low < low:
                        low = minute_low
                previous[k] = close
                # Only emitted bars need rational conversion. Equity remains
                # a change from starting capital, as in read_minutes.
                points = tuple(Fraction(v, den) for v in (opening, high, low, close))
                if k in (2, 3):
                    points = tuple(v + capital for v in points)
                values.append(points)
            gains = Fraction(sum(cols[-3][i:end]), den)
            buy, sell = sum(cols[-2][i:end]), sum(cols[-1][i:end])
            if bars and bars[-1][0] == stamp:
                # The index also permits adjacent frames within one UTC day.
                values = [
                    (a[0], max(a[1], b[1]), min(a[2], b[2]), b[3])
                    for a, b in zip(bars.pop()[1], values, strict=True)
                ]
                gains += profit.pop()
                buy += buys.pop()
                sell += sells.pop()
            bars.append((stamp, tuple(values)))
            profit.append(gains)
            buys.append(buy)
            sells.append(sell)
            i = end
    return dict(
        bars=bars,
        profit=profit,
        buys=buys,
        sells=sells,
        prefix_profit=prefix_profit,
        previous_close=previous_close,
    )


def read_balance_bars(
    root: Path,
    digest: str,
    cid: str,
    period: str,
    scope: str,
    lo_ms: int,
    hi_ms: int,
    capital: Fraction,
    step_ms: int,
) -> BalanceBars:
    window = read_chart_window(root, digest, cid, period, scope, lo_ms, hi_ms, capital, step_ms)
    return cast(BalanceBars, window["bars"])


def _minute_info(folder: Path, plan: Row, summary: Row) -> Row:
    info = summary.get("minute_balances_v1", {})
    path = folder / "engine" / FILE
    require(
        plan.get("minute_balances_v1") is True
        and info.get("file") == FILE
        and info["format"] == FORMAT
        and info["rows"] >= info["frames"] > 0
        and not path.is_symlink()
        and path.stat().st_size == info["bytes"],
        "missing or damaged minute output",
    )
    return cast(Row, info)


def check_minute_output(folder: Path, plan: Row, summary: Row) -> Row:
    info = _minute_info(folder, plan, summary)
    require(run.sha256(folder / "engine" / FILE) == info["sha256"], "damaged minute output")
    return info


def _scan(path: Path, info: Row, configs: list[Row], scopes: list[str]) -> None:
    """Index frames without expanding a year of records on disk or in memory."""
    rows = frames = 0
    checksum = hashlib.sha256()
    # Verification consumes no decoded values. Reuse one bounded buffer and avoid
    # copying the entire uncompressed tape a second time through Python bytes.
    scratch = ctypes.create_string_buffer(LIMIT)
    with path.open("rb") as stream:
        while header := stream.read(HEADER.size):
            checksum.update(header)
            ci, si, stamp, count, _, _, size, packed, digest = _header(header)
            require(ci < len(configs) and si < len(scopes), "unknown minute stream")
            cell = configs[ci]["scopes"][scopes[si]]
            pos = cell["positions"]
            expected = pos[-1][0] + pos[-1][1] * MINUTE if pos else cell["start_ms"]
            require(
                stamp == expected and stamp + count * MINUTE <= cell["end_ms"],
                "missing or duplicate minute",
            )
            pos.append([stamp, count, stream.tell() - HEADER.size, hashlib.sha256(header).digest()])
            data = stream.read(packed)
            checksum.update(data)
            require(
                len(data) == packed and hashlib.sha256(data).digest() == digest,
                "invalid minute frame hash",
            )
            # The zstd checksum also validates the full decompressed payload.
            _decompress(data, size, scratch)
            rows += count
            frames += 1
    require(checksum.hexdigest() == info["sha256"], "damaged minute output")
    require((frames, rows) == (info["frames"], info["rows"]), "minute row count mismatch")
    for cfg in configs:
        for cell in cfg["scopes"].values():
            require(
                cell["start_ms"] + sum(p[1] for p in cell["positions"]) * MINUTE == cell["end_ms"],
                "incomplete minute coverage",
            )


def _publish_packet(root: Path, stage: Path, digest: str, name: str) -> tuple[int, int, Row]:
    from scripts.delist_storage import packet_files

    require(re.fullmatch(r"[A-Za-z0-9_-]+", name) is not None, "invalid minute packet")
    folder = root / "runs" / name
    audit = run.read_json(folder / "verified.json")
    plan = run.read_json(verified(folder / "plan.json", audit["plan_sha256"]))
    summary = run.read_json(verified(folder / "engine/summary.json", audit["summary_sha256"]))
    # _scan validates the packet SHA while reading headers and compressed payloads.
    info = _minute_info(folder, plan, summary)
    scopes = ["total", *summary["venue_order"]]
    # Use the exact first/last minute of each venue. No padded days for late listings.
    docs: list[Row] = []
    with packet_files(folder, series=False, scratch=Path("/dev/shm")) as data:
        frames = engine_results(data / "engine", summary)
        for c, frame in zip(plan["configurations"], frames, strict=True):
            require(c["id"] == frame["id"], "minute configuration order changed")
            balances = frame["balances"]
            records = {"total": balances["total"], **{v["venue"]: v for v in balances["venues"]}}
            require(set(records) == set(scopes), "minute scope mismatch")
            doc = dict(
                format=FORMAT,
                source=digest,
                packet=name,
                config=len(docs),
                cid=c["id"],
                period=name[:7],
                bytes=info["bytes"],
                scopes={},
            )
            for si, key in enumerate(scopes):
                b = records[key]
                require(b["end_ms"] - b["start_ms"] == b["minutes"] * MINUTE, "wrong coverage")
                doc["scopes"][key] = dict(
                    scope=si,
                    start_ms=b["start_ms"],
                    end_ms=b["end_ms"],
                    capital=b["capital"],
                    positions=[],
                )
            docs.append(doc)
    path = stage / (name + ".bin.zst")
    os.link(folder / "engine" / FILE, path)
    _scan(path, info, docs, scopes)
    path.chmod(0o644)
    cases: Row = {}
    for doc in docs:
        part = stage / (name + ".index.tmp")
        token = _index_file(part, doc)
        part.rename(stage / (token + ".msgpack.zst"))
        period = cases.setdefault(doc["period"], {})
        require(doc["cid"] not in period, "duplicate minute configuration")
        period[doc["cid"]] = token
    return info["frames"], info["rows"], cases


def _check_publication(dest: Path, digest: str, rows: list[Row]) -> tuple[int, int]:
    manifest = _index(dest / "catalog.msgpack.zst")
    require(len(rows) == sum(map(len, manifest["cases"].values())), "wrong minute roster")
    count = days = 0
    for row in rows:
        doc = _select(dest, digest, row["config_id"], row["period"])
        if doc is None or doc["packet"] != row["packet"]:
            raise ValueError("incorrect minute binding")
        scope_days = 0
        for name, cell in doc["scopes"].items():
            lo, hi = cell["start_ms"], cell["end_ms"]
            next_ms = lo
            for start, n, offset, checksum in cell["positions"]:
                require(
                    start == next_ms
                    and 0 < n <= 1440
                    and 0 <= offset < doc["bytes"]
                    and len(checksum) == 32,
                    "invalid minute index coverage",
                )
                next_ms += n * MINUTE
            require(next_ms == hi, "incomplete minute index")
            if hi <= lo:
                continue
            # Exercise the actual random-access reader, including partial UTC days.
            capital = Fraction(cell["capital"])
            _read(dest, doc, name, lo, lo + MINUTE, capital)
            last = _read(dest, doc, name, hi - MINUTE, hi, capital)
            if name == "total":
                bars = last["bars"][-1][1]
                require(
                    bars[0][3] == Fraction(row["total_pnl"])
                    and bars[1][3] == Fraction(row["realized_pnl"])
                    and bars[8][3] == Fraction(row["spent"]),
                    "minute closing balances differ",
                )
            scope_days += (hi - 1) // DAY - lo // DAY + 1
            count += (hi - lo) // MINUTE
        require(scope_days == row["scope_days"], "minute and daily coverage differ")
        days += scope_days
    return days, count


def publish_minutes(root: Path, digest: str, dest: Path) -> None:
    """Prepare a complete hard-linked minute supplement before switching the gallery."""
    status = run.read_json(root / "status.json")
    study = run.read_json(verified(root / "study.json", status["study_sha256"]))
    rows = json.loads(verified(root / "results.json", digest).read_bytes())
    require(
        study["minute_balances_v1"] is True
        and status["status"] == "COMPLETE"
        and status["results_sha256"] == digest
        and status["completed"] == status["total"] == len(rows)
        and status["packet_hashes"].keys() == study["plans"].keys(),
        "incomplete minute study",
    )
    dest.mkdir(parents=True, exist_ok=True)
    dest.chmod(0o755)
    target = dest / digest
    names = sorted(study["plans"])
    workers = min(32, len(os.sched_getaffinity(0)), max(1, len(names)))
    if not target.exists():
        with tempfile.TemporaryDirectory(dir=dest, prefix=".minute-") as tmp:
            stage = Path(tmp) / "ready"
            stage.mkdir()
            cases: Row = {}
            frames = minutes = 0
            # Independent tapes with unique names. Only this thread assembles the
            # catalogue, in the same order as the sequential publisher.
            with ProcessPoolExecutor(
                max_workers=workers, mp_context=multiprocessing.get_context("spawn")
            ) as pool:
                for f, n, packet in pool.map(partial(_publish_packet, root, stage, digest), names):
                    frames += f
                    minutes += n
                    for period, entries in packet.items():
                        items = cases.setdefault(period, {})
                        require(items.keys().isdisjoint(entries), "duplicate minute configuration")
                        items.update(entries)
            _index_file(
                stage / "catalog.msgpack.zst", dict(format=FORMAT, source=digest, cases=cases)
            )
            days, count = _check_publication(stage, digest, rows)
            require(
                minutes == count and frames == days,
                "inconsistent minute publication totals",
            )
            stage.chmod(0o755)
            stage.rename(target)
    else:
        require(not target.is_symlink(), "linked minute publication")

        def check_link(name: str) -> None:
            folder = root / "runs" / name
            audit = run.read_json(folder / "verified.json")
            summary = run.read_json(
                verified(folder / "engine/summary.json", audit["summary_sha256"])
            )
            plan = run.read_json(verified(folder / "plan.json", audit["plan_sha256"]))
            check_minute_output(folder, plan, summary)
            require(
                (target / (name + ".bin.zst")).samefile(folder / "engine" / FILE),
                "unrelated minute file",
            )

        with ThreadPoolExecutor(max_workers=workers) as readers:
            list(readers.map(check_link, names))
        days, count = _check_publication(target, digest, rows)
    run.write_json(
        root / "minutes-verified.json",
        dict(
            schema="grid-minute-verified-v1",
            results_sha256=digest,
            study_sha256=status["study_sha256"],
            packets=len(study["plans"]),
            cases=len(rows),
            scope_days=days,
            rows=count,
            index_sha256=run.sha256(target / "catalog.msgpack.zst"),
        ),
    )
