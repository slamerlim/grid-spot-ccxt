"""Gated, account-scoped CCXT spot REST. Both live permissions are closed.

Preflight uses a transport-denied SDK. The scoped SDK must produce the
identical request before signing. Mock replies use the same response checks.
"""

from __future__ import annotations

import asyncio
import copy
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextvars import ContextVar
from itertools import batched, chain
from typing import Any
from urllib.parse import parse_qs, urlsplit

import aiohttp
import ccxt.pro as ccxt  # type: ignore[import-untyped]
from ccxt.async_support.base.throttler import Throttler  # type: ignore[import-untyped]
from ccxt.base.precise import Precise  # type: ignore[import-untyped]
from yarl import URL

from grid.exchange import (
    gate_history,
    htx_history,
    kucoin_history,
    private,
    xt_orders,
    xt_preflight,
)
from grid.exchange.bingx_history import BingXHistory, validate_bingx_row
from grid.exchange.ccxt_transport import CCXT_VERSION, decode_json, retry_after
from grid.exchange.models import Failure, ReadError, integer, mapping, token
from grid.exchange.order_audit import (
    BINGX_OCO_PATH,
    BITFINEX_HISTORY_PATHS,
    BITFINEX_TERMINAL_BATCH,
    HTX_PENDING_PATH,
    OKX_PENDING_TYPES,
    Intercepted,
    PaperBuilder,
    Recorder,
    TransportReached,
    account_request,
    limit_params,
    options,
    refuse_async,
)
from grid.exchange.pagination import (
    MAX_ORDERS,
    MAX_TRADES,
    PAGE_SIZE,
    Cursor,
    account_rows,
    active_list,
    bitfinex_stamp,
    following,
    native_limit,
    page_count,
)
from grid.live.config import number

# Inspect the pinned SDK fields directly: check_proxy_settings() itself
# invokes callbacks with the request URL, headers and body.
_ROUTES = (
    "proxy",
    "proxies",
    "proxyUrl",
    "proxy_url",
    "proxyUrlCallback",
    "proxy_url_callback",
    "httpProxy",
    "http_proxy",
    "httpProxyCallback",
    "http_proxy_callback",
    "httpsProxy",
    "https_proxy",
    "httpsProxyCallback",
    "https_proxy_callback",
    "socksProxy",
    "socks_proxy",
    "socksProxyCallback",
    "socks_proxy_callback",
    "wsProxy",
    "ws_proxy",
    "wssProxy",
    "wss_proxy",
    "wsSocksProxy",
    "ws_socks_proxy",
    "aiohttpProxy",
    "aiohttp_proxy",
    "socksProxySessions",
    "socks_proxy_sessions",
    "aiohttp_socks_connector",
    "tcp_connector",
    "session",
)
_ENV_FLAGS = ("trust_env", "aiohttp_trust_env", "requests_trust_env")
_ROUTE_OPTIONS = frozenset((*_ROUTES, *_ENV_FLAGS))


_PRIVATE_BASE = {
    "okx": ("www.okx.com", "/api/v5/"),
    "htx": ("api.huobi.pro", "/"),
    "gate": ("api.gateio.ws", "/api/v4/spot/"),
    "xt": ("sapi.xt.com", "/v4/"),
    "bingx": ("open-api.bingx.com", "/openApi/spot/v1/"),
    "kucoin": ("api.kucoin.com", "/api/v1/"),
    "bitfinex": ("api.bitfinex.com", "/v2/"),
}
_MAX_RESPONSE = 4 * 1024 * 1024
PENDING_INVENTORY_FIELDS = {
    "okx": "okx_pending_clear",
    "gate": "gate_pending_clear",
    "htx": "htx_pending_clear",
    "kucoin": "kucoin_pending_clear",
    "bingx": "bingx_pending_clear",
}
SCOPED_INVENTORY_VENUES = ("bingx", "kucoin")
_GATE_PENDING_TYPES = ("price_orders", "pov_orders")
# These spot acknowledgements supply a lookup key only. The pinned HTX
# create parser also fills in terms from the request, not the exchange.
_LOOKUP_PLACEMENTS = frozenset({"htx", "kucoin", "xt"})
_PLACEMENT_CONTRACTS = frozenset({"okx", "gate", "bitfinex", "bingx"}) | _LOOKUP_PLACEMENTS
_GATE_STATES = {
    "open": "open",
    "closed": "closed",
    "filled": "closed",
    "cancelled": "canceled",
    "canceled": "canceled",
}


def _bind_account(
    venue: str, account: str, client: Any
) -> dict[str, xt_preflight.XTProduct] | None:
    """Requires separately approved dedicated spot access and verified SDK markets."""
    raise PermissionError("private CCXT transport disabled")


def _authorize_order(venue: str, account: str, command: dict[str, Any]) -> None:
    """A read permission cannot authorize an order or a cancellation."""
    raise PermissionError("private CCXT execution disabled")


def _private_session(venue: str, account: str) -> tuple[Any, dict[str, xt_preflight.XTProduct]]:
    if ccxt.__version__ != CCXT_VERSION or venue not in _PRIVATE_BASE:
        raise PermissionError("unsupported private CCXT session")
    client = getattr(ccxt, venue)(
        {
            "options": {**options(venue, True), "maxRetriesOnFailure": 0},
            "enableRateLimit": True,
            "verbose": False,
            "aiohttp_trust_env": False,
            "timeout_on_exit": 0,
            "enableLastHttpResponse": False,
            "enableLastJsonResponse": False,
        }
    )
    client.number = str
    client.has["fetchCurrencies"] = False
    # Only _exchange may install an exact one-request handler. In particular,
    # SDK fallback methods cannot use the SDK's generic, redirecting HTTP layer.
    client.request = client.fetch = client.fetch2 = refuse_async
    try:
        products = _bind_account(venue, account, client)
    except Exception:
        raise PermissionError("private CCXT transport disabled") from None
    if not client.markets or client.id != venue:
        raise PermissionError("verified private spot markets required")
    return client, dict(products or {})


def _htx_account(client: Any) -> str:
    accounts = client.accounts
    if not isinstance(accounts, list) or len(accounts) != 1 or accounts[0].get("type") != "spot":
        raise PermissionError("verified HTX spot account required")
    aid = token(accounts[0]["id"])
    if not aid.isdigit():
        raise PermissionError("invalid HTX account")
    return aid


def _okx_data(reply: Any) -> list[Any]:
    if (
        not isinstance(reply, dict)
        or reply.get("code") != "0"
        or not isinstance(reply.get("data"), list)
    ):
        raise ValueError("invalid OKX account response")
    data: list[Any] = reply["data"]
    return data


def _success(venue: str, reply: Any, *, path: str = "") -> None:
    """A missing success marker can pass the SDK's error handler."""
    if venue == "okx":
        _okx_data(reply)
    elif venue == "htx":
        row = mapping(reply)
        if path == HTX_PENDING_PATH:
            if (
                type(row.get("code")) is not int
                or row["code"] != 200
                or not isinstance(row.get("data"), list)
            ):
                raise ValueError("invalid HTX conditional inventory")
        elif row.get("status") != "ok":
            raise ValueError("invalid HTX response")
    elif venue == "kucoin":
        if mapping(reply).get("code") != "200000":
            raise ValueError("invalid KuCoin response")
    elif venue == "bingx":
        if str(mapping(reply).get("code")) != "0":
            raise ValueError("invalid BingX response")
    elif venue == "xt":
        row = mapping(reply)
        if (
            row.keys() - {"rc", "mc", "ma", "result", "error"}
            or str(row.get("rc")) != "0"
            or str(row.get("mc")).upper() != "SUCCESS"
            or not isinstance(row.get("ma", []), list)
            or "result" not in row
            or row.get("error") is not None
        ):
            raise ValueError("invalid XT response")


def _okx_balances(client: Any, reply: Any, balances: dict[str, Any]) -> None:
    # The pinned parser reads data[0], keys by normalized currency and may
    # infer used from availEq. Raw evidence can veto, never supply, a balance.
    data = _okx_data(reply)
    if len(data) != 1 or not isinstance(data[0], dict):
        raise ValueError("expected one OKX account")
    for field in ("borrowFroz", "liab", "notionalUsd", "ordFroz"):
        if data[0].get(field) not in (None, "") and number(data[0][field]) != 0:
            raise ValueError("unexpected OKX margin exposure")
    details = data[0].get("details")
    if not isinstance(details, list) or len(details) != len(balances):
        raise ValueError("incomplete or duplicate OKX balances")
    seen = set()
    for item in details:
        row = mapping(item)
        code = token(client.safe_currency_code(token(row.get("ccy"))))
        if code in seen or code not in balances:
            raise ValueError("unexpected OKX currency")
        seen.add(code)
        for field in ("liab", "crossLiab", "isoLiab", "interest", "spotBorrow", "spotInUseAmt"):
            if row.get(field) not in (None, "") and number(row[field]) != 0:
                raise ValueError("unexpected OKX liability")
        for key, field in (
            ("eq", "total"),
            ("cashBal", "total"),
            ("availBal", "free"),
            ("availEq", "free"),
            ("frozenBal", "used"),
        ):
            if row.get(key) not in (None, "") and number(row[key]) != number(balances[code][field]):
                raise ValueError("contradictory OKX cash balance")


def _balance_scope(client: Any, raw: Any, balances: dict[str, Any]) -> None:
    """Reject silent SDK filtering or overwriting of dedicated-account rows."""
    venue = client.id
    if venue == "okx":
        _okx_balances(client, raw, balances)
        return
    if venue == "htx":
        data = raw["data"]
        if (
            data.get("type") != "spot"
            or str(data.get("id")) != str(client.accounts[0]["id"])
            or data.get("state", "working") != "working"
        ):
            raise ValueError("unverified HTX account")
        raw = data.get("list")
    elif venue == "kucoin":
        raw = raw["data"]
    elif venue == "bingx":
        raw = raw["data"]["balances"]
    # XT retains only the asset array in info. Bitfinex and Gate return arrays.
    expected = len(balances) * (2 if venue == "htx" else 1)
    if not isinstance(raw, list) or len(raw) != expected:
        raise ValueError("missing, duplicate or filtered spot balances")
    if venue == "htx":
        keys = {
            (client.safe_currency_code(token(row.get("currency"))), row.get("type")) for row in raw
        }
        if keys != {(c, k) for c in balances for k in ("trade", "frozen")}:
            raise ValueError("unexpected HTX balance components")
    if venue == "bitfinex" and any(
        not isinstance(row, list) or len(row) < 5 or row[0] != "exchange" for row in raw
    ):
        raise ValueError("unexpected Bitfinex wallet")
    if venue == "kucoin" and any(row.get("type") != "trade" for row in raw):
        raise ValueError("unexpected KuCoin account")
    if venue == "xt" and any("currency" not in row or "frozenAmount" not in row for row in raw):
        raise ValueError("unexpected XT wallet")


def _okx_order(reply: Any, command: dict[str, Any] | None) -> None:
    data = _okx_data(reply)
    if len(data) != 1 or not isinstance(data[0], dict):
        raise ValueError("expected one OKX order")
    row = data[0]
    _okx_spot(row)
    if row.get("sCode", "0" if command is None else None) != "0":
        raise ValueError("unsuccessful OKX order response")
    token(row.get("ordId"))
    if command is not None:
        if (
            row.get("instId") not in (None, command.get("raw_id"))
            or row.get("side") not in (None, command["side"])
            or row.get("clOrdId") not in (None, "", command["client_id"])
            or command["kind"] == "Cancel"
            and row["ordId"] != command["external_id"]
        ):
            raise ValueError("conflicting OKX acknowledgement")
        for key, term in (("sz", "amount"), ("px", "price")):
            if row.get(key) is not None and number(row[key]) != number(command[term]):
                raise ValueError("conflicting OKX acknowledgement terms")


def _okx_spot(row: dict[str, Any]) -> None:
    if (
        row.get("instType", "SPOT") != "SPOT"
        or row.get("tdMode", "cash") != "cash"
        or row.get("ordType", "limit") != "limit"
        or row.get("reduceOnly", False) not in (False, "false")
    ):
        raise ValueError("invalid OKX spot order response")
    _okx_no_algo(row)


def _okx_no_algo(row: dict[str, Any]) -> None:
    # CCXT 4.5.91 prefers algoId to ordId. Even an ordinary-looking LIMIT
    # can carry a child TP/SL that would compete with our aggregate SELL.
    if (
        row.get("isTpLimit", False) not in (False, "false")
        or row.get("attachAlgoOrds", []) != []
        or row.get("linkedAlgoOrd", {}) not in ({}, {"algoId": ""})
        or any(
            row.get(key) not in (None, "")
            for key in (
                "algoId",
                "algoClOrdId",
                "attachAlgoClOrdId",
                "tpTriggerPx",
                "tpOrdPx",
                "slTriggerPx",
                "slOrdPx",
                "triggerPx",
                "moveTriggerPx",
            )
        )
    ):
        raise ValueError("unexpected OKX algo order or attached exit")


def _bingx_progress(raw: Mapping[str, Any]) -> None:
    # CCXT maps these all to "open". Its BingX spot list example explicitly
    # includes PENDING with part of the quantity executed.
    status = raw.get("status")
    filled, amount = number(raw.get("executedQty")), number(raw.get("origQty"))
    if (
        not 0 <= filled <= amount
        or (status == "FILLED") != (filled == amount)
        or status == "NEW"
        and filled != 0
        or status == "PARTIALLY_FILLED"
        and filled == 0
    ):
        raise ValueError("contradictory BingX execution progress")


def _bingx_terms(raw: Mapping[str, Any], command: dict[str, Any]) -> None:
    """Check the spot response before CCXT can choose among conflicting aliases."""
    oid = raw.get("orderId")
    cancel = command["kind"] == "Cancel"
    status = raw.get("status")
    amount = number(command["amount"])
    if (
        type(oid) not in (str, int)
        or not re.fullmatch(r"[1-9][0-9]{0,127}", str(oid))
        or raw.get("symbol") != command["raw_id"]
        or raw.get("side") != command["side"].upper()
        or raw.get("type") != "LIMIT"
        or raw.get("timeInForce", "GTC") != "GTC"
        or any(raw.get(k) not in (None, "") for k in ("marginMode", "positionSide", "order"))
        or raw.get("reduceOnly", False) is not False
        or any(k in raw for k in ("i", "mainOrderId", "s", "S", "p", "q", "o", "X", "z", "c"))
        or any(
            raw.get(k) not in (None, "", command["client_id"])
            for k in ("clientOrderID", "clientOrderId", "origClientOrderId", "newClientOrderId")
        )
        or number(raw.get("price")) != number(command["price"])
        or number(raw.get("origQty")) != amount
        or any(number(raw[k]) != amount for k in ("quantity", "totalAmount") if k in raw)
        or status
        not in (
            ("CANCELED", "CANCELLED")
            if cancel
            else ("NEW", "PENDING", "PARTIALLY_FILLED", "FILLED")
        )
    ):
        raise ValueError("unexpected BingX spot order")


def _gate_order(raw: Mapping[str, Any], raw_id: str, *, cancel: bool = False) -> None:
    """Check Gate's native remainder and both status fields before trusting CCXT."""
    # CCXT takes abs(left), infers filled from amount - left and prefers
    # finish_as over status. A contradictory field must veto the observation.
    amount, left = number(raw.get("amount")), number(raw.get("left"))
    # CCXT shares this parser with trigger orders and can source client
    # identity from their nested fields instead of ordinary spot text.
    iceberg = raw.get("iceberg")
    state = raw.get("status", raw.get("finish_as"))
    finish = raw.get("finish_as", state)
    status = _GATE_STATES.get(state) if isinstance(state, str) else None
    if (
        raw.get("account", "spot") != "spot"
        or raw.get("currency_pair", raw.get("market")) != raw_id
        or raw.get("market", raw_id) != raw_id
        or raw.get("type") != "limit"
        or iceberg is not None
        and (not isinstance(iceberg, str) or "/" in iceberg or number(iceberg) != 0)
        or raw.get("stop_profit") not in (None, {})
        or raw.get("stop_loss") not in (None, {})
        or any(raw.get(key) not in (None, {}) for key in ("trigger", "put", "initial"))
        or raw.get("side") not in ("buy", "sell")
        or raw.get("contract") not in (None, "")
        or status is None
        or not isinstance(finish, str)
        or _GATE_STATES.get(finish) != status
        or cancel
        and status == "open"
        or amount <= 0
        or not 0 <= left <= amount
        or (status == "closed") != (left == 0)
        or "filled_amount" in raw
        and number(raw["filled_amount"]) != amount - left
        or "filled_total" in raw
        and (number(raw["filled_total"]) == 0) != (left == amount)
    ):
        raise ValueError("unexpected Gate spot order")


def _check_read_fees(client: Any, row: dict[str, Any], *, trade: bool) -> None:
    """Veto unsupported charges before trusting the pinned parser's combined amounts."""
    if client.id not in ("gate", "okx"):
        return
    raw = mapping(row["info"])
    if client.id == "okx":
        # The REST parser omits rebate. A last-fill fee on an order is not
        # cumulative. On a single execution it must agree with the REST fee.
        rebate = raw.get("rebate", "0")
        if (trade or rebate != "") and number(rebate):
            raise ValueError("unsupported OKX rebate")
        if trade and (
            "fillFee" in raw
            and number(raw["fillFee"]) != number(raw.get("fee"))
            or "fillFeeCcy" in raw
            and raw["fillFeeCcy"] != raw.get("feeCcy")
        ):
            raise ValueError("conflicting OKX execution fee")
        return
    # CCXT 4.5.91 ignores order point_fee, merges like currencies on fills
    # and emits an extra GT charge on orders even for gt_fee="0".
    if any(number(raw[k]) for k in ("point_fee", "gt_fee", "rebated_fee") if k in raw):
        raise ValueError("unsupported Gate charge or rebate")
    if trade or ("gt_fee" not in raw and "rebated_fee" not in raw):
        return
    fees = row.get("fees") or ([row["fee"]] if row.get("fee") is not None else [])
    currency = (
        token(client.safe_currency_code(token(raw.get("fee_currency")))) if "fee" in raw else None
    )
    ordinary = [f for f in fees if currency and f.get("currency") == currency]
    if (
        len(ordinary) != int("fee" in raw)
        or ordinary
        and number(ordinary[0]["cost"]) != number(raw["fee"])
        or any(number(f["cost"]) for f in fees if f not in ordinary)
        or row.get("fee") is not None
        and fees != [row["fee"]]
    ):
        raise ValueError("inconsistent Gate order fee")
    row.update(fee=ordinary[0] if ordinary else None, fees=ordinary)


def _check_trade_value(venue: str, row: dict[str, Any], raw_id: str) -> None:
    amount, cost = number(row["amount"]), number(row.get("cost"))
    if cost != amount * number(row["price"]):
        raise ValueError("contradictory trade cost")
    if venue == "okx":
        # CCXT retains the actual trading quote and transaction class only
        # in info. A spot pair name alone does not prove ordinary settlement.
        raw = mapping(row["info"])
        subtype, tid = raw.get("subType"), row["id"]
        if (
            raw.get("instType", "SPOT") != "SPOT"
            or raw.get("instId", raw_id) != raw_id
            or raw.get("tradeQuoteCcy") not in (None, "", row["symbol"].split("/")[1])
            or subtype not in (None, "")
            and (row["side"], subtype) not in (("buy", "1"), ("sell", "2"))
            # OKX reserves negative fill IDs for liquidation and ADL.
            or tid.startswith("-")
        ):
            raise ValueError("contradictory OKX execution evidence")
    elif venue == "gate":
        # The pinned parser takes abs(amount), can infer the side, and derives
        # cost from amount and price. Preserve the native settlement checks.
        raw = mapping(row["info"])
        side = raw.get("side")
        if (
            raw.get("currency_pair") != raw_id
            or side not in ("buy", "sell")
            or side != row["side"]
            or number(raw.get("amount")) != amount
            or ("deal" in raw and number(raw["deal"]) != cost)
            or ("trade_quote" in raw and raw["trade_quote"] != row["symbol"].split("/")[1])
        ):
            raise ValueError("contradictory Gate execution evidence")


def _bitfinex_no_expiry(order: list[Any]) -> None:
    # CCXT derives GTC from EXCHANGE LIMIT even when MTS_TIF is set.
    expiry = order[10]
    if expiry is not None and (type(expiry) is not int or expiry != 0):
        raise ValueError("unexpected Bitfinex order expiry")


def _bitfinex_fill_progress(order: list[Any]) -> None:
    # CCXT drops the partial-fill suffix of a cancellation. A full native
    # remainder cannot agree with that suffix, even if history has no fills.
    raw = order[13]
    if not isinstance(raw, str):
        raise ValueError("missing Bitfinex order status")
    state = raw.partition(" @ ")[0]
    left, original = order[6], order[7]
    if (
        state == "ACTIVE"
        and left != original
        and number(left) != number(original)
        or state.endswith("PARTIALLY FILLED")
        and not 0 < abs(number(left)) < abs(number(original))
    ):
        raise ValueError("contradictory Bitfinex order fill progress")


def _mutation_reply(venue: str, reply: Any, command: dict[str, Any]) -> None:
    """Validate information the SDK can discard or replace with request fields."""
    if venue == "okx":
        _okx_order(reply, command)
    elif venue in _LOOKUP_PLACEMENTS and command["kind"] == "PlaceLimit":
        # Only the pinned, single-ID reply shapes can start a confirmation
        # read. Never ignore a second ID, account mode or conflicting echo.
        envelope = {
            "htx": {"status", "data"},
            "kucoin": {"code", "data"},
            "xt": {"rc", "mc", "ma", "error", "result"},
        }
        if reply.keys() - envelope[venue]:
            raise ValueError("unexpected placement envelope")
        if venue == "htx":
            oid = reply["data"]
        else:
            result = mapping(reply["result" if venue == "xt" else "data"])
            # XT can echo the submitting IP. Only the order ID is used
            # to perform the independent confirmation lookup.
            allowed = {"orderId", "ip"} if venue == "xt" else {"orderId", "clientOid"}
            if "clientOid" in result and result["clientOid"] != command["client_id"]:
                raise ValueError("conflicting placement identity")
            if "orderId" not in result or result.keys() - allowed:
                raise ValueError("unexpected placement acknowledgement")
            oid = result["orderId"]
        pattern = r"[a-zA-Z0-9_-]{1,128}" if venue == "kucoin" else r"[1-9][0-9]{0,127}"
        if type(oid) not in (str, int) or not re.fullmatch(pattern, str(oid)):
            raise ValueError("invalid placement ID")
    elif venue == "bingx":
        raw = mapping(reply["data"])
        _bingx_progress(raw)
        _bingx_terms(raw, command)
    elif venue == "bitfinex":
        place = command["kind"] == "PlaceLimit"
        if (
            not isinstance(reply, list)
            or len(reply) < 7
            or reply[1] != ("on-req" if place else "oc-req")
            or reply[6] != "SUCCESS"
            or not isinstance(reply[4], list)
            or (place and len(reply[4]) != 1)
        ):
            raise ValueError("invalid Bitfinex notification")
        order = reply[4][0] if place else reply[4]
        sign = 1 if command["side"] == "buy" else -1
        if (
            not isinstance(order, list)
            or len(order) < 18
            or type(order[0]) is not int
            or not 0 < order[0] < 1 << 63
            or type(order[2]) is not int
            or str(order[2]) != command["client_id"]
            or order[3] != command["raw_id"]
            or not 0 <= sign * number(order[6]) <= number(command["amount"])
            or sign * number(order[7]) != number(command["amount"])
            or order[8] != "EXCHANGE LIMIT"
            or type(order[12]) is not int
            or order[12] != 0
            or not isinstance(order[13], str)
            or order[13].split(" ")[0]
            not in (("ACTIVE", "PARTIALLY", "EXECUTED") if place else ("CANCELED",))
            or (order[13].startswith("EXECUTED") != (number(order[6]) == 0))
            or number(order[16]) != number(command["price"])
        ):
            raise ValueError("unexpected Bitfinex spot terms")
        _bitfinex_no_expiry(order)
        _bitfinex_fill_progress(order)
    elif venue == "gate":
        _gate_order(mapping(reply), command["raw_id"], cancel=command["kind"] == "Cancel")
    elif venue == "xt":
        result = mapping(reply["result"])
        if set(result) != {"cancelId"}:
            raise ValueError("invalid XT cancellation receipt")
        xt_orders.identifier(result["cancelId"])
    elif command["kind"] == "Cancel":
        oid = command["external_id"]
        if venue == "htx" and str(reply.get("data")) != oid:
            # cancel_order otherwise hardcodes the requested id and "canceled".
            raise ValueError("unverified HTX cancellation")
        if venue == "kucoin":
            data = mapping(reply["data"])
            if data != {"orderId": oid}:
                raise ValueError("unexpected KuCoin cancellation")


def _confirm_placement(
    command: dict[str, Any], row: dict[str, Any], htx_account: str | None
) -> None:
    """Require exchange observations for terms absent from an ID-only ACK."""
    venue = command["venue"]
    if venue == "xt":
        xt_orders.confirm(command, row)
        return
    raw = mapping(row["info"])
    if venue == "htx":
        if (
            str(raw.get("account-id")) != htx_account
            or raw.get("source", "spot-api") != "spot-api"
            or raw.get("contract_code") is not None
        ):
            raise ValueError("unexpected HTX order scope")
        client_key = "client-order-id"
    else:
        if raw.get("tradeType") != "TRADE" or raw.get("cancelExist") is not False:
            raise ValueError("unexpected KuCoin order scope")
        client_key = "clientOid"
    # The SDK can use request defaults, aliases or a modification ID.
    # Check the original spot identity as well as the unified order.
    oid = row["id"]
    clients = ("client-order-id", "client_order_id", "clientOid", "clientOrderId", "clientModifyId")
    if (
        raw.get("symbol") != command["raw_id"]
        or any(raw.get(k) not in (None, "") for k in ("positionSide", "marginMode", "margin_mode"))
        or raw.get(client_key) != command["client_id"]
        or any(raw.get(k) not in (None, command["client_id"]) for k in clients)
        or str(raw.get("id")) != oid
        or any(str(raw[k]) != oid for k in ("orderId", "id", "order-id", "order_id") if k in raw)
        or row.get("type") != "limit"
        or row.get("side") != command["side"]
        or row.get("status") not in ("open", "closed")
        or any(row.get(k) is None for k in ("price", "amount", "filled", "remaining"))
        or (row["status"] == "closed") != (number(row["filled"]) == number(row["amount"]))
    ):
        raise ValueError("incomplete or conflicting placement confirmation")


def _balance_rows(reply: Any) -> dict[str, Any]:
    """Keep every currency and validate the SDK's redundant aggregate views."""
    envelope = mapping(reply)
    fields = ("free", "used", "total")
    codes = envelope.keys() - {"info", "timestamp", "datetime", "debt", *fields}
    if "USDT" not in codes or len(codes) > MAX_ORDERS:
        raise ValueError("missing quote or excessive spot balances")
    result = {}
    for code in codes:
        row = mapping(envelope[token(code)])
        free, used, total = (number(row.get(k)) for k in fields)
        if min(free, used) < 0 or free + used != total or number(row.get("debt", "0")):
            raise ValueError("inconsistent spot balance")
        result[code] = {k: row[k] for k in fields}
    for field in fields:
        if field in envelope:
            totals = mapping(envelope[field])
            if totals.keys() != codes or any(
                number(value) != number(result[code][field]) for code, value in totals.items()
            ):
                raise ValueError("contradictory aggregate balance")
    if "debt" in envelope:
        debt = mapping(envelope["debt"])
        if not debt.keys() <= codes or any(number(value) for value in debt.values()):
            raise ValueError("unexpected spot debt")
    return result


def _omit_derived_average(row: dict[str, Any]) -> None:
    """Caller proved native cost and filled, and that no average was supplied."""
    average = row.get("average")
    if average is None:
        return
    cost, filled = row["cost"], row["filled"]
    if number(average) * number(filled) == number(cost):
        return
    # CCXT 4.5.91 safe_order truncates a repeating quotient at 18 places.
    # Never use an approximate display price as independent fill evidence.
    if number(filled) <= 0 or average != Precise.string_div(cost, filled):
        raise ValueError("unexpected SDK average")
    row["average"] = None


def _spot_cumulative(venue: str, row: dict[str, Any]) -> None:
    """Prove native progress before discarding a truncated SDK quotient."""
    raw = mapping(row["info"])
    if venue == "gate":
        amount = number(raw["amount"])
        filled = amount - number(raw["left"])
        # Gate spot's deprecated fill_price is the cumulative quote total.
        # CCXT 4.5.91 ignores it on spot and substitutes the limit times filled.
        quote = raw.get("filled_total", raw.get("fill_price"))
        if "fill_price" in raw and number(raw["fill_price"]) != number(quote):
            raise ValueError("conflicting Gate quote totals")
        if "filled_total" not in raw and "fill_price" in raw:
            row["cost"] = quote
        average = raw.get("avg_deal_price")
    else:
        amount = number(raw["origQty"])
        filled = number(raw["executedQty"])
        quote = raw.get("cummulativeQuoteQty", raw.get("Z"))
        average = raw.get("avgPrice", raw.get("ap"))
        if (
            any(number(raw[k]) != amount for k in ("q", "quantity", "totalAmount") if k in raw)
            or "z" in raw
            and number(raw["z"]) != filled
            or "Z" in raw
            and number(raw["Z"]) != number(quote)
            or "ap" in raw
            and number(raw["ap"]) != number(average)
        ):
            raise ValueError("conflicting BingX quantities or prices")
    if amount != number(row["amount"]) or filled != number(row["filled"]):
        raise ValueError("inconsistent cumulative quantity")
    if average is not None:
        price = number(average)
        if price < 0 or (price == 0) != (filled == 0) or price != number(row.get("average") or "0"):
            raise ValueError("inconsistent native average")
    if quote is None:
        # Sparse acknowledgements can omit the quote amount. Never promote
        # the SDK's price-based estimate to an observed cumulative cost.
        row["cost"] = None
        return
    cost = number(quote)
    if cost < 0 or (cost == 0) != (filled == 0) or cost != number(row["cost"]):
        raise ValueError("inconsistent cumulative cost")
    if average is None:
        _omit_derived_average(row)


def _order_terms(row: dict[str, Any], command: dict[str, Any] | None = None) -> None:
    if command is not None and command["venue"] in ("gate", "bingx"):
        _spot_cumulative(command["venue"], row)
    raw = row.get("info")
    if isinstance(raw, dict) and (
        any(
            raw.get(k) not in (None, "GTC", "gtc")
            for k in ("timeInForce", "time_in_force", "time-in-force", "tif")
        )
        or any(raw.get(k) not in (None, False, "false", "0") for k in ("postOnly", "post_only"))
    ):
        raise ValueError("unexpected spot execution policy")
    if (
        row.get("type") not in (None, "limit")
        or row.get("side") not in (None, "buy", "sell")
        or row.get("timeInForce") not in (None, "GTC", "gtc")
        or row.get("postOnly") not in (None, False)
        or row.get("reduceOnly") not in (None, False)
        or row.get("status") not in (None, "open", "closed", "canceled", "rejected", "expired")
    ):
        raise ValueError("unexpected spot order terms")
    if command is not None:
        if row.get("status") in ("rejected", "expired") or (
            command["kind"] == "PlaceLimit" and row.get("status") == "canceled"
        ):
            raise ValueError("unsuccessful spot order")
        if row.get("side") not in (None, command["side"]):
            raise ValueError("contradictory side")
        for key in ("amount", "price"):
            if row.get(key) is not None and number(row[key]) != number(command[key]):
                raise ValueError("contradictory order terms")
    amount = row.get("amount")
    if amount is None and command is not None:
        amount = command["amount"]
    for key in ("amount", "price"):
        if row.get(key) is not None and number(row[key]) <= 0:
            raise ValueError("invalid order terms")
    for key in ("cost", "average", "remaining"):
        if row.get(key) is not None and number(row[key]) < 0:
            raise ValueError("negative order amount")
    if row.get("filled") is not None:
        filled = number(row["filled"])
        if (
            filled < 0
            or amount is not None
            and filled > number(amount)
            or amount is not None
            and row.get("remaining") is not None
            and filled + number(row["remaining"]) != number(amount)
            or row.get("cost") is not None
            and row.get("average") is not None
            and number(row["average"]) * filled != number(row["cost"])
        ):
            raise ValueError("contradictory order quantities or cost")


type SendCheck = Callable[[], Awaitable[bool]]
type MockSent = Callable[[], Awaitable[None]]


class SendRevoked(RuntimeError):
    """The owner explicitly declined this mutation before transport."""


class _BeforeSendRefusal(BaseException):
    """Stop SDK fallbacks. A transport error can never prove non-delivery."""


async def _check_send(check: SendCheck) -> None:
    allowed = await check()
    if allowed is False:
        raise _BeforeSendRefusal
    if allowed is not True:
        raise ValueError("invalid send check")


class _BitfinexThrottler(Throttler):  # type: ignore[misc]
    """Carry idle elapsed time into the pinned, shared SDK queue without a burst."""

    _idle_at: float | None = None

    def __call__(self, cost: float | None = None) -> asyncio.Future[None]:
        idle_at, self._idle_at = self._idle_at, None
        if idle_at is not None and not self.running and not self.queue:
            tokens = self.config["tokens"]
            if tokens < 0:
                idle_ms = (time.monotonic() - idle_at) * 1000
                self.config["tokens"] = min(0, tokens + idle_ms * self.config["refillRate"])
        queued: asyncio.Future[None] = super().__call__(cost)
        return queued

    def response_completed(self) -> None:
        # The request can complete before the SDK loop clears its running flag.
        if not self.queue:
            self._idle_at = time.monotonic()


class CCXTSpotTransport:
    """One scoped spot session. No credentials, arbitrary params or retry path."""

    def __init__(
        self, venue: str, account: str, *, mock_responses: list[Any] | None = None
    ) -> None:
        if mock_responses is not None and type(mock_responses) is not list:
            raise ValueError("expected a finite mock response queue")
        self.account = token(account)
        self.venue = venue
        session, self._xt_products = (
            _private_session(venue, self.account) if mock_responses is None else (None, {})
        )
        self._xt_reviews: dict[str, xt_preflight.Review] = {}
        self._sdk = PaperBuilder(venue)
        self._client: Any = self._sdk._client if mock_responses is not None else session
        if session is not None and venue == "bitfinex":
            throttle = session.throttler
            if (
                type(throttle) is Throttler
                and throttle.config["algorithm"] == "leakyBucket"
                and throttle.config["tokens"] == 0
                and not throttle.running
                and not throttle.queue
            ):
                session.throttler = _BitfinexThrottler(throttle.config, throttle.loop)
        self._replies = None if mock_responses is None else deque(copy.deepcopy(mock_responses))
        self._mock_orders: dict[str, list[Any]] | None = None
        self._scope = (venue, self.account, self._client, self._replies)
        self._htx = _htx_account(self._client) if venue == "htx" else None
        self._http: aiohttp.ClientSession | None = None
        self._blocked_until = 0.0
        self._next_stream_token = 0.0
        self._lock = asyncio.Lock()
        # Only the task reconciling this account has a WS revision guard.
        # Unrelated lookups and order operations share the transport lock.
        self._read_guard: ContextVar[Callable[[], tuple[asyncio.Event, float]] | None] = ContextVar(
            "account_read_guard", default=None
        )
        self._read_slot: tuple[Any, asyncio.Task[None]] | None = None
        self._closed = False
        self._require_direct()

    def _enable_mock_orders(self) -> None:
        """Dedicate an empty invented session to command-scoped replies."""
        self._require_direct()
        if (
            self._replies is None
            or self._replies
            or self._mock_orders is not None
            or self._lock.locked()
        ):
            raise ValueError("idle empty mock session required")
        self._mock_orders = {}

    def stage_mock_order(self, command_id: str, replies: list[Any]) -> None:
        """Stage one mutation response and at most one confirmation response."""
        self._require_direct()
        packets = self._mock_orders
        if (
            packets is None
            or self._replies is None
            or self._replies
            or self._lock.locked()
            or type(command_id) is not str
            or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", command_id)
            or command_id in packets
            or len(packets) >= MAX_ORDERS
            or type(replies) is not list
            or not 1 <= len(replies) <= 2
        ):
            raise ValueError("invalid or duplicate mock order packet")
        packets[command_id] = copy.deepcopy(replies)

    def _require_direct(self) -> None:
        client = self._client
        # Refuse replacement of either the client or the delivery source.
        if (
            self._closed
            or (self.venue, self.account) != self._scope[:2]
            or client is not self._scope[2]
            or self._replies is not self._scope[3]
            or client is None
            or client.id != self.venue
            or self._htx is not None
            and _htx_account(client) != self._htx
            or client.own_session is not True
            or client.number is not str
            or client.verbose
            or client.verify is not True
            or client.options.get("maxRetriesOnFailure", 0) != 0
            or client.options.get("sandboxMode")
            or not client.enableRateLimit
        ):
            raise PermissionError("private proxy or external session refused")
        for field in _ENV_FLAGS:
            if getattr(client, field, None) is not False:
                raise PermissionError("private proxy or external session refused")
        for field in _ROUTES:
            if getattr(client, field, None) is not None:
                raise PermissionError("private proxy or external session refused")
        if not _ROUTE_OPTIONS.isdisjoint(client.options):
            raise PermissionError("private proxy or external session refused")

    def _market(self, symbol: str, raw_id: str) -> None:
        if self._replies is not None:
            return
        row = self._client.markets.get(symbol, {})
        if (
            not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", raw_id)
            or raw_id in (".", "..")
            or row.get("id") != raw_id
            or row.get("symbol") != symbol
            or row.get("quote") != "USDT"
            or row.get("spot") is not True
            or row.get("type") != "spot"
            or row.get("contract") is not False
        ):
            raise PermissionError("unverified private spot instrument")

    async def review_xt_market(self, symbol: str) -> dict[str, Any]:
        """Check a bound XT product before reservation. Never place an order."""
        async with self._lock:
            self._require_direct()
            self._xt_reviews.pop(symbol, None)
            product = self._xt_products.get(symbol)
            if self.venue != "xt" or self._replies is not None or product is None:
                raise PermissionError("dedicated XT product approval required")
            market = self._client.markets[symbol]
            raw_id = market["id"]
            self._market(symbol, raw_id)
            review, receipt = await xt_preflight.review(
                product,
                self.account,
                market,
                self._client.precisionMode,
                lambda: self._page("closed", symbol, raw_id, None),
            )
            self._require_direct()
            if (
                self._client.markets.get(symbol) is not market
                or self._xt_products.get(symbol) is not product
            ):
                raise PermissionError("XT catalogue changed during review")
            self._xt_reviews[symbol] = review
            return receipt

    def _check_xt_limit(self, command: dict[str, Any]) -> None:
        symbol = command["symbol"]
        review = self._xt_reviews.get(symbol)
        if review is None or self._xt_products.get(symbol) is not review.product:
            raise PermissionError("private XT market review required")
        self._market(symbol, command["raw_id"])
        review.check(self.account, self._client.markets[symbol], command)

    def _preflight(self) -> dict[str, Any]:
        frame = self._sdk.recorder.frame
        if not frame:
            raise PermissionError("missing private preflight")
        if self._htx and "account-id" in frame["params"]:
            # Replace only PaperBuilder's sentinel with the dedicated spot
            # account verified at binding time, never a caller-supplied ID.
            if frame["params"]["account-id"] != "101":
                raise PermissionError("unverified HTX account")
            frame = copy.deepcopy(frame)
            frame["params"]["account-id"] = self._htx
        return frame

    async def _release_read_slot(self) -> None:
        if self._read_slot is not None:
            _, task = self._read_slot
            self._read_slot = None
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _pace_read(self, cost: Any) -> None:
        guard = self._read_guard.get()
        if guard is None:
            await self._client.throttle(cost)
            return
        # CCXT charges cancelled queue entries. Keep at most one pending
        # charge, never a request, under the session lock.
        try:
            while True:
                changed, remaining = guard()
                if self._read_slot is None:
                    paced: asyncio.Task[None] = asyncio.create_task(self._client.throttle(cost))
                    self._read_slot = cost, paced
                    usable = True
                else:
                    prior, paced = self._read_slot
                    # Never bank an old grant or substitute a different weight.
                    usable = prior == cost and not paced.done()
                if not paced.done():
                    obsolete = asyncio.create_task(changed.wait())
                    try:
                        await asyncio.wait(
                            (paced, obsolete),
                            timeout=remaining,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                    finally:
                        obsolete.cancel()
                        await asyncio.gather(obsolete, return_exceptions=True)
                    guard()  # The native callback and grant can arrive together.
                    if not paced.done() or changed.is_set():
                        raise ValueError("account read interrupted")
                self._read_slot = None
                paced.result()
                if usable:
                    return
        except AccountRevisionChanged:
            raise  # Only the limiter may still be waiting. No signing or HTTP.
        except BaseException:
            await self._release_read_slot()
            raise

    async def _direct(
        self,
        frame: dict[str, Any],
        config: dict[str, Any],
        command: dict[str, Any] | None,
        send_check: SendCheck | None,
    ) -> Any:
        """One pinned SDK signature and one bounded direct TLS attempt."""
        self._require_direct()
        if self._replies is not None or not self._lock.locked():
            raise PermissionError("private preflight required")
        if time.monotonic() < self._blocked_until:
            raise ReadError(Failure.RATE_LIMIT)
        client = self._client
        path, api, method, params = (frame[k] for k in ("path", "api", "method", "params"))
        # Bitfinex uses POST for reads too. Its private read routes are
        # distinguished by the auth/r/ prefix in the pinned SDK.
        read = method == "GET" or self.venue == "bitfinex" and path.startswith("auth/r/")
        if read != (command is None):
            raise PermissionError("unexpected private request scope")
        cost = client.calculate_rate_limiter_cost(api, method, path, params, config)
        if read:
            await self._pace_read(cost)
        else:
            await client.throttle(cost)
            if send_check is not None:
                await _check_send(send_check)
        guard = self._read_guard.get() if read else None
        if guard is not None:
            guard()
        self._require_direct()
        if time.monotonic() < self._blocked_until:
            raise ReadError(Failure.RATE_LIMIT)
        if frame != self._preflight():
            raise PermissionError("private preflight changed")
        if command is not None:
            if self.venue == "xt" and command["kind"] == "PlaceLimit":
                self._check_xt_limit(command)
            _authorize_order(self.venue, self.account, copy.deepcopy(command))
        # Do not use SDK fetch2. It can retry and retain signed request data.
        request = client.sign(path, api, method, copy.deepcopy(params))
        host, prefix = _PRIVATE_BASE[self.venue]
        if self.venue == "kucoin" and path == "oco/orders":
            prefix = "/api/v3/"
        parsed = urlsplit(request["url"])
        headers = request["headers"]
        if (
            parsed.scheme != "https"
            or parsed.netloc != host
            or parsed.fragment
            or parsed.path != prefix + client.implode_params(path, params)
            or request["method"] != method
            or not isinstance(headers, dict)
            or any(k.lower() in {"host", "cookie", "proxy-authorization"} for k in headers)
        ):
            raise PermissionError("unexpected signed spot route")
        if self.venue == "bitfinex" and path in BITFINEX_HISTORY_PATHS and "id" in params:
            # Any symbol belongs in the path, leaving only the ID filter
            # and optional response size in the signed request body.
            query = client.omit(params, client.extract_params(path))
            if parsed.query or request.get("body") != client.json(query):
                raise PermissionError("Bitfinex signed terminal lookup changed")
        if self.venue == "htx" and path == HTX_PENDING_PATH:
            query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True)
            auth = {"AccessKeyId", "Signature", "SignatureMethod", "SignatureVersion", "Timestamp"}
            if (
                request.get("body") is not None
                or query.keys() - auth != params.keys()
                or any(len(values) != 1 for values in query.values())
                or any(query.get(key) != [str(value)] for key, value in params.items())
            ):
                raise PermissionError("HTX signed conditional inventory query changed")
        if (
            self.venue == "okx"
            and path == "trade/orders-algo-pending"
            and (request.get("body") is not None or parsed.query != client.urlencode(params))
        ):
            raise PermissionError("OKX signed pending order query changed")
        if (
            self.venue == "gate"
            and (path in _GATE_PENDING_TYPES or path == "my_trades" and "order_id" in params)
            and (request.get("body") is not None or parsed.query != client.urlencode(params, True))
        ):
            raise PermissionError("Gate signed private query changed")
        if (
            self.venue == "kucoin"
            and path in kucoin_history.PENDING_METHODS
            and (
                request.get("body") is not None
                or parsed.query != client.rawencode(client.omit(params, "version"))
            )
        ):
            raise PermissionError("KuCoin signed pending order query changed")
        if self.venue == "xt":
            query = client.omit(params, client.extract_params(path))
            if method == "POST":
                if parsed.query or request.get("body") != client.json(dict(query, media="CCXT")):
                    raise PermissionError("XT signed order changed")
            elif request.get("body") is not None or parsed.query != client.urlencode(
                client.keysort(query)
            ):
                raise PermissionError("XT signed request changed")
        if self.venue == "bingx" and (command is not None or path == BINGX_OCO_PATH):
            signed_fields = client.omit(params, client.extract_params(path))
            query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True)
            if (
                request.get("body") is not None
                or query.keys() != signed_fields.keys() | {"timestamp", "signature"}
                or any(len(values) != 1 or not values[0] for values in query.values())
                or any(query[k] != [str(v)] for k, v in signed_fields.items())
            ):
                if path == BINGX_OCO_PATH:
                    raise PermissionError("BingX signed OCO query changed")
                raise PermissionError("BingX signed order changed")
        if command is not None and self.venue not in ("xt", "bingx"):
            signed_fields = client.omit(params, client.extract_params(path))
            body = request.get("body")
            if self.venue == "htx":
                # HTX puts the operation in JSON and only auth fields in the URL.
                query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True)
                auth = {
                    "AccessKeyId",
                    "Signature",
                    "SignatureMethod",
                    "SignatureVersion",
                    "Timestamp",
                }
                if (
                    query.keys() != auth
                    or any(len(values) != 1 or not values[0] for values in query.values())
                    or body != client.json(signed_fields)
                ):
                    raise PermissionError("HTX signed order changed")
            elif self.venue == "gate" and command["kind"] == "Cancel":
                # Gate's order ID is in the path. Its pair and spot account
                # belong in the signed query, with no request body.
                if (
                    signed_fields != {"account": "spot", "currency_pair": command["raw_id"]}
                    or parsed.query != client.urlencode(signed_fields, True)
                    or body is not None
                ):
                    raise PermissionError("Gate signed cancellation changed")
            elif self.venue == "kucoin" and command["kind"] == "Cancel":
                if parsed.query != client.rawencode(signed_fields) or body is not None:
                    raise PermissionError("KuCoin signed cancellation changed")
            elif parsed.query or body != client.json(signed_fields):
                raise PermissionError("signed spot order body changed")
        self._require_direct()
        if self._http is None:
            self._http = aiohttp.ClientSession(
                trust_env=False,
                cookie_jar=aiohttp.DummyCookieJar(),
                connector=aiohttp.TCPConnector(limit=1),
            )
            # aiohttp 3.14.5 can replay GET and DELETE even on a fresh
            # connection. The pinned version has no public retry switch.
            self._http._retry_connection = False
        http = self._http

        async def receive() -> Any:
            if guard is not None:
                # Recheck after task scheduling, before starting HTTP.
                guard()
                self._require_direct()
                if time.monotonic() < self._blocked_until:
                    raise ReadError(Failure.RATE_LIMIT)
            async with http.request(
                method,
                URL(request["url"], encoded=True),
                headers=headers,
                data=request.get("body"),
                allow_redirects=False,
                ssl=True,
            ) as response:
                if response.status in (418, 429):
                    delay = retry_after(response.headers.get("Retry-After"), time.time())
                    self._blocked_until = max(
                        self._blocked_until, time.monotonic() + (delay / 1000 if delay else 60)
                    )
                    raise ReadError(Failure.RATE_LIMIT)
                if response.status != 200 and not (
                    response.status == 201 and command and command["kind"] == "PlaceLimit"
                ):
                    raise ReadError(Failure.UNAVAILABLE)
                # Apply any received Retry-After before checking for a push.
                if guard is not None:
                    guard()
                data = bytearray()
                async for part in response.content.iter_chunked(16384):
                    if len(data) + len(part) > _MAX_RESPONSE:
                        raise ReadError(Failure.BUDGET)
                    data.extend(part)
                if guard is not None:
                    guard()
                return decode_json(bytes(data), _MAX_RESPONSE)

        try:
            if guard is None:
                result = await receive()
            else:
                # A push can invalidate the read during connection setup, headers
                # or body. Join the one HTTP attempt before releasing the account
                # lock. A placement or cancellation never enters this race.
                changed, remaining = guard()
                pending = asyncio.create_task(receive())
                obsolete = asyncio.create_task(changed.wait())
                try:
                    await asyncio.wait(
                        (pending, obsolete), timeout=remaining, return_when=asyncio.FIRST_COMPLETED
                    )
                finally:
                    pending.cancel()
                    obsolete.cancel()
                    await asyncio.gather(pending, obsolete, return_exceptions=True)
                if pending.cancelled():
                    guard()
                    raise ValueError("account read interrupted")
                result = pending.result()  # Preserve a simultaneous HTTP refusal.
                guard()
            if isinstance(client.throttler, _BitfinexThrottler):
                # Only a completed, current response starts an idle interval.
                client.throttler.response_completed()
            return result
        except BaseException:
            # The next audited request must not inherit an interrupted connection.
            self._http = None
            await http.close()
            raise

    async def _exchange(
        self,
        call: Callable[[], Any],
        *,
        stream: str | None = None,
        page: int = 1,
        command: dict[str, Any] | None = None,
        send_check: SendCheck | None = None,
        mock_sent: MockSent | None = None,
        order_lookup: bool = False,
        native_page: bool = False,
    ) -> Any:
        # The preflight and the replay hold the same session lock. Never
        # substitute a network-enabled client, including on SDK fallback.
        self._require_direct()
        client = self._client
        expected = self._preflight()
        if self._replies is not None and not self._replies:
            raise PermissionError("private transport disabled or missing mock reply")
        original = client.request
        check = Recorder()
        check.account_request = True
        count = None

        async def receive(*args: Any, **kwargs: Any) -> Any:
            nonlocal count
            self._require_direct()
            try:
                await check.request(*args, **kwargs)
            except Intercepted:
                if check.frame is None or check.frame != expected:
                    raise ValueError("spot request changed after preflight") from None
                if self._replies is None:
                    reply = await self._direct(
                        check.frame, kwargs.get("config", {}), command, send_check
                    )
                else:
                    if command is not None and send_check is not None:
                        await _check_send(send_check)
                        self._require_direct()
                        if check.frame != self._preflight():
                            raise PermissionError("private preflight changed") from None
                    reply = self._replies.popleft()
                    if command is not None and mock_sent is not None:
                        # The invented venue sees a mutation even if parsing
                        # its reply or looking up the order later fails.
                        if self._mock_orders is not None:
                            del self._mock_orders[command["id"]]
                        await mock_sent()
                        self._require_direct()
                client.handle_errors(
                    200,
                    "OK",
                    expected["path"],
                    expected["method"],
                    {},
                    "[private response]",
                    reply,
                    {},
                    None,
                )
                _success(self.venue, reply, path=expected["path"])
                if command is not None:
                    _mutation_reply(self.venue, reply, command)
                elif self.venue == "xt" and not order_lookup and stream is None:
                    xt_orders.wallet(reply["result"])
                elif self.venue == "okx":
                    if order_lookup:
                        _okx_order(reply, command)
                    elif not native_page and stream in ("open", "closed"):
                        for item in reply["data"]:
                            _okx_spot(item)
                if stream is not None and not native_page:
                    count = page_count(self.venue, stream, reply, page)
                return reply

        client.request = receive
        try:
            async with asyncio.timeout(10):
                result = await call()
            if check.frame is None:
                raise ValueError("SDK returned without a spot request")
            if stream is not None and (
                not isinstance(result, list) or (not native_page and len(result) != count)
            ):
                raise ValueError("incomplete SDK account page")
            return result
        except _BeforeSendRefusal:
            raise SendRevoked("private mutation revoked before send") from None
        except TransportReached:
            raise PermissionError("unexpected private SDK request") from None
        except (ReadError, AccountRevisionChanged):
            raise
        except PermissionError:
            raise PermissionError("private execution disabled or proxy/route refused") from None
        except (ccxt.RateLimitExceeded, ccxt.DDoSProtection):
            self._blocked_until = max(self._blocked_until, time.monotonic() + 60)
            raise ReadError(Failure.RATE_LIMIT) from None
        except Exception:
            # SDK, signer and HTTP errors may contain sensitive account data.
            raise ValueError("private spot request or response refused") from None
        finally:
            client.request = original

    async def execute(
        self,
        command: dict[str, Any],
        *,
        send_check: SendCheck | None = None,
        mock_sent: MockSent | None = None,
    ) -> dict[str, Any]:
        """Only submit an exact spot LIMIT or cancel one known external ID."""
        if mock_sent is not None and self._replies is None:
            raise PermissionError("mock delivery requires an invented session")
        command = copy.deepcopy(command)
        if (command["venue"], command["account"]) != (self.venue, self.account):
            raise ValueError("wrong private account")
        symbol = command["symbol"]
        async with self._lock:
            replies = self._replies if self._mock_orders is not None else None
            try:
                self._require_direct()
                self._market(symbol, command.get("raw_id", ""))
                if self._mock_orders is not None:
                    cid = command.get("id")
                    if (
                        replies is None
                        or replies
                        or not callable(mock_sent)
                        or type(cid) is not str
                        or cid not in self._mock_orders
                    ):
                        raise PermissionError("staged mock order packet and delivery required")
                    replies.extend(self._mock_orders[cid])
                if self.venue == "xt" and self._replies is None:
                    if xt_preflight.paper_command(command):
                        raise PermissionError("paper XT command on private session")
                    if command["kind"] == "PlaceLimit":
                        self._check_xt_limit(command)
                result = await self._execute(command, symbol, send_check, mock_sent)
                if replies:
                    raise ValueError("unused mock confirmation reply")
                return result
            except BaseException:
                # A refusal, ambiguous outcome or interrupted confirmation
                # needs a new review before any further XT placement.
                self._xt_reviews.pop(symbol, None)
                raise
            finally:
                # A missed or failed lookup must never become the next
                # command's acknowledgement. A revoked packet stays staged.
                if replies is not None:
                    replies.clear()

    async def _execute(
        self,
        command: dict[str, Any],
        symbol: str,
        send_check: SendCheck | None,
        mock_sent: MockSent | None,
    ) -> dict[str, Any]:
        client = self._client
        if command["kind"] == "PlaceLimit":
            if self._replies is None and self.venue not in _PLACEMENT_CONTRACTS:
                raise PermissionError("unverified private order identity or precision")
            wire = await self._sdk.prepare(command)
            row = await self._exchange(
                lambda: client.create_order(
                    symbol,
                    "limit",
                    command["side"],
                    command["amount"],
                    command["price"],
                    limit_params(client, command),
                ),
                command=command,
                send_check=send_check,
                mock_sent=mock_sent,
            )
            if self.venue in _LOOKUP_PLACEMENTS:
                # One new preflighted GET in the same session. An ambiguous
                # or failed read propagates to the owner, never to create.
                row = await self._order(symbol, command["raw_id"], token(row["id"]))
                _confirm_placement(command, row, self._htx)
            elif self.venue == "bingx" and row.get("clientOrderId") in (None, ""):
                # The documented spot ACK may omit the client ID. Never
                # adopt by price and size, even after a successful POST.
                _order_terms(row, command)
                ack_filled = number(row["filled"])
                row = await self._order(symbol, command["raw_id"], token(row["id"]))
                _bingx_terms(mapping(row["info"]), command)
                if number(row["filled"]) < ack_filled:
                    raise ValueError("BingX confirmation regressed")
            if row.get("clientOrderId") != wire:
                raise ValueError("unproven client identity")
            _order_terms(row, command)
        elif command["kind"] == "Cancel":
            external_id = command["external_id"]
            if self.venue == "xt":
                xt_orders.identifier(external_id)
            await self._sdk.private("cancel", symbol, command.get("raw_id", ""), external_id)
            row = await self._exchange(
                lambda: client.cancel_order(
                    external_id, symbol, {"hf": True} if self.venue == "kucoin" else {}
                ),
                command=command,
                send_check=send_check,
                mock_sent=mock_sent,
            )
            if self.venue == "xt":
                # CCXT maps the cancellation receipt (cancelId) to id.
                # Always query the original order, even for equal IDs.
                row = await self._order(symbol, command["raw_id"], external_id)
                xt_orders.confirm(command, row)
            if row.get("id") != external_id:
                raise ValueError("wrong cancellation identity")
            client_id = ("t-" if self.venue == "gate" else "") + command["client_id"]
            if row.get("clientOrderId") not in (None, client_id):
                raise ValueError("wrong canceled client identity")
            _order_terms(row, command)
        else:
            raise ValueError("unsupported spot operation")
        token(row["id"])
        if row.get("symbol") not in (None, symbol):
            raise ValueError("unexpected response market")
        # This is an acknowledgement only. Settlement and finality require
        # separate evidence through the financial owner.
        return dict(row)

    async def balances(self, *, markets: dict[str, str] | None = None) -> dict[str, Any]:
        async with self._lock:
            self._require_direct()
            if markets:
                # One roster build for all following account requests. It also
                # gives the SDK the full currency map when decoding balances.
                for symbol, raw_id in markets.items():
                    self._market(symbol, raw_id)
                await self._sdk.account_markets(markets)
            await self._sdk.private("balances")
            reply = await self._exchange(self._client.fetch_balance)
            result = _balance_rows(reply)
            try:
                _balance_scope(self._client, reply.get("info"), result)
            except (KeyError, TypeError, IndexError, AttributeError):
                raise ValueError("invalid spot balance envelope") from None
            return result

    async def _okx_pending(self, kind: str) -> None:
        async with self._lock:
            self._require_direct()
            params = await self._sdk.pending_orders(kind)
            reply = await self._exchange(
                lambda: self._client.privateGetTradeOrdersAlgoPending(params)
            )
            # _exchange requires successful code and a list. Never parse or
            # filter away a foreign row, even for symbols outside our roster.
            if (
                reply["data"]
                or reply.get("msg", "") != ""
                or reply.keys() - {"code", "data", "msg"}
            ):
                raise ValueError("unproven empty OKX pending orders")

    async def _gate_pending(self, kind: str) -> None:
        async with self._lock:
            self._require_direct()
            if self.venue != "gate" or self._client.options.get("unifiedAccount") is not False:
                raise PermissionError("expected dedicated Gate spot account")
            params = await self._sdk.pending_orders(kind)
            method = (
                self._client.privateSpotGetPriceOrders
                if kind == "price_orders"
                else self._client.privateSpotGetPovOrders
            )
            reply = await self._exchange(lambda: method(params))
            if not isinstance(reply, list) or reply:
                raise ValueError("unproven empty Gate pending orders")

    async def _htx_pending(self) -> None:
        async with self._lock:
            self._require_direct()
            if self.venue != "htx" or self._htx is None:
                raise PermissionError("expected dedicated HTX spot account")
            # Dormant conditional orders can be absent from regular orders,
            # wallet locks and websocket updates.
            params = await self._sdk.pending_orders(HTX_PENDING_PATH, account_id=int(self._htx))
            reply = await self._exchange(
                lambda: self._client.spotPrivateGetV2AlgoOrdersOpening(params)
            )
            if (
                reply["data"]
                or reply.get("message") not in (None, "")
                or reply.get("nextId") is not None
                or reply.keys() - {"code", "data", "message", "nextId"}
            ):
                raise ValueError("unproven empty HTX conditional inventory")

    async def _kucoin_pending(self, kind: str) -> None:
        async with self._lock:
            self._require_direct()
            if self.venue != "kucoin" or self._client.options.get("uta") is not False:
                raise PermissionError("expected dedicated classic KuCoin spot account")
            params = await self._sdk.pending_orders(kind)
            method = getattr(self._client, kucoin_history.PENDING_METHODS[kind])
            kucoin_history.require_empty_pending(await self._exchange(lambda: method(params)))

    async def _bingx_pending(self) -> None:
        async with self._lock:
            self._require_direct()
            params = await self._sdk.pending_orders(BINGX_OCO_PATH)
            reply = await self._exchange(
                lambda: self._client.spotV1PrivateGetOcoOpenOrderList(params)
            )
            # This route returns an empty object on an empty first page.
            # Any OCO leg, array or ambiguous envelope leaves the account held.
            if (
                not isinstance(reply, dict)
                or type(reply.get("code")) is not int
                or reply != {"code": 0, "msg": "", "data": {}}
            ):
                raise ValueError("unproven empty BingX OCO inventory")

    async def order(self, symbol: str, raw_id: str, external_id: str) -> dict[str, Any]:
        async with self._lock:
            return await self._order(symbol, raw_id, external_id)

    async def lookup_xt_placement(self, command: dict[str, Any]) -> dict[str, Any]:
        """Observe an ambiguous XT placement once. Absence never clears ownership."""
        command = copy.deepcopy(command)
        if (
            self.venue != "xt"
            or command.get("venue") != self.venue
            or xt_preflight.paper_command(command)
            or command.get("account") != self.account
            or command.get("kind") != "PlaceLimit"
            or command.get("external_id") is not None
            or command.get("order_type") != "limit"
            or command.get("side") not in ("buy", "sell")
            or number(command.get("price")) <= 0
            or number(command.get("amount")) <= 0
        ):
            raise ValueError("invalid XT placement lookup")
        symbol, raw_id, cid = command["symbol"], command["raw_id"], command["client_id"]
        async with self._lock:
            self._require_direct()
            self._market(symbol, raw_id)
            params = await self._sdk.xt_client_order(symbol, raw_id, cid)

            async def read() -> dict[str, Any]:
                reply = await self._client.privateSpotGetOrder(params)
                result = mapping(reply["result"])
                return dict(self._client.parse_order(result, self._client.market(symbol)))

            row = await self._exchange(read, order_lookup=True)
            self._check_read_order(row, symbol, raw_id)
            observed = private.orders([row], symbol, 1)[0]
            if (
                observed.client_id != cid
                or observed.side != command["side"]
                or observed.order_type != "limit"
                or number(row["price"]) != number(command["price"])
                or number(row["amount"]) != number(command["amount"])
            ):
                raise ValueError("XT order does not match attempted placement")
            return dict(row)

    async def _order(
        self, symbol: str, raw_id: str, external_id: str, *, terminal: bool = False
    ) -> dict[str, Any]:
        self._require_direct()
        self._market(symbol, raw_id)
        if self.venue == "xt":
            xt_orders.identifier(external_id)
        await self._sdk.private("order", symbol, raw_id, external_id)
        row = await self._exchange(
            lambda: self._client.fetch_order(
                external_id, symbol, {"hf": True} if self.venue == "kucoin" else {}
            ),
            order_lookup=True,
        )
        if private.orders([row], symbol, 1)[0].order_id != external_id:
            raise ValueError("unexpected order identity")
        if terminal and self.venue in ("bingx", "okx"):
            # fetch_order can fill in a missing market from the request.
            raw = row["info"]
            key = "instId" if self.venue == "okx" else "symbol"
            if not isinstance(raw, dict) or raw.get(key) != raw_id:
                raise ValueError("missing or changed terminal instrument")
            self._native_market(raw, "closed")
        if self.venue == "kucoin":
            kucoin_history.validate_order(row, raw_id)
        if self.venue == "htx" and self._native_market(row["info"], "closed") != raw_id:
            raise ValueError("unexpected HTX instrument")
        self._check_read_order(row, symbol, raw_id, native=True)
        return dict(row)

    def _check_read_order(
        self, row: dict[str, Any], symbol: str, raw_id: str, *, native: bool = False
    ) -> None:
        if self.venue == "xt":
            xt_orders.order(row, symbol, raw_id)
        elif self.venue == "okx":
            raw = mapping(row["info"])
            status = raw.get("state")
            amount, filled = number(raw.get("sz")), number(raw.get("accFillSz"))
            # CCXT merges live and partial orders, and maps option and algo
            # states to the same statuses as ordinary cash LIMITs.
            if (
                raw.get("instId") != raw_id
                or raw.get("tradeQuoteCcy") not in (None, "", symbol.split("/")[1])
                or status not in ("live", "partially_filled", "filled", "canceled")
                or amount <= 0
                or not 0 <= filled <= amount
                or (status == "filled") != (filled == amount)
                or status == "live"
                and filled != 0
                or status == "partially_filled"
                and filled == 0
                or number(row.get("amount")) != amount
                or number(row.get("filled")) != filled
            ):
                raise ValueError("contradictory OKX spot order evidence")
        elif self.venue == "kucoin":
            if native:
                if kucoin_history.derived_average(row):
                    _omit_derived_average(row)
            else:
                kucoin_history.validate_policy(mapping(row["info"]))
        elif self.venue == "htx":
            htx_history.validate_order(row)
            if row["info"].get("trade_avg_price") is None:
                _omit_derived_average(row)
        elif self.venue == "gate":
            _gate_order(mapping(row["info"]), raw_id)
            _spot_cumulative(self.venue, row)
        elif self.venue == "bingx":
            validate_bingx_row(row, raw_id, self._client.safe_currency_code, trade=False)
            _bingx_progress(mapping(row["info"]))
            _spot_cumulative(self.venue, row)
        elif self.venue == "bitfinex":
            item = row["info"]
            _bitfinex_no_expiry(item)
            _bitfinex_fill_progress(item)
            if (
                str(item[0]) != row["id"]
                or item[3] != raw_id
                or (row["status"] == "closed") != (number(item[6]) == 0)
            ):
                raise ValueError("inconsistent Bitfinex order")
            bitfinex_stamp("closed", row)
        _check_read_fees(self._client, row, trade=False)
        _order_terms(row)

    async def page(
        self, stream: str, symbol: str, raw_id: str, cursor: Cursor | None = None
    ) -> list[dict[str, Any]]:
        async with self._lock:
            return await self._page(stream, symbol, raw_id, cursor)

    async def _account_page(
        self,
        stream: str,
        roster: dict[str, tuple[str, str]],
        cursor: Cursor | None,
        raw_id: str,
        totals: dict[str, int],
        *,
        terminal_ids: tuple[str, ...] | None = None,
        match_order: str | None = None,
        gate_match: gate_history.OrderWindow | None = None,
    ) -> tuple[list[dict[str, Any]], bool | None]:
        async with self._lock:
            self._require_direct()
            await self._sdk.account_page(
                stream,
                cursor,
                raw_id,
                terminal_ids=terminal_ids,
                match_order=match_order,
                gate_match=gate_match,
            )
            params = self._preflight()["params"]
            client = self._client
            has_next: bool | None = None
            page = cursor.page if cursor else 1

            async def read() -> list[dict[str, Any]]:
                nonlocal has_next
                reply = await account_request(client, stream, params)
                guard = self._read_guard.get()
                if guard is not None:
                    guard()
                if match_order is not None and reply.keys() - {"status", "data", "ts"}:
                    raise ValueError("unexpected HTX match response")
                if self.venue == "htx" and stream == "closed" and not raw_id:
                    raw, has_next = htx_history.rows(reply, cursor, totals)
                else:
                    raw, has_next = account_rows(
                        self.venue,
                        stream,
                        reply,
                        page,
                        totals,
                        scoped=bool(raw_id),
                        bingx_recovery=self.venue == "bingx",
                    )
                if self.venue == "gate" and stream == "open" and not totals.keys() <= roster.keys():
                    raise ValueError("foreign Gate group")
                if terminal_ids is not None and len(raw) != len(terminal_ids):
                    raise ValueError("unexpected Bitfinex terminal count")
                rows = []
                # One market binding per symbol within a synchronous parse
                # slice. Never carry an SDK market over a yield or a request.
                bound: dict[str, Any] = {}
                for index, item in enumerate(raw):
                    # Keep private callbacks and emergency controls responsive on large pages.
                    if index and index % 8 == 0:
                        await asyncio.sleep(0)
                        self._require_direct()
                        if guard is not None:
                            guard()
                        bound.clear()
                    native = self._native_market(item, stream)
                    symbol, mid = roster[native]
                    if raw_id and mid != raw_id:
                        raise ValueError("unexpected scoped instrument")
                    if native not in bound:
                        self._market(symbol, mid)
                        bound[native] = client.market(symbol)
                    market = bound[native]
                    # CCXT's Bitfinex parser consumes a wrapped native array.
                    payload = {"result": item} if self.venue == "bitfinex" else item
                    if stream == "trades":
                        row = client.parse_trade(payload, market)
                        private.trades([row], symbol, 1)
                        _check_read_fees(client, row, trade=True)
                        if self.venue == "bingx":
                            validate_bingx_row(row, mid, client.safe_currency_code, trade=True)
                        if self.venue == "xt":
                            xt_orders.trade(row, symbol, mid)
                        _check_trade_value(self.venue, row, mid)
                        if gate_match is not None and row["order"] != gate_match.order_id:
                            raise ValueError("unexpected Gate match order")
                    else:
                        row = client.parse_order(payload, market)
                        if self.venue == "bingx" and not {
                            "commission",
                            "fee",
                            "feeAsset",
                            "n",
                            "N",
                        }.intersection(item):
                            # SDK 4.5.91 invents a fee currency with a null
                            # cost on fee-less order summaries. Executions
                            # must still supply the actual settlement fee.
                            fee = row.get("fee")
                            if (
                                isinstance(fee, dict)
                                and fee.get("cost") is None
                                and row.get("fees") == [fee]
                            ):
                                row.update(fee=None, fees=[])
                        private.orders([row], symbol, 1)
                        if (
                            not row["status"]
                            or (stream == "open" and row["status"] != "open")
                            or (
                                stream == "closed"
                                and row["status"] == "open"
                                and self.venue != "xt"
                            )
                        ):
                            raise ValueError("unexpected status in order history")
                        self._check_read_order(row, symbol, mid, native=True)
                    rows.append(row)
                if terminal_ids is not None:
                    by_id = {r["id"]: r for r in rows}
                    if by_id.keys() != set(terminal_ids):
                        raise ValueError("unexpected Bitfinex terminal identities")
                    return [by_id[k] for k in terminal_ids]
                return rows

            # account_rows handles the raw cardinality before parsing. Each
            # native row is decoded once with its explicit bound market.
            result: list[dict[str, Any]] = await self._exchange(
                read, stream=stream, page=page, native_page=True
            )
            return result, has_next

    def _native_market(self, item: Any, stream: str) -> str:
        if self.venue == "bitfinex":
            trade = stream == "trades"
            if (
                not isinstance(item, list)
                or len(item) < (7 if trade else 18)
                or item[6 if trade else 8] != "EXCHANGE LIMIT"
                or type(item[0]) is not int
                or not 0 < item[0] < 2**63
            ):
                raise ValueError("unexpected Bitfinex product or ID")
            if not trade:
                # CCXT takes absolute values, hiding a reversed remainder.
                left, amount = number(item[6]), number(item[7])
                if (
                    type(item[12]) is not int
                    or item[12] != 0
                    or not amount
                    or abs(left) > abs(amount)
                    or left * amount < 0
                ):
                    raise ValueError("unexpected Bitfinex order flags or size")
            return token(item[1 if trade else 3])
        if self.venue == "okx":
            _okx_spot(item)
            return token(item["instId"])
        if self.venue == "gate":
            if item.get("account", "spot") != "spot" or item.get("contract"):
                raise ValueError("unexpected Gate product")
            return token(item["currency_pair"])
        if self.venue == "kucoin" and item.get("tradeType", "TRADE") != "TRADE":
            raise ValueError("unexpected KuCoin product")
        if self.venue == "htx" and (
            str(item.get("account-id", self._htx if stream == "trades" else "")) != self._htx
            or item.get("source", "spot-api") != "spot-api"
            or item.get("contract_code")
        ):
            raise ValueError("unexpected HTX account")
        if self.venue == "htx" and stream == "trades":
            htx_history.validate_match(item)
        if self.venue == "bingx" and ("positionSide" in item or "contract" in item):
            raise ValueError("unexpected BingX product")
        symbol = token(item.get("symbol"))
        return symbol.lower() if self.venue == "xt" else symbol

    async def _page(
        self, stream: str, symbol: str, raw_id: str, cursor: Cursor | None
    ) -> list[dict[str, Any]]:
        self._require_direct()
        self._market(symbol, raw_id)
        methods = {
            "open": self._client.fetch_open_orders,
            "closed": self._client.fetch_closed_orders,
            "trades": self._client.fetch_my_trades,
        }
        if stream not in methods:
            raise ValueError("invalid account stream")
        active = active_list(self.venue, stream)
        if active and cursor is not None:
            raise ValueError("active order list has no continuation")
        await self._sdk.private(stream, symbol, raw_id, "", cursor)
        params = cursor.params(self.venue, stream) if cursor else {}
        if self.venue == "bitfinex" and stream == "trades" and cursor is None:
            # The SDK samples its clock on each call. Replay the exact
            # upper bound already approved during preflight.
            frame = self._sdk.recorder.frame
            assert frame is not None
            params["end"] = frame["params"]["end"]
        if self.venue == "bingx" and stream == "closed":
            # fetch_closed_orders calls this method then drops cancellations.
            methods[stream] = self._client.fetch_canceled_and_closed_orders
        rows: list[dict[str, Any]] = await self._exchange(
            lambda: methods[stream](symbol, None, None if active else PAGE_SIZE, params),
            stream=stream,
            page=cursor.page if cursor else 1,
        )
        if stream == "trades":
            private.trades(rows, symbol, PAGE_SIZE)
            for trade in rows:
                _check_read_fees(self._client, trade, trade=True)
                if self.venue == "okx":
                    _okx_no_algo(trade["info"])
                if self.venue == "bingx":
                    validate_bingx_row(trade, raw_id, self._client.safe_currency_code, trade=True)
                if self.venue == "htx" and self._native_market(trade["info"], "trades") != raw_id:
                    raise ValueError("unexpected HTX instrument")
                if self.venue == "xt":
                    xt_orders.trade(trade, symbol, raw_id)
                _check_trade_value(self.venue, trade, raw_id)
        else:
            for offset in range(0, len(rows), PAGE_SIZE):
                private.orders(rows[offset : offset + PAGE_SIZE], symbol, PAGE_SIZE)
            for row in rows:
                if not row.get("status") or (row["status"] == "open") != (stream == "open"):
                    raise ValueError("unexpected status in order history")
                self._check_read_order(row, symbol, raw_id)
        return rows

    async def close(self) -> None:
        self._closed = True
        self._xt_reviews.clear()
        async with self._lock:
            await self._release_read_slot()
            if self._http is not None:
                await self._http.close()
                self._http = None
            if self._replies is not None:
                self._replies.clear()
                if self._mock_orders is not None:
                    self._mock_orders.clear()
            else:
                await self._client.close()
            await self._sdk.close()


class HistoryRead:
    """Bounded account history with no publication of incomplete prefixes."""

    def __init__(
        self,
        transport: CCXTSpotTransport,
        stream: str,
        symbol: str,
        raw_id: str,
        *,
        required_terminal_ids: tuple[str, ...] = (),
        _roster: dict[str, tuple[str, str]] | None = None,
        _now_ms: int | None = None,
        _start_ns: int | None = None,
        _terminal: dict[str, tuple[str, str]] | None = None,
        _gate_match: tuple[gate_history.OrderWindow, dict[str, dict[str, Any]]] | None = None,
    ) -> None:
        if (
            stream not in ("open", "closed", "trades")
            or len(required_terminal_ids) > MAX_ORDERS
            or (required_terminal_ids and stream != "closed")
            or len(set(required_terminal_ids)) != len(required_terminal_ids)
        ):
            raise ValueError("invalid terminal lookup scope")
        self._roster = _roster
        self._gate_match = _gate_match
        self._bingx = (
            BingXHistory(stream, _roster, raw_id, now_ms=_now_ms, start_ns=_start_ns)
            if _roster is not None and transport.venue == "bingx" and stream in ("open", "trades")
            else None
        )
        self._has_next: bool | None = None
        self._totals: dict[str, int] = {}
        self._missing = {token(k): (symbol, raw_id) for k in required_terminal_ids}
        if _terminal:
            self._missing.update(_terminal)
        self._batches: Iterator[tuple[str, ...]] | None = None
        self._exhausted = False
        self.transport = transport
        self.stream = stream
        self.symbol = symbol
        self.raw_id = raw_id
        self._cursor: Cursor | None = None
        self._rows: dict[str | tuple[str, str], dict[str, Any]] = {}
        # Each HTX match list covers one symbol. Its native pagination ID
        # is independent of the unified trade ID used to deduplicate fills.
        self._htx_records: set[int] | None = (
            set() if transport.venue == "htx" and stream == "trades" else None
        )
        self._ready = True

    async def advance(self, max_pages: int = 8) -> list[dict[str, Any]] | None:
        if type(max_pages) is not int or not 1 <= max_pages <= 128 or not self._ready:
            raise ValueError("invalid or finished history read")
        # A canceled or failed request invalidates the staged prefix. Only a
        # successfully exhausted work slice can admit another advance.
        self._ready = False
        for _ in range(max_pages):
            if self._exhausted:
                # Some history routes list filled orders only. An empty
                # page cannot settle a known cancellation by absence.
                if self.transport.venue == "bitfinex":
                    # Only group after the last history page has removed all
                    # already-observed IDs. Each batch spends one SDK call.
                    if self._batches is None:
                        grouped: dict[tuple[str, str], list[str]] = {}
                        for oid, market in self._missing.items():
                            grouped.setdefault(market, []).append(oid)
                        # Keep same-market orders together, but fill spare
                        # capacity with IDs from other markets on this account.
                        self._batches = batched(
                            chain.from_iterable(grouped.values()), BITFINEX_TERMINAL_BATCH
                        )
                    keys = next(self._batches)
                    roster = {self._missing[k][1]: self._missing[k] for k in keys}
                    raw_id = next(iter(roster)) if len(roster) == 1 else ""
                    batch, _ = await self.transport._account_page(
                        "closed", roster, None, raw_id, {}, terminal_ids=keys
                    )
                    if any(row["symbol"] != self._missing[row["id"]][0] for row in batch):
                        raise ValueError("terminal order changed market")
                else:
                    key = next(iter(self._missing))
                    symbol, raw_id = self._missing[key]
                    async with self.transport._lock:
                        batch = [await self.transport._order(symbol, raw_id, key, terminal=True)]
                if any(
                    r.get("status") not in ("closed", "canceled", "rejected", "expired")
                    for r in batch
                ):
                    raise ValueError("unconfirmed terminal order")
                if len(self._rows) + len(batch) > MAX_ORDERS:
                    raise ValueError("excessive account history")
                for row in batch:
                    self._rows[row["id"]] = row
                    del self._missing[row["id"]]
                if not self._missing:
                    return list(self._rows.values())
                continue
            if self._bingx is not None:
                assert self._roster is not None
                page, _ = await self.transport._account_page(
                    self.stream, self._roster, self._bingx.window, self._bingx.raw_id, self._totals
                )
                result = self._bingx.accept(page)
                if result is not None:
                    return result
                continue
            if self._roster is not None:
                page, has_next = await self.transport._account_page(
                    self.stream,
                    self._roster,
                    self._cursor,
                    self.raw_id,
                    self._totals,
                    gate_match=self._gate_match[0] if self._gate_match else None,
                )
                if self._has_next is not None and bool(page) != self._has_next:
                    raise ValueError("contradictory account page boundary")
                self._has_next = has_next
            else:
                page = await self.transport.page(
                    self.stream, self.symbol, self.raw_id, self._cursor
                )
            anchor = self._cursor if self._cursor and self._cursor.overlap else None
            if anchor and (
                [r for r in page if r["id"] == anchor.last_id] != [self._rows[anchor.last_id]]
                or any(
                    bitfinex_stamp(self.stream, r) > anchor.timestamp
                    for r in page
                    if anchor.timestamp is not None
                )
            ):
                raise ValueError("unproven history overlap")
            if not page:
                self._exhausted = True
                if self._missing:
                    continue
                return list(self._rows.values())
            cap = MAX_TRADES if self.stream == "trades" else MAX_ORDERS
            # Match the writer's symbol-scoped fill receipts. Bitfinex
            # anchors overlap by global ID. Order bindings stay global.
            scoped = self.stream == "trades" and self.transport.venue != "bitfinex"
            # OKX paginates the account by billId. Reject an ambiguous
            # boundary within a page. following() checks progress across pages.
            if (
                scoped
                and self.transport.venue == "okx"
                and len({int(token(r["info"]["billId"])) for r in page}) != len(page)
            ):
                raise ValueError("repeated OKX bill ID")
            for row in page:
                key = token(row["id"])
                if anchor and key == anchor.last_id:
                    continue
                identity = (row["symbol"], key) if scoped else key
                if identity in self._rows or len(self._rows) >= cap:
                    raise ValueError("repeated or excessive account history")
                if self._htx_records is not None:
                    record = row["info"]["id"]
                    if record in self._htx_records:
                        raise ValueError("repeated HTX match record")
                    self._htx_records.add(record)
                self._rows[identity] = row
                expected = self._missing.pop(key, None)
                if expected is not None and (
                    expected[0] != row["symbol"] or row["status"] == "open"
                ):
                    raise ValueError("terminal order mismatch")
            if active_list(self.transport.venue, self.stream):
                return list(self._rows.values())
            if self._roster is not None and (
                self.transport.venue == "kucoin"
                or (self.transport.venue == "htx" and self.stream == "closed" and not self.raw_id)
            ):
                if self._has_next is False:
                    self._exhausted = True
                    if self._missing:
                        continue
                    return list(self._rows.values())
                self._cursor = (
                    kucoin_history.following(self.stream, self._cursor, self._totals)
                    if self.transport.venue == "kucoin"
                    else htx_history.following(self._cursor, self._totals)
                )
                continue
            if (
                self._roster is not None
                and self.transport.venue == "gate"
                and self.stream == "open"
                and not self.raw_id
            ):
                # The Gate limit is per pair. Advance the shared page number
                # only after every group's native total has been checked.
                self._cursor = Cursor(
                    2 if self._cursor is None else self._cursor.page + 1,
                    token(page[-1]["id"]),
                    None,
                )
            else:
                self._cursor = following(
                    self.transport.venue,
                    self.stream,
                    page,
                    self._cursor,
                    page_size=native_limit(self.transport.venue, self.stream)
                    if self._roster is not None
                    else PAGE_SIZE,
                )
        self._ready = True
        return None


class AccountRevisionChanged(ValueError):
    """A newer account notification invalidated the outstanding read."""


class AccountRead:
    """Resumable reads of one spot account, including reconnect recovery.

    The supplied roster must cover the entire account. The mock must advance
    revision on every change, including stream gaps. Neither guarantee is
    inferred from exchange pagination. Real REST reads are bracketed by
    balance checks and return observations only, never a completeness proof.
    XT's native account scope omits symbol even for a one-market roster.
    Its symbol scope requires exactly one market. Both reject foreign rows.
    """

    def __init__(
        self,
        transport: CCXTSpotTransport,
        markets: dict[str, str],
        *,
        revision: Callable[[], int],
        required_terminal_ids: dict[str, tuple[str, ...]] | None = None,
        known_orders: dict[str, str] | None = None,
        archived_orders: dict[str, str] | None = None,
        max_requests: int = 100_000,
        xt_scope: str | None = None,
        native_scope: str | None = None,
        now_ms: int | None = None,
    ) -> None:
        if type(transport) is not CCXTSpotTransport:
            raise PermissionError("scoped spot transport required")
        if xt_scope is not None and (
            transport.venue != "xt"
            or xt_scope not in ("account", "symbol")
            or (xt_scope == "symbol" and len(markets) != 1)
        ):
            raise ValueError("unsupported account-wide request")
        start_ns = time.monotonic_ns()
        if now_ms is None:
            now_ms = time.time_ns() // 1_000_000
        scope = xt_scope or native_scope
        if (
            (xt_scope is not None and native_scope is not None)
            or scope not in (None, "account", "symbol", "symbols")
            or (scope == "symbols" and transport.venue not in ("kucoin", "htx"))
            or (scope == "symbol" and len(markets) != 1)
        ):
            raise ValueError("unsupported native scope")
        self._mock = transport._replies is not None
        self._source = transport
        self._final_balance = False
        if type(max_requests) is not int or not 1 <= max_requests <= 100_000:
            raise ValueError("invalid account request budget")
        if (
            not 1 <= len(markets) <= MAX_ORDERS
            or len(set(markets.values())) != len(markets)
            or not all(
                token(s).count("/") == 1
                and s.endswith("/USDT")
                and s not in ("/USDT", "USDT/USDT")
                and "/" not in token(mid)
                for s, mid in markets.items()
            )
        ):
            raise ValueError("invalid spot account roster")
        known = dict(known_orders or {})
        if known and (
            scope is None or len(known) > MAX_ORDERS or not set(known.values()) <= markets.keys()
        ):
            raise ValueError("invalid known account orders")
        terminal = dict(required_terminal_ids or {})
        # This index only routes historical executions to the writer. It
        # cannot prove a fill, supply a missing order or establish finality.
        self._archived = dict(archived_orders or {})
        archived_ids = tuple(token(k) for k in self._archived)
        if self._archived and (
            transport.venue not in ("bitfinex", "htx", "kucoin")
            or scope is None
            or len(self._archived) > MAX_ORDERS
            or not set(self._archived.values()) <= markets.keys()
            or (
                transport.venue in ("bitfinex", "htx")
                and any(
                    not re.fullmatch(r"[1-9][0-9]{0,18}", k) or int(k) >= 2**63
                    for k in archived_ids
                )
            )
        ):
            raise ValueError("invalid historical order scope")
        if (
            not terminal.keys() <= markets.keys()
            or not all(isinstance(ids, tuple) for ids in terminal.values())
            or sum(map(len, terminal.values())) > MAX_ORDERS
        ):
            raise ValueError("invalid terminal lookup scope")
        self.transport = transport
        self._markets = dict(markets)
        self._revision = revision
        self._generation = integer(revision(), 0, 2**63 - 1)
        self._max_requests = max_requests
        self._requests = 0
        self._ready = True
        self._snapshot: dict[str, Any] = dict(
            venue=transport.venue,
            account=transport.account,
            revision=self.revision,
            open=[],
            closed=[],
            trades=[],
        )
        self._orders: dict[str, dict[str, Any]] = {}
        self._htx_known = known if transport.venue == "htx" else None
        self._htx_missing: deque[tuple[str, dict[str, dict[str, Any]]]] = deque()
        self._htx_seen: set[tuple[str, str | int]] = set()
        self._gate_seen: set[tuple[str, str]] = set()
        self._native = scope is not None
        self._pending_probes: deque[str] = deque()
        if self._native and transport.venue == "kucoin":
            # Ordinary order and trade hints cannot rule out an unrelated
            # untriggered stop or OCO, even when the order scan is scoped.
            self._pending_probes.extend(kucoin_history.PENDING_METHODS)
        elif self._native and transport.venue == "bingx":
            # Ordinary spot execution pushes do not prove OCO inventory.
            self._pending_probes.append(BINGX_OCO_PATH)
        elif scope == "account":
            if transport.venue == "okx":
                self._pending_probes.extend(OKX_PENDING_TYPES)
            elif transport.venue == "gate":
                self._pending_probes.extend(_GATE_PENDING_TYPES)
            elif transport.venue == "htx":
                self._pending_probes.append(HTX_PENDING_PATH)
        self._xt_native = self._native and transport.venue == "xt"
        if self._native:
            roster = {
                (mid.lower() if self._xt_native else mid): (s, mid)
                for s, mid in self._markets.items()
            }
            lookup = {
                (xt_orders.identifier(token(oid)) if self._xt_native else token(oid)): (
                    symbol,
                    self._markets[symbol],
                )
                for symbol, ids in terminal.items()
                for oid in ids
            }
            if len(roster) != len(markets) or len(lookup) != sum(map(len, terminal.values())):
                raise ValueError("ambiguous account scope")

            for oid, symbol in known.items():
                if oid in lookup:
                    raise ValueError("ambiguous known account order")
                if self._xt_native:
                    xt_orders.identifier(token(oid))
                else:
                    token(oid)
                lookup[oid] = (symbol, markets[symbol])
            if len(lookup) > MAX_ORDERS:
                raise ValueError("excessive account lookups")
            if not self._archived.keys().isdisjoint(lookup):
                raise ValueError("ambiguous historical order")

            def native_streams() -> Iterator[HistoryRead]:
                for stream in ("open", "closed", "trades"):
                    # KuCoin HF and HTX match results must name one symbol.
                    separate = (
                        scope in ("symbol", "symbols")
                        or transport.venue == "kucoin"
                        or (transport.venue == "htx" and stream == "trades")
                    )
                    # An acknowledged order may still be working. Only after
                    # exhausting open pages can we know which IDs need history.
                    by_mid: dict[str, dict[str, tuple[str, str]]] = {}
                    if stream == "closed":
                        for oid, row in self._orders.items():
                            if oid in known:
                                if known[oid] != row["symbol"]:
                                    raise ValueError("known order changed market")
                                del lookup[oid]
                        if separate:
                            for oid, pair in lookup.items():
                                by_mid.setdefault(pair[1], {})[oid] = pair
                    for mid in self._markets.values() if separate else ("",):
                        required = (
                            (by_mid.get(mid) if separate else lookup)
                            if stream == "closed"
                            else None
                        )
                        yield HistoryRead(
                            transport,
                            stream,
                            "",
                            mid,
                            _roster=roster,
                            _terminal=required,
                            _now_ms=now_ms,
                            _start_ns=start_ns,
                        )
                if transport.venue == "gate" and known:
                    ordinary = self._snapshot["trades"]
                    matches = gate_history.missing_trades(self._orders, ordinary, known, now_ms)
                    if matches:
                        self._gate_seen.update((t["symbol"], t["id"]) for t in ordinary)
                    for window, prior in matches:
                        symbol = known[window.order_id]
                        mid = self._markets[symbol]
                        yield HistoryRead(
                            transport,
                            "trades",
                            symbol,
                            mid,
                            _roster={mid: (symbol, mid)},
                            _gate_match=(window, prior),
                        )

            self._streams = native_streams()
        else:
            self._streams = (
                HistoryRead(
                    transport,
                    stream,
                    symbol,
                    raw_id,
                    required_terminal_ids=terminal.get(symbol, ()) if stream == "closed" else (),
                )
                for symbol, raw_id in self._markets.items()
                for stream in ("open", "closed", "trades")
            )
        self._read = next(self._streams)

    @property
    def markets(self) -> dict[str, str]:
        return self._markets.copy()

    @property
    def revision(self) -> int:
        return self._generation

    @property
    def requests(self) -> int:
        return self._requests

    def _check(self) -> None:
        if (
            self.transport is not self._source
            or self.transport.venue != self._snapshot["venue"]
            or self.transport.account != self._snapshot["account"]
        ):
            raise ValueError("account changed during recovery")
        if integer(self._revision(), 0, 2**63 - 1) != self.revision:
            raise AccountRevisionChanged("account changed during recovery")

    def _accept(self, rows: list[dict[str, Any]]) -> None:
        stream = self._read.stream
        if stream == "trades":
            if self._read._gate_match:
                window, prior = self._read._gate_match
                rows = gate_history.additional_trades(self._orders[window.order_id], prior, rows)
                for row in rows:
                    identity = row["symbol"], row["id"]
                    if identity in self._gate_seen:
                        raise ValueError("reused Gate trade identity")
                    self._gate_seen.add(identity)
            if len(self._snapshot["trades"]) + len(rows) > MAX_TRADES:
                raise ValueError("excessive account executions")
            bitfinex = self.transport.venue == "bitfinex"
            for row in rows:
                oid = row.get("order", "")
                order = self._orders.get(oid)
                if order is None:
                    if self._archived.get(oid) != row["symbol"]:
                        raise ValueError("unattributed account execution")
                    if not bitfinex:
                        # The native match parser has already checked
                        # the instrument and IDs. The writer proves the fill.
                        continue
                    raw = row["info"]
                    if (
                        len(raw) < 11
                        or raw[1] != self._markets[row["symbol"]]
                        or type(raw[2]) is not int
                        or raw[2] != row["timestamp"]
                        or type(raw[3]) is not int
                        or str(raw[3]) != oid
                        or type(raw[8]) is not int
                        or raw[8] not in (-1, 1)
                    ):
                        raise ValueError("invalid historical Bitfinex trade")
                    # The owner must independently prove every returned row
                    # against its binary receipt, including native limit and CID.
                    continue
                if order["symbol"] != row["symbol"]:
                    raise ValueError("unattributed account execution")
                if (
                    self.transport.venue == "bingx"
                    and order.get("clientOrderId") is not None
                    and row.get("clientOrderId") not in (None, order["clientOrderId"])
                ):
                    raise ValueError("inconsistent BingX execution client")
                if bitfinex:
                    # CCXT omits the trade's ORDER_PRICE and CID from its unified
                    # fields. Compare the limit separately from the execution price.
                    raw, original = row["info"], order["info"]
                    limit, price = number(order["price"]), number(row["price"])
                    cid = raw[11] if len(raw) > 11 else None
                    if (
                        len(raw) < 11
                        or raw[1] != original[3]
                        or type(raw[2]) is not int
                        or raw[2] != row["timestamp"]
                        # Compare exchange timestamps only. A fill and its
                        # order update can share the same millisecond.
                        or not original[4] <= raw[2] <= original[5]
                        or type(raw[3]) is not int
                        or raw[3] != original[0]
                        or raw[6] != "EXCHANGE LIMIT"
                        or original[8] != "EXCHANGE LIMIT"
                        or number(raw[7]) != limit
                        or type(raw[8]) is not int
                        or raw[8] not in (-1, 1)
                        or (cid is not None and (type(cid) is not int or cid != original[2]))
                        or row["side"] != order["side"]
                        or (price > limit if order["side"] == "buy" else price < limit)
                    ):
                        raise ValueError("inconsistent Bitfinex execution")
            self._snapshot[stream].extend(rows)
        else:
            for row in rows:
                # XT history can also contain a working partial. Keep exactly
                # one copy, and only if both endpoints agree on the entire row.
                if self._xt_native and stream == "closed" and row["status"] == "open":
                    if (
                        row["info"]["state"] != "PARTIALLY_FILLED"
                        or self._orders.get(row["id"]) != row
                    ):
                        raise ValueError("inconsistent open order in XT history")
                    continue
                if row["id"] in self._orders:
                    raise ValueError("overlapping order identity")
                if len(self._orders) >= MAX_ORDERS:
                    raise ValueError("excessive account orders")
                self._orders[row["id"]] = row
                self._snapshot[stream].append(row)

    async def advance(self, max_pages: int = 8) -> dict[str, Any] | None:
        """Spend at most max_pages SDK calls. Never return a partial snapshot."""
        if type(max_pages) is not int or not 1 <= max_pages <= 128 or not self._ready:
            raise ValueError("invalid or finished account read")
        self._ready = False
        self._check()
        for _ in range(max_pages):
            if self._requests >= self._max_requests:
                raise ValueError("account request budget exhausted")
            self._requests += 1
            if self._requests == 1:
                self._snapshot["balances"] = await self.transport.balances(markets=self._markets)
                self._check()
                continue
            if self._pending_probes:
                # One normal request slot per type. Any first row disproves
                # emptiness, so no further pagination is needed.
                kind = self._pending_probes.popleft()
                if self.transport.venue == "okx":
                    await self.transport._okx_pending(kind)
                elif self.transport.venue == "gate":
                    await self.transport._gate_pending(kind)
                elif self.transport.venue == "kucoin":
                    await self.transport._kucoin_pending(kind)
                elif self.transport.venue == "bingx":
                    await self.transport._bingx_pending()
                else:
                    await self.transport._htx_pending()
                self._check()
                if not self._pending_probes:
                    self._snapshot[PENDING_INVENTORY_FIELDS[self.transport.venue]] = True
                continue
            if self._final_balance:
                balances = await self.transport.balances(markets=self._markets)
                self._check()
                if balances != self._snapshot["balances"]:
                    raise ValueError("account changed during recovery")
                self._snapshot.update(source="private_rest", complete=False)
                return self._snapshot
            if self._htx_missing:
                # Spend one normal, cancellable page slot per known order.
                # Never issue a financial request or replace the symbol scan.
                oid, prior = self._htx_missing.popleft()
                order = self._orders[oid]
                symbol = order["symbol"]
                mid = self._markets[symbol]
                matches, _ = await self.transport._account_page(
                    "trades", {mid: (symbol, mid)}, None, mid, {}, match_order=oid
                )
                self._check()
                self._accept(htx_history.additional_matches(order, prior, matches, self._htx_seen))
            else:
                rows = await self._read.advance(1)
                self._check()
                if rows is None:
                    continue
                self._accept(rows)
                following_read = next(self._streams, None)
                if following_read is not None:
                    self._read = following_read
                    continue
                if self._htx_known:
                    trades = self._snapshot["trades"]
                    self._htx_missing.extend(
                        htx_history.missing_matches(self._orders, trades, self._htx_known)
                    )
                    if self._htx_missing:
                        for trade in trades:
                            htx_history.remember_match(self._htx_seen, trade)
            if self._htx_missing:
                continue
            if not self._mock:
                self._final_balance = True
                continue
            self._snapshot["complete"] = True
            return self._snapshot
        self._ready = True
        return None
