"""Pure, exact execution reducer for the admitted research LIMIT profile.

No exchange or persistence effects occur here. The owner must durably commit the
entire transition, including reservations, before dispatching any command.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from fractions import Fraction
from functools import lru_cache
from math import lcm
from typing import Any

from grid.live.config import (
    BuyLevel,
    PairPolicy,
    Rules,
    decimal96,
    full_grid,
    money,
    rounded,
    take_profit,
)
from grid.live.config import number as _n

ZERO = Fraction(0)
ORDER_HISTORY_FULL = "order history capacity requires durable checkpoint"
ABSOLUTE_LIMITS = frozenset({"okx_spot_limits", "kucoin_spot_limits", "gate_spot_limits"})


class EngineError(ValueError):
    """A rejected financial fact or an unavailable executable transition."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise EngineError(message)


def _integer(value: Any, message: str, *, minimum: int = 0) -> int:
    _require(type(value) is int and minimum <= value <= 2**63 - 1, message)
    return int(value)


def _next(value: int) -> int:
    return _integer(value + 1, "integer outside supported range")


@dataclass(frozen=True)
class Fee:
    currency: str
    rate: Fraction
    increment: Fraction
    quote_per_token: Fraction | None
    max_settlements: int

    def __post_init__(self) -> None:
        _require(
            isinstance(self.currency, str) and 0 < len(self.currency) <= 128,
            "explicit fee currency required",
        )
        _require(0 <= self.rate < 1, "fee forecast must be nonnegative and below one")
        _require(self.increment > 0, "positive fee increment required")
        _require(
            type(self.max_settlements) is int and 0 < self.max_settlements <= 100000,
            "fee settlement bound invalid",
        )
        _require(
            self.quote_per_token is None or self.quote_per_token > 0,
            "positive fee conversion required",
        )
        _require(
            self.currency in {"BASE", "QUOTE"} or self.quote_per_token is not None,
            "missing fee-token conversion",
        )

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> Fee:
        conversion = value.get("quote_per_token")
        return cls(
            value["currency"],
            _n(value["rate"]),
            _n(value["increment"]),
            None if conversion is None else _n(conversion),
            value["max_settlements"],
        )

    def value(self) -> dict[str, Any]:
        return {
            "currency": self.currency,
            "rate": money(self.rate),
            "increment": money(self.increment),
            "quote_per_token": None
            if self.quote_per_token is None
            else money(self.quote_per_token),
            "max_settlements": self.max_settlements,
        }

    def estimate(self, price: Fraction, amount: Fraction) -> Fraction:
        price, amount = _n(price), _n(amount)
        rate, tick = self.rate, self.increment
        if (
            type(price) is type(amount) is type(rate) is type(tick) is Fraction
            and type(self.currency) is str
            and self.currency in {"BASE", "QUOTE"}
        ):
            _require(price.numerator > 0 and amount.numerator >= 0, "invalid fee price or amount")
            if not rate:
                return ZERO
            # Round the product in fee ticks using one exact integer division.
            # The allowance for later settlements is already in whole ticks.
            numerator = amount.numerator * rate.numerator * tick.denominator
            denominator = amount.denominator * rate.denominator * tick.numerator
            if self.currency == "QUOTE":
                numerator *= price.numerator
                denominator *= price.denominator
            ticks = -(-numerator // denominator) + self.max_settlements - 1
            return Fraction(ticks * tick.numerator, tick.denominator)
        _require(price > 0 and amount >= 0, "invalid fee price or amount")
        raw = amount * rate if self.currency == "BASE" else amount * price * rate
        reserve = tick * (self.max_settlements - 1) if rate > 0 else ZERO
        if self.currency not in {"BASE", "QUOTE"}:
            assert self.quote_per_token is not None
            raw = raw / self.quote_per_token
        elif type(raw) is not Fraction:
            # Preserve numeric subclass dispatch on the generic path.
            raw = raw / Fraction(1)
        return rounded(raw, tick, True) + reserve

    def quote_cost(self, amount: Fraction, price: Fraction) -> Fraction:
        if self.currency == "QUOTE":
            return amount
        if self.currency == "BASE":
            return amount * price
        _require(self.quote_per_token is not None, "missing fee-token conversion")
        assert self.quote_per_token is not None
        return amount * self.quote_per_token


@dataclass(frozen=True, slots=True)
class PricedGrid:
    terms: tuple[Any, ...]
    levels: tuple[BuyLevel, ...]
    fees: tuple[Fraction, ...]


def price_grid(policy: PairPolicy, rules: Rules, bid: Fraction, fee: Fee) -> PricedGrid | None:
    """Read-only arithmetic for an opening ladder. No balances or order state."""
    try:
        anchor = rules.round(bid, up=True)
        levels = tuple(full_grid(policy, rules, anchor, True, bid, require_all=True))
        return PricedGrid(
            (policy, tuple(vars(rules).items()), anchor, True, bid, fee),
            levels,
            tuple(fee.estimate(level.price, level.amount) for level in levels),
        )
    except (ValueError, ArithmeticError):
        # Preserve the reducer's exact order of checks and refusal reason.
        return None


@dataclass(frozen=True)
class _GridFloor:
    """Exact quote cost of a necessary ladder prefix. Never a funding decision."""

    terms: tuple[Any, ...]
    levels: tuple[BuyLevel, ...]
    count: int
    quote: Fraction

    def rejects(
        self, state: dict[str, Any], context: Context, available: Fraction, committed: Fraction
    ) -> bool:
        # Prices descend. A different reason for rejecting an earlier level
        # must still be reported by the normal loop, in the original order.
        if (
            available >= self.quote
            or self.levels[self.count - 1].price < context.lower_price
            or self.levels[0].price > context.upper_price
        ):
            return False
        prior = self.count - 1
        if not prior:
            return True
        if (
            committed + available > context.max_quote_committed
            or state["next_id"] + prior > 2**63 - 1
            or len(state["orders"]) + prior > context.order_limit
            or context.now_ms >= context.rules_change_ms
        ):
            return False
        # Rules and currency quanta are part of the exact ladder terms.
        # References, depth and USD caps are live observations on every retry.
        try:
            for level in self.levels[:prior]:
                context._validate_live_limit(level.price, level.amount, True)
        except (ValueError, KeyError, TypeError, ZeroDivisionError):
            return False
        return True


@dataclass(slots=True)
class Context:
    rules: Rules | None
    profile: PairPolicy
    buy_fee: Fee
    sell_fee: Fee
    max_quote_committed: Fraction
    max_spread: Fraction
    max_source_age_ms: int
    max_replacements: int
    now_ms: int = 0
    rules_observed_ms: int = 0
    rules_change_ms: int = 2**63 - 1
    fees_observed_ms: int = 0
    book: dict[str, Any] | None = None
    allow_new_exposure: bool = True
    config_revision: int = 1
    generation: int = 1
    base_quantum: Fraction = Fraction(1, 10**96)
    quote_quantum: Fraction = Fraction(1, 10**192)
    token_quantum: Fraction = Fraction(1, 10**96)
    quote_reserve: Fraction = ZERO
    lower_price: Fraction = ZERO
    upper_price: Fraction = Fraction(10**96)
    max_lots: int = 184
    max_open_orders: int = 185
    max_order_records: int = 20000
    max_fill_records: int = 100000
    seed_at_ask: bool = False
    reference_kind: str | None = None
    buy_price_min_ratio: Fraction | None = None
    buy_price_max_ratio: Fraction | None = None
    sell_price_min_ratio: Fraction | None = None
    sell_price_max_ratio: Fraction | None = None
    limit_reference: Fraction | None = None
    limit_reference_ms: int = 0
    buy_ceiling: Fraction | None = None
    sell_floor: Fraction | None = None
    price_limit_rate: Fraction | None = None
    sell_max_amount: Fraction | None = None
    max_cost_usd: Fraction | None = None
    usd_per_usdt: Fraction | None = None
    mr_funding: tuple[int, int] | None = None  # Selection epoch, venue cash releases.
    buy_slots: int | None = None  # Owner capacity for the complete new ladder.
    venue_order_limit: int | None = None  # Absolute ceiling for this allocation's current decision.
    _grid_floor: _GridFloor | None = field(default=None, init=False, repr=False, compare=False)
    _priced_grid: PricedGrid | None = field(default=None, init=False, repr=False, compare=False)

    @property
    def order_limit(self) -> int:
        if self.venue_order_limit is None:
            return self.max_order_records
        return min(self.max_order_records, self.venue_order_limit)

    def set_book(self, book: dict[str, Any] | None) -> None:
        ref = (book or {}).get("reference")
        if ref and ref.get("kind") != self.reference_kind:
            ref = None
        absolute = self.reference_kind in ABSOLUTE_LIMITS
        ceiling = _n(ref["buy_max"]) if absolute and ref else None
        floor = _n(ref["sell_min"]) if absolute and ref else None
        if ceiling is not None:
            _require(floor is not None and 0 < floor <= ceiling, "invalid spot price limits")
        self.limit_reference = _n(ref["price"]) if ref and not absolute else None
        self.buy_ceiling, self.sell_floor = ceiling, floor
        self.limit_reference_ms = ref["timestamp"] if ref else 0
        self.usd_per_usdt = None
        if self.max_cost_usd is not None and ref and "usd_per_usdt" in ref:
            self.usd_per_usdt = _n(ref["usd_per_usdt"])
            _require(self.usd_per_usdt > 0, "invalid OKX USDT index")
            self.limit_reference_ms = min(self.limit_reference_ms, ref["index_ms"])
        self.book = book

    @property
    def reference_deadline(self) -> int:
        stamp = self.limit_reference_ms
        if self.reference_kind == "gate_spot_limits":
            return min(stamp + min(5000, self.max_source_age_ms), (stamp // 60000 + 1) * 60000 - 1)
        return stamp + self.max_source_age_ms

    @property
    def cost_quantum(self) -> Fraction:
        return self.quote_quantum

    def fresh(self, observed_ms: int) -> bool:
        return (
            0 <= observed_ms <= self.now_ms and self.now_ms - observed_ms <= self.max_source_age_ms
        )

    def quantum(self, currency: str) -> Fraction:
        return (
            self.base_quantum
            if currency == "BASE"
            else (self.quote_quantum if currency == "QUOTE" else self.token_quantum)
        )

    def validate_limit(self, price: Fraction, amount: Fraction, buy: bool) -> None:
        _require(self.now_ms < self.rules_change_ms, "scheduled market rules require refresh")
        _require(self.rules is not None, "verified market rules required")
        assert self.rules is not None
        _require(
            self.rules.fits(price, amount, max_amount=None if buy else self.sell_max_amount),
            "LIMIT order violates sweep market constraints",
        )
        self._validate_live_limit(price, amount, buy)

    def _validate_live_limit(self, price: Fraction, amount: Fraction, buy: bool) -> None:
        self.validate_protection(price, buy)
        if self.max_cost_usd is not None:
            _require(self.usd_per_usdt is not None, "missing OKX USDT index")
            assert self.usd_per_usdt is not None
            _require(
                price * amount * self.usd_per_usdt <= self.max_cost_usd,
                "OKX USD LIMIT cap exceeded",
            )
        if self.price_limit_rate is not None:
            self._check_crossing_depth(price, amount, buy)

    def _check_crossing_depth(self, price: Fraction, amount: Fraction, buy: bool) -> None:
        # KuCoin protects the execution depth of a marketable limit. Resting
        # orders are not constrained to a percentage of the opposing quote.
        assert self.price_limit_rate is not None
        book = self.book
        _require(book is not None and self.fresh(book["observed_ms"]), "stale execution depth")
        assert book is not None
        best = _n(book["ask" if buy else "bid"])
        if (buy and price < best) or (not buy and price > best):
            return
        threshold = best * (1 + self.price_limit_rate if buy else 1 - self.price_limit_rate)
        for p, q in book.get("asks" if buy else "bids", ()):
            level = _n(p)
            if (buy and level > price) or (not buy and level < price):
                return  # The remainder rests outside the immediately executable depth.
            _require(
                level <= threshold if buy else level >= threshold,
                "marketable LIMIT exceeds KuCoin depth protection",
            )
            amount -= _n(q)
            if amount <= 0:
                return
        raise EngineError("incomplete KuCoin execution depth")

    def validate_protection(self, price: Fraction, buy: bool) -> None:
        if self.reference_kind in ABSOLUTE_LIMITS:
            bound = self.buy_ceiling if buy else self.sell_floor
            _require(
                bound is not None
                and 0 < self.limit_reference_ms <= self.now_ms <= self.reference_deadline,
                "LIMIT price-protection reference unavailable or stale",
            )
            assert bound is not None
            _require(
                price <= bound if buy else price >= bound,
                "LIMIT price violates exchange price protection",
            )
            return
        lower = self.buy_price_min_ratio if buy else self.sell_price_min_ratio
        upper = self.buy_price_max_ratio if buy else self.sell_price_max_ratio
        if self.reference_kind == "xt_limit_reference":
            # Historical two-bound records must remain recoverable for
            # reconciliation and cancellation, without admitting new orders.
            _require(
                self.buy_price_min_ratio is not None
                and self.buy_price_max_ratio is not None
                and self.sell_price_min_ratio is not None
                and self.sell_price_max_ratio is not None,
                "incomplete XT limit protection",
            )
        if lower is not None or upper is not None:
            _require(
                self.limit_reference is not None
                and self.limit_reference > 0
                and self.fresh(self.limit_reference_ms),
                "LIMIT price-protection reference unavailable or stale",
            )
            assert self.limit_reference is not None
            _require(
                (lower is None or price >= self.limit_reference * lower)
                and (upper is None or price <= self.limit_reference * upper),
                "LIMIT price violates exchange price protection",
            )


def make_context(market: dict[str, Any], configuration: dict[str, Any]) -> Context:
    raw_rules = market.get("rules")
    _require(
        not market.get("eligible", False) or isinstance(raw_rules, dict),
        "eligible market requires verified rules",
    )
    rules = Rules(raw_rules) if isinstance(raw_rules, dict) else None
    observed = _integer(market.get("observed_ms", 0), "integer UTC timestamp required")
    venue: dict[str, Any] = next(
        (v for v in configuration["venues"] if v["id"] == market.get("venue")), {}
    )
    context = Context(
        rules=rules,
        profile=PairPolicy(configuration["profile"]["configuration"]),
        buy_fee=Fee.from_dict(venue.get("paper_buy_fee", configuration["paper_buy_fee"])),
        sell_fee=Fee.from_dict(venue.get("paper_sell_fee", configuration["paper_sell_fee"])),
        max_quote_committed=_n(configuration["max_quote_per_symbol"]),
        max_spread=_n(configuration["max_spread"]),
        max_source_age_ms=configuration["book_age_ms"],
        max_replacements=configuration["max_replacements"],
        rules_observed_ms=observed,
        fees_observed_ms=observed,
    )
    if "rules_change_ms" in market or "rules_change" in market:
        context.rules_change_ms = _integer(
            market.get("rules_change_ms"), "invalid scheduled rule time", minimum=observed + 1
        )
        changes = market.get("rules_change")
        _require(
            market.get("venue") == "okx"
            and market.get("reference_kind") == "okx_spot_limits"
            and isinstance(changes, dict)
            and bool(changes)
            and changes.keys() <= {"minSz", "tickSz"}
            and all(isinstance(v, str) and _n(v) > 0 for v in changes.values()),
            "invalid scheduled market rules",
        )
    if "sell_max_amount" in market:
        context.sell_max_amount = _n(market["sell_max_amount"])
        _require(context.sell_max_amount >= 0, "invalid SELL ceiling")
    if "max_cost_usd" in market:
        context.max_cost_usd = _n(market["max_cost_usd"])
        _require(
            market.get("reference_kind") == "okx_spot_limits" and context.max_cost_usd > 0,
            "invalid USD LIMIT cap",
        )
    if market.get("reference_kind") in ABSOLUTE_LIMITS:
        context.reference_kind = market["reference_kind"]
        _require(
            context.reference_kind == f"{market['venue']}_spot_limits",
            "price limits belong to a different venue",
        )
        if context.reference_kind == "kucoin_spot_limits":
            context.price_limit_rate = _n(market.get("price_limit_rate"))
            _require(0 < context.price_limit_rate < 1, "invalid KuCoin price limit rate")
    elif "reference_kind" in market:
        context.reference_kind = market["reference_kind"]
        context.buy_price_max_ratio = _n(market["buy_price_max_ratio"])
        context.sell_price_min_ratio = _n(market["sell_price_min_ratio"])
        _require(
            context.buy_price_max_ratio >= 1 and 0 < context.sell_price_min_ratio <= 1,
            "invalid protection ratios",
        )
        if context.reference_kind == "xt_limit_reference" and "buy_price_min_ratio" in market:
            context.buy_price_min_ratio = _n(market["buy_price_min_ratio"])
            context.sell_price_max_ratio = _n(market.get("sell_price_max_ratio"))
            _require(
                0 < context.buy_price_min_ratio <= 1 <= context.sell_price_max_ratio,
                "invalid XT protection ratios",
            )
    if rules is not None:
        context.lower_price = rules.price_tick
    return context


@dataclass
class Transition:
    state: dict[str, Any]
    commands: list[dict[str, Any]] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    accepted: bool = True
    checked_quote_reserve: Fraction | None = field(default=None, repr=False, compare=False)
    checked_working: list[dict[str, Any]] | None = field(default=None, repr=False, compare=False)


def initial_state(scope: dict[str, Any], context: Context) -> dict[str, Any]:
    _require(
        set(scope) == {"venue", "account", "symbol", "allocation", "strategy", "cycle"}
        and all(isinstance(value, str) and value for value in scope.values()),
        "invalid scope",
    )
    return {
        "scope": deepcopy(scope),
        "quote_cash": "0",
        "fee_balances": [],
        "config_revision": context.config_revision,
        "market_generation": context.generation,
        "phase": "inactive",
        "mode": "active",
        "control_revision": 0,
        "round_id": 1,
        "next_id": 1,
        "next_level": 1,
        "ladder_credits": 0,
        "anchor": None,
        "seed_id": None,
        "orders": [],
        "fills": [],
        "lots": [],
        "position_cost": "0",
        "position_principal": "0",
        "realized_pnl": "0",
        "reconcile_reason": None,
        "reconcile_revision": 0,
        "sell_dirty": False,
        "replacements": 0,
        "sweep_full_grid_placed": False,
        "last_executed_sell_price": None,
    }


def _same_fraction(left: Fraction, right: Fraction) -> bool:
    if type(left) is Fraction and type(right) is Fraction:
        return left.numerator == right.numerator and left.denominator == right.denominator
    return left == right


# A normal 200-market wave can have 3,600 distinct level sizes, plus
# partial and terminal comparisons. Cache only bounded numeric literals.
@lru_cache(maxsize=8192)
def _same_text(left: str, right: str) -> bool:
    """Exact equality for repeated numeric literals, including distinct decimal scales."""
    return _same_fraction(_n(left), _n(right))


def _same_quantity(left: Any, right: Any) -> bool:
    if type(left) is str and type(right) is str and len(left) <= 128 and len(right) <= 128:
        return _same_text(left, right)
    return _same_fraction(_n(left), _n(right))


def terminal(order: dict[str, Any]) -> bool:
    filled = order["filled"]
    return _same_quantity(filled, order["amount"]) or (
        bool(order["terminal_proven"])
        and order["terminal_amount"] is not None
        and _same_quantity(order["terminal_amount"], filled)
    )


def owned_base(state: dict[str, Any]) -> Fraction:
    lots = state["lots"]
    if not lots:
        return ZERO
    if len(lots) == 1:
        return _n(lots[0]["quantity"])
    return sum((_n(lot["quantity"]) for lot in lots), ZERO)


def _order(state: dict[str, Any], order_id: int) -> dict[str, Any]:
    _integer(order_id, "invalid allocation order identity", minimum=1)
    orders = state["orders"]
    # A paper rollover can retire a dense prefix. Trial grids can be sparse.
    index = order_id - state.get("archived_order_id", 0) - 1
    if 0 <= index < len(orders) and orders[index]["id"] == order_id:
        return dict_order(orders[index])
    for order in orders:
        if order["id"] == order_id:
            return dict_order(order)
    raise EngineError("unknown allocation order")


def dict_order(value: Any) -> dict[str, Any]:
    # Keep the state schema plain and serializable; this cast also narrows Any.
    _require(isinstance(value, dict), "invalid saved order")
    return value  # type: ignore[no-any-return]


def _order_tail(state: dict[str, Any], start: int) -> list[dict[str, Any]]:
    orders: list[dict[str, Any]] = state["orders"]
    return orders[start:] if start else orders


def _active_sell(state: dict[str, Any], start: int = 0) -> dict[str, Any] | None:
    sells = [o for o in _order_tail(state, start) if o["side"] == "sell" and not terminal(o)]
    _require(len(sells) <= 1, "multiple possibly-active SELLs")
    return dict_order(sells[0]) if sells else None


def highest_buy(state: dict[str, Any], start: int = 0) -> Fraction:
    """Unsent, uncertain and cancel-pending BUYs all retain their limit price."""
    return max(
        (
            _n(o["price"])
            for o in _order_tail(state, start)
            if o["side"] == "buy" and not terminal(o)
        ),
        default=ZERO,
    )


def _amounts(rows: list[dict[str, Any]]) -> dict[str, Fraction]:
    result: dict[str, Fraction] = {}
    for row in rows:
        currency = row["currency"]
        _require(currency not in result, "duplicate currency balance")
        result[currency] = _n(row["amount"])
    return result


def _money_rows(amounts: dict[str, Fraction]) -> list[dict[str, Any]]:
    return [
        {"currency": currency, "amount": money(amount)}
        for currency, amount in sorted(amounts.items())
    ]


def _exact(amount: Fraction, quantum: Fraction) -> Fraction:
    if type(amount) is type(quantum) is Fraction and quantum:
        _require(
            amount.numerator * quantum.denominator % (amount.denominator * quantum.numerator) == 0,
            "financial value is not representable in currency quanta",
        )
        return amount
    _require(
        (amount / quantum).denominator == 1,
        "financial value is not representable in currency quanta",
    )
    return amount


def reserved(state: dict[str, Any], context: Context, currency: str, *, start: int = 0) -> Fraction:
    working = {order["id"]: order for order in _order_tail(state, start) if not terminal(order)}
    return _reserved_working(state, context, currency, working)


@lru_cache(maxsize=4096)
def _principal_floor(amount: str, price: str, reserve: str) -> tuple[int, int]:
    """Exact arithmetic on bounded numeric literals only. No order state is cached."""
    floor = max(_n(amount) * _n(price), _n(reserve))
    return floor.numerator, floor.denominator


def _denominated_total(whole: dict[int, int]) -> Fraction:
    if len(whole) == 1:
        scale, numerator = next(iter(whole.items()))
    else:
        scale = lcm(*whole)
        numerator = sum(n * (scale // d) for d, n in whole.items())
    return Fraction(numerator, scale)


@lru_cache(maxsize=512)
def _principal_floor_total(terms: tuple[tuple[str, str, str], ...]) -> Fraction:
    """Add exact floors from immutable terms, including repeated levels."""
    whole: dict[int, int] = {}
    for terms_for_order in terms:
        numerator, scale = _principal_floor(*terms_for_order)
        whole[scale] = whole.get(scale, 0) + numerator
    return _denominated_total(whole)


def _unspent_buy_terms(
    order: dict[str, Any], row: dict[str, Any], currency: str
) -> tuple[str, str, str] | None:
    if (
        order["side"] == "buy"
        and order["principal_currency"] == currency
        and type(order["filled"]) is str
        and order["filled"] == "0"
        and type(order["amount"]) is type(order["price"]) is type(row["amount"]) is str
        and len(order["amount"]) <= 128
        and len(order["price"]) <= 128
        and len(row["amount"]) <= 128
    ):
        return order["amount"], order["price"], row["amount"]
    return None


def _reserved_working(
    state: dict[str, Any],
    context: Context,
    currency: str,
    working: dict[int, dict[str, Any]],
    *,
    checking_all: bool = False,
) -> Fraction:
    paid: dict[int, Fraction] = {}
    for fill in state["fills"]:
        if fill["order_id"] in working:
            for fee in fill["fees"] or []:
                if fee["currency"] == currency:
                    paid[fill["order_id"]] = paid.get(fill["order_id"], ZERO) + _n(fee["amount"])
    total = ZERO
    unspent: list[tuple[str, str, str]] = []
    whole: dict[int, int] = {}
    for order in working.values():
        rows = order["reserves"]
        if len(rows) == 1:
            row = rows[0]
            if row["currency"] != currency:
                # A successful all-currency pass parses this row in its
                # own currency. Single-currency callers still validate it.
                if not checking_all:
                    _n(row["amount"])
                continue
            if order["id"] not in paid and (row_terms := _unspent_buy_terms(order, row, currency)):
                unspent.append(row_terms)
                continue
            reserve = _n(row["amount"])
        else:
            reserves = _amounts(rows)
            if currency not in reserves:
                continue
            reserve = reserves[currency]
        amount, filled = _n(order["amount"]), _n(order["filled"])
        settled = paid.get(order["id"], ZERO)
        if settled is not ZERO:
            settled = max(ZERO, settled)
        if currency != order["principal_currency"]:
            total += max(ZERO, reserve - settled)
        elif order["side"] == "buy":
            price = _n(order["price"])
            if (
                settled is ZERO
                and type(amount) is type(price) is type(reserve) is type(filled) is Fraction
                and not filled
                and reserve.numerator * amount.denominator * price.denominator
                >= amount.numerator * price.numerator * reserve.denominator
            ):
                # Unspent BUYs often share a decimal scale. Sum exact numerators
                # locally, avoiding a Fraction reduction on every grid level.
                scale = reserve.denominator
                whole[scale] = whole.get(scale, 0) + reserve.numerator
            else:
                remaining = max(amount * price, reserve - settled if settled else reserve)
                total += remaining - filled * price if filled else remaining
        else:
            remaining = max(amount, reserve - settled if settled else reserve)
            total += remaining - filled if filled else remaining
    if unspent:
        terms = tuple(unspent)
        subtotal = (
            _principal_floor_total(terms)
            if len(terms) <= 64
            else _principal_floor_total.__wrapped__(terms)
        )
        total = subtotal if total is ZERO else total + subtotal
    if whole:
        subtotal = _denominated_total(whole)
        total = subtotal if total is ZERO else total + subtotal
    return _exact(total, context.quantum(currency))


def available_quote(state: dict[str, Any], context: Context) -> Fraction:
    return _available_quote(state, context, reserved(state, context, "QUOTE"))


def _available_quote(state: dict[str, Any], context: Context, held: Fraction) -> Fraction:
    return max(ZERO, _n(state["quote_cash"]) - held - context.quote_reserve)


def _check_funding(
    state: dict[str, Any],
    context: Context,
    checked_quote_reserve: Fraction | None = None,
    *,
    working_orders: list[dict[str, Any]] | None = None,
) -> tuple[bool, Fraction | None]:
    balances = _amounts(state["fee_balances"])
    balances.update(BASE=owned_base(state), QUOTE=_n(state["quote_cash"]))
    if (
        working_orders
        and len(working_orders) <= 64
        and not state["fills"]
        and checked_quote_reserve is None
    ):
        # An unfilled quote-funded ladder needs one exact reserve calculation.
        # Coins with fills, multiple currencies or a SELL use the general path.
        quote_orders: dict[int, tuple[str, str, str]] = {}
        for order in working_orders:
            rows = order["reserves"]
            if (
                len(rows) != 1
                or rows[0]["currency"] != "QUOTE"
                or not (terms := _unspent_buy_terms(order, rows[0], "QUOTE"))
            ):
                break
            quote_orders[order["id"]] = terms
        else:
            quote = _exact(
                _principal_floor_total(tuple(quote_orders.values())), context.quantum("QUOTE")
            )
            return (True, quote) if quote <= balances["QUOTE"] else (False, None)
    if working_orders is None:
        currencies = {
            row["currency"]
            for order in state["orders"]
            if not terminal(order)
            for row in order["reserves"]
        }
    else:
        currencies = {row["currency"] for order in working_orders for row in order["reserves"]}
    quote_reserve = None
    working_by_id = None
    for currency in currencies:
        # The sole owner may supply a same-state proof from the immediately
        # preceding OPEN report. Current balances and other currencies still check.
        if type(currency) is str and currency == "QUOTE" and checked_quote_reserve is not None:
            required = checked_quote_reserve
        elif working_orders is None:
            required = reserved(state, context, currency)
        else:
            if working_by_id is None:
                working_by_id = {order["id"]: order for order in working_orders}
            required = _reserved_working(
                state,
                context,
                currency,
                working_by_id,
                checking_all=checked_quote_reserve is None,
            )
        if required > balances.get(currency, ZERO):
            return False, None
        if type(currency) is str and currency == "QUOTE":
            quote_reserve = required
    return True, quote_reserve


def _command(state: dict[str, Any], kind: str, **fields: Any) -> dict[str, Any]:
    return {"type": kind, "value": {"scope": deepcopy(state["scope"]), **deepcopy(fields)}}


def _block(state: dict[str, Any], reason: str, accepted: bool = False) -> Transition:
    commands = []
    if state["reconcile_reason"] is None:
        commands.append(_command(state, "Reconcile", reason=reason))
    if state["reconcile_reason"] != reason:
        state["reconcile_revision"] = _next(state["reconcile_revision"])
    state["reconcile_reason"] = reason
    return Transition(state, commands, [reason], accepted)


def _cancel(state: dict[str, Any], order_id: int, commands: list[dict[str, Any]]) -> None:
    order = _order(state, order_id)
    if terminal(order) or order["cancel_requested"]:
        return
    if order["unknown"] or not order["acknowledged"]:
        commands.extend(_block(state, "cancel_requires_order_reconciliation", True).commands)
        return
    order["cancel_requested"] = True
    commands.append(_command(state, "Cancel", order_id=order_id))


def request_cancel(state: dict[str, Any], order_id: int) -> Transition:
    return _request_cancel_owned(deepcopy(state), order_id)


def _request_cancel_owned(state: dict[str, Any], order_id: int) -> Transition:
    result = Transition(state)
    _cancel(result.state, order_id, result.commands)
    return result


def _new_order(
    state: dict[str, Any],
    context: Context,
    buy: bool,
    role: str,
    price: Fraction,
    amount: Fraction,
    reserves: dict[str, Fraction],
    level: int | None = None,
    acquisition_fee: Fraction = ZERO,
    *,
    working_count: int | None = None,
) -> dict[str, Any]:
    context.validate_limit(price, amount, buy)
    if working_count is None:
        working_count = sum(not terminal(order) for order in state["orders"])
    _require(working_count < context.max_open_orders, "open-order cap reached")
    _require(
        len(state["orders"]) < context.order_limit,
        ORDER_HISTORY_FULL,
    )
    _require(buy or _active_sell(state) is None, "SELL slot already occupied")
    balances = _amounts(state["fee_balances"])
    for currency, value in reserves.items():
        _exact(value, context.quantum(currency))
        _require(value >= 0, "negative order reserve")
        if currency not in {"BASE", "QUOTE"}:
            _require(
                value <= balances.get(currency, ZERO) - reserved(state, context, currency),
                "insufficient reserved fee-token funds",
            )
    _exact(amount, context.base_quantum)
    _exact(acquisition_fee, context.quote_quantum)
    _require(amount > 0 and price > 0, "invalid order terms")
    next_id = _next(state["next_id"])
    order = {
        "id": state["next_id"],
        "round_id": state["round_id"],
        "side": "buy" if buy else "sell",
        "role": role,
        "price": money(price),
        "amount": money(amount),
        "config_revision": context.config_revision,
        "market_generation": context.generation,
        "reserves": _money_rows(reserves),
        "principal_currency": "QUOTE" if buy else "BASE",
        "fee_rule": (context.buy_fee if buy else context.sell_fee).value(),
        "acquisition_fee": money(acquisition_fee),
        "level": level,
        "filled": "0",
        "gross_cost": "0",
        "acknowledged": False,
        "unknown": False,
        "cancel_requested": False,
        "terminal_amount": None,
        "terminal_proven": False,
    }
    state["orders"].append(order)
    state["next_id"] = next_id
    return order


def fee_adjusted_sell_amount(owned: Fraction, amount_tick: Fraction, fee: Fee) -> Fraction:
    _require(owned > 0 and amount_tick > 0, "positive inventory and amount tick required")
    amount = rounded(owned, amount_tick, False)
    if fee.currency == "BASE" and fee.rate > 0:
        amount = rounded(decimal96(owned / decimal96(1 + fee.rate)), amount_tick, False)
        if amount + fee.estimate(Fraction(1), amount) > owned:
            lower, upper = ZERO, amount
            for _ in range(1024):
                midpoint = rounded((lower + upper) / 2, amount_tick, False)
                if midpoint <= lower:
                    amount = lower
                    break
                if midpoint + fee.estimate(Fraction(1), midpoint) <= owned:
                    lower = midpoint
                else:
                    upper = midpoint
            else:
                raise EngineError("base-fee quantity search bound exceeded")
    return amount


def mr_sale_basis(
    state: dict[str, Any], quantity: Fraction, quantum: Fraction
) -> tuple[Fraction, Fraction]:
    """Preview cost and principal with the same lot allocation as an actual SELL."""
    fifo = validate_mr_inventory(state) == "fifo_v1"
    preview = dict(state, lots=[lot.copy() for lot in state["lots"]])
    return _consume_lots(preview, quantity, quantum, fifo)


def _take_profit(
    state: dict[str, Any], context: Context
) -> tuple[Fraction, Fraction, Fraction, Fraction]:
    rules = context.rules
    _require(rules is not None, "verified market rules required")
    assert rules is not None
    owned = owned_base(state)
    amount = fee_adjusted_sell_amount(owned, rules.amount_tick, context.sell_fee)
    principal = _n(state["position_principal"])
    _require(principal > 0, "invalid basket TP basis")
    policy = context.profile
    if policy.local_tp != "fixed":
        _require("mr_cycle" in state, "missing MR cycle for local TP")
        policy = policy.with_step(state["mr_cycle"]["step"])
    unit_cost = principal / owned
    if (
        policy.lower_entry
        and 0 < amount < owned
        and (context.sell_fee.currency != "BASE" or not context.sell_fee.rate)
        and mr_cost_method(state) == "fifo_v1"
    ):
        # A coarser amount tick can leave part of the newest lot unoffered.
        # Price the same FIFO prefix as the sweep, without posting a sale.
        _, offered = mr_sale_basis(state, amount, context.cost_quantum)
        unit_cost = offered / amount
    price = take_profit(rules, unit_cost, policy.tp_factor)
    if policy.lift_open_grid and (origin := state.get("mr_sell_origin")):
        # Use the actual rounded TP after the last BUY. Applying the ratio to
        # the last *lifted* tick would compound upwards rounding on every move.
        price = rules.round(
            _n(origin["price"]) * _n(state["anchor"]) / _n(origin["anchor"]), up=True
        )
    # Never move an own BUY to resolve a collision. Use the ordinary
    # TP calculation on that limit, without changing the inventory basis.
    head = max(highest_buy(state), _n(state.get("planned_buy_head", "0")))
    if price <= head:
        price = take_profit(rules, head, policy.tp_factor)
    _require(
        rules.fits(price, amount, max_amount=context.sell_max_amount),
        "confirmed inventory is not sellable at the configured TP",
    )
    fee = context.sell_fee.estimate(price, amount)
    required = amount + (fee if context.sell_fee.currency == "BASE" else ZERO)
    _require(required <= owned, "SELL fee exceeds owned base")
    return price, amount, required, fee


def _funding_refusal(
    state: dict[str, Any], context: Context, anchor: Fraction, ceiling: Fraction
) -> EngineError:
    if context.mr_funding is not None and not state["lots"] and not state.get("mr_replace"):
        # Keep only the unposted plan. It owns no funds, orders or frozen cycle.
        review, release = context.mr_funding
        state["mr_unfunded"] = dict(
            anchor=money(anchor), ceiling=money(ceiling), review=review, release=release
        )
    return EngineError("waiting for complete grid funding and fees")


def spread_ok(bid: Fraction, ask: Fraction, maximum: Fraction) -> bool:
    """Compare the spread at a common denominator, both at admission and dispatch."""
    if type(bid) is type(ask) is type(maximum) is Fraction:
        low = bid.numerator * ask.denominator
        high = ask.numerator * bid.denominator
        return 0 < low <= high and (high - low) * maximum.denominator <= low * maximum.numerator
    return bid > 0 and ask >= bid and ask - bid <= bid * maximum


def _full_grid(
    state: dict[str, Any],
    context: Context,
    *,
    lift_levels: list[int] | None = None,
    replacing_buys: int = 0,
) -> list[dict[str, Any]]:
    book, rules = context.book, context.rules
    _require(book is not None and rules is not None, "fresh eligible book required")
    assert book is not None and rules is not None
    bid, ask = _n(book["bid"]), _n(book["ask"])
    _require(spread_ok(bid, ask, context.max_spread), "fresh eligible book required")
    # Grid admission changes only top-level fields and appends new orders.
    # Keep old orders, fills and lots read-only, including on a failed retry.
    candidate = state.copy()
    reseed = bool(candidate.get("sweep_reseed", False))
    seed = reseed or (candidate["round_id"] == 1 and not candidate["lots"])
    previous = candidate.get("last_executed_sell_price")
    anchor = (
        _n(previous)
        if not reseed and candidate["round_id"] > 1 and previous is not None
        else rules.round(ask if context.seed_at_ask else bid, up=True)
    )
    policy = context.profile
    ceiling = bid
    withdrawn = candidate.pop("mr_withdrawn", None) if policy.lower_entry else None
    if policy.lower_entry:
        seed = False
        replacement = candidate.pop("mr_replace", None)
        pending = candidate.pop("mr_unfunded", None)
        if withdrawn and candidate["lots"]:
            _require(
                not replacement
                and all(terminal(o) or o["side"] == "sell" for o in candidate["orders"]),
                "MR withdrawal is not final",
            )
            anchor = _n(candidate["anchor"])
        else:
            _require(
                not candidate["lots"] and all(terminal(o) for o in candidate["orders"]),
                "MR requires a reconciled empty ladder",
            )
        if replacement:
            anchor = _n(replacement)
            _require(anchor <= bid, "rise lost before replacement")
        elif not candidate["lots"]:
            if reseed or candidate["round_id"] == 1 or previous is None:
                anchor = bid
            # A completed sale starts the cap. While flat, each funded
            # re-entry or confirmed uplift establishes the next cap. Keep
            # the actual SELL price separate for execution history.
            if policy.cap_reentry and (
                candidate.pop("mr_cap_pending", False) or (reseed and previous is not None)
            ):
                _require(previous is not None, "missing completed MR exit price")
                cap = candidate["anchor"] if candidate["phase"] == "grid_pending" else previous
                anchor = min(bid, _n(cap))
            if pending:
                if context.mr_funding is None:
                    raise EngineError("waiting for ranked funding")
                review, release = context.mr_funding
                anchor = _n(pending["anchor"])
                if review != pending["review"]:
                    anchor = min(anchor, bid)
                elif release == pending.get("release"):
                    raise EngineError("waiting for complete grid funding and fees")
                else:
                    # A release retries the same plan. Levels already crossed
                    # on a previous attempt stay skipped until the next review.
                    prior = _n(pending["ceiling"])
                    ceiling = min(bid, prior)
                    if bid < prior:
                        # Even crossing the last level (no grid to price)
                        # advances the plan before the next cash check.
                        state["mr_unfunded"] = dict(pending, ceiling=money(ceiling))
            _require("mr_next" in candidate, "missing MR ranking evidence")
            candidate["mr_cycle"] = dict(candidate["mr_next"])
        policy = policy.with_step(candidate["mr_cycle"]["step"])
        candidate.pop("mr_rise", None)
    # The MR ranking estimate includes every minimum lot. At placement only,
    # skip levels over exchange size/notional maxima, never to fit a wallet.
    terms = None
    if (
        not (withdrawn and candidate["lots"])
        and context.buy_fee.currency == "QUOTE"
        and type(rules) is Rules
        and type(context.buy_fee) is Fee
    ):
        # Rules can change in place. Snapshot their scalar values, never the object.
        terms = (
            policy,
            tuple(vars(rules).items()),
            anchor,
            seed,
            ceiling,
            context.buy_fee,
            context.base_quantum,
            context.quote_quantum,
        )
    floor = context._grid_floor
    priced = context._priced_grid
    if priced is not None and (terms is None or priced.terms != terms[:6]):
        priced = None
    if floor is None or floor.terms != terms:
        floor = None
        levels = (
            priced.levels
            if priced is not None
            else tuple(
                full_grid(policy, rules, anchor, seed, ceiling, require_all=not policy.lower_entry)
            )
        )
    else:
        levels = floor.levels
        priced = None
    if policy.lower_entry and replacement:
        _require(levels[0].level == 1, "MR uplift requires an eligible first BUY")
    if withdrawn and candidate["lots"]:
        # Resume this cycle below its deepest fill, even when that fill
        # arrived during cancellation. Never add a second lot at a level.
        allowed = set(withdrawn)
        previous_buys = [
            o
            for o in candidate["orders"]
            if o["round_id"] == candidate["round_id"] and o["side"] == "buy"
        ]
        deepest = max((o["level"] for o in previous_buys if _n(o["filled"])), default=0)
        if lift_levels:
            levels = tuple(x for x in levels if x.level >= lift_levels[0])
            _require(
                lift_levels[0] > deepest and [x.level for x in levels] == lift_levels,
                "open MR lift changed the remaining ladder",
            )
        else:
            remaining_levels = {o["level"] for o in previous_buys if o["id"] in allowed}
            levels = tuple(x for x in levels if x.level > deepest and x.level in remaining_levels)
        if not levels:
            state.pop("mr_withdrawn")
            return []
    _require(
        context.buy_slots is None or len(levels) <= context.buy_slots + replacing_buys,
        "waiting for complete grid command capacity",
    )
    working: dict[int, dict[str, Any]] = {}
    for order in candidate["orders"]:
        if not terminal(order):
            _require(order["id"] not in working, "duplicate working order identity")
            working[order["id"]] = order
    held = {lot["order_id"] for lot in candidate["lots"]}
    held.update(o["id"] for o in working.values() if o["side"] == "buy")
    _require(len(held) + len(levels) <= context.max_lots, "complete grid exceeds lot capacity")
    sells = sum(o["side"] == "sell" for o in working.values())
    _require(sells <= 1, "multiple possibly-active SELLs")
    _require(
        len(working) + len(levels) + (sells == 0) <= context.max_open_orders,
        "complete grid exceeds order capacity",
    )
    # Cancellation frees an open slot but retains its history row. Count the
    # BUYs omitted by a replacement estimate and leave room for the next TP.
    _require(
        len(candidate["orders"]) + replacing_buys + len(levels) + 1 <= context.order_limit,
        ORDER_HISTORY_FULL,
    )
    commands: list[dict[str, Any]] = []
    committed = _n(candidate["position_cost"])
    for order in working.values():
        if order["side"] == "buy":
            committed += _n(order["price"]) * (_n(order["amount"]) - _n(order["filled"])) + _n(
                order["acquisition_fee"]
            )
    # The candidate is private and no fills can interleave. Every new BUY
    # consumes its full, unspent principal plus the same fee as its reservation.
    reserved_quote = _reserved_working(candidate, context, "QUOTE", working)
    available = _available_quote(candidate, context, reserved_quote)
    if floor is not None and floor.rejects(candidate, context, available, committed):
        raise _funding_refusal(state, context, anchor, ceiling)
    remaining = available
    candidate["orders"] = state["orders"].copy()
    for offset, level in enumerate(levels):
        index, price, amount = level.level, level.price, level.amount
        _require(
            context.lower_price <= price <= context.upper_price,
            "complete grid exceeds configured price range",
        )
        fee = priced.fees[offset] if priced is not None else context.buy_fee.estimate(price, amount)
        gross = price * amount
        cash = gross + (fee if context.buy_fee.currency == "QUOTE" else ZERO)
        if cash > remaining:
            if terms is not None:
                context._grid_floor = _GridFloor(
                    terms, levels, len(commands) + 1, available - remaining + cash
                )
            raise _funding_refusal(state, context, anchor, ceiling)
        _require(
            context.buy_fee.currency != "BASE" or fee < amount,
            "BUY fee consumes its entire minimum lot",
        )
        acquisition_fee = (
            ZERO if context.buy_fee.currency == "BASE" else context.buy_fee.quote_cost(fee, price)
        )
        committed += gross + acquisition_fee
        _require(
            committed <= context.max_quote_committed,
            "waiting for complete grid allocation capacity",
        )
        remaining -= cash
        reserves = {"QUOTE": cash}
        if context.buy_fee.currency not in {"BASE", "QUOTE"}:
            reserves[context.buy_fee.currency] = fee
        order = _new_order(
            candidate,
            context,
            True,
            "ladder" if index else "seed",
            price,
            amount,
            reserves,
            index or None,
            acquisition_fee,
            working_count=len(working) + len(commands),
        )
        if not index:
            candidate["seed_id"] = order["id"]
        commands.append(_command(candidate, "PlaceLimit", order=order, order_type="limit"))
    if sells:
        current = next(o for o in working.values() if o["side"] == "sell")
        if not current["acknowledged"] and "planned_buy_head" in state:
            return []
        if levels[0].price >= _n(current["price"]):
            if not current["acknowledged"] or current["cancel_requested"]:
                return []
            # This complete, funded ladder is still a proposal. Replace the
            # old SELL first, then recheck the ladder with the funds then free.
            state["planned_buy_head"] = money(levels[0].price)
            state["sell_dirty"] = True
            return []
    candidate.pop("planned_buy_head", None)
    candidate["anchor"] = money(anchor)
    candidate["sweep_full_grid_placed"] = True
    candidate.pop("sweep_reseed", None)
    candidate["phase"] = "accumulating" if candidate["lots"] else "grid_pending"
    candidate["ladder_credits"] = 0
    state.clear()
    state.update(candidate)
    return commands


def _plan(
    state: dict[str, Any],
    context: Context,
    *,
    defer_grid: bool = False,
    order_start: int = 0,
    checked_sell: dict[str, Any] | None = None,
) -> Transition:
    result = Transition(state)
    commands, notices = result.commands, result.notices

    def cancel_working(buys_only: bool) -> None:
        ids = [
            order["id"]
            for order in _order_tail(state, order_start)
            if not terminal(order) and (not buys_only or order["side"] == "buy")
        ]
        for order_id in ids:
            _cancel(state, order_id, commands)

    if state["mode"] == "hold_inventory":
        cancel_working(False)
        notices.append("inventory held; reconciliation continues")
        return result
    if state["phase"] == "draining" or state["mode"] in {
        "retiring",
        "portfolio_exit",
        "exit_blocked",
    }:
        cancel_working(True)
        if state["phase"] == "draining":
            if any(o["side"] == "buy" and not terminal(o) for o in _order_tail(state, order_start)):
                notices.append("draining_unresolved_BUYs")
                return result
            if state["reconcile_reason"] is not None:
                notices.append(state["reconcile_reason"])
                return result
            state["anchor"] = None
            if state["lots"]:
                weighted = ZERO
                for lot in state["lots"]:
                    weighted = decimal96(
                        weighted + decimal96(_n(lot["quantity"]) * _n(lot["execution_price"]))
                    )
                state["anchor"] = money(decimal96(weighted / owned_base(state)))
            state["round_id"] = _next(state["round_id"])
            state.pop("mr_withdrawn", None)
            state.pop("planned_buy_head", None)
            state["phase"] = "accumulating" if state["lots"] else "inactive"
            state["seed_id"] = None
            state["next_level"] = 1
            state["sweep_full_grid_placed"] = False
            state["ladder_credits"] = 3 if state["lots"] else 0
            state["sell_dirty"] = bool(state["lots"])
            state["replacements"] = 0
    if state["reconcile_reason"] is not None:
        notices.append(state["reconcile_reason"])
        return result
    if (
        state["config_revision"] != context.config_revision
        or state["market_generation"] != context.generation
    ):
        blocked = _block(state, "stale_config_or_market_generation", True)
        blocked.commands = commands + blocked.commands
        return blocked
    if (
        context.now_ms >= context.rules_change_ms
        or not context.fresh(context.rules_observed_ms)
        or not context.fresh(context.fees_observed_ms)
    ):
        notices.append("stale_market_or_fee_facts")
        return result
    if (
        context.book is None
        or not context.fresh(context.book["observed_ms"])
        or context.book.get("generation", context.generation) != context.generation
    ):
        notices.append("fresh eligible book required")
        return result
    if state["mode"] in {"portfolio_exit", "exit_blocked"}:
        notices.append("portfolio_supervision_required")
        return result
    if state["seed_id"] is not None:
        seed = _order(state, state["seed_id"])
        if terminal(seed) and _n(seed["filled"]) > 0 and state["anchor"] is None:
            state["anchor"] = money(decimal96(_n(seed["gross_cost"]) / _n(seed["filled"])))
            state["phase"], state["ladder_credits"] = "accumulating", 3
    sell = checked_sell
    if state["lots"] and sell is None:
        sell = _active_sell(state, order_start)
    if state["lots"] and (sell is None or state["sell_dirty"]):
        try:
            price, amount, required, fee = _take_profit(state, context)
            if sell is not None:
                if amount != _n(sell["amount"]) - _n(sell["filled"]) or price != _n(sell["price"]):
                    # Keep the existing TP while the intended replacement
                    # violates a band or its price reference is unavailable.
                    context.validate_limit(price, amount, False)
                    if (
                        not sell["cancel_requested"]
                        and state["replacements"] >= context.max_replacements
                    ):
                        blocked = _block(state, "SELL replacement bound reached", True)
                        blocked.commands = commands + blocked.commands
                        return blocked
                    if (
                        sell["acknowledged"]
                        and not sell["unknown"]
                        and not sell["cancel_requested"]
                    ):
                        _require(
                            len(state["orders"]) < context.order_limit,
                            ORDER_HISTORY_FULL,
                        )
                    previous_commands = len(commands)
                    _cancel(state, sell["id"], commands)
                    if (
                        len(commands) > previous_commands
                        and commands[previous_commands]["type"] == "Cancel"
                    ):
                        state["replacements"] += 1
                    state["phase"] = "sell_replacing"
                else:
                    state["sell_dirty"] = False
            else:
                reserves = {"BASE": required}
                if context.sell_fee.currency not in {"BASE", "QUOTE"}:
                    reserves[context.sell_fee.currency] = fee
                order = _new_order(state, context, False, "take_profit", price, amount, reserves)
                commands.append(_command(state, "PlaceLimit", order=order, order_type="limit"))
                state["sell_dirty"] = False
                state["phase"] = "accumulating" if state["anchor"] is not None else "seed_pending"
                return result
        except ValueError as error:
            notices.append(str(error))
            return result
    if state["reconcile_reason"] is not None or state["mode"] != "active":
        return result
    if not context.allow_new_exposure:
        notices.append("risk blocks new exposure")
        return result
    if state["phase"] == "sell_replacing":
        return result
    if not state["sweep_full_grid_placed"] or (
        context.profile.lower_entry
        and state.get("mr_withdrawn")
        and state["lots"]
        and all(terminal(o) or o["side"] == "sell" for o in state["orders"])
    ):
        if defer_grid:
            notices.append("waiting for ranked funding")
            return result
        try:
            commands.extend(_full_grid(state, context))
            if state["sell_dirty"] and "planned_buy_head" in state:
                return _plan(state, context, defer_grid=True)
        except ValueError as error:
            notices.append(str(error))
    return result


def _fill_value(event: dict[str, Any]) -> dict[str, Any]:
    fees = event.get("fees")
    _require(isinstance(fees, list), "fill fee evidence missing")
    assert isinstance(fees, list)
    _require(len(fees) <= 16, "fill fee count exceeds bound")
    result = []
    for row in fees:
        currency = row["currency"]
        _require(isinstance(currency, str) and 0 < len(currency) <= 128, "invalid fee currency")
        amount = _n(row["amount"])
        quote_value = None if row.get("quote_value") is None else _n(row["quote_value"])
        _require(
            quote_value is None
            or (amount > 0) - (amount < 0) == (quote_value > 0) - (quote_value < 0),
            "fee conversion sign mismatch",
        )
        result.append(
            {
                "currency": currency,
                "amount": money(amount),
                "quote_value": None if quote_value is None else money(quote_value),
            }
        )
    trade_id = event["trade_id"]
    _require(
        isinstance(trade_id, str) and 0 < len(trade_id) <= 256,
        "missing or oversized execution identity",
    )
    return {
        "scope": deepcopy(event["scope"]),
        "trade_id": trade_id,
        "order_id": _integer(event["order_id"], "invalid allocation order identity", minimum=1),
        "amount": money(_n(event["amount"])),
        "price": money(_n(event["price"])),
        "fees": result,
    }


def mr_cost_method(state: dict[str, Any]) -> str:
    """Legacy open baskets have no per-fill cost. Keep their original basis until flat."""
    if "mr_cost_method" in state:
        _require(state["mr_cost_method"] == "fifo_v1", "unknown MR cost method")
    elif state["lots"]:
        return "legacy_proportional"
    return "fifo_v1"


def validate_mr_inventory(state: dict[str, Any]) -> str:
    method = mr_cost_method(state)
    fifo = method == "fifo_v1"
    basis = principal = ZERO
    for lot in state["lots"]:
        _require(
            ("basis" in lot) == fifo and ("principal" in lot) == fifo,
            "mixed MR cost methods",
        )
        _require(_n(lot["quantity"]) > 0, "invalid MR lot quantity")
        if fifo:
            cost, spent = _n(lot["basis"]), _n(lot["principal"])
            _require(cost >= 0 and spent > 0, "invalid MR lot cost")
            basis += cost
            principal += spent
    if fifo:
        _require(
            basis == _n(state["position_cost"]) and principal == _n(state["position_principal"]),
            "MR lot totals differ from position",
        )
    return method


def _consume_lots(
    state: dict[str, Any], quantity: Fraction, quantum: Fraction, fifo: bool
) -> tuple[Fraction, Fraction]:
    """Return basis including fees and principal for the sold base units."""
    owned = owned_base(state)
    _require(0 < quantity <= owned, "SELL plus fee exceeds bot-owned base")
    basis, principal = _n(state["position_cost"]), _n(state["position_principal"])
    lots = state["lots"]
    if quantity == owned:
        lots.clear()
        return basis, principal
    if fifo:
        basis = principal = ZERO
    else:
        basis = rounded(basis * quantity / owned, quantum)
        principal = rounded(principal * quantity / owned, quantum)
    for index, lot in enumerate(lots):
        held = _n(lot["quantity"])
        if fifo:
            cost, spent = _n(lot["basis"]), _n(lot["principal"])
            if quantity < held:
                # Round only the released share down. Keep all other quanta in the tail.
                released = rounded(cost * quantity / held, quantum)
                released_spent = rounded(spent * quantity / held, quantum)
                lot.update(basis=money(cost - released), principal=money(spent - released_spent))
                cost, spent = released, released_spent
            basis += cost
            principal += spent
        if quantity <= held:
            if quantity < held:
                lot["quantity"] = money(held - quantity)
            del lots[: index + int(quantity == held)]
            return basis, principal
        quantity -= held
    raise EngineError("SELL exceeds bot-owned base")


def _apply_fill(
    original: dict[str, Any], fill: dict[str, Any], context: Context, *, order_start: int = 0
) -> dict[str, Any]:
    old = _order(original, fill["order_id"])
    _require(
        len(original["fills"]) < context.max_fill_records,
        "fill history capacity requires durable checkpoint",
    )
    amount, price = _n(fill["amount"]), _n(fill["price"])
    _exact(amount, context.base_quantum)
    _require(amount > 0 and price > 0, "invalid positive fill amount or price")
    _require(amount <= _n(old["amount"]) - _n(old["filled"]), "fill exceeds order amount")
    _require(
        old["terminal_amount"] is None or _n(old["filled"]) + amount <= _n(old["terminal_amount"]),
        "fill exceeds reported terminal amount",
    )
    _require(not terminal(old), "new fill contradicts proven terminal order")
    buy = old["side"] == "buy"
    _require(
        price <= _n(old["price"]) if buy else price >= _n(old["price"]), "fill violates LIMIT price"
    )
    # Stage the mutable rows. A fee breach can request cancellations on
    # other orders too. The owner's proven terminal prefix, past fills and
    # nested rule/reserve rows are immutable.
    orders = [dict(order) for order in _order_tail(original, order_start)]
    if order_start:
        orders[:0] = original["orders"][:order_start]
    state = dict(
        original,
        orders=orders,
        lots=[dict(lot) for lot in original["lots"]],
        fills=list(original["fills"]),
    )
    base_fee = quote_fee = token_cost = ZERO
    balances = _amounts(state["fee_balances"])
    for fee in fill["fees"]:
        value = _n(fee["amount"])
        if fee["currency"] == "BASE":
            base_fee += value
        elif fee["currency"] == "QUOTE":
            quote_fee += value
        else:
            _require(fee["quote_value"] is not None, "actual third-token fee conversion missing")
            token_cost += _n(fee["quote_value"])
            _exact(value, context.token_quantum)
            balances[fee["currency"]] = balances.get(fee["currency"], ZERO) - value
            _require(balances[fee["currency"]] >= 0, "fee exceeds allocated token funds")
    gross = _exact(amount * price, context.quote_quantum)
    _exact(quote_fee, context.quote_quantum)
    cash, basis = _n(state["quote_cash"]), _n(state["position_cost"])
    principal = _n(state["position_principal"])
    fifo = context.profile.lower_entry and validate_mr_inventory(state) == "fifo_v1"
    state.pop("planned_buy_head", None)
    if context.profile.lift_open_grid:
        # A fill during a withdrawal supersedes the whole price proposal.
        state.pop("mr_open_lift", None)
        state.pop("mr_rise", None)
        if buy or amount == _n(old["amount"]) - _n(old["filled"]):
            state.pop("mr_sell_origin", None)
            state.pop("mr_partial_sell", None)
        else:
            state["mr_partial_sell"] = True
    if buy:
        state.pop("mr_unfunded", None)
        if context.profile.cap_reentry:
            state.pop("mr_cap_pending", None)
        quantity = _exact(amount - base_fee, context.base_quantum)
        _require(quantity > 0, "nonpositive net BUY quantity")
        cash -= gross + quote_fee
        cost = _exact(gross + quote_fee + token_cost, context.quote_quantum)
        basis += cost
        principal += gross
        # Interleaved partial fills of the same BUY must retain their FIFO order.
        existing_lot = (
            None if fifo else next((x for x in state["lots"] if x["order_id"] == old["id"]), None)
        )
        if existing_lot is not None:
            existing = _n(existing_lot["quantity"])
            weighted = decimal96(
                decimal96(
                    decimal96(existing * _n(existing_lot["execution_price"]))
                    + decimal96(quantity * price)
                )
                / (existing + quantity)
            )
            existing_lot.update(
                quantity=money(existing + quantity), execution_price=money(weighted)
            )
        else:
            if fifo:
                _require(cost >= 0, "negative MR lot cost")
                state["mr_cost_method"] = "fifo_v1"
            state["lots"].append(
                {
                    "order_id": old["id"],
                    "quantity": money(quantity),
                    "execution_price": money(price),
                    **({"principal": money(gross), "basis": money(cost)} if fifo else {}),
                }
            )
    else:
        quantity = _exact(amount + base_fee, context.base_quantum)
        consumed_basis, consumed_principal = _consume_lots(
            state, quantity, context.cost_quantum, fifo
        )
        cash += gross - quote_fee
        basis -= consumed_basis
        principal -= consumed_principal
        realized = _exact(gross - quote_fee - token_cost - consumed_basis, context.quote_quantum)
        state["realized_pnl"] = money(_n(state["realized_pnl"]) + realized)
        state["last_executed_sell_price"] = money(price)
        if context.profile.cap_reentry and not state["lots"] and old["role"] == "portfolio_exit":
            state["mr_cap_pending"] = True
    _require(cash >= 0 and basis >= 0, "negative allocated funds or cost basis")
    state.update(
        quote_cash=money(cash),
        position_cost=money(basis),
        position_principal=money(principal),
        fee_balances=_money_rows(balances),
    )
    updated = _order(state, fill["order_id"])
    updated.update(
        filled=money(_n(updated["filled"]) + amount),
        gross_cost=money(_n(updated["gross_cost"]) + gross),
        acknowledged=True,
        unknown=False,
    )
    state["fills"].append(fill)
    state["sell_dirty"] = state["sell_dirty"] or buy
    if old["role"] == "ladder" and _n(old["filled"]) == 0:
        _require(state["ladder_credits"] < 512, "integer outside supported range")
        state["ladder_credits"] += 1
    if not buy and _n(updated["filled"]) == _n(updated["amount"]):
        state["phase"], state["sell_dirty"] = "draining", False
    return state


def _apply_report(state: dict[str, Any], event: dict[str, Any], context: Context) -> bool:
    order = _order(state, event["order_id"])
    cumulative = _exact(_n(event["cumulative"]), context.base_quantum)
    _require(type(event["reconciled"]) is bool, "explicit reconciliation evidence required")
    status, filled = event["status"], _n(order["filled"])
    _require(cumulative >= 0, "invalid cumulative amount")
    _require(cumulative <= _n(order["amount"]), "order report exceeds requested amount")
    if status == "open":
        if terminal(order):
            _require(not event["reconciled"], "current OPEN report contradicts terminal order")
            return False
        _require(cumulative <= filled, "order report has unposted fills")
        changed = not order["acknowledged"] or order["unknown"]
        order.update(acknowledged=True, unknown=False)
        return bool(changed)
    _require(status in {"canceled", "rejected", "filled"}, "unsupported order status")
    _require(cumulative >= filled, "terminal report contradicts posted fills")
    _require(
        status != "filled" or cumulative == _n(order["amount"]),
        "FILLED report has incomplete amount",
    )
    _require(status != "rejected" or cumulative == 0, "REJECTED report contains executions")
    if terminal(order):
        _require(cumulative == filled, "conflicting terminal report")
        return False
    changed = (
        not order["acknowledged"]
        or order["unknown"]
        or order["terminal_amount"] is None
        or _n(order["terminal_amount"]) != cumulative
        or order["terminal_proven"] != event["reconciled"]
    )
    order.update(
        acknowledged=True,
        unknown=False,
        terminal_amount=money(cumulative),
        terminal_proven=event["reconciled"],
    )
    return bool(changed)


def _fee_breach(state: dict[str, Any], context: Context, reason: str) -> Transition:
    blocked = _block(state, reason, True)
    commands = blocked.commands or [_command(state, "Reconcile", reason=reason)]
    funded, _ = _check_funding(state, context)
    if not funded:
        for order in state["orders"]:
            if not terminal(order) and order["acknowledged"] and not order["unknown"]:
                _cancel(state, order["id"], commands)
    planned = _plan(state, context)
    planned.commands = commands + planned.commands
    return planned


def reduce(state: dict[str, Any], event: dict[str, Any], context: Context) -> Transition:
    return _reduce_owned(deepcopy(state), event, context)


def _reduce_owned(
    state: dict[str, Any],
    event: dict[str, Any],
    context: Context,
    *,
    checked_quote_reserve: Fraction | None = None,
    owner_working_scan: bool = False,
    order_start: int = 0,
    defer_grid: bool = False,
) -> Transition:
    """Mutate owned state; optional proofs apply only to the same exclusive state."""
    if event.get("scope") != state["scope"]:
        return Transition(state, notices=["scope mismatch"], accepted=False)
    applied = False
    checked_quote = None
    working_orders = None
    try:
        _require(
            not ({"BASE", "QUOTE"} & _amounts(state["fee_balances"]).keys()),
            "fee-token funds overlap principal funds",
        )
        active_sell = _active_sell(state, order_start)
        kind = event["type"]
        if kind == "fill":
            fill = _fill_value(event)
            for previous in state["fills"]:
                if previous["trade_id"] == fill["trade_id"]:
                    if _fill_value(previous) == fill:
                        return Transition(state)
                    return _block(state, "conflicting duplicate fill")
            state = _apply_fill(state, fill, context, order_start=order_start)
            applied = True
            order = _order(state, fill["order_id"])
            settlements = 0
            totals: dict[str, Fraction] = {}
            for posted in state["fills"]:
                if posted["order_id"] == order["id"]:
                    settlements += 1
                    for fee in posted["fees"]:
                        totals[fee["currency"]] = totals.get(fee["currency"], ZERO) + _n(
                            fee["amount"]
                        )
            rule = Fee.from_dict(order["fee_rule"])
            if settlements > rule.max_settlements:
                return _fee_breach(state, context, "fee settlement bound exceeded")
            if order["side"] == "sell" and rule.currency == "QUOTE":
                # Quote fees on a SELL come from execution proceeds. A better
                # price increases both the proceeds and the allowed fee.
                expected = rule.estimate(_n(order["gross_cost"]), Fraction(1))
            else:
                expected = rule.estimate(_n(order["price"]), _n(order["amount"]))
            if any(
                amount > (expected if currency == rule.currency else ZERO)
                for currency, amount in totals.items()
            ):
                return _fee_breach(state, context, "actual fee exceeds forecast")
        elif kind == "report":
            if not _apply_report(state, event, context):
                # Only an unchanged report preserves the preceding fill's reserve.
                # A confirmed cancellation can release a partially filled BUY.
                return Transition(state, checked_quote_reserve=checked_quote_reserve)
            applied = True
            order = _order(state, event["order_id"])
            if order["terminal_amount"] is not None and not terminal(order):
                return _block(state, "terminal report requires reconciled trades", True)
        elif kind == "unknown":
            order = _order(state, event["order_id"])
            if terminal(order):
                return Transition(state)
            order["unknown"] = True
            return _block(state, "submission outcome unknown", True)
        elif kind == "cancel_ack":
            _order(state, event["order_id"])
            return Transition(state, notices=["cancel acknowledgement is not terminal proof"])
        elif kind == "control":
            revision = _integer(event["revision"], "invalid control revision or mode", minimum=1)
            mode = event["mode"]
            _require(
                mode
                in {
                    "active",
                    "hold_inventory",
                    "paused",
                    "retiring",
                    "portfolio_exit",
                    "exit_blocked",
                },
                "invalid control revision or mode",
            )
            if revision < state["control_revision"]:
                return Transition(state, notices=["stale control revision"])
            if revision == state["control_revision"]:
                return (
                    Transition(state)
                    if mode == state["mode"]
                    else _block(state, "conflicting control revision")
                )
            state.update(mode=mode, control_revision=revision)
            applied = True
        elif kind == "reconciled":
            revision = _integer(event["revision"], "invalid reconciliation revision")
            config_revision = _integer(
                event["config_revision"], "invalid configuration revision", minimum=1
            )
            generation = _integer(
                event.get("generation", event.get("market_generation")),
                "invalid market generation",
                minimum=1,
            )
            if revision != state["reconcile_revision"]:
                return Transition(state, notices=["stale reconciliation revision"], accepted=False)
            if event.get("expected_reason") != state["reconcile_reason"]:
                return Transition(state, notices=["stale reconciliation assertion"], accepted=False)
            if checked_quote_reserve is None and not owner_working_scan:
                uncertain = any(
                    not terminal(order)
                    and (order["unknown"] or order["terminal_amount"] is not None)
                    for order in state["orders"]
                )
            else:
                working_orders = []
                uncertain = False
                for order in _order_tail(state, order_start):
                    if terminal(order):
                        continue
                    if order["unknown"] or order["terminal_amount"] is not None:
                        uncertain = True
                        break
                    working_orders.append(order)
            if (
                config_revision != context.config_revision
                or generation != context.generation
                or uncertain
            ):
                return _block(state, "reconciliation incomplete")
            funded, checked_quote = _check_funding(
                state, context, checked_quote_reserve, working_orders=working_orders
            )
            if not funded:
                return _block(state, "outstanding reservation exceeds allocated funds")
            state["reconcile_reason"] = None
            state["sell_dirty"] = state["sell_dirty"] or bool(
                state["lots"]
                and (
                    state["config_revision"] != config_revision
                    or state["market_generation"] != generation
                )
            )
            state.update(config_revision=config_revision, market_generation=generation)
            applied = True
        elif kind == "start":
            if state["phase"] != "inactive" or state["orders"]:
                return Transition(state)
        else:
            raise EngineError("unsupported execution event")
        if checked_quote is None or type(state) is not dict or type(state["orders"]) is not list:
            return _plan(state, context, defer_grid=defer_grid, order_start=order_start)
        orders = state["orders"]
        count = len(orders)
        # Only a reconciled event reaches this point. No fill or report
        # could change the SELL between the slot check and this plan.
        result = _plan(
            state,
            context,
            defer_grid=defer_grid,
            order_start=order_start,
            checked_sell=active_sell if working_orders is not None else None,
        )
        # Planning may add orders. Its cancellation requests leave reserves
        # intact until observed terminal, so an unchanged order list can reuse
        # the exact quote reserve checked against funds in this call.
        if result.state["orders"] is orders and len(orders) == count:
            result.checked_quote_reserve = checked_quote
            result.checked_working = working_orders
        return result
    except (ValueError, KeyError, TypeError, ZeroDivisionError) as error:
        return _block(state, str(error), applied)


def place_exit(
    state: dict[str, Any], context: Context, price: Fraction, amount: Fraction
) -> Transition:
    return _place_exit_owned(deepcopy(state), context, price, amount)


def _place_exit_owned(
    state: dict[str, Any], context: Context, price: Fraction, amount: Fraction
) -> Transition:
    price, amount = _n(price), _n(amount)
    _require(state["mode"] in {"portfolio_exit", "exit_blocked"}, "portfolio exit is not latched")
    _require(state["reconcile_reason"] is None, "portfolio exit requires complete reconciliation")
    _require(
        all(terminal(order) for order in state["orders"]),
        "portfolio exit requires terminal previous orders",
    )
    context.validate_limit(price, amount, False)
    fee = context.sell_fee.estimate(price, amount)
    required = amount + (fee if context.sell_fee.currency == "BASE" else ZERO)
    _require(required <= owned_base(state), "portfolio LIMIT exceeds owned inventory")
    reserves = {"BASE": required}
    if context.sell_fee.currency not in {"BASE", "QUOTE"}:
        reserves[context.sell_fee.currency] = fee
    order = _new_order(state, context, False, "portfolio_exit", price, amount, reserves)
    return Transition(state, [_command(state, "PlaceLimit", order=order, order_type="limit")])
