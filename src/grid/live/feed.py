"""Exact, bounded unified CCXT inputs for the supervised invented venues."""

from __future__ import annotations

import copy
import time
from collections import deque
from collections.abc import Callable
from fractions import Fraction
from typing import Any

from grid.domain.market import PrecisionMode
from grid.exchange.market_stream import PublicMarketStream
from grid.exchange.models import Failure, MarketObservation, ReadError, map_book, map_market
from grid.exchange.models import money as book_number
from grid.instruments import instrument_exclusion
from grid.live.config import Rules, money, number
from grid.live.runtime import HOUR, integer, require
from grid.live.spot_limits import InvalidLimitNumber, limit_number, spot_limits
from grid.live.venue_limits import validate_public_limits


def _filter_number(value: Any) -> Fraction:
    return limit_number(value, "invalid spot filter number")


def _bingx_limits(
    obs: MarketObservation, info: dict[str, Any], rules: dict[str, Any], at: int
) -> int:
    # Match research_sweep_sources.normalize_rules for spot LIMITs. minQty and
    # maxQty are deprecated. maxMarketNotional applies only to market orders.
    require(
        isinstance(info, dict)
        and info.get("symbol") == obs.raw_id == f"{obs.base_id}-USDT"
        and obs.quote_id == "USDT"
        and type(info.get("status")) is int
        and info["status"] == 1
        and info.get("apiStateBuy") is True
        and info.get("apiStateSell") is True,
        "unverified BingX spot API status",
    )
    # A later listing supersedes an old delisting. Never extend a grid
    # across a scheduled suspension just because status still says active.
    start, stop, maintenance = (
        info.get(field, 0) for field in ("timeOnline", "offTime", "maintainTime")
    )
    require(
        all(type(t) is int and t >= 0 for t in (start, stop, maintenance))
        and start <= at
        and (not stop or (stop != start and stop < at))
        and (not maintenance or maintenance < start),
        "unverified BingX spot trading window",
    )
    step = _filter_number(info.get("stepSize"))
    minimum = _filter_number(info.get("minNotional"))
    cap = info.get("maxNotional")
    maximum = _filter_number(cap) if cap is not None else None
    require(
        step == number(rules["amount_tick"])
        and _filter_number(info.get("tickSize")) == number(rules["price_tick"])
        and minimum > 0
        and (maximum is None or minimum <= maximum)
        and minimum == obs.costs.minimum
        and (maximum is None or obs.costs.maximum is None or maximum == obs.costs.maximum),
        "conflicting BingX spot limits",
    )
    if maximum is not None:
        rules.setdefault("max_cost", money(maximum))
    return int(stop) if stop > start else 0


def _xt_limits(
    obs: MarketObservation,
    info: dict[str, Any],
    rules: dict[str, Any],
    proof: dict[str, Any],
    extra: dict[str, Any],
    *,
    assume_gtc: bool,
    defer_permissions: bool,
) -> dict[str, dict[str, Any]]:
    require(isinstance(info, dict), "invalid XT metadata")
    filters = info.get("filters")
    if not isinstance(filters, list) or not 0 < len(filters) <= 16:
        raise ValueError("missing XT filters")
    by_name: dict[str, dict[str, Any]] = {}
    for entry in filters:
        require(
            isinstance(entry, dict) and isinstance(entry.get("filter"), str), "invalid XT filter"
        )
        name = entry["filter"]
        require(
            name not in by_name
            and name
            in {
                "PRICE",
                "QUANTITY",
                "QUOTE_QTY",
                "PROTECTION_LIMIT",
                "PROTECTION_MARKET",
                "PROTECTION_ONLINE",
            },
            "unknown XT filter",
        )
        by_name[name] = entry
    require("PROTECTION_LIMIT" in by_name, "missing XT limit protection")
    # The original invented CCXT fixtures consist solely of explicit filters
    # and reviewed unified limits. Never apply their exception to public rows.
    fixture = (
        proof.get("invented") is True
        and set(info) == {"filters"}
        and {"PRICE", "QUANTITY"} <= by_name.keys()
    )
    if not fixture:
        require(
            info.get("symbol") == obs.raw_id
            and info.get("baseCurrency") == obs.base_id
            and info.get("quoteCurrency") == obs.quote_id
            and obs.raw_id == f"{obs.base_id}_{obs.quote_id}"
            and obs.quote_id.lower() == "usdt"
            and info.get("type", "normal") == "normal"
            and info.get("state") == "ONLINE"
            and info.get("tradingEnabled") is True
            and info.get("openapiEnabled") is True
            and info.get("nextState") is None
            and info.get("nextStateTime") is None,
            "unverified XT spot API status",
        )
        plates, tags = info.get("plates", []), info.get("tags", [])
        require(
            isinstance(plates, list)
            and all(type(code) is int and code != 284 for code in plates)
            and isinstance(tags, list)
            and all(isinstance(tag, str) and tag.upper() != "STOCKS" for tag in tags),
            "unsupported XT stock or ambiguous product",
        )
        # Precision only limits decimal places. A published QUANTITY step
        # may be coarser (e.g. 1,000 units at zero quantity decimals).
        digits = info.get("pricePrecision")
        require(
            type(digits) is int
            and 0 <= digits <= 32
            and number(rules["price_tick"]) * 10**digits == 1,
            "conflicting XT price precision",
        )
        digits = info.get("quantityPrecision")
        if type(digits) is not int or not 0 <= digits <= 32:
            raise ValueError("invalid XT quantity precision")
        step = number(rules["amount_tick"]) * 10**digits
        require(
            step.denominator == 1 and ("QUANTITY" in by_name or step == 1),
            "conflicting XT quantity precision",
        )
    for name, key in (("PRICE", "price"), ("QUANTITY", "amount"), ("QUOTE_QTY", "cost")):
        f = by_name.get(name)
        if f is None:
            if key == "amount" and "min_amount" in proof:
                assumed = _filter_number(proof["min_amount"])
                require(
                    proof.get("invented") is True
                    and assumed > 0
                    and assumed % number(rules["amount_tick"]) == 0,
                    "invalid invented XT minimum",
                )
            continue
        if key == "amount" and not fixture and f.get("min") is None:
            raise ValueError("missing min_" + key)
        if key == "cost":
            # XT only documents *explicit* null QUOTE_QTY.min as unrestricted.
            require("min" in f, "missing min_cost")
            require(
                f.keys() <= {"filter", "min", "max", "avgPriceMins"}, "unsupported XT cost step"
            )
            if f["min"] is None:
                rules.setdefault("min_cost", "0")
        else:
            require(
                f.keys() <= {"filter", "min", "max", "tickSize", "offset"},
                "unsupported XT filter fields",
            )
        for bound in ("min", "max"):
            if f.get(bound) is not None:
                field = f"{bound}_{key}"
                value = _filter_number(f[bound])
                if key != "price":
                    require(value > 0, "nonpositive XT size filter")
                if field in rules:
                    require(number(rules[field]) == value, "conflicting XT filter")
                rules[field] = str(f[bound])
        if key == "cost":
            continue
        # XT range/step origins must be representable by the zero-origin planner.
        tick = number(rules[key + "_tick"])
        step = _filter_number(f.get("tickSize"))
        if key == "price" and not fixture and step > tick:
            # The pinned spot parser uses pricePrecision and drops PRICE.tickSize.
            # Honor a coarser native grid only with a known, aligned origin.
            require(f.get("min") is not None and step % tick == 0, "unsupported XT step")
            rules["price_tick"] = money(step)
            tick = step
        require(step == tick, "unsupported XT step")
        require(
            _filter_number(f.get("offset", "0")) % tick == 0
            and number(rules.get("min_" + key, "0")) % tick == 0,
            "unsupported XT offset",
        )
    if not fixture:
        require(
            any(by_name.get(k, {}).get("min") is not None for k in ("QUANTITY", "QUOTE_QTY")),
            "missing XT order minimum",
        )
        # Only the pair of empty arrays admits further independent review.
        # Missing, contradictory or one-sided lists can never be overridden.
        if (
            (assume_gtc or defer_permissions)
            and info.get("orderTypes") == []
            and info.get("timeInForces") == []
        ):
            require(
                info.get("type") == "normal"
                and "plates" in info
                and "tags" in info
                and obs.base_id.upper() == obs.base,
                "unverified XT product",
            )
            if defer_permissions:
                extra["xt_permissions_pending"] = True
            else:
                extra["paper_order_assumption"] = "xt_limit_gtc"
        else:
            for field, required in (("orderTypes", "LIMIT"), ("timeInForces", "GTC")):
                options = info.get(field)
                require(
                    isinstance(options, list)
                    and len(options) <= 16
                    and all(isinstance(option, str) for option in options)
                    and required in options,
                    "unverified XT " + required + " permission",
                )
    return by_name


def _limits(
    obs: MarketObservation,
    raw: dict[str, Any],
    proof: dict[str, Any],
    at: int,
    *,
    paper: bool,
    paper_assume_limit_gtc: bool = False,
    defer_xt_permissions: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    price, amount = obs.price, obs.amount
    if obs.active is not True or price is None or amount is None or amount.tick is None:
        raise ValueError("active spot precision required")
    rules: dict[str, Any] = {"amount_tick": str(amount.tick)}
    if price.mode is PrecisionMode.TICK:
        rules.update(price_mode="tick", price_tick=str(price.tick))
    elif obs.venue == "bitfinex" and price.mode is PrecisionMode.SIGNIFICANT:
        rules.update(price_mode="significant", price_digits=price.digits, max_price_decimals=8)
    else:
        raise ValueError("unsupported significant precision")
    extra: dict[str, Any] = {}
    for key, limits in (("amount", obs.buy_amount), ("cost", obs.costs), ("price", obs.prices)):
        low, high = limits.minimum, limits.maximum
        field = "min_" + key
        if low is not None:
            rules[field] = str(low)
        if field in proof:
            value = number(proof[field])
            require(
                isinstance(proof[field], str) and (low is None or value >= low), "weaker minimum"
            )
            rules[field] = money(value)
        if high is not None:
            rules["max_" + key] = str(high)
    info = raw.get("info") or {}
    if obs.venue in {"okx", "bitfinex"} and (paper or "info" in raw):
        extra.update(spot_limits(obs, raw, rules, at=at))
    if obs.venue == "bingx" and "info" in raw:
        stop = _bingx_limits(obs, info, rules, at)
        if stop:
            extra.update(window_start_ms=stop, window_delay_ms=0)
    xt_filters = (
        _xt_limits(
            obs,
            info,
            rules,
            proof,
            extra,
            assume_gtc=paper is True and paper_assume_limit_gtc is True,
            defer_permissions=defer_xt_permissions and not paper,
        )
        if obs.venue == "xt"
        else {}
    )
    if obs.sell_amount != obs.buy_amount:
        require(obs.sell_amount.minimum == obs.buy_amount.minimum, "unsupported sell minimum")
        extra["sell_max_amount"] = (
            str(obs.sell_amount.maximum) if obs.sell_amount.maximum is not None else "0"
        )
    if obs.venue in {"gate", "htx", "kucoin"} and "info" in raw:
        extra.update(validate_public_limits(obs, info, rules, at))
    # Both planners use two numeric floors. Keep omissions visible in the
    # market record and leave the original CCXT observations unchanged.
    for field in ("min_amount", "min_cost"):
        if field not in rules:
            extra.setdefault("missing_limits", []).append(field)
            rules[field] = "0"
    for constraint in obs.unmapped_constraints:
        if constraint == "price_significant_digits_plus_8_decimal_places":
            require(rules["price_mode"] == "significant", "missing compound precision")
            continue
        if constraint == "gate_two_minute_trade_average_required":
            up = number(info.get("up_rate"))
            down = number(info.get("down_rate"))
            buy, sell, kind = 1 + up, 1 - down, "gate_2m_trade_average"
            if paper and info.get("id") == obs.raw_id:
                kind = "gate_spot_limits"
        elif constraint == "htx_limit_price_reference_required":
            buy = number(info.get("buy-limit-must-less-than"))
            sell = number(info.get("sell-limit-must-greater-than"))
            kind = "htx_limit_reference"
        elif constraint == "offset_filters_and_limit_price_protection":
            # XT /v4/public/symbol PROTECTION_LIMIT is two-sided for both
            # directions. A reviewed mock may tighten, never widen, the band.
            xt = xt_filters["PROTECTION_LIMIT"]
            require(len(xt) == 5, "incomplete or unknown XT limit protection")
            buy_min = 1 - _filter_number(xt.get("buyMaxDeviation"))
            buy_max = 1 + _filter_number(xt.get("buyPriceLimitCoefficient"))
            sell_min = 1 - _filter_number(xt.get("sellPriceLimitCoefficient"))
            sell_max = 1 + _filter_number(xt.get("sellMaxDeviation"))
            require(
                0 < buy_min <= 1 <= buy_max and 0 < sell_min <= 1 <= sell_max,
                "invalid XT limit protection",
            )
            if "PROTECTION_ONLINE" in xt_filters:
                opening = xt_filters["PROTECTION_ONLINE"]
                duration = _filter_number(opening.get("durationSeconds"))
                require(
                    len(opening) == 3
                    and duration > 0
                    and duration.denominator == 1
                    and _filter_number(opening.get("maxPriceMultiple")) > 0,
                    "invalid XT opening protection",
                )
                # stateTime alone is not a listing time. Require a completed
                # trade minute in this state plus the entire opening period.
                if "online_restrictions_clear" not in proof:
                    state = info.get("stateTime")
                    delay = int(duration) * 1000
                    require(
                        type(state) is int and 0 < state < at - delay,
                        "unverified XT opening restrictions",
                    )
                    extra.update(window_start_ms=state, window_delay_ms=delay)
            if "online_restrictions_clear" in proof:
                require(
                    proof["online_restrictions_clear"] is True,
                    "unverified XT opening restrictions",
                )
            buy, sell = buy_max, sell_min
            if "buy_price_max_ratio" in proof or "sell_price_min_ratio" in proof:
                proof_buy = number(proof.get("buy_price_max_ratio"))
                proof_sell = number(proof.get("sell_price_min_ratio"))
                require(proof_buy >= 1 and 0 < proof_sell <= 1, "invalid XT proof limits")
                buy, sell = min(buy_max, proof_buy), max(sell_min, proof_sell)
            if "QUANTITY" not in xt_filters and "min_amount" in proof:
                extra["paper_min_amount_assumption"] = "xt_invented"
            extra.update(buy_price_min_ratio=money(buy_min), sell_price_max_ratio=money(sell_max))
            kind = "xt_limit_reference"
        else:
            raise ValueError(constraint)
        require(buy >= 1 and 0 < sell <= 1, "invalid limit protection")
        extra.update(
            buy_price_max_ratio=money(buy), sell_price_min_ratio=money(sell), reference_kind=kind
        )
    validated = Rules(rules)
    require(validated.min_amount > 0 or validated.min_cost > 0, "missing positive order minimum")
    return rules, extra


def activity_confirmed(
    venue: str, at: int, start: int, delay: int, activity_ms: int | None
) -> bool:
    return (
        type(activity_ms) is int
        and activity_ms % 60000 == 0
        and activity_ms - 60000 >= start
        and 0 <= at - delay - activity_ms < (100 if venue == "xt" else 1000) * 60000
    )


def market_row(
    venue: str,
    account: str,
    raw: dict[str, Any],
    mode: int,
    at: int,
    verified: set[str],
    proof: dict[str, Any] | None = None,
    *,
    paper: bool = False,
    paper_assume_limit_gtc: bool = False,
    activity_ms: int | None = None,
) -> tuple[dict[str, Any], MarketObservation] | None:
    if (
        raw.get("spot") is not True
        or raw.get("contract") is True
        or raw.get("quote") != "USDT"
        or raw.get("active") is False
        or instrument_exclusion(venue, str(raw.get("base", "")), raw)
    ):
        return None
    obs = map_market(raw, venue, mode, 1, time.monotonic_ns())
    row: dict[str, Any] = dict(
        id=f"{venue}:{obs.symbol}",
        venue=venue,
        account=account,
        symbol=obs.symbol,
        base=obs.base,
        asset=obs.base,
        quote="USDT",
        spot=True,
        leveraged=False,
        eligible=False,
        rules=None,
        observed_ms=at,
        raw_id=obs.raw_id,
        product_verified=obs.raw_id in verified,
    )
    # Only active public subscription identifiers survive a paper restart.
    # Keep age, approvals and rules in the original owner record.
    if obs.active is True:
        row["stream_ids"] = [obs.base_id, obs.quote_id]
    if proof is not None:
        require(
            (proof["venue"], proof["symbol"], proof["raw_id"], integer(proof["observed_ms"]))
            == (venue, obs.symbol, obs.raw_id, at)
            and proof.get("invented") is True
            and set(proof)
            <= {
                "venue",
                "symbol",
                "raw_id",
                "observed_ms",
                "invented",
                "min_amount",
                "min_cost",
                "online_restrictions_clear",
                "buy_price_max_ratio",
                "sell_price_min_ratio",
            },
            "misbound invented rule evidence",
        )
    try:
        rules, extra = _limits(
            obs, raw, proof or {}, at, paper=paper, paper_assume_limit_gtc=paper_assume_limit_gtc
        )
    except ValueError as exc:
        row["readiness"] = str(exc)
        if isinstance(exc, InvalidLimitNumber) and row["product_verified"] and obs.active is True:
            row["incomplete_limits"] = True
    else:
        if "paper_order_assumption" in extra:
            row["paper_order_assumption"] = extra["paper_order_assumption"]
        if "window_start_ms" in extra:
            start, delay = extra["window_start_ms"], extra["window_delay_ms"]
            row.update(window_start_ms=start, window_delay_ms=delay)
            if not activity_confirmed(venue, at, start, delay, activity_ms):
                row["readiness"] = (
                    "unverified XT opening restrictions"
                    if venue == "xt"
                    else "unverified BingX spot trading window"
                )
                return row, obs
            row["window_activity_ms"] = activity_ms
        row.update(rules=rules, eligible=True, readiness="ready", **extra)
        if proof:
            row["invented_rule_evidence"] = True
    return row, obs


def book_event(
    obs: MarketObservation, raw: dict[str, Any], now: int, max_age: int
) -> dict[str, Any]:
    book = map_book(raw, obs, 100, now, time.monotonic_ns())
    return _event(
        obs,
        raw,
        now,
        max_age,
        book.source_ms,
        [[str(p), str(q)] for p, q in book.bids],
        [[str(p), str(q)] for p, q in book.asks],
    )


def bind_price_rules(source: PublicMarketStream, rows: dict[str, dict[str, Any]]) -> None:
    """Only route price feeds for approved symbols with usable public rules."""
    source.reference_kinds = {
        symbol: row["reference_kind"] for symbol, row in rows.items() if "reference_kind" in row
    }
    source.reference_rates = {
        symbol: (row["buy_price_max_ratio"], row["sell_price_min_ratio"])
        for symbol, row in rows.items()
        if row.get("reference_kind") == "gate_spot_limits"
    }
    source.usd_limits = {symbol for symbol, row in rows.items() if "max_cost_usd" in row}


def same_book_depth(prior: dict[str, Any], current: dict[str, Any]) -> bool:
    """Compare executable levels without conflating price references with depth."""
    for side in ("bids", "asks"):
        before, after = prior[side], current[side]
        if before == after:
            continue
        # A shorter response does not establish that the missing tail still exists.
        if len(before) != len(after):
            return False
        for (price, size), (next_price, next_size) in zip(before, after, strict=True):
            if (price != next_price and book_number(price) != book_number(next_price)) or (
                size != next_size and book_number(size) != book_number(next_size)
            ):
                return False
    return True


async def stream_event(
    source: PublicMarketStream, obs: MarketObservation, clock: Callable[[], int], max_age: int
) -> dict[str, Any]:
    # book() already mapped both sides and detached each level. Consume that
    # result directly, without another Decimal/string round trip.
    row = await source.book(obs.symbol, continuous=True)
    require(row["symbol"] == obs.symbol, "unexpected stream symbol")
    kind = getattr(source, "reference_kinds", {}).get(obs.symbol)
    if kind:
        ref = None
        if kind in ("xt_limit_reference", "htx_limit_reference"):
            try:
                ref = await source.trade_reference(obs.symbol, row["timestamp"], max_age)
            except ReadError as error:
                if error.failure in {Failure.POLICY, Failure.AUTH, Failure.BUDGET}:
                    raise
                source.calls[f"{obs.venue}_reference_unavailable"] += 1
        elif source.bands is not None:
            ref = await source.bands.reference(obs.symbol, row["timestamp"], max_age)
        # Publish depth even when order permissions cannot be established.
        row.pop("reference", None)
        if ref is not None:
            require(ref["kind"] == kind, "unexpected price reference")
            row["reference"] = ref
    return _event(obs, row, clock(), max_age, row["timestamp"], row["bids"], row["asks"])


def _event(
    obs: MarketObservation,
    raw: dict[str, Any],
    now: int,
    max_age: int,
    stamp: int | None,
    bids: list[list[str]],
    asks: list[list[str]],
) -> dict[str, Any]:
    require(
        type(stamp) is int and 0 <= now - stamp <= max_age,
        "missing or stale CCXT timestamp",
    )
    event = dict(
        type="book",
        market=f"{obs.venue}:{obs.symbol}",
        observed_ms=stamp,
        bid=bids[0][0],
        ask=asks[0][0],
        bids=bids,
        asks=asks,
    )
    if "reference" in raw:
        event["reference"] = raw["reference"]
    return event


class MockMarketData:
    """Finite CCXT responses, driven by dated input packets, never a network client."""

    def __init__(self, venue: str, capacity: int) -> None:
        self.venue = venue
        self.capacity = capacity
        self.catalogue: dict[str, Any] | None = None
        self.observations: dict[str, MarketObservation] = {}
        self.pending: deque[tuple[str, str]] = deque()
        self.books: dict[str, dict[str, Any]] = {}
        self.bars: dict[str, list[list[Any]]] = {}
        self.stamps: dict[str, int] = {}
        self.retry_at = 0
        self.failed = False

    def update(self, packet: dict[str, Any], now: int) -> None:
        require(
            packet["venue"] == self.venue
            and set(packet) <= {"type", "venue", "catalogue", "books", "ohlcv"},
            "invalid mock feed",
        )
        if "catalogue" in packet:
            require(packet["catalogue"]["venue"] == self.venue, "misdirected catalogue")
            self.catalogue = copy.deepcopy(packet["catalogue"])
        for kind, items, target in (
            ("book", packet.get("books", {}), self.books),
            ("history", packet.get("ohlcv", {}), self.bars),
        ):
            require(
                isinstance(items, dict) and len(target.keys() | items.keys()) <= self.capacity,
                "feed capacity",
            )
            for symbol, reply in items.items():
                if kind == "history":
                    require(isinstance(reply, list) and len(reply) <= 8000, "mock history capacity")
                    require(
                        all(isinstance(row, list) and 5 <= len(row) <= 6 for row in reply)
                        and all(
                            integer(a[0]) < integer(b[0])
                            for a, b in zip(reply, reply[1:], strict=False)
                        ),
                        "unordered mock history",
                    )
                    # Never promote an in-progress candle by waiting for wall time.
                    reply = [r for r in reply if integer(r[0]) + HOUR <= now]
                    if symbol in self.bars and not self.failed:
                        prior = self.bars[symbol]
                        if prior:
                            reply = prior + [r for r in reply if r[0] > prior[-1][0]]
                            require(len(reply) <= 8000, "backfill queue full")
                else:
                    require(reply["symbol"] == symbol, "misdirected book")
                    previous = self.books.get(symbol)
                    if previous is not None:
                        require(
                            integer(reply["timestamp"]) >= integer(previous["timestamp"]),
                            "regressing queued quote",
                        )
                if symbol not in target:
                    self.pending.append((kind, symbol))
                target[symbol] = copy.deepcopy(reply)
        self.retry_at = 0

    async def load_markets(self) -> dict[str, Any]:
        assert self.catalogue is not None
        return self.catalogue

    async def fetch_order_book(self, symbol: str) -> dict[str, Any]:
        return self.books[symbol]

    async def fetch_ohlcv(self, symbol: str, since: int, now: int) -> list[list[Any]]:
        return [r for r in self.bars[symbol][:100] if since <= integer(r[0]) <= now - HOUR]
