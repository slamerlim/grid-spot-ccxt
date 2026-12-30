"""Minute charts for one market. Index executions once, derive positions on demand."""

from __future__ import annotations

import ctypes as c
import hashlib
import multiprocessing
import os
import re
import shutil
import sys
import tempfile
import time
from bisect import bisect_left
from collections import defaultdict, deque
from collections.abc import Callable, Iterator
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from contextlib import contextmanager
from fractions import Fraction as F
from functools import lru_cache, partial
from itertools import batched, groupby
from pathlib import Path
from typing import Any

import msgpack  # type: ignore[import-untyped]

from scripts import minute_series as ms
from scripts import research_sweep as run
from scripts.asset_candles import Candle, Prices, last_close, plan_links
from scripts.research_accounting_output import require
from scripts.results_accounting import DAY, verified
from scripts.results_viewer_jobs import _raw_frames

Source = tuple[Path, str, str, str]
Row = dict[str, Any]
Position = tuple[int, F, F, F, F]
FORMAT = "grid-market-events-v1"
INDEX = "markets.msgpack.zst"
TAPE = "events.bin.zst"


@contextmanager
def _encoder() -> Iterator[Callable[[bytes], bytes]]:
    # Each worker owns its function bindings and one reusable compression context.
    lib = c.CDLL("libzstd.so.1")
    lib.ZSTD_createCCtx.restype = c.c_void_p
    lib.ZSTD_freeCCtx.argtypes = [c.c_void_p]
    lib.ZSTD_CCtx_setParameter.argtypes = [c.c_void_p, c.c_int, c.c_int]
    lib.ZSTD_CCtx_setParameter.restype = c.c_size_t
    lib.ZSTD_compressBound.argtypes = [c.c_size_t]
    lib.ZSTD_compressBound.restype = c.c_size_t
    lib.ZSTD_compress2.argtypes = [c.c_void_p, c.c_void_p, c.c_size_t, c.c_void_p, c.c_size_t]
    lib.ZSTD_compress2.restype = c.c_size_t
    ctx = lib.ZSTD_createCCtx()
    require(bool(ctx), "cannot allocate Zstandard encoder")
    try:
        # Public zstd enums ZSTD_c_compressionLevel and ZSTD_c_checksumFlag.
        for parameter, setting in ((100, 22), (201, 1)):
            require(
                lib.ZSTD_CCtx_setParameter(ctx, parameter, setting) == setting,
                "unsupported Zstandard parameter",
            )

        def pack(raw: bytes) -> bytes:
            buf = c.create_string_buffer(lib.ZSTD_compressBound(len(raw)))
            n = lib.ZSTD_compress2(ctx, buf, len(buf), raw, len(raw))
            require(0 < n <= len(buf), "market compression failed")
            data = buf.raw[:n]
            require(ms._unpack(data, len(raw)) == raw, "market compression verification")
            return data

        yield pack
    finally:
        lib.ZSTD_freeCCtx(ctx)


class MarketEvents:
    """Collect from the checked daily frame stream or a standalone asset repair."""

    def __init__(self, plan: Row, series_sha: str):
        self.plan = plan
        self.sha = series_sha
        self.streams: dict[tuple[str, str], list[bytes]] = defaultdict(list)
        self.counts = {cfg["id"]: [0, 0] for cfg in plan["configurations"]}
        self.sources = {s["id"] for s in plan["sources"]}
        self.renames = {r["id"]: r for r in plan.get("renames_v1", {}).get("events", [])}
        self.halted: dict[tuple[str, str], tuple[F, F, int]] = {}
        self.pack = msgpack.Packer(use_bin_type=True).pack

    def add(self, event: Row) -> None:
        kind = event["kind"]
        if kind == "portfolio_phase_v1":
            cid = event["config_id"]
            for (key, buy, price, movement), audit in zip(
                event["fills"], event["audit"], strict=True
            ):
                require(key in self.sources and type(buy) is bool, "invalid market execution")
                self.counts[cid][int(not buy)] += 1
                self.streams[cid, key].append(
                    self.pack((event["at"], buy, price, audit[2], audit[3], movement))
                )
        elif kind == "token_units_v1":
            key, cid = event["source_id"], event["config_id"]
            require(key in self.sources and cid in self.counts, "unknown token conversion")
            self.streams[cid, key].append(
                self.pack(
                    (
                        event["timestamp_ms"],
                        None,
                        event["before"],
                        event["after"],
                        None,
                        event["spent"],
                    )
                )
            )
        elif kind == "rename_v1":
            key, dest, cid = event["source_id"], event["target_id"], event["config_id"]
            row = self.renames.get(key, {})
            at = event["timestamp_ms"]
            qty, cost = event["quantity"], event["spent"]
            position = (F(qty), F(cost), event["entry_ms"])
            require(
                key in self.sources
                and cid in self.counts
                and row.get("to") == dest
                and position[0] > 0
                and position[1] > 0,
                "unknown market rename",
            )
            if event["action"] == "halt":
                require(
                    at == row["stop_ms"] and (cid, key) not in self.halted, "invalid rename halt"
                )
                self.halted[cid, key] = position
                self.streams[cid, key].append(self.pack((at, "halt", qty, None, None, cost)))
            else:
                require(
                    event["action"] == "transfer"
                    and dest in self.sources
                    and 0 < row["resume_ms"] <= at
                    and self.halted.pop((cid, key), None) == position,
                    "invalid rename transfer",
                )
                # Retain the six-field tape layout. Neither side is a trade.
                self.streams[cid, key].append(self.pack((at, "out", qty, None, None, cost)))
                self.streams[cid, dest].append(self.pack((at, "in", qty, None, None, cost)))


def _pack_chunk(
    chunk: tuple[tuple[tuple[str, str], list[bytes]], ...],
) -> list[tuple[str, str, int, bytes]]:
    """Compress independent market frames without opening the ledger again."""
    prefix = msgpack.Packer().pack_array_header
    blocks = []
    with _encoder() as encode:
        for (cid, market), events in chunk:
            for i in range(0, len(events), 32768):
                part = events[i : i + 32768]
                raw = prefix(len(part)) + b"".join(part)
                blocks.append((cid, market, len(raw), encode(raw)))
    return blocks


def _prepare(
    root: Path, packet: str, *, threads: int = 8, events: MarketEvents | None = None
) -> None:
    from scripts import delist_storage

    folder = root / "runs" / packet
    audit = run.read_json(folder / "audit.json")
    require(audit["study_sha256"] == run.sha256(root / "study.json"), "wrong market study")
    receipt = run.read_json(folder / "verified.json")
    plan = run.read_json(verified(folder / "plan.json", receipt["plan_sha256"]))
    summary = run.read_json(verified(folder / "engine/summary.json", receipt["summary_sha256"]))
    rows = run.read_json(verified(folder / "results.json", audit["results_sha256"]))["rows"]
    sha = summary["portfolio_phases_v1"]["sha256"]
    require(
        plan.get("single_daily_v1") is True
        and summary["daily_balance_series_v1"]["sha256"] == sha
        and [r["config_id"] for r in rows] == [cfg["id"] for cfg in plan["configurations"]]
        and all(r["series_sha256"] == sha and r["packet"] == packet for r in rows),
        "unbound market journal",
    )
    dest = root / "asset-minutes" / packet
    if dest.exists():
        doc = ms._index(dest / INDEX, FORMAT)
        require(
            doc["series"] == sha and doc["plan"] == receipt["plan_sha256"],
            "market index already exists for a different replay",
        )
        if "price_anomalies_v1" in plan:
            require(doc["sources"] == plan_links(plan), "market price calendar mismatch")
        verified(dest / TAPE, doc["sha256"])
        return

    if events is None:
        events = MarketEvents(plan, sha)
        with tempfile.TemporaryDirectory(dir="/dev/shm", prefix="grid-asset-") as tmp:
            data = Path(tmp) / packet
            with delist_storage._locked(folder):
                delist_storage._extract(folder, data, checkpoints=False)
            for item in _raw_frames(data / "engine/series.bin"):
                events.add(item)
    require(events.sha == sha and events.plan == plan, "market event source changed")
    for row in rows:
        require(
            events.counts[row["config_id"]] == [row["buy_count"], row["sell_count"]],
            "market trade counts disagree with the ledger",
        )
    refs: Row = {r["config_id"]: {} for r in rows}
    sources = plan_links(plan)
    # The source ID may refer to a different token after a market reopens.
    # Retain original exchange quantities and never value a stranded lot at the new price.
    reopens: dict[str, list[int]] = defaultdict(list)
    for event in plan.get("delistings_v1", {}).get("events", []):
        if event["stop_ms"] < event["resume_ms"] and event["stop_ms"] >= plan["start_ms"]:
            reopens[event["id"]].append(event["resume_ms"])
    dest.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".prepare-") as tmp:
        stage = Path(tmp) / packet
        stage.mkdir()
        tape = stage / TAPE
        # map preserves the legacy popitem order even when later chunks finish first.
        chunks = batched(reversed(events.streams.items()), 64)
        with tape.open("xb") as out, ThreadPoolExecutor(max_workers=threads) as workers:
            for chunk in workers.map(_pack_chunk, chunks):
                for cid, market, size, packed in chunk:
                    refs[cid].setdefault(market, []).append(
                        [out.tell(), len(packed), size, hashlib.sha256(packed).digest()]
                    )
                    out.write(packed)
            out.flush()
            os.fsync(out.fileno())
        tape.chmod(0o644)
        ms._index_file(
            stage / INDEX,
            dict(
                format=FORMAT,
                series=sha,
                plan=receipt["plan_sha256"],
                start=plan["start_ms"],
                end=plan["end_ms"],
                sources=sources,
                refs=refs,
                reopens=dict(reopens),
                sha256=run.sha256(tape),
                size=tape.stat().st_size,
            ),
        )
        stage.rename(dest)


def _prepare_packets(root: Path, packets: list[str]) -> None:
    from scripts import delist_storage

    # One CPU-bound MessagePack decoder per packet. Each independent packet
    # writer can then use several native Zstd encoders without exceeding the
    # study-wide CPU budget. Already prepared tapes only need verification.
    pending = []
    for packet in packets:
        if (root / "asset-minutes" / packet).exists():
            _prepare(root, packet)
            continue
        manifest = run.read_json(root / "runs" / packet / "packed/manifest.json")
        need = sum(manifest["files"][k]["bytes"] for k in delist_storage.FINANCIAL)
        pending.append((need + 32 * 2**20, packet))
    if not pending:
        return
    # Start large journals first and budget the worst simultaneous unpack.
    # _extract independently verifies each archive and the actual free space.
    pending.sort(reverse=True)
    cpus = min(32, len(os.sched_getaffinity(0)))
    processes = min(4, cpus, len(pending))
    available = shutil.disk_usage("/dev/shm").free - delist_storage.RESERVE
    while processes > 1 and sum(n for n, _ in pending[:processes]) > available:
        processes -= 1
    prepare = partial(_prepare, root, threads=cpus // processes)
    if processes == 1:
        for _, packet in pending:
            prepare(packet)
        return
    with ProcessPoolExecutor(
        max_workers=processes, mp_context=multiprocessing.get_context("spawn")
    ) as pool:
        list(pool.map(prepare, (packet for _, packet in pending)))


def publish_assets(root: Path, digest: str, directory: Path) -> None:
    """The minute index identifies the exact packet and configuration for each card."""
    status = run.read_json(root / "status.json")
    require(
        status["status"] == "COMPLETE"
        and status["results_sha256"] == digest
        and directory.name == digest
        and ms._index(directory / "catalog.msgpack.zst")["source"] == digest,
        "unverified minute publication",
    )
    verified(root / "results.json", digest)
    study = run.read_json(verified(root / "study.json", status["study_sha256"]))
    _link_assets(root, directory, status, sorted(study["plans"]))


def _link_assets(
    root: Path, directory: Path, status: Row, packets: list[str], *, cases: Row | None = None
) -> None:
    """Link verified executions once. Daily cards supply their own scenario index."""
    digest = status["results_sha256"]
    target = directory / "assets"
    require(all(re.fullmatch("[A-Za-z0-9_-]+", p) for p in packets), "invalid market packet")
    _prepare_packets(root, packets)
    with tempfile.TemporaryDirectory(dir=directory, prefix=".assets-") as tmp:
        stage = Path(tmp) / "ready"
        stage.mkdir()
        hashes = {}
        for packet in packets:
            src = root / "asset-minutes" / packet
            doc = ms._index(src / INDEX, FORMAT)
            require(
                doc["series"] == status["packet_hashes"][packet]["series.bin"],
                "market tape belongs to another replay",
            )
            folder = stage / packet
            folder.mkdir()
            for name in (INDEX, TAPE):
                os.link(src / name, folder / name)
            folder.chmod(0o755)
            hashes[packet] = run.sha256(src / INDEX)
        catalog = dict(format=FORMAT, source=digest, packets=hashes)
        if cases is not None:
            catalog["cases"] = cases
        if target.exists():
            require(
                ms._index(target / INDEX, FORMAT) == catalog, "previous market publication changed"
            )
            for packet in hashes:
                for name in (INDEX, TAPE):
                    require(
                        (target / packet / name).samefile(stage / packet / name),
                        "changed market link",
                    )
        else:
            ms._index_file(stage / INDEX, catalog)
            stage.chmod(0o755)
            stage.rename(target)
    run.write_json(root / "assets-verified.json", catalog)


@lru_cache(maxsize=2)
def _catalog(folder: Path, digest: str, packet: str) -> Row:
    master = ms._index(folder / INDEX, FORMAT)
    require(
        master["source"] == digest and re.fullmatch("[A-Za-z0-9_-]+", packet) is not None,
        "market study mismatch",
    )
    index = verified(folder / packet / INDEX, master["packets"][packet])
    return ms._index(index, FORMAT)


def _lookup(source: Source) -> tuple[Path, Row] | None:
    root, digest, cid, period = source
    base = ms._folder(root, digest)
    folder = base / "assets"
    if folder.exists():
        case = ms._select(base, digest, cid, period)
        if case is None:
            raise ValueError("missing minute card")
        packet = case["packet"]
    else:
        # A daily portfolio may still have an exact execution history for every pair.
        folder = base.parents[1] / "markets" / digest / "assets"
        if not folder.exists():
            return None
        packet = ms._index(folder / INDEX, FORMAT)["cases"][period][cid]
    doc = _catalog(folder, digest, packet)
    require(cid in doc["refs"], "unknown configuration for market chart")
    return folder / packet / TAPE, doc


def markets(source: Source, scope: str) -> tuple[str, ...]:
    item = _lookup(source)
    if item is None:
        return ()
    _, doc = item
    keys = (k for k in doc["sources"] if scope == "total" or k.partition(":")[0] == scope)
    active = doc["refs"][source[2]]
    return tuple(sorted(keys, key=lambda key: (key not in active, key)))


def _records(path: Path, doc: Row, cid: str, market: str) -> Iterator[list[Any]]:
    require(
        not path.is_symlink() and path.stat().st_size == doc["size"], "market tape size changed"
    )
    with path.open("rb") as stream:
        for offset, length, size, sha in doc["refs"][cid].get(market, ()):
            require(
                offset >= 0 and 0 < length <= ms.LIMIT and offset + length <= doc["size"],
                "invalid market block",
            )
            stream.seek(offset)
            data = stream.read(length)
            require(hashlib.sha256(data).digest() == sha, "market data checksum mismatch")
            yield from msgpack.unpackb(ms._unpack(data, size), raw=False)


def _position(events: Iterator[list[Any]], lo: int, hi: int, *, stops: tuple[int, ...] = ()) -> Row:
    quantity = spent = pnl = profit = F(0)
    points: list[Position] = []
    fills = []
    prev = -1
    halt = transfer = None
    for at, buy, price, tick, lots, movement in events:
        require(prev <= at, "market event time moved backwards")
        if at >= hi:
            break
        prev = at
        if at >= lo and not points:
            points.append((lo, quantity, spent, pnl, profit))
        if buy == "halt":
            require((quantity, spent) == (F(price), F(movement)), "rename balance mismatch")
            halt = at
            continue
        if buy == "out":
            require(
                halt is not None and halt < at and (quantity, spent) == (F(price), F(movement)),
                "rename debit mismatch",
            )
            transfer = at
            quantity = spent = F(0)
        elif buy == "in":
            require(not quantity and not spent, "rename recipient already in position")
            transfer = at
            quantity, spent = F(price), F(movement)
        elif buy is None:
            require(F(price) == quantity and F(movement) == spent, "token conversion mismatch")
            quantity = F(tick)
        else:
            qty = F(tick) * int(lots)
            cost = F(movement)
            notional = F(price) * qty
            require(
                type(buy) is bool
                and qty > 0
                and notional > 0
                and (cost == notional if buy else cost < 0),
                "inconsistent market execution",
            )
            quantity += qty if buy else -qty
            spent += cost
            if not buy:
                # Both fees are in quote. Negative movement is released principal.
                net = (499 * notional + 501 * cost) / 500
                pnl += net
                profit += max(F(0), net)
            if at >= lo:
                fills.append((at, "BUY" if buy else "SELL", F(price), qty))
        require(quantity >= 0 and spent >= 0, "negative position or cost")
        if at >= lo:
            points.append((at, quantity, spent, pnl, profit))
    if not points:
        points.append((lo, quantity, spent, pnl, profit))
    points.append((hi - 1, quantity, spent, pnl, profit))
    result: Row = dict(points=points, fills=fills)
    if transfer is not None and transfer >= lo:
        result["rename_at"] = transfer
    if quantity and stops:
        # Inventory surviving a trading stop stays frozen even if its ticker is reused.
        result["frozen_since"] = min((t for t in stops if prev < t < hi), default=hi)
    if halt is not None:
        if transfer is None:
            result["frozen_since"] = halt
        elif transfer >= lo:
            result["rename_gap"] = (halt, transfer)
    return result


def _marked(position: Position, price: float | F) -> F:
    _, quantity, spent, realized, _ = position
    # Realized PnL includes fees on closed lots. Open BUY fees are already paid.
    return realized + quantity * F(price) - spent * 501 / 500


def _mark_bucket(
    rows: list[Candle], states: deque[Position], order: str, corrections: dict[int, Prices]
) -> list[tuple[int, F]]:
    """Visit each phase with its actual position, retaining chronological extremes."""
    samples: list[tuple[int, F]] = []
    # An excluded phase keeps its preceding mark even when the close later
    # becomes the candle high/low. Visit that minute explicitly, like a fill.
    changed = iter(t for t in corrections if rows[0][0] <= t <= rows[-1][0])
    next_change = next(changed, None)
    i = 0
    while i < len(rows):
        # Between fills the mark is affine with nonnegative slope. Compare the
        # raw ticks before converting candidates to exact money. Never combine
        # extrema from opposite sides of a fill or a token conversion.
        minute = states[1][0] // ms.MINUTE * ms.MINUTE if len(states) > 1 else None
        if next_change is not None and (minute is None or next_change < minute):
            minute = next_change
        end = (
            len(rows) if minute is None else bisect_left(rows, minute, lo=i, key=lambda bar: bar[0])
        )
        if i < end:
            held = states[0]
            span = rows[i:end]
            top = max(span, key=lambda bar: bar[1][1])
            bottom = min(span, key=lambda bar: bar[1][2])
            samples.append((span[0][0], _marked(held, span[0][1][0])))
            samples.extend(
                sorted(
                    [
                        (top[0] + order.index("h") * 1000, _marked(held, top[1][1])),
                        (bottom[0] + order.index("l") * 1000, _marked(held, bottom[1][2])),
                    ]
                )
            )
            samples.append((span[-1][0] + 3000, _marked(held, span[-1][1][3])))
            i = end
        if i == len(rows):
            break
        stamp, prices = rows[i]
        require(stamp == minute, "market event without minute candle")
        if next_change == stamp:
            prices = corrections[stamp]
            next_change = next(changed, None)
        for phase, letter in enumerate(order):
            at = stamp + phase * 1000
            price = prices["ohlc".index(letter)]
            if len(states) == 1 or states[1][0] != at:
                samples.append((at, _marked(states[0], price)))
            while len(states) > 1 and states[1][0] == at:
                states.popleft()
                samples.append((at, _marked(states[0], price)))
        i += 1
    # A single minute retains every fill, including ties on the phase clock.
    if len(rows) == 1 or len(samples) <= 4:
        return samples
    indices = range(len(samples))
    high = max(indices, key=lambda j: samples[j][1])
    low = min(indices, key=lambda j: samples[j][1])
    return [samples[j] for j in sorted((0, high, low, len(samples) - 1))]


def _prices(
    parts: list[Row],
    lo: int,
    hi: int,
    step: int,
    *,
    mark: Callable[[list[Candle]], None] | None = None,
) -> Row:
    """Fold verified minutes into UTC buckets, keeping each extremum's source minute."""
    from scripts.asset_candles import candles

    # The archive reader bounds each read to three days. Never materialise a
    # multi-year minute series. A missing minute breaks even an intraday line.
    def blocks() -> Iterator[Candle]:
        for start in range(lo, hi, 3 * DAY):
            yield from candles(parts, start, min(start + 3 * DAY, hi))

    if step == ms.MINUTE:
        bars = list(blocks())
        if mark is not None:
            for row in bars:
                mark([row])
        return dict(bars=bars, candle_count=len(bars))

    bars = []
    slots = []
    previous = None
    segment = count = 0
    for bucket, rows in groupby(blocks(), lambda row: row[0] // step):
        if mark is not None:
            batch = list(rows)
            mark(batch)
            rows = iter(batch)
        for i, (stamp, values) in enumerate(rows):
            if previous is not None and stamp != previous + ms.MINUTE:
                segment += 1
            previous = stamp
            count += 1
            if not i:
                o, high, low, _ = values
                first = top = bottom = (stamp, segment)
            if values[1] > high:
                high, top = values[1], (stamp, segment)
            if values[2] < low:
                low, bottom = values[2], (stamp, segment)
        bars.append((max(bucket * step, lo), (o, high, low, values[3])))
        slots.append((first, top, bottom, (stamp, segment)))
    return dict(bars=bars, price_slots=slots, candle_count=count)


def _envelope(
    rows: list[tuple[Any, ...]], step: int, *, trades: bool, keep_at: int | None = None
) -> list[tuple[Any, ...]]:
    """Keep real events in ledger order, including ties at the same timestamp."""
    out: list[tuple[Any, ...]] = []
    for _, chunk in groupby(rows, lambda row: row[0] // step):
        block = list(chunk)
        keep: set[int] = set()
        if keep_at is not None:
            keep.update(i for i, row in enumerate(block) if row[0] == keep_at)
        # BUY and SELL prices and lot sizes have independent extrema.
        for side in ("BUY", "SELL") if trades else (None,):
            indices = [i for i, row in enumerate(block) if side is None or row[1] == side]
            if not indices:
                continue
            keep.update((indices[0], indices[-1]))
            for column in range(2 if trades else 1, len(block[0])):
                values = [(block[i][column], i) for i in indices]
                keep.update((min(values)[1], max(values)[1]))
        out.extend(block[i] for i in sorted(keep))
    return out


def history_window(
    source: Source,
    name: str,
    lo: int,
    hi: int,
    step_ms: int,
    *,
    stops: tuple[int, ...] | None = None,
) -> Row:
    """Return one bounded view of a market, with full execution detail at minute scale."""
    require(
        type(lo) is int
        and type(hi) is int
        and type(step_ms) is int
        and ms.MINUTE <= step_ms <= DAY
        and step_ms % ms.MINUTE == 0
        and lo % ms.MINUTE == hi % ms.MINUTE == 0
        and 0 < hi - lo <= 8192 * step_ms,
        "invalid market window",
    )

    item = _lookup(source)
    if item is None:
        raise ValueError("нет опубликованной истории по рынкам")
    path, doc = item
    require(
        name in doc["sources"] and doc["start"] <= lo < hi <= doc["end"],
        "invalid market window",
    )
    result = _position(_records(path, doc, source[2], name), lo, hi, stops=stops or ())
    parts = doc["sources"][name]
    order = source[3].split("-")[-1].lower()
    corrections: dict[int, Prices] = {}
    for part in parts:
        for event in part.get("price_anomalies_v1", ()):
            require(event["order"] == order.upper(), "market price order mismatch")
            if lo <= event["at_ms"] < hi:
                o, h, low, c = event["prices"]
                corrections[event["at_ms"]] = o, h, low, c
    if stops is None:
        result.update(_prices(parts, lo, hi, step_ms))
    else:
        require(order in ("ohlc", "olhc"), "unknown market price order")
        cutoff = result.pop("frozen_since", hi)
        states: deque[Position] = deque(result["points"][:-1])
        pnl: list[tuple[int, F]] = []
        gap = result.pop("rename_gap", None)

        def release() -> None:
            # A debit on the OLD market often falls in a quote gap. It
            # changes ownership, with no fabricated candle or execution.
            nonlocal gap
            if gap is None:
                return
            halt, at = gap
            require(len(states) > 1 and states[1][0] == at, "missing rename debit")
            if not pnl and lo < at:
                pnl.append((lo, _marked(states[0], last_close(parts, min(lo, halt)))))
            states.popleft()
            pnl.append((at, _marked(states[0], F())))
            gap = None

        def mark(batch: list[Candle]) -> None:
            if batch[-1][0] >= cutoff:
                batch = batch[: bisect_left(batch, cutoff, key=lambda row: row[0])]
            if batch and gap is not None and batch[-1][0] >= gap[0]:
                before = bisect_left(batch, gap[0], key=lambda row: row[0])
                if before:
                    pnl.extend(_mark_bucket(batch[:before], states, order, corrections))
                if batch[-1][0] < gap[1]:
                    return
                batch = batch[bisect_left(batch, gap[1], key=lambda row: row[0]) :]
                release()
            if batch:
                pnl.extend(_mark_bucket(batch, states, order, corrections))

        result.update(_prices(parts, lo, hi, step_ms, mark=mark))
        release()
        require(len(states) == 1, "market event without minute candle")
        if not pnl:
            # A clipped window may be wholly inside a halt or a quote gap.
            price = last_close(parts, min(lo, cutoff)) if states[0][1] else F()
            pnl.append((lo, _marked(states[0], price)))
        if cutoff < hi or len(pnl) == 1:
            pnl.append((hi - 1, pnl[-1][1]))
        result["total_pnl"] = pnl
    result["fill_count"] = len(result["fills"])
    if step_ms > ms.MINUTE:
        result["points"] = _envelope(
            result["points"], step_ms, trades=False, keep_at=result.get("rename_at")
        )
        result["fills"] = _envelope(result["fills"], step_ms, trades=True)
    result["identity_warning"] = any(t < hi for t in doc["reopens"].get(name, ()))
    return result


def history(source: Source, market: str, lo: int, hi: int) -> Row:
    require(hi - lo <= 3 * DAY, "invalid market window")
    result = history_window(source, market, lo, hi, ms.MINUTE)
    del result["candle_count"], result["fill_count"]
    return result


def follow(root: Path) -> None:
    """Supplement a frozen run already launched before the asset viewer was added."""
    study = run.read_json(root / "study.json")
    require(study["minute_balances_v1"] is True, "not a minute study")
    pending = set(study["plans"])
    while True:
        status = run.read_json(root / "status.json")
        require(status["status"] in ("RUNNING", "COMPLETE"), "replay stopped")
        for name in sorted(pending):
            if (root / "runs" / name / "packed/manifest.json").is_file():
                _prepare(root, name)
                pending.remove(name)
                print("Indexed", name, flush=True)
        if not pending and (root / "minutes-verified.json").is_file():
            digest = status["results_sha256"]
            publish_assets(root, digest, ms._folder(root, digest))
            from scripts import market_overview, mr_study

            if study.get("schema") == mr_study.SCHEMA:
                market_overview.publish(root)
            print("Published markets", digest, flush=True)
            return
        time.sleep(30)


if __name__ == "__main__":
    follow(Path(sys.argv[1]).resolve(strict=True))
