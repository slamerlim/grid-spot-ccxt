"""Direct-only, subscription-only CCXT Pro session for a bound spot account."""

from __future__ import annotations

import asyncio
import re
import time
import zlib
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, urlsplit

import aiohttp
from yarl import URL

from grid.exchange import okx_htx_account, spot, xt_account_stream
from grid.exchange.ccxt_transport import decode_json, retry_after
from grid.exchange.models import Failure, ReadError, token

CACHE_LIMIT = 4096
_MAX_FRAME = 10 * 1024 * 1024  # Match the pinned SDK's WebSocket message limit.
# Pin the SDK's spot-only endpoints. Even a token response is not authority
# to send a key to a different host or to follow an HTTP redirect.
_ENDPOINTS = {
    "bitfinex": "wss://api.bitfinex.com/ws/2",
    "gate": "wss://api.gateio.ws/ws/v4/",
    "htx": "wss://api.huobi.pro/ws/v2",
    "okx": "wss://ws.okx.com:443/ws/v5/private",
    "xt": "wss://stream.xt.com/private",
    "bingx": "wss://open-api-ws.bingx.com/market",
    "kucoin": "wss://push-private.kucoin.com/endpoint",
}
_KUCOIN_CLASSIC_PEERS = frozenset((_ENDPOINTS["kucoin"], "wss://ws-api-spot.kucoin.com/"))
_TOKENS = {
    "xt": ("ws-token", ["private", "spot"], "/v4/ws-token"),
    "bingx": ("userDataStream", ["user", "auth", "private"], "/openApi/user/auth/userDataStream"),
    "kucoin": ("bullet-private", ["private"], "/api/v1/bullet-private"),
}
# Pinned account-wide CCXT Pro waiters, in orders/trades/balance order.
# Authentication futures and per-symbol cache notifications are independent.
_WATCH_KEYS = {
    "bitfinex": ("orders", "myTrade", "balance:exchange"),
    "gate": ("orders", "myTrades", "spot.balance"),
    "htx": ("orders#*", "trade.clearing#*#0", "accounts.update#2"),
    "okx": ("orders", "orders::myTrades", "account"),
    "xt": ("order::spot", "trade::spot", "balance::spot"),
    "bingx": ("spot:order", "spot:mytrades", "spot:balance"),
    "kucoin": ("orders-spot", "myTrades-spot", "trade:balance"),
}
TRIGGER_WATCH_KEYS = {"gate": "triggerOrders", "kucoin": "orders-spot-trigger"}
_GATE_HEADERS = {"X-Gate-Size-Decimal": "1"}
_WS_OPTIONS = {
    "bingx": {"gunzip": True},
    "htx": {"gunzip": True},
    "gate": {"options": {"headers": _GATE_HEADERS}},
    "okx": {},
}


def _bound_uid(client: Any) -> str | None:
    uid = client.uid
    return None if uid in (None, "") else token(uid)


async def _bootstrap(
    source: spot.CCXTSpotTransport,
    client: Any,
    check: Callable[[], None],
    path: str,
    api: list[str],
    config: dict[str, Any],
) -> dict[str, Any]:
    """One scoped token request. No order, balance or arbitrary HTTP method."""
    venue = source.venue
    async with asyncio.timeout(10):
        check()
        if time.monotonic() < source._blocked_until:
            raise ReadError(Failure.RATE_LIMIT)
        await client.throttle(client.calculate_rate_limiter_cost(api, "POST", path, {}, config))
        check()
        now = time.monotonic()
        if now < max(source._blocked_until, source._next_stream_token):
            raise ReadError(Failure.RATE_LIMIT)
        if venue == "xt":
            # Per-account token budget survives reconnects. Do not throttle
            # otherwise permitted cancellations behind this token deadline.
            source._next_stream_token = now + 10
        request = client.sign(path, api, "POST", {})
        parsed = urlsplit(request["url"])
        if (
            parsed.scheme != "https"
            or parsed.netloc != spot._PRIVATE_BASE[venue][0]
            or parsed.path != _TOKENS[venue][2]
            or parsed.fragment
            or request["method"] != "POST"
            or request.get("body") is not None
            or not isinstance(request["headers"], dict)
            or any(
                k.lower() in {"host", "cookie", "proxy-authorization"} for k in request["headers"]
            )
        ):
            raise ReadError(Failure.POLICY)
        if venue == "bingx":
            query = parse_qs(parsed.query, strict_parsing=True, keep_blank_values=True)
            if query.keys() != {"timestamp", "signature"} or any(
                len(x) != 1 or not x[0] for x in query.values()
            ):
                raise ReadError(Failure.POLICY)
        elif parsed.query:
            raise ReadError(Failure.POLICY)
        check()
        async with aiohttp.ClientSession(
            trust_env=False,
            cookie_jar=aiohttp.DummyCookieJar(),
            connector=aiohttp.TCPConnector(force_close=True),
        ) as http:
            http._retry_connection = False
            async with http.post(
                URL(request["url"], encoded=True),
                headers=request["headers"],
                allow_redirects=False,
                ssl=True,
            ) as response:
                if response.status in (418, 429):
                    delay = retry_after(response.headers.get("Retry-After"), time.time())
                    source._blocked_until = max(
                        source._blocked_until, time.monotonic() + (delay / 1000 if delay else 60)
                    )
                    raise ReadError(Failure.RATE_LIMIT)
                if response.status != 200:
                    raise ReadError(Failure.AUTH)
                data = bytearray()
                async for part in response.content.iter_chunked(16384):
                    if len(data) + len(part) > 65536:
                        raise ReadError(Failure.BUDGET)
                    data.extend(part)
    result = decode_json(bytes(data), 65536)
    if not isinstance(result, dict):
        raise ReadError(Failure.MALFORMED)
    if venue == "kucoin":
        spot._success(venue, result)
        row = result["data"]
        server = row["instanceServers"][0]
        if (
            server["endpoint"] not in _KUCOIN_CLASSIC_PEERS
            or server["encrypt"] is not True
            or server["protocol"] != "websocket"
            or type(server["pingInterval"]) is not int
            or not 1000 <= server["pingInterval"] <= 60000
            or not isinstance(row["token"], str)
            or not 1 <= len(row["token"]) <= 8192
        ):
            raise ReadError(Failure.MALFORMED)
    elif venue == "bingx" and (
        str(result.get("code", 0)) != "0"
        or not re.fullmatch(r"[a-zA-Z0-9._-]{1,8192}", result.get("listenKey", ""))
    ):
        raise ReadError(Failure.AUTH)
    # XT validates its own native token envelope before SDK delivery.
    return result


def prepare(
    client: Any,
    source: spot.CCXTSpotTransport,
    markets: dict[str, str],
    invalidate: Callable[[], None],
    own_task: Callable[[], bool],
    acknowledge: Callable[[str], None],
    missed: Callable[[], None],
    arriving: Callable[[str], None],
) -> None:
    """Install guards on the dedicated SDK session before its first watch."""
    venue = source.venue
    if (
        venue not in _ENDPOINTS
        or client is source._client
        or client.clients
        or client.options.get("defaultType") != "spot"
        or client.options.get("uta")
        or client.streaming.keys() - {"keepAlive", "maxPingPongMisses", "ping"}
        or client.streaming.get("ping") != getattr(client, "ping", None)
        or any(
            client.has.get(k) is not True for k in ("watchOrders", "watchMyTrades", "watchBalance")
        )
    ):
        raise ReadError(Failure.POLICY)
    # Independent SDK sessions can have the same local alias and markets
    # while belonging to different verified native users.
    if _bound_uid(client) != _bound_uid(source._client):
        raise ReadError(Failure.AUTH)
    for symbol, mid in markets.items():
        source._market(symbol, mid)
        if client.markets[symbol] != source._client.markets[symbol]:
            raise ReadError(Failure.POLICY)
    if venue == "htx" and spot._htx_account(client) != source._htx:
        raise ReadError(Failure.POLICY)

    session: aiohttp.ClientSession | None = None
    bootstrapped = False
    connected: set[str] = set()
    sockets: dict[str, Any] = {}
    endpoint = _ENDPOINTS[venue]
    client.throttler = source._client.throttler
    if venue == "bitfinex":
        client.incrementing_nonce = source._client.incrementing_nonce
    if venue in ("kucoin", "bingx"):
        # The owner fetches balances under the REST proof. An SDK background
        # snapshot would share neither the lock nor the recovery budget.
        client.options["watchBalance"] = {"fetchBalanceSnapshot": False}
    if venue == "xt":
        xt_account_stream.install(client, invalidate, acknowledge)
        client.streaming = dict(client.streaming, ping=client.ping)
    elif venue in ("okx", "htx"):
        okx_htx_account.install(client, invalidate, acknowledge, missed)
    elif venue in ("gate", "kucoin"):
        from grid.exchange import gate_kucoin_account

        gate_kucoin_account.install(client, invalidate, acknowledge, missed)
    elif venue in ("bingx", "bitfinex"):
        from grid.exchange import bingx_bitfinex_account

        bingx_bitfinex_account.install(client, invalidate, acknowledge, missed)
    if venue == "bingx":
        client.streaming = dict(client.streaming, keepAlive=30000)
    streaming = dict(client.streaming)
    client.options.update(ordersLimit=CACHE_LIMIT, tradesLimit=CACHE_LIMIT)
    client.newUpdates = True

    def check() -> None:
        source._require_direct()
        if (
            client.id != venue
            or client.number is not str
            or client.verify is not True
            or client.own_session is not True
            or client.session is not session
            or client.verbose
            or client.streaming != streaming
            # The pinned SDK merges these directly into client attributes,
            # including proxy, logging, endpoint and callback overrides.
            or client.options.get("ws") != _WS_OPTIONS.get(venue)
            or not client.enableRateLimit
            or client.options.get("sandboxMode")
            or client.options.get("maxRetriesOnFailure", 0) != 0
            or any(getattr(client, field, None) is not False for field in spot._ENV_FLAGS)
            or any(
                getattr(client, field, None) is not None
                for field in spot._ROUTES
                if field != "session"
            )
            or not spot._ROUTE_OPTIONS.isdisjoint(client.options)
        ):
            raise ReadError(Failure.POLICY)

    async def token_request(
        path: str,
        api: list[str],
        method: str,
        params: dict[str, Any],
        *,
        config: dict[str, Any],
    ) -> dict[str, Any]:
        nonlocal bootstrapped, endpoint
        if (
            bootstrapped
            or venue not in _TOKENS
            or (path, api) != _TOKENS[venue][:2]
            or method != "POST"
            or params != {}
            or not own_task()
        ):
            raise ReadError(Failure.POLICY)
        bootstrapped = True
        result = await _bootstrap(source, client, check, path, api, config)
        if venue == "kucoin":
            data = result["data"]
            endpoint = (
                data["instanceServers"][0]["endpoint"]
                + "?"
                + client.urlencode(
                    dict(token=data["token"], privateChannel=True, connectId="private")
                )
            )
        elif venue == "bingx":
            endpoint += "?listenKey=" + result["listenKey"]
        return result

    def allowed(url: str) -> bool:
        if venue == "okx":
            return url in (endpoint, okx_htx_account.BUSINESS_URL)
        return url == endpoint and (not sockets or url in sockets)

    def safe_peer(current: Any, url: str) -> bool:
        return (
            current is not None
            and allowed(url)
            and current.url == url
            and not current.proxy
            and not current.verbose
            and "cookies" not in current.options
            and current.options.get("headers") == (_GATE_HEADERS if venue == "gate" else None)
        )

    def peer(url: str) -> Any:
        check()
        if venue == "bingx" and url == "authenticationFlights":
            return sdk_client(url)
        if not allowed(url):
            raise ReadError(Failure.POLICY)
        socket = sockets.get(url)
        current = sdk_client(url)
        if not safe_peer(current, url) or (socket is not None and current is not socket):
            invalidate()
            raise ReadError(Failure.POLICY)
        if socket is None:
            sockets[url] = current
            handle = current.handle_message
            handle_text = current.handle_text_or_binary_message
            sdk_open = current.open
            send = current.send
            attempted = False
            resolve = current.resolve
            reject = current.reject
            dispatch = current.on_message_callback
            delivered: set[str] = set()
            watched = dict(zip(_WATCH_KEYS[venue], ("orders", "trades", "balance"), strict=True))

            def dispatch_once(*args: Any) -> Any:
                if venue in ("okx", "gate") and (not args or args[0] is not current):
                    invalidate()
                    return None
                # HTX can resolve both the concrete and generic order
                # listener with the same wildcard key in a single frame.
                delivered.clear()
                return dispatch(*args)

            def decode(data: str | bytes) -> None:
                # Keep plain heartbeats on the SDK path. Its JSON loader
                # otherwise discards duplicate keys and rounds decimals.
                raw = data.encode() if isinstance(data, str) else data
                if len(raw) > _MAX_FRAME:
                    raise ReadError(Failure.BUDGET)
                if raw.lstrip(b" \t\r\n")[:1] in (b"{", b"["):
                    current.on_message_callback(current, decode_json(raw, _MAX_FRAME))
                else:
                    handle_text(data)

            def deliver(result: Any, message_hash: str) -> Any:
                # CCXT drops a second resolution before the next watch
                # has rearmed. Ignore unsolicited per-symbol cache keys.
                if message_hash in watched:
                    if message_hash in current.futures:
                        # Close the gap before the awaiting coroutine runs.
                        arriving(watched[message_hash])
                        delivered.add(message_hash)
                    elif message_hash not in delivered:
                        missed()
                return resolve(result, message_hash)

            def failed(result: Any, message_hash: str | None = None) -> None:
                # The SDK receive loop can reject its futures directly without
                # invoking on_error. Revoke the proof before watchers resume.
                try:
                    reject(result, message_hash)
                finally:
                    if (
                        message_hash is None
                        or message_hash in watched
                        or message_hash == TRIGGER_WATCH_KEYS.get(venue)
                        or url == okx_htx_account.BUSINESS_URL
                    ):
                        invalidate()

            async def open_socket(*args: Any) -> None:
                # CCXT spawns this separately from its watch coroutines.
                # Cancel and reap an in-flight handshake with this generation.
                nonlocal attempted
                if attempted or not own_task():
                    invalidate()
                    return
                attempted = True
                await sdk_open(*args)

            async def send_message(message: Any) -> None:
                # A delayed authentication or subscription must not write to
                # a disconnected or retired session after SDK throttling.
                if not own_task() or not safe_peer(current, url):
                    invalidate()
                    return
                check()
                await send(message)

            def receive(message: Any) -> None:
                # The pinned SDK dispatches JSON and binary decoding from
                # a callback. Never leak malformed account bytes to asyncio.
                try:
                    if message.type in (aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED):
                        # aiohttp reports EOF this way. CCXT otherwise counts
                        # it as a fresh frame until the next receive-loop turn.
                        invalidate()
                        return
                    if message.type == aiohttp.WSMsgType.BINARY and current.gunzip:
                        # The SDK's gzip reader has no output bound. Decode one
                        # complete member before handing the SDK a text frame.
                        gz = zlib.decompressobj(zlib.MAX_WBITS + 16)
                        raw = gz.decompress(message.data, _MAX_FRAME + 1)
                        if len(raw) > _MAX_FRAME or not gz.eof or gz.unused_data:
                            invalidate()
                            return
                        message = aiohttp.WSMessage(aiohttp.WSMsgType.TEXT, raw.decode(), None)
                    handle(message)
                except Exception:
                    invalidate()

            current.handle_message = receive
            current.handle_text_or_binary_message = decode
            current.on_message_callback = dispatch_once
            current.resolve = deliver
            current.reject = failed
            current.open = open_socket
            current.send = send_message
        return current

    async def redirect(*args: Any) -> None:
        invalidate()
        raise ReadError(Failure.POLICY)

    async def handshake(_: Any, __: Any, request: Any) -> None:
        check()
        # Each pinned peer may complete one direct handshake per generation.
        url = next((u for u in sockets if request.url == URL(u)), None)
        if (
            url is None
            or url in connected
            or request.method != "GET"
            or not safe_peer(sockets[url], url)
        ):
            invalidate()
            raise ReadError(Failure.POLICY)
        connected.add(url)

    check()
    trace = aiohttp.TraceConfig()
    trace.on_request_redirect.append(redirect)
    trace.on_request_start.append(handshake)
    session = aiohttp.ClientSession(
        trust_env=False, cookie_jar=aiohttp.DummyCookieJar(), trace_configs=[trace]
    )
    session._retry_connection = False
    client.session = session
    client.request = token_request
    sdk_client = client.client
    client.client = peer
    client.on_close = client.on_error = lambda *_: invalidate()
    if venue == "bingx":
        # Do not let the SDK schedule an unowned recurring HTTP refresh.
        # Its generation ends before the pinned refresh interval instead.
        client.delay = lambda *_: None
    client.open()  # Initialize the event loop before KuCoin spawns negotiation.
