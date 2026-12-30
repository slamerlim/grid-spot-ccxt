"""Pinned CCXT public transport and bounded offline order dispatch.

The public factory has no credential parameters. Private SDK builders are tested
by the existing intercepted audit; this module accepts only the finite fake as
an order sender. A configuration flag cannot turn that fake into a real sender.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlsplit

import ccxt.async_support as ccxt  # type: ignore[import-untyped]

from grid.domain.market import PrecisionMode
from grid.exchange.adapter import ReadLimits
from grid.exchange.ccxt_transport import (
    CCXT_VERSION,
    HTTPWire,
    configure_exact_book_numbers,
    decode_json,
    normalize_book,
)
from grid.exchange.models import map_book, map_market
from grid.instruments import instrument_exclusion


class RuntimeOwner(Protocol):
    configuration: dict[str, Any]

    async def call(self, request: dict[str, Any]) -> Any: ...


class PublicBoundary(BaseException):
    """Prevent SDK fallback from turning a refused operation into another request."""


@dataclass(frozen=True)
class Budget:
    requests: int = 256
    bytes: int = 128 * 1024 * 1024
    seconds: int = 900
    response_bytes: int = 8 * 1024 * 1024


class PublicClient:
    def __init__(
        self,
        venue: str,
        audit: Callable[[dict[str, Any]], Awaitable[Any]],
        budget: Budget | None = None,
        *,
        wire: Any = None,
    ) -> None:
        budget = Budget() if budget is None else budget
        if ccxt.__version__ != CCXT_VERSION or venue not in ccxt.exchanges:
            raise ValueError("pinned official CCXT venue required")
        if not 1 <= budget.requests <= 256 or not 1 <= budget.seconds <= 900:
            raise ValueError("public validation budget exceeds approved limits")
        if (
            not 256 <= budget.response_bytes <= 8 * 1024 * 1024
            or not 1 <= budget.bytes <= 128 * 1024 * 1024
        ):
            raise ValueError("public byte budget exceeds approved limits")
        self.venue, self.budget, self.audit = venue, budget, audit
        self.requests = self.bytes = 0
        self.started, self.last_request = time.monotonic(), 0.0
        self.halted = False
        self._busy = asyncio.Lock()
        self._wire = wire if wire is not None else HTTPWire()
        options: dict[str, Any] = {
            "defaultType": "spot",
            "adjustForTimeDifference": False,
            "fetchMarkets": {"types": ["spot"], "fetchTickersFees": False},
        }
        if venue == "htx":
            options["fetchMarkets"] = {"types": {"spot": True, "linear": False, "inverse": False}}
        if venue == "bitfinex":
            options["fetchOrderBook"] = {"precision": "P0"}
        self.client: Any = getattr(ccxt, venue)(
            {
                "enableRateLimit": True,
                "timeout": 15000,
                "maxRetriesOnFailure": 0,
                "verbose": False,
                "enableLastHttpResponse": False,
                "enableLastJsonResponse": False,
                "enableLastResponseHeaders": False,
                "options": options,
            }
        )
        configure_exact_book_numbers(self.client)
        self.client.has["fetchCurrencies"] = False
        if venue in {"xt", "bingx"}:
            self.client.fetch_markets = self.client.fetch_spot_markets
        if venue == "gate":

            async def no_margin(params: Any) -> list[object]:
                return []

            self.client.publicMarginGetCurrencyPairs = no_margin

        def hosts(value: Any) -> set[str]:
            if isinstance(value, str):
                return {urlsplit(self.client.implode_hostname(value)).hostname or ""}
            if isinstance(value, dict):
                return set().union(*(hosts(item) for item in value.values()))
            return set()

        self._hosts = hosts(self.client.urls["api"])
        original = self.client.request

        async def public_request(
            path: str,
            api: Any = "public",
            method: str = "GET",
            params: Any = None,
            headers: Any = None,
            body: Any = None,
            config: Any = None,
        ) -> Any:
            tokens = [api] if isinstance(api, str) else api
            if not isinstance(tokens, list) or "public" not in tokens or "private" in tokens:
                raise PublicBoundary("nonpublic SDK method refused before signing")
            if method != "GET" or body is not None:
                raise PublicBoundary("only public GETs admitted")
            return await original(path, api, method, params or {}, config=config or {})

        self.client.request = public_request
        self.client.fetch = self._fetch

    async def _fetch(
        self, url: str, method: str = "GET", headers: Any = None, body: Any = None
    ) -> Any:
        parsed = urlsplit(url)
        if (
            method != "GET"
            or body is not None
            or parsed.scheme != "https"
            or parsed.username
            or parsed.password
            or parsed.fragment
            or parsed.hostname not in self._hosts
            or re.search(r"(?:signature|api.?key|secret|authorization)=", parsed.query, re.I)
            or headers not in (None, {}, {"Content-Type": "application/json"})
        ):
            raise PublicBoundary("invalid public transport request")
        if self.halted or self.requests >= self.budget.requests:
            raise PublicBoundary("public request budget exhausted")
        if time.monotonic() - self.started >= self.budget.seconds:
            raise PublicBoundary("public deadline exhausted")
        self.requests += 1
        receipt: dict[str, Any] = {
            "type": "audit",
            "kind": "public_http",
            "venue": self.venue,
            "path": parsed.path,
            "attempt": self.requests,
            "observed_ms": time.time_ns() // 1_000_000,
            "status": None,
            "bytes": 0,
        }

        async def pace() -> None:
            delay = 1 - (time.monotonic() - self.last_request)
            if delay > 0:
                await asyncio.sleep(delay)
            self.last_request = time.monotonic()
            if self.last_request - self.started >= self.budget.seconds:
                raise PublicBoundary("public deadline exhausted")

        async def before_direct() -> None:
            nonlocal receipt
            if self.halted or self.requests >= self.budget.requests:
                raise PublicBoundary("public request budget exhausted")
            if time.monotonic() - self.started >= self.budget.seconds:
                raise PublicBoundary("public deadline exhausted")
            self.requests += 1
            failed = dict(receipt, failed=True)
            receipt = dict(receipt, attempt=self.requests, observed_ms=time.time_ns() // 1_000_000)
            await self.audit(failed)
            await pace()

        try:
            await pace()
            remaining = self.budget.bytes - self.bytes
            if remaining <= 0:
                raise PublicBoundary("public aggregate budget exhausted")
            limits = ReadLimits(
                timeout_ms=15000, response_bytes=min(self.budget.response_bytes, remaining)
            )
            if isinstance(self._wire, HTTPWire):
                reply = await self._wire.get(url, limits, before_direct=before_direct)
            else:
                reply = await self._wire.get(url, limits)
            self.bytes += len(reply.body)
            receipt.update(
                status=reply.status,
                bytes=len(reply.body),
                sha256=hashlib.sha256(reply.body).hexdigest(),
            )
            if self.bytes > self.budget.bytes or reply.status != 200:
                self.halted = True
                raise PublicBoundary("public HTTP refusal or byte bound")
            response = decode_json(reply.body, self.budget.response_bytes)
            self.client.handle_errors(reply.status, "", url, method, {}, "", response, {}, None)
            return response
        except BaseException:
            receipt["failed"] = True
            self.halted = True
            raise
        finally:
            await self.audit(receipt)

    async def markets(self) -> dict[str, Any]:
        async with self._busy:
            params = {"config": "pub:info:pair"} if self.venue == "bitfinex" else {}
            result = await self.client.load_markets(True, params)
            if not isinstance(result, dict) or len(result) > 30000:
                raise PublicBoundary("invalid catalogue size")
            return result

    async def bars(self, symbol: str, since: int) -> list[Any]:
        async with self._busy:
            if symbol not in self.client.markets:
                raise PublicBoundary("symbol outside discovered catalogue")
            result = await self.client.fetch_ohlcv(symbol, "1h", since, 1000)
            if not isinstance(result, list) or len(result) > 1000:
                raise PublicBoundary("history page bound")
            return result

    async def book(self, symbol: str) -> dict[str, Any]:
        async with self._busy:
            if symbol not in self.client.markets:
                raise PublicBoundary("symbol outside discovered catalogue")
            depth = 25 if self.venue == "bitfinex" else 20
            result = normalize_book(await self.client.fetch_order_book(symbol, depth), depth)
            market = map_market(
                self.client.markets[symbol],
                self.venue,
                self.client.precisionMode,
                1,
                time.monotonic_ns(),
            )
            checked = map_book(
                result,
                market,
                depth,
                time.time_ns() // 1_000_000,
                time.monotonic_ns(),
                source_timestamp=self.venue != "bitfinex",
            )
            return {
                "symbol": symbol,
                "bids": [list(row) for row in checked.bids],
                "asks": [list(row) for row in checked.asks],
                "timestamp": checked.source_ms,
            }

    async def close(self) -> None:
        try:
            await self.client.close()
        finally:
            await self._wire.close()


def market_observation(
    venue: str, account: str, raw: dict[str, Any], mode: int, observed_ms: int
) -> dict[str, Any] | None:
    """Translate unified facts; C++ performs admission, sizing and ranking."""
    if raw.get("spot") is not True or raw.get("contract") is True or raw.get("quote") != "USDT":
        return None
    if raw.get("active") is False:
        return None
    base = str(raw.get("base", ""))
    if instrument_exclusion(venue, base, raw):
        return None
    observed = map_market(raw, venue, mode, 1, time.monotonic_ns())
    rules: dict[str, Any] | None = None
    reason = "market_rules_unknown"
    if (
        observed.active is True
        and observed.price is not None
        and observed.amount is not None
        and observed.buy_amount.minimum is not None
        and observed.costs.minimum is not None
        and not observed.unmapped_constraints
    ):
        # Only directly represented unified increments enter the first public
        # paper profile. Compound/side-specific unknowns remain visible waits.
        price, amount = observed.price, observed.amount
        if (
            price.mode is PrecisionMode.TICK
            and amount.mode is PrecisionMode.TICK
            and observed.buy_amount == observed.sell_amount
        ):
            rules = {
                "price_mode": "tick",
                "price_tick": str(price.tick),
                "amount_tick": str(amount.tick),
                "min_amount": str(observed.buy_amount.minimum),
                "min_cost": str(observed.costs.minimum),
            }
            if observed.prices.minimum is not None:
                rules["min_price"] = str(observed.prices.minimum)
            if observed.prices.maximum is not None:
                rules["max_price"] = str(observed.prices.maximum)
            if observed.amounts.maximum is not None:
                rules["max_amount"] = str(observed.amounts.maximum)
            if observed.costs.maximum is not None:
                rules["max_cost"] = str(observed.costs.maximum)
            reason = "ready"
    return {
        "id": f"{venue}:{observed.symbol}",
        "venue": venue,
        "account": account,
        "symbol": observed.symbol,
        "base": observed.base,
        "asset": observed.base,
        "quote": "USDT",
        "spot": True,
        "leveraged": False,
        "eligible": rules is not None,
        "rules": rules,
        "observed_ms": observed_ms,
        "readiness": reason,
        "raw_id": observed.raw_id,
        "product_verified": observed.product_verified,
    }


class SyntheticAccount:
    """Explicit invented account, never a CCXT client or network transport."""

    def __init__(self) -> None:
        self.orders: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, str]] = []

    async def place(self, command: dict[str, Any]) -> dict[str, Any]:
        if command["order_type"] != "limit" or command["client_id"] in self.orders:
            raise ValueError("invalid or duplicate synthetic LIMIT")
        self.calls.append(("limit", command["client_id"]))
        result = {
            "id": "fake-" + command["client_id"],
            "clientOrderId": command["client_id"],
            "symbol": command["symbol"],
            "type": "limit",
            "side": command["side"],
            "amount": command["amount"],
            "price": command["price"],
            "filled": "0",
            "status": "open",
        }
        self.orders[command["client_id"]] = result
        return dict(result)

    async def cancel(self, command: dict[str, Any]) -> dict[str, Any]:
        row = self.orders[command["client_id"]]
        self.calls.append(("cancel", command["client_id"]))
        row["status"] = "canceled"
        return dict(row)


class OfflineGateway:
    def __init__(self, owner: RuntimeOwner, account: SyntheticAccount) -> None:
        if type(account) is not SyntheticAccount:
            raise ValueError("only the explicit offline account is admitted")
        self.owner, self.account = owner, account

    async def dispatch(self, command_id: str) -> dict[str, Any]:
        command = await self.owner.call({"type": "attempt", "id": command_id})
        try:
            row = (
                await self.account.place(command)
                if command["kind"] == "PlaceLimit"
                else await self.account.cancel(command)
            )
        except BaseException:
            await self.owner.call(
                {"type": "unknown", "market": command["market"], "order_id": command["order_id"]}
            )
            raise
        await self.owner.call(
            {
                "type": "observation",
                "response": "receipt",
                "market": command["market"],
                "order_id": command["order_id"],
                "client_id": row["clientOrderId"],
                "external_id": row["id"],
                "symbol": row["symbol"],
                "side": row["side"],
                "order_type": row["type"],
                "amount": row["amount"],
                "price": row["price"],
                "status": row["status"],
                "filled": row["filled"],
                "complete": True,
                "trades": [],
            }
        )
        return row
