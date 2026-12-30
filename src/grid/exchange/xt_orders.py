"""XT spot evidence which CCXT 4.5.91 drops, infers or aliases."""

from __future__ import annotations

import re
from typing import Any

from grid.exchange.models import mapping
from grid.live.config import money, number

type Row = dict[str, Any]
_OTHER_FIELDS = frozenset(
    [
        "positionSide",
        "marginMode",
        "margin_mode",
        "reduceOnly",
        "triggerPrice",
        "stopPrice",
        "triggerStopPrice",
        "triggerProfitPrice",
        "entrustId",
        "profitId",
        "trackId",
        "cancelId",
        "clientModifyId",
        "modifyId",
        "clientOid",
        "client-order-id",
        "client_order_id",
        "order-id",
        "order_id",
        "client_id",
        "trade_id",
        "id",
        "result",
    ]
)


def identifier(value: Any) -> str:
    if type(value) not in (str, int) or not re.fullmatch(r"[1-9][0-9]{0,127}", str(value)):
        raise ValueError("invalid XT spot identity")
    return str(value)


def wallet(result: Any) -> None:
    """Prevent safe_balance from filling missing spot fields from a contract wallet."""
    data = mapping(result)
    assets = data.get("assets")
    if data.get("bizType", "SPOT") != "SPOT" or not isinstance(assets, list):
        raise ValueError("unexpected XT balance scope")
    for asset in assets:
        raw = mapping(asset)
        if (
            raw.get("bizType", "SPOT") != "SPOT"
            or any(
                raw.get(k) is None
                for k in ("currency", "availableAmount", "frozenAmount", "totalAmount")
            )
            or any(
                k in raw
                for k in (
                    "coin",
                    "walletBalance",
                    "availableBalance",
                    "openOrderMarginFrozen",
                    "isolatedMargin",
                    "crossedMargin",
                )
            )
        ):
            raise ValueError("invalid XT spot asset")


def _scope(row: Row, symbol: str, raw_id: str) -> None:
    raw = mapping(row.get("info"))
    mid = raw.get("symbol")
    client = raw.get("clientOrderId")
    base, quote = symbol.split("/")
    if (
        row.get("symbol") != symbol
        or not isinstance(mid, str)
        or not mid.isascii()
        or mid.lower() != raw_id.lower()
        or raw.get("bizType", "SPOT") != "SPOT"
        or str(raw.get("baseCurrency", base)).upper() != base
        or str(raw.get("quoteCurrency", quote)).upper() != quote
        or not _OTHER_FIELDS.isdisjoint(raw)
    ):
        raise ValueError("unexpected XT spot identity or product")
    if client is not None and (
        not isinstance(client, str) or not re.fullmatch(r"[A-Za-z0-9_]{4,22}", client)
    ):
        raise ValueError("invalid XT client identity")
    if "ip" in raw:
        row["info"] = {key: value for key, value in raw.items() if key != "ip"}


def _fee(row: Row, *, execution: bool) -> None:
    raw = row["info"]
    value, code = raw.get("fee"), raw.get("feeCurrency")
    if raw.get("deductType") not in (None, "") or any(
        number(raw[k]) for k in ("couponAmount", "deductFee") if raw.get(k) is not None
    ):
        raise ValueError("unsupported XT fee deduction")
    if not execution and value is None and code is None:
        # parse_order creates a fee with two null fields even for a NEW order.
        # Leave the aggregate unknown. Actual executions still require fees.
        row.update(fee=None, fees=[])
        return
    fee = mapping(row.get("fee"))
    if (
        not isinstance(code, str)
        or code.upper() not in row["symbol"].split("/")
        or code.upper() != fee.get("currency")
        or not 0 <= number(value) == number(fee.get("cost"))
        or row.get("fees") != [fee]
    ):
        raise ValueError("unproven XT fee")


def order(row: Row, symbol: str, raw_id: str) -> None:
    """Check native fields before allowing a unified order into any proof."""
    _scope(row, symbol, raw_id)
    raw = row["info"]
    created = raw.get("time")
    updated = raw.get("updatedTime", created)
    alias = raw.get("createdTime")
    # The pinned parser falls back to the derivatives creation field and
    # copies the native update into the normalized row without ordering it.
    if (
        type(created) is not int
        or type(updated) is not int
        or not 0 < created <= updated < 2**63
        or row.get("timestamp") != created
        or row.get("lastUpdateTimestamp") != raw.get("updatedTime")
        or alias is not None
        and (type(alias) is not int or alias != created)
    ):
        raise ValueError("inconsistent XT spot order chronology")
    status = row.get("status")
    amount, filled = number(raw.get("origQty")), number(raw.get("executedQty"))
    price, leaving = number(raw.get("price")), number(raw.get("leavingQty"))
    canceled = status in ("canceled", "rejected")
    if (
        identifier(raw.get("orderId")) != row.get("id")
        or raw.get("clientOrderId") != row.get("clientOrderId")
        or raw.get("type") != "LIMIT"
        or raw.get("side") not in ("BUY", "SELL")
        or raw["side"].lower() != row.get("side")
        or raw.get("timeInForce") != "GTC"
        or "orderSide" in raw
        or "orderType" in raw
        or raw.get("state")
        not in ("NEW", "PARTIALLY_FILLED", "FILLED", "CANCELED", "REJECTED", "EXPIRED")
        or ("closed" in raw and raw["closed"] is not (status != "open"))
        or amount != number(row.get("amount"))
        or price != number(row.get("price"))
        or filled != number(row.get("filled"))
        or not 0 <= filled <= amount
        or (status == "closed") != (filled == amount)
        or raw["state"] in ("NEW", "REJECTED")
        and filled
        or raw["state"] == "PARTIALLY_FILLED"
        and not filled
        or leaving != (0 if canceled else amount - filled)
        or leaving != number(row.get("remaining"))
        or raw.get("tradeBase") is not None
        and number(raw["tradeBase"]) != filled
        or raw.get("origQuoteQty") is not None
        and number(raw["origQuoteQty"]) != amount * price
    ):
        raise ValueError("inconsistent XT order")
    if canceled:
        # XT reports zero executable quantity after withdrawal. The owner
        # checks the unfilled part of the original order, including late fills.
        row["remaining"] = money(amount - filled)
    # safe_order substitutes the limit price when no execution average exists.
    # Never use that estimate as settled cost for a price-improved execution.
    if raw.get("tradeQuote") is not None:
        row["cost"] = money(number(raw["tradeQuote"]))
    elif filled and row.get("average") is None:
        row["cost"] = None
    if row.get("cost") is not None:
        cost = number(row["cost"])
        if bool(cost) != bool(filled) or (
            cost > price * filled if row["side"] == "buy" else cost < price * filled
        ):
            raise ValueError("inconsistent XT execution value")
    _fee(row, execution=False)


def confirm(command: Row, row: Row) -> None:
    """Bind a validated lookup to the exact attempted LIMIT."""
    cancel = command["kind"] == "Cancel"
    if (
        row.get("clientOrderId") != command["client_id"]
        or row.get("symbol") != command["symbol"]
        or row["info"]["symbol"].lower() != command["raw_id"].lower()
        or row.get("side") != command["side"]
        or row.get("type") != "limit"
        or number(row["price"]) != number(command["price"])
        or number(row["amount"]) != number(command["amount"])
        or row.get("status") not in (("canceled", "closed") if cancel else ("open", "closed"))
        or cancel
        and row.get("id") != command["external_id"]
    ):
        raise ValueError("unconfirmed XT spot order")


def trade(row: Row, symbol: str, raw_id: str) -> None:
    _scope(row, symbol, raw_id)
    raw = row["info"]
    if (
        raw.get("bizType") != "SPOT"
        or identifier(raw.get("tradeId")) != row.get("id")
        or identifier(raw.get("orderId")) != row.get("order")
        or raw.get("orderType") != "LIMIT"
        or raw.get("orderSide") not in ("BUY", "SELL")
        or raw["orderSide"].lower() != row.get("side")
        or raw.get("side", raw["orderSide"]) != raw["orderSide"]
        or raw.get("type", "LIMIT") != "LIMIT"
        or any(
            k in raw
            for k in ("s", "i", "oi", "t", "p", "q", "v", "b", "execId", "feeCoin", "timestamp")
        )
        or identifier(raw.get("time")) != str(row.get("timestamp"))
        or number(raw.get("price")) != number(row.get("price"))
        or number(raw.get("quantity")) != number(row.get("amount"))
        or number(raw.get("quoteQty")) != number(row.get("cost"))
    ):
        raise ValueError("inconsistent XT execution")
    if raw.get("clientOrderId") is not None:
        # A supplied identity can contradict the proven owner. CCXT does
        # not copy this optional field onto the unified execution.
        row["clientOrderId"] = raw["clientOrderId"]
    _fee(row, execution=True)
