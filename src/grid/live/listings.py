"""Credential-free spot evidence for MR catalogue review and USDT execution."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from grid.config import VENUE_IDS
from grid.exchange.ccxt_transport import PublicWire
from grid.exchange.market_stream import PublicMarketStream
from grid.exchange.models import Failure, MarketObservation, ReadError, map_market
from grid.instruments import instrument_exclusion
from grid.live.feed import market_row
from grid.live.mr import MAX_LISTINGS_PER_VENUE
from grid.live.runtime import HOUR, identifier, integer
from grid.native.connection import PublicBoundary, PublicClient

_PACKAGED = Path(__file__).with_name("asset_identity_v1.json")
_REGISTRY = (
    _PACKAGED
    if _PACKAGED.is_file()
    else (Path(__file__).resolve().parents[3] / "research" / _PACKAGED.name)
)
_REVIEWED_SHA256 = "123e6deff8349310513bbeaf6777db5b4c34f0a80ec7c5478dd8a4cb5143d08b"
_BITFINEX_PAIR = re.compile(r"[A-Z0-9]{6}|[A-Z0-9]{1,32}:[A-Z0-9]{1,32}")


@dataclass(frozen=True)
class Catalogue:
    """Observations are keyed by symbol, paper market rows by venue:symbol."""

    venue: str
    observed_ms: int
    observations: dict[str, MarketObservation]
    markets: dict[str, dict[str, Any]]
    assets: dict[str, tuple[str, str]]
    epoch_starts: dict[str, int]
    pending: dict[str, tuple[int, dict[str, Any]]] = field(default_factory=dict)
    listing_observations: dict[str, MarketObservation] = field(default_factory=dict)


async def resolve_windows(cat: Catalogue, stream: PublicMarketStream) -> None:
    """Confirm only temporary holds. Never supply product approval or order permissions."""
    if not cat.pending:
        return
    if cat.venue not in ("xt", "bingx") or stream.venue != cat.venue:
        raise ValueError("misbound public activity source")
    pending = iter(cat.pending)
    refused = False

    async def worker() -> None:
        nonlocal refused
        for sym in pending:
            if refused:
                return
            mode, raw = cat.pending[sym]
            key = f"{cat.venue}:{sym}"
            old = cat.markets[key]
            if (
                stream.markets.get(sym) != cat.observations[sym]
                or raw.get("id") != old["raw_id"]
                or raw.get("symbol") != sym
                or old["observed_ms"] != cat.observed_ms
            ):
                continue
            try:
                async with asyncio.timeout(4):
                    stamp = await stream.activity_minute(
                        sym, cat.observed_ms - old["window_delay_ms"]
                    )
                if stamp is None:
                    continue
                result = market_row(
                    cat.venue,
                    old["account"],
                    raw,
                    mode,
                    cat.observed_ms,
                    {old["raw_id"]} if old["product_verified"] else set(),
                    paper=True,
                    paper_assume_limit_gtc=old.get("paper_order_assumption") == "xt_limit_gtc",
                    activity_ms=stamp,
                )
            except ReadError as exc:
                if exc.failure in (Failure.POLICY, Failure.RATE_LIMIT):
                    refused = True
                continue
            except (
                TimeoutError,
                ConnectionError,
                ValueError,
                KeyError,
                TypeError,
                ArithmeticError,
            ):
                continue
            if result is not None:
                updated, _ = result
                if updated["eligible"] and all(
                    updated.get(k) == v
                    for k, v in old.items()
                    if k not in ("asset", "eligible", "readiness", "rules")
                ):
                    updated["asset"] = old["asset"]
                    cat.markets[key] = updated

    # Bound the whole venue pass even if many instruments change status
    # together. Unresolved rows retain their hold until a later snapshot.
    try:
        async with asyncio.timeout(6), asyncio.TaskGroup() as group:
            for _ in range(min(4, len(cat.pending))):
                group.create_task(worker())
    except TimeoutError:
        pass
    cat.pending.clear()


def _identities(venue: str, hour: int) -> dict[str, tuple[str, int]]:
    # Same dated, reviewed events as the research input. Never silently fall
    # back to grouping all projects by ticker if the registry is missing.
    try:
        data = _REGISTRY.read_bytes()
    except OSError as exc:
        raise ValueError("reviewed asset identity registry unavailable") from exc
    if hashlib.sha256(data).hexdigest() != _REVIEWED_SHA256:
        raise ValueError("unreviewed asset identity registry")
    return {
        event["ticker"]: (event["asset_id"], event["at_ms"])
        for event in json.loads(data)["events"]
        if event["venue"] == venue and event["at_ms"] <= hour
    }


def _listing_observation(
    venue: str, symbol: str, row: dict[str, Any], mode: int, ids: Counter[str]
) -> MarketObservation | None:
    if (
        row.get("spot") is not True
        or row.get("active") is not True
        or row.get("contract") is True
        or row.get("security_listed") is True
    ):
        return None
    base, quote = row.get("base"), row.get("quote")
    if not isinstance(base, str) or not isinstance(quote, str):
        raise ValueError("missing all-quote spot identity")
    if instrument_exclusion(venue, base, row) or instrument_exclusion(venue, quote):
        return None
    if venue == "xt":
        info = row.get("info", {})
        if not isinstance(info, dict):
            raise ValueError("invalid XT listing metadata")
        plates, tags = info.get("plates", []), info.get("tags", [])
        if not (
            isinstance(plates, list)
            and all(type(code) is int for code in plates)
            and isinstance(tags, list)
            and all(isinstance(tag, str) for tag in tags)
        ):
            raise ValueError("invalid XT listing flags")
        if 284 in plates or any(tag.upper() == "STOCKS" for tag in tags):
            return None
    raw_id = row.get("id")
    if (
        not isinstance(raw_id, str)
        or re.fullmatch("[A-Za-z0-9_.:-]{1,128}", raw_id) is None
        or ids[raw_id] != 1
        or symbol != row.get("symbol")
        or symbol != f"{base}/{quote}"
        or any(c in base + quote for c in "/:")
    ):
        raise ValueError("ambiguous all-quote spot route")
    # A market's public route and identity do not prove its order terms.
    # Parse the exact identity fields without promoting partial LIMIT rules.
    return map_market(
        {
            k: row.get(k)
            for k in (
                "spot",
                "type",
                "contract",
                "swap",
                "future",
                "option",
                "settle",
                "active",
                "base",
                "quote",
                "symbol",
                "baseId",
                "quoteId",
                "id",
            )
        },
        venue,
        mode,
        1,
        0,
    )


def shape_catalogue(
    venue: str,
    account: str,
    verified: set[str],
    raw: dict[str, Any],
    mode: int,
    at: int,
    *,
    paper_assume_limit_gtc: bool = False,
    all_quote_listings: bool = False,
) -> Catalogue:
    """Build USDT trade rows and optionally a separate all-quote evidence roster."""
    if (
        venue not in VENUE_IDS
        or not isinstance(raw, dict)
        or not 1 <= len(raw) <= MAX_LISTINGS_PER_VENUE
    ):
        raise ValueError("invalid public spot catalogue")
    if not integer(at) or type(mode) is not int or mode not in (2, 3, 4):
        raise ValueError("invalid public spot catalogue metadata")
    identifier({"account": account}, "account")
    if not isinstance(verified, set) or not all(isinstance(x, str) and x for x in verified):
        raise ValueError("explicit verified product IDs required")
    identities = _identities(venue, at // HOUR * HOUR)
    result = Catalogue(venue, at, {}, {}, {}, {})
    # Never bind a product review or a public route to two symbols by raw ID.
    ids = Counter(
        row["id"]
        for row in raw.values()
        if isinstance(row, dict) and row.get("spot") is True and isinstance(row.get("id"), str)
    )
    for symbol, row in raw.items():
        if all_quote_listings and isinstance(row, dict):
            listed = _listing_observation(venue, symbol, row, mode, ids)
            if listed is not None:
                base, base_since = identities.get(listed.base, (listed.base, 0))
                quote, quote_since = identities.get(listed.quote, (listed.quote, 0))
                result.listing_observations[symbol] = listed
                result.assets[symbol] = (base, quote)
                result.epoch_starts[symbol] = max(base_since, quote_since)
        if (
            not isinstance(row, dict)
            or not isinstance(symbol, str)
            or symbol != row.get("symbol")
            or symbol.count("/") != 1
            or ":" in symbol
            or row.get("active") is not True
            or row.get("quote") != "USDT"
            or (venue == "xt" and row.get("info") is not None and not isinstance(row["info"], dict))
            or not isinstance(row.get("id"), str)
            or "/" in row["id"]
            or ids[row["id"]] != 1
        ):
            continue
        try:
            parsed = market_row(
                venue,
                account,
                row,
                mode,
                at,
                verified,
                paper=True,
                paper_assume_limit_gtc=paper_assume_limit_gtc,
            )
        except (ReadError, ValueError, KeyError, TypeError, ArithmeticError):
            # Unsupported products do not invalidate other independent observations.
            continue
        if parsed is None:
            continue
        market, obs = parsed
        base, since = identities.get(obs.base, (obs.base, 0))
        result.observations[symbol] = obs
        result.assets[symbol] = (base, obs.quote)
        if "window_start_ms" in market:
            result.pending[symbol] = mode, row
            if venue == "bingx":
                # A reused ticker cannot inherit candles from before a reported stop.
                since = max(since, market["window_start_ms"])
        result.epoch_starts[symbol] = since
        market["asset"] = base
        result.markets[market["id"]] = market
    if not result.observations:
        raise ValueError("no usable active spot USDT observations")
    return result


def _pair_set(table: list[Any]) -> set[str]:
    if any(not isinstance(key, str) or not _BITFINEX_PAIR.fullmatch(key) for key in table):
        raise PublicBoundary("invalid Bitfinex pair ID")
    result = set(table)
    if len(result) != len(table):
        raise PublicBoundary("duplicate Bitfinex listing")
    return result


def _listed_pairs(response: Any) -> tuple[list[Any], set[str]]:
    """Intersect Bitfinex Configs tables by exact native ID before CCXT normalizes symbols."""
    if (
        not isinstance(response, list)
        or len(response) != 3
        or any(not isinstance(table, list) or not 0 < len(table) <= 10_000 for table in response)
    ):
        raise PublicBoundary("invalid Bitfinex Configs response")
    pairs, listing, securities = response
    listed = _pair_set(listing)
    excluded = _pair_set(securities)
    seen: set[str] = set()
    matched = []
    for pair in pairs:
        if (
            not isinstance(pair, list)
            or len(pair) != 2
            or not isinstance(pair[0], str)
            or not _BITFINEX_PAIR.fullmatch(pair[0])
            or pair[0] in seen
            or not isinstance(pair[1], list)
        ):
            raise PublicBoundary("invalid or repeated Bitfinex pair metadata")
        seen.add(pair[0])
        if pair[0] in listed:
            matched.append(pair)
    if not matched:
        raise PublicBoundary("no confirmed Bitfinex exchange pairs")
    return matched, excluded


async def _bitfinex_markets(client: PublicClient) -> dict[str, Any]:
    # CCXT 4.5.91 marks every pair active and treats a second table as futures.
    # With this disposable client, obtain all three tables in one restricted GET and
    # pass only confirmed spot rows to the original fetch_markets parser.
    get_config = client.client.publicGetConfConfig
    confirmed: dict[str, bool] = {}

    async def exchange_pairs(params: dict[str, Any]) -> list[Any]:
        if confirmed or params != {"config": "pub:info:pair"}:
            raise PublicBoundary("unexpected Bitfinex catalogue request")
        response = await get_config(
            {"config": "pub:info:pair,pub:list:pair:exchange,pub:list:pair:securities"}
        )
        matches, securities = _listed_pairs(response)
        confirmed.update(("t" + pair[0], pair[0] in securities) for pair in matches)
        return [matches]

    client.client.publicGetConfConfig = exchange_pairs
    try:
        raw = await client.markets()
    finally:
        client.client.publicGetConfConfig = get_config
    if len(raw) != len(confirmed) or {row["id"] for row in raw.values()} != confirmed.keys():
        raise PublicBoundary("ambiguous Bitfinex symbol mapping")
    return {
        symbol: dict(row, exchange_listed=True, security_listed=confirmed[row["id"]])
        for symbol, row in raw.items()
    }


async def read_catalogue(
    venue: str,
    account: str,
    verified: set[str] | None = None,
    *,
    clock: Callable[[], int],
    audit: Callable[[dict[str, Any]], Awaitable[Any]],
    wire: PublicWire,
    paper_assume_limit_gtc: bool = False,
    all_quote_listings: bool = False,
) -> Catalogue:
    """A bounded public GET via the restricted CCXT client. No account access."""
    if venue not in VENUE_IDS:
        raise ValueError("unsupported public catalogue venue")
    if wire is None:
        raise ValueError("explicit public transport required")
    client = PublicClient(venue, audit, wire=wire)
    try:
        raw = await _bitfinex_markets(client) if venue == "bitfinex" else await client.markets()
        return shape_catalogue(
            venue,
            account,
            set() if verified is None else verified,
            raw,
            client.client.precisionMode,
            clock(),
            paper_assume_limit_gtc=paper_assume_limit_gtc,
            all_quote_listings=all_quote_listings,
        )
    except PublicBoundary as exc:
        raise ValueError("public catalogue read refused") from exc
    finally:
        await client.close()
