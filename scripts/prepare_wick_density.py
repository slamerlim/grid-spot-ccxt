"""Build the read-only GRIDDEN1 or GRIDSHD1 hourly table for both replay windows.

Rows follow trade_source_ids. The density byte counts neither partial hours nor invented
candles: it flags at least 30 distinct wick minutes in [hour i - 24h, hour i).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import multiprocessing
import os
import stat
import struct
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np

from scripts.research_accounting_output import require
from scripts.results_accounting import DAY, HOUR

ROOT = Path("/opt/grid-runs/shared-research-inputs")
TEMPLATE = ROOT / "p12-buy-only-v1/templates/24-ohlc-either.json"
DEST = ROOT / "mr-usdt-density-v1"
MAGIC = b"GRIDDEN1"
SHADOW_DEST = ROOT / "mr-usdt-shadow-v1"
SHADOW_LIMITS = dict(days=60, minutes_at_least=5, wick_pct_strict=10, body_pct_max=1, trend_days=7)
CANDLE = np.dtype([("t", "<i8"), ("prices", "<f4", 4)])
Row = dict[str, Any]


def density(raw: bytes, resets: list[int], start: int, end: int, *, shadows: bool = False) -> bytes:
    """Strict distance from the candle body. A two-sided wick counts once."""
    bars = np.frombuffer(raw, dtype=CANDLE)
    t = bars["t"]
    o, h, low, c = bars["prices"].T
    require(
        bool(
            len(t)
            and t[0] > 0
            and not np.any(t % 60_000)
            and np.all(t[1:] > t[:-1])
            and np.all(np.isfinite(h))
            and np.all(low > 0)
            and np.all(low <= np.minimum(o, c))
            and np.all(np.maximum(o, c) <= h)
        ),
        "invalid source minute or OHLC",
    )
    hours = np.arange(start, end, HOUR, dtype=np.int64)
    since = hours - (60 if shadows else 1) * DAY
    if resets:
        boundaries = np.array([0, *sorted(resets)], dtype=np.int64)
        previous = boundaries[np.searchsorted(boundaries, hours, side="right") - 1]
        since = np.maximum(since, previous)
    a, b = np.searchsorted(t, [since[0], end])
    # Integer products in binary64 preserve the exact input float32 values.
    o, h, low, c = bars["prices"][a:b].astype(np.float64).T
    t = t[a:b]
    upper = 10 * h > 11 * np.maximum(o, c)
    lower = 10 * low < 9 * np.minimum(o, c)

    def count(mask: np.ndarray) -> np.ndarray:
        hits = t[mask]
        return np.searchsorted(hits, hours) - np.searchsorted(hits, since)

    if not shadows:
        return (count(upper | lower) >= 30).astype(np.uint8).tobytes()
    # Two independent counts. Three upper plus two lower do not make five.
    small = 100 * np.abs(c - o) <= o
    flags = (count(small & upper) >= 5).astype(np.uint8)
    flags |= (count(small & lower) >= 5).astype(np.uint8) << 1
    if len(t):
        # Only the first and last nonempty completed quarters before the decision.
        bucket = t // (HOUR // 4)
        last = np.r_[bucket[:-1] != bucket[1:], True]
        tq, cq = t[last], c[last]
        left = np.searchsorted(tq, np.maximum(since, hours - 7 * DAY))
        right = np.searchsorted(tq, hours)
        ok = right - left >= 2
        flags[ok] |= (cq[right[ok] - 1] < cq[left[ok]]).astype(np.uint8) << 2
    return flags.tobytes()


def _read(source: Row, resets: list[int], start: int, end: int, shadows: bool = False) -> bytes:
    path = Path(source["path"])
    require("tail_v1" not in source and path.is_absolute(), "expected a complete source file")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as f:
        before = os.fstat(f.fileno())
        require(
            stat.S_ISREG(before.st_mode)
            and 0 < before.st_size == source["records"] * 24 == source["bytes"] <= 128 * 2**20,
            f"unexpected candle size: {path}",
        )
        raw = f.read(before.st_size)
        after = path.lstat()
        require(
            os.path.samestat(before, after)
            and before.st_ctime_ns == after.st_ctime_ns
            and hashlib.sha256(raw).hexdigest() == source["sha256"]
            and struct.unpack_from("<q", raw)[0] == source["first_ms"]
            and struct.unpack_from("<q", raw, -24)[0] == source["last_ms"],
            f"candle identity mismatch: {path}",
        )
    return density(raw, resets, start, end, shadows=shadows)


def _features(plan: Row) -> Row:
    part = plan["selection_features"]["parts"][0]
    with Path(part["path"]).open("rb") as f:
        magic, size = struct.unpack_from("<8sI", f.read(32))
        require(magic == b"GRSFTR01" and size <= 32 * 2**20, "invalid feature header")
        meta: Row = json.loads(f.read(size))
        f.seek(0)
        require(
            hashlib.file_digest(f, "sha256").hexdigest() == part["sha256"]
            and meta["plan_sha256"] == part["plan_sha256"]
            and meta["asset_identity_v1"] == plan["asset_identity_v1"]
            and meta["token_units_v1"] == plan["token_units_v1"],
            "different selection features or calendar",
        )
    return meta


def _resets(meta: Row, sources: list[Row]) -> dict[str, list[int]]:
    ids = [s["id"] for s in sources]
    require(
        ids == meta["trade_source_ids"]
        and len(set(ids)) == len(ids)
        and all(x.splitlines() == [x] for x in ids),
        "different market order",
    )
    manifest = {s["id"]: s for s in meta["sources"] if s["trade"]}
    for source in sources:
        entry = manifest[source["id"]]
        require(
            all(entry[k] == source[k] for k in ("sha256", "path", "records")),
            "different market binding",
        )
    # Match the three epoch sources in cpp/backtest/sweep_abn.inc, Layout.
    resets: dict[str, list[int]] = {market: [] for market in ids}
    for key in ("ticker_resets_v1", "token_units_v1", "asset_identity_v1"):
        for event in meta[key]:
            market = event.get("id") or f"{event['venue']}:{event['ticker']}/USDT"
            if "sha256" in event:
                require(event["sha256"] == manifest[market]["sha256"], "unbound reset")
            require(event["at_ms"] > 0 and event["at_ms"] % 60_000 == 0, "invalid reset")
            resets[market].append(event["at_ms"])
    return resets


def _save(path: Path, data: bytes | bytearray) -> None:
    with path.open("xb") as f:
        f.write(data)
        f.flush()
        os.fchmod(f.fileno(), 0o444)
        os.fsync(f.fileno())


def prepare(template: Path, dest: Path, workers: int, *, shadows: bool = False) -> Row:
    require(1 <= workers <= (32 if shadows else 10), "invalid worker count")
    require(not dest.exists() and not dest.is_symlink(), "use a new input revision")
    generator = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    content = template.read_bytes()
    plan = json.loads(content)
    start, end = plan["start_ms"], plan["end_ms"]
    require(start % HOUR == end % HOUR == 0 and start < end, "invalid study range")
    sources = plan["sources"]
    meta = _features(plan)
    resets = _resets(meta, sources)
    ids = meta["trade_source_ids"]
    order = hashlib.sha256("".join(s + "\n" for s in ids).encode()).hexdigest()
    data = bytearray((b"GRIDSHD1" if shadows else MAGIC) + order.encode("ascii"))
    hours = (end - start) // HOUR
    with ProcessPoolExecutor(workers, mp_context=multiprocessing.get_context("spawn")) as pool:
        futures = [pool.submit(_read, s, resets[s["id"]], start, end, shadows) for s in sources]
        for i, future in enumerate(futures, 1):
            data.extend(future.result())
            if i % 500 == 0:
                print(i, "/", len(ids), flush=True)
    require(len(data) == 72 + len(ids) * hours, "invalid output size")
    path = dest / ("shadow_flags.bin" if shadows else "wick_density.bin")
    receipt = {
        "schema": "grid-shadow-flags-v1" if shadows else "grid-wick-density-v1",
        "path": str(path),
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
        "start_ms": start,
        "end_ms": end,
        "hour_count": hours,
        "trade_count": len(ids),
        "trade_source_ids": ids,
        "market_order_sha256": order,
        "source_manifest_sha256": meta["source_manifest_sha256"],
        "feature_plan_sha256": meta["plan_sha256"],
        "template_sha256": hashlib.sha256(content).hexdigest(),
        "generator_sha256": generator,
        "thresholds": SHADOW_LIMITS
        if shadows
        else {"hours": 24, "minutes_at_least": 30, "wick_pct_strict": 10},
        "scanned_records": sum(s["records"] for s in sources),
        "flagged_hours": len(data) - 72 - data.count(0, 72),
    }
    if shadows:
        values = np.frombuffer(data, dtype=np.uint8, offset=72)
        receipt["flag_hours"] = [int(np.count_nonzero(values & bit)) for bit in (1, 2, 4)]
    dest.mkdir(mode=0o700)
    _save(path, data)
    with path.open("rb") as f:
        require(hashlib.file_digest(f, "sha256").hexdigest() == receipt["sha256"], "write error")
    _save(dest / "receipt.json", (json.dumps(receipt, sort_keys=True) + "\n").encode())
    return receipt


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--template", type=Path, default=TEMPLATE)
    parser.add_argument("--dest", type=Path)
    parser.add_argument("--shadows", action="store_true")
    parser.add_argument("--workers", type=int, default=10)
    args = parser.parse_args()
    target = args.dest or (SHADOW_DEST if args.shadows else DEST)
    result = prepare(args.template, target, args.workers, shadows=args.shadows)
    print(result["path"], result["sha256"], result["flagged_hours"])
