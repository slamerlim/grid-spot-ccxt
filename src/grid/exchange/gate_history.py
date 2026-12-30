"""Dated personal-trade recovery for already bound Gate spot orders."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from grid.live.config import number

_DAY = 86_400
_DEFAULT_MS = 7 * _DAY * 1000
type Row = dict[str, Any]


@dataclass(frozen=True, slots=True)
class OrderWindow:
    order_id: str
    start: int
    end: int

    def params(self) -> dict[str, Any]:
        if (
            not re.fullmatch(r"[1-9][0-9]{0,127}", self.order_id)
            or type(self.start) is not int
            or type(self.end) is not int
            or not 0 < self.start < self.end < 2**63
            or self.end - self.start > 30 * _DAY
        ):
            raise ValueError("invalid Gate order trade window")
        return {"order_id": self.order_id, "from": self.start, "to": self.end}


def missing_trades(
    orders: dict[str, Row], trades: list[Row], known: dict[str, str], now_ms: int
) -> list[tuple[OrderWindow, dict[str, Row]]]:
    # Ask about older terminal orders only. The time filter is on the order
    # end, so an old fill of a recently finished order belongs in the regular
    # window. Open and recently closed shortfalls still fail at the writer.
    older: dict[str, Row] = {}
    for oid in known:
        row = orders[oid]
        updated = row.get("lastTradeTimestamp")
        if (
            row["status"] in ("closed", "canceled")
            and row["filled"] != "0"
            and type(updated) is int
            and 0 < updated < now_ms - _DEFAULT_MS
        ):
            older[oid] = row
    if not older:
        return []
    grouped: dict[str, dict[str, Row]] = {oid: {} for oid in older}
    for row in trades:
        if row["order"] in grouped:
            grouped[row["order"]][row["id"]] = row
    result = []
    for oid, order in older.items():
        prior = grouped[oid]
        if sum(number(t["amount"]) for t in prior.values()) >= number(order["filled"]):
            continue
        raw = order["info"]
        second = number(raw["update_time"]) if "update_time" in raw else None
        updated = order["lastTradeTimestamp"]
        if (
            ("update_time_ms" not in raw and second is None)
            or ("update_time_ms" in raw and number(raw["update_time_ms"]) != updated)
            or second is not None
            and not second * 1000 <= updated < (second + 1) * 1000
            or (order["timestamp"] is not None and not 0 < order["timestamp"] <= updated)
            or order["cost"] is None
        ):
            raise ValueError("unproven Gate terminal time or cost")
        # A terminal update bounds the search. It does not prove when each
        # fill occurred or that Gate retains the order's full history.
        end = updated // 1000 + 1
        result.append((OrderWindow(oid, max(1, end - 30 * _DAY), end), prior))
    return result


def additional_trades(order: Row, prior: dict[str, Row], rows: list[Row]) -> list[Row]:
    by_id = {row["id"]: row for row in rows}
    if (
        len(by_id) != len(rows)
        or any(
            row["order"] != order["id"]
            or row["symbol"] != order["symbol"]
            or row["side"] != order["side"]
            for row in rows
        )
        or any(by_id.get(tid) != trade for tid, trade in prior.items())
        or sum(number(row["amount"]) for row in rows) != number(order["filled"])
        or sum(number(row["cost"]) for row in rows) != number(order["cost"])
    ):
        raise ValueError("incomplete or contradictory Gate order trades")
    return [row for row in rows if row["id"] not in prior]
