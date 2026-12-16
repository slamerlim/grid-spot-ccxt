"""Bounded public BTC/ETH spot and perpetual samples; no account/order endpoints.

Raw HTTPS receipts are immutable and reusable offline. This is an import tool,
not an exchange gateway. Monetary replay belongs to the C++ research engine.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import gzip
import hashlib
import json
import math
import shutil
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal
from pathlib import Path
from typing import Any

MINUTE = 60_000
HOUR = 60 * MINUTE
BAR = struct.Struct("<qffff")
FUNDING = struct.Struct("<qq")
BASES = ("BTC", "ETH")
HOSTS = {"gate": "https://api.gateio.ws", "okx": "https://www.okx.com"}
ROUTES = {
    "gate": {
        "/api/v4/spot/time",
        "/api/v4/spot/candlesticks",
        "/api/v4/futures/usdt/candlesticks",
        "/api/v4/futures/usdt/funding_rate",
        "/api/v4/futures/usdt/risk_limit_tiers",
        *(f"/api/v4/futures/usdt/contracts/{b}_USDT" for b in BASES),
        *(f"/api/v4/spot/currency_pairs/{b}_USDT" for b in BASES),
    },
    "okx": {
        "/api/v5/public/time",
        "/api/v5/public/instruments",
        "/api/v5/public/position-tiers",
        "/api/v5/public/funding-rate-history",
        "/api/v5/market/history-candles",
        "/api/v5/market/history-mark-price-candles",
        "/api/v5/market/history-index-candles",
    },
}


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def write_json(path: Path, value: Any) -> None:
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, sort_keys=True, indent=2, ensure_ascii=False)
        stream.write("\n")


def decimal(value: Any) -> str:
    number = Decimal(str(value))
    require(number.is_finite(), "nonfinite decimal")
    return format(number, "f")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> None:
        raise ValueError("redirect refused")


class PublicReader:
    """Fixed read-only endpoints, no auth/proxy inheritance or automatic retry."""

    def __init__(self, root: Path, offline: bool = False) -> None:
        self.root, self.offline = root, offline
        self.deadline = time.monotonic() + 240
        self.requests = 0
        self.bytes = 0
        self.receipts: list[dict[str, Any]] = []
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def get(self, venue: str, route: str, params: dict[str, Any]) -> Any:
        require(venue in ROUTES and route in ROUTES[venue], "non-public route refused")
        url = HOSTS[venue] + route
        if params:
            url += "?" + urllib.parse.urlencode(sorted(params.items()))
        special_headers = (
            {"X-Gate-Size-Decimal": "1"} if venue == "gate" and "/contracts/" in route else {}
        )
        identity = url + (json.dumps(special_headers, sort_keys=True) if special_headers else "")
        key = sha(identity.encode())
        raw_path = self.root / "raw" / (key + ".json")
        receipt_path = raw_path.with_suffix(".receipt.json")
        if receipt_path.exists():
            receipt = json.loads(receipt_path.read_text())
            require(raw_path.stat().st_size <= 4 * 1024**2, "cached response exceeds 4 MiB")
            raw = raw_path.read_bytes()
            require(
                receipt["url"] == url
                and sha(raw) == receipt["sha256"]
                and receipt.get("special_headers", {}) == special_headers,
                "cache identity mismatch",
            )
        else:
            require(not self.offline, "missing immutable public receipt: " + route)
            require(
                self.requests < 80 and self.bytes < 32 * 1024**2, "request/byte budget exceeded"
            )
            remaining = self.deadline - time.monotonic()
            require(remaining > 1, "public import deadline exceeded")
            self.requests += 1
            request = urllib.request.Request(
                url,
                headers={
                    "Accept": "application/json",
                    "User-Agent": "grid-offline-research/1",
                    **special_headers,
                },
                method="GET",
            )
            received = int(time.time() * 1000)
            response: Any
            try:
                response = self.opener.open(request, timeout=min(20, remaining))
            except urllib.error.HTTPError as error:
                response = error
            with response:
                raw = response.read(4 * 1024**2 + 1)
                require(len(raw) <= 4 * 1024**2, "response exceeds 4 MiB")
                self.bytes += len(raw)
                require(self.bytes <= 32 * 1024**2, "response total exceeds 32 MiB")
                receipt = dict(
                    url=url,
                    method="GET",
                    status=response.status,
                    received_ms=received,
                    sha256=sha(raw),
                    bytes=len(raw),
                    date=response.headers.get("Date"),
                    content_type=response.headers.get("Content-Type"),
                    special_headers=special_headers,
                )
            with raw_path.open("xb") as stream:
                stream.write(raw)
            write_json(receipt_path, receipt)
            time.sleep(0.12)
        self.receipts.append(receipt)
        require(receipt["status"] == 200, f"public HTTP status {receipt['status']}: {route}")
        result = json.loads(raw, parse_float=str)
        if venue == "okx":
            require(
                isinstance(result, dict) and result.get("code") == "0",
                "OKX public API rejected request",
            )
            return result["data"]
        return result


def okx_bars(
    reader: PublicReader, symbol: str, kind: str, start: int, end: int
) -> list[tuple[int, list[str]]]:
    routes = {
        "trade": "history-candles",
        "spot": "history-candles",
        "mark": "history-mark-price-candles",
        "index": "history-index-candles",
    }
    route = "/api/v5/market/" + routes[kind]
    cursor = end
    found: dict[int, list[str]] = {}
    for _ in range(6):
        rows = reader.get("okx", route, dict(instId=symbol, bar="1m", after=cursor, limit=100))
        require(isinstance(rows, list) and bool(rows), f"empty OKX {kind} page")
        oldest = cursor
        for row in rows:
            stamp = int(row[0])
            oldest = min(oldest, stamp)
            require(str(row[-1]) == "1", "unconfirmed OKX candle")
            if start <= stamp < end:
                values = [decimal(v) for v in row[1:5]]
                require(stamp not in found or found[stamp] == values, "conflicting OKX duplicate")
                found[stamp] = values
        require(oldest < cursor, "OKX pagination made no progress")
        if oldest <= start:
            break
        cursor = oldest
    return sorted(found.items())


def gate_bars(
    reader: PublicReader, symbol: str, kind: str, start: int, end: int
) -> list[tuple[int, list[str]]]:
    params: dict[str, Any] = {"from": start // 1000, "to": (end - 1) // 1000, "interval": "1m"}
    if kind == "spot":
        params["currency_pair"] = symbol
        raw = reader.get("gate", "/api/v4/spot/candlesticks", params)
        return sorted(
            (int(row[0]) * 1000, [decimal(row[i]) for i in (5, 3, 4, 2)])
            for row in raw
            if start <= int(row[0]) * 1000 < end
        )
    params["contract"] = (kind + "_" if kind in ("mark", "index") else "") + symbol
    raw = reader.get("gate", "/api/v4/futures/usdt/candlesticks", params)
    return sorted(
        (int(Decimal(str(row["t"])) * 1000), [decimal(row[i]) for i in ("o", "h", "l", "c")])
        for row in raw
        if start <= int(Decimal(str(row["t"])) * 1000) < end
    )


def bars_file(
    path: Path, rows: list[tuple[int, list[str]]], start: int, end: int
) -> dict[str, Any]:
    require(
        [row[0] for row in rows] == list(range(start, end, MINUTE)),
        f"incomplete/duplicate minute coverage: {path.name}",
    )
    max_error = Decimal(0)
    with path.open("xb") as stream:
        for stamp, values in rows:
            exact = [Decimal(v) for v in values]
            o, h, low, c = exact
            require(min(exact) > 0 and low <= min(o, c) <= max(o, c) <= h, "invalid OHLC")
            raw = BAR.pack(stamp, *(float(v) for v in exact))
            rounded = BAR.unpack(raw)[1:]
            require(all(math.isfinite(v) and v > 0 for v in rounded), "float32 overflow/underflow")
            max_error = max(
                max_error,
                *(abs(Decimal.from_float(v) - e) for v, e in zip(rounded, exact, strict=True)),
            )
            stream.write(raw)
    return dict(
        path=path.name,
        sha256=sha(path.read_bytes()),
        records=len(rows),
        bytes=path.stat().st_size,
        format="little-endian int64 UTC open_ms + float32 OHLC",
        max_absolute_float32_error=decimal(max_error),
    )


def funding_rows(
    reader: PublicReader, venue: str, symbol: str, start: int, end: int
) -> tuple[list[tuple[int, int]], dict[str, Any]]:
    # Retrieve neighboring settlements too. This proves the requested short window
    # is inside the returned history, without inventing an eight-hour schedule.
    if venue == "okx":
        raw = reader.get(
            venue, "/api/v5/public/funding-rate-history", dict(instId=symbol, limit=100)
        )
        all_rows = [(int(r["fundingTime"]), r["realizedRate"]) for r in raw]
    else:
        raw = reader.get(
            venue, "/api/v4/futures/usdt/funding_rate", dict(contract=symbol, limit=100)
        )
        all_rows = [(int(r["t"]) * 1000, r["r"]) for r in raw]
    require(bool(all_rows), "funding history unavailable")
    require(
        min(t for t, _ in all_rows) <= start and max(t for t, _ in all_rows) >= end,
        "funding history does not bracket window",
    )
    decimals = [Decimal(str(rate)) for stamp, rate in all_rows if start <= stamp < end]
    require(all(rate.is_finite() for rate in decimals), "invalid funding rate")
    places = max((max(0, -int(rate.as_tuple().exponent)) for rate in decimals), default=0)
    require(places <= 18, "funding exceeds exact 1e-18 encoding")
    scale = 10**places
    found: dict[int, int] = {}
    for stamp, rate in all_rows:
        if start <= stamp < end:
            scaled = Decimal(str(rate)) * scale
            require(scaled == scaled.to_integral_value(), "funding is not exactly representable")
            value = int(scaled)
            require(-(2**63) <= value < 2**63, "funding encoding overflow")
            require(stamp not in found or found[stamp] == value, "conflicting funding event")
            found[stamp] = value
    return sorted(found.items()), dict(
        coverage_start_ms=start,
        coverage_end_ms=end,
        rate_scale=scale,
        coverage_basis="untruncated public history brackets entire short window",
        observed_first_ms=min(t for t, _ in all_rows),
        observed_last_ms=max(t for t, _ in all_rows),
    )


def rules(
    reader: PublicReader, venue: str, base: str, symbol: str, taker_fee: str, liquidation_fee: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    if venue == "gate":
        meta = reader.get(venue, "/api/v4/futures/usdt/contracts/" + symbol, {})
        tiers = reader.get(venue, "/api/v4/futures/usdt/risk_limit_tiers", dict(contract=symbol))
        require(
            meta["name"] == symbol and meta["type"] == "direct", "expected Gate linear contract"
        )
        rows = [
            dict(
                cap=decimal(t["risk_limit"]),
                initial_rate=decimal(t["initial_rate"]),
                maintenance_rate=decimal(t["maintenance_rate"]),
                maintenance_deduction=decimal(t["deduction"]),
                max_leverage=decimal(t["leverage_max"]),
            )
            for t in tiers
        ]
        out: dict[str, Any] = dict(
            tick=decimal(meta["order_price_round"]),
            lot=decimal(meta["order_size_min"]),
            min_lots=decimal(meta["order_size_min"]),
            min_notional="0",
            multiplier=decimal(meta["quanto_multiplier"]),
            taker_fee=decimal(meta["taker_fee_rate"]),
            liquidation_fee=liquidation_fee,
            tier_unit="quote",
            tiers=rows,
            fee_quantum="0.00000001",
        )
        evidence = dict(
            instrument=meta,
            native_tiers=tiers,
            fee_basis="public current contract taker_fee_rate; historical fee tier unknown",
            liquidation_fee_basis="explicit scenario assumption",
            min_notional_basis="not exposed; assumed no extra notional minimum",
            lot_basis="minimum contract size used as conservative quantity increment",
        )
        if meta.get("launch_time"):
            evidence["instrument_from_ms"] = int(meta["launch_time"]) * 1000
    else:
        meta_rows = reader.get(
            venue, "/api/v5/public/instruments", dict(instType="SWAP", instId=symbol)
        )
        require(len(meta_rows) == 1, "OKX instrument not unique")
        meta = meta_rows[0]
        require(
            meta["ctType"] == "linear" and meta["settleCcy"] == "USDT" and meta["ctValCcy"] == base,
            "expected OKX base-valued linear USDT contract",
        )
        tiers = reader.get(
            venue,
            "/api/v5/public/position-tiers",
            dict(instType="SWAP", tdMode="isolated", instFamily=f"{base}-USDT"),
        )
        rows = [
            dict(
                cap=decimal(t["maxSz"]),
                initial_rate=decimal(t["imr"]),
                maintenance_rate=decimal(t["mmr"]),
                maintenance_deduction="0",
                max_leverage=decimal(t["maxLever"]),
            )
            for t in tiers
        ]
        multiplier = Decimal(meta["ctVal"]) * Decimal(meta.get("ctMult") or "1")
        out = dict(
            tick=decimal(meta["tickSz"]),
            lot=decimal(meta["lotSz"]),
            min_lots=decimal(meta["minSz"]),
            min_notional="0",
            multiplier=decimal(multiplier),
            taker_fee=taker_fee,
            liquidation_fee=liquidation_fee,
            tier_unit="contracts",
            tiers=rows,
            fee_quantum="0.00000001",
        )
        evidence = dict(
            instrument=meta,
            native_tiers=tiers,
            fee_basis="explicit scenario assumption; public market API is not account fee evidence",
            liquidation_fee_basis="explicit scenario assumption",
            min_notional_basis="not exposed; assumed no extra notional minimum",
            maintenance_deduction_basis="zero: whole-position MMR tier model",
        )
        if meta.get("listTime"):
            evidence["instrument_from_ms"] = int(meta["listTime"])
    require(0 < len(rows) <= 200, "invalid risk-tier count")
    require(
        Decimal(out["lot"]) > 0 and Decimal(out["min_lots"]) > 0,
        "unknown or nonpositive native minimum size",
    )
    rows.sort(key=lambda t: Decimal(t["cap"]))
    require(
        all(Decimal(a["cap"]) < Decimal(b["cap"]) for a, b in zip(rows, rows[1:], strict=False)),
        "nonunique risk-tier caps",
    )
    evidence["observed_ms"] = max(r["received_ms"] for r in reader.receipts[-2:])
    return out, evidence


def collect(
    root: Path,
    *,
    offline: bool,
    end_ms: int | None,
    hours: int,
    taker_fee: str,
    liquidation_fee: str,
    reuse_from: Path | None = None,
) -> dict[str, Any]:
    require(1 <= hours <= 8, "sample hours must be within 1..8")
    if not offline:
        root.mkdir(parents=True, exist_ok=False)
        (root / "raw").mkdir()
        if reuse_from is not None:
            source = reuse_from.resolve()
            require(source != root, "reuse requires a distinct directory")
            require(
                sum(p.stat().st_size for p in (source / "raw").iterdir()) <= 40 * 1024**2,
                "cached receipts exceed bounded import size",
            )
            shutil.copytree(source / "raw", root / "raw", dirs_exist_ok=True)
            shutil.copyfile(source / "config.json", root / "config.json")
    require(root.is_dir(), "import directory unavailable")
    reader = PublicReader(root, offline)
    datasets: list[str] = []
    failures: list[dict[str, str]] = []
    if offline or reuse_from is not None:
        config = json.loads((root / "config.json").read_text())
        start, end = config["start_ms"], config["end_ms"]
        taker_fee, liquidation_fee = config["taker_fee"], config["liquidation_fee"]
    else:
        okx_time = reader.get("okx", "/api/v5/public/time", {})
        gate_time = reader.get("gate", "/api/v4/spot/time", {})
        clock_ms = min(int(okx_time[0]["ts"]), int(gate_time["server_time"]) * 1000)
        # End at the preceding UTC funding-cycle boundary, with a settled event
        # available after/end of the window to establish history coverage.
        end = end_ms if end_ms is not None else (clock_ms // (8 * HOUR)) * (8 * HOUR)
        start = end - hours * HOUR
        require(
            end % MINUTE == 0 and end <= clock_ms - MINUTE,
            "end must precede latest completed minute",
        )
        write_json(
            root / "config.json",
            dict(
                schema="grid-public-futures-import-v1",
                start_ms=start,
                end_ms=end,
                taker_fee=taker_fee,
                liquidation_fee=liquidation_fee,
                max_requests=80,
                max_response_bytes=4 * 1024**2,
                max_total_bytes=32 * 1024**2,
                deadline_seconds=240,
                minutes=hours * 60,
                venues=list(HOSTS),
                bases=list(BASES),
            ),
        )
    generation = root / ("normalized-offline" if offline else "normalized")
    generation.mkdir(exist_ok=False)
    for venue in HOSTS:
        for base in BASES:
            symbol = f"{base}_USDT" if venue == "gate" else f"{base}-USDT-SWAP"
            destination = generation / f"{venue}-{base}"
            destination.mkdir()
            try:
                market_rules, evidence = rules(
                    reader, venue, base, symbol, taker_fee, liquidation_fee
                )
                write_json(destination / "rules-evidence.json", evidence)
                spot_symbol = f"{base}_USDT" if venue == "gate" else f"{base}-USDT"
                if venue == "gate":
                    spot_meta = reader.get(venue, "/api/v4/spot/currency_pairs/" + spot_symbol, {})
                else:
                    spot_meta = reader.get(
                        venue,
                        "/api/v5/public/instruments",
                        dict(instType="SPOT", instId=spot_symbol),
                    )
                write_json(destination / "spot-instrument.json", spot_meta)
                sources: dict[str, Any] = {}
                fetch = gate_bars if venue == "gate" else okx_bars
                for kind in ("trade", "mark", "spot", "index"):
                    candle_symbol = (
                        spot_symbol if kind in ("spot", "index") and venue == "okx" else symbol
                    )
                    data = fetch(reader, candle_symbol, kind, start, end)
                    sources[kind] = bars_file(destination / (kind + ".bin"), data, start, end)
                events, coverage = funding_rows(reader, venue, symbol, start, end)
                funding_file = destination / "funding.bin"
                with funding_file.open("xb") as stream:
                    for stamp, rate in events:
                        stream.write(FUNDING.pack(stamp, rate))
                source_funding = dict(
                    path=funding_file.name,
                    sha256=sha(funding_file.read_bytes()),
                    records=len(events),
                    **coverage,
                )
                manifest = dict(
                    schema="grid-futures-dataset-v1",
                    venue=venue,
                    symbol=symbol,
                    base=base,
                    settlement="USDT",
                    start_ms=start,
                    end_ms=end,
                    rules_from_ms=evidence["observed_ms"],
                    rule_basis="snapshot",
                    trade=sources["trade"],
                    mark=sources["mark"],
                    funding=source_funding,
                    rules=market_rules,
                    spot_reference=sources["spot"],
                    index_reference=sources["index"],
                    provenance=dict(
                        source="official public HTTPS REST",
                        raw_receipts="../../raw",
                        rules_evidence="rules-evidence.json",
                        assumption_based=True,
                        caveat=(
                            "Current rules applied counterfactually to earlier bars; fees may "
                            "be explicit assumptions; OHLC paths and liquidation execution "
                            "are research conventions."
                        ),
                    ),
                )
                if "instrument_from_ms" in evidence:
                    manifest["instrument_from_ms"] = evidence["instrument_from_ms"]
                write_json(destination / "dataset.json", manifest)
                datasets.append(str((destination / "dataset.json").relative_to(root)))
            except (ValueError, KeyError, TypeError, OSError) as error:
                failures.append(dict(venue=venue, base=base, error=str(error)[:300]))
    summary = dict(
        schema="grid-public-futures-import-result-v1",
        start_ms=start,
        end_ms=end,
        requests=reader.requests,
        downloaded_bytes=reader.bytes,
        datasets=datasets,
        failures=failures,
        status="complete" if len(datasets) == 4 else "incomplete",
        offline=offline,
    )
    write_json(generation / "summary.json", summary)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "output", type=Path, help="fresh directory outside repository and original datasets"
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="rebuild only from verified receipts into normalized-offline",
    )
    parser.add_argument("--end-ms", type=int)
    parser.add_argument(
        "--gate-year-snapshot",
        type=Path,
        help="Gate BTC only: import fixed 2025-11..2026-11 official year with this rules snapshot",
    )
    parser.add_argument(
        "--gate-validated-prefix",
        type=Path,
        help="offline: publish only an already validated complete archive prefix",
    )
    parser.add_argument(
        "--reuse-from",
        type=Path,
        help="reuse immutable raw receipts in a fresh output; fetch missing only",
    )
    parser.add_argument("--hours", type=int, default=8)
    parser.add_argument(
        "--taker-fee", default="0.0005", help="explicit OKX fee scenario; not account fee evidence"
    )
    parser.add_argument(
        "--liquidation-fee",
        default="0.0005",
        help="explicit liquidation fee scenario for both venues",
    )
    args = parser.parse_args()
    root = args.output.resolve()
    require(
        not root.is_relative_to(Path(__file__).resolve().parents[1]),
        "artifacts must remain outside repository",
    )
    require(not root.is_relative_to(Path("/opt/datasets")), "original datasets are immutable")
    if args.gate_validated_prefix is not None:
        require(args.gate_year_snapshot is not None, "prefix publication requires rules snapshot")
        print(
            json.dumps(
                publish_gate_prefix(args.gate_validated_prefix, root, args.gate_year_snapshot),
                sort_keys=True,
            )
        )
        return
    if args.gate_year_snapshot is not None:
        print(json.dumps(collect_gate_year(root, args.gate_year_snapshot), sort_keys=True))
        return
    taker_fee, liquidation_fee = decimal(args.taker_fee), decimal(args.liquidation_fee)
    require(
        all(Decimal(0) <= Decimal(v) < Decimal("0.1") for v in (taker_fee, liquidation_fee)),
        "invalid fee scenario",
    )
    summary = collect(
        root,
        offline=args.offline,
        end_ms=args.end_ms,
        hours=args.hours,
        taker_fee=taker_fee,
        liquidation_fee=liquidation_fee,
        reuse_from=args.reuse_from,
    )
    print(json.dumps(summary, sort_keys=True))
    if summary["status"] != "complete":
        raise SystemExit(2)


def file_sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def archive_rows(path: Path) -> Any:
    """Streaming decompression, retaining every raw gzip and refusing zip bombs."""
    decoded = 0
    with gzip.open(path, "rt", encoding="ascii", newline="") as stream:
        for count, line in enumerate(stream, 1):
            decoded += len(line)
            require(
                count <= 10_000_000 and decoded <= 1024**3 and len(line) <= 1024,
                "archive decompression bound exceeded",
            )
            row = next(csv.reader([line]))
            require(bool(row), "empty archive row")
            yield row


def timestamp_ns(raw: str) -> int:
    whole, _, fraction = raw.partition(".")
    require(
        whole.isdigit() and (not fraction or fraction.isdigit()) and len(fraction) <= 9,
        "invalid archive timestamp",
    )
    return int(whole) * 10**9 + int(fraction.ljust(9, "0") or "0")


def mark_minute_rows(
    path: Path, start: int, end: int
) -> tuple[list[tuple[int, list[str]]], dict[str, Any]]:
    bars: list[tuple[int, list[str]]] = []
    current = -1
    previous_ns = -1
    maximum_gap_ns = 0
    count = 0
    o = high = low = close = Decimal(0)
    for row in archive_rows(path):
        require(len(row) == 4, "unexpected mark archive columns")
        stamp_ns = timestamp_ns(row[0])
        require(stamp_ns > previous_ns, "duplicate or reversed mark observation")
        minute = (stamp_ns // (MINUTE * 10**6)) * MINUTE
        require(start <= minute < end, "mark observation outside archive month")
        if previous_ns >= 0:
            maximum_gap_ns = max(maximum_gap_ns, stamp_ns - previous_ns)
        previous_ns = stamp_ns
        price = Decimal(row[2])  # Native mark, never index or last traded price.
        require(price.is_finite() and price > 0, "invalid native mark")
        if minute != current:
            if current >= 0:
                bars.append((current, [decimal(v) for v in (o, high, low, close)]))
            require(minute == start + len(bars) * MINUTE, "missing native mark minute")
            current, o, high, low = minute, price, price, price
        high, low, close = max(high, price), min(low, price), price
        count += 1
    require(current >= 0, "empty mark archive")
    bars.append((current, [decimal(v) for v in (o, high, low, close)]))
    require(current == end - MINUTE, "incomplete mark month end")
    return bars, dict(
        observations=count,
        maximum_inter_observation_gap_ns=maximum_gap_ns,
        derivation=(
            "first/max/min/last native mark observations inside each UTC minute; "
            "no interpolation or previous-minute carry"
        ),
    )


def collect_gate_year(root: Path, snapshot: Path) -> dict[str, Any]:
    """Fixed authorized primary year, 36 archive GETs, 320 MiB compressed cap."""
    model = json.loads(snapshot.read_text())
    require(
        model.get("schema") == "grid-futures-dataset-v1"
        and model.get("venue") == "gate"
        and model.get("symbol") == "BTC_USDT"
        and model.get("rule_basis") == "snapshot",
        "expected Gate BTC snapshot dataset",
    )
    root.mkdir(parents=True, exist_ok=True)
    raw_dir = root / "raw"
    raw_dir.mkdir(exist_ok=True)
    normalized = root / "normalized"
    normalized.mkdir(exist_ok=False)
    write_json(
        root / "year-plan.json",
        dict(
            schema="grid-gate-year-import-v1",
            start="2025-11-01T00:00:00Z",
            end="2026-11-01T00:00:00Z",
            expected_minutes=525600,
            maximum_gets=36,
            maximum_compressed_bytes=320 * 1024**2,
            snapshot_path=str(snapshot.resolve()),
            snapshot_sha256=file_sha(snapshot),
        ),
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    deadline = time.monotonic() + 1200
    months = [(2025, 11), (2025, 12), *((2026, month) for month in range(1, 11))]
    receipts: list[dict[str, Any]] = []
    month_results: list[dict[str, Any]] = []
    funding: list[tuple[int, Decimal]] = []
    compressed = 0
    downloaded = 0
    requests = 0
    try:
        for year, month in months:
            month_start = dt.datetime(year, month, 1, tzinfo=dt.UTC)
            month_end = dt.datetime(year + (month == 12), month % 12 + 1, 1, tzinfo=dt.UTC)
            start, end = int(month_start.timestamp() * 1000), int(month_end.timestamp() * 1000)
            month_id = f"{year}{month:02d}"
            began = time.monotonic()
            sources: dict[str, Path] = {}
            for kind in ("candlesticks_1m", "mark_prices", "funding_applies"):
                require(
                    time.monotonic() < deadline and len(receipts) < 36,
                    "archive deadline/request cap exceeded",
                )
                url = f"https://download.gatedata.org/futures_usdt/{kind}/{month_id}/BTC_USDT-{month_id}.csv.gz"
                path = raw_dir / f"{kind}-{month_id}.csv.gz"
                receipt_path = path.with_suffix(".receipt.json")
                if receipt_path.exists():
                    receipt = json.loads(receipt_path.read_text())
                    require(
                        receipt["url"] == url and file_sha(path) == receipt["sha256"],
                        "archive receipt mismatch",
                    )
                else:
                    requests += 1
                    with opener.open(
                        urllib.request.Request(
                            url, method="GET", headers={"User-Agent": "grid-offline-research/1"}
                        ),
                        timeout=20,
                    ) as response:
                        size = int(response.headers.get("Content-Length", "0"))
                        require(
                            response.status == 200
                            and 0 < size <= 64 * 1024**2
                            and compressed + size <= 320 * 1024**2,
                            "archive size/status refused",
                        )
                        digest = hashlib.sha256()
                        actual = 0
                        with path.open("xb") as output:
                            while chunk := response.read(65536):
                                require(time.monotonic() < deadline, "archive deadline exceeded")
                                actual += len(chunk)
                                require(actual <= size, "archive exceeds Content-Length")
                                output.write(chunk)
                                digest.update(chunk)
                        require(actual == size, "truncated archive")
                        receipt = dict(
                            url=url,
                            method="GET",
                            status=response.status,
                            bytes=actual,
                            sha256=digest.hexdigest(),
                            received_ms=int(time.time() * 1000),
                            headers=dict(response.headers),
                        )
                        downloaded += actual
                    write_json(receipt_path, receipt)
                compressed += receipt["bytes"]
                require(compressed <= 320 * 1024**2, "archive aggregate byte cap exceeded")
                receipts.append(receipt)
                sources[kind] = path
            destination = normalized / month_id
            destination.mkdir()
            trade_rows = []
            for row in archive_rows(sources["candlesticks_1m"]):
                require(len(row) == 6, "unexpected trade archive columns")
                stamp_ns = timestamp_ns(row[0])
                require(stamp_ns % (MINUTE * 10**6) == 0, "unaligned trade minute")
                trade_rows.append((stamp_ns // 10**6, [decimal(row[i]) for i in (5, 3, 4, 2)]))
            trade_source = bars_file(destination / "trade.bin", trade_rows, start, end)
            mark_rows, mark_evidence = mark_minute_rows(sources["mark_prices"], start, end)
            mark_source = bars_file(destination / "mark.bin", mark_rows, start, end)
            month_funding = 0
            for row in archive_rows(sources["funding_applies"]):
                require(len(row) == 2, "unexpected funding archive columns")
                stamp_ns = timestamp_ns(row[0])
                require(stamp_ns % 10**6 == 0, "funding timestamp exceeds milliseconds")
                stamp, rate = stamp_ns // 10**6, Decimal(row[1])
                require(start <= stamp < end and rate.is_finite(), "invalid funding event")
                require(not funding or funding[-1][0] < stamp, "funding chronology conflict")
                funding.append((stamp, rate))
                month_funding += 1
            item = dict(
                month=month_id,
                trade=trade_source,
                mark=mark_source,
                mark_evidence=mark_evidence,
                funding_events=month_funding,
                seconds=time.monotonic() - began,
            )
            write_json(destination / "validation.json", item)
            month_results.append(item)
            print(json.dumps(dict(progress="month_validated", **item)), flush=True)
        start, end = 1761955200000, 1793491200000
        require((end - start) // MINUTE == 525600, "primary year changed")
        combined: dict[str, Any] = {}
        for kind in ("trade", "mark"):
            path = normalized / (kind + ".bin")
            with path.open("xb") as output:
                for item in month_results:
                    with (normalized / str(item["month"]) / (kind + ".bin")).open("rb") as source:
                        shutil.copyfileobj(source, output, length=1024 * 1024)
            require(path.stat().st_size == 525600 * BAR.size, "year minute count mismatch")
            combined[kind] = dict(path=path.name, sha256=file_sha(path), records=525600)
        require(
            bool(funding) and funding[0][0] == start and funding[-1][0] >= end - 8 * HOUR,
            "funding endpoints do not cover year",
        )
        gaps: dict[int, int] = {}
        for a, b in zip(funding, funding[1:], strict=False):
            gap = b[0] - a[0]
            require(0 < gap <= 8 * HOUR, "funding history has gap above eight hours")
            gaps[gap] = gaps.get(gap, 0) + 1
        places = max(max(0, -int(rate.as_tuple().exponent)) for _, rate in funding)
        require(places <= 18, "funding precision exceeds 1e-18")
        scale = 10**places
        funding_path = normalized / "funding.bin"
        with funding_path.open("xb") as output:
            for stamp, rate in funding:
                exact = rate * scale
                require(
                    exact == exact.to_integral_value() and -(2**63) <= exact < 2**63,
                    "funding integer is unrepresentable",
                )
                output.write(FUNDING.pack(stamp, int(exact)))
        source_funding = dict(
            path="funding.bin",
            sha256=file_sha(funding_path),
            rate_scale=scale,
            records=len(funding),
            coverage_start_ms=start,
            coverage_end_ms=end,
        )
        dataset = {
            key: model[key]
            for key in (
                "schema",
                "venue",
                "symbol",
                "base",
                "settlement",
                "rules",
                "rules_from_ms",
                "rule_basis",
            )
        }
        dataset.update(
            start_ms=start,
            end_ms=end,
            trade=combined["trade"],
            mark=combined["mark"],
            funding=source_funding,
            provenance=dict(
                source="official Gate monthly gzip archives",
                rule_basis=(
                    "frozen present-day snapshot applied counterfactually; not historical tiers"
                ),
                snapshot_sha256=file_sha(snapshot),
                archive_receipts="../archive-receipts.json",
                mark_derivation=(
                    "per-minute OHLC over native timestamped mark observations; no fill forward"
                ),
            ),
        )
        if "instrument_from_ms" in model:
            dataset["instrument_from_ms"] = model["instrument_from_ms"]
        write_json(normalized / "dataset.json", dataset)
        result = dict(
            status="complete",
            dataset=str(normalized / "dataset.json"),
            minutes=525600,
            funding_events=len(funding),
            funding_gap_histogram_ms=gaps,
            compressed_bytes=compressed,
            new_requests=requests,
            downloaded_bytes=downloaded,
            months=month_results,
        )
    except Exception as error:
        result = dict(
            status="incomplete",
            error=str(error)[:500],
            compressed_bytes=compressed,
            new_requests=requests,
            downloaded_bytes=downloaded,
            validated_months=month_results,
        )
        write_json(root / "archive-receipts.json", receipts)
        write_json(root / "summary.json", result)
        raise
    write_json(root / "archive-receipts.json", receipts)
    write_json(root / "summary.json", result)
    return result


def publish_gate_prefix(source: Path, root: Path, snapshot: Path) -> dict[str, Any]:
    """Publish a distinct partial-period dataset; never relabel the year as complete."""
    summary_path = source / "summary.json"
    summary = json.loads(summary_path.read_text())
    year_plan = json.loads((source / "year-plan.json").read_text())
    require(
        file_sha(snapshot) == year_plan["snapshot_sha256"],
        "prefix rules differ from the frozen primary-year snapshot",
    )
    months = summary.get("validated_months", [])
    require(
        summary["status"] == "incomplete" and 0 < len(months) < 12,
        "expected preserved incomplete-year validation",
    )
    model = json.loads(snapshot.read_text())
    require(
        model["venue"] == "gate"
        and model["symbol"] == "BTC_USDT"
        and model["rule_basis"] == "snapshot",
        "invalid prefix rule source",
    )
    root.mkdir(parents=True, exist_ok=False)
    first = months[0]["month"]
    last = months[-1]["month"]
    first_date = dt.datetime.strptime(first, "%Y%m").replace(tzinfo=dt.UTC)
    last_date = dt.datetime.strptime(last, "%Y%m").replace(tzinfo=dt.UTC)
    end_date = dt.datetime(
        last_date.year + (last_date.month == 12), last_date.month % 12 + 1, 1, tzinfo=dt.UTC
    )
    start, end = int(first_date.timestamp() * 1000), int(end_date.timestamp() * 1000)
    expected = (end - start) // MINUTE
    require(
        sum(item["trade"]["records"] for item in months) == expected,
        "validated prefix calendar has gaps",
    )
    sources: dict[str, Any] = {}
    for kind in ("trade", "mark"):
        output_path = root / (kind + ".bin")
        previous = start - MINUTE
        with output_path.open("xb") as output:
            for item in months:
                path = source / "normalized" / item["month"] / (kind + ".bin")
                require(file_sha(path) == item[kind]["sha256"], "validated prefix changed")
                with path.open("rb") as stream:
                    while raw := stream.read(BAR.size):
                        require(len(raw) == BAR.size, "partial prefix record")
                        stamp = BAR.unpack(raw)[0]
                        require(stamp == previous + MINUTE, "prefix timestamp gap")
                        previous = stamp
                        output.write(raw)
        require(
            previous == end - MINUTE and output_path.stat().st_size == expected * BAR.size,
            "prefix endpoint mismatch",
        )
        sources[kind] = dict(path=output_path.name, sha256=file_sha(output_path), records=expected)
    receipts = json.loads((source / "archive-receipts.json").read_text())
    funding: list[tuple[int, Decimal]] = []
    for item in months:
        month = item["month"]
        path = source / "raw" / f"funding_applies-{month}.csv.gz"
        receipt = next(r for r in receipts if f"funding_applies/{month}/" in r["url"])
        require(file_sha(path) == receipt["sha256"], "funding archive changed")
        for row in archive_rows(path):
            stamp_ns = timestamp_ns(row[0])
            require(len(row) == 2 and stamp_ns % 10**6 == 0, "invalid funding record")
            stamp, rate = stamp_ns // 10**6, Decimal(row[1])
            require(start <= stamp < end and rate.is_finite(), "invalid prefix funding")
            require(
                not funding or 0 < stamp - funding[-1][0] <= 8 * HOUR,
                "prefix funding chronology or coverage gap",
            )
            funding.append((stamp, rate))
    require(
        bool(funding) and funding[0][0] == start and funding[-1][0] >= end - 8 * HOUR,
        "prefix funding endpoints incomplete",
    )
    places = max(max(0, -int(rate.as_tuple().exponent)) for _, rate in funding)
    require(places <= 18, "prefix funding precision exceeds supported scale")
    scale = 10**places
    funding_path = root / "funding.bin"
    with funding_path.open("xb") as output:
        for stamp, rate in funding:
            scaled = rate * scale
            require(
                scaled == scaled.to_integral_value() and -(2**63) <= scaled < 2**63,
                "prefix funding rate unrepresentable",
            )
            output.write(FUNDING.pack(stamp, int(scaled)))
    dataset = {
        key: model[key]
        for key in (
            "schema",
            "venue",
            "symbol",
            "base",
            "settlement",
            "rules",
            "rules_from_ms",
            "rule_basis",
        )
    }
    dataset.update(
        start_ms=start,
        end_ms=end,
        trade=sources["trade"],
        mark=sources["mark"],
        funding=dict(
            path="funding.bin",
            sha256=file_sha(funding_path),
            records=len(funding),
            rate_scale=scale,
            coverage_start_ms=start,
            coverage_end_ms=end,
        ),
        provenance=dict(
            source="strictly complete prefix of incomplete official archive year",
            parent_summary=str(summary_path.resolve()),
            parent_summary_sha256=file_sha(summary_path),
            snapshot_sha256=file_sha(snapshot),
            snapshot="rules-snapshot.json",
            year_objective="NOT MET: five missing native mark minutes in March",
            mark_derivation="per-minute OHLC over native mark observations",
            assumption_based=True,
        ),
    )
    if "instrument_from_ms" in model:
        dataset["instrument_from_ms"] = model["instrument_from_ms"]
    write_json(root / "rules-snapshot.json", model)
    write_json(root / "dataset.json", dataset)
    result = dict(
        status="complete_prefix",
        start_ms=start,
        end_ms=end,
        minutes=expected,
        funding_events=len(funding),
        dataset=str(root / "dataset.json"),
        year_objective="NOT MET",
    )
    write_json(root / "summary.json", result)
    return result


if __name__ == "__main__":
    main()
