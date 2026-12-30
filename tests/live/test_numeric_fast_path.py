"""Exact admission remains unchanged on the frequent persisted-string path."""

from __future__ import annotations

import math
import struct
from decimal import Decimal
from fractions import Fraction
from typing import Any

import pytest

from grid.live.config import ConfigurationError, number, rounded
from grid.live.engine import Fee
from grid.live.runtime import price_bits


class FractionSubtype(Fraction):
    pass


class StringSubtype(str):
    pass


class IntegerSubtype(int):
    pass


def test_exact_numeric_subtypes_preserve_value_and_fraction_identity() -> None:
    value = FractionSubtype(17, 23)
    assert number(value) is value
    for text in (StringSubtype("17/23"), "17/23", StringSubtype("17/23")):
        assert number(text) == value
    assert number(17) == Fraction(17)
    assert number(StringSubtype("+1.25e-2")) == Fraction(1, 80)


@pytest.mark.parametrize(
    "value",
    [
        True,
        False,
        1.0,
        Decimal("1"),
        IntegerSubtype(1),
        b"1",
        StringSubtype(""),
        StringSubtype("1/0"),
        StringSubtype("٥"),
        StringSubtype("1_000"),
        StringSubtype("0" * 8193),
    ],
)
def test_numeric_fast_path_keeps_exact_input_rejections(value: Any) -> None:
    for _ in range(2):
        with pytest.raises(ConfigurationError):
            number(value)


def test_execution_fee_uses_the_same_exact_numeric_admission() -> None:
    fee = Fee("QUOTE", Fraction(1, 500), Fraction(1, 10**8), None, 1)
    price: Any = StringSubtype("95.01")
    assert fee.estimate(price, FractionSubtype(2)) == Fraction(9501, 25000)
    invalid: list[Any] = [True, 95.01, Decimal("95.01"), IntegerSubtype(95)]
    for value in invalid:
        with pytest.raises(ConfigurationError):
            fee.estimate(value, Fraction(2))


def test_price_bit_admission_matches_binary32_at_all_exponent_boundaries() -> None:
    for sign_exponent in range(512):
        for mantissa in (0, 1, 2, 0x3FFFFF, 0x400000, 0x7FFFFD, 0x7FFFFE, 0x7FFFFF):
            bits = sign_exponent << 23 | mantissa
            price = struct.unpack("<f", struct.pack("<I", bits))[0]
            if math.isfinite(price) and price > 0:
                assert price_bits(bits) == bits
            else:
                with pytest.raises(ValueError, match="positive finite float32 history price"):
                    price_bits(bits)


@pytest.mark.parametrize("value", [True, False, IntegerSubtype(1), -1, 2**32, 1.0, "1", None])
def test_price_bit_admission_keeps_integer_domain(value: Any) -> None:
    with pytest.raises(ValueError, match="bounded nonnegative integer"):
        price_bits(value)


@pytest.mark.parametrize("up", [True, False])
def test_exact_tick_rounding_above_below_and_on_boundaries(up: bool) -> None:
    for tick in (Fraction(3, 7), Fraction(1, 10**96), Fraction(10**64), Fraction(1)):
        for count in (0, 1, 7, 2**53 + 1, 10**95 + 1):
            for offset in (0, 1, 10**100 - 1):
                value = (count + Fraction(offset, 10**100)) * tick
                expected = (count + int(up and offset != 0)) * tick
                assert rounded(value, tick, up) == expected
                assert rounded(FractionSubtype(value), tick, up) == expected
    for bad_value, bad_tick in ((-1, 1), (0, 0), (0, -1)):
        with pytest.raises(ConfigurationError, match="rounding requires"):
            rounded(Fraction(bad_value), Fraction(bad_tick), up)


@pytest.mark.parametrize("currency", ["BASE", "QUOTE", "TOKEN"])
def test_estimate_matches_exact_settlement_tick_count(currency: str) -> None:
    tick = Fraction(3, 10**8)
    conversion = Fraction(5, 7) if currency == "TOKEN" else None
    for rate in (Fraction(0), Fraction(1, 500), Fraction(1, 3)):
        fee = Fee(currency, rate, tick, conversion, 64)
        for amount in (Fraction(0), Fraction(1, 3), Fraction(15, 10**6), Fraction(10**80)):
            for price in (Fraction(1), Fraction(1234567, 10**9), Fraction(2, 3)):
                units = amount * rate * (1 if currency == "BASE" else price)
                steps = units / (conversion or 1) / tick
                count = -(-steps.numerator // steps.denominator) + (63 if rate else 0)
                assert fee.estimate(price, amount) == count * tick


def test_spread_and_notional_limits_match_exact_arithmetic() -> None:
    from grid.live.engine import spread_ok
    from tests.live.test_config import rules

    epsilon = Fraction(1, 10**96)
    for bid in (Fraction(0), Fraction(1, 7), Fraction(10**80), epsilon):
        for limit in (Fraction(0), Fraction(2, 100)):
            for gap in (-epsilon, Fraction(0), epsilon):
                ask = bid * (1 + limit) + gap
                expected = bid > 0 and ask >= bid and ask - bid <= bid * limit
                assert spread_ok(bid, ask, limit) == expected
                assert spread_ok(FractionSubtype(bid), ask, limit) == expected
    market = rules(
        price_tick="1e-96",
        amount_tick="0.25",
        min_amount="0.5",
        min_cost="1",
        max_cost="3",
        max_amount="1.5",
    )
    market.stride = 2
    for amount in (Fraction(i, 4) for i in range(9)):
        for cap in (None, Fraction(1), Fraction(0)):
            for price in (
                1 - epsilon,
                Fraction(1),
                1 + epsilon,
                2 - epsilon,
                Fraction(2),
                2 + epsilon,
            ):
                expected = market.fits(FractionSubtype(price), amount, max_amount=cap)
                assert market.fits(price, amount, max_amount=cap) == expected
