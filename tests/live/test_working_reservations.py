"""Owned funding checks preserve public reservation and refusal behavior."""

from __future__ import annotations

import copy
from fractions import Fraction
from typing import Any

import pytest

from grid.live import engine
from tests.live.test_engine import Run


def _event(state: dict[str, Any], context: engine.Context) -> dict[str, Any]:
    return {
        "type": "reconciled",
        "scope": state["scope"],
        "revision": state["reconcile_revision"],
        "expected_reason": state["reconcile_reason"],
        "config_revision": context.config_revision,
        "generation": context.generation,
    }


@pytest.mark.parametrize("shortfall", [False, True])
@pytest.mark.parametrize("duplicate_id", [False, True])
def test_owned_unfilled_quote_ladder_matches_full_reservation(
    shortfall: bool, duplicate_id: bool
) -> None:
    run = Run()
    state = run.state
    run.context.book = None
    if duplicate_id:
        state["orders"][1]["id"] = state["orders"][0]["id"]
    reserved = engine.reserved(state, run.context, "QUOTE")
    state["quote_cash"] = "0" if shortfall else str(reserved)
    event = _event(state, run.context)
    expected = engine.reduce(state, event, run.context)
    actual = engine._reduce_owned(copy.deepcopy(state), event, run.context, owner_working_scan=True)
    assert actual == expected
    assert actual.checked_quote_reserve == (None if shortfall else reserved)


@pytest.mark.parametrize("shortfall", [False, True])
@pytest.mark.parametrize("duplicate_id", [False, True])
def test_owned_reconciliation_checks_other_currencies_and_settled_fees(
    shortfall: bool, duplicate_id: bool
) -> None:
    run = Run()
    state = run.state
    run.context.book = None
    state["fee_balances"] = [{"currency": "TOKEN", "amount": "0" if shortfall else "1"}]
    first = state["orders"][0]
    first["filled"] = "0.25"
    first["reserves"].append({"currency": "TOKEN", "amount": "0.1"})
    state["fills"] = [
        {
            "order_id": first["id"],
            "fees": [
                {"currency": "QUOTE", "amount": "0.01"},
                {"currency": "TOKEN", "amount": "0.02"},
                {"currency": "TOKEN", "amount": "-0.01"},
            ],
        },
        {"order_id": 99999, "fees": [{"currency": "TOKEN", "amount": "invalid orphan"}]},
    ]
    if duplicate_id:
        state["orders"][1]["id"] = first["id"]
    expected_token = Fraction(0) if duplicate_id else Fraction("0.09")
    assert engine.reserved(state, run.context, "TOKEN") == expected_token
    checked = engine.reserved(state, run.context, "QUOTE")
    before = copy.deepcopy(state)
    request = _event(state, run.context)
    expected = engine.reduce(state, request, run.context)
    actual = engine._reduce_owned(
        copy.deepcopy(state), request, run.context, checked_quote_reserve=checked
    )
    assert actual == expected
    assert state == before
    assert actual.accepted is (not shortfall or duplicate_id)
    if actual.accepted:
        assert actual.checked_quote_reserve == checked
    else:
        assert actual.state["reconcile_reason"] == "outstanding reservation exceeds allocated funds"


@pytest.mark.parametrize("bad", ["invalid token reserve", None, True])
def test_owned_reconciliation_does_not_skip_invalid_nonquote_amount(bad: Any) -> None:
    run = Run()
    run.context.book = None
    checked = engine.reserved(run.state, run.context, "QUOTE")
    run.state["orders"][0]["reserves"].append({"currency": "TOKEN", "amount": bad})
    request = _event(run.state, run.context)
    expected = engine.reduce(run.state, request, run.context)
    actual = engine._reduce_owned(
        copy.deepcopy(run.state), request, run.context, checked_quote_reserve=checked
    )
    assert actual == expected
    assert actual.accepted is False
    assert actual.state["reconcile_reason"] is not None


def test_owned_uncertainty_still_stops_before_later_malformed_buy() -> None:
    run = Run()
    checked = engine.reserved(run.state, run.context, "QUOTE")
    run.state["orders"][0]["unknown"] = True
    run.state["orders"][-1]["amount"] = "unvisited after unknown"
    request = _event(run.state, run.context)
    expected = engine.reduce(run.state, request, run.context)
    actual = engine._reduce_owned(
        copy.deepcopy(run.state), request, run.context, checked_quote_reserve=checked
    )
    assert actual == expected
    assert actual.state["reconcile_reason"] == "reconciliation incomplete"


def test_default_reconciliation_retains_subclass_access_order() -> None:
    class ObservedOrder(dict[str, Any]):
        reads = 0

        def __getitem__(self, key: str) -> Any:
            if key == "filled":
                self.reads += 1
                if self.reads == 2:
                    raise ValueError("second terminal scan retained")
            return super().__getitem__(key)

    run = Run()
    run.context.book = None
    observed = ObservedOrder(run.state["orders"][0])
    run.state["orders"][0] = observed
    actual = engine._reduce_owned(run.state, _event(run.state, run.context), run.context)
    assert actual.accepted is False
    assert actual.state["reconcile_reason"] == "second terminal scan retained"
    assert observed.reads == 2


def test_reservation_combines_mixed_scales_before_checking_currency_quantum() -> None:
    run = Run()
    orders = run.state["orders"][:6]
    run.state["orders"] = orders
    expected = Fraction(0)
    for order, reserve in zip(orders, ("4/3", "8/7", "1.2", "0.5", "1.6", "1.7"), strict=True):
        order.update(amount="1", price="1", reserves=[{"currency": "QUOTE", "amount": reserve}])
        expected += max(Fraction(1), Fraction(reserve))
    orders[-1]["filled"] = "1/4"
    run.state["fills"] = [
        {
            "order_id": orders[-1]["id"],
            "fees": [
                {"currency": "QUOTE", "amount": "0.15"},
                {"currency": "QUOTE", "amount": "-0.05"},
            ],
        }
    ]
    expected -= Fraction(1, 4) + Fraction(1, 10)
    run.context.quote_quantum = Fraction(1, 420)
    assert engine.reserved(run.state, run.context, "QUOTE") == expected
    run.context.quote_quantum = Fraction(1, 100)
    with pytest.raises(engine.EngineError, match="currency quanta"):
        engine.reserved(run.state, run.context, "QUOTE")
