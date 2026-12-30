"""Shared, source-bound price exceptions for the offline listing experiment.

Only the named phases are missing observations. No changes to order ownership,
units, listing status, or raw data. The immutable revision is reviewed before use.
"""

from __future__ import annotations

import hashlib
import json
import struct
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from statistics import median
from typing import Any

import numpy as np

from grid.instruments import instrument_exclusion
from scripts import mr_inputs as inputs
from scripts.research_accounting_output import require

Row = dict[str, Any]
SCHEMA = "grid-price-anomalies-v1"
REVISION = "656585d74669ca55439362b49d01c90a6d4dbb0aa41b32a53d640ab86ba78f17"
BAR = np.dtype("<i8,<f4,<f4,<f4,<f4")
INTERVAL = 900_000


def digest(value: Row) -> str:
    return hashlib.sha256(inputs.canonical(value)).hexdigest()


def validate(calendar: Row) -> None:
    events = calendar.get("events")
    require(
        calendar.keys() == {"schema", "events", "calendar_sha256"}
        and calendar["schema"] == SCHEMA
        and isinstance(events, list)
        and bool(events)
        and calendar["calendar_sha256"] == digest(dict(schema=SCHEMA, events=events)),
        "price calendar checksum mismatch",
    )


def load() -> Row:
    from scripts.rename_calendar import read_calendar

    calendar = dict(read_calendar(REVISION), calendar_sha256=REVISION)
    validate(calendar)
    return calendar


def validate_inputs(plan: Row) -> None:
    """Check the reviewed revision against actions and the frozen 15m close cache."""
    calendar = plan["price_anomalies_v1"]
    require(calendar == load(), "unreviewed price calendar")
    roster = {s["id"]: s for s in plan["sources"]}
    for e in calendar["events"]:
        key, ts = e["id"], e["at_ms"]
        s = roster[key]
        require(s["sha256"] == e["sha256"], "price history changed")
        collision = (
            any(
                x["id"] == key and x["before_ms"] <= ts <= x["at_ms"]
                for x in plan["token_units_v1"]
            )
            or any(
                key in (x["id"], x["to"]) and x["published_ms"] <= ts <= x["resume_ms"]
                for x in plan["renames_v1"]["events"]
            )
            or any(
                x["venue"] == s["venue"]
                and x["ticker"] == s["symbol"].split("/")[0]
                and x["at_ms"] == ts
                for x in plan["asset_identity_v1"]
            )
            or any(
                x["id"] == key
                and x["block_ms"] <= ts
                and (not x["resume_ms"] or ts < x["resume_ms"])
                for x in plan["delistings_v1"]["events"]
            )
        )
        require(not collision, "price anomaly conflicts with market action")
        if "C" in e["phases"]:
            # A later observation is used solely to check the cache, never to price an order.
            bars = _bars(s)
            pos = e["index"] + 1
            require(
                pos < len(bars) and int(bars[pos]["f0"]) // INTERVAL == ts // INTERVAL,
                "rebuild ranking features with corrected closes",
            )


def reject_phases(prices: list[float], closes: list[float], peers: list[float]) -> str:
    if len(closes) != 5 or len(peers) < 2:
        return ""
    own, other = median(closes), median(peers)
    if not 0.5 * other < own < 2 * other:
        return ""
    return "".join(
        phase
        for phase, value in zip("OHLC", prices, strict=True)
        if value >= 100 * max(own, other) or value * 100 <= min(own, other)
    )


def _bars(s: Row) -> np.memmap:
    file = Path(s["path"])
    require(
        file.is_relative_to(inputs.DATASETS) and file.resolve() == file and "tail_v1" not in s,
        "unsupported price history",
    )
    return np.memmap(file, mode="r", dtype=BAR, shape=(s["records"],))


def build(plan: Row) -> tuple[Row, list[Row]]:
    """Screen by completed local history, then verify against prior peer closes.

    Use bounds on the previous five closes to skip ordinary candles without
    evaluating rolling medians for the entire archive. No candle following the
    observation participates in detection.
    """
    sources = [
        s
        for s in plan["sources"]
        if not instrument_exclusion(s["venue"], s["symbol"].split("/")[0], s)
    ]
    markets: dict[str, list[Row]] = defaultdict(list)
    for s in sources:
        markets[s["symbol"]].append(s)
    identities: dict[tuple[str, str], list[Row]] = defaultdict(list)
    for change in plan.get("asset_identity_v1", []):
        identities[change["venue"], change["ticker"]].append(change)

    def identity(s: Row, at: int) -> str:
        name = s["symbol"].partition("/")[0]
        for change in sorted(identities[s["venue"], name], key=lambda x: -x["at_ms"]):
            if change["at_ms"] <= at:
                return str(change["asset_id"])
        return str(name)

    def scan(s: Row) -> list[tuple[Row, Row]]:
        bars = _bars(s)
        require(hashlib.sha256(bars).hexdigest() == s["sha256"], "price source checksum")
        start, end = map(int, bars["f0"].searchsorted([plan["start_ms"], plan["end_ms"]]))
        start = max(start, 5)
        if start >= end:
            return []
        # Outward bounds use binary64 for exact comparison of binary32 * 100.
        # An extreme vs the median must be extreme vs at least one prior close.
        prev = bars["f4"][start - 5 : end - 1]
        low = prev[:-4].copy()
        high = low.copy()
        for shift in range(1, 5):
            sample = prev[shift : shift + len(low)]
            np.minimum(low, sample, out=low)
            np.maximum(high, sample, out=high)
        idx = (
            np.flatnonzero(
                (bars["f2"][start:end] >= 100 * low.astype("f8"))
                | (100 * bars["f3"][start:end].astype("f8") <= high)
            )
            + start
        )
        matches = []
        for pos in idx.tolist():
            ts, *prices = bars[pos].tolist()
            prior = bars[pos - 5 : pos]
            closes = prior["f4"].tolist()
            if not reject_phases(prices, closes, closes):
                continue
            other_prices = []
            peers = []
            for peer in markets[s["symbol"]]:
                if s["venue"] == peer["venue"]:
                    continue
                other = _bars(peer)
                k = int(other["f0"].searchsorted(ts)) - 1
                if k < 0 or ts - int(other[k]["f0"]) > INTERVAL:
                    continue
                if identity(peer, int(other[k]["f0"])) != identity(s, ts):
                    continue
                other_prices.append(float(other[k]["f4"]))
                peers.append(dict(id=peer["id"], index=k, raw=other[k].tobytes().hex()))
            phases = reject_phases(prices, closes, other_prices)
            if not phases:
                continue
            evidence = dict(id=s["id"], at_ms=ts, prior=prior.tobytes().hex(), peers=peers)
            event = dict(
                id=s["id"],
                at_ms=ts,
                index=pos,
                raw=bars[pos].tobytes().hex(),
                previous_bits=struct.unpack("<I", prior[-1].tobytes()[-4:])[0],
                phases=phases,
                sha256=s["sha256"],
                evidence_sha256=digest(evidence),
            )
            matches.append((event, evidence))
        return matches

    with ThreadPoolExecutor(max_workers=16) as pool:
        pairs = [p for part in pool.map(scan, sources) for p in part]
    pairs.sort(key=lambda p: (p[0]["at_ms"], p[0]["id"]))
    return dict(schema=SCHEMA, events=[e for e, _ in pairs]), [r for _, r in pairs]


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("price_anomalies PLAN.json NEW_REVIEW_DIR")
    target = Path(sys.argv[2])
    target.mkdir(mode=0o700)
    data, proof = build(json.loads(Path(sys.argv[1]).read_bytes()))
    inputs.write(target / "evidence.json", dict(observations=proof))
    (target / "calendar.json").write_bytes(inputs.canonical(data))
    print(digest(data), len(data["events"]))
