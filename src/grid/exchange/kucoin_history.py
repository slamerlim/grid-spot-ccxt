"""Classic KuCoin spot. Open orders use pageNum, HF history uses data.lastId.

The venue limits canceled order history to two days and filled orders and
inactive executions to seven. An exhausted page cannot clear older uncertainty.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from grid.exchange import pagination
from grid.live.config import number

PATHS = {"open": "hf/orders/active/page", "closed": "hf/orders/done", "trades": "hf/fills"}
PENDING_METHODS = {
    "stop-order": "privateGetStopOrder",
    "oco/orders": "privateGetOcoOrders",
}
# Only the paged active endpoint caps pageSize at 50. Both lastId routes allow 100.
OPEN_PAGE_SIZE = 50
# The classic spot list and exact-ID routes use different windows by final status.
TERMINAL_RETENTION_MS = {"canceled": 2 * 86_400_000, "closed": 7 * 86_400_000}
FILL_RETENTION_MS = 7 * 86_400_000


def require_empty_pending(reply: Any) -> None:
    """Accept affirmative empty account-wide inventory from the first page."""
    if type(reply) is dict and reply.keys() == {"code", "data"} and reply["code"] == "200000":
        page = reply["data"]
        if (
            type(page) is dict
            and page.keys() == {"currentPage", "pageSize", "totalNum", "totalPage", "items"}
            and all(
                type(page[k]) is int for k in ("currentPage", "pageSize", "totalNum", "totalPage")
            )
            and page["currentPage"] == page["pageSize"] == 1
            and page["totalNum"] == 0
            and page["totalPage"] in (0, 1)
            and page["items"] == []
        ):
            return
    raise ValueError("unproven empty KuCoin conditional inventory")


def _last_id(value: Any) -> int:
    if type(value) is str and re.fullmatch(r"[1-9][0-9]{0,18}", value):
        value = int(value)
    if type(value) is not int or not 0 < value < 2**63:
        raise ValueError("invalid KuCoin HF cursor")
    return value


def params(stream: str, raw_id: str, cursor: pagination.Cursor | None) -> dict[str, Any]:
    if (
        stream not in PATHS
        or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", raw_id)
        or raw_id in (".", "..")
    ):
        raise ValueError("KuCoin requires a spot symbol")
    if cursor and (
        type(cursor.page) is not int
        or not 2 <= cursor.page <= 1200
        or cursor.timestamp is not None
        or cursor.overlap
    ):
        raise ValueError("invalid KuCoin continuation")
    if stream == "open":
        return dict(symbol=raw_id, pageSize=OPEN_PAGE_SIZE, pageNum=cursor.page if cursor else 1)
    query: dict[str, Any] = dict(symbol=raw_id, limit=pagination.PAGE_SIZE)
    if cursor:
        query["lastId"] = _last_id(cursor.last_id)
    return query


async def request(client: Any, stream: str, params: dict[str, Any]) -> Any:
    if client.id != "kucoin" or client.options.get("uta") or not params.get("symbol"):
        raise ValueError("expected classic KuCoin spot")
    if stream == "open":
        # CCXT 4.5.91 lacks a generated method for the paged replacement.
        # Use its usual request hook, including preflight and rate accounting.
        return await client.request(
            PATHS[stream], ["private"], "GET", dict(params), config={"cost": 2}
        )
    if stream == "closed":
        return await client.privateGetHfOrdersDone(dict(params))
    if stream == "trades":
        return await client.privateGetHfFills(dict(params))
    raise ValueError("invalid KuCoin stream")


def validate_policy(raw: Mapping[str, object]) -> None:
    """Plain GTC limits carry no display or time-based overrides."""
    if any(
        (value := raw.get(key)) is not None and value is not False for key in ("hidden", "iceberg")
    ) or any(
        (value := raw.get(key)) is not None and number(value) != 0
        for key in ("visibleSize", "cancelAfter")
    ):
        raise ValueError("unexpected KuCoin spot execution policy")


def _record(stream: str, item: Any) -> None:
    if (
        not isinstance(item, dict)
        or item.get("tradeType") != "TRADE"
        or number(item.get("tax", "0")) != 0
    ):
        raise ValueError("unsupported KuCoin spot record")
    if stream == "trades":
        # CCXT falls back to the internal id, computes missing costs and
        # guesses the currency. None of those defaults proves settlement.
        if (
            type(item.get("tradeId")) not in (int, str)
            or not re.fullmatch(r"[1-9][0-9]{0,127}", str(item["tradeId"]))
            or not isinstance(item.get("feeCurrency"), str)
            or not item["feeCurrency"]
            or item.get("funds") is None
            or item.get("fee") is None
            or type(item.get("createdAt")) is not int
            or item["createdAt"] <= 0
            or item.get("size") is None
            or item.get("price") is None
        ):
            raise ValueError("incomplete KuCoin spot execution")
        # liquidityRole selects the UTA parser. Other aliases can override
        # the classic timestamp or hide different quantities and proceeds.
        if (
            {"liquidityRole", "executionTime", "dealValue", "ts", "time"}.intersection(item)
            or "amount" in item
            and number(item["amount"]) != number(item["size"])
            or "value" in item
            and number(item["value"]) != number(item["funds"])
            or "dealPrice" in item
            and number(item["dealPrice"]) != number(item["price"])
        ):
            raise ValueError("conflicting KuCoin spot execution")
        return
    validate_policy(item)
    amount = number(item.get("size"))
    filled = number(item.get("dealSize"))
    cost = number(item.get("dealFunds"))
    left = amount - filled
    if (
        not isinstance(item.get("id"), str)
        or not item["id"]
        or item.get("orderId", item["id"]) != item["id"]
        or item.get("clientOrderId", item.get("clientOid")) != item.get("clientOid")
        or item.get("active") is not (stream == "open")
        or "isActive" in item
        or "sizeUnit" in item
        or item.get("cancelExist") is not (stream == "closed" and filled < amount)
        or not 0 <= filled <= amount
        or amount <= 0
        or (stream == "open" and filled == amount)
        or cost < 0
        or (cost == 0) != (filled == 0)
        or (
            "remainSize" in item and number(item["remainSize"]) != (left if stream == "open" else 0)
        )
        or (
            "cancelledSize" in item
            and number(item["cancelledSize"]) != (left if stream == "closed" else 0)
        )
    ):
        raise ValueError("inconsistent KuCoin HF order")


def derived_average(row: dict[str, Any]) -> bool:
    """Only classic HF orders have already proven both native cumulative fields."""
    raw = row["info"]
    if number(raw["dealSize"]) != number(row["filled"]) or number(raw["dealFunds"]) != number(
        row["cost"]
    ):
        raise ValueError("KuCoin HF cumulative mismatch")
    if raw.get("avgDealPrice") is None:
        return True
    if number(raw["avgDealPrice"]) != number(row.get("average") or "0"):
        raise ValueError("KuCoin HF average mismatch")
    return False


def validate_order(row: dict[str, Any], mid: str) -> None:
    """Validate a single HF lookup before a missing terminal or placement can bind."""
    raw = row.get("info")
    if (
        not isinstance(raw, dict)
        or raw.get("symbol") != mid
        or raw.get("id") != row.get("id")
        or raw.get("clientOid") != row.get("clientOrderId")
    ):
        raise ValueError("unexpected KuCoin HF order identity")
    status = "open" if raw.get("active") else "canceled" if raw.get("cancelExist") else "closed"
    if row.get("status") != status:
        raise ValueError("unexpected KuCoin HF order state")
    _record("open" if status == "open" else "closed", raw)


def rows(
    stream: str, reply: Any, page: int, totals: dict[str, int]
) -> tuple[list[Any], bool | None]:
    """Check native boundaries before CCXT can reorder items or invent defaults."""
    size = OPEN_PAGE_SIZE if stream == "open" else pagination.PAGE_SIZE
    if (
        stream not in PATHS
        or type(page) is not int
        or not 1 <= page <= 1200
        or page != totals.get("page", 0) + 1
        or totals.get("finished")
        or not isinstance(reply, dict)
        or reply.get("code") != "200000"
        or not isinstance(data := reply.get("data"), dict)
        or not isinstance(items := data.get("items"), list)
        or len(items) > size
    ):
        raise ValueError("invalid KuCoin HF page")
    for item in items:
        _record(stream, item)
    more: bool | None = None
    if stream == "open":
        total = data.get("totalNum")
        if (
            type(total) is not int
            or any(type(data.get(k)) is not int for k in ("currentPage", "totalPage", "pageSize"))
            or data["currentPage"] != page
            or data["pageSize"] != size
            or not 0 <= total <= pagination.MAX_ORDERS
            or data["totalPage"] != (total + size - 1) // size
            or totals.get("total", total) != total
            or len(items) != min(size, total - (page - 1) * size)
            or "lastId" in data
        ):
            raise ValueError("inconsistent KuCoin open order count")
        more = page < data["totalPage"]
        totals.update(total=total, lastId=page)
    else:
        if any(k in data for k in ("currentPage", "totalPage", "totalNum", "pageSize")):
            raise ValueError("unexpected KuCoin legacy pagination")
        # Even short pages need an empty probe. Neither the hexadecimal
        # order id nor the execution tradeId is an HF continuation.
        if items:
            last = _last_id(data.get("lastId"))
            key = f"id:{last}"
            if key in totals:
                raise ValueError("repeated KuCoin HF cursor")
            totals[key] = 1
            totals["lastId"] = last
    if "hasNext" in data and data["hasNext"] is not (more if stream == "open" else bool(items)):
        raise ValueError("contradictory KuCoin page boundary")
    totals.update(page=page, finished=int(not items or more is False))
    return items, more


def following(
    stream: str, prior: pagination.Cursor | None, totals: dict[str, int]
) -> pagination.Cursor:
    page = prior.page if prior else 1
    if stream not in PATHS or totals.get("page") != page or page >= 1200 or totals.get("finished"):
        raise ValueError("invalid KuCoin page boundary")
    return pagination.Cursor(page + 1, str(totals["lastId"]), None)
