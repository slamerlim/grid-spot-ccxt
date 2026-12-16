"""Read-only admission and exact NAV aggregation for the seven-venue futures study."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from fractions import Fraction
from itertools import product
from math import isfinite
from pathlib import Path
from struct import Struct
from types import MappingProxyType
from typing import Any, BinaryIO
from urllib.parse import urlsplit

VENUES = ("bingx", "bitfinex", "gate", "htx", "kucoin", "okx", "xt")
PANEL_SCHEMA = "grid-futures-portfolio-panel-v1"
FX_SCHEMA = "grid-futures-usdt0-fx-v1"
DATASET_SCHEMA = "grid-futures-dataset-v1"
MINUTE = 60_000
FUNDING_PERIOD = 8 * 60 * MINUTE
MAX_TIMESTAMP = 253402300740000
BAR = Struct("<qffff")
FUNDING = Struct("<qq")
PATHS = set(product(("OHLC", "OLHC"), ("mark_funding_before_trade", "trade_before_mark_funding")))


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def _timestamp(value: Any) -> int:
    _require(type(value) is int and 0 <= value <= MAX_TIMESTAMP, "invalid futures timestamp")
    return int(value)


def _digest(value: Any) -> str:
    _require(
        isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None,
        "invalid futures SHA-256",
    )
    return str(value)


def _file(path: Path) -> tuple[int, int, int, int, int]:
    _require(path.is_file() and not path.is_symlink(), f"regular futures file required: {path}")
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _read_json(path: Path, expected_hash: str | None = None) -> tuple[dict[str, Any], str]:
    seal = _file(path)
    with path.open("rb") as source:
        data = source.read(1024 * 1024 + 1)
    digest = hashlib.sha256(data).hexdigest()
    _require(
        len(data) == seal[2] <= 1024 * 1024 and _file(path) == seal,
        f"oversized or changed futures JSON: {path}",
    )
    _require(
        expected_hash is None or digest == expected_hash, f"futures JSON SHA-256 mismatch: {path}"
    )
    result = json.loads(data)
    _require(isinstance(result, dict), f"futures JSON object required: {path}")
    return result, digest


def _reference(directory: Path, spec: Mapping[str, Any]) -> tuple[Path, str]:
    path = directory / Path(spec["path"])
    _require(not path.is_symlink(), f"futures reference is a symlink: {path}")
    return path.resolve(strict=True), _digest(spec["sha256"])


def _month_ms(index: int) -> int:
    year, month = divmod(index, 12)
    return int(datetime(year, month + 1, 1, tzinfo=UTC).timestamp()) * 1_000


def _month_index(timestamp: int) -> int:
    date = datetime.fromtimestamp(timestamp // 1_000, UTC)
    return date.year * 12 + date.month - 1


@dataclass(frozen=True)
class _Tape:
    path: Path
    sha256: str
    seal: tuple[int, int, int, int, int]

    @classmethod
    def load(cls, directory: Path, source: Mapping[str, Any]) -> _Tape:
        relative = Path(source["path"])
        _require(
            bool(relative.parts) and not relative.is_absolute() and ".." not in relative.parts,
            "futures tapes must be relative to their manifest",
        )
        path = directory / relative
        _require(path.resolve(strict=True) == path, f"futures tape has a symlink component: {path}")
        return cls(path, _digest(source["sha256"]), _file(path))

    def check_seal(self) -> None:
        _require(
            _file(self.path) == self.seal, f"futures tape changed after admission: {self.path}"
        )


@dataclass(frozen=True)
class Sleeve:
    venue: str
    symbol: str
    base: str
    settlement: str
    manifest_path: Path
    manifest_sha256: str
    start_ms: int
    end_ms: int
    _manifest: Mapping[str, Any]
    _tapes: Mapping[str, _Tape]
    _fx: Mapping[int, Fraction]

    def fx_at(self, timestamp_ms: int) -> Fraction:
        if self.settlement == "USDT":
            return Fraction(1)
        try:
            return self._fx[timestamp_ms]
        except KeyError as error:
            raise ValueError(f"no exact USDt0/USDT quote at boundary {timestamp_ms}") from error

    def capital_at(self, timestamp_ms: int) -> str:
        return str(100 / self.fx_at(timestamp_ms))


@dataclass(frozen=True)
class Panel:
    sleeves: tuple[Sleeve, ...]
    boundaries: tuple[int, ...]


def _read_fx(directory: Path, ref: Mapping[str, Any]) -> Mapping[int, Fraction]:
    path, sha = _reference(directory, ref)
    payload, _ = _read_json(path, sha)
    _require(
        (payload.get("schema"), payload.get("base"), payload.get("quote"))
        == (FX_SCHEMA, "USDt0", "USDT"),
        "invalid USDt0/USDT quote series",
    )
    source = urlsplit(payload["source"])
    _require(
        source.scheme == "https"
        and source.hostname is not None
        and not source.username
        and not source.password,
        "USDt0/USDT quote evidence needs a public HTTPS source",
    )
    quotes: dict[int, Fraction] = {}
    for row in payload["quotes"]:
        timestamp = _timestamp(row["timestamp_ms"])
        rate = row["rate"]
        _require(
            timestamp == _month_ms(_month_index(timestamp)) and timestamp not in quotes,
            "USDt0/USDT quote must identify a unique UTC month boundary",
        )
        _require(
            isinstance(rate, str)
            and len(rate) <= 64
            and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", rate) is not None,
            "USDt0/USDT rate must be exact finite decimal text",
        )
        exact = Fraction(rate)
        _require(exact > 0, "USDt0/USDT rate must be positive")
        quotes[timestamp] = exact
    return MappingProxyType(quotes)


def _validate_rules_shape(row: Mapping[str, Any]) -> None:
    # C++ owns rule arithmetic during replay. Detect missing required venue facts
    # before starting a batch and spending time on the other sleeves.
    fields = (
        "tick",
        "lot",
        "min_lots",
        "min_notional",
        "multiplier",
        "taker_fee",
        "liquidation_fee",
    )
    _require(
        all(isinstance(row.get(field), str) for field in fields)
        and row.get("tier_unit") in ("quote", "contracts"),
        "incomplete futures price, lot, fee or margin basis rules",
    )
    tiers = row.get("tiers")
    if not isinstance(tiers, list) or not 0 < len(tiers) <= 256:
        raise ValueError("missing futures margin tiers")
    tier_fields = ("cap", "initial_rate", "maintenance_rate", "maintenance_deduction")
    for tier in tiers:
        _require(
            isinstance(tier, dict)
            and all(isinstance(tier.get(field), str) for field in tier_fields)
            and type(tier.get("max_leverage")) in (str, int, float),
            "incomplete futures margin tier",
        )


def _read_sleeve(directory: Path, ref: Mapping[str, Any], fx: Mapping[int, Fraction]) -> Sleeve:
    path, digest = _reference(directory, ref)
    manifest, _ = _read_json(path, digest)
    venue, symbol, base, settlement = (
        manifest[k] for k in ("venue", "symbol", "base", "settlement")
    )
    _require(
        manifest["schema"] == DATASET_SCHEMA
        and venue in VENUES
        and base in ("BTC", "ETH")
        and isinstance(symbol, str)
        and 0 < len(symbol) <= 128
        and settlement == ("USDt0" if venue == "bitfinex" else "USDT"),
        f"unsupported futures portfolio instrument: {path}",
    )
    start, end = (_timestamp(manifest[k]) for k in ("start_ms", "end_ms"))
    _require(
        0 < start < end
        and start % MINUTE == end % MINUTE == 0
        and (end - start) // MINUTE <= 6_000_000,
        f"invalid futures window: {path}",
    )
    basis = manifest["rule_basis"]
    rules_from = _timestamp(manifest["rules_from_ms"])
    listed = _timestamp(manifest.get("instrument_from_ms", start))
    _require(
        basis in ("historical", "snapshot")
        and (basis != "historical" or rules_from <= start)
        and listed <= start
        and isinstance(manifest["rules"], dict),
        f"invalid futures rule or listing provenance: {path}",
    )
    _validate_rules_shape(manifest["rules"])
    tapes = {kind: _Tape.load(path.parent, manifest[kind]) for kind in ("trade", "mark", "funding")}
    _require(
        len({tape.seal[:2] for tape in tapes.values()}) == 3, "futures tapes must be separate files"
    )
    return Sleeve(
        venue,
        symbol,
        base,
        settlement,
        path,
        digest,
        start,
        end,
        MappingProxyType(manifest),
        MappingProxyType(tapes),
        fx,
    )


def _record_chunks(source: BinaryIO, record: Struct) -> Iterator[bytes]:
    while chunk := source.read(record.size * 32_768):
        _require(len(chunk) % record.size == 0, "partial futures tape record")
        yield chunk


def _validate_prices(sleeve: Sleeve, kind: str) -> None:
    tape = sleeve._tapes[kind]
    expected = (sleeve.end_ms - sleeve.start_ms) // MINUTE
    spec = sleeve._manifest[kind]
    _require(
        tape.seal[2] == expected * BAR.size and spec.get("records", expected) == expected,
        f"{sleeve.venue} {kind} minute count does not match coverage",
    )
    stamp = sleeve.start_ms
    digest = hashlib.sha256()
    tape.check_seal()
    with tape.path.open("rb") as source:
        for chunk in _record_chunks(source, BAR):
            digest.update(chunk)
            for timestamp, opening, high, low, closing in BAR.iter_unpack(chunk):
                if timestamp != stamp or not (
                    0 < low <= min(opening, closing) <= max(opening, closing) <= high
                    and isfinite(high)
                    and isfinite(opening)
                    and isfinite(closing)
                ):
                    raise ValueError(
                        f"{sleeve.venue} {kind} missing minute or invalid OHLC at {stamp}"
                    )
                stamp += MINUTE
    tape.check_seal()
    _require(
        stamp == sleeve.end_ms and digest.hexdigest() == tape.sha256,
        f"{sleeve.venue} {kind} tape endpoint or SHA-256 mismatch",
    )


def _validate_funding(sleeve: Sleeve) -> None:
    tape = sleeve._tapes["funding"]
    spec = sleeve._manifest["funding"]
    start, end = (_timestamp(spec[k]) for k in ("coverage_start_ms", "coverage_end_ms"))
    scale = spec.get("rate_scale", 10**12)
    interval = spec.get("interval_ms", FUNDING_PERIOD)
    size = tape.seal[2]
    _require(
        start <= sleeve.start_ms < sleeve.end_ms <= end
        and 0 < size <= 16 * 1024**2
        and type(scale) is int
        and scale in {10**i for i in range(19)}
        and type(interval) is int
        and MINUTE <= interval <= FUNDING_PERIOD
        and spec.get("records", size // FUNDING.size) == size // FUNDING.size,
        f"invalid {sleeve.venue} funding scale, length or coverage",
    )
    digest = hashlib.sha256()
    previous = None
    tape.check_seal()
    with tape.path.open("rb") as source:
        for chunk in _record_chunks(source, FUNDING):
            digest.update(chunk)
            for timestamp, rate in FUNDING.iter_unpack(chunk):
                _require(
                    start <= timestamp < end
                    and -scale <= rate <= scale
                    and (
                        timestamp - start <= interval
                        if previous is None
                        else 0 < timestamp - previous <= interval
                    ),
                    f"{sleeve.venue} missing, duplicate or invalid funding settlement",
                )
                previous = timestamp
    tape.check_seal()
    _require(
        previous is not None and end - previous <= interval and digest.hexdigest() == tape.sha256,
        f"{sleeve.venue} funding endpoint or SHA-256 mismatch",
    )


def _select(sleeves: list[Sleeve], rates: Mapping[int, Fraction]) -> Panel:
    grouped = {
        venue: sorted((s for s in sleeves if s.venue == venue), key=lambda s: s.base)
        for venue in VENUES
    }
    _require(
        all(grouped.values()),
        "portfolio panel is missing: "
        + ", ".join(venue for venue, members in grouped.items() if not members),
    )
    first = _month_index(max(min(s.start_ms for s in group) for group in grouped.values()))
    last = _month_index(min(max(s.end_ms for s in group) for group in grouped.values()))
    for months in (36, 12):
        for next_month in range(last, first + months - 1, -1):
            boundaries = tuple(
                _month_ms(month) for month in range(next_month - months, next_month + 1)
            )
            if any(timestamp not in rates for timestamp in boundaries):
                continue
            selected = tuple(
                next(
                    (
                        s
                        for s in members
                        if s.start_ms <= boundaries[0] and s.end_ms >= boundaries[-1]
                    ),
                    None,
                )
                for members in grouped.values()
            )
            if all(sleeve is not None for sleeve in selected):
                return Panel(tuple(sleeve for sleeve in selected if sleeve is not None), boundaries)
    raise ValueError("no 12 continuous common UTC months with exact USDt0/USDT boundary quotes")


def load_panel(path: Path) -> Panel:
    payload, _ = _read_json(path)
    rows = payload["datasets"]
    _require(
        payload["schema"] == PANEL_SCHEMA and isinstance(rows, list) and 7 <= len(rows) <= 14,
        "expected a futures panel with one or two datasets per venue",
    )
    rates = _read_fx(path.parent, payload["fx"])
    sleeves = [_read_sleeve(path.parent, row, rates) for row in rows]
    _require(
        len({(sleeve.venue, sleeve.base) for sleeve in sleeves}) == len(sleeves),
        "duplicate venue/base futures dataset",
    )
    panel = _select(sleeves, rates)
    for sleeve in panel.sleeves:
        for kind in ("trade", "mark"):
            _validate_prices(sleeve, kind)
        _validate_funding(sleeve)
    return panel


def slice_dataset(sleeve: Sleeve, start_ms: int, end_ms: int, destination: Path) -> Path:
    _require(
        sleeve.start_ms <= start_ms < end_ms <= sleeve.end_ms
        and start_ms % MINUTE == end_ms % MINUTE == 0,
        "futures slice outside admitted minute coverage",
    )
    _read_json(sleeve.manifest_path, sleeve.manifest_sha256)
    destination.mkdir()
    manifest = dict(sleeve._manifest, start_ms=start_ms, end_ms=end_ms)
    for kind in ("trade", "mark", "funding"):
        stamp_spec = sleeve._tapes[kind]
        stamp_spec.check_seal()
        name = f"{kind}.bin"
        digest = hashlib.sha256()
        records = 0
        with stamp_spec.path.open("rb") as source, (destination / name).open("xb") as output:
            if kind == "funding":
                for chunk in _record_chunks(source, FUNDING):
                    result = b"".join(
                        FUNDING.pack(ts, rate)
                        for ts, rate in FUNDING.iter_unpack(chunk)
                        if start_ms <= ts < end_ms
                    )
                    output.write(result)
                    digest.update(result)
                    records += len(result) // FUNDING.size
            else:
                source.seek((start_ms - sleeve.start_ms) // MINUTE * BAR.size)
                records = (end_ms - start_ms) // MINUTE
                remaining = records * BAR.size
                while remaining:
                    data = source.read(min(remaining, 1 << 20))
                    _require(bool(data), "futures price tape truncated during slicing")
                    output.write(data)
                    digest.update(data)
                    remaining -= len(data)
        stamp_spec.check_seal()
        manifest[kind] = dict(
            manifest[kind],
            path=name,
            records=records,
            sha256=digest.hexdigest(),
            bytes=(destination / name).stat().st_size,
        )
    manifest["funding"].update(coverage_start_ms=start_ms, coverage_end_ms=end_ms)
    manifest["provenance"] = dict(
        parent_manifest=str(sleeve.manifest_path), parent_manifest_sha256=sleeve.manifest_sha256
    )
    target = destination / "dataset.json"
    with target.open("x") as output:
        json.dump(manifest, output, indent=2, sort_keys=True, allow_nan=False)
        output.write("\n")
    return target


def portfolio_months(reports: Mapping[str, dict[str, Any]], panel: Panel) -> list[dict[str, Any]]:
    """Sum seven same-path, same-month sleeve equities in USDT before taking returns."""
    _require(
        set(reports) == set(VENUES), "portfolio report requires exactly the seven sealed venues"
    )
    grouped: dict[tuple[str, str, str, int, int], dict[str, Any]] = {}
    identities = None
    for sleeve in panel.sleeves:
        report = reports[sleeve.venue]
        start, end = (report[k] for k in ("start_ms", "end_ms"))
        _require(
            (report["venue"], report["symbol"], report["settlement"])
            == (sleeve.venue, sleeve.symbol, sleeve.settlement)
            and start in panel.boundaries
            and end in panel.boundaries
            and start < end,
            "futures report outside its admitted sleeve or monthly window",
        )
        period = panel.boundaries[panel.boundaries.index(start) : panel.boundaries.index(end) + 1]
        windows = list(zip(period, period[1:], strict=False))
        found = set()
        for row in report["scenarios"]:
            _require(
                row["side"] in ("long", "short", "mixed") and bool(row["config_id"]),
                "invalid futures policy identity",
            )
            candidate = f"{row['config_id']}:{row['side']}"
            path_id = row["trade_path"], row["precedence"]
            signature = candidate, *path_id, start, end
            _require(
                path_id in PATHS and signature not in found,
                "duplicate or unknown portfolio execution path",
            )
            found.add(signature)
            months = row["monthly"]
            _require(
                [(m["start_ms"], m["end_ms"]) for m in months] == windows
                and all(m["complete"] is True for m in months),
                "portfolio month coverage mismatch",
            )
            previous = Fraction(sleeve.capital_at(start))
            for month, (begin, finish) in zip(months, windows, strict=True):
                opening, ending = (Fraction(month[k]) for k in ("opening_equity", "ending_equity"))
                _require(
                    opening == previous, "portfolio sleeve NAV reset or initial funding mismatch"
                )
                previous = ending
                metrics = {
                    k: month[k] for k in ("entry_fills", "tp_fills", "liquidations", "held_ms")
                }
                _require(
                    all(type(value) is int and value >= 0 for value in metrics.values())
                    and metrics["held_ms"] <= finish - begin,
                    "invalid portfolio holding or activity metrics",
                )
                key = candidate, *path_id, begin, finish
                item = grouped.setdefault(
                    key, {"opening_nav": Fraction(0), "ending_nav": Fraction(0), "venues": {}}
                )
                item["opening_nav"] += opening * sleeve.fx_at(begin)
                item["ending_nav"] += ending * sleeve.fx_at(finish)
                item["venues"][sleeve.venue] = dict(
                    instrument=sleeve.symbol, covered_ms=finish - begin, **metrics
                )
            _require(
                previous == Fraction(row["ending_equity"]),
                "portfolio sleeve ending NAV does not reconcile",
            )
        candidates = {signature[0] for signature in found}
        _require(
            bool(candidates) and len(found) == len(candidates) * len(PATHS),
            "portfolio candidate is missing an execution path",
        )
        if identities is None:
            identities = found
        _require(identities == found, "portfolio cohorts differ in candidates, paths or windows")
    output = []
    for (candidate, trade_path, precedence, start, end), item in sorted(grouped.items()):
        opening = item["opening_nav"]
        ending = item["ending_nav"]
        output.append(
            dict(
                candidate=candidate,
                trade_path=trade_path,
                precedence=precedence,
                start_ms=start,
                end_ms=end,
                opening_nav=str(opening),
                ending_nav=str(ending),
                net_return=str(ending / opening - 1) if opening > 0 else None,
                venues=item["venues"],
            )
        )
    return output
