"""Static rules for ordinary cash LIMIT orders.

OKX describes spot size increments, quote currencies, trading states and price bands at
https://www.okx.com/docs-v5/en/#public-data-rest-api-get-instruments
and scopes the extra RPI minimum at https://my.okx.com/docs-v5/log_en/#2026-08-18.
Bitfinex publishes pair membership and size limits at
https://docs.bitfinex.com/reference/rest-public-conf, explains minimum sizes at
https://support.bitfinex.com/hc/en-us/articles/115003283709-What-is-the-minimum-order-size-on-Bitfinex
and describes precision at https://docs.bitfinex.com/docs/introduction.

Both venues publish a base minimum. An additional observed quote floor still
applies. This code cannot confirm product eligibility or account rules.
"""

from fractions import Fraction
from typing import Any

from grid.exchange.models import MarketObservation
from grid.live.config import money, number, rounded
from grid.live.runtime import require


class InvalidLimitNumber(ValueError):
    """A numeric field is unreadable. A conflicting or disabled market is different."""


def limit_number(value: Any, message: str, *, text_only: bool = False) -> Fraction:
    if type(value) is int and not text_only:
        value = str(value)
    if not isinstance(value, str) or len(value) > 100 or "/" in value:
        raise InvalidLimitNumber(message)
    try:
        return number(value)
    except ValueError as exc:
        raise InvalidLimitNumber(message) from exc


def _positive(value: Any) -> Fraction:
    result = limit_number(value, "invalid spot LIMIT decimal", text_only=True)
    require(result > 0, "nonpositive spot LIMIT decimal")
    return result


def _amounts(obs: MarketObservation, rules: dict[str, Any], minimum: Any, maximum: Any) -> None:
    low = _positive(minimum)
    require(
        obs.buy_amount == obs.sell_amount
        and low == obs.buy_amount.minimum
        and low <= _positive(rules.get("min_amount")),
        "conflicting spot LIMIT quantities",
    )
    if maximum is not None:
        high = _positive(maximum)
        require(
            obs.buy_amount.maximum is None or high == obs.buy_amount.maximum,
            "conflicting spot LIMIT quantities",
        )
        rules.setdefault("max_amount", maximum)
    if "max_amount" in rules:
        require(
            rounded(number(rules["min_amount"]), number(rules["amount_tick"]), up=True)
            <= _positive(rules["max_amount"]),
            "spot LIMIT ceiling below minimum lot",
        )


def _okx_changes(changes: Any, at: int, rules: dict[str, Any]) -> dict[str, Any]:
    """Keep current LIMIT terms until the first announced change requires a fresh catalogue."""
    require(isinstance(changes, list) and type(at) is int and at > 0, "invalid OKX schedule")
    seen: set[tuple[str, int]] = set()
    next_ms = 0
    terms: dict[str, str] = {}
    for change in changes:
        require(
            isinstance(change, dict) and change.keys() == {"param", "effTime", "newValue"},
            "malformed OKX rule change",
        )
        key, stamp = change["param"], change["effTime"]
        require(
            key in ("minSz", "tickSz", "maxMktSz")
            and isinstance(stamp, str)
            and len(stamp) == 13
            and stamp[0] != "0"
            and stamp.isascii()
            and stamp.isdecimal(),
            "unsupported OKX rule change",
        )
        effective = int(stamp)
        require(effective > at, "expired OKX rule change")
        require((key, effective) not in seen, "duplicate OKX rule change")
        seen.add((key, effective))
        value = _positive(change["newValue"])
        if key == "maxMktSz":  # Only applies to MARKET orders.
            continue
        if key == "minSz" and "max_amount" in rules:
            require(
                rounded(value, number(rules["amount_tick"]), up=True)
                <= number(rules["max_amount"]),
                "pending OKX minimum exceeds LIMIT size cap",
            )
        if not next_ms or effective < next_ms:
            next_ms = effective
            terms.clear()
        if effective == next_ms:
            terms[key] = money(value)
    return dict(rules_change_ms=next_ms, rules_change=terms) if terms else {}


def _okx(obs: MarketObservation, info: Any, rules: dict[str, Any], at: int) -> dict[str, Any]:
    # Category 4 includes commodities. Only the two reviewed USDT spot
    # listings qualify, with the same native and unified asset identity.
    gold = obs.raw_id in ("PAXG-USDT", "XAUT-USDT") or obs.base in ("PAXG", "XAUT")
    require(
        isinstance(info, dict)
        and info.get("instType") == "SPOT"
        and info.get("instId") == obs.raw_id == f"{obs.base_id}-USDT"
        and info.get("baseCcy") == obs.base_id
        and info.get("quoteCcy") == obs.quote_id == "USDT"
        and info.get("tradeQuoteCcyList") == ["USDT"]
        and info.get("state") == "live"
        and info.get("ruleType") == "normal"
        and info.get("instCategory") == ("4" if gold else "1")
        and (not gold or obs.base == obs.base_id)
        and info.get("expTime") == "",
        "unverified OKX crypto spot status",
    )
    require(
        all(isinstance(k, str) and (not k.startswith("min") or k == "minSz") for k in info),
        "unsupported OKX LIMIT rule",
    )
    require(
        rules.get("price_mode") == "tick"
        and _positive(info.get("lotSz")) == _positive(rules.get("amount_tick"))
        and _positive(info.get("tickSz")) == _positive(rules.get("price_tick")),
        "conflicting OKX spot precision",
    )
    _amounts(obs, rules, info.get("minSz"), info.get("maxLmtSz"))
    # CCXT 4.5.91 takes cost.max from maxMktSz. Keep that optional local
    # risk ceiling in USDT. The actual LIMIT cap is in USD and requires
    # the current USDT-USD index at order time, never catalogue-time parity.
    extra = _okx_changes(info.get("upcChg"), at, rules)
    extra.update(reference_kind="okx_spot_limits", minimum_size_source="okx_spot_minSz")
    if info.get("maxLmtAmt") is not None:
        extra["max_cost_usd"] = money(_positive(info["maxLmtAmt"]))
    return extra


def _bitfinex(obs: MarketObservation, raw: dict[str, Any], rules: dict[str, Any]) -> None:
    info = raw.get("info")
    require(
        raw.get("exchange_listed") is True
        and obs.quote_id == "UST"
        and obs.raw_id == f"t{obs.base_id}{':' if len(obs.base_id) != 3 else ''}UST",
        "unverified Bitfinex exchange listing",
    )
    # Both exchange and securities lists include some of the same USDT pairs.
    # Margin availability in symbols_details does not discriminate between them.
    require(raw.get("security_listed") is False, "Bitfinex security or missing product evidence")
    if (
        not isinstance(info, list)
        or len(info) != 12
        or any(info[i] is not None for i in (1, 2, 5, 6, 7, 10, 11))
    ):
        raise ValueError("unsupported Bitfinex pair metadata")
    require(
        rules.get("price_mode") == "significant"
        and rules.get("price_digits") == 5
        and rules.get("max_price_decimals") == 8
        and _positive(rules.get("amount_tick")) == Fraction(1, 10**8),
        "conflicting Bitfinex spot precision",
    )
    _amounts(obs, rules, info[3], info[4])


def spot_limits(
    obs: MarketObservation, raw: dict[str, Any], rules: dict[str, Any], *, at: int
) -> dict[str, Any]:
    """Verify the venue's base minimum independently of any additional quote floor."""
    require(obs.active is True and obs.quote == "USDT", "active USDT spot required")
    if obs.venue == "okx":
        return _okx(obs, raw.get("info"), rules, at)
    if obs.venue == "bitfinex":
        _bitfinex(obs, raw, rules)
        return {"minimum_size_source": "bitfinex_pair_min_order_size"}
    raise ValueError("unsupported spot venue")
