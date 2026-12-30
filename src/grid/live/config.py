"""Admitted C++ sweep configuration and exact order economics for the Python owner.

The formulas mirror sweep_order_policy.hpp. Configuration is deliberately closed:
new research controls need an implemented live meaning before they are admitted.
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
from math import ceil
from math import floor as floor_int
from pathlib import Path
from typing import Any


class ConfigurationError(ValueError):
    pass


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ConfigurationError(message)


def number(value: Any) -> Fraction:
    """Read exact domain values; never accept a binary floating financial input."""
    if isinstance(value, str):
        size = len(value)
        if not 0 < size <= 8192:
            raise ConfigurationError("exact numeric string required")
        # Unusually long exact values still use the same parser, without
        # retaining their input text and large integers in the working set.
        if size > 128:
            return _parsed_number.__wrapped__(value)
        return _parsed_number(value)
    if isinstance(value, Fraction):
        return value
    if type(value) is int:
        return Fraction(value)
    raise ConfigurationError("exact numeric string required")


# Keep a 200-symbol, 18-level grid alongside incoming prices and quantities.
@lru_cache(maxsize=8192)
def _parsed_number(value: str) -> Fraction:
    """Cache validated immutable values, never balances or financial decisions."""
    _require(value.isascii(), "ASCII exact numeric string required")
    if "/" in value:
        _require(re.fullmatch(r"[+-]?\d+/[+-]?\d+", value) is not None, "invalid rational")
    else:
        _require(
            re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", value) is not None,
            "invalid decimal",
        )
        if "e" in value.lower():
            _require(
                len(value) <= 256 and -96 <= int(value.lower().split("e")[1]) <= 96,
                "invalid decimal exponent",
            )
            _require(
                sum(ch.isdigit() for ch in value.lower().split("e")[0]) <= 96,
                "decimal digit bound exceeded",
            )
        elif "." in value:
            _require(len(value.split(".")[1]) <= 4096, "runtime decimal bound")
    try:
        return Fraction(value)
    except (ValueError, ZeroDivisionError) as exc:
        raise ConfigurationError("invalid exact number") from exc


def money(value: Fraction) -> str:
    value = number(value)
    n, d = value.numerator, value.denominator
    if type(value) is Fraction and n.bit_length() <= 320 and d.bit_length() <= 320:
        return str(n) if d == 1 else _render(n, d)
    return _render.__wrapped__(n, d)


@lru_cache(maxsize=8192)
def _render(numerator: int, denominator: int) -> str:
    """Render a reduced ratio. Only bounded integer pairs enter the cache."""
    original = denominator
    twos = fives = 0
    while denominator % 2 == 0:
        denominator //= 2
        twos += 1
    while denominator % 5 == 0:
        denominator //= 5
        fives += 1
    if denominator != 1:
        return f"{numerator}/{original}"
    places = max(twos, fives)
    _require(places <= 10000, "decimal rendering bound exceeded")
    digits = str(abs(numerator) * 2 ** (places - twos) * 5 ** (places - fives))
    if places:
        digits = digits.zfill(places + 1)
        digits = (digits[:-places] + "." + digits[-places:]).rstrip("0").rstrip(".")
    return ("-" if numerator < 0 else "") + digits


def rounded(value: Fraction, tick: Fraction, up: bool = False) -> Fraction:
    _require(value >= 0 and tick > 0, "rounding requires nonnegative value and positive quantum")
    if type(value) is type(tick) is Fraction and type(up) is bool:
        # Whole ticks need only the quotient and remainder of the exact ratio.
        whole, remainder = divmod(
            value.numerator * tick.denominator, value.denominator * tick.numerator
        )
        if not remainder:
            return value
    else:
        ratio = value / tick
        whole, remainder = divmod(ratio.numerator, ratio.denominator)
    return (whole + int(up and remainder != 0)) * tick


def _exponent(value: Fraction) -> int:
    """Floor(log10(abs(value))) without an approximate financial conversion."""
    n, d = abs(value.numerator), value.denominator
    exponent = len(str(n)) - len(str(d))
    if (n < d * 10**exponent) if exponent >= 0 else (n * 10**-exponent < d):
        exponent -= 1
    return exponent


def decimal96(value: Fraction) -> Fraction:
    """The C++ planner's 96 significant digit, half-even compatibility operation."""
    if not value:
        return value
    adjusted = _exponent(value)
    _require(-999 <= adjusted <= 999, "Decimal96 planner exponent unsupported")
    scale = 95 - adjusted
    quantum = Fraction(1, 10**scale) if scale >= 0 else Fraction(10**-scale)
    scaled = abs(value) / quantum
    whole, remainder = divmod(scaled.numerator, scaled.denominator)
    if remainder * 2 > scaled.denominator or (remainder * 2 == scaled.denominator and whole % 2):
        whole += 1
    return whole * quantum * (-1 if value < 0 else 1)


def _integer(value: Any, name: str, lower: int, upper: int) -> int:
    _require(type(value) is int and lower <= value <= upper, f"invalid {name}")
    return int(value)


def _fields(value: Any, allowed: set[str], required: set[str], name: str) -> None:
    _require(isinstance(value, dict), f"{name} must be an object")
    _require(
        not value.keys() - allowed, f"unsupported {name} field: {sorted(value.keys() - allowed)}"
    )
    _require(
        not required - value.keys(), f"missing {name} field: {sorted(required - value.keys())}"
    )


def _exact(value: Any) -> Fraction:
    _require(isinstance(value, str), "configuration financial values must be exact strings")
    return number(value)


def _research_number(value: Any) -> Fraction:
    _require(
        isinstance(value, str) and len(value) <= 256 and "/" not in value,
        "bounded research decimal string required",
    )
    mantissa = value.lower().split("e")[0]
    _require(sum(ch.isdigit() for ch in mantissa) <= 96, "decimal digit bound exceeded")
    return _exact(value)


class Rules:
    def __init__(self, row: dict[str, Any]) -> None:
        common = {"price_mode", "amount_tick", "min_amount", "min_cost", "max_amount", "max_cost"}
        mode = row.get("price_mode")
        _require(mode in {"tick", "significant"}, "unsupported price precision mode")
        precision = {"price_tick"} if mode == "tick" else {"price_digits", "max_price_decimals"}
        _fields(
            row,
            common | precision | {"min_price", "max_price"},
            {"price_mode", "amount_tick", "min_amount", "min_cost"} | precision,
            "market rules",
        )
        self.significant = mode == "significant"
        self.digits = self.max_decimals = 0
        if self.significant:
            self.digits = _integer(row["price_digits"], "price digits", 1, 18)
            self.max_decimals = _integer(row["max_price_decimals"], "price decimals", 0, 18)
            self.price_tick = Fraction(1, 10**self.max_decimals)
        else:
            self.price_tick = _research_number(row["price_tick"])
        self.amount_tick = _research_number(row["amount_tick"])
        self.min_amount = _research_number(row["min_amount"])
        self.min_cost = _research_number(row["min_cost"])
        self.min_price = _research_number(row.get("min_price", "0"))
        self.max_price = _research_number(row.get("max_price", "0"))
        self.max_amount = (
            _research_number(row["max_amount"]) if "max_amount" in row else Fraction(0)
        )
        self.max_cost = _research_number(row["max_cost"]) if "max_cost" in row else Fraction(0)
        self.stride = 1
        _require(
            self.price_tick > 0
            and self.amount_tick > 0
            and self.min_amount >= 0
            and self.min_cost >= 0,
            "invalid market minima or increments",
        )
        _require(self.min_price >= 0, "invalid price minimum")
        for name in ("amount", "cost", "price"):
            if f"max_{name}" in row:
                _require(
                    getattr(self, f"max_{name}") > 0
                    and getattr(self, f"max_{name}") >= getattr(self, f"min_{name}"),
                    f"invalid max_{name}",
                )
        self.minimum_lots = int(
            rounded(max(self.amount_tick, self.min_amount), self.amount_tick, up=True)
            / self.amount_tick
        )

    def round(self, value: Fraction, up: bool = False) -> Fraction:
        _require(value > 0, "positive price required")
        quantum = self.price_tick
        if self.significant:
            exponent = _exponent(value)
            _require(-512 <= exponent < 513, "price exponent outside research bound")
            shift = exponent - self.digits + 1
            quantum = max(quantum, Fraction(10**shift) if shift >= 0 else Fraction(1, 10**-shift))
        return rounded(value, quantum, up)

    def minimum(self, price: Fraction) -> Fraction:
        _require(price > 0, "positive minimum lot cost required")
        tick, cost = self.amount_tick, self.min_cost
        if type(price) is type(tick) is type(cost) is Fraction:
            # Only the ceiling of cost / (price * tick) is needed. Avoid
            # constructing and reducing two intermediate fractions per level.
            numerator = cost.numerator * price.denominator * tick.denominator
            denominator = cost.denominator * price.numerator * tick.numerator
            lots = max(self.minimum_lots, -(-numerator // denominator))
        else:
            cost_lots = cost / (price * tick)
            lots = max(self.minimum_lots, -(-cost_lots.numerator // cost_lots.denominator))
        lots = -(-lots // self.stride) * self.stride
        return tick if lots == 1 and type(tick) is Fraction else lots * tick

    def in_band(self, price: Fraction) -> bool:
        return (not self.min_price or price >= self.min_price) and (
            not self.max_price or price <= self.max_price
        )

    def fits(
        self, price: Fraction, amount: Fraction, *, max_amount: Fraction | None = None
    ) -> bool:
        cap = self.max_amount if max_amount is None else max_amount
        pt, at = self.price_tick, self.amount_tick
        if (
            not self.significant
            and type(price) is type(amount) is type(pt) is type(at) is Fraction
            and type(self.min_amount) is type(cap) is Fraction
            and type(self.min_cost) is type(self.max_cost) is Fraction
            and type(self.stride) is int
            and self.stride > 0
            and pt.numerator > 0
            and at.numerator > 0
        ):
            # Exact multiples on a fixed tick grid. Significant digits have
            # a price-dependent quantum and keep the ordinary rounding path.
            if (
                price.numerator <= 0
                or amount.numerator <= 0
                or (price.numerator * pt.denominator) % (price.denominator * pt.numerator)
                or (amount.numerator * at.denominator)
                % (amount.denominator * at.numerator * self.stride)
                or not self.in_band(price)
                or amount.numerator * self.min_amount.denominator
                < self.min_amount.numerator * amount.denominator
                or cap
                and amount.numerator * cap.denominator > cap.numerator * amount.denominator
            ):
                return False
            # The notional is only compared. Its exact ratio need not be reduced.
            n = price.numerator * amount.numerator
            d = price.denominator * amount.denominator
            return n * self.min_cost.denominator >= self.min_cost.numerator * d and (
                not self.max_cost or n * self.max_cost.denominator <= self.max_cost.numerator * d
            )
        return (
            price > 0
            and amount > 0
            and self.in_band(price)
            and self.round(price) == price
            and rounded(amount, self.amount_tick * self.stride) == amount
            and amount >= self.min_amount
            and price * amount >= self.min_cost
            and (not cap or amount <= cap)
            and (not self.max_cost or price * amount <= self.max_cost)
        )


MR_CEILINGS = {
    "narrow": 4,
    "narrow5": 5,
    "narrow6": 6,
    "narrow7": 7,
    "medium": 8,
    "narrow9": 9,
    "narrow10": 10,
}


def ranked_ceiling(mr: dict[str, Any]) -> int:
    maximum = mr.get("max_step_pct")
    if mr.get("spacing") != "ranked" or type(maximum) is not int or not 4 <= maximum <= 50:
        raise ConfigurationError("unsupported MR paper ranked ceiling")
    return maximum


def _tp_factor(local_tp: str, step: Fraction, fixed: Fraction) -> Fraction:
    if local_tp == "step":
        return 1 + step
    if local_tp == "recover":
        return 1 / (1 - step)
    return 1 + fixed


def _listing_ceiling(mr: dict[str, Any]) -> int:
    study = mr["listing_study_v1"]
    _require(
        isinstance(study, dict)
        and study == {"ceiling": 5, "source": "eqb", "rating": "base", "smooth": True}
        and type(study["ceiling"]) is int
        and study["smooth"] is True,
        "unsupported MR listing study",
    )
    return 5


@dataclass(frozen=True, init=False)
class PairPolicy:
    lower_entry: bool
    local_tp: str
    cap_reentry: bool
    lift_open_grid: bool
    max_step_pct: int
    step: Fraction
    tp: Fraction
    ratio: Fraction
    tp_factor: Fraction
    floor_factor: Fraction
    depth: int

    def __init__(self, row: dict[str, Any]) -> None:
        step = _research_number(row["step_pct"]) / 100
        tp = _research_number(row["tp_pct"]) / 100
        _require(
            Fraction(1, 200) <= step <= Fraction(1, 10)
            and Fraction(1, 50) <= tp <= Fraction(3, 20),
            "configuration outside approved parameter range",
        )
        depth = _research_number(row.get("grid_depth_pct", "60"))
        _require(depth in range(30, 61, 5), "grid depth outside approved five-point matrix")
        mr = row.get("mr_v1", {})
        _require(isinstance(mr, dict), "invalid MR policy")
        local_tp = mr.get("local_tp", "fixed")
        _require(local_tp in ("fixed", "step", "recover"), "unsupported MR local TP")
        if "lift_open_grid" in mr:
            _require(
                mr["lift_open_grid"] is True
                and mr.get("local_tp") == "fixed"
                and mr.get("cap_reentry") is True
                and mr.get("lower_entry") is True
                and mr.get("trail_minimum") is True
                and type(mr.get("trail_minutes")) is int
                and mr["trail_minutes"] == 5,
                "unsupported MR open-grid lift",
            )
        ranked = mr.get("spacing") == "ranked" or "max_step_pct" in mr
        ceiling = ranked_ceiling(mr) if ranked else 10
        if "listing_study_v1" in mr:
            ceiling = _listing_ceiling(mr)
        for name, value in {
            "lower_entry": "mr_v1" in row,
            "local_tp": local_tp,
            "cap_reentry": mr.get("cap_reentry") is True,
            "lift_open_grid": "lift_open_grid" in mr,
            "max_step_pct": ceiling,
            "step": step,
            "tp": tp,
            "ratio": 1 - step,
            "tp_factor": _tp_factor(local_tp, step, tp),
            "floor_factor": (100 - depth) / 100,
            "depth": int(depth),
        }.items():
            object.__setattr__(self, name, value)

    def with_step(self, step: int) -> PairPolicy:
        _require(
            self.lower_entry and type(step) is int and 3 <= step <= self.max_step_pct,
            "unsupported MR step",
        )
        # Only a derived cycle can exceed the fixed study's 10% input bound.
        actual = Fraction(step, 100)
        if actual == self.step:
            return self
        policy = copy.copy(self)
        object.__setattr__(policy, "step", actual)
        object.__setattr__(policy, "ratio", 1 - actual)
        object.__setattr__(policy, "tp_factor", _tp_factor(self.local_tp, actual, self.tp))
        return policy


@dataclass(frozen=True)
class BuyLevel:
    level: int
    price: Fraction
    amount: Fraction


@lru_cache(maxsize=64)
def factors(ratio: Fraction) -> tuple[Fraction, ...]:
    wide = ratio < Fraction(9, 10)
    _require(
        Fraction(1, 2) <= ratio <= Fraction(199, 200)
        and (not wide or (ratio * 100).denominator == 1),
        "invalid grid ratio",
    )
    result = [Fraction(1)]
    for _ in range(184):
        result.append(result[-1] * ratio)
        # C++ wide_grid_factors includes one sentinel below the 60% floor.
        if wide and result[-1] < Fraction(2, 5):
            break
    return tuple(result)


def take_profit(rules: Rules, unit_principal: Fraction, factor: Fraction) -> Fraction:
    _require(unit_principal > 0 and factor > 1, "invalid basket TP basis")
    return rules.round(unit_principal * factor, up=True)


def minimum_amount(rules: Rules, price: Fraction) -> Fraction:
    return rules.minimum(price)


def ranking_cost(policy: PairPolicy, rules: Rules, anchor: Fraction) -> Fraction:
    if not rules.in_band(anchor):
        return Fraction(0)
    floor, preceding = anchor * policy.floor_factor, anchor
    cost = Fraction(0) if policy.lower_entry else anchor * rules.minimum(anchor)
    tick = rules.price_tick if type(rules) is Rules and not rules.significant else None
    if (
        type(policy) is PairPolicy
        and type(anchor)
        is type(tick)
        is type(policy.ratio)
        is type(policy.floor_factor)
        is Fraction
        and type(rules.amount_tick) is type(rules.min_cost) is Fraction
        and type(rules.min_price) is type(rules.max_price) is Fraction
        and type(rules.minimum_lots) is type(rules.stride) is int
        and anchor > 0
        and tick > 0
        and rules.amount_tick > 0
        and rules.min_cost >= 0
        and rules.minimum_lots >= 1
        and rules.stride > 0
    ):
        # Sum exact ladder notionals in whole price and amount ticks.
        unit = tick * rules.amount_tick
        minimum_notional = ceil(rules.min_cost / unit)
        quote_ticks = anchor / tick
        preceding_ticks = ceil(quote_ticks)
        floor_ticks = ceil(floor / tick)
        min_ticks = ceil(rules.min_price / tick)
        max_ticks = floor_int(rules.max_price / tick) if rules.max_price else None
        units = 0
        for factor in factors(policy.ratio)[1:]:
            ticks = (quote_ticks.numerator * factor.numerator) // (
                quote_ticks.denominator * factor.denominator
            )
            if ticks <= 0 or ticks < floor_ticks:
                break
            if ticks >= preceding_ticks:
                continue
            if ticks < min_ticks or (max_ticks is not None and ticks > max_ticks):
                return Fraction(0)
            # For an integer tick count p, ceil(c / p) equals ceil(ceil(c) / p).
            lots = max(rules.minimum_lots, -(-minimum_notional // ticks))
            units += ticks * (-(-lots // rules.stride) * rules.stride)
            preceding_ticks = ticks
        return (cost + units * unit) * Fraction(501, 500)
    anchor_ticks = (
        anchor / tick
        if type(anchor) is type(tick) is Fraction and anchor > 0 and tick > 0
        else None
    )
    for factor in factors(policy.ratio)[1:]:
        if anchor_ticks is None:
            price = rules.round(anchor * factor)
        else:
            assert tick is not None
            # Only the whole tick count is needed. The unrounded product
            # can be divided exactly before constructing the rounded price.
            ticks = (anchor_ticks.numerator * factor.numerator) // (
                anchor_ticks.denominator * factor.denominator
            )
            price = ticks * tick
        if price <= 0 or price < floor:
            break
        if price < preceding:
            if not rules.in_band(price):
                return Fraction(0)
            cost += price * rules.minimum(price)
            preceding = price
    return cost * Fraction(501, 500)


def full_grid(
    policy: PairPolicy,
    rules: Rules,
    anchor: Fraction,
    seed: bool,
    fresh_quote: Fraction,
    *,
    require_all: bool = False,
) -> list[BuyLevel]:
    _require(anchor > 0 and fresh_quote > 0, "positive grid anchor and quote required")
    result: list[BuyLevel] = []
    if seed:
        amount = rules.minimum(anchor)
        _require(rules.fits(anchor, amount), "seed violates current market rules")
        result.append(BuyLevel(0, anchor, amount))
    floor, preceding = anchor * policy.floor_factor, anchor
    for level, factor in enumerate(factors(policy.ratio)[1:], 1):
        price = rules.round(anchor * factor)
        if price <= 0 or price < floor:
            break
        if price >= preceding:
            continue
        amount = rules.minimum(price)
        if price >= fresh_quote:
            continue
        _require(rules.in_band(price), "complete grid exceeds market price range")
        if not rules.fits(price, amount):
            _require(not require_all, "complete grid violates current market rules")
            continue
        result.append(BuyLevel(level, price, amount))
        preceding = price
    _require(bool(result), "no eligible BUY levels")
    return result


def validate_configuration(configuration: Any) -> dict[str, Any]:
    required = {
        "schema",
        "mode",
        "live_enabled",
        "profile",
        "venues",
        "max_markets",
        "max_active_allocations",
        "max_pending_commands",
        "max_quote_per_symbol",
        "max_spread",
        "book_age_ms",
        "rules_age_ms",
        "max_replacements",
        "paper_buy_fee",
        "paper_sell_fee",
    }
    _fields(
        configuration,
        required | {"python_core_sha256", "instrument_policy_sha256", "supervision", "simulation"},
        required,
        "runtime",
    )
    config: dict[str, Any] = copy.deepcopy(configuration)
    _require(
        config["schema"] in {"grid-native-runtime-v1", "grid-python-runtime-v1"}
        and config["mode"] == "paper"
        and config["live_enabled"] is False,
        "only explicit disabled paper configuration is admitted",
    )
    for name in ("python_core_sha256", "instrument_policy_sha256"):
        if name in config:
            _require(
                isinstance(config[name], str)
                and re.fullmatch("[0-9a-f]{64}", config[name]) is not None,
                "invalid source hash",
            )
    profile = config["profile"]
    _fields(
        profile,
        {
            "schema",
            "configuration",
            "strategy_plan_options",
            "live_enabled",
            "note",
            "provenance",
            "scope",
            "selected_result_uid",
            "status",
        },
        {"configuration", "strategy_plan_options"},
        "profile",
    )
    if "schema" in profile:
        _require(
            profile["schema"] == "grid-live-profile-selection-v1", "unsupported profile schema"
        )
    if "live_enabled" in profile:
        _require(profile["live_enabled"] is False, "profile must disable live trading")
    if "scope" in profile:
        scope = profile["scope"]
        _fields(
            scope,
            {"initial_venues", "quote", "scan", "spot_only"},
            {"initial_venues", "quote", "scan", "spot_only"},
            "profile scope",
        )
        _require(
            scope["quote"] == "USDT"
            and scope["spot_only"] is True
            and scope["scan"] == "all_eligible_active_symbols",
            "unsupported profile scope",
        )
        _require(
            isinstance(scope["initial_venues"], list)
            and all(isinstance(v, str) and v for v in scope["initial_venues"]),
            "invalid initial venue roster",
        )
    row, options = profile["configuration"], profile["strategy_plan_options"]
    fields = {
        "id",
        "step_pct",
        "tp_pct",
        "grid_depth_pct",
        "exchange_tp_pct",
        "global_tp_pct",
        "prepost_full_grid_v1",
        "independent_minute_tp_cycles_v1",
        "portfolio_selection_v1",
        "tp_freshness_v1",
        "record_portfolio_phases_v1",
    }
    mr = row.get("mr_v1") if isinstance(row, dict) else None
    _fields(
        row,
        fields | ({"mr_v1", "equity_tp_v1"} if mr is not None else set()),
        fields
        - {"grid_depth_pct", "exchange_tp_pct", "global_tp_pct", "record_portfolio_phases_v1"},
        "strategy",
    )
    _identity(row["id"])
    policy = PairPolicy(row)
    _require(
        (policy.step * 200).denominator == 1 and (policy.tp * 200).denominator == 1,
        "configuration outside approved half-point matrix",
    )
    for name in ("exchange_tp_pct", "global_tp_pct"):
        if row.get(name) is not None:
            value = _research_number(row[name]) * 2
            _require(
                value.denominator == 1 and 4 <= value <= 30,
                "aggregate TP outside approved half-point matrix",
            )
    for name in ("prepost_full_grid_v1", "independent_minute_tp_cycles_v1"):
        _require(row[name] is True, f"unsupported strategy option {name}")
    _require(row["tp_freshness_v1"] == "portfolio", "unsupported TP freshness")
    if "record_portfolio_phases_v1" in row:
        _require(type(row["record_portfolio_phases_v1"]) is bool, "invalid phase reporting option")
    selection = row["portfolio_selection_v1"]
    _fields(
        selection,
        {"score", "weight", "top_k", "one_per_venue"},
        {"score", "weight", "top_k"},
        "selection",
    )
    _require(
        selection["score"] in {"sigma", "protected"} and selection["weight"] == "fixed",
        "unsupported selection policy",
    )
    _require(
        "one_per_venue" not in selection or selection["one_per_venue"] is True,
        "explicit venue seats must be true; omit to disable",
    )
    listing_study = mr is not None and "listing_study_v1" in mr
    if mr is not None:
        # Opt-in, finite invented accounts only. No candle-based fill model,
        # stale exit quotes or research funding may enter the paper owner.
        fixed: dict[str, object] = {
            "lower_entry": True,
            "trail_minimum": True,
            "trail_minutes": 5,
            "carry_gaps": True,
            "confirm_minutes": 15,
        }
        if not listing_study and isinstance(options, dict) and "all_quote_listings_v1" in options:
            raise ConfigurationError("unsupported strategy plan: catalogue covers only USDT")
        # A partial legacy policy must never silently select the new ranking.
        wick_keys = {"wick_days", "wick_signal", "wick_rank"}
        legacy_wicks = bool(wick_keys.intersection(mr))
        ranked = mr.get("spacing") == "ranked"
        if legacy_wicks:
            fixed["wick_rank"] = True
            keys = set(fixed) | {"spacing", "sigma_days"} | wick_keys
            _fields(
                mr,
                keys | {"local_tp", "cap_reentry", "max_step_pct", "lift_open_grid"},
                keys,
                "MR paper",
            )
        else:
            fixed.update(sigma_days=90, local_tp="fixed", cap_reentry=True, lift_open_grid=True)
            keys = set(fixed) | {"spacing"}
            if listing_study:
                keys.add("listing_study_v1")
            _fields(mr, keys, keys, "MR paper")
        if listing_study:
            _require(
                not legacy_wicks
                and mr["spacing"] == "narrow9"
                and policy.tp == Fraction(8, 100)
                and policy.depth == 60
                and isinstance(options, dict)
                and options.get("all_quote_listings_v1") is True
                and "usdt_listings_v1" not in options,
                "unsupported MR EQB listing study profile",
            )
        elif not legacy_wicks:
            _require(
                mr["spacing"] in ("narrow", "narrow9")
                and policy.tp * 100 in (6, 8)
                and policy.depth == 60
                and isinstance(options, dict)
                and options.get("usdt_listings_v1") is True,
                "unsupported MR listing profile",
            )
        elif mr.get("local_tp") == "fixed":
            # F01–F24 top-portfolio comparisons. Only the BUY spacing changes
            # with rank or listings. Venue-half selection has different ranks.
            short = (mr["sigma_days"], mr["wick_days"], mr["wick_signal"]) == (7, 30, "either")
            long = (mr["sigma_days"], mr["wick_days"]) == (90, 60)
            if ranked:
                valid = policy.tp * 100 == 8 and (
                    short
                    and policy.max_step_pct in (4, 5, 7, 10)
                    or long
                    and policy.max_step_pct in (10, 20, 30, 50)
                )
            else:
                valid = mr["spacing"] == "narrow" and (
                    short and policy.tp * 100 in (4, 6, 8) or long and policy.tp * 100 == 8
                )
            _require(
                valid
                and policy.cap_reentry
                and policy.depth == 60
                and isinstance(options, dict)
                and options.get("usdt_listings_v1") is True,
                "unsupported MR fixed SELL comparison",
            )
        elif ranked:
            _require(
                policy.cap_reentry
                and policy.local_tp == "step"
                and policy.depth == 60
                and mr["sigma_days"] == 90
                and mr["wick_days"] == 60
                and isinstance(options, dict)
                and options.get("usdt_listings_v1") is True,
                "unsupported MR paper ranked profile",
            )
        elif "local_tp" in mr or "cap_reentry" in mr:
            _require(
                policy.local_tp in ("step", "recover")
                and mr["spacing"] in ("narrow", "narrow5", "narrow6")
                and mr.get("cap_reentry", True) is True,
                "unsupported MR reentry profile",
            )
        _require(
            config["schema"] == "grid-python-runtime-v1"
            and row.get("equity_tp_v1") is True
            and policy.step == Fraction(3, 100)
            and row.get("exchange_tp_pct") is not None
            and row.get("global_tp_pct") is not None
            and selection["score"] == "protected"
            and selection.get("one_per_venue") is True
            and all(type(mr[k]) is type(v) and mr[k] == v for k, v in fixed.items())
            and (ranked or mr["spacing"] in MR_CEILINGS)
            and type(mr["sigma_days"]) is int
            and mr["sigma_days"] in (7, 30, 90)
            and (
                not legacy_wicks
                or (
                    (mr["wick_signal"] == "either" or ranked and mr["wick_signal"] == "up")
                    and type(mr["wick_days"]) is int
                    and mr["wick_days"] in (7, 14, 30, 60, 90, 180)
                )
            ),
            "unsupported MR paper profile",
        )
    top = _integer(selection["top_k"], "top K", 1, 220 if mr else 200)
    expected = {
        "execution_model": "limit_orders_v1",
        "matrix_kind": "aggregate_tp_v1",
        "grid_buy_policy_v2": "skip",
        "observed_bars_v1": True,
        "release_closed_pairs_on_global_tp_v1": True,
        "release_closed_pairs_on_venue_tp_v1": True,
        "reprice_sell_on_new_minute_v1": True,
        "reprice_sell_on_scope_tp_v1": True,
    }
    # The funded MR study uses only USDT listings over the preceding 30 days.
    # Omitted policy keeps the original mixed-quote paper replay semantics.
    if listing_study:
        expected["all_quote_listings_v1"] = True
        expected["listing_days_v1"] = 30
    elif mr is not None and isinstance(options, dict) and "usdt_listings_v1" in options:
        expected["usdt_listings_v1"] = True
        if "listing_days_v1" in options:
            expected["listing_days_v1"] = 30
    _fields(
        options,
        set(expected) | {"selection_review_minutes"},
        set(expected) | {"selection_review_minutes"},
        "strategy plan",
    )
    for name, expected_value in expected.items():
        _require(
            type(options[name]) is type(expected_value) and options[name] == expected_value,
            f"unsupported strategy plan option {name}",
        )
    interval = _integer(options["selection_review_minutes"], "review interval", 15, 240)
    _require(not mr or interval == 60, "MR requires hourly ranking")
    _require(interval in {15, 30, 60, 120, 240}, "invalid review interval")
    _require(interval % 60 == 0, "selection review must use complete hourly feature bars")
    _integer(config["max_markets"], "market limit", top, 100000)
    _integer(config["max_active_allocations"], "allocation limit", top, 100000)
    _integer(config["max_pending_commands"], "command limit", 1, 10000000)
    for name in ("book_age_ms", "rules_age_ms"):
        _integer(config[name], name, 1, 253402300799999)
    _integer(config["max_replacements"], "replacement limit", 1, 2**32 - 1)
    _require(_exact(config["max_quote_per_symbol"]) > 0, "positive symbol funding cap required")
    _require(_exact(config["max_spread"]) >= 0, "nonnegative spread limit required")
    venues = config["venues"]
    _require(isinstance(venues, list) and 0 < len(venues) <= 10000, "invalid venue roster")
    seen: set[str] = set()
    for venue in venues:
        _fields(
            venue,
            {
                "id",
                "account",
                "allocated_usdt",
                "paper_buy_fee",
                "paper_sell_fee",
                "paper_assume_limit_gtc",
                "requests_per_second",
                "request_weights",
            },
            {"id", "account", "allocated_usdt"},
            "venue",
        )
        name, account = _identity(venue["id"]), _identity(venue["account"])
        if "paper_assume_limit_gtc" in venue:
            _require(
                name == "xt"
                and config["schema"] == "grid-python-runtime-v1"
                and "supervision" in config
                and type(venue["paper_assume_limit_gtc"]) is bool,
                "LIMIT/GTC assumption requires supervised XT paper trading",
            )
        _require(
            name != "*" and ":" not in name and ":" not in account,
            "global scope and account/venue separators are reserved",
        )
        _require(name not in seen, "one distinct allocated account per venue required")
        seen.add(name)
        for field in ("paper_buy_fee", "paper_sell_fee"):
            if field in venue:
                _validate_fee(venue[field])
        if "requests_per_second" in venue:
            _integer(venue["requests_per_second"], "venue budget", 1, 100000)
        if "request_weights" in venue:
            weights = venue["request_weights"]
            _fields(
                weights,
                {"market", "history", "book", "place", "cancel", "account"},
                set(),
                "request weights",
            )
            for weight in weights.values():
                _integer(weight, "request weight", 1, 1000)
        _require(_exact(venue["allocated_usdt"]) >= 0, "negative allocated funding")
    for name in ("paper_buy_fee", "paper_sell_fee"):
        _validate_fee(config[name])
    if "simulation" in config:
        _require("supervision" in config, "simulated matching requires supervision")
        sim = config["simulation"]
        sim_fields = {"placement_delay_ms", "cancel_delay_ms", "assumed_ask_size"}
        _fields(sim, sim_fields, sim_fields, "simulation")
        for key in ("placement_delay_ms", "cancel_delay_ms"):
            _integer(sim[key], key, 0, 60000)
        _require(_exact(sim["assumed_ask_size"]) >= 0, "invalid simulated liquidity")
    if "supervision" in config:
        limits = config["supervision"]
        fields = {"exit_timeout_ms", "max_exit_deviation", "account_age_ms", "backup_interval_ms"}
        _fields(limits, fields, fields, "supervision")
        for name in ("exit_timeout_ms", "account_age_ms", "backup_interval_ms"):
            _integer(limits[name], name, 1, 604800000)
        _require(0 <= _exact(limits["max_exit_deviation"]) < 1, "invalid exit deviation")
        for venue in venues:
            _require("requests_per_second" in venue, "supervised venue needs a request budget")
            for name in ("paper_buy_fee", "paper_sell_fee"):
                _require(
                    venue.get(name, config[name])["currency"] in {"BASE", "QUOTE"},
                    "supervised account requires base or quote fees",
                )
    return config


def _validate_fee(fee: Any) -> None:
    fields = {"currency", "rate", "increment", "max_settlements", "quote_per_token"}
    _fields(fee, fields, fields - {"quote_per_token"}, "fee")
    currency = _identity(fee["currency"])
    _require(
        len(currency.encode()) <= 128
        and 0 <= _exact(fee["rate"]) < 1
        and _exact(fee["increment"]) > 0,
        "invalid fee forecast",
    )
    _integer(fee["max_settlements"], "fee settlement bound", 1, 100000)
    conversion = fee.get("quote_per_token")
    _require(
        conversion is not None or currency in {"BASE", "QUOTE"}, "missing fee-token conversion"
    )
    if conversion is not None:
        _require(_exact(conversion) > 0, "positive fee conversion required")


def _identity(value: Any) -> str:
    _require(isinstance(value, str), "invalid runtime identity")
    try:
        size = len(value.encode())
    except UnicodeError as exc:
        raise ConfigurationError("invalid UTF-8 runtime identity") from exc
    _require(
        0 < size <= 256 and not any(ch in value for ch in "\0\r\n\t"),
        "invalid runtime identity",
    )
    return str(value)


def _read_json(path: Path) -> Any:
    _require(path.stat().st_size <= 1024 * 1024, "configuration size bound exceeded")

    def object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            _require(key not in result, "duplicate configuration key")
            result[key] = value
        return result

    return json.loads(path.read_text(), object_pairs_hook=object_pairs)


def load_configuration(path: Path) -> dict[str, Any]:
    config = _read_json(path)
    _require(isinstance(config, dict), "configuration must be an object")
    if "profile_path" in config:
        _require("profile" not in config, "ambiguous embedded and external profile")
        profile_path = config.pop("profile_path")
        _require(isinstance(profile_path, str) and bool(profile_path), "invalid profile path")
        config["profile"] = _read_json((path.parent / profile_path).resolve())
    return validate_configuration(config)
