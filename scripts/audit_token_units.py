"""Read-only survey of price discontinuities. Never applies a unit conversion.

python -m scripts.audit_token_units --root /opt/datasets/crypto_1m \
  --plan /path/to/plan.json --output /opt/grid-runs/new-unit-audit --workers 12

The plan identifies the subset used in replay. All binaries are scanned even
when outside that plan. The scan makes no assumption about a token's name.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np

from scripts.module1_selection.audit import MAX_TIMESTAMP, MINUTE, RECORD, identity, write_json

Row = dict[str, Any]
DTYPE = np.dtype(
    [("ms", "<i8"), ("open", "<f4"), ("high", "<f4"), ("low", "<f4"), ("close", "<f4")]
)
THRESHOLD = 1.5
FACTORS = tuple(i * 10**k for k in range(13) for i in (1, 2, 3, 4, 5) if i * 10**k > 1)


def _inventory(root: Path) -> dict[str, tuple[int, ...]]:
    files = {}
    for path in sorted(root.glob("*.bin")):
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_size == 0
            or info.st_size % RECORD.size
            or len(path.stem.split("_")) != 3
        ):
            raise ValueError(f"Invalid OHLC source: {path}")
        files[path.name] = identity(info)
    if not files:
        raise ValueError("No OHLC sources")
    return files


def _scan(
    path: Path, expected: tuple[int, ...], selected: bool, block_rows: int = 131_072
) -> tuple[Row, list[Row]]:
    """Retain the previous 24 bytes across blocks, never across distinct pairs."""
    venue, quote, base = path.stem.split("_")
    key = dict(file=path.name, id=f"{venue}:{base}/{quote}", in_plan=selected)
    events: list[Row] = []
    sha = hashlib.sha256()
    previous = b""
    gaps = invalid = wicks = 0
    first = last = None
    with path.open("rb") as src:
        if identity(os.fstat(src.fileno())) != expected:
            raise ValueError(f"Source changed: {path}")
        while block := src.read(RECORD.size * block_rows):
            sha.update(block)
            rows = np.frombuffer(previous + block, dtype=DTYPE)
            ts, o, h, low, c = (rows[k] for k in ("ms", "open", "high", "low", "close"))
            offset = int(bool(previous))
            if first is None:
                first = int(ts[0])
            last = int(ts[-1])
            if (
                (ts <= 0).any()
                or (ts > MAX_TIMESTAMP).any()
                or (ts % MINUTE).any()
                or (ts[1:] <= ts[:-1]).any()
            ):
                raise ValueError(f"Invalid chronology: {path}")
            gaps += int(np.count_nonzero(ts[1:] - ts[:-1] > MINUTE))
            valid = np.isfinite(h) & (low > 0) & (low <= o) & (low <= c) & (o <= h) & (c <= h)
            invalid += int(np.count_nonzero(~valid[offset:]))
            # Wick-only noise is reported separately. A copied open could hide
            # a discontinuity, so also compare consecutive closes.
            with np.errstate(over="ignore", invalid="ignore"):
                wicks += int(np.count_nonzero((valid & (h >= low * THRESHOLD))[offset:]))
                before = c[:-1]
                boundary = (o[1:] >= before * THRESHOLD) | (before >= o[1:] * THRESHOLD)
                moved = (c[1:] >= before * THRESHOLD) | (before >= c[1:] * THRESHOLD)
            for j in np.flatnonzero((boundary | moved) & valid[:-1] & valid[1:]):
                i = j + 1
                ratio = float(o[i] if boundary[j] else c[i]) / float(c[j])
                size = max(ratio, 1 / ratio)
                nearest = min(FACTORS, key=lambda f: max(f / size, size / f))
                events.append(
                    dict(
                        **key,
                        before_ms=int(ts[j]),
                        after_ms=int(ts[i]),
                        missing_minutes=int(ts[i] - ts[j]) // MINUTE - 1,
                        prev_close=float(c[j]),
                        next_open=float(o[i]),
                        next_close=float(c[i]),
                        kind="close_open" if boundary[j] else "close_close",
                        ratio=ratio,
                        direction="up" if ratio > 1 else "down",
                        factor=nearest if 0.8 <= size / nearest <= 1.25 else None,
                        status="unconfirmed",
                    )
                )
            previous = block[-RECORD.size :]
        if src.tell() != expected[2] or identity(os.fstat(src.fileno())) != expected:
            raise ValueError(f"Source changed: {path}")
    return (
        dict(
            **key,
            venue=venue,
            quote=quote,
            bytes=expected[2],
            sha256=sha.hexdigest(),
            records=expected[2] // RECORD.size,
            first_ms=first,
            last_ms=last,
            invalid_rows=invalid,
            wide_bars=wicks,
            gaps=gaps,
            candidates=len(events),
        ),
        events,
    )


def _digest(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def survey(root: Path, plan: Path, output: Path, workers: int) -> Row:
    start = time.monotonic()
    root = root.resolve(strict=True)
    if output.resolve().is_relative_to(root) or output.resolve().is_relative_to("/opt/datasets"):
        raise ValueError("Audit output must be outside the dataset")
    if not 1 <= workers <= 32:
        raise ValueError("Expected 1 to 32 workers")
    plan_bytes = plan.read_bytes()
    sources = json.loads(plan_bytes)["sources"]
    roster = _inventory(root)
    hashes = {Path(s["path"]): s["sha256"] for s in sources}
    paths = [root / name for name in roster]
    if not hashes or len(hashes) != len(sources) or not hashes.keys() <= set(paths):
        raise ValueError("Invalid or missing plan source")
    output.mkdir(parents=True, exist_ok=False)
    counts: dict[str, Counter[str]] = {}
    with (
        (output / "sources.jsonl").open("x", encoding="utf-8") as inventory,
        (output / "candidates.jsonl").open("x", encoding="utf-8") as candidates,
        ProcessPoolExecutor(max_workers=workers) as pool,
    ):
        results = pool.map(_scan, paths, roster.values(), (p in hashes for p in paths))
        for path, (source, events) in zip(paths, results, strict=True):
            if path in hashes and source["sha256"] != hashes[path]:
                raise ValueError(f"Plan hash mismatch: {path}")
            for key in ("all", source["venue"], "in_plan" if path in hashes else "outside_plan"):
                counter = counts.setdefault(key, Counter())
                counter["files"] += 1
                counter["usdt"] += source["quote"] == "USDT"
                counter["flagged_files"] += bool(events)
                for field in (
                    "records",
                    "bytes",
                    "candidates",
                    "gaps",
                    "wide_bars",
                    "invalid_rows",
                ):
                    counter[field] += source[field]
            print(json.dumps(source, allow_nan=False), file=inventory)
            for e in events:
                print(json.dumps(e, allow_nan=False), file=candidates)
    if roster != _inventory(root) or plan_bytes != plan.read_bytes():
        raise ValueError("Input changed during audit")
    summary = dict(
        schema="grid-unit-screen-v1",
        status="scanned_only",
        root=str(root),
        plan_sha256=hashlib.sha256(plan_bytes).hexdigest(),
        script_sha256=_digest(Path(__file__)),
        min_symmetric_ratio=THRESHOLD,
        factor_hints=FACTORS,
        factor_relative_range=[0.8, 1.25],
        note="Suspects only. Independently verify each effective time and factor.",
        totals=counts,
        files={name: _digest(output / name) for name in ("sources.jsonl", "candidates.jsonl")},
        workers=workers,
        seconds=time.monotonic() - start,
    )
    write_json(output / "summary.json", summary)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("root", "output", "plan"):
        parser.add_argument("--" + arg, type=Path, required=True)
    parser.add_argument("--workers", type=int, default=12)
    args = parser.parse_args()
    print(json.dumps(survey(args.root, args.plan, args.output, args.workers), indent=2))
