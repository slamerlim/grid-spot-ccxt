"""Measure local LIMIT closures on candle highs without replaying a different fill path."""

from __future__ import annotations

import gc
import hashlib
import json
import multiprocessing
import os
from array import array
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from fractions import Fraction
from importlib import import_module
from pathlib import Path
from typing import Any, NamedTuple

import msgpack  # type: ignore[import-untyped]
import numpy as np

from scripts.asset_candles import phase_prices
from scripts.portfolio_funding_tapes import UNIT, units
from scripts.realised_profit import SCALE
from scripts.research_accounting_output import require
from scripts.research_sweep_binary import FRAME_HEADER, MAX_FRAME_BYTES, engine_results
from scripts.results_accounting import verified
from scripts.results_viewer_jobs import _raw_frames
from scripts.stability_metrics import _scientific_hash

Row = dict[str, Any]
Amount = int | Fraction
MINUTE = 60_000
BATCH = 65_536
BAR = np.dtype([("ms", "<i8"), ("prices", "<f4", 4)])


@dataclass
class _Sales:
    count: int = 0
    net: Amount = 0
    profit: Amount = 0

    def add(self, net: Amount) -> None:
        self.count += 1
        self.net += net
        if net > 0:
            self.profit += net


class _Fill(NamedTuple):
    book: dict[str, _Sales]
    cid: str
    minute: int
    at: int
    phase: int
    kind: str
    limit: Amount
    mark: Amount
    tick: Amount
    net: Amount


def _classify(
    source: Row,
    fills: list[_Fill],
    verified_at: int,
    key: str,
    wick_sells: dict[str, set[tuple[int, str]]],
    wick_buys: Counter[str] | None = None,
    reversals: Counter[str] | None = None,
    *,
    order: str = "OHLC",
    anomalies: dict[int, Row] | None = None,
) -> None:
    """One read-only mapping per market fragment, even for mixed strategy batches."""
    path = Path(source["path"])
    with path.open("rb") as stream:
        # The just-finished replay verified SHA-256 on every original byte.
        # Reject subsequent writes or replacements instead of hashing all
        # archive files a second time for every strategy packet.
        before = os.fstat(stream.fileno())
        require(
            not path.is_symlink()
            and max(before.st_mtime_ns, before.st_ctime_ns) <= verified_at
            and before.st_size == BAR.itemsize * source["records"],
            f"changed wick source {path}",
        )
        bars = np.memmap(stream, dtype=BAR, mode="r")
        minutes = np.fromiter((s.minute for s in fills), dtype="<i8", count=len(fills))
        indices = bars["ms"].searchsorted(minutes)
        require(
            int(indices.max()) < len(bars) and np.array_equal(bars["ms"][indices], minutes),
            f"missing wick minute in {path}",
        )
        prices = bars["prices"][indices]
        # Verify against the actual mapped data independently of the chart
        # index. Advanced indexing above created a private copy for this batch.
        if anomalies:
            for minute, event in anomalies.items():
                matches = minutes == minute
                if not matches.any():
                    continue
                i = event["index"]
                require(
                    0 < i < len(bars)
                    and (indices[matches] == i).all()
                    and bars[i].tobytes().hex() == event["raw"]
                    and int.from_bytes(bars[i - 1].tobytes()[-4:], "little")
                    == event["previous_bits"],
                    "wick price exception disagrees with archive",
                )
                prices[matches] = phase_prices(
                    bars[i]["prices"].tolist(), event["phases"], event["previous_bits"], order
                )
        del bars
        after = path.stat()
        require(
            os.path.samestat(before, after) and before.st_ctime_ns == after.st_ctime_ns,
            f"wick source changed during read {path}",
        )

    buys: set[tuple[str, int]] = set()
    for fill, bar in zip(fills, prices.tolist(), strict=True):
        # Binary32 -> Python float is exact. Compare integer ratios to avoid
        # rounding the order price to a floating-point candle or vice versa.
        n, d = bar[fill.phase].as_integer_ratio()
        require(n * fill.tick == fill.mark * d, "candle disagrees with fill mark")
        opening, _, _, close = bar
        if fill.kind == "grid" and fill.phase == 2:
            n, d = min(opening, close).as_integer_ratio()
            if n * UNIT >= fill.limit * d:
                if fill.cid in wick_sells:
                    # Only archived executions capped a lower wick at one order.
                    ident = (fill.cid, fill.minute)
                    require(ident not in buys, "multiple wick BUYs on one pair")
                    buys.add(ident)
                if wick_buys is not None:
                    wick_buys[fill.cid] += 1
                # Ex-post diagnostic only. The ranking never sees this close.
                if reversals is not None and 100 * bar[2] < 97 * opening <= 100 * close:
                    reversals[fill.cid] += 1
        if fill.phase != 1 or fill.kind in ("seed", "grid"):
            continue
        n, d = close.as_integer_ratio()
        if n * UNIT <= fill.limit * d:
            n, d = opening.as_integer_ratio()
            group = "wick" if n * UNIT <= fill.limit * d else "high_open_above"
            if fill.kind == "individual":
                fill.book[group].add(fill.net)
            if group == "wick" and fill.cid in wick_sells:
                capped = wick_sells[fill.cid]
                require((fill.at, key) not in capped, "multiple wick SELLs on one pair")
                capped.add((fill.at, key))


def _checked_input(series: Path, plan: Row, summary: Row) -> int:
    order = summary["intraminute_order_v1"]
    descriptor = summary["portfolio_phases_v1"]
    require(
        not series.is_symlink()
        and summary["audit"]["source_sha256_verified"] is True
        and summary["plan_sha256"] == _scientific_hash(plan)
        and order in ("OHLC", "OLHC")
        and order == plan.get("intraminute_order_v1", "OHLC")
        and descriptor["file"] == series.name
        and descriptor["bytes"] == series.stat().st_size,
        "unverified wick input",
    )
    return (series.parent / "summary.json").stat().st_mtime_ns


def audit_wicks(
    folder: Path,
    plan: Row,
    summary: Row,
    *,
    wick_sells: dict[str, set[tuple[int, str]]] | None = None,
    count_buys: bool = False,
    count_reversals: bool = False,
    equity_results: dict[str, Row] | None = None,
) -> dict[str, Row]:
    """Audit the fresh uncompressed packet. PnL is signed USDT after both fees."""
    engine = folder / "engine"
    order = summary["intraminute_order_v1"]
    descriptor = summary["portfolio_phases_v1"]
    series = verified(engine / "series.bin", descriptor["sha256"])
    verified_at = _checked_input(series, plan, summary)
    require(not wick_sells, "stale wick proof")
    if equity_results is None:
        events = _raw_frames(series)
    else:
        from scripts.run_equity_tp import audited_phases

        events = audited_phases(folder, plan, summary, equity_results)
    return _attribute(
        plan,
        order,
        verified_at,
        events,
        engine_results(engine, summary),
        wick_sells,
        count_buys=count_buys,
        count_reversals=count_reversals,
    )


def _attribute(
    plan: Row,
    order: str,
    verified_at: int,
    events: Iterable[Row],
    frames: Iterable[Row],
    wick_sells: dict[str, set[tuple[int, str]]] | None,
    *,
    count_buys: bool,
    count_reversals: bool,
    ledger: Any = None,
) -> dict[str, Row]:
    deferred: list[Row] = []
    phases = ["OHLC".index(phase) for phase in order]
    sources = {s["id"]: s for s in plan["sources"]}
    anomalies: dict[str, dict[int, Row]] = defaultdict(dict)
    if "price_anomalies_v1" in plan:
        from scripts.price_anomalies import validate

        calendar = plan["price_anomalies_v1"]
        validate(calendar)
        for item in calendar["events"]:
            key, minute = item["id"], item["at_ms"]
            require(
                key in sources
                and sources[key]["sha256"] == item["sha256"]
                and minute not in anomalies[key],
                "unbound wick price exception",
            )
            anomalies[key][minute] = item
    groups: tuple[str, ...] = ("all", "local", "high", "wick", "high_open_above")
    exits: dict[str, list[tuple[int, int]]] = defaultdict(list)
    if plan.get("delisting_exit_v1"):
        require(plan["delistings_v1"]["mode"] == "block_all", "wrong delisting policy")
        for event in plan["delistings_v1"]["events"]:
            exits[event["id"]].append((event["block_ms"], event["stop_ms"]))
        groups += ("delisting",)
    books = {c["id"]: {k: _Sales() for k in groups} for c in plan["configurations"]}
    pending: dict[tuple[str, bool], list[_Fill]] = defaultdict(list)
    if wick_sells is None:
        wick_sells = {}
    buy_oc: set[str] = set()
    sell_oc: set[str] = set()
    wick_buys: Counter[str] | None = Counter() if count_buys else None
    reversals: Counter[str] | None = Counter() if count_reversals else None
    delayed = {
        c["id"]
        for c in plan["configurations"]
        if c.get("portfolio_selection_v1", {}).get("first_buy_confirm_reviews") == 2
    }
    # A legacy plan can also be replayed by the full-fill engine. The verified
    # result, not the input switch, records which execution rules were used.
    totals: dict[str, Row] = {}
    splits = {
        c["id"]: c.get("mr_v1", {}).get("listing_study_v1", {}).get("split_v1")
        for c in plan["configurations"]
    }
    for frame in frames:
        cid = frame["id"]
        require(cid in books and cid not in totals, "wrong wick result owner")
        totals[cid] = frame["performance"]["total"]["overall"]
        policy = frame.get("mr_v1", {})
        require(
            splits[cid] == policy.get("listing_study_v1", {}).get("split_v1")
            and not (splits[cid] is not None and policy.get("wick_minimum")),
            "split grid must match the full-fill receipt",
        )
        if frame.get("mr_v1", {}).get("wick_minimum") is True:
            wick_sells.setdefault(cid, set())
        else:
            require(cid not in wick_sells, "unexpected wick proof for full fills")
    for cfg in plan["configurations"]:
        policy = cfg.get("mr_v1", {})
        if cfg["id"] in wick_sells:
            require(policy.get("wick_minimum") is True, "unexpected wick cap")
        if policy.get("open_close_only") or policy.get("buy_open_close_only"):
            buy_oc.add(cfg["id"])
        if policy.get("open_close_only") or policy.get("sell_open_close_only"):
            sell_oc.add(cfg["id"])
    queued = 0

    def flush() -> None:
        for (key, tail), sales in pending.items():
            source = sources[key]
            _classify(
                source["tail_v1"] if tail else source,
                sales,
                verified_at,
                key,
                wick_sells,
                wick_buys,
                reversals,
                order=order,
                anomalies=anomalies.get(key) if not tail else None,
            )
        pending.clear()
        if ledger is not None:
            # Establish the wick proof before the FIFO verifier consumes each SELL.
            for row in deferred:
                ledger.feed(row)
            deferred.clear()

    for event in events:
        if ledger is not None:
            if len(deferred) >= BATCH:
                flush()
                queued = 0
            deferred.append(event)
        if event["kind"] != "portfolio_phase_v1":
            continue
        cid = event["config_id"]
        capped = cid in wick_sells
        book = books[cid]
        at = event["at"]
        if cid in delayed and event["fills"]:
            require(
                at >= plan["start_ms"] + plan["selection_review_minutes"] * MINUTE,
                "fill before second portfolio review",
            )
            delayed.remove(cid)
        offset = at % MINUTE
        restrict_buy, restrict_sell = cid in buy_oc, cid in sell_oc
        # Both scenario clocks use O at +0s and C at +3s. A TP decision at
        # another phase does not authorize an execution there.
        require(offset in (0, 1000, 2000, 3000), "wrong fill phase")
        phase = phases[offset // 1000]
        minute = at - offset
        for (key, buy, price, movement), obs in zip(event["fills"], event["audit"], strict=True):
            oc = restrict_buy if buy else restrict_sell
            exception = anomalies[key].get(minute) if key in anomalies else None
            if exception is not None:
                require("OHLC"[phase] not in exception["phases"], "fill on ignored price phase")
            check_all = capped or oc or count_buys or exception is not None
            if buy is True and not check_all:
                continue
            limit, tick = units(price), units(obs[2])
            mark = units(obs[1])
            if oc:
                require(offset in (0, 3000), "wrong fill phase")
                require(
                    obs[0] == "grid" and mark * UNIT < limit * tick
                    if buy
                    else mark * UNIT > limit * tick,
                    "uncrossed Open/Close LIMIT",
                )
            net: Amount = 0
            if buy is not True:
                proceeds = limit * tick * int(obs[3])
                released = -units(movement) * UNIT
                require(buy is False and proceeds > 0 and released > 0, "invalid audited SELL")
                net = 499 * proceeds - 501 * released
                book["all"].add(net)
                if obs[0] == "delisting":
                    require(
                        any(block <= at < stop for block, stop in exits.get(key, ()))
                        and mark * UNIT > limit * tick,
                        "invalid delisting SELL time or price",
                    )
                    book["delisting"].add(net)
                elif obs[0] not in ("venue", "global"):
                    # A partial FIFO fill can realize a loss within a profitable basket.
                    require(obs[0] == "individual" and (capped or net > 0), "unexpected local SELL")
                    book["local"].add(net)
                    if phase == 1:
                        require(mark * UNIT > limit * tick, "uncrossed local SELL")
                        book["high"].add(net)
                if not check_all and (phase != 1 or obs[0] != "individual"):
                    continue
            tail = sources[key].get("tail_v1")
            pending[key, tail is not None and minute >= tail["first_ms"]].append(
                _Fill(book, cid, minute, at, phase, obs[0], limit, mark, tick, net)
            )
            queued += 1
        # Keep a phase intact, so a second wick BUY cannot cross a batch boundary.
        if queued >= BATCH:
            flush()
            queued = 0
    flush()

    result: dict[str, Row] = {}
    for cid, stats in totals.items():
        book = books.pop(cid)
        total = book.pop("all")
        require(
            total.count == stats["sell_count"]
            and Fraction(total.profit, SCALE) == Fraction(stats["net_profit_closed"])
            and Fraction(total.net, SCALE)
            == Fraction(stats["net_profit_closed"]) - Fraction(stats["net_loss_closed"]),
            f"wick audit does not reconcile with {cid} closures",
        )
        row: Row = {}
        if wick_buys is not None:
            require(wick_buys[cid] <= stats["buy_count"], "unverified shadow BUY count")
            row["wick_buys"] = wick_buys[cid]
            if reversals is not None:
                row["wick_reversals"] = reversals[cid]
        for name, sales in book.items():
            row[name + "_sells"] = sales.count
            row[name + "_pnl"] = str(Fraction(sales.net, SCALE))
            if cid in wick_sells or count_buys:
                row[name + "_profit"] = str(Fraction(sales.profit, SCALE))
        result[cid] = row
    require(not books, "missing wick result")
    return result


def audit_worker_count(root: Path, study: Row, configurations: int) -> int:
    """Share available cores across pending minute packets, up to one owner per strategy."""
    if not study.get("minute_balances_v1"):
        return 1
    pending = sum(not (root / "runs" / name / "audit.json").is_file() for name in study["plans"])
    cores = min(32, len(os.sched_getaffinity(0)))
    return max(1, min(configurations, 8, cores // max(1, pending)))


def _partition_events(path: Path, offsets: array[int], cid: str) -> Iterator[Row]:
    """Read only this configuration's frames from the packet, in their original order."""
    with path.open("rb") as stream:
        for at in offsets:
            stream.seek(at)
            header = stream.read(FRAME_HEADER.size)
            require(len(header) == FRAME_HEADER.size, "truncated audit frame")
            length, digest = FRAME_HEADER.unpack(header)
            require(0 < length <= MAX_FRAME_BYTES, "invalid audit frame length")
            payload = stream.read(length)
            require(
                len(payload) == length and hashlib.sha256(payload).digest() == digest,
                "changed audit frame",
            )
            event = msgpack.unpackb(payload, raw=False, strict_map_key=True)
            require(
                isinstance(event, dict) and event["config_id"] == cid, "wrong audit frame owner"
            )
            yield event


def _audit_partition(
    folder: Path,
    offsets: array[int],
    meta: Any,
    summary: Row,
    frame: Row,
    verified_at: int,
    count_buys: bool,
    count_reversals: bool,
) -> tuple[Row, Row, Row]:
    """Exactly one owner for the configuration, including cross-day FIFO and fees."""
    from scripts.delist_audit import ledger_type
    from scripts.market_rules_audit import verified_terms
    from scripts.run_equity_tp import checked_events

    plan = json.loads((folder / "plan.json").read_bytes())
    require(summary["plan_sha256"] == _scientific_hash(plan), "changed worker plan")
    cid = frame["id"]
    caps: dict[str, set[tuple[int, str]]] = {}
    if frame.get("mr_v1", {}).get("wick_minimum") is True:
        caps[cid] = set()
    ledger = ledger_type(folder, verified_terms(folder, caps, frame=frame))(meta, cid)
    plan["configurations"] = [c for c in plan["configurations"] if c["id"] == cid]
    equity: dict[str, Row] = {}
    stream = _partition_events(folder / "engine/series.bin", offsets, cid)
    events = checked_events(plan, summary, equity, stream, [frame], all_events=True)
    wicks = _attribute(
        plan,
        summary["intraminute_order_v1"],
        verified_at,
        events,
        [frame],
        caps,
        count_buys=count_buys,
        count_reversals=count_reversals,
        ledger=ledger,
    )
    return ledger.finish(frame), equity[cid], wicks[cid]


def audit_funded(
    folder: Path,
    plan: Row,
    summary: Row,
    *,
    workers: int,
    count_buys: bool,
    count_reversals: bool,
) -> tuple[list[Row], dict[str, Row], dict[str, Row]]:
    """Index the immutable verifier's checked tape once, then split by FIFO owner."""
    from concurrent.futures import ProcessPoolExecutor

    from scripts.funding_audit import check_funded, verify

    require(1 <= workers <= 8, "invalid audit concurrency")
    equity: dict[str, Row] = {}
    if workers == 1:
        proof: dict[str, set[tuple[int, str]]] = {}
        marks = audit_wicks(
            folder,
            plan,
            summary,
            wick_sells=proof,
            equity_results=equity,
            count_buys=count_buys,
            count_reversals=count_reversals,
        )
        return verify(folder, wick_sells=proof), equity, marks

    vp = import_module("verify_packets")
    engine = folder / "engine"
    descriptor = summary["portfolio_phases_v1"]
    path = engine / "series.bin"
    before = path.stat()
    stamp = _checked_input(path, plan, summary)
    require(
        json.loads((engine / "summary.json").read_bytes()) == summary,
        "changed packet summary",
    )
    ids = [c["id"] for c in plan["configurations"]]
    offset = 0
    # The verifier checks the packet SHA, each frame, roster and strategy terms.
    # Retain only eight bytes per checked frame, never a copy of the tape.
    with path.open("rb") as source:

        class _Index:
            def __init__(self, meta: Any, cid: str) -> None:
                require(meta.sha == descriptor["sha256"], "unverified tape digest")
                self.meta = meta
                self.offsets = array("Q")
                self.cid = cid

            def feed(self, event: Row) -> None:
                nonlocal offset
                source.seek(offset)
                length, _ = FRAME_HEADER.unpack(source.read(FRAME_HEADER.size))
                self.offsets.append(offset)
                offset += FRAME_HEADER.size + length

            def finish(self, frame: Row) -> tuple[array[int], Any, Row]:
                require(
                    frame["id"] == self.cid and offset == before.st_size,
                    "incomplete packet frame index",
                )
                return self.offsets, self.meta, frame

        jobs = vp.verify(folder, ledger_type=_Index)

    results = {}
    wicks = {}
    # These disposable workers stream acyclic MsgPack rows. Refcounts release
    # every batch, so a cyclic GC scan of all in-flight rows only adds overhead.
    with ProcessPoolExecutor(
        max_workers=workers, mp_context=multiprocessing.get_context("spawn"), initializer=gc.disable
    ) as pool:
        futures = [
            pool.submit(
                _audit_partition,
                folder,
                offsets,
                meta,
                summary,
                frame,
                stamp,
                count_buys,
                count_reversals,
            )
            for offsets, meta, frame in sorted(jobs, key=lambda item: len(item[0]), reverse=True)
        ]
        for job in futures:
            row, extra, mark = job.result()
            cid = row["config_id"]
            results[cid] = row
            equity[cid] = extra
            wicks[cid] = mark
    after = path.stat()
    require(
        os.path.samestat(before, after) and before.st_ctime_ns == after.st_ctime_ns,
        "audit tape changed",
    )
    require(results.keys() == set(ids), "audit roster mismatch")
    return (
        check_funded([results[c] for c in ids]),
        {c: equity[c] for c in ids},
        {c: wicks[c] for c in ids},
    )
