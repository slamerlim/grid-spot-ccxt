"""Hourly inputs of P12 protected reviews, shared by all cards in a study.

The engine chooses markets and freezes each grid separately. No assignment,
position or live order can be inferred from these observations.
"""

from __future__ import annotations

import hashlib
import json
import struct
import tempfile
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa  # type: ignore[import-untyped]

from grid.instruments import INSTRUMENT_POLICY_SHA256, instrument_exclusion
from scripts import minute_series as ms
from scripts.prepare_wick_density import _resets
from scripts.research_accounting_output import require
from scripts.results_accounting import HOUR, verified

Row = dict[str, Any]
Series = dict[str, tuple[str, list[int], list[float | None]]]
FORMAT = "grid-p12-protected-v1"
INDEX = "features.msgpack.zst"
TAPE = "features.bin.zst"
# GRSFTR01 stores four observations per hour. The P12 review reads the first.
BASE = np.dtype(
    [
        ("E", "<u4"),
        ("P", "<u4"),
        ("anchor", "<u4"),
        ("flags", "<u4"),
        ("sigma7", "<f8"),
        ("trend", "<f8"),
        ("dd", "<f8"),
    ]
)
# Exact float64 values and four byte columns. Bit zero in signals is GRIDWIN1
# for 60 days. Other bits come from the aligned GRIDDEN1 or GRIDSHD1 byte.
HOURLY = np.dtype(
    [
        ("E", "u1"),
        ("P", "u1"),
        ("flags", "u1"),
        ("signals", "u1"),
        ("sigma", "<f8"),
        ("trend", "<f8"),
        ("dd", "<f8"),
    ]
)


def _tables(plan: Row, start: int, end: int) -> tuple[list[Any], Row, int, int]:
    parts: list[Any] = []
    ids = [s["id"] for s in plan["sources"]]
    for part, desc in enumerate(plan["selection_features"]["parts"]):
        path = verified(Path(desc["path"]), desc["sha256"])
        with path.open("rb") as file:
            magic, size, width, frames, count, zero = struct.unpack("<8sIIQII", file.read(32))
            require(
                magic == b"GRSFTR01"
                and 0 < size <= 16 << 20
                and width == BASE.itemsize
                and count == len(ids)
                and zero == 0
                and path.stat().st_size == 32 + size + count * width * frames,
                "invalid protected input dimensions",
            )
            meta = json.loads(file.read(size))
        a, b = meta["start_ms"], meta["end_ms"]
        require(
            meta["plan_sha256"] == desc["plan_sha256"]
            and meta["instrument_policy_sha256"] == INSTRUMENT_POLICY_SHA256
            and meta["bar_minutes"] == 15
            and meta["observed_bars_v1"]
            and meta["usdt_listings_v1"]
            and meta["trade_source_ids"] == ids
            and a % HOUR == b % HOUR == 0
            and b - a == frames * (HOUR // 4)
            and meta["asset_identity_v1"] == plan["asset_identity_v1"]
            and meta["token_units_v1"] == plan["token_units_v1"],
            "different protected input policy or calendar",
        )
        if not part:
            first, previous = a, a
            _resets(meta, plan["sources"])  # Check the dated market IDs and source hashes.
        require(a == previous, "nonconsecutive protected input parts")
        previous = b
        table = np.memmap(path, BASE, "r", offset=32 + size, shape=(count, frames))
        left, right = max(start, a) - a, min(end, b) - a
        if right > left:
            parts.append(table[:, left // (HOUR // 4) : right // (HOUR // 4) : 4])
    require(bool(parts) and first <= start < end <= previous, "missing protected hours")
    return parts, meta, first, previous


def prepare(plan: Row, folder: Path) -> None:
    """Build once from a verified packet plan, including the longer history of a 12m card."""
    require(not folder.exists() and not folder.is_symlink(), "new feature directory required")
    shadow = "shadow_flags_v1" in plan
    require(shadow != ("wick_density_v1" in plan), "expected one P12 signal table")
    extra = plan["shadow_flags_v1" if shadow else "wick_density_v1"]
    start, end = extra["start_ms"], extra["end_ms"]
    require(
        plan["selection_review_minutes"] == 60
        and start % HOUR == end % HOUR == 0
        and start <= plan["start_ms"] < plan["end_ms"] <= end,
        "invalid protected review period",
    )
    parts, meta, first, last = _tables(plan, start, end)
    names = meta["trade_source_ids"]
    count, n, full = len(names), (end - start) // HOUR, (last - first) // HOUR
    windows = plan["windows_features_v1"]
    path = verified(Path(windows["path"]), windows["sha256"])
    signals = verified(Path(extra["path"]), extra["sha256"])
    digest = hashlib.sha256("".join(s + "\n" for s in names).encode()).hexdigest().encode()
    with path.open("rb") as w, signals.open("rb") as s:
        require(
            path.stat().st_size == 72 + count * full * 17
            and w.read(8) == b"GRIDWIN1"
            and signals.stat().st_size == 72 + count * n
            and s.read(72) == (b"GRIDSHD1" if shadow else b"GRIDDEN1") + digest,
            "invalid protected windows or market order",
        )
    flags = np.memmap(path, "u1", "r", offset=72, shape=(count, full))
    sigma = np.memmap(path, "<f8", "r", offset=72 + count * full, shape=(count, full, 2))
    extra_flags = np.memmap(signals, "u1", "r", offset=72, shape=(count, n))
    begin = (start - first) // HOUR
    span = slice(begin, begin + n)
    policies = {c["id"]: c["mr_v1"] for c in plan["configurations"]}
    refs = {}
    markets = {r["id"]: r for r in meta["sources"]}
    with tempfile.TemporaryDirectory(dir=folder.parent) as scratch:
        stage = Path(scratch) / "features"
        stage.mkdir()
        stage.chmod(0o755)
        with (stage / TAPE).open("xb") as out:
            for i, name in enumerate(names):
                m = markets[name]
                if m.get("leveraged") or instrument_exclusion(m["venue"], m["base"]):
                    continue
                base = np.concatenate([part[i] for part in parts])
                require(
                    len(base) == n
                    and int(base["E"].max()) <= 7
                    and int(base["P"].max()) <= 7
                    and int(base["flags"].max()) <= 15
                    and int(flags[i].max()) < 64
                    and int(extra_flags[i].max()) <= (7 if shadow else 1),
                    "invalid P12 review flags or listing counts",
                )
                hours = np.empty(n, dtype=HOURLY)
                hours["E"], hours["P"], hours["flags"] = base["E"], base["P"], base["flags"]
                hours["trend"], hours["dd"] = base["trend"], base["dd"]
                hours["sigma"] = sigma[i, span, 1]
                hours["signals"] = ((flags[i, span] >> 3) & 1) | (extra_flags[i] << 1)
                # Byte shuffle improves compression without changing any input bits.
                raw = hours.view("u1").reshape(n, -1).T.tobytes()
                block = pa.compress(raw, codec="zstd", asbytes=True)
                refs[name] = (out.tell(), len(block), hashlib.sha256(block).digest())
                out.write(block)
        (stage / TAPE).chmod(0o644)
        ms._index_file(
            stage / INDEX,
            dict(
                format=FORMAT,
                start=start,
                end=end,
                refs=refs,
                policies=policies,
                windows=windows["sha256"],
                signals=extra["sha256"],
                parts=[part["sha256"] for part in plan["selection_features"]["parts"]],
            ),
        )
        stage.rename(folder)


def read(folder: Path, market: str, params: Row, lo: int, hi: int) -> Series:
    """Read a single market's review times in [lo, hi), in UTC milliseconds."""
    doc = ms._index(folder / INDEX, FORMAT)
    mr = params["mr_v1"]
    start, end = doc["start"], doc["end"]
    require(
        start <= lo < hi <= end
        and (end - start) % HOUR == 0
        and params["selection_review_minutes"] == 60
        and params["selection_bar_minutes"] == 15
        and params["portfolio_selection_v1"]["score"] == "protected"
        and doc["policies"].get(params["id"]) == mr
        and mr["wick_rank"]
        and mr["wick_signal"] == "either"
        and mr["sigma_days"] == 90
        and mr["wick_days"] == 60,
        "different P12 review policy or time range",
    )
    times = list(range(-(-lo // HOUR) * HOUR, hi, HOUR))
    if not times or market not in doc["refs"]:
        return {}
    offset, length, sha = doc["refs"][market]
    n = (end - start) // HOUR
    path = folder / TAPE
    require(path.is_file() and not path.is_symlink() and 0 < length <= ms.LIMIT, TAPE)
    with path.open("rb") as f:
        f.seek(offset)
        block = f.read(length)
    require(hashlib.sha256(block).digest() == sha, "protected input block changed")
    raw = pa.decompress(block, n * HOURLY.itemsize, codec="zstd", asbytes=True)
    first = (times[0] - start) // HOUR
    rows = np.frombuffer(raw, "u1").reshape(-1, n).T[first : first + len(times)]
    data = np.frombuffer(rows.tobytes(), HOURLY)
    series: Series = {}

    def add(label: str, unit: str, values: Any, mask: Any = None) -> None:
        column = values.astype(float).tolist()
        if mask is not None:
            for i in np.flatnonzero(~mask):
                column[i] = None
        series[label] = (unit, times, column)

    flags, signals = data["flags"], data["signals"]
    trend, dd, sigma = data["trend"], data["dd"], data["sigma"]
    add("Число бирж", "число", data["E"])
    add("Число пар", "число", data["P"])
    # GRIDWIN1 stores zero for both a flat series and insufficient returns.
    # A valid 7-day sigma guarantees enough returns for an actual 90-day zero.
    add("Волатильность за 90 суток", "%", sigma * 100, (flags & 2 != 0) | (sigma > 0))
    add("Тренд за 7 суток", "%", trend * 100, flags & 4 != 0)
    add("Просадка за 30 суток (DD30)", "%", dd * 100, flags & 8 != 0)
    add("Частые проколы за 60 суток", "да/нет", signals & 1 != 0)
    if mr.get("density_floor_pct"):
        add("Частые проколы за сутки", "да/нет", signals & 2 != 0)
    guard = mr.get("rank_guard")
    if guard in ("upper", "either"):
        add("5 верхних теней за 60 суток", "да/нет", signals & 2 != 0)
    if guard == "either":
        add("5 нижних теней за 60 суток", "да/нет", signals & 4 != 0)
    if guard == "decline":
        add("Последнее закрытие ниже первого за 7 суток", "да/нет", signals & 8 != 0)
    return series
