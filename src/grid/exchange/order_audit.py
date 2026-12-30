"""Fixed offline CCXT request experiment; no signing, transport or live gateway."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import inspect
import json
import re
import sys
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any, NoReturn

import ccxt  # type: ignore[import-untyped]
import ccxt.pro as ccxtpro  # type: ignore[import-untyped]

from grid.config import VENUE_IDS
from grid.domain.model import Scope, Side
from grid.domain.numbers import DomainError
from grid.exchange import htx_history, kucoin_history
from grid.exchange.bingx_history import FILL_LIMIT, FillWindow
from grid.exchange.bingx_numeric import decimal_text, unsigned_query
from grid.exchange.gate_history import OrderWindow
from grid.exchange.pagination import MAX_ORDERS, PAGE_SIZE, Cursor, active_list, native_limit
from grid.persistence.ledger import client_identity
from grid.research.artifacts import canonical, output_directory, publish
from grid.research.provenance import Observation

SYMBOL = "BASE/QUOTE"
MARKET_ID = "BASEQUOTE"
# Local bound matching CCXT's default history page. Bitfinex documents
# an ID array and 2,500 response rows, but no maximum ID-array length.
BITFINEX_TERMINAL_BATCH = 25
BITFINEX_HISTORY_PATH = "auth/r/orders/{symbol}/hist"
BITFINEX_HISTORY_PATHS = (BITFINEX_HISTORY_PATH, "auth/r/orders/hist")
HTX_PENDING_PATH = "v2/algo-orders/opening"
BINGX_OCO_PATH = "oco/openOrderList"
# Only conditional and OCO can share a pending-order query. Chase is derivatives only.
# https://www.okx.com/docs-v5/en/#order-book-trading-algo-trading-get-algo-order-list
OKX_PENDING_TYPES = (
    "conditional,oco",
    "trigger",
    "move_order_stop",
    "iceberg",
    "twap",
    "smart_iceberg",
)
VALUES = {
    "integer": ("100", "1"),
    "fractional": ("12.34567891", "0.12345678"),
    "large_fractional": ("123456789.12345677", "0.12345678"),
}
ENDPOINTS = {
    "okx": ("trade/order", ["private"]),
    "htx": ("v1/order/orders/place", ["spot", "private"]),
    "gate": ("orders", ["private", "spot"]),
    "xt": ("order", ["private", "spot"]),
    "bingx": ("trade/order", ["spot", "v1", "private"]),
    "kucoin": ("orders", ["private"]),
    "bitfinex": ("auth/w/order/submit", ["private"]),
}


class Intercepted(BaseException):
    """Stop even an SDK catch-Exception fallback before it assumes account mode."""


class TransportReached(BaseException):
    """A forbidden lower transport/signing path invalidates the whole experiment."""


def refuse(*args: object, **kwargs: object) -> NoReturn:
    raise TransportReached()


async def refuse_async(*args: object, **kwargs: object) -> NoReturn:
    raise TransportReached()


class Recorder:
    account_request = False

    def __init__(self) -> None:
        self.frame: dict[str, Any] | None = None

    async def request(
        self,
        path: object,
        api: object = None,
        method: object = "GET",
        params: object = None,
        headers: object = None,
        body: object = None,
        config: object = None,
    ) -> NoReturn:
        if (
            self.frame is not None
            or not isinstance(path, str)
            or len(path) > 128
            or not isinstance(api, list)
            or not 1 <= len(api) <= 4
            or any(not isinstance(v, str) or len(v) > 32 for v in api)
            or (method not in ("GET", "POST") and not (self.account_request and method == "DELETE"))
            or headers is not None
            or body is not None
        ):
            raise TransportReached()
        rows = params if isinstance(params, list) else [params]
        if len(rows) != 1 or not isinstance(rows[0], dict) or len(rows[0]) > 24:
            raise TransportReached()
        primitive = (
            type(path) is str
            and type(method) is str
            and type(api) is list
            and all(type(v) is str for v in api)
            and type(rows) is list
            and type(rows[0]) is dict
        )
        for key, value in rows[0].items():
            if type(key) is not str:
                primitive = False
            if self.account_request and key == "id" and isinstance(value, list):
                if type(value) is not list:
                    primitive = False
                if path in BITFINEX_HISTORY_PATHS:
                    if (
                        api != ["private"]
                        or method != "POST"
                        or not isinstance(params, dict)
                        or ("symbol" in params) != (path == BITFINEX_HISTORY_PATH)
                        or not 1 <= len(value) <= BITFINEX_TERMINAL_BATCH
                        or any(type(i) is not int or not 0 < i < 2**63 for i in value)
                        or len(set(value)) != len(value)
                        or (
                            len(value) > 1
                            and (
                                type(params.get("limit")) is not int
                                or params["limit"] != len(value)
                            )
                        )
                    ):
                        raise TransportReached()
                elif len(value) != 1 or type(value[0]) is not int:
                    raise TransportReached()
                continue
            if (
                not isinstance(key, str)
                or len(key) > 64
                or type(value) not in (str, int, float, bool, type(None))
                or isinstance(value, str)
                and len(value) > 256
            ):
                raise TransportReached()
        frame = {"path": path, "api": api, "method": method, "params": params}
        # Validated SDK primitives need no recursive conversion. ASCII escaping
        # keeps len equal to the byte count. Preserve canonical subclass handling.
        raw = (
            json.dumps(frame, sort_keys=True, separators=(",", ":"), allow_nan=False)
            if primitive
            else canonical(frame)
        )
        if len(raw) > 16384:
            raise TransportReached()
        self.frame = json.loads(raw)  # Detach before the SDK can mutate its request dictionary.
        raise Intercepted()


def options(venue: str, explicit: bool) -> dict[str, object]:
    result: dict[str, object] = {"defaultType": "spot"}
    if explicit:
        if venue == "okx":
            result["createOrder"] = "privatePostTradeOrder"
        elif venue == "gate":
            result["unifiedAccount"] = False
        elif venue == "kucoin":
            result.update(uta=False, hf=False)
    return result


def market(venue: str) -> dict[str, object]:
    return {
        "id": MARKET_ID,
        "symbol": SYMBOL,
        "base": "BASE",
        "quote": "QUOTE",
        "baseId": "BASE",
        "quoteId": "QUOTE",
        "spot": True,
        "type": "spot",
        "contract": False,
        "swap": False,
        "linear": False,
        "active": True,
        "precision": {
            "price": 5 if venue == "bitfinex" else "0.00000001",
            "amount": 8 if venue == "bitfinex" else "0.00000001",
        },
        "limits": {},
        "info": {},
    }


def expected(venue: str, side: Side, client: str) -> tuple[dict[str, object], str, str, str]:
    row: dict[str, object] = {"symbol": MARKET_ID, "type": "limit", "side": str(side)}
    price, amount, client_field = "price", "amount", "clientOrderId"
    if venue == "okx":
        row = {
            "instId": MARKET_ID,
            "ordType": "limit",
            "side": str(side),
            "tdMode": "cash",
            "tgtCcy": "base_ccy",
        }
        price, amount, client_field = "px", "sz", "clOrdId"
    elif venue == "htx":
        row = {"symbol": MARKET_ID, "type": str(side) + "-limit", "account-id": "101"}
        client_field = "client-order-id"
    elif venue == "gate":
        row = {"currency_pair": MARKET_ID, "type": "limit", "side": str(side), "account": "spot"}
        client_field = "text"
    elif venue in {"xt", "bingx"}:
        row = {"symbol": MARKET_ID, "type": "LIMIT", "side": str(side).upper()}
        amount = "quantity"
        if venue == "xt":
            row.update(bizType="SPOT", timeInForce="GTC")
        else:
            client_field = "newClientOrderId"
    elif venue == "kucoin":
        amount, client_field = "size", "clientOid"
    elif venue == "bitfinex":
        row = {"symbol": MARKET_ID, "type": "EXCHANGE LIMIT"}
        client_field = "cid"
    row[client_field] = "t-" + client if venue == "gate" else client
    return row, price, amount, client_field


def exact(value: object, desired: Decimal) -> bool:
    # Floats are deliberately rejected even if decimal string formatting appears reversible.
    if type(value) not in (str, int):
        return False
    try:
        return Decimal(value) == desired  # type: ignore[arg-type]
    except (ArithmeticError, ValueError):
        return False


def checks(
    frame: dict[str, Any] | None,
    venue: str,
    side: Side,
    price: str,
    amount: str,
    client: str,
    explicit: bool,
    *,
    hf: bool = False,
) -> dict[str, bool]:
    row, price_key, amount_key, client_field = expected(venue, side, client)
    endpoint, api = ENDPOINTS[venue]
    if hf and venue == "kucoin":
        endpoint = "hf/orders"
    if venue == "okx" and not explicit:
        endpoint = "trade/batch-orders"
    frame = {} if frame is None else frame
    payload = frame.get("params", {})
    if venue == "okx" and not explicit:
        payload = payload[0] if isinstance(payload, list) and len(payload) == 1 else {}
    payload = payload if isinstance(payload, dict) else {}
    desired_amount = (
        -Decimal(amount) if venue == "bitfinex" and side is Side.SELL else Decimal(amount)
    )
    return {
        "intended_order_endpoint": (frame.get("path"), frame.get("api"), frame.get("method"))
        == (endpoint, api, "POST"),
        "spot_limit_fields": all(payload.get(k) == v for k, v in row.items() if k != client_field),
        "exact_price_without_float": exact(payload.get(price_key), Decimal(price)),
        "exact_amount_without_float": exact(payload.get(amount_key), desired_amount),
        "expected_client_encoding": payload.get(client_field) == row[client_field],
        "internal_client_id_unchanged": payload.get(client_field) == client,
        "no_extra_order_fields": set(payload) == set(row) | {price_key, amount_key},
    }


def _offline_client(
    venue: str, chosen: dict[str, object], recorder: Recorder, text_numbers: bool
) -> Any:
    async def intercept(_client: Any, *args: Any, **kwargs: Any) -> NoReturn:
        await recorder.request(*args, **kwargs)

    base: Any = getattr(ccxtpro, venue)
    overrides: dict[str, Any] = {
        "request": intercept,
        "fetch": refuse_async,
        "fetch2": refuse_async,
        "sign": refuse,
    }
    if text_numbers:
        # Only this disposable, transport-denied experiment changes SDK conversion.
        overrides["parse_to_numeric"] = staticmethod(decimal_text)
    offline: Any = type(
        "OfflineOrderAudit",
        (base,),
        overrides,
    )
    return offline({"options": chosen})


# Fixed spot routes for the pinned private API. Signing and transport are
# disabled even if the SDK takes an unexpected fallback path.
_PRIVATE_ROUTES = {
    "okx": (
        "account/balance",
        "trade/orders-pending",
        "trade/orders-history",
        "trade/fills-history",
        "trade/order",
        "trade/cancel-order",
    ),
    "htx": (
        "v1/account/accounts/{account-id}/balance",
        "v1/order/openOrders",
        "v1/order/orders",
        "v1/order/matchresults",
        "v1/order/orders/{order-id}",
        "v1/order/orders/{order-id}/submitcancel",
    ),
    "gate": (
        "accounts",
        "open_orders",
        "orders",
        "my_trades",
        "orders/{order_id}",
        "orders/{order_id}",
    ),
    "xt": (
        "balances",
        "open-order",
        "history-order",
        "trade",
        "order/{orderId}",
        "order/{orderId}",
    ),
    "bingx": (
        "account/balance",
        "trade/openOrders",
        "trade/historyOrders",
        "trade/myTrades",
        "trade/query",
        "trade/cancel",
    ),
    "kucoin": (
        "accounts",
        "orders",
        "orders",
        "fills",
        "hf/orders/{orderId}",
        "hf/orders/{orderId}",
    ),
    "bitfinex": (
        "auth/r/wallets",
        "auth/r/orders/{symbol}",
        BITFINEX_HISTORY_PATH,
        "auth/r/trades/{symbol}/hist",
        "auth/r/orders/{symbol}",
        "auth/w/order/cancel",
    ),
}
_PRIVATE_METHODS = ("balances", "open", "closed", "trades", "order", "cancel")
_XT_CLIENT_ID = r"g[a-zA-Z0-9]{21}"


# Fixed methods on CCXT's pinned private spot SDK. These avoid implicit
# FILLED filters, sort/truncate operations and loss of native page cursors.
_PAGE_METHODS = {
    "okx": (
        "privateGetTradeOrdersPending",
        "privateGetTradeOrdersHistory",
        "privateGetTradeFillsHistory",
    ),
    "htx": (
        "spotPrivateGetV1OrderOpenOrders",
        "spotPrivateGetV1OrderOrders",
        "spotPrivateGetV1OrderMatchresults",
    ),
    "gate": ("privateSpotGetOpenOrders", "privateSpotGetOrders", "privateSpotGetMyTrades"),
    "bingx": (
        "spotV1PrivateGetTradeOpenOrders",
        "spotV1PrivateGetTradeHistoryOrders",
        "spotV1PrivateGetTradeMyTrades",
    ),
    "bitfinex": (
        "privatePostAuthROrders",
        "privatePostAuthROrdersHist",
        "privatePostAuthRTradesHist",
    ),
    "xt": ("privateSpotGetOpenOrder", "privateSpotGetHistoryOrder", "privateSpotGetTrade"),
}


async def account_request(client: Any, stream: str, params: dict[str, Any]) -> Any:
    index = ("open", "closed", "trades").index(stream)
    if client.id == "kucoin":
        return await kucoin_history.request(client, stream, params)
    if client.id == "htx" and stream == "closed" and "symbol" not in params:
        return await client.spotPrivateGetV1OrderHistory(dict(params))
    if client.id == "htx" and stream == "trades" and "order-id" in params:
        return await client.spotPrivateGetV1OrderOrdersOrderIdMatchresults(dict(params))
    method = _PAGE_METHODS[client.id][index]
    if client.id == "gate" and stream == "open" and "currency_pair" in params:
        method = "privateSpotGetOrders"
    if client.id == "bitfinex":
        if "symbol" in params:
            method = (
                "privatePostAuthROrdersSymbol",
                "privatePostAuthROrdersSymbolHist",
                "privatePostAuthRTradesSymbolHist",
            )[index]
        if "id" in params:
            # Do not let a mutable SDK parameter change the preflight frame.
            return await getattr(client, method)(dict(params, id=list(params["id"])))
    return await getattr(client, method)(dict(params))


def _account_params(venue: str, stream: str, cursor: Cursor | None, raw_id: str) -> dict[str, Any]:
    if raw_id and (not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", raw_id) or raw_id in (".", "..")):
        raise DomainError("invalid account symbol")
    params: dict[str, Any] = {}
    if raw_id:
        key = {"okx": "instId", "gate": "currency_pair"}.get(venue, "symbol")
        params[key] = raw_id
    if venue == "xt":
        params["bizType"] = "SPOT"
        if stream != "open":
            params.update(direction="NEXT", limit=PAGE_SIZE)
        if stream == "closed":
            params["hiddenCanceled"] = "false"
        if cursor and not re.fullmatch(r"[1-9][0-9]{0,127}", cursor.last_id):
            raise DomainError("invalid XT account continuation")
    elif venue == "okx":
        params.update(instType="SPOT", limit=PAGE_SIZE)
    elif venue == "htx":
        if stream == "closed" and not raw_id:
            return htx_history.params(cursor)
        params.update(size=native_limit(venue, stream))
        if stream == "open":
            params["account-id"] = "101"
        elif not raw_id:
            raise DomainError("HTX history requires a symbol")
        elif stream == "closed":
            params["states"] = "filled,partial-canceled,canceled"
    elif venue == "gate":
        params.update(account="spot", limit=PAGE_SIZE)
        if stream == "open" and raw_id:
            params["status"] = "open"
        if stream == "closed":
            params["status"] = "finished"
    elif venue == "kucoin":
        return kucoin_history.params(stream, raw_id, cursor)
    elif venue == "bitfinex":
        if stream != "open":
            params["limit"] = native_limit(venue, stream)
    elif venue == "bingx":
        if stream == "closed":
            params.update(pageSize=PAGE_SIZE)
            if cursor and cursor.page * PAGE_SIZE > 10000:
                raise DomainError("BingX history boundary")
        elif stream == "trades":
            if type(cursor) is not FillWindow:
                raise DomainError("BingX requires bounded fill dates")
            params.update(limit=FILL_LIMIT)
    else:
        raise DomainError("unsupported account route")
    if cursor:
        if active_list(venue, stream):
            raise DomainError("active order list has no continuation")
        params.update(cursor.params(venue, stream))
    return params


def limit_params(client: Any, command: dict[str, Any]) -> dict[str, Any]:
    """Build the fixed spot parameters for both preflight and the scoped SDK."""
    cid = command["client_id"]
    if client.id == "bitfinex":
        if (
            not isinstance(cid, str)
            or not re.fullmatch(r"[1-9][0-9]{0,13}", cid)
            or int(cid) >= 1 << 44
            or command.get("id") != cid
        ):
            raise DomainError("unverified Bitfinex creation sequence")
        return {"clientOrderId": int(cid)}
    pattern = _XT_CLIENT_ID if client.id == "xt" else r"g[a-zA-Z0-9]{26}"
    if not isinstance(cid, str) or not re.fullmatch(pattern, cid):
        raise DomainError("invalid LIMIT client ID")
    params: dict[str, Any] = {"clientOrderId": cid}
    if client.id == "kucoin":
        params["hf"] = True
    if client.id == "xt":
        params.update(timeInForce="GTC", bizType="SPOT")
    if client.id == "bingx":
        # CCXT 4.5.91 casts fractional spot terms to float, then merges
        # explicit params. Use only the SDK's exact precision-checked text.
        # The recorder independently checks the resulting final request.
        symbol = command["symbol"]
        amount, price = decimal_text(command["amount"]), decimal_text(command["price"])
        qty = decimal_text(client.amount_to_precision(symbol, amount))
        px = decimal_text(client.price_to_precision(symbol, price))
        if Decimal(qty) != Decimal(amount) or Decimal(px) != Decimal(price):
            raise DomainError("BingX precision changed LIMIT terms")
        params.update(quantity=qty, price=px)
    return params


class PaperBuilder:
    """One transport-denied SDK fixture per synthetic venue. No user parameters."""

    def __init__(self, venue: str, *, paper_roster: bool = False) -> None:
        if venue not in ENDPOINTS or ccxt.__version__ != "4.5.91":
            raise DomainError("unsupported SDK fixture")
        self.venue = venue
        self.recorder = Recorder()
        self._client = _offline_client(venue, options(venue, True), self.recorder, False)
        self._client.number = str
        self._client.accounts = [{"id": "101", "type": "spot", "info": {}}]
        self._lock = asyncio.Lock()
        self._order_rows: dict[str, dict[str, Any]] | None = {} if paper_roster else None

    def _market_row(self, symbol: str, mid: str, terms: dict[str, Any]) -> dict[str, Any]:
        base, _, quote = symbol.partition("/")
        if not base or quote != "USDT" or not isinstance(mid, str) or not 0 < len(mid) <= 128:
            raise DomainError("invalid invented spot market")
        # Reads carry no order precision. Keep the latest checked terms on
        # the same invented instrument, never on a new placement or raw ID.
        if not terms and self._order_rows is not None:
            prior = self._order_rows.get(symbol)
            if prior is not None and prior["id"] == mid:
                return prior
        row = market(self.venue)
        if "amount_tick" in terms and self.venue != "bitfinex":
            row["precision"] = {"amount": terms["amount_tick"], "price": terms["price_tick"]}
        elif self.venue == "bitfinex" and "price_digits" in terms:
            row["precision"] = {
                "amount": -int(str(Decimal(terms["amount_tick"]).normalize().as_tuple().exponent)),
                "price": terms["price_digits"],
            }
        return {
            **row,
            "symbol": symbol,
            "id": mid,
            "base": base,
            "baseId": base,
            "quote": "USDT",
            "quoteId": "USDT",
        }

    def _market(self, symbol: str, mid: str, terms: dict[str, Any]) -> dict[str, Any]:
        row = self._market_row(symbol, mid, terms)
        client = self._client
        existing = (client.markets or {}).get(symbol)
        if (
            not existing
            or existing["symbol"] != symbol
            or existing["id"] != mid
            or existing["precision"] != row["precision"]
        ):
            client.set_markets([row])
        return row

    async def account_markets(self, symbols: dict[str, str]) -> None:
        """Install the finite account roster once. Each SDK call still checks its own terms."""
        async with self._lock:
            installed = self._client.markets or {}
            rows = [
                self._market_row(symbol, mid or symbol.partition("/")[0] + "USDT", {})
                for symbol, mid in symbols.items()
            ]
            for row in rows:
                existing = installed.get(row["symbol"])
                if (
                    not existing
                    or existing["id"] != row["id"]
                    or existing["precision"] != row["precision"]
                ):
                    self._client.set_markets(rows)
                    break

    async def public_read(self, kind: str, symbol: str, raw_id: str, since: int = 0) -> None:
        """Validate the unified public data requests on the same isolated SDK."""
        if kind not in ("history", "book"):
            raise DomainError("unsupported feed request")
        client = self._client
        async with self._lock:
            self._market(symbol, raw_id, {})
            self.recorder.frame = None
            try:
                async with asyncio.timeout(5):
                    if kind == "history":
                        await client.fetch_ohlcv(symbol, "1h", since, 100)
                    else:
                        await client.fetch_order_book(symbol, 20)
                raise DomainError("missing public SDK interception")
            except Intercepted:
                self._check_read(self.recorder.frame, raw_id)
            except (TransportReached, ccxt.BaseError):
                raise DomainError("public SDK path refused") from None

    def _check_read(self, frame: dict[str, Any] | None, raw_id: str) -> None:
        if (
            frame is None
            or frame["method"] != "GET"
            or "public" not in frame["api"]
            or "private" in frame["api"]
            or raw_id not in frame["params"].values()
        ):
            raise DomainError("unexpected public SDK route")

    async def xt_client_order(self, symbol: str, raw_id: str, client_id: str) -> dict[str, str]:
        """Preflight the XT query endpoint for a previously submitted GRID ID."""
        if (
            self.venue != "xt"
            or type(client_id) is not str
            or not re.fullmatch(_XT_CLIENT_ID, client_id)
        ):
            raise DomainError("invalid XT lookup identity")
        # CCXT 4.5.91 adds media to the signed query *after* encoding the URL
        # for /v4/order, including GET. Supply its fixed value up front so
        # the two queries agree. No caller-supplied query fields are forwarded.
        params = {"clientOrderId": client_id, "media": "CCXT"}
        async with self._lock:
            self._market(symbol, raw_id, {})
            self.recorder.frame = None
            try:
                async with asyncio.timeout(5):
                    await self._client.privateSpotGetOrder(dict(params))
                raise DomainError("missing XT lookup interception")
            except Intercepted:
                if self.recorder.frame != dict(
                    path="order", api=["private", "spot"], method="GET", params=params
                ):
                    raise DomainError("unexpected XT lookup route") from None
            except (TransportReached, ccxt.BaseError):
                raise DomainError("XT lookup path refused") from None
        return params

    async def pending_orders(self, kind: str, *, account_id: int | None = None) -> dict[str, Any]:
        """Preflight one account-wide SPOT query. Any pending algo is unowned."""
        if type(kind) is not str or account_id is not None and self.venue != "htx":
            raise DomainError("invalid pending order scope")
        if self.venue == "okx" and kind in OKX_PENDING_TYPES:
            # CCXT 4.5.91 fetch_open_orders sends conditional,oco and
            # smart_iceberg to the ordinary orders route.
            path = "trade/orders-algo-pending"
            method = self._client.privateGetTradeOrdersAlgoPending
            params = dict(instType="SPOT", ordType=kind, limit=1)
        elif self.venue == "gate" and kind == "price_orders":
            # Gate calls dedicated spot "normal" on its price-order endpoint.
            # https://www.gate.com/docs/developers/apiv4/en/spot/#query-running-auto-order-list
            path = "price_orders"
            method = self._client.privateSpotGetPriceOrders
            params = dict(account="normal", limit=1, offset=0, status="open")
        elif self.venue == "gate" and kind == "pov_orders":
            # POV has no account selector. Omit pair and side to include all orders.
            # https://www.gate.com/docs/developers/apiv4/en/spot/#list-spot-pov-orders
            path = "pov_orders"
            method = self._client.privateSpotGetPovOrders
            params = dict(limit=1, page=1, status="open")
        elif self.venue == "kucoin" and kind in kucoin_history.PENDING_METHODS:
            path = kind
            method = getattr(self._client, kucoin_history.PENDING_METHODS[kind])
            params = dict(currentPage=1, pageSize=1)
            if kind == "oco/orders":
                params["version"] = "v3"
        elif self.venue == "bingx" and kind == BINGX_OCO_PATH:
            # An empty page can also mean the index exceeds the inventory.
            # Only the account-wide first page can prove it is empty.
            path = BINGX_OCO_PATH
            method = self._client.spotV1PrivateGetOcoOpenOrderList
            params = dict(pageIndex=1, pageSize=1)
        elif (
            self.venue == "htx"
            and kind == HTX_PENDING_PATH
            and type(account_id) is int
            and 0 < account_id < 2**63
        ):
            path = HTX_PENDING_PATH
            method = self._client.spotPrivateGetV2AlgoOrdersOpening
            params = dict(accountId=account_id, limit=1)
        else:
            raise DomainError("invalid pending order scope")
        async with self._lock:
            self.recorder.frame = None
            try:
                async with asyncio.timeout(5):
                    await method(dict(params))
                raise DomainError("missing pending order interception")
            except Intercepted:
                if self.recorder.frame != dict(
                    path=path, api=ENDPOINTS[self.venue][1], method="GET", params=params
                ):
                    raise DomainError("unexpected pending order route") from None
            except (TransportReached, ccxt.BaseError):
                raise DomainError("pending order query refused") from None
        return params

    async def account_page(
        self,
        stream: str,
        cursor: Cursor | None,
        raw_id: str,
        *,
        terminal_ids: tuple[str, ...] | None = None,
        match_order: str | None = None,
        gate_match: OrderWindow | None = None,
    ) -> dict[str, Any]:
        """Preflight one fixed spot read with optional market scope."""
        if stream not in ("open", "closed", "trades"):
            raise DomainError("unsupported account request")
        params = _account_params(self.venue, stream, cursor, raw_id)
        if terminal_ids is not None:
            if (
                self.venue != "bitfinex"
                or stream != "closed"
                or cursor is not None
                or type(terminal_ids) is not tuple
                or not 1 <= len(terminal_ids) <= BITFINEX_TERMINAL_BATCH
                or (not raw_id and len(terminal_ids) == 1)
                or any(
                    type(k) is not str
                    or not re.fullmatch(r"[1-9][0-9]{0,18}", k)
                    or int(k) >= 2**63
                    for k in terminal_ids
                )
                or len(set(terminal_ids)) != len(terminal_ids)
            ):
                raise DomainError("invalid Bitfinex terminal scope")
            params = {"id": [int(k) for k in terminal_ids]}
            if raw_id:
                params["symbol"] = raw_id
            if len(terminal_ids) > 1:
                params["limit"] = len(terminal_ids)
        path = _PRIVATE_ROUTES[self.venue][_PRIVATE_METHODS.index(stream)]
        if match_order is not None:
            if (
                self.venue != "htx"
                or stream != "trades"
                or not raw_id
                or cursor is not None
                or type(match_order) is not str
                or not re.fullmatch(r"[1-9][0-9]{0,18}", match_order)
                or int(match_order) >= 2**63
            ):
                raise DomainError("invalid HTX match scope")
            params = {"order-id": match_order}
            path = "v1/order/orders/{order-id}/matchresults"
        if gate_match is not None:
            if (
                self.venue != "gate"
                or stream != "trades"
                or not raw_id
                or type(gate_match) is not OrderWindow
                or cursor is not None
                and (cursor.page - 1) * PAGE_SIZE > 100_000
            ):
                raise DomainError("invalid Gate match scope")
            params.update(gate_match.params())
        if self.venue == "kucoin":
            path = kucoin_history.PATHS[stream]
        if self.venue == "htx" and stream == "closed" and not raw_id:
            path = "v1/order/history"
        if self.venue == "gate" and stream == "open" and raw_id:
            path = "orders"
        if self.venue == "bitfinex" and not raw_id:
            path = path.replace("/{symbol}", "")
        method = "POST" if self.venue == "bitfinex" else "GET"
        async with self._lock:
            self.recorder.frame = None
            self.recorder.account_request = True
            try:
                async with asyncio.timeout(5):
                    await account_request(self._client, stream, params)
                raise DomainError("missing account interception")
            except Intercepted:
                if self.recorder.frame != dict(
                    path=path, api=ENDPOINTS[self.venue][1], method=method, params=params
                ):
                    raise DomainError("unexpected account route") from None
            except (TransportReached, ccxt.BaseError):
                raise DomainError("account path refused") from None
            finally:
                self.recorder.account_request = False
        return params

    async def private(
        self,
        operation: str,
        symbol: str = "",
        raw_id: str = "",
        external_id: str = "",
        cursor: Cursor | None = None,
    ) -> None:
        """Construct one authenticated-method request up to the pre-signing guard."""
        if operation not in _PRIVATE_METHODS or (operation == "balances") != (not symbol):
            raise DomainError("unsupported account request")
        by_id = operation in ("order", "cancel")
        if by_id and (
            re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", external_id) is None
            or (external_id.isdigit() and external_id.startswith("0"))
            or (
                self.venue == "bitfinex"
                and (not external_id.isdigit() or int(external_id) > 2**63 - 1)
            )
        ):
            raise DomainError("invalid mock external order ID")
        active = active_list(self.venue, operation)
        # The invented paper roster may slice its own records locally. Never
        # project that internal offset onto an unpaginated exchange endpoint.
        if active and cursor is not None and self._order_rows is None:
            raise DomainError("active order list has no continuation")
        params = {} if cursor is None or active else cursor.params(self.venue, operation)
        if not by_id and external_id:
            raise DomainError("unexpected external order ID")
        client = self._client
        async with self._lock:
            if symbol or not client.markets:
                mid = raw_id or (symbol.split("/")[0] or "MOCK") + "USDT"
                # A lookup or cancellation has no price/amount terms. Keep the
                # same instrument's precision between placements and confirmations.
                existing = (
                    (client.markets or {}).get(symbol)
                    if by_id and self._order_rows is None
                    else None
                )
                if not existing or existing["symbol"] != symbol or existing["id"] != mid:
                    self._market(symbol or "MOCK/USDT", mid, {})
            self.recorder.frame = None
            self.recorder.account_request = True
            try:
                async with asyncio.timeout(5):
                    if operation == "balances":
                        await client.fetch_balance()
                    elif operation == "open":
                        await client.fetch_open_orders(
                            symbol, None, None if active else PAGE_SIZE, dict(params)
                        )
                    elif operation == "closed":
                        await client.fetch_closed_orders(symbol, None, 100, dict(params))
                    elif operation == "trades":
                        await client.fetch_my_trades(symbol, None, 100, dict(params))
                    elif operation == "order":
                        await client.fetch_order(
                            external_id, symbol, {"hf": True} if self.venue == "kucoin" else {}
                        )
                    else:
                        await client.cancel_order(
                            external_id, symbol, {"hf": True} if self.venue == "kucoin" else {}
                        )
                raise DomainError("missing private SDK interception")
            except Intercepted:
                frame = self.recorder.frame
            except (TransportReached, ccxt.BaseError):
                raise DomainError("private SDK path refused") from None
            finally:
                self.recorder.account_request = False
            self._check_private(frame, operation, raw_id or symbol.replace("/", ""), external_id)
            if params and (
                frame is None or any(frame["params"].get(k) != v for k, v in params.items())
            ):
                raise DomainError("SDK dropped account continuation")

    def _check_private(self, frame: dict[str, Any] | None, op: str, mid: str, oid: str) -> None:
        venue = self.venue
        path = _PRIVATE_ROUTES[venue][_PRIVATE_METHODS.index(op)]
        method = "POST" if venue == "bitfinex" else "GET"
        if op == "cancel":
            method = "DELETE" if venue in ("gate", "xt", "kucoin") else "POST"
        if frame is None or (frame["api"], frame["path"], frame["method"]) != (
            ENDPOINTS[venue][1],
            path,
            method,
        ):
            raise DomainError("unexpected private SDK route")
        params = frame["params"]
        if venue == "kucoin" and oid and params != {"symbol": mid, "orderId": oid}:
            raise DomainError("unexpected KuCoin HF order scope")
        if venue == "xt" and op == "open" and params != {"symbol": mid, "bizType": "SPOT"}:
            raise DomainError("unexpected XT open-order query")
        if (
            venue == "xt"
            and op == "closed"
            and {k: v for k, v in params.items() if k != "fromId"}
            != {
                "bizType": "SPOT",
                "state": "FILLED",
                "symbol": mid,
                "limit": 100,
            }
        ):
            raise DomainError("unexpected XT spot history scope")
        if op != "balances" and not (
            oid and (venue in ("htx", "xt", "kucoin") or (venue == "bitfinex" and op == "cancel"))
        ):
            key = {"okx": "instId", "gate": "currency_pair"}.get(venue, "symbol")
            if params.get(key) != mid:
                raise DomainError("unexpected private SDK symbol")
        if oid:
            key = {"okx": "ordId", "htx": "order-id", "gate": "order_id", "bitfinex": "id"}.get(
                venue, "orderId"
            )
            expected_id: object = oid
            if venue == "bitfinex":
                expected_id = [int(oid)] if op == "order" else int(oid)
            if params.get(key) != expected_id:
                raise DomainError("unexpected private SDK identity")

    async def prepare(self, command: dict[str, Any]) -> str:
        """Check a mock spot LIMIT before admitting it to the invented account."""
        venue, client = self.venue, self._client
        symbol, cid = command["symbol"], command["client_id"]
        side = Side(command["side"])
        price, amount = decimal_text(command["price"]), decimal_text(command["amount"])
        if (
            command["venue"] != venue
            or command["order_type"] != "limit"
            or not symbol.endswith("/USDT")
            or symbol.count("/") != 1
        ):
            raise DomainError("invalid synthetic LIMIT")
        base = symbol.split("/")[0]
        mid = command.get("raw_id", base + "USDT")
        if not isinstance(mid, str) or not 0 < len(mid) <= 128:
            raise DomainError("invalid invented market ID")
        async with self._lock:
            row = self._market(symbol, mid, command)
            self.recorder.frame = None
            try:
                async with asyncio.timeout(5):
                    await client.create_order(
                        symbol, "limit", str(side), amount, price, limit_params(client, command)
                    )
                raise DomainError("expected SDK interception")
            except Intercepted:
                frame = self.recorder.frame
            except TransportReached:
                raise DomainError("forbidden lower SDK path") from None
            except ccxt.BaseError:
                raise DomainError("SDK refused invented LIMIT") from None
            result = self._check(frame, side, cid, mid, amount, price)
            if self._order_rows is not None:
                if symbol not in self._order_rows and len(self._order_rows) >= MAX_ORDERS:
                    self._order_rows.pop(next(iter(self._order_rows)))
                self._order_rows[symbol] = row
            return result

    def _check(
        self, frame: dict[str, Any] | None, side: Side, cid: str, mid: str, amount: str, price: str
    ) -> str:
        if frame is None:
            raise DomainError("missing SDK request")
        # Compare against the existing independent spot field contract.
        fields, _, _, key = expected(self.venue, side, cid)
        params = dict(frame["params"])
        if self.venue == "bitfinex":
            if type(params.get(key)) is not int or str(params[key]) != cid:
                raise DomainError("SDK changed numeric Bitfinex identity")
            params[key] = cid
        for field, value in fields.items():
            if value == MARKET_ID:
                if params.get(field) != mid:
                    raise DomainError("SDK changed spot symbol")
                params[field] = MARKET_ID
        flags = checks(
            {**frame, "params": params}, self.venue, side, price, amount, cid, True, hf=True
        )
        flags.pop("internal_client_id_unchanged")
        if not all(flags.values()):
            raise DomainError("SDK changed approved LIMIT terms")
        return str(params[key])

    async def close(self) -> None:
        await self._client.close()


async def case(
    venue: str,
    side: Side,
    values: str,
    *,
    explicit: bool,
    short_id: bool,
    text_numbers: bool = False,
) -> dict[str, object]:
    if (
        venue not in VENUE_IDS
        or not isinstance(side, Side)
        or values not in VALUES
        or type(explicit) is not bool
        or type(short_id) is not bool
        or type(text_numbers) is not bool
        or text_numbers
        and (venue != "bingx" or not explicit or ccxt.__version__ != "4.5.91")
    ):
        raise DomainError("unknown fixed SDK audit fixture")
    recorder = Recorder()

    chosen = options(venue, explicit)
    client = _offline_client(venue, chosen, recorder, text_numbers)
    price, amount = VALUES[values]
    internal = client_identity(Scope(venue, "invented", SYMBOL, "audit", "grid", "fixture"), 1)
    supplied = "g" + internal[:15] if short_id else internal
    outcome = "intercepted"
    query: str | None = None
    try:
        if any(getattr(client, k, None) for k in ("apiKey", "secret", "password", "token")):
            raise DomainError("audit client unexpectedly has credentials")
        client.set_markets([market(venue)])
        client.accounts = [{"id": "101", "type": "spot", "info": {}}]
        try:
            async with asyncio.timeout(5):
                await client.create_order(
                    SYMBOL, "limit", str(side), amount, price, {"clientOrderId": supplied}
                )
            raise DomainError("SDK order unexpectedly returned without interception")
        except Intercepted:
            if recorder.frame is None:
                raise DomainError("SDK interception lacks a captured request") from None
        except ccxt.BadRequest:
            # Current Gate rejects the full internal ID before reaching request().
            if venue != "gate" or short_id or recorder.frame is not None:
                raise DomainError("unexpected SDK builder refusal") from None
            outcome = "builder_refused"
        if text_numbers:
            query = unsigned_query(recorder.frame, side, price, amount, supplied)
            if recorder.frame is None:
                raise DomainError("prepared request unavailable")
            # Exercise only the pure encoding steps inspected in pinned BingX sign().
            # Omit timestamp, credentials, HMAC, URL construction and sign() itself.
            parsed = client.parse_params(client.keysort(recorder.frame["params"]))
            if client.rawencode(parsed, True) != query or client.urlencode(parsed, True) != query:
                raise DomainError("SDK unsigned encoding differs from validated text")
    except TransportReached:
        raise DomainError("forbidden SDK transport or signing path reached") from None
    finally:
        async with asyncio.timeout(3):
            await client.close()
    base: Any = getattr(ccxtpro, venue)
    source = Path(inspect.getfile(base.create_order))
    if source.stat().st_size > 2 * 1024**2:
        raise DomainError("SDK source fingerprint exceeds bound")
    result = {
        "venue": venue,
        "side": str(side),
        "values": values,
        "explicit_spot_fixture": explicit,
        "client_id_fixture": "short_candidate_only" if short_id else "existing_internal_digest",
        "input": {"price": price, "amount": amount, "client_id": supplied},
        "options": chosen,
        "outcome": outcome,
        "request": recorder.frame,
        "checks": checks(recorder.frame, venue, side, price, amount, supplied, explicit),
        "sdk_builder_module": base.create_order.__module__,
        "sdk_builder_file_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "external_requests": 0,
    }
    if text_numbers:
        result["numeric_policy"] = "offline_decimal_strings"
        result["unsigned_query"] = query
    return result


async def experiment(revision: str) -> dict[str, object]:
    observation = Observation.start(revision)
    rows = []
    for venue in VENUE_IDS:
        rows.append(await case(venue, Side.BUY, "integer", explicit=False, short_id=True))
        for side in Side:
            for values in VALUES:
                for short in (False, True):
                    rows.append(await case(venue, side, values, explicit=True, short_id=short))
    if len(rows) != 91:
        raise DomainError("SDK audit fixture count differs")
    result = {
        "schema": "grid-sdk-order-audit-v1",
        "mode": "offline_synthetic",
        "live": "DISABLED",
        "ccxt_version": ccxt.__version__,
        "fixture_calls": len(rows),
        "client_concurrency": 1,
        "external_requests": 0,
        "cases": rows,
        "all_fixture_checks_passed": all(
            isinstance(row["checks"], dict) and all(row["checks"].values()) for row in rows
        ),
        "readiness": "NOT_READY",
        "limitations": (
            "Captured before signing/HTTP encoding; no request was sent and no fee/fill observed.",
            "Invented metadata/account/options; no venue minimum or account-mode certification.",
            "Short client ID is a diagnostic candidate, not an implemented durable ID mapping.",
            "SDK serialization alone proves no client-ID acceptance, uniqueness or recovery.",
            "Original executor remains synthetic-only; XT/Bitfinex rule blockers remain intact.",
            "No arbitrary credentials, markets, parameters or exchange response injection.",
        ),
    }
    return observation.finish("sdk-order-audit", result)


async def text_experiment(revision: str) -> dict[str, object]:
    """Paired BingX controls and candidate; never alter the original 91-case audit."""
    observation = Observation.start(revision)
    controls, prepared = [], []
    for side in Side:
        for values in VALUES:
            for short in (False, True):
                controls.append(await case("bingx", side, values, explicit=True, short_id=short))
                prepared.append(
                    await case(
                        "bingx", side, values, explicit=True, short_id=short, text_numbers=True
                    )
                )
    result = {
        "schema": "grid-bingx-text-preparation-v1",
        "mode": "offline_synthetic",
        "live": "DISABLED",
        "ccxt_version": ccxt.__version__,
        "fixture_calls": len(controls) + len(prepared),
        "client_concurrency": 1,
        "external_requests": 0,
        "unmodified_controls": controls,
        "prepared_cases": prepared,
        "all_fixture_checks_passed": all(
            isinstance(row["checks"], dict) and all(row["checks"].values()) for row in prepared
        ),
        "readiness": "NOT_READY",
        "limitations": (
            "Candidate checks only; unchanged SDK control failures are retained separately.",
            "Only guarded disposable clients override numeric conversion; no SDK/global patch.",
            "Unsigned text only: no timestamp, signature, credentials or external request.",
            "Invented market/account/IDs; actual exchange acceptance and constraints untested.",
            "No sender, durable venue ID mapping or authority to spend reserved funds.",
        ),
    }
    return observation.finish("sdk-order-audit", result)


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.exit(2, "offline SDK audit: invalid arguments; use --help\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = Parser(description="Fixed offline CCXT request audit; signing/transport prohibited")
    parser.add_argument("--code-revision", required=True)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument(
        "--bingx-text", action="store_true", help="fixed offline decimal-text trial"
    )
    args = parser.parse_args(argv)
    try:
        output_directory(args.output.parent)
        if args.output.exists() or args.output.is_symlink():
            raise DomainError("existing audit result")
        run = text_experiment if args.bingx_text else experiment
        report = asyncio.run(run(args.code_revision))
        result = report["result"]
        if (
            not isinstance(result, dict)
            or type(result.get("all_fixture_checks_passed")) is not bool
        ):
            raise DomainError("audit result missing")
        code = 0 if result["all_fixture_checks_passed"] else 1
        publish(args.output, report)
    except KeyboardInterrupt:
        print("offline SDK audit interrupted; inspect retained artifacts", file=sys.stderr)
        return 130
    except Exception:
        print("offline SDK audit refused or failed; no successful audit", file=sys.stderr)
        return 2
    print("Offline SDK observations published; every venue remains NOT_READY.")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
