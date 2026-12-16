"""Bounded public derivatives inventory; never an order or account transport.

CCXT owns market and observation parsing. Raw HTTP responses and their hashes are
retained outside Git. A catalogue match or a current funding quote is not an
admitted historical replay dataset. The Gate/OKX importer performs that admission.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qsl, unquote, urlsplit

import aiohttp
import ccxt.async_support as ccxt  # type: ignore[import-untyped]

from grid.exchange.ccxt_transport import CCXT_VERSION, WireReply, decode_json

VENUES = ("okx", "htx", "gate", "xt", "bingx", "kucoin", "bitfinex")
DEFAULT_ROSTER = Path("/opt/grid-runs/flat-hour-20261122-0435/selection/preparation/manifest.json")
SCHEMA = "grid-public-futures-inventory-v1"
DOCUMENTATION = {
    "okx": "https://www.okx.com/docs-v5/en/",
    "htx": "https://huobiapi.github.io/docs/usdt_swap/v1/en/",
    "gate": "https://www.gate.com/docs/developers/apiv4/en/futures/",
    "xt": "https://doc.xt.com/docs/futures/MarketData/get-configuration-information-for-listed-and-tradeable-symbols",
    "bingx": "https://bingx-api.github.io/docs-v3/#/en/Swap/Market%20Data/Contract%20Information",
    "kucoin": "https://www.kucoin.com/docs-new/rest/futures-trading/market-data/get-all-symbols",
    "bitfinex": "https://docs.bitfinex.com/reference/rest-public-conf",
}
HOSTS = {
    "okx": "www.okx.com",
    "htx": "api.hbdm.com",
    "gate": "api.gateio.ws",
    "xt": "fapi.xt.com",
    "bingx": "open-api.bingx.com",
    "kucoin": "api-futures.kucoin.com",
    "bitfinex": "api-pub.bitfinex.com",
}
CAPABILITIES = (
    "fetchOHLCV",
    "fetchMarkOHLCV",
    "fetchIndexOHLCV",
    "fetchFundingRate",
    "fetchFundingRates",
    "fetchFundingRateHistory",
    "fetchOpenInterest",
    "fetchOpenInterestHistory",
    "fetchTrades",
    "fetchOrderBook",
    "fetchLeverageTiers",
    "fetchMarketLeverageTiers",
)


class ProbeError(ValueError):
    """Safe fixed reason, without an SDK response or credential-bearing URL."""


@dataclass(frozen=True)
class ProbeLimits:
    requests: int = 32
    timeout_seconds: int = 8
    total_seconds: int = 120
    response_bytes: int = 8 * 1024 * 1024
    total_bytes: int = 32 * 1024 * 1024
    requests_per_venue: int = 6

    def validate(self) -> None:
        for value, minimum, maximum in (
            (self.requests, 1, 40),
            (self.timeout_seconds, 1, 15),
            (self.total_seconds, 1, 180),
            (self.response_bytes, 1024, 8 * 1024 * 1024),
            (self.total_bytes, 1024, 64 * 1024 * 1024),
            (self.requests_per_venue, 1, 8),
        ):
            if type(value) is not int or not minimum <= value <= maximum:
                raise ProbeError("INVALID_PROBE_LIMIT")
        if self.response_bytes > self.total_bytes:
            raise ProbeError("INVALID_BYTE_LIMIT")


def _numbers(values: Mapping[str, str], keys: set[str]) -> None:
    for key in keys & values.keys():
        if not re.fullmatch(r"[0-9]{1,16}", values[key]):
            raise ProbeError("PUBLIC_ENDPOINT_REFUSED")


def check_endpoint(
    venue: str, url: str, method: str = "GET", headers: object = None, body: object = None
) -> str:
    """Exact public paths, fixed BTC/ETH samples and tiny observation windows."""
    if venue not in VENUES or method != "GET" or body is not None or len(url) > 1024:
        raise ProbeError("PUBLIC_ENDPOINT_REFUSED")
    if headers not in (None, {}, {"Content-Type": "application/json"}) and not (
        venue == "gate" and headers == {"X-Gate-Size-Decimal": "1"}
    ):
        raise ProbeError("PUBLIC_HEADERS_REFUSED")
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.netloc != HOSTS[venue]
        or parsed.username
        or parsed.password
        or parsed.fragment
    ):
        raise ProbeError("PUBLIC_ENDPOINT_REFUSED")
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    query = dict(pairs)
    if len(query) != len(pairs):
        raise ProbeError("DUPLICATE_QUERY_PARAMETER")
    if (
        venue == "bingx"
        and "timestamp" in query
        and not re.fullmatch(r"[0-9]{13}", query.pop("timestamp"))
    ):
        raise ProbeError("PUBLIC_ENDPOINT_REFUSED")
    path = unquote(parsed.path)
    catalogues = {
        "okx": ("/api/v5/public/instruments", {"instType": "SWAP"}),
        "htx": ("/linear-swap-api/v1/swap_contract_info", {"business_type": "swap"}),
        "gate": ("/api/v4/futures/usdt/contracts", {}),
        "xt": ("/future/market/v1/public/symbol/list", {}),
        "bingx": ("/openApi/swap/v2/quote/contracts", {}),
        "kucoin": ("/api/v1/contracts/active", {}),
        "bitfinex": ("/v2/conf/pub:info:pair:futures", {}),
    }
    if (path, query) == catalogues[venue]:
        return "catalogue"
    if venue == "bitfinex" and path == "/v2/conf/pub:list:pair:futures" and not query:
        return "listing"
    # Gate/OKX sample histories belong to the separately bounded importer.
    if venue in {"okx", "gate"}:
        raise ProbeError("PUBLIC_ENDPOINT_REFUSED")
    if venue == "htx":
        symbol = query.get("contract_code")
        if symbol not in {"BTC-USDT", "ETH-USDT"}:
            raise ProbeError("SAMPLE_SYMBOL_REFUSED")
        if path == "/v5/market/funding_rate" and set(query) == {"contract_code"}:
            return "funding_quote"
        if path == "/linear-swap-ex/market/history/kline":
            if (
                not set(query) <= {"contract_code", "period", "size", "from", "to"}
                or query.get("period") != "1min"
                or query.get("size") != "2"
            ):
                raise ProbeError("SAMPLE_WINDOW_REFUSED")
            _numbers(query, {"from", "to"})
            if (
                "from" in query
                and "to" in query
                and not 0 <= int(query["to"]) - int(query["from"]) <= 120
            ):
                raise ProbeError("SAMPLE_WINDOW_REFUSED")
            return "execution_candles"
    elif venue == "xt":
        if query.get("symbol") not in {"btc_usdt", "eth_usdt"}:
            raise ProbeError("SAMPLE_SYMBOL_REFUSED")
        if path == "/future/market/v1/public/q/funding-rate" and set(query) == {"symbol"}:
            return "funding_quote"
        if (
            path == "/future/market/v1/public/q/kline"
            and set(query) == {"symbol", "interval", "limit"}
            and query["interval"] == "1m"
            and query["limit"] == "2"
        ):
            return "execution_candles"
    elif venue == "bingx":
        if query.get("symbol") not in {"BTC-USDT", "ETH-USDT"}:
            raise ProbeError("SAMPLE_SYMBOL_REFUSED")
        if path == "/openApi/swap/v2/quote/premiumIndex" and set(query) == {"symbol"}:
            return "funding_quote"
        if (
            path == "/openApi/swap/v3/quote/klines"
            and set(query) == {"symbol", "interval", "limit"}
            and query["interval"] == "1m"
            and query["limit"] == "2"
        ):
            return "execution_candles"
    elif venue == "kucoin":
        if (
            path
            in {
                "/api/v1/funding-rate/XBTUSDTM/current",
                "/api/v1/funding-rate/ETHUSDTM/current",
            }
            and not query
        ):
            return "funding_quote"
        if path == "/api/v1/kline/query":
            _numbers(query, {"from", "to", "granularity"})
            if (
                set(query) == {"symbol", "granularity", "from", "to"}
                and query["symbol"] in {"XBTUSDTM", "ETHUSDTM"}
                and query["granularity"] == "1"
                and 0 <= int(query["to"]) - int(query["from"]) <= 120_000
            ):
                return "execution_candles"
    elif venue == "bitfinex":
        symbols = {"tBTCF0:USTF0", "tETHF0:USTF0"}
        if path == "/v2/status/deriv" and set(query) == {"keys"} and query["keys"] in symbols:
            return "funding_quote"
        if path in {f"/v2/candles/trade:1m:{symbol}/hist" for symbol in symbols} and query == {
            "limit": "2"
        }:
            return "execution_candles"
    raise ProbeError("PUBLIC_ENDPOINT_REFUSED")


class PublicWire(Protocol):
    async def get(self, url: str, limits: ProbeLimits) -> WireReply: ...
    async def close(self) -> None: ...


class HTTPWire:
    def __init__(self) -> None:
        self.session: aiohttp.ClientSession | None = None

    async def get(self, url: str, limits: ProbeLimits) -> WireReply:
        if self.session is None:
            self.session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(limit=1, limit_per_host=1),
                trust_env=False,
                cookie_jar=aiohttp.DummyCookieJar(),
            )
        headers = {"X-Gate-Size-Decimal": "1"} if urlsplit(url).netloc == HOSTS["gate"] else {}
        async with self.session.get(
            url,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=limits.timeout_seconds),
            allow_redirects=False,
        ) as response:
            raw = bytearray()
            async for block in response.content.iter_chunked(16 * 1024):
                if len(raw) + len(block) > limits.response_bytes:
                    raise ProbeError("RESPONSE_BYTE_LIMIT")
                raw.extend(block)
            return WireReply(response.status, bytes(raw))

    async def close(self) -> None:
        if self.session is not None:
            await self.session.close()
            self.session = None


def safe_reason(error: Exception) -> str:
    if isinstance(error, ProbeError):
        return str(error)
    if isinstance(error, TimeoutError):
        return "TIMEOUT"
    if isinstance(error, aiohttp.ClientError):
        return "TRANSPORT_UNAVAILABLE"
    if isinstance(error, ccxt.NotSupported):
        return "SDK_UNSUPPORTED"
    if isinstance(error, ccxt.BaseError):
        return "SDK_RESPONSE_REJECTED"
    return "INVALID_OR_UNSUPPORTED_RESPONSE"


def save_new(path: Path, value: object) -> None:
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


class Probe:
    def __init__(self, output: Path, limits: ProbeLimits, wire: PublicWire) -> None:
        limits.validate()
        self.output, self.limits, self.wire = output, limits, wire
        self.started = time.monotonic()
        self.bytes = 0
        self.byte_allowance_consumed = 0
        self.events: list[dict[str, Any]] = []
        self.halted: set[str] = set()

    async def fetch(
        self,
        venue: str,
        url: str,
        method: str = "GET",
        headers: object = None,
        body: object = None,
    ) -> Any:
        kind = check_endpoint(venue, url, method, headers, body)
        if venue in self.halted:
            raise ProbeError("VENUE_PROBE_STOPPED")
        count = sum(event["venue"] == venue for event in self.events)
        if (
            len(self.events) >= self.limits.requests
            or count >= self.limits.requests_per_venue
            or time.monotonic() - self.started >= self.limits.total_seconds
            or self.byte_allowance_consumed >= self.limits.total_bytes
        ):
            raise ProbeError("PROBE_BUDGET_EXHAUSTED")
        event: dict[str, Any] = {
            "venue": venue,
            "kind": kind,
            "url": url,
            "method": "GET",
            "observed_utc": datetime.now(UTC).isoformat(),
            "status": "ATTEMPTED",
        }
        self.events.append(event)  # Failures consume request budget too.
        began = time.monotonic()
        request_limits = replace(
            self.limits,
            response_bytes=min(
                self.limits.response_bytes,
                self.limits.total_bytes - self.byte_allowance_consumed,
            ),
        )
        received = False
        try:
            remaining = self.limits.total_seconds - (began - self.started)
            async with asyncio.timeout(min(self.limits.timeout_seconds, remaining)):
                reply = await self.wire.get(url, request_limits)
            received = True
            self.bytes += len(reply.body)
            self.byte_allowance_consumed += len(reply.body)
            if (
                len(reply.body) > request_limits.response_bytes
                or self.bytes > self.limits.total_bytes
            ):
                raise ProbeError("PROBE_BYTE_LIMIT")
            path = self.output / f"response-{len(self.events):03d}-{venue}.bin"
            with path.open("xb") as stream:
                stream.write(reply.body)
                stream.flush()
                os.fsync(stream.fileno())
            event.update(
                http_status=reply.status,
                bytes=len(reply.body),
                path=str(path),
                sha256=hashlib.sha256(reply.body).hexdigest(),
            )
            if reply.status != 200:
                raise ProbeError(f"HTTP_{reply.status}")
            parsed = decode_json(reply.body, self.limits.response_bytes)
            event["status"] = "RECEIVED"
            return parsed
        except Exception as error:
            if not received:
                # The wire may fail after reading part of a response. Charge its
                # whole reserved allowance rather than invent an exact byte count.
                self.byte_allowance_consumed += request_limits.response_bytes
                event["byte_allowance_charged"] = request_limits.response_bytes
            self.halted.add(venue)
            event.update(status="FAILED", reason=safe_reason(error))
            raise
        finally:
            event["elapsed_ms"] = round((time.monotonic() - began) * 1000)
            save_new(self.output / f"response-{len(self.events):03d}-{venue}.json", event)


def read_roster(path: Path, *, expected_assets: int = 92) -> tuple[list[str], str]:
    if path.stat().st_size > 8 * 1024 * 1024:
        raise ProbeError("ROSTER_TOO_LARGE")
    raw = path.read_bytes()
    manifest = decode_json(raw, 8 * 1024 * 1024)
    sources = manifest.get("sources") if isinstance(manifest, dict) else None
    if not isinstance(sources, list) or not 1 <= len(sources) <= 2048:
        raise ProbeError("INVALID_ROSTER")
    assets = set()
    for source in sources:
        symbol = source.get("symbol") if isinstance(source, dict) else None
        if (
            not isinstance(symbol, str)
            or symbol.count("/") != 1
            or not symbol.endswith("/USDT")
            or not 1 <= len(symbol.split("/")[0]) <= 32
            or not symbol.split("/")[0].isalnum()
        ):
            raise ProbeError("ROSTER_REQUIRES_USDT_SPOT_SYMBOLS")
        assets.add(symbol.split("/")[0])
    if len(assets) != expected_assets:
        raise ProbeError("ACCEPTED_ASSET_COUNT_MISMATCH")
    return sorted(assets), hashlib.sha256(raw).hexdigest()


def normalized_market(market: Mapping[str, Any], venue: str) -> dict[str, Any]:
    keys = (
        "id",
        "symbol",
        "base",
        "quote",
        "settle",
        "baseId",
        "quoteId",
        "settleId",
        "type",
        "swap",
        "linear",
        "inverse",
        "active",
        "contractSize",
        "precision",
        "limits",
    )
    item = {key: market.get(key) for key in keys}
    blockers = [
        "HISTORICAL_EXECUTION_MARK_FUNDING_TAPES_NOT_ADMITTED",
        "HISTORICAL_RISK_TIER_VERSIONS_NOT_VERIFIED",
        "ACCOUNT_FEES_AND_EXECUTION_NOT_VERIFIED",
    ]
    if market.get("active") is not True:
        blockers.append("CONTRACT_INACTIVE_OR_UNKNOWN")
    if market.get("swap") is not True or market.get("linear") is not True:
        blockers.append("NOT_CONFIRMED_LINEAR_PERPETUAL")
    if market.get("quote") != "USDT" or market.get("settle") != "USDT":
        blockers.append("NOT_USDT_QUOTED_AND_SETTLED")
    try:
        size = Decimal(str(market.get("contractSize")))
        if not size.is_finite() or size <= 0:
            raise InvalidOperation
    except (InvalidOperation, ValueError):
        blockers.append("CONTRACT_SIZE_UNKNOWN")
    if venue == "bitfinex":
        blockers.append("DERIVATIVE_COLLATERAL_MAPPING_NOT_VERIFIED")
    item.update(
        catalogue_match=True,
        replay_admitted=False,
        live_admitted=False,
        blockers=blockers,
        contract_rules_observation="CURRENT_SNAPSHOT_NOT_HISTORICAL_RULES",
    )
    return item


def summarize_sample(kind: str, value: Any, now_ms: int) -> dict[str, Any]:
    if kind == "execution_candles":
        if not isinstance(value, list) or len(value) > 2:
            raise ProbeError("INVALID_CANDLE_SAMPLE")
        completed = []
        previous = -1
        for row in value:
            if not isinstance(row, list) or len(row) < 6 or type(row[0]) is not int:
                raise ProbeError("INVALID_CANDLE_SAMPLE")
            timestamp = row[0]
            numbers = [Decimal(str(x)) for x in row[1:5]]
            if (
                timestamp <= previous
                or timestamp % 60_000
                or timestamp <= 0
                or not all(x.is_finite() and x > 0 for x in numbers)
                or not numbers[2]
                <= min(numbers[0], numbers[3])
                <= max(numbers[0], numbers[3])
                <= numbers[1]
            ):
                raise ProbeError("INVALID_CANDLE_SAMPLE")
            previous = timestamp
            if timestamp + 60_000 <= now_ms:
                completed.append(row)
        return {
            "status": "OBSERVED_COMPLETED_CANDLES" if completed else "NO_COMPLETED_CANDLES",
            "data": completed,
            "first_ms": completed[0][0] if completed else None,
            "last_ms": completed[-1][0] if completed else None,
            "coverage": "BOUNDED_RECENT_SAMPLE_ONLY",
            "not_fill_evidence": True,
        }
    if not isinstance(value, dict):
        raise ProbeError("INVALID_FUNDING_SAMPLE")
    fields = (
        "symbol",
        "timestamp",
        "fundingTimestamp",
        "nextFundingTimestamp",
        "fundingRate",
        "markPrice",
        "indexPrice",
        "interestRate",
        "interval",
    )
    data = {field: value.get(field) for field in fields}
    for field in ("fundingRate", "markPrice", "indexPrice", "interestRate"):
        if data[field] is not None:
            number = Decimal(str(data[field]))
            if not number.is_finite() or field in {"markPrice", "indexPrice"} and number <= 0:
                raise ProbeError("INVALID_FUNDING_SAMPLE")
    if data["fundingRate"] is None:
        raise ProbeError("FUNDING_RATE_UNKNOWN")
    return {
        "status": "OBSERVED_CURRENT_FUNDING_QUOTE",
        "data": data,
        "settled_history_verified": False,
        "coverage": "CURRENT_OBSERVATION_ONLY",
        "mark_observed": data["markPrice"] is not None,
        "index_observed": data["indexPrice"] is not None,
    }


def make_client(venue: str) -> Any:
    if ccxt.__version__ != CCXT_VERSION:
        raise ProbeError("PINNED_CCXT_VERSION_MISMATCH")
    client = getattr(ccxt, venue)(
        {
            "enableRateLimit": True,
            "timeout": 8_000,
            "maxRetriesOnFailure": 0,
            "verbose": False,
            "enableLastHttpResponse": False,
            "enableLastJsonResponse": False,
            "enableLastResponseHeaders": False,
            "options": {
                "adjustForTimeDifference": False,
                "maxRetriesOnFailure": 0,
                "defaultType": "swap",
                "fetchMarkets": {"types": ["swap"]},
                "swap": {"fetchMarkets": {"settlementCurrencies": ["usdt"]}},
            },
        }
    )
    client.number = str
    client.has["fetchCurrencies"] = False
    if venue == "htx":
        client.urls["hostnames"]["contract"] = HOSTS[venue]
    return client


async def fetch_catalogue(client: Any, venue: str) -> list[dict[str, Any]]:
    if venue == "okx":
        result = await client.fetch_markets_by_type("swap")
    elif venue == "htx":
        result = await client.fetch_markets_by_type_and_sub_type(
            None, "linear", {"business_type": "swap"}
        )
    elif venue == "gate":
        result = await client.fetch_swap_markets()
    elif venue == "xt":
        raw = await client.publicLinearGetFutureMarketV1PublicSymbolList({})
        result = client.parse_markets(client.safe_list(raw, "result", []))
    elif venue == "bingx":
        result = await client.fetch_swap_markets({})
    elif venue == "kucoin":
        result = await client.fetch_contract_markets()
    else:
        result = await client.fetch_markets({"config": "pub:info:pair:futures"})
        listing = await client.publicGetConfConfig({"config": "pub:list:pair:futures"})
        if not isinstance(listing, list) or len(listing) != 1 or not isinstance(listing[0], list):
            raise ProbeError("INVALID_DERIVATIVE_LISTING")
        listed = {"t" + str(item) for item in listing[0]}
        for market in result:
            market["active"] = market.get("id") in listed
    if not isinstance(result, list) or not result or len(result) > 20_000:
        raise ProbeError("INVALID_CATALOGUE")
    if not all(isinstance(item, dict) for item in result):
        raise ProbeError("INVALID_CATALOGUE")
    return result


async def collect_inventory(
    output: Path,
    roster_manifest: Path = DEFAULT_ROSTER,
    limits: ProbeLimits | None = None,
    *,
    wire: PublicWire | None = None,
    client_factory: Callable[[str], Any] = make_client,
    expected_assets: int = 92,
    venues: Sequence[str] = VENUES,
) -> dict[str, Any]:
    limits = limits if limits is not None else ProbeLimits()
    limits.validate()
    if not venues or len(set(venues)) != len(venues) or not set(venues) <= set(VENUES):
        raise ProbeError("INVALID_VENUE_SELECTION")
    assets, roster_hash = read_roster(roster_manifest, expected_assets=expected_assets)
    output = output.absolute()
    resolved = output.resolve()
    for forbidden in (
        Path("/opt/datasets"),
        Path("/opt/module1_n"),
        Path("/opt/module_1_multi"),
        Path(__file__).resolve().parents[1],
    ):
        if resolved == forbidden or forbidden in resolved.parents:
            raise ProbeError("OUTPUT_MUST_BE_OUTSIDE_SOURCE_TREES")
    output.mkdir(parents=True, exist_ok=False)
    save_new(
        output / "request.json",
        {
            "schema": SCHEMA,
            "roster_manifest": str(roster_manifest),
            "roster_sha256": roster_hash,
            "assets": assets,
            "venues": list(venues),
            "limits": asdict(limits),
            "sample_assets": ["BTC", "ETH"],
            "sample_venues": [venue for venue in venues if venue not in {"okx", "gate"}],
            "created_utc": datetime.now(UTC).isoformat(),
        },
    )
    transport = wire if wire is not None else HTTPWire()
    probe = Probe(output, limits, transport)
    results: dict[str, Any] = {}
    try:
        for venue in venues:
            client = None
            record: dict[str, Any] = {
                "status": "NOT_OBSERVED",
                "documentation": DOCUMENTATION[venue],
                "sdk_version": ccxt.__version__,
                "sdk_capabilities": {},
                "capability_evidence": "SDK_DECLARATION_NOT_VENUE_ACCEPTANCE",
                "assets": {},
                "samples": {},
                "historical_dataset_admitted": False,
            }
            results[venue] = record
            try:
                client = client_factory(venue)
                record["sdk_capabilities"] = {
                    method: client.has.get(method) for method in CAPABILITIES
                }

                async def fetch(
                    url: str,
                    method: str = "GET",
                    headers: Any = None,
                    body: Any = None,
                    *,
                    _venue: str = venue,
                    _client: Any = client,
                ) -> Any:
                    response = await probe.fetch(_venue, url, method, headers, body)
                    _client.handle_errors(200, "", url, method, {}, "", response, {}, None)
                    return response

                client.fetch = fetch
                async with asyncio.timeout(
                    max(0.001, limits.total_seconds - (time.monotonic() - probe.started))
                ):
                    markets = await fetch_catalogue(client, venue)
                record.update(status="CATALOGUE_OBSERVED", catalogue_markets=len(markets))
                client.set_markets(markets)
                for asset in assets:
                    matched = [
                        market
                        for market in markets
                        if market.get("base") == asset and market.get("swap") is True
                    ]
                    record["assets"][asset] = {
                        "status": "CATALOGUE_MATCH" if matched else "NOT_IN_OBSERVED_CATALOGUE",
                        "contracts": [normalized_market(market, venue) for market in matched],
                        "identity_rule": (
                            "EXACT_CCXT_BASE_NO_NUMERIC_PREFIX_OR_TOKEN_ALIAS_INFERENCE"
                        ),
                    }
                if venue in {"okx", "gate"}:
                    record["samples_status"] = "SEPARATE_BOUNDED_GATE_OKX_IMPORTER"
                    continue
                for asset in ("BTC", "ETH"):
                    selected = [
                        market
                        for market in markets
                        if market.get("base") == asset
                        and market.get("swap") is True
                        and market.get("linear") is True
                        and market.get("quote") == "USDT"
                        and market.get("settle") == "USDT"
                        and market.get("active") is True
                    ]
                    if len(selected) != 1:
                        record["samples"][asset] = {"status": "NO_UNAMBIGUOUS_ACTIVE_USDT_CONTRACT"}
                        continue
                    symbol = selected[0]["symbol"]
                    samples: dict[str, Any] = {}
                    record["samples"][asset] = samples
                    for kind in ("execution_candles", "funding_quote"):
                        try:
                            async with asyncio.timeout(
                                max(
                                    0.001, limits.total_seconds - (time.monotonic() - probe.started)
                                )
                            ):
                                if kind == "execution_candles":
                                    value = await client.fetch_ohlcv(symbol, "1m", None, 2)
                                elif venue == "bitfinex":
                                    values = await client.fetch_funding_rates([symbol])
                                    value = values.get(symbol)
                                else:
                                    value = await client.fetch_funding_rate(symbol)
                            samples[kind] = summarize_sample(kind, value, int(time.time() * 1000))
                        except Exception as error:
                            samples[kind] = {"status": "NOT_VERIFIED", "reason": safe_reason(error)}
            except Exception as error:
                record.update(status="NOT_VERIFIED", reason=safe_reason(error))
                for asset in assets:
                    record["assets"].setdefault(
                        asset, {"status": "UNKNOWN_CATALOGUE_UNAVAILABLE", "contracts": []}
                    )
            finally:
                if client is not None:
                    await client.close()
    finally:
        await transport.close()
    result = {
        "schema": SCHEMA,
        "status": "OBSERVATION_COMPLETE",
        "observed_utc": datetime.now(UTC).isoformat(),
        "roster_sha256": roster_hash,
        "assets": assets,
        "venues": results,
        "requests": probe.events,
        "requests_attempted": len(probe.events),
        "response_bytes": probe.bytes,
        "byte_allowance_consumed": probe.byte_allowance_consumed,
        "elapsed_seconds": round(time.monotonic() - probe.started, 3),
        "historical_dataset_admitted": False,
        "live_enabled": False,
        "limitations": [
            "Catalogue presence does not certify token identity or historical availability.",
            "Current funding quotes are not verified settled funding events.",
            "Recent candles do not establish continuous historical coverage or fills.",
            "Failed and unqueried fields remain unknown; no missing price is invented.",
        ],
    }
    save_new(output / "inventory.json", result)
    return result


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["inventory"])
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--roster-manifest", type=Path, default=DEFAULT_ROSTER)
    parser.add_argument("--max-requests", type=int, default=32)
    parser.add_argument("--timeout-seconds", type=int, default=8)
    parser.add_argument("--total-seconds", type=int, default=120)
    parser.add_argument("--venues", choices=VENUES, nargs="+", default=VENUES)
    args = parser.parse_args(argv)
    try:
        result = asyncio.run(
            collect_inventory(
                args.output,
                args.roster_manifest,
                ProbeLimits(
                    requests=args.max_requests,
                    timeout_seconds=args.timeout_seconds,
                    total_seconds=args.total_seconds,
                ),
                venues=args.venues,
            )
        )
    except Exception as error:
        print(json.dumps({"status": "FAILED", "reason": safe_reason(error)}))
        return 1
    print(
        json.dumps(
            {
                "status": result["status"],
                "output": str(args.output),
                "requests_attempted": result["requests_attempted"],
                "response_bytes": result["response_bytes"],
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
