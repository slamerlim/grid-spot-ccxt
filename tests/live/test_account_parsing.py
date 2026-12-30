"""Scalar reuse must never confer trust on a later account observation."""

from decimal import ROUND_DOWN, Decimal, Inexact, InvalidOperation, localcontext

import pytest

from grid.exchange import models, private
from grid.exchange.models import Failure, ReadError, mapping, money, optional_money, token


def test_signed_fees_do_not_admit_negative_order_quantities() -> None:
    assert optional_money("-0.005", signed=True) == Decimal("-0.005")
    with pytest.raises(ReadError):
        optional_money("-0.005")
    assert optional_money("-0.005", signed=True) == Decimal("-0.005")
    assert optional_money("-0.00") == Decimal(0)
    with pytest.raises(ReadError):
        money("-0.00", positive=True)
    assert optional_money(None) is None


def test_exact_optional_value_survives_context_changes() -> None:
    text = "0." + "1234567890" * 9 + "100000"
    with localcontext() as ctx:
        ctx.prec = 2
        ctx.rounding = ROUND_DOWN
        ctx.traps[Inexact] = True
        ctx.traps[InvalidOperation] = False
        value = optional_money(text)
        assert value is not None and value.as_tuple() == Decimal(text).as_tuple()
        with pytest.raises(ReadError):
            optional_money("invalid")
    with localcontext() as ctx:
        ctx.prec = 96
        ctx.traps[InvalidOperation] = True
        assert optional_money(text) is value
        with pytest.raises(ReadError):
            optional_money("invalid")


class Text(str):
    pass


class BinaryFloat(float):
    def __str__(self) -> str:
        raise AssertionError("binary floats must not be converted")


def test_only_exact_bounded_strings_enter_the_cache() -> None:
    assert optional_money("1") == Decimal(1)
    before = models._optional_text.cache_info()
    assert optional_money(1) == optional_money(Decimal(1)) == Decimal(1)
    invalid_values: tuple[object, ...] = (True, 1.0, BinaryFloat(1), Text("1"), [], {}, "0" * 101)
    for invalid in invalid_values:
        with pytest.raises(ReadError) as failure:
            optional_money(invalid)
        assert failure.value.failure == Failure.MALFORMED
    assert models._optional_text.cache_info() == before


def test_bounded_scalar_cache_revalidates_malformed_values() -> None:
    for n in range(8200):
        assert optional_money(str(n)) == Decimal(n)
    before = models._optional_text.cache_info()
    assert before.currsize == before.maxsize == 8192
    for invalid in ("", "NaN", "Infinity", "1e97", "1e-97", "2" * 97):
        for _ in range(2):
            with pytest.raises(ReadError):
                optional_money(invalid)
    assert models._optional_text.cache_info().hits == before.hits


def test_mutated_rows_and_invalid_identifiers_still_reject() -> None:
    key = "g" * 128
    row = {"symbol": "X/USDT", "id": key, "filled": "1", "status": "open"}
    assert mapping(row) is row
    assert private.orders([row], "X/USDT", 1)[0].filled == Decimal(1)
    row["filled"] = "-1"
    with pytest.raises(ReadError):
        private.orders([row], "X/USDT", 1)
    bad_keys: dict[object, str] = {"id": key, 1: "wrong key type"}
    with pytest.raises(ReadError):
        mapping(bad_keys)
    assert token("A-b_0.c:d/USDT") == "A-b_0.c:d/USDT"
    for invalid in ("", key + "x", "a\n", "é", "a b", b"1", 1):
        with pytest.raises(ReadError):
            token(invalid)
