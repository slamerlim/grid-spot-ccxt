"""Public spot LIMIT constraints omitted or merged by CCXT's unified catalogue.

https://www.gate.com/docs/developers/apiv4/en/spot/
https://www.gate.com/help/trade/trade/17244/about-spot-trading
https://huobiapi.github.io/docs/spot/v1/en/
https://www.kucoin.com/docs-new/rest/spot-trading/market-data/get-all-symbols
https://www.kucoin.com/docs-new/rest/spot-trading/orders/add-order
https://www.kucoin.com/docs-new/v2/rest/ua/get-ticker
"""

from fractions import Fraction
from typing import Any

from grid.exchange.models import MarketObservation
from grid.live.config import money, number, rounded
from grid.live.runtime import require
from grid.live.spot_limits import limit_number

type Row = dict[str, Any]

# Only complete legacy shapes can omit all modern protection metadata. A
# partial current response must not be reclassified as a compact observation.
_COMPACT = {
    "gate": {
        "id",
        "base",
        "quote",
        "fee",
        "precision",
        "amount_precision",
        "trade_status",
        "min_base_amount",
        "min_quote_amount",
    },
    "htx": {
        "symbol",
        "base-currency",
        "quote-currency",
        "price-precision",
        "amount-precision",
        "state",
        "api-trading",
        "min-order-amt",
        "limit-order-min-order-amt",
        "min-order-value",
    },
    "kucoin": {
        "symbol",
        "name",
        "baseCurrency",
        "quoteCurrency",
        "baseMinSize",
        "baseMaxSize",
        "quoteMinSize",
        "quoteMaxSize",
        "baseIncrement",
        "quoteIncrement",
        "priceIncrement",
        "enableTrading",
        "isMarginEnabled",
    },
}


def _positive(value: Any) -> Fraction:
    parsed = limit_number(value, "missing or invalid LIMIT decimal")
    require(parsed > 0, "nonpositive LIMIT decimal")
    return parsed


def _tighten(rules: Row, field: str, value: Any) -> None:
    if value is None:
        return
    bound = _positive(value)
    if field in rules:
        current = number(rules[field])
        stricter = max if field.startswith("min_") else min
        if stricter(current, bound) == current:
            return
    rules[field] = money(bound)


def _precision(rules: Row, price: Any, amount: Any) -> None:
    for key, digits in (("price_tick", price), ("amount_tick", amount)):
        require(
            type(digits) is int and 0 <= digits <= 32 and number(rules.get(key)) * 10**digits == 1,
            "conflicting spot LIMIT precision",
        )


def _gate(obs: MarketObservation, info: Row, rules: Row, at: int) -> Row:
    # A compact invented market can carry only protection ratios. Such IDs
    # cannot be real Gate pairs, whose raw name includes the underscore.
    if info.keys() == {"up_rate", "down_rate"} and obs.raw_id == obs.base_id + "USDT":
        _positive(info["up_rate"])
        require(_positive(info["down_rate"]) < 1, "invalid Gate price protection")
        return {}
    require(
        info.get("id") == obs.raw_id == f"{obs.base_id}_USDT"
        and info.get("base") == obs.base_id
        and info.get("quote") == obs.quote_id == "USDT"
        and info.get("trade_status") == "tradable",
        "unverified two-sided Gate spot status",
    )
    compact = info.keys() == _COMPACT[obs.venue]
    if not compact:
        require(
            info.get("type") == "normal"
            and info.get("trade_bases") in (None, [])
            and info.get("trade_quotes") in (None, []),
            "unsupported Gate pair",
        )
        for side in ("buy_start", "sell_start"):
            stamp = info.get(side)
            require(type(stamp) is int and 0 <= stamp * 1000 <= at, "unverified Gate trading start")
        # A grid may outlive a scheduled delisting. An ST tag alone is not a trading halt.
        stop = info.get("delisting_time", 0)
        require(type(stop) is int and stop == 0, "Gate delisting scheduled")
    _precision(rules, info.get("precision"), info.get("amount_precision"))
    missing = []
    for unit, term in (("base", "amount"), ("quote", "cost")):
        for side in ("min", "max"):
            native, field = f"{side}_{unit}_amount", f"{side}_{term}"
            if native not in info:
                if side == "max":
                    missing.append(field)
            elif info[native] is not None:  # Only explicit null documents no limit.
                _tighten(rules, field, info[native])
    # Older compact catalogues lack the whole opening and protection group.
    if compact:
        return {"missing_limits": [*missing, "gate_2m_trade_average"]}
    _positive(info.get("up_rate"))
    require(_positive(info.get("down_rate")) < 1, "invalid Gate price protection")
    return {"missing_limits": missing} if missing else {}


def _htx(obs: MarketObservation, info: Row, rules: Row) -> Row:
    require(info.get("api-trading") == "enabled", "unverified HTX spot API status")
    if (
        info.keys()
        == {
            "api-trading",
            "limit-order-max-buy-amt",
            "limit-order-max-sell-amt",
            "buy-limit-must-less-than",
            "sell-limit-must-greater-than",
        }
        and obs.raw_id == obs.base_id + "USDT"
    ):
        return {}
    require(
        info.get("symbol") == obs.raw_id == f"{obs.base_id}usdt"
        and info.get("base-currency") == obs.base_id
        and info.get("quote-currency") == obs.quote_id == "usdt"
        and info.get("state") == "online"
        and info.get("castate") is None
        and info.get("ca-state") is None,
        "unverified HTX continuous trading",
    )
    _precision(rules, info.get("price-precision"), info.get("amount-precision"))
    _tighten(rules, "min_amount", info.get("limit-order-min-order-amt"))
    _tighten(rules, "min_cost", info.get("min-order-value"))
    if info.keys() == _COMPACT[obs.venue]:
        return {"missing_limits": ["max_amount", "htx_limit_reference"]}
    require(
        _positive(info.get("buy-limit-must-less-than")) >= 1
        and _positive(info.get("sell-limit-must-greater-than")) <= 1,
        "invalid HTX price protection",
    )
    # max-order-value is the USDT ceiling. buy-market-max-order-value and
    # sell-market-max-order-amt refer to different order types.
    _tighten(rules, "max_cost", info.get("max-order-value"))
    # A one-sided ceiling must not restrict the opposite side. A general
    # LIMIT ceiling, when supplied, applies to both sides.
    general = info.get("limit-order-max-order-amt")
    sell_caps = [
        _positive(value)
        for value in (general, info.get("limit-order-max-sell-amt"))
        if value is not None
    ]
    if obs.sell_amount.maximum is not None:
        sell_caps.append(Fraction(obs.sell_amount.maximum))
    if "max_amount" in rules:
        current = number(rules["max_amount"])
        if obs.buy_amount.maximum is None or current < obs.buy_amount.maximum:
            sell_caps.append(current)
    _tighten(rules, "max_amount", general)
    _tighten(rules, "max_amount", info.get("limit-order-max-buy-amt"))
    buy = number(rules.get("max_amount", "0"))
    sell = min(sell_caps, default=Fraction(0))
    if sell:
        tick = number(rules["amount_tick"])
        require(
            rounded(max(tick, number(rules.get("min_amount", "0"))), tick, up=True) <= sell,
            "HTX sell ceiling below minimum",
        )
    return (
        {"sell_max_amount": money(sell)} if obs.buy_amount != obs.sell_amount or buy != sell else {}
    )


def _kucoin(obs: MarketObservation, info: Row, rules: Row, at: int) -> Row:
    require(
        info.get("symbol") == obs.raw_id == f"{obs.base_id}-USDT"
        and info.get("baseCurrency") == obs.base_id
        and info.get("quoteCurrency") == obs.quote_id == "USDT"
        and info.get("enableTrading") is True,
        "unverified KuCoin spot status",
    )
    compact = info.keys() == _COMPACT[obs.venue]
    if not compact:
        start = info.get("tradingStartTime")
        require(
            info.get("callauctionIsEnabled") is False
            and "tradingStartTime" in info
            and (start is None or (type(start) is int and 0 < start <= at)),
            "unverified KuCoin continuous trading",
        )
    # LIMIT orders specify size and price. quoteIncrement concerns funds.
    _positive(info.get("quoteIncrement"))
    require(
        _positive(info.get("baseIncrement")) == number(rules.get("amount_tick"))
        and _positive(info.get("priceIncrement")) == number(rules.get("price_tick")),
        "conflicting KuCoin spot precision",
    )
    for name, field in (("base", "amount"), ("quote", "cost")):
        _tighten(rules, "min_" + field, info.get(name + "MinSize"))
        _tighten(rules, "max_" + field, info.get(name + "MaxSize"))
    if compact:
        return {"missing_limits": ["minFunds", "kucoin_spot_limits", "priceLimitRate"]}
    _tighten(rules, "min_cost", info.get("minFunds"))
    # Crossing depth protection is separate from the current absolute
    # buyLimit and sellLimit. Never use this rate as a passive order band.
    rate = _positive(info.get("priceLimitRate"))
    require(rate < 1, "invalid KuCoin price protection")
    return {"reference_kind": "kucoin_spot_limits", "price_limit_rate": money(rate)}


def validate_public_limits(obs: MarketObservation, info: Row, rules: Row, observed_ms: int) -> Row:
    """Tighten the unified static rules and return evidence required at order time."""
    require(
        isinstance(info, dict)
        and type(observed_ms) is int
        and observed_ms >= 0
        and obs.active is True
        and obs.quote == "USDT"
        and rules.get("price_mode") == "tick",
        "invalid public spot LIMIT metadata",
    )
    if obs.venue == "gate":
        return _gate(obs, info, rules, observed_ms)
    if obs.venue == "htx":
        return _htx(obs, info, rules)
    if obs.venue == "kucoin":
        return _kucoin(obs, info, rules, observed_ms)
    raise ValueError("unsupported spot LIMIT venue")
