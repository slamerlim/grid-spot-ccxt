"""Per-card, exact supplements for legacy runs which predate the free-balance journal."""

from __future__ import annotations

import os
import re
import tempfile
from bisect import bisect_left
from collections.abc import Sequence
from contextlib import closing, suppress
from fractions import Fraction
from pathlib import Path
from typing import Any

from scripts.minute_series import _index, _index_file
from scripts.research_accounting_output import require
from scripts.results_accounting import DAY, METRICS, BarValues, _blocks, verified
from scripts.results_viewer_jobs import DetailCatalog

Point = tuple[int, Fraction]
Row = dict[str, Any]
FORMAT = "grid-free-balance-v1"


def _file(root: Path, uid: str, source_sha: str, scope: str) -> Path:
    require(
        re.fullmatch("[0-9a-f]{32}", uid) is not None
        and re.fullmatch("[0-9a-f]{64}", source_sha) is not None
        and re.fullmatch("[a-zA-Z0-9_-]{1,64}", scope) is not None,
        "invalid free-balance key",
    )
    return root / source_sha / (uid + "-" + scope + ".msgpack.zst")


def _encoded(points: list[Point] | None) -> list[list[Any]] | None:
    if points is None:
        return None
    result: list[list[Any]] = []
    for t, v in points:
        require(
            type(t) is int
            and t >= 0
            and isinstance(v, (int, Fraction))
            and v >= 0
            and (not result or t > result[-1][0]),
            "unordered free-balance samples",
        )
        result.append([t, str(v)])
    return result


def write_layers(
    root: Path,
    uid: str,
    source_sha: str,
    trade_hash: str,
    scope: str,
    *,
    replacements: list[Point] | None,
    stopped: list[Point] | None,
    dust: list[Point] | None = None,
    partial_replacements: bool = False,
) -> Path:
    """Publish a checked Zstandard supplement without mutating a historical pack.

    Replacements are observed maxima per instant, stops are carried levels and
    dust values are individual measured samples. Missing arrays mean unknown.
    """
    path = _file(root, uid, source_sha, scope)
    for directory in (root, path.parent):
        try:
            directory.mkdir()
        except FileExistsError:
            require(
                directory.is_dir() and not directory.is_symlink(), "invalid free-balance folder"
            )
        else:
            directory.chmod(0o755)
    doc = dict(
        format=FORMAT,
        uid=uid,
        source=source_sha,
        trade_hash=trade_hash,
        scope=scope,
        replacements=_encoded(replacements),
        stopped=_encoded(stopped),
        dust=_encoded(dust),
        partial_replacements=partial_replacements,
    )
    if not path.exists():
        with tempfile.TemporaryDirectory(dir=path.parent) as temp:
            stage = Path(temp) / "layers"
            _index_file(stage, doc)
            with suppress(FileExistsError):
                os.link(stage, path)
    require(_index(path, FORMAT) == doc, "free-balance supplement conflicts with publication")
    return path


def read_layers(root: Path, uid: str, source_sha: str, trade_hash: str, scope: str) -> Row | None:
    path = _file(root, uid, source_sha, scope)
    if not path.exists():
        return None
    doc = _index(path, FORMAT)
    require(
        (doc["uid"], doc["source"], doc["trade_hash"], doc["scope"])
        == (uid, source_sha, trade_hash, scope),
        "wrong free-balance supplement",
    )
    return doc


def _peaks(layers: Row, lo: int, hi: int, step: int) -> dict[int, Point]:
    """One real replacement per visible interval. Do not sum simultaneous or successive orders."""
    values = layers["replacements"] or []
    points = values[bisect_left(values, [lo]) : bisect_left(values, [hi])]
    if "catalog" in layers:
        # The summary already has each complete day's winning event. At
        # sub-day resolution and on clipped days, use the actual minute tape.
        folder, key, checks = layers["catalog"]
        first, end = lo // DAY, (hi - 1) // DAY + 1
        ranges = [(first, end)] if step < DAY else []
        if step == DAY and lo % DAY:
            ranges.append((first, first + 1))
        if step == DAY and hi % DAY and (end - 1, end) not in ranges:
            ranges.append((end - 1, end))
        if ranges:
            for filename, digest in checks.items():
                verified(folder / filename, digest)
            points = [p for p in points if not any(a <= p[0] // DAY < b for a, b in ranges)]
            with closing(DetailCatalog(folder)) as cat:
                for a, b in ranges:
                    for row in _blocks(cat, "free_events", key, a, b):
                        points.extend(p for p in row["data"] if lo <= p[0] < hi)
    peaks: dict[int, Point] = {}
    for t, value in points:
        current = Fraction(value)
        bucket = t - t % step
        if bucket not in peaks or current > peaks[bucket][1]:
            peaks[bucket] = t, current
    return peaks


def free_window(
    layers: Row,
    bars: Sequence[tuple[int, tuple[BarValues, ...]]],
    lo: int,
    hi: int,
    step: int,
) -> dict[str, list[Point]]:
    """Reconcile only coincident closes. An interval high cannot be split by subtraction."""
    require(not layers.get("invalid"), "invalid free-balance supplement")
    peaks = _peaks(layers, lo, hi, step)
    stops = layers["stopped"]
    result: dict[str, list[Point]] = {}
    pos = bisect_left(stops, [lo]) if stops else 0
    held = Fraction(stops[pos - 1][1]) if pos else Fraction()
    for stamp, values in bars:
        _, high, _, close = values[METRICS.index("base_cost_free")]
        a, b = max(stamp, lo), min(stamp + step, hi)
        if stamp in peaks:
            at, amount = peaks.pop(stamp)
            require(a <= at < b and 0 < amount <= Fraction(high), "replacement exceeds free peak")
            result.setdefault("replacements", []).append((at, amount))
        if stops is not None:
            while pos < len(stops) and stops[pos][0] < b:
                held = Fraction(stops[pos][1])
                pos += 1
            remaining = Fraction(close) - held
            require(held >= 0 and remaining >= 0, "inconsistent stopped balance")
            slot = a + (b - a) * 7 // 8  # Match the original close point on the chart.
            result.setdefault("stopped", []).append((slot, held))
            result.setdefault("remaining", []).append((slot, remaining))
    require(not peaks, "missing free-balance interval")
    for t, value in layers.get("dust") or []:
        if lo <= t < hi:
            result.setdefault("dust", []).append((t, Fraction(value)))
    return result
