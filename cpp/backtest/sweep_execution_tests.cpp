#include "simulator.hpp"

#include <algorithm>
#include <bit>
#include <iostream>
#include <fstream>
#include <random>

namespace {
using namespace grid;
using J = nlohmann::json;
unsigned checks = 0;
J selected_row;
Rational q(const char* text) { return Rational(text); }
void check(bool ok, const char* reason) { ++checks; if (!ok) throw Error(reason); }
EngineContext context() {
    EngineContext c;
    c.market = {q(".01"), q("1"), {q(".01"), q("1000000")},
                {q("1"), std::nullopt}, {q("85"), std::nullopt},
                {q("1"), std::nullopt}, {q("85"), std::nullopt}};
    c.policy.spacing = q(".05"); c.policy.net_target = q(".01");
    c.policy.quote_reserve = q("10"); c.policy.max_quote_committed = q("9990");
    c.policy.lower_price = q(".01"); c.policy.upper_price = q("1000000");
    c.policy.cost_quantum = q(".000001"); c.policy.max_spread = q(".01");
    c.policy.max_source_age_ms = 60000;
    c.policy.max_lots = 184; c.policy.max_open_orders = 185;
    c.policy.max_replacements = 256;
    c.base_quantum = c.quote_quantum = c.token_quantum = q(".000001");
    c.buy_fee = {"QUOTE", q(".002"), q(".000001"), std::nullopt, 64};
    c.sell_fee = c.buy_fee;
    c.book = Book{q("100"), q("100.01"), 0, 1};
    c.sweep_orders = SweepOrderContext{
        sweep::orders::PairPolicy(selected_row),
        sweep::orders::Rules(J{{"price_mode", "tick"}, {"price_tick", "0.01"},
                              {"amount_tick", "1"}, {"min_amount", "1"}, {"min_cost", "85"}})};
    return c;
}
EngineState initial(const EngineContext& c, const std::string& venue = "okx") {
    EngineState s;
    s.scope = {venue, "invented", "A/USDT", "allocated", "full-P12", "cycle"};
    s.quote_cash = q("10000").exact_units(c.quote_quantum);
    return s;
}
const EngineOrder& find(const EngineState& s, std::int64_t id) {
    const auto it = std::find_if(s.orders.begin(), s.orders.end(), [&](const auto& o) { return o.id == id; });
    if (it == s.orders.end()) throw Error("missing fixture order");
    return *it;
}
std::int64_t sell(const EngineState& s) {
    std::int64_t id = 0;
    for (const auto& o : s.orders) if (!o.buy && !o.terminal()) {
        check(id == 0, "at most one possibly active SELL"); id = o.id;
    }
    return id;
}
unsigned places(const Transition& t, bool buy) {
    return static_cast<unsigned>(std::count_if(t.commands.begin(), t.commands.end(), [&](const auto& command) {
        return command.type == "PlaceLimit" && command.order && command.order->buy == buy;
    }));
}
Transition apply(EngineState& s, const Event& event, const EngineContext& c) {
    auto t = reduce(s, event, c); s = t.state;
    check(s.quote_cash >= 0 && s.position_cost >= 0 && s.position_principal >= 0,
          "nonnegative funds and remaining cost");
    check(reserved(s, c, "BASE") <= s.owned_base(), "SELL reserves only owned base");
    check(reserved(s, c, "QUOTE") <= s.quote_cash, "grid cannot overspend allocated quote");
    (void)sell(s);
    return t;
}
Transition fill(EngineState& s, const EngineContext& c, std::int64_t id, const char* trade, const Rational& amount,
                std::vector<ActualFee> fees = {}) {
    return apply(s, FillEvent{s.scope, trade, id, amount, find(s, id).price, std::move(fees)}, c);
}
void acknowledge(EngineState& s, const EngineContext& c, std::int64_t id) {
    const auto cumulative = Rational(find(s, id).filled) * c.base_quantum;
    check(apply(s, ReportEvent{s.scope, id, "open", cumulative, true}, c).accepted, "open observation accepted");
}
void acknowledge_buys(EngineState& s, const EngineContext& c) {
    std::vector<std::int64_t> ids;
    for (const auto& o : s.orders) if (o.buy && !o.terminal()) ids.push_back(o.id);
    for (auto id : ids) acknowledge(s, c, id);
}
EngineState started(const EngineContext& c) {
    auto s = initial(c);
    check(apply(s, StartEvent{s.scope}, c).accepted, "startup accepted");
    check(s.orders.size() == 18, "P12 startup has seed plus seventeen lower levels at these rules");
    return s;
}
void complete_funding() {
    auto c = context(); auto s = initial(c);
    const auto t = apply(s, StartEvent{s.scope}, c);
    check(places(t, true) == 18 && places(t, false) == 0, "entire funded BUY grid returned before any acknowledgement");
    check(s.owned_base() == 0 && s.full_grid_placed, "pending grid is not inventory");
    const std::vector<const char*> expected{"100", "95", "90.25", "85.73", "81.45", "77.37", "73.50", "69.83",
        "66.34", "63.02", "59.87", "56.88", "54.03", "51.33", "48.76", "46.32", "44.01", "41.81"};
    Rational required;
    for (std::size_t i = 0; i < expected.size(); ++i) {
        const auto& o = s.orders[i]; const auto price = q(expected[i]);
        const auto amount = (q("85") / price).rounded(q("1"), true);
        check(o.price == price && Rational(o.amount) * c.base_quantum == amount,
              "exact independently specified grid and minimum lot");
        check(!o.acknowledged && !o.terminal(), "no invented acknowledgement or execution");
        required = required + price * amount + c.buy_fee.estimate(price, amount);
    }
    check(reserved(s, c, "QUOTE") == required.exact_units(c.quote_quantum), "principal and all BUY fees reserved");
    auto poor = initial(c);
    poor.quote_cash = (required + c.policy.quote_reserve - c.quote_quantum).exact_units(c.quote_quantum);
    const auto original = poor;
    auto denied = apply(poor, StartEvent{poor.scope}, c);
    check(denied.commands.empty() && poor.orders.empty() && poor.next_id == original.next_id && !poor.anchor,
          "one-quantum shortfall leaves no partial grid, IDs or reservations");
    check(!poor.reconcile_reason, "funding wait does not fabricate an unknown exchange order");
    ++poor.quote_cash;
    check(places(apply(poor, StartEvent{poor.scope}, c), true) == 18, "whole grid becomes eligible at exact full funding");
    for (unsigned cap : {1U, 17U, 18U}) {
        auto limited = initial(c); auto limited_context = c;
        limited_context.policy.max_open_orders = cap;
        const auto result = apply(limited, StartEvent{limited.scope}, limited_context);
        check(result.commands.empty() && limited.orders.empty(), "capacity never truncates grid or steals SELL slot");
    }
    auto tokens = c; tokens.buy_fee.currency = "TOKEN"; tokens.buy_fee.quote_per_token = q("2");
    auto no_tokens = initial(tokens);
    const auto refused = apply(no_tokens, StartEvent{no_tokens.scope}, tokens);
    check(refused.commands.empty() && no_tokens.orders.empty(), "missing allocated fee tokens refuses complete grid atomically");
}
void lower_before_seed_and_minimum() {
    auto c = context(); auto s = started(c);
    const auto t = fill(s, c, 2, "lower-first", q("1"));
    check(places(t, false) == 1 && !find(s, 1).acknowledged,
          "confirmed lower BUY can start SELL before seed acknowledgement");
    check(find(s, sell(s)).price == q("102.60"), "current research gross 8 percent TP");
    check(s.anchor == q("100"), "planned research anchor does not move to first fill");
    s = started(c);
    check(places(fill(s, c, 1, "part-a", q(".4")), false) == 0 && s.owned_base() > 0,
          "unsellable partial inventory is retained without a premature SELL");
    auto full = fill(s, c, 1, "part-b", q(".6"));
    check(places(full, false) == 1 && find(s, sell(s)).price == q("108"), "first sellable partial sum starts one SELL");
    const auto before = observation_json(s, c);
    auto duplicate = fill(s, c, 1, "part-b", q(".6"));
    check(duplicate.commands.empty() && observation_json(s, c) == before, "duplicate fill is financially idempotent");
    const auto cash = s.quote_cash;
    auto conflict = fill(s, c, 1, "part-b", q(".5"));
    check(!conflict.accepted && s.quote_cash == cash && s.reconcile_reason,
          "conflicting fill identity stops without posting invented money");
}
void cancel_replace() {
    const auto c = context(); auto s = started(c);
    fill(s, c, 1, "seed", q("1")); const auto old = sell(s); acknowledge(s, c, old);
    auto changed = fill(s, c, 2, "addition", q("1"));
    check(places(changed, false) == 0 && find(s, old).cancel_requested && sell(s) == old,
          "additional BUY requests cancellation and retains old SELL slot");
    check(changed.commands.size() == 1 && changed.commands[0].type == "Cancel", "single cancellation intent");
    const auto ack = apply(s, CancelAckEvent{s.scope, old}, c);
    check(ack.commands.empty() && sell(s) == old, "cancel acknowledgement alone cannot release SELL");
    fill(s, c, old, "during-cancel", q(".4"));
    check(sell(s) == old && s.owned_base() == q("1.6").exact_units(c.base_quantum),
          "late execution posts before replacement");
    const auto terminal = apply(s, ReportEvent{s.scope, old, "canceled", q(".4"), true}, c);
    check(places(terminal, false) == 1 && sell(s) != old && find(s, old).terminal(),
          "reconciled cancellation releases old SELL and creates exactly one replacement");
    const auto& replacement = find(s, sell(s));
    check(replacement.amount == q("1").exact_units(c.base_quantum) && replacement.price == q("105.30"),
          "replacement uses remaining inventory and its principal after cancel-time SELL");
    const auto snapshot = observation_json(s, c);
    auto again = apply(s, ReportEvent{s.scope, old, "canceled", q(".4"), true}, c);
    check(again.commands.empty() && observation_json(s, c) == snapshot, "duplicate terminal report cannot make another SELL");
}
void terminal_before_trades() {
    const auto c = context(); auto s = started(c);
    fill(s, c, 1, "seed", q("1")); const auto old = sell(s); acknowledge(s, c, old);
    fill(s, c, 2, "addition", q("1"));
    auto report = apply(s, ReportEvent{s.scope, old, "canceled", q(".4"), true}, c);
    check(places(report, false) == 0 && sell(s) == old && s.reconcile_reason,
          "terminal status waits for identified final fills");
    fill(s, c, old, "delayed-trade", q(".4"));
    check(sell(s) == 0 && s.reconcile_reason, "fill completion alone cannot clear reconciliation hold");
    auto resumed = apply(s, ReconciledEvent{s.scope, c.config_revision, c.generation, s.reconcile_reason, s.reconcile_revision}, c);
    check(places(resumed, false) == 1 && find(s, sell(s)).price == q("105.30"),
          "replacement follows complete reconciliation of final trades");
}
void unknown_submit() {
    const auto c = context(); auto s = started(c);
    const auto reserved_before = reserved(s, c, "QUOTE");
    auto unknown = apply(s, UnknownEvent{s.scope, 1}, c);
    check(places(unknown, true) == 0 && find(s, 1).unknown && reserved(s, c, "QUOTE") == reserved_before,
          "unknown submission preserves full reservation and never retries BUY");
    const auto lower = fill(s, c, 2, "lower", q("1"));
    check(places(lower, false) == 0 && s.owned_base() > 0, "fills remain accountable while dispatch is held");
    const auto count = s.orders.size();
    apply(s, StartEvent{s.scope}, c);
    check(s.orders.size() == count, "start cannot recreate uncertain grid");
    acknowledge(s, c, 1);
    auto resumed = apply(s, ReconciledEvent{s.scope, c.config_revision, c.generation, s.reconcile_reason, s.reconcile_revision}, c);
    check(places(resumed, false) == 1 && places(resumed, true) == 0, "proven recovery resumes SELL without duplicate BUYs");
}
void complete_sell_with_late_buy() {
    auto c = context(); auto s = started(c); acknowledge_buys(s, c);
    fill(s, c, 1, "seed", q("1")); const auto old = sell(s); acknowledge(s, c, old);
    fill(s, c, 2, "addition", q("1"));
    auto sold = fill(s, c, old, "sell-during-cancel", q("1"));
    check(places(sold, false) == 0 && s.phase == "draining", "full old SELL reconciles outstanding BUY grid first");
    fill(s, c, 3, "late-buy", q(".5"));
    c.allow_new_exposure = false;
    std::vector<std::int64_t> ids;
    for (const auto& o : s.orders) if (o.buy && !o.terminal()) ids.push_back(o.id);
    for (auto id : ids) {
        const auto amount = Rational(find(s, id).filled) * c.base_quantum;
        auto result = apply(s, ReportEvent{s.scope, id, "canceled", amount, true}, c);
        check(places(result, true) == 0, "late inventory cannot create duplicate seed or override exposure stop");
    }
    check(s.owned_base() == q("1.5").exact_units(c.base_quantum) && sell(s) > 0,
          "remaining and late inventory have one aggregate SELL");
}
void base_fees() {
    auto c = context(); c.buy_fee = {"BASE", q(".1"), q(".000001"), std::nullopt, 1};
    c.sell_fee = c.buy_fee;
    auto s = started(c);
    auto first = fill(s, c, 1, "base-a", q("1"), {{"BASE", q(".1"), std::nullopt}});
    check(places(first, false) == 0 && s.owned_base() == q(".9").exact_units(c.base_quantum),
          "base fee cannot be sold or hidden by a larger BUY lot");
    auto second = fill(s, c, 2, "base-b", q("1"), {{"BASE", q(".1"), std::nullopt}});
    check(places(second, false) == 1 && find(s, sell(s)).amount == q("1").exact_units(c.base_quantum),
          "additional net base becomes sellable with its own SELL fee reserved");
    check(reserved(s, c, "BASE") == q("1.1").exact_units(c.base_quantum), "base-denominated SELL fee consumes owned base");
}
void permutations() {
    const auto c = context();
    for (unsigned seed = 0; seed < 16; ++seed) {
        auto s = started(c);
        std::vector<std::int64_t> ids;
        for (const auto& o : s.orders) ids.push_back(o.id);
        std::mt19937 random(seed); std::shuffle(ids.begin(), ids.end(), random);
        for (auto id : ids) {
            const auto prior = sell(s);
            if (prior && !find(s, prior).acknowledged) acknowledge(s, c, prior);
            const auto amount = Rational(find(s, id).amount) * c.base_quantum;
            const auto name = "buy-" + std::to_string(id);
            const auto result = fill(s, c, id, name.c_str(), amount);
            check(places(result, true) == 0, "out-of-order fills never replenish already funded grid");
            if (prior && find(s, prior).cancel_requested && !find(s, prior).terminal())
                apply(s, ReportEvent{s.scope, prior, "canceled", Rational(), true}, c);
        }
        check(!s.reconcile_reason && sell(s) > 0 && reserved(s, c, "QUOTE") == 0,
              "all BUY permutations end with exactly one aggregate SELL and no BUY reservation");
    }
}
void venue_names() {
    const auto c = context();
    // Execution has no seven-venue array or 32-bit venue mask. These are
    // synthetic isolated allocations, not current exchange-roster acceptance.
    for (unsigned n = 0; n < 40; ++n) {
        auto s = initial(c, "synthetic-" + std::to_string(n));
        check(places(apply(s, StartEvent{s.scope}, c), true) == 18, "dynamic venue identity preserves order sequence");
    }
}
void evidence_guards() {
    const auto c = context(); auto s = started(c);
    const auto before = s.quote_cash;
    const auto missing = fill(s, c, 1, "", q("1"));
    check(!missing.accepted && s.quote_cash == before && s.fills.empty(), "unnamed execution cannot post money");
    s = started(c); fill(s, c, 1, "seed", q("1"));
    const auto current = apply(s, ReportEvent{s.scope, 1, "open", q("1"), true}, c);
    check(!current.accepted && s.reconcile_reason, "current recovery OPEN cannot contradict a fully filled order");
    auto crossed = c; crossed.book->ask = q("99"); auto empty = initial(c);
    check(apply(empty, StartEvent{empty.scope}, crossed).commands.empty() && empty.orders.empty(),
          "crossed book cannot fund new exposure");
}
void simulator_adapter() {
    auto c = context(); const auto s = initial(c);
    Simulator simulation(s, c, {"strict_skip_ambiguous", 1, q(".002"), true});
    const auto candle = [](std::int64_t index, float price) {
        Bar b{}; b.timestamp = (index + 1) * minute_ms;
        for (auto& p : b.prices) p = {std::bit_cast<std::uint32_t>(price)};
        return b;
    };
    simulation.step(candle(0, 100), 0);
    check(simulation.state.orders.size() == 18 && simulation.metrics.fill_count == 0,
          "OHLC adapter uses complete grid without invented creation-bar executions");
    const auto expected = simulation.state.orders;
    simulation.step(candle(1, 39), 1);
    check(simulation.metrics.fill_count == 18, "all previously funded grid levels may execute on the later bar");
    Rational owned, principal;
    for (const auto& o : expected) {
        owned = owned + Rational(o.amount) * c.base_quantum;
        principal = principal + o.price * Rational(o.amount) * c.base_quantum;
    }
    check(simulation.state.owned_base() == owned.exact_units(c.base_quantum) &&
          simulation.state.position_principal == principal.exact_units(c.quote_quantum),
          "simulated observations feed the same native ownership and principal accounting");
    simulation.step(candle(2, 39), 2);
    const auto id = sell(simulation.state);
    check(id > 0 && find(simulation.state, id).price == (principal / owned * q("1.08")).rounded(q(".01"), true),
          "simulator confirms cancellation before aggregate research-price replacement");
}
} // namespace
int main(int argc, char** argv) {
    try {
        check(argc == 2, "selected profile path required");
        std::ifstream input(argv[1]);
        const auto selected = J::parse(input);
        check(selected.at("schema") == "grid-live-profile-selection-v1" && selected.at("live_enabled") == false &&
              selected.at("selected_result_uid") == "a9ec5f1be419a1daa8d8828edcba6255", "wrong selected profile");
        selected_row = selected.at("configuration");
        check(selected_row.at("id") == "full-P12", "selected research configuration identity");
        complete_funding(); lower_before_seed_and_minimum(); cancel_replace(); terminal_before_trades();
        unknown_submit(); complete_sell_with_late_buy(); base_fees(); permutations(); venue_names();
        evidence_guards(); simulator_adapter();
        std::cout << checks << " shared sweep execution checks passed\n";
        return 0;
    } catch (const std::exception& error) {
        std::cerr << "shared sweep execution test: " << error.what() << '\n'; return 1;
    }
}
