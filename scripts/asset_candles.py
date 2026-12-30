"""Bounded OHLC reads from the immutable archives verified by the sweep."""

from __future__ import annotations

import math
import os
import re
import stat
from bisect import bisect_left
from collections.abc import Iterator
from contextlib import contextmanager
from fractions import Fraction
from pathlib import Path
from struct import Struct, unpack
from typing import Any

Row = dict[str, Any]
Prices = tuple[float, float, float, float]
Candle = tuple[int, Prices]
_ROOTS = (
    Path("/opt/datasets/crypto_1m"),
    Path("/opt/datasets_codex/grid-20261216-1445Z/crypto_1m"),
)
_VENUES = ("bingx", "bitfinex", "gate", "htx", "kucoin", "okx", "xt")
_BAR = Struct("<qffff")
_TIME = Struct("<q")
_MINUTE = 60_000


def phase_prices(ohlc: Prices, phases: str, previous_bits: int, order: str) -> Prices:
    """Return O,H,L,C slots after carrying the last trusted price in replay order."""
    if (
        order not in ("OHLC", "OLHC")
        or not isinstance(phases, str)
        or not phases
        or len(set(phases)) != len(phases)
        or set(phases) - set("OHLC")
        or type(previous_bits) is not int
        or not 0 < previous_bits < 0x7F800000
    ):
        raise ValueError("invalid candle price anomaly")
    last = unpack("<f", previous_bits.to_bytes(4, "little"))[0]
    values = list(ohlc)
    for phase in order:
        i = "OHLC".index(phase)
        if phase in phases:
            values[i] = last
        else:
            last = values[i]
    return values[0], values[1], values[2], values[3]


def _name(market: str) -> str:
    if not isinstance(market, str):
        raise ValueError("missing archive market")
    venue, _, symbol = market.partition(":")
    base, _, quote = symbol.partition("/")
    if venue not in _VENUES or quote != "USDT" or not base.isalnum() or len(base) > 64:
        raise ValueError("unexpected archive market")
    return f"{venue}_USDT_{base}.bin"


def _check(row: Row) -> None:
    if not isinstance(row, dict) or any(
        type(row.get(k)) is not int for k in ("records", "first_ms", "last_ms")
    ):
        raise ValueError("invalid candle metadata")
    first, last = row["first_ms"], row["last_ms"]
    if not (
        0 <= first <= last < 2**63
        and first % _MINUTE == last % _MINUTE == 0
        and 1 <= row["records"] <= (last - first) // _MINUTE + 1
        and isinstance(row.get("sha256"), str)
        and re.fullmatch("[0-9a-f]{64}", row["sha256"])
    ):
        raise ValueError("invalid candle archive bounds or digest")


def _identity(fd: int, count: int) -> list[int]:
    s = os.fstat(fd)
    if not stat.S_ISREG(s.st_mode) or s.st_size != count * _BAR.size:
        raise ValueError("unexpected candle archive type or size")
    return [s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns]


@contextmanager
def _archive(path: Path, row: Row) -> Iterator[int]:
    if path.parent.resolve(strict=True) != path.parent:
        raise ValueError("redirected candle archive root")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = _identity(fd, row["records"])
        if row.get("identity", before) != before:
            raise ValueError("candle archive changed")
        yield fd
        if _identity(fd, row["records"]) != before:
            raise ValueError("candle archive changed during read")
    finally:
        os.close(fd)


def _stamp(fd: int, index: int) -> int:
    data = os.pread(fd, _TIME.size, index * _BAR.size)
    if len(data) != _TIME.size:
        raise ValueError("truncated candle archive")
    return int(_TIME.unpack(data)[0])


def _boundary(fd: int, records: int, at: int, start: int = 0) -> int:
    return bisect_left(range(records), at, lo=start, key=lambda index: _stamp(fd, index))


def links(source: Row) -> list[Row]:
    """Pin the pre-verified source and optional tail without copying candles or hashing again."""
    market = source.get("id")
    if not isinstance(market, str) or market != f"{source.get('venue')}:{source.get('symbol')}":
        raise ValueError("candle source market mismatch")
    name = _name(market)
    parts = [source]
    if "tail_v1" in source:
        parts.append(source["tail_v1"])
    out: list[Row] = []
    for i, row in enumerate(parts):
        _check(row)
        path = _ROOTS[i] / name
        size = row["records"] * _BAR.size
        if (
            row.get("path") != str(path)
            or row.get("bytes", size if i else None) != size
            or (i and row["first_ms"] <= source["last_ms"])
        ):
            raise ValueError("invalid candle source path, size or extension")
        with _archive(path, row) as fd:
            if _stamp(fd, 0) != row["first_ms"] or _stamp(fd, row["records"] - 1) != row["last_ms"]:
                raise ValueError("candle endpoints do not match sweep")
            entry = {k: row[k] for k in ("records", "first_ms", "last_ms", "sha256")}
            out.append(dict(entry, id=market, identity=_identity(fd, row["records"])))
    return out


def plan_links(plan: Row) -> dict[str, list[Row]]:
    """Pin only corrections in the verified plan, never a newer live calendar."""
    sources = {s["id"]: links(s) for s in plan["sources"]}
    if "price_anomalies_v1" not in plan:
        return sources
    from scripts.price_anomalies import validate

    calendar = plan["price_anomalies_v1"]
    validate(calendar)
    order = plan.get("intraminute_order_v1", "OHLC")
    for event in calendar["events"]:
        if not isinstance(event, dict) or not isinstance(event.get("id"), str):
            raise ValueError("invalid candle price event")
        market, at, index = event["id"], event.get("at_ms"), event.get("index")
        if market not in sources or sources[market][0]["sha256"] != event.get("sha256"):
            raise ValueError("candle price event source mismatch")
        part = sources[market][0]
        entries = part.setdefault("price_anomalies_v1", [])
        if (
            type(index) is not int
            or not 0 < index < part["records"]
            or type(at) is not int
            or not part["first_ms"] <= at <= part["last_ms"]
            or at % _MINUTE
            or (entries and entries[-1]["index"] >= index)
            or (
                entries
                and entries[-1]["index"] == index - 1
                and "C" in entries[-1]["phases"]
                and "O" in event["phases"]
            )
        ):
            raise ValueError("invalid candle price event index")
        with _archive(_ROOTS[0] / _name(market), part) as fd:
            data = os.pread(fd, _BAR.size + 4, index * _BAR.size - 4)
        previous = int.from_bytes(data[:4], "little")
        raw = data[4:]
        if (
            len(raw) != _BAR.size
            or raw.hex() != event.get("raw")
            or previous != event.get("previous_bits")
            or _TIME.unpack_from(raw)[0] != at
        ):
            raise ValueError("candle price event does not match archive")
        prices = phase_prices(_BAR.unpack(raw)[1:], event.get("phases", ""), previous, order)
        entries.append(
            dict(
                index=index,
                at_ms=at,
                raw=raw.hex(),
                prices=list(prices),
                order=order,
                phases=event["phases"],
            )
        )
    return sources


def _parts(meta: list[Row]) -> list[tuple[Row, Path]]:
    if not isinstance(meta, list) or len(meta) not in (1, 2):
        raise ValueError("invalid candle parts")
    parts = []
    for i, row in enumerate(meta):
        _check(row)
        if (
            set(row) - {"price_anomalies_v1"}
            != {"id", "identity", "records", "first_ms", "last_ms", "sha256"}
            or row["id"] != meta[0]["id"]
            or (i and row["first_ms"] <= meta[0]["last_ms"])
        ):
            raise ValueError("unexpected candle source")
        path = _ROOTS[i] / _name(row["id"])
        parts.append((row, path))
    return parts


def _corrections(row: Row, data: bytes, start: int) -> Iterator[tuple[int, Prices]]:
    for event in row.get("price_anomalies_v1", ()):
        offset = event["index"] - start
        if 0 <= offset < len(data) // _BAR.size:
            raw = data[offset * _BAR.size : (offset + 1) * _BAR.size]
            if raw.hex() != event["raw"] or _TIME.unpack_from(raw)[0] != event["at_ms"]:
                raise ValueError("candle price event changed")
            o, h, low, c = event["prices"]
            yield offset, (o, h, low, c)


def last_close(parts: list[Row], end_ms: int) -> Fraction:
    """Last observed close strictly before the exclusive window or trading stop."""
    if type(end_ms) is not int:
        raise ValueError("invalid candle boundary")
    for row, path in reversed(_parts(parts)):
        if row["first_ms"] >= end_ms:
            continue
        with _archive(path, row) as fd:
            index = _boundary(fd, row["records"], end_ms) - 1
            if index < 0:
                raise ValueError("inconsistent candle bounds")
            data = os.pread(fd, _BAR.size, index * _BAR.size)
            if len(data) != _BAR.size:
                raise ValueError("truncated candle archive")
            t, o, high, low, close = _BAR.unpack(data)
            if not (
                row["first_ms"] <= t <= row["last_ms"]
                and t < end_ms
                and t % _MINUTE == 0
                and 0 < low <= o <= high
                and low <= close <= high
                and math.isfinite(high)
            ):
                raise ValueError("invalid minute candle")
            for _, prices in _corrections(row, data, index):
                return Fraction(prices[3])
            return Fraction(close)
    raise ValueError("no candle before valuation boundary")


def candles(meta: list[Row], lo: int, hi: int) -> list[Candle]:
    """Read [lo, hi) from one market, preserving the source's missing minutes."""
    if type(lo) is not int or type(hi) is not int or not 0 < hi - lo <= 3 * 1440 * _MINUTE:
        raise ValueError("invalid candle window")
    out: list[Candle] = []
    for row, path in _parts(meta):
        if row["last_ms"] < lo or row["first_ms"] >= hi:
            continue
        with _archive(path, row) as fd:
            start = _boundary(fd, row["records"], lo)
            stop = _boundary(fd, row["records"], hi, start)
            if not 0 <= stop - start <= (hi - lo + _MINUTE - 1) // _MINUTE:
                raise ValueError("impossible candle density")
            size = (stop - start) * _BAR.size
            data = os.pread(fd, size, start * _BAR.size)
            if len(data) != size:
                raise ValueError("truncated candle window")
        base = len(out)
        for t, o, h, low, c in _BAR.iter_unpack(data):
            if not (
                lo <= t < hi
                and t % _MINUTE == 0
                and (not out or t > out[-1][0])
                and 0 < low <= o <= h
                and low <= c <= h
                and math.isfinite(h)
            ):
                raise ValueError("invalid minute candle")
            out.append((t, (o, h, low, c)))
        for offset, prices in _corrections(row, data, start):
            # Candle extremes describe the whole minute. The mark at an
            # excluded phase can be different, e.g. a high reached only at C.
            out[base + offset] = (
                out[base + offset][0],
                (prices[0], max(prices), min(prices), prices[3]),
            )
    return out
