#include "futures_engine.hpp"

#include <iostream>
#include <string>
#include <string_view>

namespace {
using grid::Rational;
using namespace grid::futures;
unsigned checks = 0;
Rational q(const char* value) { return Rational(value); }
void check(bool value, const char* message) {
    ++checks;
    if (!value) throw grid::Error(message);
}
template <class Function> void rejects(Function function, std::string_view message) {
    bool rejected = false;
    try { function(); } catch (const grid::Error& error) { rejected = error.what() == message; }
    check(rejected, "expected exact futures refusal");
}
Rules rules() {
    Rules result;
    result.price_tick = q(".01");
    result.entry_fee_rate = q(".01");
    result.exit_fee_rate = q(".02");
    result.liquidation_fee_rate = q(".03");
    result.tiers = {{q("1000000"), q(".2"), q(".05"), q("0"), q("0"), 5}};
    return result;
}
Settings settings(Side side = Side::Long, unsigned leverage = 2) {
    Settings result; result.side = side; result.leverage = leverage; return result;
}
void opened(Engine& engine, std::int64_t lots = 1) {
    check(!engine.mark(q("100")), "empty mark has no maintenance liability");
    check(engine.place_entry(1, q("100"), lots).accepted, "minimum entry accepted");
    check(engine.fill(1, q("100"), lots, 1).decision.accepted, "minimum entry fills");
}
void exact_long_and_short_cashflows() {
    Engine long_(rules(), settings()); opened(long_);
    check(long_.state().wallet == q("99") && long_.initial_margin() == q("50"),
          "entry locks margin without buying spot inventory");
    check(long_.signed_quantity() == q("1") && long_.average_entry() == q("100"), "long exact identity");
    check(long_.funding(1, q(".001"), q("105")) == q("-.105"), "positive funding debits long");
    check(!long_.mark(q("110")) && long_.equity() == q("108.895"), "mark PnL does not settle wallet");
    check(long_.place_take_profit(2, q("110"), 1).accepted, "owned TP accepted");
    const auto close = long_.fill(2, q("110"), 1, 2);
    check(close.closed && close.realized_pnl == q("10") && close.fee == q("2.2"), "long settlement exact");
    check(long_.state().wallet == q("106.695") && long_.state().completed_cycles == 1 &&
          long_.state().liquidations == 0 && long_.initial_margin() == q("0"), "TP releases margin once");

    Engine short_(rules(), settings(Side::Short)); opened(short_);
    check(short_.signed_quantity() == q("-1"), "short uses signed base quantity");
    check(short_.funding(1, q(".001"), q("90")) == q(".09"), "positive funding credits short");
    check(!short_.mark(q("90")) && short_.unrealized_pnl() == q("10"), "short mark PnL sign");
    check(short_.place_take_profit(2, q("90"), 1).accepted, "short reduce-only buy accepted");
    check(short_.fill(2, q("90"), 1, 2).closed && short_.state().wallet == q("107.29"),
          "short close includes both fees and funding");
}
void reserves_partial_fills_and_atomic_refusal() {
    Engine engine(rules(), settings(Side::Long, 3));
    (void)engine.mark(q("100"));
    check(engine.place_entry(1, q("100"), 2).accepted, "two lots reserved together");
    check(engine.state().entry_reserve == q("200") / q("3") + q("2"), "exact initial fee reserve");
    check(engine.fill(1, q("100"), 1, 1).decision.accepted, "first partial entry");
    check(engine.state().entry_reserve == q("100") / q("3") + q("1") &&
          engine.state().wallet == q("99") && engine.state().entry_order->remaining() == 1,
          "partial entry transfers reservation into position margin");
    const auto wallet = engine.state().wallet;
    rejects([&] { (void)engine.fill(1, q("100"), 1, 1); }, "futures execution identity must advance");
    check(engine.state().wallet == wallet, "duplicate execution cannot post twice");
    check(engine.fill(1, q("100"), 1, 2).decision.accepted && !engine.state().entry_order,
          "final entry releases working-order reserve");
    check(engine.place_take_profit(2, q("120"), 2).accepted, "one aggregate close order");
    check(!engine.place_take_profit(3, q("121"), 2).accepted, "second close refused");
    (void)engine.mark(q("120"));
    const auto first = engine.fill(2, q("120"), 1, 3);
    check(!first.closed && engine.state().entry_notional == q("100") &&
          engine.state().wallet == q("115.6"), "partial close releases proportional entry basis");
    check(engine.funding(1, q(".01"), q("110")) == q("-1.1"), "funding uses remaining quantity");
    check(engine.fill(2, q("120"), 1, 4).closed && engine.state().wallet == q("132.1"),
          "partial-close wallet conservation");
    rejects([&] { engine.cancel(2); }, "unknown futures order identity");

    Engine limited(rules(), settings(Side::Long, 1)); (void)limited.mark(q("100"));
    check(!limited.place_entry(1, q("100"), 1).accepted && limited.state().wallet == q("100") &&
          !limited.state().entry_order, "initial collateral includes fee rather than just nominal margin");
}
void prefill_margin_is_rechecked() {
    auto r = rules(); r.entry_fee_rate = r.exit_fee_rate = r.liquidation_fee_rate = q("0");
    Engine engine(r, settings(Side::Long, 2)); opened(engine);
    check(engine.place_entry(2, q("90"), 1).accepted, "lower entry initially fits");
    check(!engine.mark(q("80")), "mark loss is below liquidation threshold");
    const auto before = engine.state();
    const auto refused = engine.fill(2, q("90"), 1, 2);
    check(!refused.decision.accepted && refused.decision.reason == "insufficient futures fill collateral",
          "resting entry cannot spend mark losses");
    check(engine.state().lots == before.lots && engine.state().wallet == before.wallet &&
          engine.state().entry_order->remaining() == before.entry_order->remaining() &&
          engine.state().last_execution_id == before.last_execution_id, "declined fill is atomic");
    engine.cancel(2);
    check(engine.state().entry_reserve == q("0"), "cancel frees quote reserve");
}
void original_notional_cap_and_contract_multiplier() {
    auto config = settings(Side::Long, 5); config.max_entry_notional = q("100");
    Engine capped(rules(), config); opened(capped);
    check(!capped.place_entry(2, q("50"), 1).accepted, "fixed control bounds entry-cost exposure");
    check(!capped.mark(q("200")) && capped.notional(q("200")) == q("200"),
          "mark growth does not consume fixed entry notional cap");

    auto r = rules(); r.contract_size = q(".01"); r.quantity_step = q(".1");
    r.min_quantity = q(".15"); r.min_notional = q("5");
    r.fee_quantum = q(".01"); r.entry_fee_rate = q(".0001");
    Engine small(r, settings()); (void)small.mark(q("100"));
    check(small.minimum_lots(q("100")) == 50, "minimum size uses native contracts and multiplier");
    check(small.place_entry(1, q("100"), 50).accepted, "50 indivisible lots give five quote units");
    const auto fill = small.fill(1, q("100"), 50, 1);
    check(fill.notional == q("5") && fill.fee == q(".01") && small.contracts() == q("5") &&
          small.signed_quantity() == q(".05"), "fees round explicitly without enlarging contracts");
}
void risk_tiers_are_aggregate_and_native_units() {
    auto r = rules(); r.entry_fee_rate = r.exit_fee_rate = r.liquidation_fee_rate = q("0");
    r.tiers = {{q("100"), q(".2"), q(".05"), q("0"), q("0"), 5},
               {q("1000"), q(".25"), q(".1"), q("5"), q("5"), 5}};
    Engine quote(r, settings(Side::Long, 5)); opened(quote);
    check(quote.place_entry(2, q("100"), 1).accepted && quote.state().entry_reserve == q("25"),
          "next order reserves marginal tier-adjusted initial margin");
    check(quote.fill(2, q("100"), 1, 2).decision.accepted && quote.initial_margin() == q("45"),
          "position tier cannot be reset per order");
    (void)quote.mark(q("110"));
    check(quote.maintenance_margin() == q("17"), "maintenance deduction uses marked total exposure");

    r.tier_basis = TierBasis::Contracts;
    r.tiers = {{q("1"), q(".2"), q(".05"), q("0"), q("0"), 5},
               {q("2"), q(".25"), q(".1"), q("0"), q("0"), 3}};
    Engine contracts(r, settings(Side::Long, 5)); opened(contracts);
    check(!contracts.place_entry(2, q("100"), 1).accepted,
          "larger native contract tier can disallow selected leverage");
    check(!contracts.mark(q("10000")) && contracts.maintenance_margin() == q("500"),
          "native contract tier does not change merely because price changes");

    r.tier_basis = TierBasis::Quote; r.tiers.resize(1); r.tiers[0].cap = q("100");
    Engine finite(r, settings()); opened(finite);
    rejects([&] { (void)finite.mark(q("101")); }, "futures risk tier unavailable");
    check(finite.state().last_mark == std::optional<Rational>(q("100")), "unknown mark tier leaves previous state intact");

    r.tier_basis = TierBasis::Contracts; r.tiers.clear();
    for (std::int64_t cap = 1; cap <= 99; ++cap)
        r.tiers.push_back({Rational(cap), q(".2"), q(".05"), q("0"), q("0"), 5});
    Engine many(r, settings(Side::Long, 5));
    (void)many.mark(q("1"));
    check(many.place_entry(1, q("1"), 99).accepted && many.fill(1, q("1"), 99, 1).decision.accepted &&
          many.initial_margin() == q("19.8"), "99 native contract tiers retain exact finite-cap lookup");
}
void liquidation_is_not_take_profit_or_free_credit() {
    Engine engine(rules(), settings(Side::Long, 5)); opened(engine, 4);
    check(engine.place_take_profit(2, q("115"), 4).accepted, "owned close before price crash");
    check(!engine.mark(q("85")) && engine.mark(q("84")), "mark breaches maintenance plus closeout fees");
    const auto liquidation = engine.liquidate(2, q("75"));
    check(liquidation.closed && liquidation.realized_pnl == q("-100") &&
          liquidation.fee == q("6") && liquidation.liquidation_fee == q("9"),
          "gap closeout uses supplied execution price rather than ideal threshold");
    check(engine.state().wallet == q("-19") && engine.bankruptcy_deficit() == q("19") &&
          engine.state().liquidations == 1 && engine.state().completed_cycles == 0 &&
          !engine.state().entry_order && !engine.state().take_profit_order,
          "liquidation preserves uncovered deficit and clears order ownership");
    check(!engine.place_entry(3, q("75"), 1).accepted, "liquidation latches stopped state");
    rejects([&] { (void)engine.liquidate(3, q("75")); }, "futures liquidation requires maintenance breach");

    auto r = rules(); r.entry_fee_rate = r.exit_fee_rate = r.liquidation_fee_rate = q("0");
    Engine funded(r, settings(Side::Long, 5)); opened(funded, 4);
    check(!funded.mark(q("80")), "maintenance satisfied before settlement");
    check(funded.funding(1, q(".02"), q("80")) == q("-6.4") && funded.maintenance_breached(),
          "funding alone can breach isolated margin");
    const auto wallet = funded.state().wallet;
    rejects([&] { (void)funded.funding(1, q(".02"), q("80")); }, "futures funding identity must advance");
    check(funded.state().wallet == wallet, "duplicate funding cannot debit twice");
}
void checkpoint_and_invalid_identity() {
    Engine control(rules(), settings(Side::Long, 3)); opened(control);
    check(control.place_entry(2, q("90"), 1).accepted, "checkpoint retains pending reserve");
    check(control.place_take_profit(3, q("120"), 1).accepted, "checkpoint retains close ownership");
    (void)control.funding(1, q("-.001"), q("100"));
    Engine restored(control.rules(), control.settings(), control.state());
    control.cancel(2); restored.cancel(2);
    (void)control.mark(q("120")); (void)restored.mark(q("120"));
    const auto a = control.fill(3, q("120"), 1, 2);
    const auto b = restored.fill(3, q("120"), 1, 2);
    check(a.realized_pnl == b.realized_pnl && control.state().wallet == restored.state().wallet &&
          control.state().completed_cycles == restored.state().completed_cycles,
          "restored financial continuation is exact");
    auto corrupted = control.state(); corrupted.wallet = corrupted.wallet + q("1");
    rejects([&] { Engine invalid(control.rules(), control.settings(), corrupted); }, "futures wallet conservation failed");
    rejects([&] { control.cancel(999); }, "unknown futures order identity");
    rejects([&] { (void)control.place_entry(3, q("100"), 1); }, "futures order identity must advance");
    rejects([&] { (void)control.place_entry(4, q("100.001"), 1); }, "futures order price is off tick");
}
void fully_collateralized_long_matches_spot_equity_on_same_fills() {
    auto r = rules(); r.entry_fee_rate = r.exit_fee_rate = r.liquidation_fee_rate = q("0");
    Engine engine(r, settings(Side::Long, 1)); (void)engine.mark(q("5"));
    check(engine.place_entry(1, q("5"), 10).accepted && engine.fill(1, q("5"), 10, 1).decision.accepted,
          "fully collateralized reference opens");
    (void)engine.mark(q("6"));
    const auto spot_cash = q("100") - q("50");
    check(engine.equity() == spot_cash + q("10") * q("6"), "same fills imply same net equity, not same cash fields");
    check(engine.place_take_profit(2, q("6"), 10).accepted && engine.fill(2, q("6"), 10, 2).closed &&
          engine.state().wallet == q("110"), "full close matches spot cash outcome");
}
}

int main() {
    try {
        exact_long_and_short_cashflows(); reserves_partial_fills_and_atomic_refusal();
        prefill_margin_is_rechecked(); original_notional_cap_and_contract_multiplier();
        risk_tiers_are_aggregate_and_native_units(); liquidation_is_not_take_profit_or_free_credit();
        checkpoint_and_invalid_identity(); fully_collateralized_long_matches_spot_equity_on_same_fills();
        std::cout << "futures engine checks: " << checks << '\n';
        return 0;
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
