from __future__ import annotations

from fractions import Fraction
from typing import Any

import pytest

from grid.live.config import ConfigurationError
from grid.live.engine import terminal


@pytest.mark.parametrize(
    "filled,amount",
    [
        ("1", "1"),
        ("1.00", "01"),
        ("1/3", "2/6"),
        ("-0.00", "+0"),
        ("1e-2", "0.010"),
        (Fraction(1, 7), Fraction(2, 14)),
    ],
)
def test_full_quantity_is_terminal_without_optional_fields(filled: Any, amount: Any) -> None:
    assert terminal({"filled": filled, "amount": amount}) is True


@pytest.mark.parametrize(
    "proven,reported,expected",
    [(False, "0.5", False), (True, None, False), (True, "0.50", True), (True, "0.6", False)],
)
def test_partial_quantity_requires_confirmed_matching_terminal_amount(
    proven: bool, reported: str | None, expected: bool
) -> None:
    assert (
        terminal(
            {
                "filled": "1/2",
                "amount": "1",
                "terminal_proven": proven,
                "terminal_amount": reported,
            }
        )
        is expected
    )


@pytest.mark.parametrize("proven", [False, True])
def test_quantity_above_order_amount_is_not_equality(proven: bool) -> None:
    assert (
        terminal({"filled": "2", "amount": "1", "terminal_proven": proven, "terminal_amount": "1"})
        is False
    )


@pytest.mark.parametrize("field", ["filled", "amount"])
@pytest.mark.parametrize("invalid", [None, True, 1.0, "not-a-number", "1/0"])
def test_initial_amounts_are_validated_even_without_terminal_confirmation(
    field: str, invalid: Any
) -> None:
    order = {"filled": "0", "amount": "1", "terminal_proven": False}
    order[field] = invalid
    with pytest.raises(ConfigurationError):
        terminal(order)


def test_terminal_amount_parsing_preserves_short_circuit() -> None:
    assert terminal({"filled": "1", "amount": "1.0", "terminal_amount": "bad"}) is True
    assert terminal({"filled": "0", "amount": "1", "terminal_proven": False}) is False
    order = {"filled": "0", "amount": "1", "terminal_proven": False, "terminal_amount": "bad"}
    assert terminal(order) is False
    order["terminal_proven"] = True
    with pytest.raises(ConfigurationError, match="invalid decimal"):
        terminal(order)


@pytest.mark.parametrize("field", ["filled", "amount", "terminal_amount"])
def test_fraction_subclass_retains_its_equality_dispatch(field: str) -> None:
    comparisons: list[object] = []

    class UnequalFraction(Fraction):
        def __eq__(self, other: object) -> bool:
            comparisons.append(other)
            return False

    order: dict[str, Any] = {
        "filled": Fraction(1),
        "amount": Fraction(2) if field == "terminal_amount" else Fraction(1),
        "terminal_proven": field == "terminal_amount",
        "terminal_amount": None,
    }
    order[field] = UnequalFraction(1)
    assert terminal(order) is False
    assert comparisons == [Fraction(1)]
