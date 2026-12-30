"""Build the hourly USDT path counts aligned with the current all-quote table.

For these three frozen inputs only the calendars of USDT markets changed.
Thus Q_old - U_old is the unchanged non-USDT contribution, including paths
where the asset is the quote. Subtract it from Q_current in signed arithmetic.
The resulting replay input needs neither previous cache at runtime.
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
from numpy.typing import NDArray

from scripts import research_sweep as run
from scripts.mr_inputs import SHARED_INPUTS, Row, canonical
from scripts.research_accounting_output import require

CACHE = SHARED_INPUTS / "mr-usdt-counts-rename-v1"
RECEIPTS = {
    "mr-usdt-listings-v1": "475e84ec928f0d677c5337ca28d57666b0a795e86cea0847a96118692ff383d0",
    "mr-eqb-listings-v1": "b520eb1dd0f20343c1b8e79005845cd3e8549ab0e498c942b22674248c708dc5",
    "mr-eqb-listings-rename-v1": "3a0c26c1f5e0c32d130af1750e7325155dc0d94e4da10aa0ec74a12e5648e0f5",
}
CURRENT = "mr-eqb-listings-rename-v1"
COUNTS_SHA256 = "8a854cd416df164edbb13e6630d7552c0c7ed168f0ae9f5e71231ee8a59581d0"
START_MS, HOURS, TRADE_COUNT = 1730419200000, 17520, 5212
HOUR = 3_600_000
FEATURE = struct.Struct("<8sIIQI4x")
HEADER = struct.Struct("<8sQQQ32s")
Counts = NDArray[np.int32]


def _receipt(name: str) -> Row:
    path = SHARED_INPUTS / name / "features-receipt.json"
    require(run.sha256(path) == RECEIPTS[name], "unverified listing features")
    return run.read_json(path)


def _common(plan: Row) -> Row:
    """Normalise only differences allowed between EQB revisions."""
    fields = dict(plan)
    events = fields.pop("delistings_v1")
    require(events["mode"] == "block_all", "wrong delisting policy")
    for key, rows in (
        ("trading", events["events"]),
        ("observed", fields.pop("observation_delistings_v1")),
    ):
        fields[key] = [row for row in rows if not row["id"].endswith("/USDT")]
    return fields


def _validate(usdt: Row, old: Row, current: Row) -> None:
    require(old["all_quote_listings_v1"] is True, "missing EQB policy")
    projected = dict(old)
    projected["usdt_listings_v1"] = projected.pop("all_quote_listings_v1")
    projected["sources"] = [s for s in old["sources"] if s["quote"] == "USDT"]
    projected["source_manifest_sha256"] = usdt["source_manifest_sha256"]
    require(projected == usdt, "old USDT and EQB inputs differ")
    require(_common(old) == _common(current), "non-USDT inputs changed")


def _read(name: str) -> tuple[Row, Counts]:
    """Stream and checksum each feature part once, extracting completed UTC hours."""
    directory = SHARED_INPUTS / name
    receipt = _receipt(name)
    plan = run.read_json(directory / "features.json")
    del plan["output_file"]
    require(
        hashlib.sha256(canonical(plan)).hexdigest() == receipt["plan_sha256"]
        and plan["bar_minutes"] == 15
        and plan["start_ms"] <= START_MS
        and plan["end_ms"] == START_MS + HOURS * HOUR,
        "incompatible listing plan",
    )
    step = HOUR // 4
    start = plan["start_ms"]
    counts = np.empty((TRADE_COUNT, HOURS), dtype=np.int32)
    for i, part in enumerate(receipt["parts"]):
        path = directory / ("features.bin" if not i else f"features.bin.part-{i}")
        require(part["path"] == str(path), "wrong feature part")
        with path.open("rb") as f:
            header = f.read(FEATURE.size)
            tag, size, width, frames, n = FEATURE.unpack(header)
            require(
                tag == b"GRSFTR01"
                and width == 40
                and n == TRADE_COUNT
                and 0 < size < 16 << 20
                and 0 < frames <= 4 * HOURS + 4 * 24 * 30,
                "invalid feature header",
            )
            raw = f.read(size)
            meta = json.loads(raw)
            end = start + frames * step
            require(
                meta["start_ms"] == start
                and meta["end_ms"] == end
                and meta["plan_sha256"] == receipt["plan_sha256"]
                and meta["sources"] == plan["sources"]
                and meta["bar_minutes"] == 15
                and start % step == 0
                and end <= plan["end_ms"],
                "feature chronology or plan mismatch",
            )
            for key in (
                "instrument_policy_sha256",
                "feature_contract",
                "trade_source_ids",
                "trade_asset_ids",
            ):
                require(plan.setdefault(key, meta[key]) == meta[key], "feature roster changed")
            digest = hashlib.sha256(header + raw)
            lo = max(0, (start - START_MS + HOUR - 1) // HOUR)
            hi = max(0, (end - START_MS + HOUR - 1) // HOUR)
            offset = (START_MS + lo * HOUR - start) // step
            for row in range(0, n, 32):
                rows = min(32, n - row)
                chunk = f.read(rows * width * frames)
                digest.update(chunk)
                values = np.frombuffer(chunk, "<u4").reshape(rows, frames, 10)
                counts[row : row + rows, lo:hi] = values[:, offset::4, 1]
            require(not f.read(1) and digest.hexdigest() == part["sha256"], "feature hash mismatch")
            start = end
    require(start == plan["end_ms"], "incomplete feature coverage")
    return plan, counts


def _derive(usdt: Counts, old: Counts, current: Counts) -> Counts:
    require(usdt.shape == old.shape == current.shape, "misaligned counts")
    require(
        int(usdt.min()) >= 0
        and int(old.max()) <= 10000
        and int(current.max()) <= 10000
        and int(current.min()) >= 0
        and bool(np.all(old >= usdt)),
        "invalid EQB path counts",
    )
    result = current - (old - usdt)
    require(int(result.min()) >= 0 and bool(np.all(result <= current)), "invalid USDT path counts")
    return result


def _header(plan: str) -> bytes:
    return HEADER.pack(b"GRIDPUS1", START_MS, HOURS, TRADE_COUNT, bytes.fromhex(plan))


def verify() -> Row:
    """Verify the published sidecar against the EQB revision used for replay."""
    path = CACHE / "counts.bin"
    rec = run.read_json(CACHE / "receipt.json")
    plan = _receipt(CURRENT)["plan_sha256"]
    with path.open("rb") as f:
        require(f.read(HEADER.size) == _header(plan), "listing count header mismatch")
    require(
        rec["schema"] == "grid-usdt-counts-v1"
        and rec["path"] == str(path)
        and rec["plan_sha256"] == plan
        and rec["inputs"] == RECEIPTS
        and rec["hours"] == HOURS
        and rec["start_ms"] == START_MS
        and rec["trade_count"] == TRADE_COUNT
        and rec["bytes"] == path.stat().st_size == HEADER.size + HOURS * TRADE_COUNT * 2
        and rec["sha256"] == COUNTS_SHA256 == run.sha256(path),
        "unverified USDT listing counts",
    )
    return rec


def build() -> Row:
    if CACHE.exists():
        return verify()
    with ThreadPoolExecutor(max_workers=3) as workers:
        (u, usdt), (q, old), (now, current) = workers.map(_read, RECEIPTS)
    _validate(u, q, now)
    counts = _derive(usdt, old, current)
    plan = _receipt(CURRENT)["plan_sha256"]
    with tempfile.TemporaryDirectory(dir=CACHE.parent, prefix=".counts-") as tmp:
        path = Path(tmp) / "counts.bin"
        with path.open("xb") as f:
            f.write(_header(plan))
            for i in range(0, HOURS, 256):
                f.write(counts[:, i : i + 256].T.astype("<u2").tobytes())
            f.flush()
            os.fchmod(f.fileno(), 0o400)
            os.fsync(f.fileno())
        receipt = dict(
            schema="grid-usdt-counts-v1",
            path=str(CACHE / path.name),
            plan_sha256=plan,
            sha256=run.sha256(path),
            bytes=path.stat().st_size,
            start_ms=START_MS,
            hours=HOURS,
            trade_count=TRADE_COUNT,
            inputs=RECEIPTS,
            changed_usdt=int(np.count_nonzero(counts != usdt)),
            additional_paths=int(np.count_nonzero(current > counts)),
            max_usdt=int(counts.max()),
            max_eqb=int(current.max()),
        )
        require(receipt["sha256"] == COUNTS_SHA256, "USDT counts differ from frozen study")
        run.write_json(Path(tmp) / "receipt.json", receipt)
        (Path(tmp) / "receipt.json").chmod(0o400)
        Path(tmp).rename(CACHE)
    return verify()


if __name__ == "__main__":
    print(json.dumps(build(), sort_keys=True))
