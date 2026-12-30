"""Matched execution and actual C++ Simulator replay observations.

The real simulator supplies synthetic fill timing; Python consumes the same
observations. These checks do not certify that OHLC assumptions model a venue.
Build GRID_CPP_REFERENCE_BUILD from the intended C++ source snapshot first;
the fixture links its unmodified research library and records every transition.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from grid.live.config import load_configuration, money, number
from grid.live.engine import (
    Transition,
    available_quote,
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

# Only translation of fixture inputs/outputs lives here. Order economics, fill
# accounting, reservations, planning and finality execute the actual C++ code.
REFERENCE = r"""
#include "engine.hpp"
#include "simulator.hpp"
#include <bit>
#include <iostream>
using namespace grid;
using J = nlohmann::json;
Rational number(const J& j) { return Rational(j.get<std::string>()); }
std::optional<Rational> optional_number(const J& j) {
    return j.is_null() ? std::nullopt : std::optional(number(j));
}
Fee fee(const J& j) {
    return {j.at("currency"), number(j.at("rate")), number(j.at("increment")),
            optional_number(j.at("quote_per_token")), j.at("max_settlements")};
}
int main() {
    try {
    J input; std::cin >> input;
    const auto& cfg = input.at("configuration");
    const auto& raw = input.at("market");
    sweep::orders::Rules rules(raw.at("rules"));
    EngineContext c;
    const auto max_amount = rules.max_amount.sign()
        ? std::optional(rules.max_amount) : std::nullopt;
    const auto max_cost = rules.max_cost.sign() ? std::optional(rules.max_cost) : std::nullopt;
    c.market = {rules.price_tick, rules.amount_tick, {rules.price_tick, std::nullopt},
        {rules.min_amount, max_amount}, {rules.min_cost, max_cost},
        {rules.min_amount, max_amount}, {rules.min_cost, max_cost}};
    c.market.validate();
    c.sweep_orders = SweepOrderContext{
        sweep::orders::PairPolicy(cfg.at("profile").at("configuration")), rules};
    const auto quantum = "1e-" + std::to_string(input.at("scale").get<int>());
    c.base_quantum = c.token_quantum = Rational(quantum);
    c.quote_quantum = input.at("scale") == 96 ? c.base_quantum.power(2) : c.base_quantum;
    c.buy_fee = fee(cfg.at("paper_buy_fee")); c.sell_fee = fee(cfg.at("paper_sell_fee"));
    c.policy.spacing = c.sweep_orders->policy.step; c.policy.net_target = Rational(".01");
    c.policy.max_quote_committed = number(cfg.at("max_quote_per_symbol"));
    c.policy.lower_price = rules.price_tick; c.policy.upper_price = Rational("1e96");
    c.policy.cost_quantum = c.quote_quantum; c.policy.max_spread = number(cfg.at("max_spread"));
    c.policy.max_source_age_ms = cfg.at("book_age_ms");
    c.policy.max_lots = 184; c.policy.max_open_orders = 185;
    c.policy.max_order_records = 20000; c.policy.max_fill_records = 100000;
    c.policy.max_replacements = cfg.at("max_replacements");
    c.rules_observed_ms = c.fees_observed_ms = raw.at("observed_ms");
    const auto& s = input.at("scope");
    EngineState state;
    state.scope = {s.at("venue"),s.at("account"),s.at("symbol"),
                   s.at("allocation"),s.at("strategy"),s.at("cycle")};
    state.quote_cash = Units::exact(number(input.at("cash")), c.quote_quantum);
    for (const auto& item : input.at("fee_balances"))
        state.fee_balances.emplace(item.at("currency"),
                                  Units::exact(number(item.at("amount")), c.token_quantum));
    J output = J::array();
    if (input.value("simulation", false)) {
        Simulator sim(state, c, {"strict_skip_ambiguous", 1, Rational(".0001"), true});
        sim.record_fills = true;
        std::int64_t index = 0;
        for (const auto& value : input.at("prices")) {
            const auto before = sim.state;
            J cancellations = J::array();
            for (const auto& [id, due] : sim.cancel_due) if (due <= index) {
                for (const auto& order : before.orders) if (order.id == id && !order.terminal())
                    cancellations.push_back({{"type", "report"}, {"scope", s},
                        {"order_id", id}, {"status", "canceled"}, {"reconciled", true},
                        {"cumulative", (Rational(order.filled) * c.base_quantum).str()}});
            }
            Bar bar{}; bar.timestamp = (index + 1) * minute_ms;
            const float price = value.get<float>();
            for (auto& point : bar.prices) point = {std::bit_cast<std::uint32_t>(price)};
            sim.step(bar, index);
            J fills = J::array();
            for (const auto& fill : sim.step_fills) {
                std::optional<std::int64_t> id;
                for (const auto& order : before.orders)
                    if (!order.terminal() && order.buy == fill.buy && order.price == fill.price) {
                        if (id) throw Error("ambiguous synthetic fill identity");
                        id = order.id;
                    }
                if (!id) throw Error("missing synthetic fill identity");
                fills.push_back({{"type", "fill"}, {"scope", s}, {"order_id", *id},
                    {"trade_id", "ohlc:" + std::to_string(index) + ':' + std::to_string(*id)},
                    {"price", fill.price.str()}, {"amount", fill.amount.str()},
                    {"fees", J::array({{{"currency", "QUOTE"}, {"amount", fill.fee.str()},
                                       {"quote_value", fill.fee.str()}}})}});
            }
            auto out = J::parse(sim.json());
            out["after"]["state"]["last_executed_sell_price"] = sim.state.last_executed_sell_price
                ? J(sim.state.last_executed_sell_price->str()) : J(nullptr);
            out["cancel_reports"] = std::move(cancellations);
            out["observed_fills"] = std::move(fills);
            out["bar_ms"] = bar.timestamp;
            out["book"] = {{"bid", sim.context.book->bid.str()},
                {"ask", sim.context.book->ask.str()}, {"observed_ms", sim.context.now_ms},
                {"generation", sim.context.generation}};
            output.push_back(std::move(out));
            ++index;
        }
        std::cout << output.dump() << '\n';
        return 0;
    }
    for (const auto& step : input.at("steps")) {
        const auto& updates = step.at("context");
        if (updates.contains("book")) {
            const auto& b = updates.at("book");
            c.book = Book{number(b.at("bid")), number(b.at("ask")),
                          b.at("observed_ms"), b.at("generation")};
        }
        if (updates.contains("allow_new_exposure"))
            c.allow_new_exposure = updates.at("allow_new_exposure");
        if (updates.contains("now_ms")) c.now_ms = updates.at("now_ms");
        if (step.value("reseed", false)) state.sweep_reseed = true;
        const auto& e = step.at("event");
        const std::string kind = e.at("type");
        Transition result;
        if (kind == "request_cancel") result = request_cancel(state, e.at("order_id"));
        else if (kind == "place_exit")
            result = place_exit(state, c, number(e.at("price")), number(e.at("amount")));
        else {
            Event event = StartEvent{state.scope};
            if (kind == "fill") {
                FillEvent f{state.scope, e.at("trade_id"), e.at("order_id"),
                            number(e.at("amount")), number(e.at("price")), std::nullopt};
                if (!e.at("fees").is_null()) {
                    f.fees.emplace();
                    for (const auto& v : e.at("fees"))
                        f.fees->push_back({v.at("currency"), number(v.at("amount")),
                                           optional_number(v.at("quote_value"))});
                }
                event = std::move(f);
            } else if (kind == "report") event = ReportEvent{state.scope, e.at("order_id"),
                e.at("status"), number(e.at("cumulative")), e.at("reconciled")};
            else if (kind == "unknown") event = UnknownEvent{state.scope, e.at("order_id")};
            else if (kind == "cancel_ack") event = CancelAckEvent{state.scope, e.at("order_id")};
            else if (kind == "control")
                event = ControlEvent{state.scope, e.at("revision"), e.at("mode")};
            else if (kind == "reconciled") {
                const auto reason = e.at("expected_reason").is_null() ? std::nullopt
                    : std::optional(e.at("expected_reason").get<std::string>());
                event = ReconciledEvent{state.scope, e.at("config_revision"), e.at("generation"),
                                       reason, e.at("revision")};
            }
            else if (kind != "start") throw Error("unsupported fixture event");
            result = reduce(state, event, c);
        }
        state = result.state;
        auto out = J::parse(transition_json(result, c));
        // Runtime serializes this extra continuation field outside the core's
        // state serializer; compare it too, without changing the reference.
        out["after"]["state"]["last_executed_sell_price"] = state.last_executed_sell_price
            ? J(state.last_executed_sell_price->str()) : J(nullptr);
        output.push_back(std::move(out));
    }
    std::cout << output.dump() << '\n';
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 2;
    }
}
"""


@pytest.fixture(scope="module")
def reference(tmp_path_factory: pytest.TempPathFactory) -> Path:
    value = os.environ.get("GRID_CPP_REFERENCE_BUILD")
    if not value:
        pytest.skip("set GRID_CPP_REFERENCE_BUILD to the current C++ research library build")
    build = Path(value).resolve()
    cache = (build / "CMakeCache.txt").read_text()
    entries = dict(line.split("=", 1) for line in cache.splitlines() if "=" in line)
    source = Path(entries["grid_backtest_SOURCE_DIR:STATIC"])
    library = build / "libgrid_research.a"
    assert library.is_file() and source.is_dir()
    directory = tmp_path_factory.mktemp("cpp-reducer-reference")
    path = directory / "reference.cpp"
    path.write_text(REFERENCE)
    executable = directory / "reference"
    completed = subprocess.run(
        [
            entries["CMAKE_CXX_COMPILER:FILEPATH"],
            "-std=c++20",
            "-O2",
            "-I",
            str(source),
            "-I",
            str(source / "vendor"),
            str(path),
            str(library),
            "-lcrypto",
            "-lpthread",
            "-o",
            str(executable),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    return executable


class Trace:
    def __init__(self, *, fee_currency: str = "QUOTE", significant: bool = False, scale: int = 6):
        self.configuration = load_configuration(ROOT / "research/native_paper.example.json")
        for side in ("buy", "sell"):
            fee = self.configuration[f"paper_{side}_fee"]
            fee.update(currency=fee_currency, rate=".002", increment=".000001", max_settlements=64)
            fee["quote_per_token"] = "2" if fee_currency == "TOKEN" else None
        rules: dict[str, Any] = {
            "price_mode": "tick",
            "price_tick": ".01",
            "amount_tick": "1",
            "min_amount": "1",
            "min_cost": "85",
        }
        if significant:
            del rules["price_tick"]
            rules.update(price_mode="significant", price_digits=3, max_price_decimals=8)
        market = {"eligible": True, "observed_ms": 0, "rules": rules}
        self.context = make_context(market, self.configuration)
        self.context.base_quantum = self.context.token_quantum = Fraction(1, 10**scale)
        self.context.quote_quantum = Fraction(1, 10 ** (192 if scale == 96 else scale))
        self.state = initial_state(SCOPE, self.context)
        self.state["quote_cash"] = "10000"
        if fee_currency == "TOKEN":
            self.state["fee_balances"] = [{"currency": "TOKEN", "amount": "100"}]
        self.input: dict[str, Any] = {
            "configuration": self.configuration,
            "market": market,
            "scope": SCOPE,
            "cash": "10000",
            "fee_balances": copy.deepcopy(self.state["fee_balances"]),
            "scale": scale,
            "steps": [],
        }
        self.observations: list[dict[str, Any]] = []
        self.step("start", updates={"book": self.book(100)})
        assert len(self.state["orders"]) == 18

    @staticmethod
    def book(price: int) -> dict[str, Any]:
        return {
            "bid": str(price),
            "ask": money(Fraction(price) + Fraction(1, 100)),
            "observed_ms": 0,
            "generation": 1,
        }

    def step(
        self,
        kind: str,
        *,
        updates: dict[str, Any] | None = None,
        reseed: bool = False,
        **fields: Any,
    ) -> Transition:
        changes = updates or {}
        for key, value in changes.items():
            setattr(self.context, key, copy.deepcopy(value))
        if reseed:
            self.state["sweep_reseed"] = True
        event = {"type": kind, "scope": SCOPE, **fields}
        before = copy.deepcopy(self.state)
        if kind == "request_cancel":
            result = request_cancel(self.state, fields["order_id"])
        elif kind == "place_exit":
            result = place_exit(
                self.state, self.context, number(fields["price"]), number(fields["amount"])
            )
        else:
            result = reduce(self.state, event, self.context)
        assert self.state == before, "Python reducer mutated the committed input"
        self.state = result.state
        currencies = ["BASE", "QUOTE", *[v["currency"] for v in self.state["fee_balances"]]]
        self.observations.append(
            copy.deepcopy(
                {
                    "accepted": result.accepted,
                    "commands": result.commands,
                    "notices": result.notices,
                    "after": {
                        "state": self.state,
                        "owned_base": money(owned_base(self.state)),
                        "available_quote": money(available_quote(self.state, self.context)),
                        "reserved": {
                            k: money(reserved(self.state, self.context, k)) for k in currencies
                        },
                        "working": [
                            {
                                "order": order,
                                "remaining": money(
                                    number(order["amount"]) - number(order["filled"])
                                ),
                                "terminal": False,
                            }
                            for order in self.state["orders"]
                            if not terminal(order)
                        ],
                    },
                }
            )
        )
        self.input["steps"].append({"context": changes, "reseed": reseed, "event": event})
        return result

    def order(self, identity: int) -> dict[str, Any]:
        return next(order for order in self.state["orders"] if order["id"] == identity)

    def sell(self) -> dict[str, Any]:
        return next(
            order
            for order in self.state["orders"]
            if order["side"] == "sell" and not terminal(order)
        )

    def fill(
        self,
        identity: int,
        trade: str,
        amount: str | None = None,
        fees: list[dict[str, Any]] | None = None,
    ) -> Transition:
        order = self.order(identity)
        return self.step(
            "fill",
            order_id=identity,
            trade_id=trade,
            amount=amount or order["amount"],
            price=order["price"],
            fees=fees or [],
        )

    def report(self, identity: int, status: str = "open", amount: str | None = None) -> Transition:
        return self.step(
            "report",
            order_id=identity,
            status=status,
            cumulative=amount or self.order(identity)["filled"],
            reconciled=True,
        )

    def reconcile(self) -> Transition:
        return self.step(
            "reconciled",
            revision=self.state["reconcile_revision"],
            expected_reason=self.state["reconcile_reason"],
            config_revision=1,
            generation=1,
        )

    def check(self, reference: Path) -> None:
        completed = subprocess.run(
            [str(reference)],
            input=json.dumps(self.input),
            text=True,
            capture_output=True,
            check=False,
            timeout=30,
        )
        assert completed.returncode == 0, completed.stderr
        expected = json.loads(completed.stdout)
        assert len(expected) == len(self.observations)
        for index, (cpp, python) in enumerate(zip(expected, self.observations, strict=True)):
            assert python == cpp, f"transition {index}: {self.input['steps'][index]['event']}"


@pytest.mark.parametrize("significant", [False, True])
@pytest.mark.parametrize("scale", [6, 96])
def test_partial_cancel_late_fill_finality_and_unknown_match_cpp(
    reference: Path, significant: bool, scale: int
) -> None:
    trace = Trace(significant=significant, scale=scale)
    trace.step("unknown", order_id=1)
    trace.fill(2, "lower-before-seed", ".4")
    assert not trace.reconcile().accepted
    trace.report(1)
    trace.reconcile()
    trace.fill(2, "lower-remainder", ".6")
    old = trace.sell()["id"]
    trace.report(old)
    trace.fill(1, "seed")
    assert trace.order(old)["cancel_requested"]
    trace.step("cancel_ack", order_id=old)
    trace.report(old, "canceled", ".4")  # Final report arrives before its fill.
    assert trace.state["reconcile_reason"]
    trace.fill(old, "cancel-race", ".4")
    trace.reconcile()
    assert trace.sell()["id"] != old
    trace.fill(old, "cancel-race", ".4")  # Exact duplicate is inert.
    trace.fill(old, "cancel-race", ".3")  # Conflict preserves money and blocks.
    assert trace.state["reconcile_reason"] == "conflicting duplicate fill"
    trace.check(reference)


@pytest.mark.parametrize("currency", ["BASE", "QUOTE", "TOKEN"])
@pytest.mark.parametrize("rebate", [False, True])
def test_actual_fee_currency_rebates_and_proportional_basis_match_cpp(
    reference: Path, currency: str, rebate: bool
) -> None:
    trace = Trace(fee_currency=currency, scale=96)
    fee = "-.001" if rebate else ".001"
    actual = [
        {
            "currency": currency,
            "amount": fee,
            "quote_value": money(number(fee) * 2) if currency == "TOKEN" else None,
        }
    ]
    trace.fill(1, "seed", fees=actual)
    if trace.state["orders"][-1]["side"] == "sell":
        trace.report(trace.sell()["id"])
    trace.fill(2, "addition", fees=actual)
    active = trace.sell()
    if active["cancel_requested"]:
        trace.report(active["id"], "canceled")
    active = trace.sell()
    trace.report(active["id"])
    trace.fill(active["id"], "partial-sale", ".333333", actual)
    assert number(trace.state["position_principal"]) > 0
    trace.check(reference)


@pytest.mark.parametrize("scope_exit", [False, True])
def test_normal_round_and_completed_scope_reseed_match_cpp(
    reference: Path, scope_exit: bool
) -> None:
    trace = Trace()
    for order in list(trace.state["orders"]):
        trace.report(order["id"])
    trace.fill(1, "seed")
    sell = trace.sell()["id"]
    trace.report(sell)
    if scope_exit:
        trace.step("control", revision=1, mode="portfolio_exit")
        for order in list(trace.state["orders"]):
            if not terminal(order):
                trace.step("request_cancel", order_id=order["id"])
                trace.report(order["id"], "canceled")
        trace.step("place_exit", price="104", amount="1")
        trace.fill(trace.sell()["id"], "scope-sale")
        assert owned_base(trace.state) == 0
        # Scope completion is an owner decision; both cores receive the same
        # durable reseed latch and later fresh-book exposure permission.
        trace.step(
            "control", revision=2, mode="active", reseed=True, updates={"book": trace.book(105)}
        )
        assert trace.state["orders"][-18]["role"] == "seed"
    else:
        trace.fill(sell, "pair-sale")
        for order in list(trace.state["orders"]):
            if order["side"] == "buy" and not terminal(order):
                trace.report(order["id"], "canceled")
        assert trace.state["round_id"] == 2
        assert trace.state["orders"][-1]["role"] == "ladder"
    trace.check(reference)


def test_invalid_fill_rollback_and_fee_breach_posting_match_cpp(reference: Path) -> None:
    trace = Trace()
    trace.step("fill", order_id=1, trade_id="missing-fees", amount="1", price="100", fees=None)
    assert trace.state["quote_cash"] == "10000" and not trace.state["fills"]
    trace.reconcile()
    trace.fill(1, "excess-fee", fees=[{"currency": "QUOTE", "amount": ".3", "quote_value": None}])
    assert trace.state["quote_cash"] == "9899.7"
    assert trace.state["reconcile_reason"] == "actual fee exceeds forecast"
    trace.check(reference)


@pytest.mark.parametrize("scale", [6, 96])
def test_actual_cpp_simulator_fill_cancel_and_drain_match_python(
    reference: Path, scale: int
) -> None:
    trace = Trace(scale=scale)
    payload = {**trace.input, "simulation": True, "prices": [100, 39, 39, 110, 110]}
    completed = subprocess.run(
        [str(reference)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    observations = json.loads(completed.stdout)
    context = trace.context
    context.book = None
    state = initial_state(SCOPE, context)
    state["quote_cash"] = "10000"
    fill_count = sell_count = 0
    fees = turnover = Fraction(0)

    def deliver(event: dict[str, Any]) -> None:
        nonlocal state
        pending = [event]
        while pending:
            result = reduce(state, pending.pop(0), context)
            assert result.accepted and result.state["reconcile_reason"] is None
            state = result.state
            for command in result.commands:
                assert command["type"] in {"PlaceLimit", "Cancel"}
                if command["type"] == "PlaceLimit":
                    # The simulator immediately supplies synthetic OPEN proof;
                    # cancellation remains pending until its later due bar.
                    pending.append(
                        {
                            "type": "report",
                            "scope": SCOPE,
                            "order_id": command["value"]["order"]["id"],
                            "status": "open",
                            "cumulative": "0",
                            "reconciled": False,
                        }
                    )

    def financial_projection(value: dict[str, Any]) -> dict[str, Any]:
        projected = copy.deepcopy(value)
        # Simulator compacts terminal audit records each bar. Live retains them;
        # compare all financial/state fields, active orders and inventory lots.
        del projected["fills"]
        projected["orders"] = [order for order in projected["orders"] if not terminal(order)]
        return projected

    for index, observed in enumerate(observations):
        context.now_ms = observed["bar_ms"]
        for report in observed["cancel_reports"]:
            deliver(report)
        context.now_ms = observed["book"]["observed_ms"]
        context.book = observed["book"]
        context.rules_observed_ms = context.fees_observed_ms = context.now_ms
        if index == 0:
            deliver({"type": "start", "scope": SCOPE})
        for event in observed["observed_fills"]:
            order = next(order for order in state["orders"] if order["id"] == event["order_id"])
            fill_count += 1
            sell_count += order["side"] == "sell"
            fees += sum(number(fee["quote_value"]) for fee in event["fees"])
            turnover += number(event["price"]) * number(event["amount"])
            deliver(event)
        after = observed["after"]
        assert financial_projection(state) == financial_projection(after["state"])
        assert money(owned_base(state)) == after["owned_base"]
        assert money(available_quote(state, context)) == after["available_quote"]
        assert {
            currency: money(reserved(state, context, currency)) for currency in ("BASE", "QUOTE")
        } == after["reserved"]
        assert fill_count == observed["fill_count"]
        assert sell_count == observed["sell_count"]
        assert fees == number(observed["fees_quote"])
        assert turnover == number(observed["turnover"])
    assert observations[0]["fill_count"] == 0
    assert sum(len(row["cancel_reports"]) for row in observations) > 0
    assert fill_count == 19 and sell_count == 1
    assert state["round_id"] == 2 and number(state["realized_pnl"]) > 0
