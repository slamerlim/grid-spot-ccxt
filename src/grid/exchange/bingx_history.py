"""Resumable, bounded BingX spot reads for the two routes without pageIndex."""

from __future__ import annotations

import time
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from typing import Any

from grid.exchange.models import token
from grid.exchange.pagination import MAX_ORDERS, MAX_TRADES, Cursor
from grid.live.config import number

# BingX Spot API, Current Open Orders and Query Transaction Details.
# The latter's notes specify 500 even though its parameter table says 1000.
OPEN_LIMIT = 2_000
FILL_LIMIT = 500
WEEK_MS = 7 * 86_400_000
# Invalid dates may silently return only the default 24 hours. Leave room
# inside the rolling seven-day retention for transport and earlier pages.
MAX_AGE_MS = 300_000
LOOKBACK_MS = WEEK_MS - MAX_AGE_MS
type Row = dict[str, Any]
type Key = str | tuple[str, str]
type Pages = Generator[tuple[str, int, int], list[Row], dict[Key, Row]]


def validate_bingx_row(
    row: Row, raw_id: str, currency_code: Callable[[str], str], *, trade: bool
) -> None:
    """Veto conflicting spot evidence that CCXT resolves by field priority."""
    raw = row["info"]
    oid = raw.get("orderId")
    side = row.get("side")
    if (
        raw.get("symbol") != raw_id
        or raw.get("s", raw_id) != raw_id
        or raw.get("marginMode") not in (None, "")
        or raw.get("reduceOnly", False) is not False
        or raw.get("ro", False) is not False
        or any(
            k in raw
            for k in (
                "contract",
                "positionSide",
                "ps",
                "newOrderResponse",
                "orderOpenResponse",
                "mainOrderId",
            )
        )
        or type(oid) not in (str, int)
        or str(oid) != row["order" if trade else "id"]
        or str(raw.get("i", oid)) != str(oid)
        or any(raw[k] not in ("LIMIT", "limit") for k in ("type", "o") if k in raw)
        or any(str(raw[k]).lower() != side for k in ("side", "S") if k in raw)
        or ("isBuyer" in raw and raw["isBuyer"] is not (side == "buy"))
        or (
            not trade and any(raw[k] != raw.get("status") for k in ("X", "orderStatus") if k in raw)
        )
    ):
        raise ValueError("unexpected BingX spot identity or terms")
    # CCXT 4.5.91 omits the client echo on executions. Preserve it for
    # comparison against the owner's existing binding, never for adoption.
    client = row.get("clientOrderId")
    for key in ("clientOrderId", "clientOrderID", "origClientOrderId", "newClientOrderId", "c"):
        value = raw.get(key)
        if value in (None, ""):
            continue
        if trade and client is None:
            client = row["clientOrderId"] = token(value)
        if value != client:
            raise ValueError("conflicting BingX client identity")
    if trade:
        if any(str(raw[k]) != row["id"] for k in ("id", "t", "fillId", "tradeId") if k in raw):
            raise ValueError("conflicting BingX fill identity")
        if any(
            str(raw[k]) != str(row["timestamp"]) for k in ("time", "T", "tradeTime") if k in raw
        ):
            raise ValueError("conflicting BingX fill timestamp")
        if any(number(raw[k]) != number(row["amount"]) for k in ("qty", "amount", "q") if k in raw):
            raise ValueError("conflicting BingX fill quantity")
    prices = ("price", "p", "tradePrice") if trade else ("price", "p")
    if any(number(raw[k]) != number(row["price"]) for k in prices if k in raw):
        raise ValueError("conflicting BingX price")
    amounts = {number(raw[k]) for k in ("fee", "commission", "n") if k in raw}
    currencies = {
        currency_code(token(raw[k]))
        for k in ("feeAsset", "commissionAsset", "N", "currency")
        if k in raw
    }
    if len(amounts) > 1 or len(currencies) > 1:
        raise ValueError("conflicting BingX commission")
    if trade or amounts:
        fee = row.get("fee")
        if not amounts or not currencies or not isinstance(fee, dict):
            raise ValueError("missing BingX commission evidence")
        signed = amounts.pop()
        # Spot myTrades reports a debit as a negative commission. CCXT uses
        # abs and cannot establish the meaning of a positive native amount.
        if trade and signed > 0:
            raise ValueError("unproven BingX commission direction")
        if fee.get("currency") not in currencies or number(fee.get("cost")) != abs(signed):
            raise ValueError("inconsistent BingX commission amount or currency")


@dataclass(frozen=True, kw_only=True)
class FillWindow(Cursor):
    start_ms: int
    start_ns: int = field(default_factory=time.monotonic_ns)

    def check_age(self) -> None:
        if type(self.start_ns) is not int or not (
            0 <= time.monotonic_ns() - self.start_ns < MAX_AGE_MS * 1_000_000
        ):
            raise ValueError("expired BingX fill window")

    def params(self, venue: str, stream: str) -> dict[str, Any]:
        end = self.timestamp
        if (
            (venue, stream) != ("bingx", "trades")
            or self.overlap
            or self.last_id
            or type(self.page) is not int
            or not 1 <= self.page <= 100_000
            or type(self.start_ms) is not int
            or type(end) is not int
            or not 1 <= self.start_ms <= end < 2**63
            or end - self.start_ms >= LOOKBACK_MS
        ):
            raise ValueError("invalid BingX fill window")
        self.check_age()
        return {"startTime": self.start_ms, "endTime": end}


class BingXHistory:
    """Stage a fixed recent fill range or a complete active-order list.

    The owner supplies exactly one parsed page per advance. Only unsaturated
    leaves contribute results. Every row of a saturated parent must reappear
    unchanged, including orders returned by a later symbol-scoped query.
    """

    def __init__(
        self,
        stream: str,
        roster: dict[str, tuple[str, str]],
        raw_id: str,
        *,
        now_ms: int | None = None,
        start_ns: int | None = None,
    ) -> None:
        if stream not in ("open", "trades") or not roster or (raw_id and raw_id not in roster):
            raise ValueError("invalid BingX history scope")
        self._fills = stream == "trades"
        self._symbols = {s: mid for s, mid in roster.values()}
        self._limit = FILL_LIMIT if self._fills else OPEN_LIMIT
        self._seen: set[Key] = set()
        end = time.time_ns() // 1_000_000 if now_ms is None else now_ms
        if type(end) is not int or not 1 <= end < 2**63:
            raise ValueError("invalid BingX history time")
        self._start_ns = time.monotonic_ns() if start_ns is None else start_ns
        self._pages = self._read(raw_id, max(1, end - LOOKBACK_MS + 1), end)
        self._page = 0
        self._request(*next(self._pages))

    def _request(self, raw_id: str, start: int, end: int) -> None:
        self._page += 1
        self.raw_id = raw_id
        self.window = (
            FillWindow(self._page, "", end, start_ms=start, start_ns=self._start_ns)
            if self._fills
            else None
        )

    def accept(self, page: list[Row]) -> list[Row] | None:
        if self.window:
            self.window.check_age()
        try:
            self._request(*self._pages.send(page))
        except StopIteration as result:
            if result.value is None:
                raise ValueError("finished BingX history read") from None
            return list(result.value.values())
        return None

    def _read(self, raw_id: str, start: int, end: int, *, bisect: bool = False) -> Pages:
        page = yield raw_id, start, end
        if len(page) > self._limit:
            raise ValueError("oversized BingX history page")
        observed: dict[Key, Row] = {}
        for row in page:
            identifier = token(row["id"])
            key = (row["symbol"], identifier) if self._fills else identifier
            mid = self._symbols.get(row["symbol"])
            if key in observed or not mid or (raw_id and raw_id != mid):
                raise ValueError("repeated or unscoped BingX history row")
            if self._fills:
                stamp = row.get("timestamp")
                if type(stamp) is not int or not start <= stamp <= end:
                    raise ValueError("BingX fill outside requested window")
            observed[key] = row
        self._seen.update(observed)
        if len(self._seen) > (MAX_TRADES if self._fills else MAX_ORDERS):
            raise ValueError("excessive BingX account history")
        if len(page) < self._limit:
            return observed

        # Inclusive bounds deliberately overlap. Equal timestamps are common
        # across pairs. Neither array order nor trade IDs define chronology.
        stamps = sorted(r["timestamp"] for r in page) if self._fills else []
        if stamps and end - start > 1 and stamps[0] != stamps[-1]:
            # Split a burst at an observed execution first. Force a midpoint
            # on alternate levels so skewed times cannot grow the stack.
            pivot = (start + end) // 2
            if not bisect and start < stamps[FILL_LIMIT // 2] < end:
                pivot = stamps[FILL_LIMIT // 2]
            rows = yield from self._read(raw_id, start, pivot, bisect=not bisect)
            later = yield from self._read(raw_id, pivot, end, bisect=not bisect)
            boundary = {k: r for k, r in rows.items() if r["timestamp"] == pivot}
            if boundary != {k: r for k, r in later.items() if r["timestamp"] == pivot} or (
                rows.keys() & later.keys() != boundary.keys()
            ):
                raise ValueError("inconsistent BingX fill boundary")
            rows.update(later)
        else:
            if raw_id or len(self._symbols) == 1:
                raise ValueError("saturated BingX symbol history")
            rows = {}
            for mid in self._symbols.values():
                scoped = yield from self._read(mid, start, end)
                if rows.keys() & scoped.keys():
                    raise ValueError("repeated BingX account identity")
                rows.update(scoped)
        if any(rows.get(k) != r for k, r in observed.items()):
            raise ValueError("missing or changed BingX history anchor")
        return rows
