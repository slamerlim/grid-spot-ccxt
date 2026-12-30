"""Public price bands omitted from pinned unified CCXT order books."""

from __future__ import annotations

import re
from typing import Any

from grid.exchange.models import Failure, ReadError
from grid.live.config import number

KUCOIN_TICKERS = "https://api.kucoin.com/api/ua/v2/market/ticker?tradeType=SPOT"
OKX_INDEX = "https://www.okx.com/api/v5/market/index-tickers?instId=USDT-USD"
OKX_LIMITS = "https://www.okx.com/api/v5/public/price-limit?instId="
type Row = dict[str, Any]


def _band(kind: str, stamp: int, buy: Any, sell: Any) -> Row:
    if not all(
        isinstance(v, str) and re.fullmatch(r"[0-9]{1,48}(?:\.[0-9]{1,48})?", v)
        for v in (buy, sell)
    ) or not 0 < number(sell) <= number(buy):
        raise ReadError(Failure.MALFORMED)
    return dict(kind=kind, timestamp=stamp, buy_max=buy, sell_min=sell)


def okx_band(message: Any, raw_id: str, *, ws: bool) -> Row:
    index = raw_id == "USDT-USD"
    if (
        not isinstance(message, dict)
        or "event" in message
        or message.get("code", "0") != "0"
        or (
            message.get("arg")
            != {"channel": "index-tickers" if index else "price-limit", "instId": raw_id}
            if ws
            else message.get("code") != "0"
        )
    ):
        raise ReadError(Failure.MALFORMED)
    data = message.get("data")
    if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
        raise ReadError(Failure.MALFORMED)
    row = data[0]
    if (
        row.get("instId") != raw_id
        or not isinstance(row.get("ts"), str)
        or not re.fullmatch("[0-9]{13}", row["ts"])
    ):
        raise ReadError(Failure.MALFORMED)
    if index:
        price = row.get("idxPx")
        if (
            not isinstance(price, str)
            or not re.fullmatch(r"[0-9]{1,48}(?:\.[0-9]{1,48})?", price)
            or number(price) <= 0
        ):
            raise ReadError(Failure.MALFORMED)
        return dict(timestamp=int(row["ts"]), usd_per_usdt=price)
    if row.get("instType", "SPOT") != "SPOT" or row.get("enabled") is not True:
        raise ReadError(Failure.MALFORMED)
    return _band("okx_spot_limits", int(row["ts"]), row.get("buyLmt"), row.get("sellLmt"))


def kucoin_bands(message: Any, ids: set[str]) -> dict[str, Row]:
    data = message.get("data") if isinstance(message, dict) else None
    if (
        not isinstance(data, dict)
        or message.get("code") != "200000"
        or data.get("tradeType") != "SPOT"
        or type(data.get("ts")) is not int
        or not 10**18 <= data["ts"] < 10**19
        or not isinstance(data.get("list"), list)
        or not 1 <= len(data["list"]) <= 10000
    ):
        raise ReadError(Failure.MALFORMED)
    stamp = data["ts"] // 1_000_000
    result: dict[str, Row] = {}
    seen: set[str] = set()
    for row in data["list"]:
        key = row.get("symbol") if isinstance(row, dict) else None
        if not isinstance(key, str) or key not in ids:
            continue
        if key in seen:
            result.pop(key, None)  # Duplicate identity invalidates only that pair.
            continue
        seen.add(key)
        try:
            result[key] = _band(
                "kucoin_spot_limits", stamp, row.get("buyLimit"), row.get("sellLimit")
            )
        except ReadError:
            continue
    return result
