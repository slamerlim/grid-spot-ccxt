"""Financial execution cases independently specified by the C++ LIMIT contract."""

from __future__ import annotations

import copy
import json
import random
from fractions import Fraction
from pathlib import Path
from typing import Any, Never

import pytest

from grid.live import engine
from grid.live.config import PairPolicy, money, number
from grid.live.engine import (
    Context,
    EngineError,
    Fee,
    Transition,
    available_quote,
    fee_adjusted_sell_amount,
    initial_state,
    make_context,
    owned_base,
    place_exit,
    reduce,
    request_cancel,
    reserved,
    terminal,
)

ROOT = Path(__file__).resolve().parents[2]
SCOPE = {
    "venue": "okx",
    "account": "invented",
    "symbol": "A/USDT",
    "allocation": "allocated",
    "strategy": "full-P12",
    "cycle": "cycle",
}


def context() -> Context:
    configuration = json.loads((ROOT / "research/native_paper.example.json").read_text())
    configuration["profile"] = json.loads((ROOT / "research/live_profile_p12.json").read_text())
    result = make_context(
        {
            "eligible": True,
            "observed_ms": 0,
            "rules": {
                "price_mode": "tick",
                "price_tick": ".01",
                "amount_tick": "1",
                "min_amount": "1",
                "min_cost": "85",
            },
        },
        configuration,
    )
    result.book = {"bid": "100", "ask": "100.01", "observed_ms": 0, "generation": 1}
    result.quote_reserve = Fraction(10)
    result.max_quote_committed = Fraction(9990)
    result.base_quantum = result.quote_quantum = result.token_quantum = Fraction(1, 10**6)
    result.buy_fee = result.sell_fee = Fee("QUOTE", Fraction(".002"), Fraction(".000001"), None, 64)
    return result


class Run:
    def __init__(
        self, selected: Context | None = None, *, cash: str = "10000", start: bool = True
    ) -> None:
        self.context = selected or context()
        self.state = initial_state(SCOPE, self.context)
        self.state["quote_cash"] = cash
        if start:
            initial = self.event("start")
            assert len(places(initial, "buy")) == 18, initial.notices

    def event(self, kind: str, **fields: Any) -> Transition:
        previous = copy.deepcopy(self.state)
        result = reduce(self.state, {"type": kind, "scope": SCOPE, **fields}, self.context)
        assert self.state == previous, "pure reducer mutated its input"
        self.state = result.state
        assert number(self.state["quote_cash"]) >= 0
        assert number(self.state["position_cost"]) >= 0
        assert len(self.sells()) <= 1
        assert reserved(self.state, self.context, "BASE") <= owned_base(self.state)
        return result

    def order(self, order_id: int) -> dict[str, Any]:
        return next(order for order in self.state["orders"] if order["id"] == order_id)

    def sells(self) -> list[dict[str, Any]]:
        return [
            order
            for order in self.state["orders"]
            if order["side"] == "sell" and not terminal(order)
        ]

    def fill(
        self,
        order_id: int,
        trade: str,
        amount: str | None = None,
        *,
        fees: list[dict[str, Any]] | None = None,
        price: str | None = None,
    ) -> Transition:
        order = self.order(order_id)
        return self.event(
            "fill",
            order_id=order_id,
            trade_id=trade,
            amount=order["amount"] if amount is None else amount,
            price=order["price"] if price is None else price,
            fees=[] if fees is None else fees,
        )

    def report(
        self,
        order_id: int,
        status: str = "open",
        amount: str | None = None,
        *,
        reconciled: bool = True,
    ) -> Transition:
        return self.event(
            "report",
            order_id=order_id,
            status=status,
            cumulative=self.order(order_id)["filled"] if amount is None else amount,
            reconciled=reconciled,
        )

    def acknowledge_buys(self) -> None:
        for order in list(self.state["orders"]):
            if order["side"] == "buy" and not terminal(order):
                assert self.report(order["id"]).accepted

    def reconcile(self) -> Transition:
        return self.event(
            "reconciled",
            revision=self.state["reconcile_revision"],
            expected_reason=self.state["reconcile_reason"],
            config_revision=self.context.config_revision,
            generation=self.context.generation,
        )


def places(result: Transition, side: str) -> list[dict[str, Any]]:
    return [
        command["value"]["order"]
        for command in result.commands
        if command["type"] == "PlaceLimit" and command["value"]["order"]["side"] == side
    ]


def test_complete_funding_prices_and_fee_reservation() -> None:
    run = Run()
    prices = [
        "100",
        "95",
        "90.25",
        "85.73",
        "81.45",
        "77.37",
        "73.50",
        "69.83",
        "66.34",
        "63.02",
        "59.87",
        "56.88",
        "54.03",
        "51.33",
        "48.76",
        "46.32",
        "44.01",
        "41.81",
    ]
    expected = Fraction(0)
    for order, raw in zip(run.state["orders"], prices, strict=True):
        price = Fraction(raw)
        minimum = -(-85 // price)
        assert number(order["price"]) == price
        assert number(order["amount"]) == minimum
        assert not order["acknowledged"] and not terminal(order)
        expected += price * minimum + run.context.buy_fee.estimate(price, Fraction(minimum))
    assert owned_base(run.state) == 0 and not run.sells()
    assert reserved(run.state, run.context, "QUOTE") == expected
    poor = Run(cash=money(expected + 10 - run.context.quote_quantum), start=False)
    result = poor.event("start")
    assert not result.commands and not poor.state["orders"]
    assert poor.state["anchor"] is None and poor.state["next_id"] == 1
    assert poor.state["reconcile_reason"] is None
    assert "waiting for complete grid funding and fees" in result.notices
    poor.state["quote_cash"] = money(expected + 10)
    assert len(places(poor.event("start"), "buy")) == 18
    assert available_quote(poor.state, poor.context) == 0


@pytest.mark.parametrize("change", ["min_cost", "fee", "bid", "reserve", "step"])
def test_unfunded_retry_uses_current_grid_and_fees(change: str) -> None:
    run = Run(start=False, cash="2095.994793")  # One quote quantum short of all 18 BUYs.
    for _ in range(2):
        assert run.event("start").notices == ["waiting for complete grid funding and fees"]
    c = run.context
    assert c.rules and c.book
    if change == "min_cost":
        c.rules.min_cost = Fraction(75)
    elif change == "fee":
        c.buy_fee = Fee("QUOTE", Fraction(".001"), c.buy_fee.increment, None, 64)
    elif change == "bid":
        c.book.update(bid="105", ask="105.01")
    elif change == "reserve":
        c.quote_reserve -= c.quote_quantum
    else:
        c.profile = PairPolicy({"step_pct": "10", "tp_pct": "8"})
    orders = places(run.event("start"), "buy")
    assert len(orders) == (9 if change == "step" else 18)
    assert orders == run.state["orders"]
    assert orders[0]["id"] == 1 and orders[-1]["id"] == len(orders)
    assert available_quote(run.state, c) >= 0


def test_unfunded_retry_preserves_current_rejection_precedence_and_active_holds() -> None:
    run = Run(start=False, cash="2000")
    c = run.context
    assert run.event("start").notices == ["waiting for complete grid funding and fees"]
    c.max_quote_committed = Fraction(150)
    assert run.event("start").notices == ["waiting for complete grid allocation capacity"]
    c.max_quote_committed = Fraction(9990)
    c.buy_price_max_ratio, c.limit_reference = Fraction(1), Fraction(99)
    assert run.event("start").notices == ["LIMIT price violates exchange price protection"]
    c.limit_reference = Fraction(100)
    c.max_order_records = 2
    assert run.event("start").notices == ["order history capacity requires durable checkpoint"]
    c.max_order_records = 200
    c.lower_price = Fraction(80)
    assert run.event("start").notices == ["complete grid exceeds configured price range"]
    c.lower_price = Fraction(1)
    c.allow_new_exposure = False
    assert run.event("start").notices == ["risk blocks new exposure"]
    c.allow_new_exposure = True
    old = Run().order(1)
    run.state.update(orders=[old], next_id=2, quote_cash="2100")
    assert run.reconcile().notices == ["waiting for complete grid funding and fees"]
    assert run.state["orders"] == [old] and run.state["next_id"] == 2
    approved = places(run.report(1, "canceled"), "buy")
    assert len(approved) == 18 and approved[0]["id"] == 2


def test_withdrawn_mr_rechecks_remaining_levels_after_an_unfunded_ladder() -> None:
    run = Run(start=False, cash="500")
    run.context.profile = PairPolicy({"step_pct": "5", "tp_pct": "8", "mr_v1": {}})
    run.state["mr_next"] = {"step": 5}
    assert run.event("start").notices == ["waiting for complete grid funding and fees"]
    assert "mr_cycle" not in run.state
    run.state["quote_cash"] = "10000"
    buys = places(run.event("start"), "buy")
    assert len(buys) == 17
    run.fill(buys[0]["id"], "entry")
    for order in buys[1:]:
        assert run.report(order["id"], "canceled").accepted
    run.state.update(mr_withdrawn=[buys[-1]["id"]], quote_cash="50")
    before = copy.deepcopy(run.state)
    assert run.reconcile().notices == ["waiting for complete grid funding and fees"]
    assert run.state == before
    run.state["quote_cash"] = "200"
    resumed = places(run.reconcile(), "buy")
    assert [order["level"] for order in resumed] == [buys[-1]["level"]]
    assert "mr_withdrawn" not in run.state


@pytest.mark.parametrize("cap", [1, 17, 18])
def test_order_capacity_never_shortens_grid_or_steals_sell_slot(cap: int) -> None:
    selected = context()
    selected.max_open_orders = cap
    run = Run(selected, start=False)
    result = run.event("start")
    assert result.notices == ["complete grid exceeds order capacity"]
    assert run.state["orders"] == [] and run.state["next_id"] == 1


def test_symbol_commitment_cap_is_atomic_and_distinct_from_available_cash() -> None:
    selected = context()
    selected.max_quote_committed = Fraction(2000)
    run = Run(selected, start=False)
    result = run.event("start")
    assert result.notices == ["waiting for complete grid allocation capacity"]
    assert not result.commands and not run.state["orders"]
    assert run.state["quote_cash"] == "10000"


def test_lower_fill_before_seed_and_sellable_partial_sum() -> None:
    run = Run()
    lower = run.fill(2, "lower")
    assert len(places(lower, "sell")) == 1
    assert number(run.sells()[0]["price"]) == Fraction("102.6")
    assert not run.order(1)["acknowledged"] and run.state["anchor"] == "100"
    run = Run()
    assert not places(run.fill(1, "first", ".4"), "sell")
    assert owned_base(run.state) == Fraction(".4")
    assert len(places(run.fill(1, "second", ".6"), "sell")) == 1
    assert run.sells()[0]["price"] == "108"
    previous = copy.deepcopy(run.state)
    duplicate = run.fill(1, "second", ".6")
    assert not duplicate.commands and run.state == previous
    conflicting = run.fill(1, "second", ".5")
    assert not conflicting.accepted and run.state["quote_cash"] == previous["quote_cash"]
    assert run.state["reconcile_reason"] == "conflicting duplicate fill"


def replacement_run() -> tuple[Run, int]:
    run = Run()
    run.fill(1, "seed")
    old = run.sells()[0]["id"]
    run.report(old)
    changed = run.fill(2, "addition")
    assert [command["type"] for command in changed.commands] == ["Cancel"]
    assert run.order(old)["cancel_requested"] and run.sells()[0]["id"] == old
    return run, old


def test_cancel_ack_and_late_fill_precede_single_replacement() -> None:
    run, old = replacement_run()
    before = reserved(run.state, run.context, "BASE")
    assert not run.event("cancel_ack", order_id=old).commands
    assert reserved(run.state, run.context, "BASE") == before
    run.fill(old, "during-cancel", ".4")
    assert owned_base(run.state) == Fraction("1.6")
    result = run.report(old, "canceled", ".4")
    assert len(places(result, "sell")) == 1 and terminal(run.order(old))
    replacement = run.sells()[0]
    assert replacement["id"] != old
    assert replacement["price"] == "105.3" and replacement["amount"] == "1"
    previous = copy.deepcopy(run.state)
    assert not run.report(old, "canceled", ".4").commands
    assert run.state == previous


def test_terminal_before_trades_keeps_hold_until_explicit_reconciliation() -> None:
    run, old = replacement_run()
    result = run.report(old, "canceled", ".4")
    assert not places(result, "sell") and run.state["reconcile_reason"]
    assert run.sells()[0]["id"] == old
    run.fill(old, "delayed", ".4")
    assert not run.sells() and run.state["reconcile_reason"]
    assert len(places(run.reconcile(), "sell")) == 1
    assert run.sells()[0]["price"] == "105.3"


def test_unknown_submission_preserves_reservations_and_never_retries() -> None:
    run = Run()
    before = reserved(run.state, run.context, "QUOTE")
    result = run.event("unknown", order_id=1)
    assert run.order(1)["unknown"] and not places(result, "buy")
    assert reserved(run.state, run.context, "QUOTE") == before
    assert not places(run.fill(2, "lower"), "sell")
    assert not run.reconcile().accepted
    assert not run.event("start").commands and len(run.state["orders"]) == 18
    run.report(1)
    result = run.reconcile()
    assert len(places(result, "sell")) == 1 and not places(result, "buy")


def test_full_sell_drains_buys_and_late_inventory_without_new_seed() -> None:
    run, old = replacement_run()
    run.acknowledge_buys()
    result = run.fill(old, "sold", "1")
    assert not places(result, "sell") and run.state["phase"] == "draining"
    run.fill(3, "late", ".5")
    run.context.allow_new_exposure = False
    for order in list(run.state["orders"]):
        if order["side"] == "buy" and not terminal(order):
            assert not places(run.report(order["id"], "canceled"), "buy")
    assert owned_base(run.state) == Fraction("1.5")
    assert len(run.sells()) == 1 and run.state["round_id"] == 2


def test_normal_round_reentry_keeps_last_sell_anchor_without_seed() -> None:
    run = Run()
    run.acknowledge_buys()
    run.fill(1, "seed")
    sell = run.sells()[0]
    run.fill(sell["id"], "sold")
    run.context.book = {"bid": "105", "ask": "105.01", "observed_ms": 0, "generation": 1}
    for order in list(run.state["orders"]):
        if order["side"] == "buy" and not terminal(order):
            result = run.report(order["id"], "canceled")
    assert run.state["round_id"] == 2 and run.state["anchor"] == "108"
    new = places(result, "buy")
    assert new and all(order["role"] == "ladder" for order in new)
    assert new[0]["price"] == "102.6"


def test_scope_exit_requires_finality_and_reseeds_at_fresh_book() -> None:
    run = Run()
    run.acknowledge_buys()
    run.fill(1, "seed")
    run.report(run.sells()[0]["id"])
    run.event("control", revision=1, mode="portfolio_exit")
    with pytest.raises(EngineError, match="terminal previous"):
        place_exit(run.state, run.context, Fraction(104), Fraction(1))
    for order in list(run.state["orders"]):
        if not terminal(order):
            run.state = request_cancel(run.state, order["id"]).state
            run.report(order["id"], "canceled")
    result = place_exit(run.state, run.context, Fraction(104), Fraction(1))
    run.state = result.state
    assert places(result, "sell")[0]["role"] == "portfolio_exit"
    run.fill(run.sells()[0]["id"], "exit")
    assert owned_base(run.state) == 0 and run.state["round_id"] == 2
    run.state["sweep_reseed"] = True  # The portfolio owner arms after confirmed scope completion.
    run.state = json.loads(json.dumps(run.state))
    run.context.book = {"bid": "105", "ask": "105.01", "observed_ms": 0, "generation": 1}
    result = run.event("control", revision=2, mode="active")
    assert places(result, "buy")[0]["role"] == "seed"
    assert places(result, "buy")[0]["price"] == "105"
    assert not run.state.get("sweep_reseed", False)


def test_base_fees_preserve_unsellable_inventory_and_sell_fee_reserve() -> None:
    selected = context()
    selected.buy_fee = selected.sell_fee = Fee("BASE", Fraction(".1"), Fraction(".000001"), None, 1)
    run = Run(selected)
    fees = [{"currency": "BASE", "amount": ".1", "quote_value": None}]
    assert not places(run.fill(1, "base-a", fees=fees), "sell")
    assert owned_base(run.state) == Fraction(".9")
    assert len(places(run.fill(2, "base-b", fees=fees), "sell")) == 1
    assert run.sells()[0]["amount"] == "1"
    assert reserved(run.state, selected, "BASE") == Fraction("1.1")


@pytest.mark.parametrize("rebate", [False, True])
def test_quote_fee_accounting_uses_principal_for_gross_pair_tp(rebate: bool) -> None:
    run = Run()
    fee = Fraction("-.01") if rebate else Fraction(".2")
    run.fill(1, "fee", fees=[{"currency": "QUOTE", "amount": money(fee), "quote_value": None}])
    assert number(run.state["quote_cash"]) == 9900 - fee
    assert number(run.state["position_cost"]) == 100 + fee
    assert run.state["position_principal"] == "100"
    assert run.sells()[0]["price"] == "108"


@pytest.mark.parametrize(
    "parts", [(("1", "110"),), ((".4", "110"), (".6", "120"))], ids=["single", "partial"]
)
@pytest.mark.parametrize("overcharge", [False, True])
def test_quote_sell_fee_tracks_actual_execution_proceeds(
    parts: tuple[tuple[str, str], ...], overcharge: bool
) -> None:
    run = Run()
    run.acknowledge_buys()
    run.fill(1, "buy")
    (sell,) = run.sells()
    assert sell["price"] == "108"
    proceeds = fees_paid = Fraction(0)
    for i, (amount, price) in enumerate(parts, 1):
        gross = number(amount) * number(price)
        fee = gross * run.context.sell_fee.rate
        breach = overcharge and i == len(parts)
        if breach:
            fee += Fraction(".0001")
        result = run.fill(
            sell["id"],
            f"sell-{i}",
            amount,
            price=price,
            fees=[{"currency": "QUOTE", "amount": money(fee)}],
        )
        proceeds += gross
        fees_paid += fee
        assert result.accepted
        assert run.state["reconcile_reason"] == ("actual fee exceeds forecast" if breach else None)
        assert number(run.order(sell["id"])["gross_cost"]) == proceeds
    assert owned_base(run.state) == 0
    assert number(run.state["realized_pnl"]) == proceeds - fees_paid - 100
    assert number(run.state["quote_cash"]) == 9900 + proceeds - fees_paid


def test_third_token_fee_allocation_and_conversion() -> None:
    selected = context()
    selected.buy_fee = Fee("TOKEN", Fraction(".002"), Fraction(".000001"), Fraction(2), 1)
    run = Run(selected, start=False)
    assert not run.event("start").commands and not run.state["orders"]
    run.state["fee_balances"] = [{"currency": "TOKEN", "amount": "100"}]
    assert len(places(run.event("start"), "buy")) == 18
    run.fill(1, "token", fees=[{"currency": "TOKEN", "amount": ".1", "quote_value": ".2"}])
    assert run.state["fee_balances"] == [{"currency": "TOKEN", "amount": "99.9"}]
    assert run.state["quote_cash"] == "9900" and run.state["position_cost"] == "100.2"


def test_real_fee_breach_commits_fill_and_stops_further_placements() -> None:
    run = Run()
    result = run.fill(
        1, "expensive", fees=[{"currency": "QUOTE", "amount": ".3", "quote_value": None}]
    )
    assert result.accepted and owned_base(run.state) == 1
    assert run.state["quote_cash"] == "9899.7" and run.state["position_cost"] == "100.3"
    assert run.state["reconcile_reason"] == "actual fee exceeds forecast"
    assert not places(result, "sell")


def test_settlement_bound_stops_after_posting_actual_partial_fill() -> None:
    selected = context()
    selected.buy_fee = Fee("QUOTE", Fraction(".002"), Fraction(".000001"), None, 1)
    run = Run(selected)
    run.fill(1, "part-a", ".4")
    result = run.fill(1, "part-b", ".6")
    assert result.accepted and len(run.state["fills"]) == 2
    assert owned_base(run.state) == 1 and run.state["quote_cash"] == "9900"
    assert run.state["reconcile_reason"] == "fee settlement bound exceeded"
    assert not run.sells()


@pytest.mark.parametrize("seed", range(8))
def test_buy_fill_permutations_have_one_sell_and_no_grid_replenishment(seed: int) -> None:
    run = Run()
    ids = [order["id"] for order in run.state["orders"]]
    random.Random(seed).shuffle(ids)
    for order_id in ids:
        previous = run.sells()[0] if run.sells() else None
        if previous is not None and not previous["acknowledged"]:
            run.report(previous["id"])
        assert not places(run.fill(order_id, f"buy-{order_id}"), "buy")
        if previous is not None and run.order(previous["id"])["cancel_requested"]:
            run.report(previous["id"], "canceled")
    assert run.state["reconcile_reason"] is None and len(run.sells()) == 1
    assert reserved(run.state, run.context, "QUOTE") == 0


@pytest.mark.parametrize("mutation", ["future_book", "stale_book", "future_rules", "crossed_book"])
def test_invalid_market_evidence_cannot_fund_grid(mutation: str) -> None:
    run = Run(start=False)
    assert run.context.book is not None
    if mutation == "future_book":
        run.context.book["observed_ms"] = 1
    elif mutation == "stale_book":
        run.context.now_ms = 60001
        run.context.rules_observed_ms = run.context.fees_observed_ms = 60001
    elif mutation == "future_rules":
        run.context.rules_observed_ms = 1
    else:
        run.context.book["ask"] = "99"
    assert not run.event("start").commands and not run.state["orders"]


def test_invalid_fill_is_atomic_and_missing_fee_evidence_is_not_zero() -> None:
    run = Run()
    before = copy.deepcopy(run.state)
    result = run.event(
        "fill", order_id=1, trade_id="missing-fee", amount="1", price="100", fees=None
    )
    assert not result.accepted and run.state["quote_cash"] == before["quote_cash"]
    assert run.state["fills"] == [] and owned_base(run.state) == 0
    run = Run()
    result = run.fill(1, "violates-limit", price="100.01")
    assert not result.accepted and run.state["quote_cash"] == "10000"


def test_reconciliation_revision_cannot_be_a_boolean() -> None:
    run = Run()
    run.event("unknown", order_id=1)
    run.report(1)
    result = run.event(
        "reconciled",
        revision=True,
        expected_reason=run.state["reconcile_reason"],
        config_revision=1,
        generation=1,
    )
    assert (
        not result.accepted and run.state["reconcile_reason"] == "invalid reconciliation revision"
    )


def test_base_fee_quantity_search_keeps_worst_case_settlements() -> None:
    fee = Fee("BASE", Fraction(".01"), Fraction(".001"), None, 64)
    amount = fee_adjusted_sell_amount(Fraction(1), Fraction(".001"), fee)
    assert amount + fee.estimate(Fraction(1), amount) <= 1
    successor = amount + Fraction(".001")
    assert successor + fee.estimate(Fraction(1), successor) > 1


def _reservation_state(
    side: str, currency: str, reserve: str, filled: str, fees: tuple[str, ...]
) -> dict[str, Any]:
    order = {
        "id": 1,
        "side": side,
        "amount": "10",
        "filled": filled,
        "price": "3",
        "terminal_proven": False,
        "terminal_amount": None,
        "principal_currency": "QUOTE" if side == "buy" else "BASE",
        "reserves": [{"currency": currency, "amount": reserve}],
    }
    closed = dict(order, id=2, filled="10", terminal_proven=True, terminal_amount="10")
    return {
        "orders": [order, closed],
        "fills": [{"order_id": 1, "fees": [{"currency": currency, "amount": fee}]} for fee in fees]
        + [{"order_id": 2, "fees": [{"currency": currency, "amount": "900"}]}],
    }


def test_one_partial_fee_does_not_change_other_working_order_reservations() -> None:
    run = Run()
    before = reserved(run.state, run.context, "QUOTE")
    run.fill(1, "partial", ".5", fees=[{"currency": "QUOTE", "amount": ".01"}])
    working = {o["id"]: o for o in run.state["orders"] if not terminal(o)}
    actual = engine._reserved_working(run.state, run.context, "QUOTE", working)
    assert actual == reserved(run.state, run.context, "QUOTE") == before - Fraction("50.01")
    # A zero fill on another order must still account for fees already settled on it.
    run.state["fills"].append({"order_id": 2, "fees": [{"currency": "QUOTE", "amount": ".02"}]})
    assert reserved(run.state, run.context, "QUOTE") == actual - Fraction(".02")


@pytest.mark.parametrize(
    "side,currency,reserve,filled,fees,expected",
    [
        ("buy", "QUOTE", "32", "0", (), "32"),
        ("buy", "QUOTE", "32", "4", (), "20"),
        ("buy", "QUOTE", "32", "4", ("1",), "19"),
        ("buy", "QUOTE", "32", "4", ("3",), "18"),
        ("buy", "QUOTE", "28", "4", (), "18"),
        ("buy", "QUOTE", "32", "4", ("-1",), "20"),
        ("buy", "QUOTE", "32", "4", ("1", "-.5"), "19.5"),
        ("sell", "BASE", "11.5", "0", (), "11.5"),
        ("sell", "BASE", "11.5", "4", (), "7.5"),
        ("sell", "BASE", "11.5", "4", (".5",), "7"),
        ("sell", "BASE", "11.5", "4", ("2",), "6"),
        ("sell", "BASE", "9", "4", (), "6"),
        ("sell", "BASE", "11.5", "4", ("-.5",), "7.5"),
        ("buy", "BASE", "2", "4", (".5",), "1.5"),
        ("sell", "QUOTE", "2", "4", (".5",), "1.5"),
        ("buy", "TOKEN", "2", "4", ("3",), "0"),
    ],
)
def test_remaining_reservation_preserves_principal_and_fee_settlement(
    side: str,
    currency: str,
    reserve: str,
    filled: str,
    fees: tuple[str, ...],
    expected: str,
) -> None:
    state = _reservation_state(side, currency, reserve, filled, fees)
    original = copy.deepcopy(state)
    assert reserved(state, context(), currency) == Fraction(expected)
    assert reserved(state, context(), "UNRELATED") == 0
    assert state == original


@pytest.mark.parametrize("field", ["amount", "filled", "price"])
def test_zero_fill_reservation_still_validates_financial_inputs(field: str) -> None:
    state = _reservation_state("buy", "QUOTE", "32", "0", ())
    state["orders"][0][field] = "invalid"
    with pytest.raises(ValueError, match="invalid decimal"):
        reserved(state, context(), "QUOTE")


def test_reservation_checks_all_currency_rows_and_exact_quanta() -> None:
    state = _reservation_state("buy", "QUOTE", "32", "0", ())
    state["orders"][0]["reserves"].append({"currency": "TOKEN", "amount": "invalid"})
    with pytest.raises(ValueError, match="invalid decimal"):
        reserved(state, context(), "QUOTE")
    state["orders"][0]["reserves"][-1]["amount"] = "1"
    state["orders"][0]["reserves"].append({"currency": "TOKEN", "amount": "2"})
    with pytest.raises(EngineError, match="duplicate currency balance"):
        reserved(state, context(), "QUOTE")
    state = _reservation_state("buy", "QUOTE", "30.0000001", "0", ())
    with pytest.raises(EngineError, match="not representable in currency quanta"):
        reserved(state, context(), "QUOTE")


@pytest.mark.parametrize(
    "reserve,expected",
    [
        ("0.99999999999999999999", "1"),
        ("1", "1"),
        ("1.00000000000000000001", "1.00000000000000000001"),
    ],
)
def test_unfilled_reservation_covers_exact_principal_without_float_comparison(
    reserve: str, expected: str
) -> None:
    state = _reservation_state("buy", "QUOTE", reserve, "0", ())
    state["orders"][0].update(amount="0.1", price="10")
    selected = context()
    selected.quote_quantum = Fraction(1, 10**20)
    assert reserved(state, selected, "QUOTE") == Fraction(expected)


@pytest.mark.parametrize("field", ["amount", "price"])
def test_unfilled_reservation_retains_fraction_subclass_arithmetic(field: str) -> None:
    class SpecialFraction(Fraction):
        def __mul__(self, other: object) -> Never:
            raise ValueError("special exact operand")

        def __rmul__(self, other: object) -> Never:
            raise ValueError("special exact operand")

    state = _reservation_state("buy", "QUOTE", "32", "0", ())
    state["orders"][0][field] = SpecialFraction(state["orders"][0][field])
    with pytest.raises(ValueError, match="special exact operand"):
        reserved(state, context(), "QUOTE")
