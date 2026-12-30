"""Bounded continuation parameters for the pinned spot methods.

Only the venue adapter chooses a cursor. A repeated boundary, missing source
identity or ambiguous time window cannot be treated as end of history.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from grid.exchange.models import token

PAGE_SIZE = 100
MAX_ORDERS = 20_000
MAX_TRADES = 100_000


def active_list(venue: str, stream: str) -> bool:
    """These open-order lists have no documented continuation. Never slice in CCXT."""
    return stream == "open" and venue in {"bitfinex", "bingx", "xt"}


def native_limit(venue: str, stream: str) -> int:
    # Keep the older unified per-symbol path at PAGE_SIZE. The native page
    # validator and the request builder must agree on the same window.
    if venue == "htx" and stream in ("open", "trades"):
        return 500
    if venue == "bitfinex" and stream != "open":
        # Trades and order history have different documented maxima.
        return 10_000 if stream == "trades" else 2_500
    return PAGE_SIZE


def page_count(venue: str, stream: str, reply: Any, page: int, *, limit: int = PAGE_SIZE) -> int:
    """Check envelope and cardinality before CCXT can default to [] or trim rows.

    Only CCXT interprets the order and execution fields. A missing collection
    or discarded row is not evidence of an empty account or end of history.
    """
    rows = reply
    if venue == "gate" and stream == "open":
        if not isinstance(rows, list) or len(rows) > 1:
            raise ValueError("unexpected symbol groups")
        if rows:
            rows = rows[0].get("orders") if isinstance(rows[0], dict) else None
    elif venue not in {"bitfinex", "gate"}:
        if not isinstance(reply, dict):
            raise ValueError("missing account envelope")
        rows = reply.get("result" if venue == "xt" else "data")
        if venue == "bingx":
            if not isinstance(rows, dict):
                raise ValueError("missing spot account data")
            rows = rows.get("fills") if stream == "trades" else rows.get("orders", rows.get("list"))
        elif venue == "kucoin" or venue == "xt" and stream != "open":
            if not isinstance(rows, dict):
                raise ValueError("missing paged account data")
            if venue == "kucoin" and "currentPage" in rows and rows["currentPage"] != page:
                raise ValueError("unexpected account page")
            if not rows.get("items") and (rows.get("hasNext") or rows.get("totalPage", 0) >= page):
                raise ValueError("missing account page")
            rows = rows.get("items")
    limit = MAX_ORDERS if active_list(venue, stream) else limit
    if not isinstance(rows, list) or len(rows) > limit:
        raise ValueError("missing or oversized account page")
    return len(rows)


@dataclass(frozen=True)
class Cursor:
    page: int
    last_id: str
    timestamp: int | None
    overlap: bool = False

    def params(self, venue: str, stream: str) -> dict[str, Any]:
        if stream not in ("open", "closed", "trades") or not 2 <= self.page <= 1200:
            raise ValueError("invalid continuation")
        if venue == "okx":
            return {"after": self.last_id}
        if venue == "htx":
            return {"from": self.last_id, "direct": "next"}
        if venue == "gate":
            return {"page": self.page}
        if venue == "kucoin":
            return {"currentPage": self.page}
        if venue == "bingx":
            return {"pageIndex": self.page}
        if venue == "xt":
            return {"fromId": self.last_id}
        if venue == "bitfinex" and self.timestamp is not None and self.timestamp > 1:
            return {"end": self.timestamp if self.overlap else self.timestamp - 1}
        raise ValueError("unproven spot continuation")


def bitfinex_stamp(stream: str, row: dict[str, Any]) -> int:
    # CCXT 4.5.91 reports MTS_UPDATE for orders. The Bitfinex history
    # endpoint filters on MTS_CREATE. Keep the parser output unchanged.
    stamp = row.get("timestamp")
    if type(stamp) is not int or stamp <= 0:
        raise ValueError("no safe history timestamp")
    if stream == "closed":
        raw = row.get("info")
        if (
            not isinstance(raw, list)
            or len(raw) < 6
            or type(raw[4]) is not int
            or not 0 < raw[4] <= stamp
            or raw[5] != stamp
        ):
            raise ValueError("invalid Bitfinex order timestamps")
        return int(raw[4])
    return stamp


def following(
    venue: str,
    stream: str,
    rows: list[dict[str, Any]],
    prior: Cursor | None,
    *,
    invented: bool = False,
    page_size: int = PAGE_SIZE,
) -> Cursor:
    if not rows or len(rows) > page_size:
        raise ValueError("invalid page length")
    if not invented and active_list(venue, stream):
        raise ValueError("active order list has no continuation")
    end = rows[-1]
    raw = end.get("info")
    key = end["id"]
    if stream == "trades" and venue in ("okx", "htx") and not invented:
        if not isinstance(raw, dict):
            raise ValueError("missing exchange trade cursor")
        key = raw["billId" if venue == "okx" else "id"]
        if venue == "htx" and type(key) is int and key > 0:
            key = str(key)
    if venue == "okx" and not invented:
        # Unified CCXT pages may be re-sorted chronologically. OKX "after"
        # advances toward older IDs, not the last item in the Python list.
        ids = [token(r["info"]["billId"] if stream == "trades" else r["id"]) for r in rows]
        if not all(i.isdigit() for i in ids) or (
            prior and max(map(int, ids)) >= int(prior.last_id)
        ):
            raise ValueError("regressing account cursor")
        key = min(ids, key=int)
    if venue == "htx" and stream == "open" and not invented:
        # HTX openOrders direct=next descends from the previous order ID.
        # Never impose this numeric ordering on nonsequential match IDs.
        boundary = int(prior.last_id) if prior else 2**63
        for row in rows:
            oid = token(row["id"])
            if not oid.isdigit() or oid.startswith("0") or int(oid) >= boundary:
                raise ValueError("regressing HTX open order cursor")
    stamp = end.get("timestamp")
    if invented and stamp is None:
        stamp = end.get("active_ms")
    if type(stamp) is not int:
        stamp = None
    if venue == "bitfinex" and not invented:
        stamps = [bitfinex_stamp(stream, r) for r in rows]
        stamp = min(stamps)
        key = rows[stamps.index(stamp)]["id"]
        # A full time-based page can split a millisecond. Read the
        # boundary inclusively once and insist on the exact anchor.
        if prior and prior.overlap and stamp == prior.timestamp and len(rows) < page_size:
            return Cursor(prior.page + 1, prior.last_id, stamp)
        # A short account page can contain simultaneous events in different
        # pairs. No pair has an ambiguous sequence in that case. A full page
        # still needs one unambiguous overlap anchor at the boundary.
        at_end = [r for r, t in zip(rows, stamps, strict=True) if t == stamp]
        if (
            (
                len(at_end) > 1
                and (
                    len(rows) == page_size or len({r.get("symbol") for r in at_end}) != len(at_end)
                )
            )
            or prior
            and prior.timestamp is not None
            and (stamp >= prior.timestamp or (not prior.overlap and max(stamps) >= prior.timestamp))
        ):
            raise ValueError("ambiguous history boundary")
        return Cursor(
            2 if prior is None else prior.page + 1, token(key), stamp, len(rows) == page_size
        )
    cursor = Cursor(2 if prior is None else prior.page + 1, token(key), stamp)
    if prior and cursor.last_id == prior.last_id:
        raise ValueError("repeated page")
    return cursor


def account_rows(
    venue: str,
    stream: str,
    reply: Any,
    page: int,
    totals: dict[str, int],
    *,
    scoped: bool,
    bingx_recovery: bool = False,
) -> tuple[list[Any], bool | None]:
    """Get native page rows before the SDK can reorder, drop or cap them."""
    if venue == "kucoin":
        from grid.exchange.kucoin_history import rows as hf_rows

        if not scoped:
            raise ValueError("KuCoin HF history requires a symbol")
        return hf_rows(stream, reply, page, totals)
    if venue == "gate" and stream == "open":
        if scoped:
            if not isinstance(reply, list) or len(reply) > PAGE_SIZE:
                raise ValueError("invalid Gate open orders")
            return reply, None
        # Gate pages each pair separately, returning all groups at once.
        if not isinstance(reply, list) or len(reply) > MAX_ORDERS:
            raise ValueError("invalid Gate groups")
        offset = (page - 1) * PAGE_SIZE
        due = {mid for mid, n in totals.items() if n > offset}
        rows: list[Any] = []
        seen: set[str] = set()
        for group in reply:
            mid = token(group["currency_pair"])
            size = group["total"]
            orders = group["orders"]
            if (
                mid in seen
                or type(size) is not int
                or not 0 <= size <= MAX_ORDERS
                or (page > 1 and totals.get(mid) != size)
                or not isinstance(orders, list)
                or len(orders) != min(PAGE_SIZE, max(0, size - offset))
                or any(order["currency_pair"] != mid for order in orders)
            ):
                raise ValueError("inconsistent Gate group")
            seen.add(mid)
            totals[mid] = size
            rows.extend(orders)
        if not due <= seen or sum(totals.values()) > MAX_ORDERS:
            raise ValueError("missing or oversized Gate group")
        return rows, None
    limit = native_limit(venue, stream)
    if bingx_recovery and venue == "bingx" and stream == "trades":
        from grid.exchange.bingx_history import FILL_LIMIT

        limit = FILL_LIMIT
    count = page_count(venue, stream, reply, page, limit=limit)
    more: bool | None = None
    if venue in ("gate", "bitfinex"):
        rows = reply
    elif venue == "xt":
        result = reply["result"]
        if stream != "open":
            if any(type(result[k]) is not bool for k in ("hasPrev", "hasNext") if k in result):
                raise ValueError("invalid XT pagination flag")
            if page == 1 and result.get("hasPrev"):
                raise ValueError("missing first XT account page")
            more = result.get("hasNext")
        rows = result if stream == "open" else result["items"]
    elif venue == "bingx":
        data = reply["data"]
        if stream == "trades":
            rows = data["fills"]
            if count >= PAGE_SIZE and not bingx_recovery:
                raise ValueError("saturated BingX fill window")
        else:
            rows = data.get("orders", data.get("list"))
            if stream == "open" and count >= 2000 and not bingx_recovery:
                raise ValueError("saturated BingX open orders")
    else:
        rows = reply["data"]
    if not isinstance(rows, list) or len(rows) != count:
        raise ValueError("invalid spot collection")
    return rows, more
