"""Credential-free CCXT Pro market streams and short-lived public HTTPS recovery."""

from __future__ import annotations

import asyncio
import re
import ssl
import time
from collections import Counter
from collections.abc import Callable, Sequence
from fractions import Fraction
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import aiohttp
import ccxt.pro as ccxt  # type: ignore[import-untyped]

from grid.exchange import public_routes
from grid.exchange.bitfinex_depth import install_bitfinex_depth
from grid.exchange.ccxt_transport import (
    CCXT_VERSION,
    ENDPOINTS,
    configure_exact_book_numbers,
    configure_exact_ws_book_numbers,
    decode_json,
    retry_after,
)
from grid.exchange.gate_limits import GateLimits, GateSnapshot
from grid.exchange.models import Failure, MarketObservation, ReadError, map_book, money
from grid.exchange.price_limits import KUCOIN_TICKERS, OKX_INDEX, OKX_LIMITS, kucoin_bands, okx_band
from grid.exchange.xt_depth import install_xt_depth
from grid.live.config import money as render
from grid.live.config import number

_REFUSALS = (
    ccxt.RateLimitExceeded,
    ccxt.DDoSProtection,
    ccxt.AuthenticationError,
    ccxt.PermissionDenied,
)
_RECOVERABLE = (
    TimeoutError,
    ConnectionError,
    ccxt.BaseError,
    ValueError,
    ReadError,
    KeyError,
    TypeError,
    IndexError,
)
_HOUR = 3600000
_MINUTE = 60000
_HTX_RECENT = "https://api.huobi.pro/market/trade?symbol="
_XT_RECENT = "https://sapi.xt.com/v4/public/trade/recent?limit=1&symbol="
_UNCONFIRMED = object()
_FINAL_FLAGS = frozenset({"gate", "okx"})
# The short WS and latest-close samples need not grow with REST history pages.
MINUTE_PAGE = 100
_MINUTE_FIELDS = {
    "okx": ("bar", "1m"),
    "htx": ("period", "1min"),
    "gate": ("interval", "1m"),
    "xt": ("interval", "1m"),
    "bingx": ("interval", "1m"),
    "kucoin": ("type", "1min"),
}
_CANDLES = {
    "okx": ("/api/v5/market/candles", "/api/v5/market/history-candles"),
    "htx": ("/market/history/candles", "/market/history/kline"),
    "gate": ("/api/v4/spot/candlesticks",),
    "xt": ("/v4/public/kline",),
    "bingx": ("/openApi/spot/v1/market/kline",),
    "kucoin": ("/api/v1/market/candles",),
}
_NUMERIC = {
    "sz",
    "limit",
    "len",
    "size",
    "depth",
    "timestamp",
    "startTime",
    "endTime",
    "timeZone",
    "from",
    "to",
    "before",
    "after",
    "startAt",
    "endAt",
    "start",
    "end",
    "sort",
}
_LITERAL = {
    "type": {"step0", "1hour"},
    "with_id": {"true"},
    "interval": {"1h"},
    "period": {"60min"},
    "bar": {"1H"},
}


def minute_page_size(venue: str) -> int:
    """Pinned CCXT spot fetchOHLCV limits, capped at the owner's 1,000 rows."""
    if venue not in ENDPOINTS:
        raise ValueError("unsupported minute venue")
    return 300 if venue == "okx" else 1000


def public_proxies(values: Sequence[str]) -> tuple[str, ...]:
    if isinstance(values, str) or len(values) > 1024:
        raise ValueError("bounded public proxy list required")
    for address in values:
        parts = urlsplit(address)
        if (
            not re.fullmatch(r"https?://(?:[a-zA-Z0-9.-]+|\[[a-fA-F0-9:]+\]):[0-9]{1,5}", address)
            or not parts.hostname
            or not parts.port
        ):
            raise ValueError("public proxy must be a credential-free HTTP(S) host and port")
    return tuple(values)


class BookPending(Exception):
    """A continuous watch is still fresh and has no new quote in this slice."""


class PublicMarketStream:
    """One public-only client per venue. No caller-supplied SDK options or headers."""

    def __init__(
        self,
        venue: str,
        markets: dict[str, MarketObservation],
        *,
        listing_markets: dict[str, MarketObservation] | None = None,
        proxies: Sequence[str] = (),
        clock: Callable[[], int] = lambda: time.time_ns() // 1000000,
        max_age_ms: int = 60000,
        meter: Callable[[int, int], None] | None = None,
        ws_timeout: float = 0.05,
        proxy_timeout: float = 2.0,
        direct_timeout: float = 1.0,
    ) -> None:
        if venue not in ENDPOINTS or ccxt.__version__ != CCXT_VERSION or not markets:
            raise ValueError("unsupported public market stream")
        if not all(0 < t <= 10 for t in (ws_timeout, proxy_timeout, direct_timeout)):
            raise ValueError("invalid market deadline")
        self.venue = venue
        self.proxies = public_proxies(proxies)
        self.clock, self.age = clock, max_age_ms
        self._meter = meter
        self.ws_timeout, self.proxy_timeout, self.direct_timeout = (
            ws_timeout,
            proxy_timeout,
            direct_timeout,
        )
        self.markets = dict(markets)
        if listing_markets and markets.keys() & listing_markets.keys():
            raise ValueError("duplicate listing subscription")
        self._listing_markets = {**markets, **(listing_markets or {})}
        self._ids: set[str] = set()
        self._listing_ids: set[str] = set()
        rows = []
        for symbol, m in self._listing_markets.items():
            if (
                m.venue != venue
                or m.symbol != symbol
                or symbol != f"{m.base}/{m.quote}"
                or (symbol in markets and m.quote != "USDT")
                or m.base == m.quote
                or "/" in m.base
                or "/" in m.quote
                or m.active is not True
                or re.fullmatch("[a-zA-Z0-9_.:-]{1,128}", m.raw_id) is None
                or m.raw_id in self._listing_ids
            ):
                raise ValueError("invalid public spot subscription")
            self._listing_ids.add(m.raw_id)
            if symbol in markets:
                self._ids.add(m.raw_id)
            rows.append(
                dict(
                    symbol=symbol,
                    id=m.raw_id,
                    base=m.base,
                    quote=m.quote,
                    baseId=m.base_id,
                    quoteId=m.quote_id,
                    spot=True,
                    swap=False,  # BingX's spot trade parser reads both market flags.
                    linear=False,
                    type="spot",
                    contract=False,
                    inverse=False,  # CCXT BingX spot depth reads this flag directly.
                    active=True,
                    precision={},
                    limits={},
                    info={},
                )
            )
        self.calls: Counter[str] = Counter()
        self._blocked_until = 0.0
        self.last_http_failure: dict[str, int | str] = {}
        self._rest = asyncio.Semaphore(4)
        self._stamps: dict[str, int] = {}
        self._nonces: dict[str, int] = {}
        self._pending_books: dict[str, asyncio.Task[Any]] = {}
        self._pending_trades: dict[str, asyncio.Task[Any]] = {}
        self._last_trades: dict[str, tuple[int, str]] = {}
        self._trade_retry: dict[str, float] = {}
        self._closed = False
        self._client: Any = getattr(ccxt, venue)(
            {
                "options": {
                    "defaultType": "spot",
                    "maxRetriesOnFailure": 0,
                    "fetchOrderBook": {"precision": "P0"},
                },
                "enableRateLimit": True,
                "aiohttp_trust_env": False,
                "timeout_on_exit": 0,
                "verbose": False,
                "newUpdates": True,
                "enableLastHttpResponse": False,
                "enableLastJsonResponse": False,
            }
        )
        c = self._client
        c.headers = {}
        c.has["fetchCurrencies"] = False
        configure_exact_book_numbers(c)
        configure_exact_ws_book_numbers(c)
        self._negotiating: asyncio.Task[str] | None = None
        if venue == "htx":
            # HTX explicitly publishes lastPrice in this exchange-timestamped
            # channel even when no new executions occur between book changes.
            c.options["watchTicker"] = {"name": "market.{marketId}.ticker"}
        if venue == "kucoin":
            # With preloaded spot markets CCXT 4.5.91 can spawn its public
            # bootstrap before initializing the loop. The SDK also shares a
            # single future, so a short watch timeout must not cancel it for
            # every other symbol and all subsequent subscriptions.
            # Public snapshots avoid the full depth bootstrap of the incremental feed.
            c.options["watchOrderBook"] = {"spotMethod": "/spotMarket/level2Depth50"}
            negotiate = c.negotiate

            async def public_ws(
                privateChannel: bool, isFuturesMethod: bool = False, params: Any = None
            ) -> str:
                self._guard()
                if privateChannel is not False or isFuturesMethod is not False or params:
                    raise ReadError(Failure.POLICY)
                if self._negotiating is None or self._negotiating.done():
                    c.open(lazy=True)
                    self._negotiating = asyncio.create_task(negotiate(False, False))
                    self._negotiating.add_done_callback(
                        lambda t: None if t.cancelled() else t.exception()
                    )
                return await asyncio.shield(self._negotiating)

            c.negotiate = public_ws
        if venue in _FINAL_FLAGS:
            # Both REST and WS use this pinned CCXT parser. It discards the
            # venue's completion flag. Keep a marker on the row itself so the
            # timestamp cache can replace it with the final update.
            parse = c.parse_ohlcv

            def candle(raw: Any, market: Any = None) -> list[Any]:
                parsed: list[Any] = parse(raw, market)
                if venue == "okx":
                    flag = raw[8] if isinstance(raw, list) and len(raw) > 8 else None
                    final = flag == "1" or (type(flag) is int and flag == 1)
                else:
                    if isinstance(raw, dict):  # Gate spot WS
                        flag = raw.get("w")
                    else:  # Gate spot REST
                        flag = raw[7] if isinstance(raw, list) and len(raw) > 7 else None
                    final = flag is True or flag == "true"
                if not final:
                    parsed.append(_UNCONFIRMED)
                return parsed

            c.parse_ohlcv = candle
            parse_page = c.parse_ohlcvs

            def candle_page(
                ohlcvs: Any,
                market: Any = None,
                timeframe: str = "1m",
                since: int | None = None,
                limit: int | None = None,
                tail: bool = False,
            ) -> list[list[Any]]:
                # A REST page is one snapshot. Check the SDK-sorted timestamps
                # before its limit can hide a contradictory completion flag.
                rows: list[list[Any]] = parse_page(ohlcvs, market, timeframe, since)
                previous = None
                for row in rows:
                    if row[0] == previous:
                        raise ReadError(Failure.MALFORMED)
                    previous = row[0]
                if limit is not None and len(rows) > limit:
                    rows = c.filter_by_since_limit(rows, since, limit, 0, tail)
                return rows

            c.parse_ohlcvs = candle_page
        if venue in ("okx", "htx"):
            # These pinned WS handlers invoke safe_float on level strings
            # even in string mode. Keep numeric indexing exact and local.
            original_float = c.safe_float

            def exact_level(raw: Any, key: Any, default: Any = None) -> Any:
                if (
                    isinstance(raw, list)
                    and key in (0, 1)
                    and len(raw) > key
                    and type(raw[key]) in (int, str)
                ):
                    return number(str(raw[key]))
                return original_float(raw, key, default)

            c.safe_float = exact_level
        c.set_markets(rows)
        # This hook also fences HTTP bootstrap requests issued inside a watch.
        c.fetch = self._fetch
        if venue == "xt":
            install_xt_depth(self)
        if venue == "bitfinex":
            install_bitfinex_depth(self)
        self.reference_kinds: dict[str, str] = {}
        self.reference_rates: dict[str, tuple[str, str]] = {}
        self.usd_limits: set[str] = set()
        self.bands: SpotPrices | GateLimits | None = None
        if venue in {"okx", "kucoin"}:
            self.bands = SpotPrices(self)
        elif venue == "gate":
            self.bands = GateLimits(self, _RECOVERABLE, _REFUSALS)

    def _guard(self) -> None:
        if self._closed or any(
            getattr(self._client, k, None)
            for k in (
                "apiKey",
                "secret",
                "password",
                "uid",
                "privateKey",
                "accountId",
                "login",
                "twofa",
                "walletAddress",
                "token",
                "headers",
                "httpProxy",
                "httpsProxy",
                "wsProxy",
                "socksProxy",
                "proxyUrl",
                "aiohttp_proxy",
            )
        ):
            raise ReadError(Failure.POLICY)

    def _allow(self, url: str, method: str, headers: Any, body: Any) -> None:
        self._guard()
        p = urlsplit(url)
        endpoint = ENDPOINTS[self.venue][1]
        if (
            p.scheme != "https"
            or p.netloc != endpoint.host
            or p.fragment
            or len(url) > 1024
            or headers not in (None, {}, {"Content-Type": "application/json"})
            or body not in (None, "", "{}")
        ):
            raise ReadError(Failure.POLICY)
        if (
            self.venue == "kucoin"
            and method == "POST"
            and p.path == "/api/v1/bullet-public"
            and not p.query
        ):
            return
        if method != "GET" or body is not None:
            raise ReadError(Failure.POLICY)
        if self.venue == "kucoin" and url == KUCOIN_TICKERS:
            return
        if self.venue == "okx" and url == OKX_INDEX and self.usd_limits:
            return
        if self.venue == "okx" and url.startswith(OKX_LIMITS):
            if url[len(OKX_LIMITS) :] not in self._ids:
                raise ReadError(Failure.POLICY)
            return
        if self.venue == "htx" and url.startswith(_HTX_RECENT):
            if url[len(_HTX_RECENT) :] not in self._ids:
                raise ReadError(Failure.POLICY)
            return
        if self.venue == "xt" and url.startswith(_XT_RECENT):
            if url[len(_XT_RECENT) :] not in self._ids:
                raise ReadError(Failure.POLICY)
            return
        instrument = {"instId", "symbol", "currency_pair"}
        candle_paths = _CANDLES.get(self.venue, ())
        allowed = self._listing_ids if p.path in candle_paths else self._ids
        if self.venue == "bitfinex":
            match = re.fullmatch(
                r"/v2/(?:book/([^/]+)/P0|candles/trade:1[hm]:([^/]+)/hist)", p.path
            )
            if not match or (match[1] or match[2]) not in (
                self._ids if match[1] else self._listing_ids
            ):
                raise ReadError(Failure.POLICY)
        elif p.path not in (endpoint.path, *candle_paths):
            raise ReadError(Failure.POLICY)
        seen = set()
        for key, value in parse_qsl(p.query, keep_blank_values=True, strict_parsing=True):
            minute_field = p.path != endpoint.path and _MINUTE_FIELDS.get(self.venue) == (
                key,
                value,
            )
            if key in seen or not (
                key in instrument
                and value in allowed
                and self.venue != "bitfinex"
                or key in _NUMERIC
                and re.fullmatch("[0-9]{1,17}", value)
                or value in _LITERAL.get(key, set())
                or minute_field
            ):
                raise ReadError(Failure.POLICY)
            seen.add(key)
        if self.venue != "bitfinex" and len(seen & instrument) != 1:
            raise ReadError(Failure.POLICY)

    def _count_refusal(self, status: int, *, tunnel: bool = False) -> None:
        # MinuteFeed merges venue counters. Keep CONNECT failures separate and
        # never use response text, redirect targets or proxy URLs as labels.
        code = status if type(status) is int and 100 <= status < 600 else 0
        kind = "proxy_connect" if tunnel else "http"
        self.calls[f"{self.venue}_{kind}_{code}"] += 1

    async def _http(self, url: str, method: str, proxy: str | None) -> Any:
        # One disposable connector per attempt. Never forward ambient cookies,
        # auth, redirects, the SDK headers or a caller-supplied body.
        timeout = self.proxy_timeout if proxy else self.direct_timeout
        if proxy and url.startswith(_HTX_RECENT):
            timeout = min(timeout, 0.25)
        connector, request_proxy = public_routes.connector(proxy)
        session = None
        received = False
        status = size = 0
        stage, cause = "connect", ""
        started = time.monotonic_ns()
        try:
            client = aiohttp.ClientSession(
                trust_env=False,
                cookie_jar=aiohttp.DummyCookieJar(),
                connector=connector,
                headers={"Connection": "close"},
            )
            # The pinned aiohttp retries a disconnected GET even with
            # force_close. Every new attempt must go through our meter.
            client._retry_connection = False
            async with (
                asyncio.timeout(timeout),
                client as session,
                session.request(
                    method, url, proxy=request_proxy, allow_redirects=False, ssl=True
                ) as response,
            ):
                received = True
                stage = "response"
                status = response.status
                if response.status != 200:
                    self._count_refusal(response.status)
                if response.status in (418, 429):
                    self._blocked_until = time.monotonic() + 60
                    delay = retry_after(response.headers.get("Retry-After"), time.time())
                    if delay:
                        self._blocked_until = time.monotonic() + delay / 1000
                    raise ReadError(Failure.RATE_LIMIT)
                if response.status in (502, 503, 504):
                    raise ReadError(Failure.UNAVAILABLE)
                if response.status != 200:
                    raise ReadError(Failure.POLICY)
                stage = "body"
                content = bytearray()
                async for chunk in response.content.iter_chunked(16384):
                    size += len(chunk)
                    if size > 2 * 1024 * 1024:
                        raise ReadError(Failure.BUDGET)
                    if self._meter is not None:
                        self._meter(0, len(chunk))
                    content.extend(chunk)
                stage = "decode"
                reply = decode_json(bytes(content), 2 * 1024 * 1024)
                if (
                    self.venue == "gate"
                    and urlsplit(url).path == "/api/v4/spot/candlesticks"
                    and isinstance(reply, list)
                ):
                    return GateSnapshot(reply, response.headers.get("X-Out-Time"))
                return reply
        except ReadError as error:
            cause = error.failure.value
            raise
        except aiohttp.ClientHttpProxyError as error:
            cause, status = "proxy_connect", error.status
            raise
        except aiohttp.ClientPayloadError:
            cause = "payload"
            raise ReadError(Failure.UNAVAILABLE) from None
        except public_routes.ROUTE_ERRORS as error:
            cause = "timeout" if isinstance(error, TimeoutError) else "connection"
            if isinstance(
                error, (aiohttp.ClientSSLError, ssl.SSLError, aiohttp.ServerFingerprintMismatch)
            ):
                cause = "tls"
            # A broken response body is not evidence of a failed proxy route.
            if received:
                raise ReadError(Failure.UNAVAILABLE) from None
            raise
        finally:
            try:
                if not connector.closed:
                    await connector.close()
                if not connector.closed or not getattr(session, "closed", True):
                    raise ReadError(Failure.POLICY)
            except Exception:
                raise ReadError(Failure.POLICY) from None
            self.calls["http_closed"] += 1
            if cause:
                # Bounded diagnostic fields only. No URL, headers, exception
                # text, account identifiers or proxy addresses.
                self.last_http_failure = dict(
                    route="proxy" if proxy else "direct",
                    stage=stage,
                    status=status if type(status) is int and 100 <= status < 600 else 0,
                    cause=cause,
                    bytes=size,
                    elapsed_ms=(time.monotonic_ns() - started) // 1000000,
                )

    async def _fetch(
        self, url: str, method: str = "GET", headers: Any = None, body: Any = None
    ) -> Any:
        self._allow(url, method, headers, body)
        async with self._rest:
            proxy = public_routes.first_route(ENDPOINTS[self.venue][1].host, self.proxies)
            for route in (proxy, None) if proxy is not None else (None,):
                self._guard()
                if time.monotonic() < self._blocked_until:
                    raise ReadError(Failure.RATE_LIMIT)
                if self._meter is not None:
                    self._meter(1, 0)
                self.calls["proxy" if route else "direct"] += 1
                try:
                    reply = await self._http(url, method, route)
                except (
                    aiohttp.ClientConnectorCertificateError,
                    aiohttp.ClientSSLError,
                    aiohttp.ServerFingerprintMismatch,
                    ssl.SSLError,
                ):
                    raise ReadError(Failure.POLICY) from None
                except aiohttp.ClientHttpProxyError as error:
                    self._count_refusal(error.status, tunnel=True)
                    if error.status in (418, 429):
                        self._blocked_until = time.monotonic() + 60
                        raise ReadError(Failure.RATE_LIMIT) from None
                    if error.status not in (502, 503, 504) or route is None:
                        raise ReadError(Failure.POLICY) from None
                    continue
                except public_routes.ROUTE_ERRORS:
                    if route is None:
                        raise ReadError(Failure.UNAVAILABLE) from None
                    continue
                except ReadError:
                    raise
                except Exception:
                    # A transport exception may contain the credentialed route.
                    raise ReadError(Failure.MALFORMED) from None
                # No SDK response handler or parsing failure may retry directly.
                try:
                    self._client.handle_errors(200, "OK", url, method, {}, "", reply, {}, None)
                except (ccxt.RateLimitExceeded, ccxt.DDoSProtection):
                    self._blocked_until = time.monotonic() + 60
                    raise ReadError(Failure.RATE_LIMIT) from None
                except (ccxt.AuthenticationError, ccxt.PermissionDenied):
                    raise ReadError(Failure.POLICY) from None
                if url.startswith(_XT_RECENT) and not (
                    isinstance(reply, dict)
                    and type(reply.get("rc")) is int
                    and reply["rc"] == 0
                    and reply.get("mc") == "SUCCESS"
                    and isinstance(reply.get("result"), list)
                    and len(reply["result"]) == 1
                ):
                    raise ReadError(Failure.MALFORMED)
                return reply
            raise ReadError(Failure.UNAVAILABLE)

    def _book(self, symbol: str, raw: Any, *, ws: bool) -> dict[str, Any]:
        ref = self.markets[symbol]

        def level(row: Any) -> list[Any]:
            return [render(v) if isinstance(v, Fraction) else v for v in row[:2]]

        # Copy the unified snapshot before the next WS mutation.
        book = dict(
            symbol=raw["symbol"],
            timestamp=raw.get("timestamp"),
            bids=[level(r) for r in raw["bids"][:100]],
            asks=[level(r) for r in raw["asks"][:100]],
        )
        now = self.clock()
        checked = map_book(
            book,
            ref,
            100,
            now,
            time.monotonic_ns(),
            source_timestamp=ws or self.venue != "bitfinex",
            sort_levels=True,
        )
        stamp = checked.source_ms
        if stamp is None or not 0 <= now - stamp <= self.age or stamp < self._stamps.get(symbol, 0):
            raise ValueError("stale or regressing market data")
        prior = self._nonces.get(symbol)
        nonce = raw.get("nonce")
        if (
            ws
            and prior is not None
            and (raw.get("previousNonce", prior) != prior or type(nonce) is int and nonce < prior)
        ):
            raise ValueError("order book sequence gap")
        if ws and type(nonce) is int:
            self._nonces[symbol] = nonce
        else:
            self._nonces.pop(symbol, None)
        self._stamps[symbol] = stamp
        return dict(
            symbol=symbol,
            timestamp=stamp,
            bids=[[str(p), str(q)] for p, q in checked.bids],
            asks=[[str(p), str(q)] for p, q in checked.asks],
        )

    def _ws_failure(self, kind: str, error: BaseException) -> None:
        # Only fixed codes enter monitoring, never a raw SDK message or URL.
        if isinstance(error, ReadError):
            cause = error.failure.value.lower()
        elif isinstance(error, (TimeoutError, ccxt.RequestTimeout)):
            cause = "timeout"
        elif isinstance(error, (ConnectionError, ccxt.NetworkError)):
            cause = "network"
        elif isinstance(error, ccxt.BaseError):
            cause = "sdk"
        else:
            cause = "invalid"
        self.calls[f"ws_{kind}_{cause}"] += 1

    async def book(self, symbol: str, *, continuous: bool = False) -> dict[str, Any]:
        self._guard()
        if symbol not in self.markets:
            raise ReadError(Failure.POLICY)
        self.calls["ws_book"] += 1
        deadline = asyncio.timeout(self.ws_timeout)
        try:
            async with deadline:
                if continuous:
                    # Keep one real subscription wait alive across short polls
                    # and HTTP recovery. Recreating it could miss slow frames.
                    pending = self._pending_books.get(symbol)
                    if pending is None:
                        pending = asyncio.create_task(self._client.watch_order_book(symbol))
                        self._pending_books[symbol] = pending
                    try:
                        raw = await asyncio.shield(pending)
                    except asyncio.CancelledError:
                        raise
                    except BaseException:
                        self._pending_books.pop(symbol, None)
                        raise
                    else:
                        self._pending_books.pop(symbol, None)
                else:
                    raw = await self._client.watch_order_book(symbol)
            return self._book(symbol, raw, ws=True)
        except _REFUSALS:
            raise ReadError(Failure.POLICY) from None
        except _RECOVERABLE as error:
            if isinstance(error, ReadError) and error.failure in (
                Failure.RATE_LIMIT,
                Failure.POLICY,
            ):
                raise
            if (
                continuous
                and isinstance(error, TimeoutError)
                and deadline.expired()
                and symbol in self._stamps
            ):
                # A healthy stream may publish much less often than we poll.
                # Do not amplify quiet intervals into HTTP traffic or refresh
                # a prior quote's age. Real errors and gaps always resync.
                age = self.clock() - self._stamps[symbol]
                if 0 <= age < min(1000, self.age // 2):
                    self.calls["ws_book_idle"] += 1
                    raise BookPending from None
            self._ws_failure("book", error)
            if self.venue == "bitfinex":
                # REST supplies neither an exchange clock nor sequence proof.
                # Preserve the pending watch or require a verified resubscription.
                if continuous and deadline.expired() and symbol in self._pending_books:
                    raise BookPending from None
                raise ReadError(Failure.INCOMPLETE) from None
            self.calls["resync_book"] += 1
        depth = 20
        pending = self._pending_books.get(symbol) if continuous and deadline.expired() else None
        if pending is None:
            return self._book(symbol, await self._client.fetch_order_book(symbol, depth), ws=False)

        # Only a quiet timeout may race the retained watch. An actual
        # sequence gap or broken frame still requires a fresh snapshot.
        recovery = asyncio.create_task(self._client.fetch_order_book(symbol, depth))
        try:
            await asyncio.wait((pending, recovery), return_when=asyncio.FIRST_COMPLETED)
            if pending.done():
                # Consume simultaneous completions once. Give an already
                # completed HTTP snapshot (including refusals) precedence.
                self._pending_books.pop(symbol, None)
                try:
                    raw = pending.result()
                    if not recovery.done():
                        event = self._book(symbol, raw, ws=True)
                        self.calls["ws_book_during_http"] += 1
                        return event
                except _REFUSALS:
                    raise ReadError(Failure.POLICY) from None
                except _RECOVERABLE as error:
                    if isinstance(error, ReadError) and error.failure in (
                        Failure.RATE_LIMIT,
                        Failure.POLICY,
                    ):
                        raise
                    self._ws_failure("book", error)
            return self._book(symbol, await recovery, ws=False)
        finally:
            if not recovery.done():
                recovery.cancel()
                await asyncio.gather(recovery, return_exceptions=True)
                # A failure to close the session must stop the winning watch.
                if not recovery.cancelled():
                    recovery.result()
            elif not recovery.cancelled():
                # Retrieve any simultaneous failure without replacing a
                # WebSocket policy refusal with a transport error.
                recovery.exception()

    def _check_trade(self, symbol: str, rows: Any, *, ws: bool, age: int) -> tuple[int, str]:
        market = self.markets[symbol]
        htx = self.venue == "htx"
        if htx and ws:
            # The SDK maps the native ticker close to last. Require the
            # independent lastPrice field and exact market binding as well.
            info = rows.get("info") if isinstance(rows, dict) else None
            if (
                not isinstance(info, dict)
                or rows.get("symbol") != symbol
                or info.get("symbol", market.raw_id) != market.raw_id
                or type(rows.get("timestamp")) is not int
                or rows["timestamp"] <= 0
                or market.price is None
                or market.price.tick is None
            ):
                raise ReadError(Failure.MALFORMED)
            last = money(info.get("lastPrice"), positive=True)
            if (
                money(rows.get("last"), positive=True) != last
                or money(info.get("close"), positive=True) != last
                or money(info.get("lastSize"), positive=True) <= 0
                or market.price.round(last, up=False) != last
            ):
                raise ReadError(Failure.MALFORMED)
            return self._record_price(symbol, rows["timestamp"], render(Fraction(last)), age)
        if not isinstance(rows, list) or not 1 <= len(rows) <= (1000 if ws or htx else 1):
            raise ReadError(Failure.MALFORMED)
        latest = 0
        price = ""
        time_key, price_key, amount_key = ("ts", "price", "amount") if htx else ("t", "p", "q")
        for row in rows:
            raw = row.get("info") if isinstance(row, dict) else None
            if not isinstance(raw, dict):
                raise ReadError(Failure.MALFORMED)
            stamp = raw.get(time_key)
            if htx:
                trade_id = raw.get("trade-id")
                if raw.get("direction") not in ("buy", "sell"):
                    raise ReadError(Failure.MALFORMED)
            else:
                trade_id = raw.get("i")
                if (ws or "s" in raw) and raw.get("s") != market.raw_id:
                    raise ReadError(Failure.MALFORMED)
            if (
                row.get("symbol") != symbol
                or raw.get("symbol", market.raw_id) != market.raw_id
                or type(stamp) is not int
                or stamp <= 0
                or type(row.get("timestamp")) is not int
                or row["timestamp"] != stamp
                or type(trade_id) not in (int, str)
                or not re.fullmatch("[0-9]{1,40}", str(trade_id))
                or row.get("id") != str(trade_id)
            ):
                raise ReadError(Failure.MALFORMED)
            value = money(raw.get(price_key), positive=True)
            if (
                value != money(row.get("price"), positive=True)
                or money(raw.get(amount_key), positive=True)
                != money(row.get("amount"), positive=True)
                or market.price is None
                or market.price.tick is None
                or market.price.round(value, up=False) != value
            ):
                raise ReadError(Failure.MALFORMED)
            if stamp > latest:
                latest, price = stamp, render(Fraction(value))
            elif stamp == latest and price != render(Fraction(value)):
                price = ""  # No sequence evidence to resolve conflicting simultaneous trades.
        return self._record_price(symbol, latest, price, age)

    def _record_price(self, symbol: str, latest: int, price: str, age: int) -> tuple[int, str]:
        previous, prior_price = self._last_trades.get(symbol, (0, ""))
        if not 0 <= self.clock() - latest <= age or latest < previous:
            raise ReadError(Failure.STALE)
        if not price or latest == previous and price != prior_price:
            self._last_trades[symbol] = latest, ""
            raise ReadError(Failure.MALFORMED)
        self._last_trades[symbol] = latest, price
        return latest, price

    async def _recent_trade(self, symbol: str) -> Any:
        if self.venue == "xt":
            return await self._client.fetch_trades(symbol, limit=1)
        # HTX fetch_trades(limit=1) truncates a multi-fill match before
        # we can check for conflicting prices. Request the whole last tick.
        raw_id = self.markets[symbol].raw_id
        page = await self._client.spotPublicGetMarketTrade({"symbol": raw_id})
        tick = page.get("tick") if isinstance(page, dict) else None
        if (
            not isinstance(tick, dict)
            or page.get("status") != "ok"
            or page.get("ch") != f"market.{raw_id}.trade.detail"
            or type(page.get("ts")) is not int
            or type(tick.get("ts")) is not int
            or not 0 < tick["ts"] <= page["ts"] <= self.clock()
            or not isinstance(tick.get("data"), list)
            or not 1 <= len(tick["data"]) <= 1000
            or any(not isinstance(t, dict) or t.get("ts") != tick["ts"] for t in tick["data"])
        ):
            raise ReadError(Failure.MALFORMED)
        market = self._client.market(symbol)
        return [self._client.parse_trade(trade, market) for trade in tick["data"]]

    async def _recover_trade(self, symbol: str, age: int) -> tuple[int, str]:
        watch = self._pending_trades.get(symbol)
        recovery = asyncio.create_task(self._recent_trade(symbol))
        try:
            if watch is not None:
                await asyncio.wait((watch, recovery), return_when=asyncio.FIRST_COMPLETED)
                if watch.done():
                    self._pending_trades.pop(symbol, None)
                    result = self._check_trade(symbol, watch.result(), ws=True, age=age)
                    if not recovery.done():
                        return result
            return self._check_trade(symbol, await recovery, ws=False, age=age)
        finally:
            # A late WS update can win while HTTPS connects. Always await
            # connector cleanup and surface any close failure.
            if not recovery.done():
                recovery.cancel()
                await asyncio.gather(recovery, return_exceptions=True)
                if not recovery.cancelled():
                    recovery.result()
            elif not recovery.cancelled():
                recovery.exception()

    async def xt_reference(self, symbol: str, book_ms: int, max_age: int) -> dict[str, Any]:
        if self.venue != "xt":
            raise ReadError(Failure.POLICY)
        return await self.trade_reference(symbol, book_ms, max_age)

    async def trade_reference(self, symbol: str, book_ms: int, max_age: int) -> dict[str, Any]:
        """Use an exchange-stamped last-price observation, independently of depth."""
        self._guard()
        if (
            self.venue not in ("xt", "htx")
            or not isinstance(symbol, str)
            or symbol not in self.markets
            or type(book_ms) is not int
            or type(max_age) is not int
            or min(book_ms, max_age) <= 0
            or self.markets[symbol].price is None
            or self._client.markets.get(symbol, {}).get("id") != self.markets[symbol].raw_id
        ):
            raise ReadError(Failure.POLICY)
        age = min(self.age, max_age)
        now = self.clock()
        if not 0 <= now - book_ms <= age:
            raise ReadError(Failure.STALE)
        stamp, price = self._last_trades.get(symbol, (0, ""))
        fresh = bool(price and 0 <= now - stamp <= age)
        try:
            # One subscription wait per instrument survives quiet book updates.
            # A cached trade never acquires the timestamp of a later book.
            pending = self._pending_trades.get(symbol)
            if pending is None:
                self.calls[f"ws_{self.venue}_reference"] += 1
                watch = (
                    self._client.watch_ticker if self.venue == "htx" else self._client.watch_trades
                )
                pending = asyncio.create_task(watch(symbol))
                self._pending_trades[symbol] = pending
            cooling = time.monotonic() < self._trade_retry.get(symbol, 0)
            done, _ = await asyncio.wait(
                (pending,), timeout=0 if fresh or cooling else self.ws_timeout
            )
            if done:
                self._pending_trades.pop(symbol, None)
                stamp, price = self._check_trade(symbol, pending.result(), ws=True, age=age)
            elif not fresh:
                raise TimeoutError
        except (ccxt.RateLimitExceeded, ccxt.DDoSProtection):
            raise ReadError(Failure.RATE_LIMIT) from None
        except (ccxt.AuthenticationError, ccxt.PermissionDenied):
            raise ReadError(Failure.POLICY) from None
        except (*_RECOVERABLE, ArithmeticError, AttributeError) as error:
            if isinstance(error, ReadError) and error.failure not in (
                Failure.MALFORMED,
                Failure.STALE,
                Failure.TIMEOUT,
                Failure.UNAVAILABLE,
            ):
                raise
            if fresh and self._last_trades.get(symbol) == (stamp, price):
                # An invalid update rules out silently reusing a previous
                # cached price on later quiet polls if recovery fails.
                self._last_trades[symbol] = stamp, ""
            self._ws_failure(f"{self.venue}_reference", error)
            self._guard()
            if isinstance(error, TimeoutError) and cooling:
                raise ReadError(Failure.STALE) from None
            self._trade_retry[symbol] = time.monotonic() + 2
            self.calls[f"resync_{self.venue}_reference"] += 1
            try:
                async with asyncio.timeout(
                    self.direct_timeout + (0.25 if self.venue == "htx" else 0)
                ):
                    stamp, price = await self._recover_trade(symbol, age)
            except (ccxt.RateLimitExceeded, ccxt.DDoSProtection):
                raise ReadError(Failure.RATE_LIMIT) from None
            except (ccxt.AuthenticationError, ccxt.PermissionDenied):
                raise ReadError(Failure.POLICY) from None
            except (TimeoutError, ConnectionError, ccxt.BaseError):
                raise ReadError(Failure.UNAVAILABLE) from None
            except (KeyError, TypeError, ValueError, IndexError, ArithmeticError, AttributeError):
                raise ReadError(Failure.MALFORMED) from None
        self._guard()
        if not stamp <= book_ms <= self.clock() <= stamp + age:
            raise ReadError(Failure.STALE)
        return dict(kind=f"{self.venue}_limit_reference", price=price, timestamp=stamp)

    def reference_changed(self, symbol: str, previous: dict[str, Any] | None) -> bool:
        """A push received between financial ticks can revoke a queued order."""
        if self.bands:
            return self.bands.changed(symbol, previous)
        if not previous or self.venue not in ("htx", "xt"):
            return True
        stamp, value = self._last_trades.get(symbol, (0, ""))
        if not value or previous.get("price") != value or previous.get("timestamp") != stamp:
            return True
        pending = self._pending_trades.get(symbol)
        if pending and pending.done():
            return True
        if self.venue == "htx":
            row = self._client.tickers.get(symbol)
        else:
            rows = self._client.trades.get(symbol)
            row = rows[-1] if rows else None
        if not row:
            return False
        observed = row.get("timestamp")
        if type(observed) is not int:
            return True
        if observed < stamp:
            return False
        try:
            price = row.get("last" if self.venue == "htx" else "price")
            return number(price) != number(value)
        except ValueError:
            return True

    async def bars(self, symbol: str, since: int) -> list[list[Any]]:
        self._guard()
        now = self.clock()
        if symbol not in self.markets or type(since) is not int or since < 0 or since % _HOUR:
            raise ValueError("invalid history subscription")

        def closed(rows: Any) -> list[list[Any]]:
            out: list[list[Any]] = []
            for row in rows:
                at = row[0]
                if type(at) is not int or at % _HOUR:
                    raise ValueError("invalid hourly stamp")
                if at < since or at + _HOUR > now:
                    continue
                if row[-1] is _UNCONFIRMED:
                    break
                if at != since + len(out) * _HOUR or len(out) >= 100:
                    raise ValueError("hourly gap")
                out.append([at, *(str(money(row[k], positive=True)) for k in range(1, 5))])
            if not out and since + _HOUR <= now:
                raise ValueError("missing closed hour")
            return out

        self.calls["ws_history"] += 1
        try:
            async with asyncio.timeout(self.ws_timeout):
                page = await self._client.watch_ohlcv(symbol, "1h", since, 100)
            hourly = closed(page)
            if self.venue in _FINAL_FLAGS:
                return hourly
            # The pinned handlers can retain a partial previous bar across
            # reconnects. Even a subsequent bar cannot certify its final close.
            self.calls["ws_history_unconfirmed"] += 1
            self.calls["resync_history"] += 1
        except _REFUSALS:
            raise ReadError(Failure.POLICY) from None
        except _RECOVERABLE as error:
            if isinstance(error, ReadError) and error.failure in (
                Failure.RATE_LIMIT,
                Failure.POLICY,
            ):
                raise
            self._ws_failure("history", error)
            self.calls["resync_history"] += 1
        return closed(await self._client.fetch_ohlcv(symbol, "1h", since, 100))

    @staticmethod
    def _minute_rows(rows: Any, start: int, end: int, limit: int = MINUTE_PAGE) -> list[list[Any]]:
        if not isinstance(rows, list) or len(rows) > limit:
            raise ReadError(Failure.MALFORMED)
        closed: dict[int, list[Any]] = {}
        for row in rows:
            if not isinstance(row, (list, tuple)) or len(row) < 5:
                raise ReadError(Failure.MALFORMED)
            at = row[0]
            if type(at) is not int or at < 0 or at % _MINUTE:
                raise ReadError(Failure.MALFORMED)
            if not start <= at < end or row[-1] is _UNCONFIRMED:
                continue
            o, h, low, c = (money(v, positive=True) for v in row[1:5])
            if at in closed or not low <= min(o, c) <= max(o, c) <= h:
                raise ReadError(Failure.MALFORMED)
            closed[at] = [at, str(o), str(h), str(low), str(c)]
        return [closed[at] for at in sorted(closed)]

    async def _rest_minutes(self, symbol: str, since: int | None, end: int) -> list[list[Any]]:
        # KuCoin's pinned spot adapter forwards an unrecognised "until"
        # literally. Gate forbids combining a tail limit with a time filter.
        limit = MINUTE_PAGE if since is None else (end - since) // _MINUTE
        # XT drops the minute containing endTime. Subtracting 1 ms loses
        # the last closed candle and leaves a one-minute repair stuck.
        # _minute_rows still enforces the exclusive cutoff on every venue.
        params = {"until": end if self.venue == "xt" else end - 1}
        if self.venue == "kucoin":
            params = {"endAt": (end - 1) // 1000}
            if since is None:
                since = max(0, end - MINUTE_PAGE * _MINUTE)
        elif self.venue == "gate":
            if since is None:
                params = {}
            else:
                # CCXT clips "to" to start + (limit - 1) minutes and omits
                # limit on the wire. Keep the one-minute interval nonempty.
                limit = minute_page_size(self.venue)
        return await self._rest_candles(symbol, "1m", since, limit, params)

    async def _rest_candles(
        self, symbol: str, timeframe: str, since: int | None, limit: int, params: dict[str, int]
    ) -> list[list[Any]]:
        self.calls["rest_minutes" if timeframe == "1m" else "rest_listing_hours"] += 1
        try:
            page: list[list[Any]] = await self._client.fetch_ohlcv(
                symbol, timeframe, since, limit, params
            )
            return page
        except (ccxt.AuthenticationError, ccxt.PermissionDenied):
            raise ReadError(Failure.POLICY) from None
        except (ccxt.RateLimitExceeded, ccxt.DDoSProtection):
            raise ReadError(Failure.RATE_LIMIT) from None
        except (TimeoutError, ConnectionError, ccxt.BaseError):
            raise ReadError(Failure.UNAVAILABLE) from None
        except (KeyError, TypeError, ValueError, IndexError):
            raise ReadError(Failure.MALFORMED) from None

    async def _ws_minutes(self, symbol: str, since: int, end: int) -> list[list[Any]] | None:
        size = (end - since) // _MINUTE
        self.calls["ws_minutes"] += 1
        try:
            async with asyncio.timeout(self.ws_timeout):
                raw = await self._client.watch_ohlcv(symbol, "1m", since, MINUTE_PAGE)
            closed = self._minute_rows(raw, since, end)
            if len(closed) != size:
                self.calls["ws_minutes_incomplete"] += 1
            elif self.venue not in _FINAL_FLAGS:
                # As for hours, require the independent closed REST row.
                self.calls["ws_minutes_unconfirmed"] += 1
            else:
                return closed
        except (ccxt.AuthenticationError, ccxt.PermissionDenied):
            raise ReadError(Failure.POLICY) from None
        except (ccxt.RateLimitExceeded, ccxt.DDoSProtection):
            raise ReadError(Failure.RATE_LIMIT) from None
        except ReadError as error:
            if error.failure not in (Failure.MALFORMED, Failure.UNAVAILABLE, Failure.TIMEOUT):
                raise
            self._ws_failure("minutes", error)
        except (
            TimeoutError,
            ConnectionError,
            ccxt.BaseError,
            ValueError,
            KeyError,
            TypeError,
        ) as error:
            self._ws_failure("minutes", error)
        self.calls["resync_minutes"] += 1
        return None

    async def activity_minute(self, symbol: str, before_ms: int) -> int | None:
        """Latest closed, positive-volume minute in one bounded spot page."""
        self._guard()
        if (
            self.venue not in ("xt", "bingx")
            or symbol not in self.markets
            or self._client.markets.get(symbol, {}).get("id") != self.markets[symbol].raw_id
        ):
            raise ReadError(Failure.POLICY)
        if type(before_ms) is not int or not 0 < before_ms <= self.clock():
            raise ValueError("invalid activity cutoff")
        end = before_ms // _MINUTE * _MINUTE
        if not end:
            return None
        # Neither venue supplies a WS finality flag. Confirm volume against
        # the closed public history page, never our forward-filled OHLC data.
        await self._ws_minutes(symbol, max(0, end - MINUTE_PAGE * _MINUTE), end)
        limit = MINUTE_PAGE if self.venue == "xt" else minute_page_size(self.venue)
        start = max(0, end - limit * _MINUTE)
        raw = await self._rest_minutes(symbol, None if self.venue == "xt" else start, end)
        self._minute_rows(raw, start, end, limit)
        latest = None
        for row in raw:
            if start <= row[0] < end:
                if len(row) != 6:
                    raise ReadError(Failure.MALFORMED)
                if money(row[5]) > 0:
                    latest = max(latest or 0, int(row[0]) + _MINUTE)
        return latest

    async def minutes(
        self,
        symbol: str,
        since: int,
        *,
        backfill: bool = False,
        until_ms: int | None = None,
        anchor_floor_ms: int | None = None,
    ) -> list[list[Any]]:
        """One UTC page of closed minutes in [since, until_ms).

        Advance only to the last returned start plus one minute.

        WS must cover the whole requested tail. A bounded REST response with
        both endpoints may mark an interior missing observation with [start].
        This records a data gap and never invents a trade or a price. A missing
        tail is retried by the caller. After a missing prefix the feed may
        request a real left anchor inside the same listing epoch.
        """
        self._guard()
        if symbol not in self.markets:
            raise ReadError(Failure.POLICY)
        if type(backfill) is not bool or type(since) is not int or since < 0 or since % _MINUTE:
            raise ValueError("invalid minute subscription")
        if until_ms is not None and (type(until_ms) is not int or until_ms < since):
            raise ValueError("invalid minute cutoff")
        now = self.clock() // _MINUTE * _MINUTE
        limit = minute_page_size(self.venue)
        start = since
        if anchor_floor_ms is not None:
            if (
                not backfill
                or type(anchor_floor_ms) is not int
                or not 0 <= anchor_floor_ms <= since
            ):
                raise ValueError("invalid minute anchor")
            # Keep most of the bounded page for forward progress.
            first = (anchor_floor_ms + _MINUTE - 1) // _MINUTE * _MINUTE
            start = max(first, since - min(60, limit // 2) * _MINUTE)
        end = min(now, start + limit * _MINUTE)
        if until_ms is not None:
            end = min(end, until_ms // _MINUTE * _MINUTE)
        if since >= end:
            return []
        size = (end - since) // _MINUTE
        if not backfill and end == now and size <= MINUTE_PAGE:
            confirmed = await self._ws_minutes(symbol, since, end)
            if confirmed is not None:
                return confirmed
        raw = await self._rest_minutes(symbol, start, end)
        closed = self._minute_rows(raw, start, end, limit)
        if not closed or closed[0][0] > since or closed[-1][0] < since:
            raise ReadError(Failure.INCOMPLETE)
        if start == since and len(closed) == size:
            return closed
        # An explicit pending marker or clipped row is never a proven hole.
        # When a sparse page ends early, the caller may otherwise keep
        # receiving only its prior anchor. Verify the smaller interval once,
        # without a recursive retry or advancing over an absent tail.
        left, right = closed[0][0], closed[-1][0] + _MINUTE
        if len(closed) == len(raw):
            bounded = (left, right) == (start, end)
            if (
                not bounded
                and backfill
                and (start < since or (len(closed) > 1 and closed[1][0] != since + _MINUTE))
            ):
                self.calls["sparse_recheck"] += 1
                check = await self._rest_minutes(symbol, left, right)
                if len(check) != len(raw) or self._minute_rows(check, left, right, limit) != closed:
                    raise ReadError(Failure.INCOMPLETE)
                bounded = True
            if bounded:
                indexed = {row[0]: row for row in closed}
                return [indexed.get(t, [t]) for t in range(since, right, _MINUTE)]
        if start < since:
            raise ReadError(Failure.INCOMPLETE)
        for i, row in enumerate(closed):
            if row[0] != since + i * _MINUTE:
                return closed[:i]
        return closed

    async def latest_close(self, symbol: str, as_of_ms: int) -> int | None:
        """One-page evidence of a minute close in the prior 30 days.

        None means no observed close in this sample. It does not prove inactivity.
        """
        self._guard()
        observed = self._listing_markets.get(symbol)
        if observed is None or self._client.markets.get(symbol, {}).get("id") != observed.raw_id:
            raise ReadError(Failure.POLICY)
        if type(as_of_ms) is not int or not 0 < as_of_ms <= self.clock():
            raise ValueError("invalid minute cutoff")
        end = as_of_ms // _MINUTE * _MINUTE
        if not end:
            return None
        raw = await self._rest_minutes(symbol, None, end)
        closed = self._minute_rows(raw, end - 30 * 24 * _HOUR, end)
        return int(closed[-1][0]) + _MINUTE if closed else None

    async def kucoin_listing_close(self, symbol: str, start_ms: int, as_of_ms: int) -> int | None:
        """Locate an older positive listing witness without rounding its expiry to an hour."""
        self._guard()
        observed = self._listing_markets.get(symbol)
        if (
            self.venue != "kucoin"
            or observed is None
            or self._client.markets.get(symbol, {}).get("id") != observed.raw_id
        ):
            raise ReadError(Failure.POLICY)
        if (
            type(start_ms) is not int
            or type(as_of_ms) is not int
            or not max(0, as_of_ms - 30 * 24 * _HOUR) <= start_ms < as_of_ms <= self.clock()
            or as_of_ms % _HOUR
        ):
            raise ValueError("invalid listing window")
        first = (start_ms + _MINUTE - 1) // _MINUTE * _MINUTE
        if first >= as_of_ms:
            return None
        start = first // _HOUR * _HOUR
        limit = (as_of_ms - start) // _HOUR
        raw = await self._rest_candles(
            symbol, "1h", start, limit, {"endAt": (as_of_ms - 1) // 1000}
        )
        hours = self._minute_rows(raw, start, as_of_ms, limit)
        if not hours:
            return None
        if any(row[0] % _HOUR for row in hours):
            raise ReadError(Failure.MALFORMED)
        hour = hours[-1][0]
        left, right = max(first, hour), hour + _HOUR
        # The hourly page is a locator. Only a minute proves the close time
        # and distinguishes a real new-epoch print from a pre-epoch hourly bar.
        raw = await self._rest_minutes(symbol, left, right)
        closed = self._minute_rows(raw, left, right, (right - left) // _MINUTE)
        return int(closed[-1][0]) + _MINUTE if closed else None

    async def close(self) -> None:
        self._closed = True
        if self.bands is not None:
            await self.bands.close()
        if self._pending_books or self._pending_trades:
            tasks = [*self._pending_books.values(), *self._pending_trades.values()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._pending_books.clear()
            self._pending_trades.clear()
        if self._negotiating is not None:
            await asyncio.gather(self._negotiating, return_exceptions=True)
            self._negotiating = None
        await self._client.close()


type Row = dict[str, Any]


class SpotPrices:
    """A stream owns one KuCoin snapshot or one pending OKX watch per instrument."""

    def __init__(self, stream: PublicMarketStream) -> None:
        self.stream = stream
        self._latest: dict[str, Row] = {}
        self._stamp: dict[str, int] = {}
        self._ws_updates: dict[str, int] = {}
        self._pending: dict[str, asyncio.Task[Any]] = {}
        self._retry = self._index_retry = 0.0
        if stream.venue == "okx":
            # 4.5.91 can subscribe to price-limit but lacks a handler.
            original = stream._client.handle_message

            def route(client: Any, message: Any) -> None:
                arg = message.get("arg") if isinstance(message, dict) else None
                if (
                    isinstance(arg, dict)
                    and arg.get("channel") in ("price-limit", "index-tickers")
                    and "data" in message
                ):
                    key = arg.get("instId")
                    channel = arg["channel"]
                    if isinstance(key, str) and (
                        (channel == "price-limit" and key in stream._ids)
                        or (channel == "index-tickers" and key == "USDT-USD" and stream.usd_limits)
                    ):
                        # The channel may update between two book reads, when
                        # CCXT has no pending watch future for this symbol.
                        self._ws_updates[key] = self._ws_updates.get(key, 0) + 1
                        try:
                            self._save(key, okx_band(message, key, ws=True))
                        except ReadError:
                            self._latest.pop(key, None)
                            stream.calls["ws_spot_limits_unavailable"] += 1
                        client.resolve(message, channel + ":" + key)
                    return
                original(client, message)

            stream._client.handle_message = route

    def _save(self, key: str, value: Row) -> None:
        old = self._latest.get(key)
        stamp = value["timestamp"]
        prior = self._stamp.get(key, 0)
        if stamp > self.stream.clock() or stamp < prior:
            raise ReadError(Failure.STALE)
        if stamp == prior and (
            not old
            or any(
                number(old[k]) != number(value[k]) for k in value if k not in ("timestamp", "kind")
            )
        ):
            self._latest.pop(key, None)
            raise ReadError(Failure.MALFORMED)
        self._stamp[key] = stamp
        self._latest[key] = value

    async def _recover(self, key: str) -> None:
        stream = self.stream
        kucoin = stream.venue == "kucoin"
        before = self._ws_updates.get(key)
        try:
            stream._guard()
            stream.calls["resync_spot_limits"] += 1
            if kucoin:
                # The public WS ticker and CCXT's v1 ticker have no price
                # bounds. v2 publishes one public spot snapshot every 2s.
                reply = await stream._fetch(KUCOIN_TICKERS)
                rows = kucoin_bands(reply, stream._ids)
                for raw_id in self._latest.keys() - rows.keys():
                    del self._latest[raw_id]
                for raw_id, value in rows.items():
                    try:
                        self._save(raw_id, value)
                    except ReadError:
                        self._latest.pop(raw_id, None)
            else:
                if key == "USDT-USD":
                    reply = await stream._client.publicGetMarketIndexTickers({"instId": key})
                else:
                    reply = await stream._client.publicGetPublicPriceLimit({"instId": key})
                value = okx_band(reply, key, ws=False)
                if value["timestamp"] < self._stamp.get(key, 0):
                    return  # A slow fallback cannot invalidate a newer WS observation.
                self._save(key, value)
        except _RECOVERABLE:
            if kucoin:
                self._latest.clear()
            elif self._ws_updates.get(key) == before:
                self._latest.pop(key, None)
            stream.calls["spot_limits_unavailable"] += 1
        finally:
            self._pending.pop("get:" + key, None)

    async def reference(self, symbol: str, book_ms: int, age: int) -> Row | None:
        stream = self.stream
        stream._guard()
        if (
            symbol not in stream.markets
            or type(book_ms) is not int
            or type(age) is not int
            or min(book_ms, age) <= 0
            or stream._client.markets.get(symbol, {}).get("id") != stream.markets[symbol].raw_id
        ):
            raise ReadError(Failure.POLICY)
        age = min(age, stream.age)
        key = stream.markets[symbol].raw_id
        kucoin = stream.venue == "kucoin"
        needs_index = stream.venue == "okx" and symbol in stream.usd_limits
        keys = (key, "USDT-USD") if needs_index else (key,)
        if not kucoin:
            waiting = {}
            for instrument in keys:
                watch = self._pending.get(instrument)
                if watch is None:
                    stream.calls["ws_spot_limits"] += 1
                    if instrument == "USDT-USD":
                        subscription = stream._client.subscribe(
                            "public",
                            "index-tickers:USDT-USD",
                            "index-tickers",
                            None,
                            {"instId": instrument},
                        )
                    else:
                        subscription = stream._client.subscribe(
                            "public", "price-limit", "price-limit", symbol
                        )
                    watch = asyncio.create_task(subscription)
                    self._pending[instrument] = watch
                waiting[instrument] = watch
            if any(
                k not in self._latest or stream.clock() - self._latest[k]["timestamp"] > age
                for k in keys
            ):
                await asyncio.wait(waiting.values(), timeout=stream.ws_timeout)
            for instrument, watch in waiting.items():
                if not watch.done():
                    continue
                retiring = self._pending.get(instrument) is watch
                if retiring:
                    del self._pending[instrument]
                try:
                    watch.result()  # The per-client callback stores frames even between book reads.
                except _REFUSALS:
                    if retiring:
                        self._latest.pop(instrument, None)
                        stream.calls["ws_spot_limits_refused"] += 1
                    return None
                except _RECOVERABLE:
                    if retiring:
                        self._latest.pop(instrument, None)
                        stream.calls["ws_spot_limits_unavailable"] += 1
        # Never stall a book on HTTP. A newer snapshot can first be used
        # on a subsequent book whose timestamp covers the observation.
        now = stream.clock()
        valid = 0 <= now - book_ms <= age
        for instrument in keys:
            ref = self._latest.get(instrument)
            index = instrument == "USDT-USD"
            if kucoin or not ref or now - ref["timestamp"] > age:
                target = "*" if kucoin else instrument
                job = "get:" + target
                retry = self._index_retry if index else self._retry
                if time.monotonic() >= retry and job not in self._pending:
                    if index:
                        self._index_retry = time.monotonic() + 1
                    else:
                        self._retry = time.monotonic() + (2 if kucoin else 0.11)
                    self._pending[job] = asyncio.create_task(self._recover(target))
            if not ref or not now - age <= ref["timestamp"] <= book_ms:
                valid = False
        if not valid:
            return None
        result = dict(self._latest[key])
        if needs_index:
            fx = self._latest["USDT-USD"]
            result.update(index_ms=fx["timestamp"], usd_per_usdt=fx["usd_per_usdt"])
        return result

    def changed(self, symbol: str, previous: Row | None) -> bool:
        current = self._latest.get(self.stream.markets[symbol].raw_id)
        if (
            not current
            or not previous
            or any(current[field] != previous.get(field) for field in ("buy_max", "sell_min"))
        ):
            return True
        if symbol in self.stream.usd_limits:
            fx = self._latest.get("USDT-USD")
            return not fx or fx["usd_per_usdt"] != previous.get("usd_per_usdt")
        return False

    async def close(self) -> None:
        tasks = list(self._pending.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._pending.clear()
