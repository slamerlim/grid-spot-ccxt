"""Regular owner evaluation retains exact funding and grid-admission decisions."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from grid.live import engine
from tests.live.test_engine import Run
from tests.live.test_working_reservations import _event


def _compare(run: Run) -> engine.Transition:
    request = _event(run.state, run.context)
    original = copy.deepcopy(run.state)
    expected = engine.reduce(run.state, request, run.context)
    actual = engine._reduce_owned(
        copy.deepcopy(run.state), request, run.context, owner_working_scan=True
    )
    assert actual == expected
    assert actual.checked_quote_reserve == expected.checked_quote_reserve
    assert run.state == original
    return actual


@pytest.mark.parametrize("currency", ["BASE", "QUOTE", "TOKEN"])
@pytest.mark.parametrize("bad", [None, "invalid", "-0.01"])
def test_owner_funding_scan_retains_all_current_currency_checks(currency: str, bad: Any) -> None:
    run = Run()
    run.context.book = None
    run.state["fee_balances"] = [{"currency": "TOKEN", "amount": "1"}]
    order = run.state["orders"][0]
    order["filled"] = "0.25"
    order["reserves"].append({"currency": "TOKEN", "amount": "0.1"})
    run.state["fills"].append(
        {"order_id": order["id"], "fees": [{"currency": currency, "amount": bad}]}
    )
    result = _compare(run)
    if currency != "BASE" and bad != "-0.01":
        assert result.accepted is False


def test_owner_funding_scan_is_recomputed_after_balance_and_order_changes() -> None:
    run = Run()
    run.context.book = None
    first = _compare(run)
    assert first.accepted
    run.state = first.state
    run.state["quote_cash"] = "0"
    blocked = _compare(run)
    assert not blocked.accepted
    assert blocked.state["reconcile_reason"] == "outstanding reservation exceeds allocated funds"
    for order in run.state["orders"]:
        order.update(terminal_amount="0", terminal_proven=True)
    completed = _compare(run)
    assert completed.accepted
    assert completed.checked_quote_reserve is None


@pytest.mark.parametrize("cash", ["1", "10000"])
@pytest.mark.parametrize("reentry", [False, True])
def test_owner_scan_preserves_complete_grid_admission_and_reentry(cash: str, reentry: bool) -> None:
    run = Run(start=reentry, cash="10000")
    if reentry:
        for order in run.state["orders"]:
            order.update(terminal_amount="0", terminal_proven=True)
        run.state["phase"] = "draining"
    run.state["quote_cash"] = cash
    result = _compare(run)
    placements = [command for command in result.commands if command["type"] == "PlaceLimit"]
    if cash == "1":
        assert not placements
        assert "waiting for complete grid funding and fees" in result.notices
    else:
        assert len(placements) >= 17
        assert result.checked_quote_reserve is None


def test_owner_scan_retains_uncertainty_short_circuit_before_bad_later_order() -> None:
    run = Run()
    run.state["orders"][0]["unknown"] = True
    run.state["orders"][-1]["amount"] = "must not be parsed"
    result = _compare(run)
    assert not result.accepted
    assert result.state["reconcile_reason"] == "reconciliation incomplete"


@pytest.mark.parametrize("holding", [False, True])
def test_owner_checks_sell_slot_once_in_unchanged_evaluation(
    monkeypatch: pytest.MonkeyPatch, holding: bool
) -> None:
    run = Run()
    if holding:
        assert run.fill(1, "first").accepted
    event = _event(run.state, run.context)
    expected = engine.reduce(run.state, event, run.context)
    assert expected.accepted and not expected.commands
    original = engine._active_sell
    checks = 0

    def checked(state: dict[str, Any], start: int = 0) -> dict[str, Any] | None:
        nonlocal checks
        checks += 1
        return original(state, start)

    monkeypatch.setattr(engine, "_active_sell", checked)
    actual = engine._reduce_owned(run.state, event, run.context, owner_working_scan=True)
    assert actual == expected
    assert checks == 1
