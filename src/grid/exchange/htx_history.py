"""HTX spot order progress, execution fee finality and 48-hour history.

Both HTX order lists default to 48 hours, with API cancellations retained
for only two hours. Absence never settles a known order. HistoryRead still
looks up missing terminal IDs, and executions still come from matchresults.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from grid.exchange.pagination import Cursor
from grid.live.config import number

LIMIT = 1000
# The account-wide history and by-ID order routes expire API cancellations.
CANCEL_RETENTION_MS = 2 * 60 * 60 * 1000
type Row = dict[str, Any]


def missing_matches(
    orders: dict[str, Row], trades: list[Row], known: dict[str, str]
) -> list[tuple[str, dict[str, Row]]]:
    """The ordinary symbol window may be shorter than a working order's lifetime."""
    grouped: dict[str, dict[str, Row]] = defaultdict(dict)
    for row in trades:
        grouped[row["order"]][row["id"]] = row
    pending = []
    for oid in known:
        order = orders[oid]  # Active list, closed history or exact order lookup.
        prior = grouped.get(oid, {})
        if not prior and order["filled"] == "0":
            continue
        quantity = sum(number(t["amount"]) for t in prior.values())
        filled = number(order["filled"])
        if quantity > filled:
            raise ValueError("excess HTX executions")
        if quantity < filled:
            pending.append((oid, prior))
        elif sum(number(t["cost"]) for t in prior.values()) != number(order["cost"]):
            raise ValueError("inconsistent HTX execution cost")
    return pending


def remember_match(seen: set[tuple[str, str | int]], row: Row) -> None:
    # Validated CCXT trade IDs are strings and native record IDs are
    # integers. They can have the same digits and must remain distinct.
    trade = (row["symbol"], row["id"])
    record = (row["symbol"], row["info"]["id"])
    if trade in seen:
        raise ValueError("reused HTX trade identity")
    if record in seen:
        raise ValueError("reused HTX match record")
    seen.update((trade, record))


def additional_matches(
    order: Row, prior: dict[str, Row], matches: list[Row], seen: set[tuple[str, str | int]]
) -> list[Row]:
    """A supplement must independently cover the whole order, including the overlap."""
    by_id = {t["id"]: t for t in matches}
    if (
        len(matches) != len(by_id)
        or any(
            t["order"] != order["id"]
            or t["symbol"] != order["symbol"]
            or t["side"] != order["side"]
            for t in matches
        )
        or any(by_id.get(k) != t for k, t in prior.items())
        or sum(number(t["amount"]) for t in matches) != number(order["filled"])
        or sum(number(t["cost"]) for t in matches) != number(order["cost"])
    ):
        raise ValueError("incomplete or contradictory HTX order matches")
    extra = []
    for tid, row in by_id.items():
        if tid in prior:
            continue
        remember_match(seen, row)
        extra.append(row)
    return extra


def validate_order(row: dict[str, Any]) -> None:
    """Check native facts CCXT normalizes away on full, scoped and ID reads."""
    order = row["info"]
    native_id = order.get("id")
    client_id = order.get("client-order-id")
    # The shared spot and derivatives parser prefers algo_id and client_order_id.
    if (
        type(native_id) not in (int, str)
        or str(native_id) != row["id"]
        or order.get("algo_id") not in (None, "")
        or any(
            str(order[key]) != row["id"]
            for key in ("order_id_str", "order-id", "order_id")
            if order.get(key) not in (None, "")
        )
        or client_id is not None
        and not isinstance(client_id, str)
        or (client_id or None) != (row.get("clientOrderId") or None)
        or order.get("client_order_id") not in (None, "", client_id)
        or order.get("algo_client_order_id") not in (None, "")
    ):
        raise ValueError("conflicting HTX order identity")
    # CCXT accepts two spellings and collapses both cancellation states.
    for term in ("amount", "cash-amount", "fees"):
        old, new = "field-" + term, "filled-" + term
        if old in order and new in order and number(order[old]) != number(order[new]):
            raise ValueError("conflicting HTX order fields")
    amount = number(order.get("amount"))
    filled = number(order.get("filled-amount", order.get("field-amount")))
    cost = number(order.get("filled-cash-amount", order.get("field-cash-amount")))
    if row["status"] == "open":
        states = ("partial-filled",) if filled else ("submitted", "created")
    elif row["status"] == "closed":
        states = ("filled",)
    elif row["status"] == "canceled":
        states = ("partial-canceled",) if filled else ("canceled",)
    else:
        raise ValueError("unexpected HTX order state")
    if (
        order.get("source") != "spot-api"
        or order.get("type") not in ("buy-limit", "sell-limit")
        or order.get("state") not in states
        or not 0 <= filled <= amount
        or amount <= 0
        or (filled == amount) != (row["status"] == "closed")
        or cost < 0
        or (cost == 0) != (filled == 0)
        or amount != number(row["amount"])
        or filled != number(row["filled"])
        or cost != number(row["cost"])
        or (
            order.get("trade_avg_price") is not None
            and number(order["trade_avg_price"]) != number(row.get("average") or "0")
        )
    ):
        raise ValueError("inconsistent HTX order")


def validate_match(trade: dict[str, Any]) -> None:
    """Keep private spot matches distinct from CCXT's contract and public trades."""
    # id is the pagination cursor. CCXT otherwise uses it as a missing
    # trade-id, or lets a contract trade_id or hyphenated id override it.
    for key in ("id", "trade-id", "order-id", "created-at"):
        value = trade.get(key)
        if type(value) is not int or not 0 < value < 2**63:
            raise ValueError("invalid HTX match identity or timestamp")
    if (
        not _OTHER_TRADE_FIELDS.isdisjoint(trade)
        or trade.get("type") not in ("buy-limit", "sell-limit")
        or number(trade.get("filled-amount")) <= 0
        or number(trade.get("price")) <= 0
    ):
        raise ValueError("unexpected HTX match fields")
    # CCXT can report only one fee here. It ignores a deduction when the
    # ordinary fee is nonzero and does not inspect settlement status.
    points = number(trade.get("filled-points", "0"))
    fee = number(trade.get("filled-fees"))
    if (
        trade.get("fee-deduct-state", "done") != "done"
        or points < 0
        or not points
        and not trade.get("fee-currency")
        or points
        and ("fee-deduct-state" not in trade or not trade.get("fee-deduct-currency") or fee != 0)
    ):
        raise ValueError("unsettled or conflicting HTX fee deduction")


# HTX's pinned parser handles spot, public and derivative trades together.
# None of these alternate fields belongs in a private spot match.
_OTHER_TRADE_FIELDS = frozenset(
    [
        "trade_id",
        "order_id",
        "order_id_str",
        "account_id",
        "trade_volume",
        "trade_turnover",
        "trade_price",
        "trade_fee",
        "fee_asset",
        "fee_currency",
        "fee",
        "amount",
        "direction",
        "side",
        "ts",
        "created_at",
        "create_date",
        "created_time",
    ]
)


def params(cursor: Cursor | None) -> dict[str, Any]:
    query: dict[str, Any] = {"direct": "next", "size": LIMIT}
    if cursor is not None:
        if (
            not 2 <= cursor.page <= 1200
            or type(cursor.timestamp) is not int
            or not 0 < cursor.timestamp < 2**63
        ):
            raise ValueError("invalid HTX history cursor")
        # HTX supplies the next inclusive endpoint. Never subtract one or
        # derive it from an order ID or a potentially tied creation time.
        query["end-time"] = cursor.timestamp
    return query


def rows(reply: Any, cursor: Cursor | None, totals: dict[str, int]) -> tuple[list[Any], bool]:
    if (
        not isinstance(reply, dict)
        or reply.keys() - {"status", "data", "next-time"}
        or reply.get("status") != "ok"
        or not isinstance(reply.get("data"), list)
        or len(reply["data"]) > LIMIT
        or cursor is not None
        and not reply["data"]
    ):
        raise ValueError("invalid HTX history page")
    # Only this route documents a continuation flag. A short page alone
    # cannot close an open-order or execution listing on the other routes.
    if "next-time" not in reply:
        return reply["data"], False
    marker = reply["next-time"]
    if (
        not reply["data"]
        or type(marker) is not int
        or not 0 < marker < 2**63
        or cursor is not None
        and (cursor.timestamp is None or marker >= cursor.timestamp)
    ):
        raise ValueError("nonadvancing HTX history")
    totals["next-time"] = marker
    return reply["data"], True


def following(cursor: Cursor | None, totals: dict[str, int]) -> Cursor:
    marker = totals.pop("next-time")
    return Cursor(2 if cursor is None else cursor.page + 1, str(marker), marker)
