#include "simulator.hpp"

#include <algorithm>
#include <bit>
#include <iostream>
#include <string>
#include <string_view>

namespace {
using grid::Rational;
unsigned checks = 0;
Rational q(const char* text) { return Rational(text); }
void check(bool accepted, const char* message) { ++checks; if (!accepted) throw grid::Error(message); }
template <typename Function> void rejects(Function function, std::string_view expected) {
    bool rejected = false;
    try { function(); } catch (const grid::Error& error) { rejected = expected == error.what(); }
    check(rejected, "public simulator guard must report the expected failure");
}
grid::EngineContext context() {
    grid::EngineContext c;
    c.market = {q(".01"), q(".001"), {q(".01"), q("1000000")},
                {q(".001"), std::nullopt}, {q("5"), std::nullopt},
                {q(".001"), std::nullopt}, {q("5"), std::nullopt}};
    c.policy.spacing = q(".01"); c.policy.net_target = q(".01");
    c.policy.quote_reserve = q("100"); c.policy.max_quote_committed = q("900");
    c.policy.lower_price = q(".01"); c.policy.upper_price = q("1000000");
    c.policy.cost_quantum = q("1e-12"); c.policy.max_spread = q(".01");
    c.policy.max_source_age_ms = 60000;
    c.buy_fee = {"QUOTE", q(".001"), q(".00001"), std::nullopt, 64}; c.sell_fee = c.buy_fee;
    c.book = grid::Book {q("100"), q("100.1"), 0, 1};
    return c;
}
grid::EngineState initial(const grid::EngineContext& c) {
    grid::EngineState s; s.scope = {"venue", "research", "BTC/USDT", "one", "grid", "cycle"};
    s.quote_cash = q("1000").exact_units(c.quote_quantum); return s;
}
grid::Bar bar(std::int64_t index, float high, float low, float close) {
    grid::Bar result {}; result.timestamp = (index + 1) * grid::minute_ms;
    const std::array<float, 4> prices {close, high, low, close};
    for (std::size_t n = 0; n < 4; ++n) result.prices[n] = {std::bit_cast<std::uint32_t>(prices[n])};
    return result;
}
void direct_admission() {
    auto c = context(); auto s = grid::reduce(initial(c), grid::StartEvent {initial(c).scope}, c).state;
    s.fee_balances["TOKEN"] = q("1").exact_units(c.token_quantum);
    const auto cash = s.quote_cash;
    const auto buy = s.orders.front();
    grid::FillEvent bad {s.scope, "bad", buy.id, Rational(buy.amount) * c.base_quantum, buy.price,
                        std::vector<grid::ActualFee>{{"TOKEN", q(".001"), q("-1")}}};
    auto result = grid::reduce(s, bad, c);
    check(!result.accepted && result.state.quote_cash == cash && result.state.position_cost == 0,
          "direct fee-sign mismatch rejects atomically");
    check(result.state.fee_balances == s.fee_balances && result.state.fills.empty(), "rejected fee changes no balances or fills");
    bad.fees = std::vector<grid::ActualFee>(17, grid::ActualFee {"QUOTE", q("0"), q("0")});
    result = grid::reduce(s, bad, c);
    check(!result.accepted && result.state.quote_cash == cash, "direct oversized fee list rejects atomically");
    result = grid::reduce(s, grid::ControlEvent {s.scope, 1, "invalid"}, c);
    check(!result.accepted && result.state.mode == "active", "direct invalid control mode rejects");
}
void public_transition_guards() {
    const auto c = context();
    const auto s = initial(c);
    const grid::BarModel model {"strict_skip_ambiguous", 1, q(".001"), true};
    // Deliberately invalid public API inputs, never claimed reducer outputs.
    const auto refuse = [&](grid::Transition transition, std::string_view expected) {
        grid::Simulator simulation(s, c, model);
        rejects([&] { simulation.accept(std::move(transition), 0); }, expected);
    };
    grid::Simulator notices(s, c, model);
    std::vector<std::string> names;
    for (unsigned index = 0; index < 128; ++index) names.push_back("notice-" + std::to_string(index));
    notices.accept({s, {}, names, true}, 0);
    check(notices.metrics.notices.size() == 128, "128 distinct notices remain admissible");
    rejects([&] { notices.accept({s, {}, {"notice-128"}, true}, 0); }, "research notice capacity exceeded");
    refuse({s, {{"PlaceLimit", std::nullopt, 0, {}}}, {}, true}, "placement command has no order");
    refuse({s, {{"Reconcile", std::nullopt, 0, {}}}, {}, true}, "OHLC cannot supply reconciliation evidence");
    auto negative = s; negative.quote_cash = -1;
    refuse({negative, {}, {}, true}, "negative synthetic ownership");
    const auto working = grid::reduce(s, grid::StartEvent{s.scope}, c).state;
    for (const std::string currency : {"QUOTE", "BASE", "TOKEN"}) {
        auto overreserved = working;
        overreserved.fee_balances["TOKEN"] = 0;
        overreserved.orders.front().reserves[currency] = currency == "QUOTE" ? overreserved.quote_cash + 1 : grid::Units(1);
        refuse({overreserved, {}, {}, true}, "replay reservation exceeds finite ownership");
    }
    grid::Simulator uncertain(s, c, model);
    uncertain.event(grid::StartEvent{s.scope}, 0);
    check(uncertain.state.orders.size() == 1 && uncertain.state.orders.front().acknowledged,
          "unknown-order fixture starts with an acknowledged real simulated seed");
    rejects([&] { uncertain.event(grid::UnknownEvent{s.scope, uncertain.state.orders.front().id}, 0); },
            "replay needs unsupported reconciliation");
    grid::Simulator mismatched(s, c, model);
    auto other_scope = s.scope; other_scope.allocation = "another";
    rejects([&] { mismatched.event(grid::StartEvent{other_scope}, 0); },
            "replay needs unsupported reconciliation");
    check(mismatched.state.quote_cash == s.quote_cash && mismatched.state.orders.empty(),
          "rejected scope changes no simulated ownership or orders");

    auto cascade = grid::reduce(s, grid::StartEvent{s.scope}, c);
    check(c.policy.max_open_orders == 8 && cascade.commands.size() == 1,
          "cascade fixture has the default 48-event limit and one seed command");
    const auto seed_command = cascade.commands.front();
    cascade.commands.assign(48, seed_command);
    grid::Simulator bounded(s, c, model);
    bounded.accept(cascade, 0);
    check(bounded.metrics.placed_orders == 48 && bounded.state.orders.size() == 1 &&
          bounded.state.quote_cash == s.quote_cash && bounded.state.fills.empty(),
          "48 duplicate synthetic acknowledgments reach the boundary without posting fills");
    cascade.commands.push_back(seed_command);
    refuse(std::move(cascade), "synthetic command cascade bound exceeded");
}
void gap_and_policies() {
    auto c = context(); c.policy.ladder_size = 1; c.ladder_policy = "ladder_one";
    grid::Simulator simulation(initial(c), c, {"strict_skip_ambiguous", 1, q(".001"), true});
    simulation.step(bar(0, 100, 50, 100), 0);
    check(simulation.metrics.fill_count == 0 && simulation.state.orders.front().price == q("100"), "seed cannot fill on creation bar");
    simulation.step(bar(1, 100, 99, 100), 1);
    simulation.step(bar(2, 100, 98.5F, 99), 2);
    check(simulation.metrics.fill_count == 2 && !simulation.cancel_due.empty(), "second acquisition requires SELL cancellation");
    const auto fills = simulation.metrics.fill_count;
    simulation.step(bar(10, 50, 50, 50), 10);
    check(simulation.metrics.gap_refreshes == 1, "known modeled state refreshes once after gap");
    check(simulation.metrics.notices.contains("stale_market_or_fee_facts"), "gap boundary refuses stale replacement facts");
    check(simulation.metrics.fill_count == fills, "gap recovery never creates retrospective fills");
    const auto sell = std::find_if(simulation.state.orders.begin(), simulation.state.orders.end(), [](const auto& order) { return !order.buy && !order.terminal(); });
    check(sell != simulation.state.orders.end() && simulation.eligible.at(sell->id) == 11, "fresh replacement SELL waits future bar");
    const auto buy = std::find_if(simulation.state.orders.begin(), simulation.state.orders.end(), [](const auto& order) { return order.buy && !order.terminal(); });
    check(buy != simulation.state.orders.end() && buy->price == q("49.50") && simulation.eligible.at(buy->id) == 11,
          "one lower BUY references fresh post-drop book and future eligibility");
    c = context(); c.entry_policy = "no_seed_lower";
    grid::Simulator lower(initial(c), c, {"strict_skip_ambiguous", 1, q(".001"), true});
    lower.step(bar(0, 100, 100, 100), 0);
    check(lower.state.orders.front().price == q("99"), "no-seed-lower first entry is one geometric step below");
    lower.step(bar(1, 100, 98.5F, 99), 1);
    lower.step(bar(2, 103, 100, 102), 2);
    lower.step(bar(3, 102, 102, 102), 3);
    check(lower.state.round_id == 2 && lower.state.seed_id.has_value(), "completed basket advances round without resetting IDs");
    const auto seed = std::find_if(lower.state.orders.begin(), lower.state.orders.end(), [&](const auto& order) { return order.id == *lower.state.seed_id; });
    check(seed != lower.state.orders.end() && seed->price == q("102"), "later round uses shared fresh-book reentry");
    check(lower.eligible.at(seed->id) == 4 && lower.metrics.fill_count == 2,
          "fresh-book reentry is eligible only after its creation bar");
    c.reentry_policy = "reentry_one_step_below_sell";
    grid::Simulator one_step(initial(c), c, {"strict_skip_ambiguous", 1, q(".001"), true});
    one_step.step(bar(0, 100, 100, 100), 0);
    one_step.step(bar(1, 100, 98.5F, 99), 1);
    one_step.step(bar(2, 103, 100, 102), 2);
    one_step.step(bar(3, 102, 102, 102), 3);
    check(one_step.state.round_id == 2 && one_step.state.last_executed_sell_price == q("100.10"),
          "one-step fixture records actual aggregate SELL execution");
    const auto next = std::find_if(one_step.state.orders.begin(), one_step.state.orders.end(), [&](const auto& order) {
        return one_step.state.seed_id && order.id == *one_step.state.seed_id;
    });
    // Handwritten floor_tick(min(102, 100.10 / 1.01)) = 99.10.
    check(next != one_step.state.orders.end() && next->price == q("99.10"),
          "one-step reentry differs from fresh-book102 by declared executed-SELL formula");
    check(one_step.eligible.at(next->id) == 4 && one_step.metrics.fill_count == 2,
          "one-step reentry is eligible only after its creation bar");
    one_step.step(bar(4, 100, 98, 99), 4);
    check(one_step.metrics.fill_count == 3 && one_step.state.owned_base() > 0,
          "one-step seed can fill on the subsequent eligible bar");
}
void exchange_limit_guards() {
    auto c = context();
    c.market.price_tick = q(".000001"); c.market.amount_tick = q(".0001");
    c.market.prices.minimum = q(".000001");
    c.market.buy_amount = c.market.sell_amount = {q(".001"), q("1000")};
    c.market.buy_cost = c.market.sell_cost = {q(".000001"), q("100")};
    c.base_quantum = q(".0001");
    auto s = initial(c); s.mode = "portfolio_exit";
    s.lots.push_back({0, q("1001").exact_units(c.base_quantum), q(".03")});
    s.position_cost = q("30.03").exact_units(c.quote_quantum);
    rejects([&] { (void)grid::place_exit(s, c, q(".03"), q("1001")); },
            "portfolio LIMIT violates market rules");
    const auto valid = grid::place_exit(s, c, q(".03"), q("1000"));
    check(valid.commands.size() == 1 && valid.commands[0].order->amount == q("1000").exact_units(c.base_quantum),
          "Gate exact maximum passes through actual funded order placement");
    c.market.sell_cost.maximum = q("29.999999");
    rejects([&] { (void)grid::place_exit(s, c, q(".03"), q("1000")); },
            "portfolio LIMIT violates market rules");
    check(s.orders.empty(), "rejected caps create no order or reservation");

    c = context(); s = initial(c);
    c.buy_price_max_ratio = q("1.1"); c.sell_price_min_ratio = q(".9");
    auto missing = grid::reduce(s, grid::StartEvent{s.scope}, c);
    check(missing.commands.empty() && !missing.notices.empty(), "missing protection reference skips seed explicitly");
    c.limit_reference = q("100"); c.limit_reference_ms = c.now_ms;
    c.validate_limit(q("110"), q("1"), true);
    c.validate_limit(q("90"), q("1"), false);
    rejects([&] { c.validate_limit(q("110.01"), q("1"), true); }, "LIMIT price violates exchange price protection");
    rejects([&] { c.validate_limit(q("89.99"), q("1"), false); }, "LIMIT price violates exchange price protection");
    c.limit_reference = q("90");
    auto refused = grid::reduce(s, grid::StartEvent{s.scope}, c);
    check(refused.commands.empty() && refused.state.orders.empty(), "HTX overpriced seed never reaches simulation execution");
    c.limit_reference = q("100");
    const auto accepted = grid::reduce(s, grid::StartEvent{s.scope}, c);
    check(accepted.commands.size() == 1, "HTX valid seed retains existing strategy sizing");
    c.now_ms = 60001;
    rejects([&] { c.validate_limit(q("100"), q("1"), true); }, "LIMIT price-protection reference unavailable or stale");

    c = context(); c.buy_price_max_ratio = q("1.08"); c.sell_price_min_ratio = q(".92");
    c.limit_reference_bars = 2;
    grid::Simulator gate(initial(c), c, {"strict_skip_ambiguous", 1, q(".001"), true});
    gate.step(bar(0, 100, 100, 100), 0);
    check(gate.state.orders.empty() && !gate.context.limit_reference,
          "Gate does not place before two completed observations exist");
    gate.step(bar(1, 102, 102, 102), 1);
    check(gate.context.limit_reference == q("101") && gate.state.orders.size() == 1,
          "Gate uses declared two-close mean and resumes initial placement");
    gate.step(bar(4, 103, 103, 103), 2);
    check(!gate.context.limit_reference, "Gate gap invalidates the two-minute reference");
    gate.step(bar(5, 105, 105, 105), 3);
    check(gate.context.limit_reference == q("104"), "Gate recovers only with consecutive completed closes");
    check(gate.metrics.notices.contains("LIMIT price-protection reference restored"),
          "reference recovery replans known synthetic state explicitly");
}
void structured_state_serialization() {
    auto c = context(); grid::EngineState s;
    s.scope = {"v\n\t\b\f\r\1", "a\"\\", "é/USDT", std::string("n\0x",3), "grid", "cycle"};
    // Frozen from the previous serializer: field order, control escapes and
    // absent optional policy fields are part of the existing trace bytes.
    const std::string expected = R"JSON({"scope":{"venue":"v\u000a\u0009\u0008\u000c\u000d\u0001","account":"a\"\\","symbol":"é/USDT","allocation":"n\u0000x","strategy":"grid","cycle":"cycle"},"quote_cash":"0","fee_balances":[],"config_revision":1,"market_generation":1,"phase":"inactive","mode":"active","control_revision":0,"round_id":1,"next_id":1,"next_level":1,"ladder_credits":0,"anchor":null,"seed_id":null,"orders":[],"fills":[],"lots":[],"position_cost":"0","realized_pnl":"0","reconcile_reason":null,"reconcile_revision":0,"sell_dirty":false,"replacements":0})JSON";
    check(grid::engine_state_json(s,c) == expected, "legacy state bytes retain order and exact control escapes");
    check(nlohmann::json(grid::engine_state_value(s,c)) == nlohmann::json::parse(expected),
          "structured state retains the frozen legacy schema");
    const auto huge = q("123456789012345678901234567890123456789.123456789012");
    s.quote_cash = grid::Units::exact(huge,c.quote_quantum);
    s.anchor = q("100.125"); s.seed_id = 0; s.reconcile_reason = "known\nreason";
    s.fee_balances["TOKEN"] = grid::Units::exact(q("2"),c.token_quantum);
    grid::EngineOrder order; order.id=1; order.price=q("100"); order.amount=grid::Units::exact(q("1"),c.base_quantum);
    order.fee_rule=c.buy_fee; order.level=0; order.terminal_amount=0; order.terminal_proven=true;
    order.reserves["QUOTE"] = grid::Units::exact(q("100"),c.quote_quantum); s.orders.push_back(order);
    grid::FillEvent fill{s.scope,"trade\n1",1,q(".125"),q("100"),std::nullopt}; s.fills.push_back(fill);
    fill.trade_id="trade2"; fill.fees=std::vector<grid::ActualFee>{}; s.fills.push_back(fill);
    fill.trade_id="trade3"; fill.fees=std::vector<grid::ActualFee>{{"TOKEN",q(".001"),q(".005")}};
    s.fills.push_back(fill); s.lots.push_back({1,grid::Units::exact(q(".125"),c.base_quantum),q("100")});
    c.policy.log_percent_grid=true; s.entry_reference=q("99.99"); s.full_grid_placed=true;
    c.sweep_orders=grid::SweepOrderContext{
        grid::sweep::orders::PairPolicy({{"step_pct","5"},{"tp_pct","8"}}),
        grid::sweep::orders::Rules({{"price_mode","tick"},{"price_tick",".01"},{"amount_tick",".001"},
                                   {"min_amount",".001"},{"min_cost","5"}})};
    s.position_principal=grid::Units::exact(q("12.5"),c.quote_quantum);
    const nlohmann::json value=grid::engine_state_value(s,c);
    check(value == nlohmann::json::parse(grid::engine_state_json(s,c)),
          "populated state structured and text forms preserve every field");
    check(value.at("quote_cash") == huge.str() && value.at("orders")[0].at("terminal_amount") == "0" &&
          value.at("orders")[0].at("level") == 0 && value.at("seed_id") == 0,
          "structured state retains large exact amounts and present zero optionals");
    check(value.at("round_id").is_number_unsigned() && value.at("seed_id").is_number_unsigned() &&
          value.at("orders")[0].at("id").is_number_unsigned() && value.at("fills")[0].at("order_id").is_number_unsigned(),
          "structured integer kinds match text parsing and existing binary tags");
    s.round_id=-1;
    const auto negative=grid::engine_state_value(s,c);
    check(negative.at("round_id").is_number_integer() && !negative.at("round_id").is_number_unsigned(),
          "negative integers retain signed representation");
    s.round_id=1;
    check(value.at("fills")[0].at("fees").is_null() && value.at("fills")[1].at("fees").empty() &&
          value.at("fills")[2].at("fees")[0].at("quote_value") == "0.005",
          "structured state distinguishes unknown, zero and converted fees");
    check(value.at("entry_reference") == "99.99" && value.at("full_grid_placed") == true &&
          value.at("position_principal") == "12.5" && value.at("sweep_full_grid_placed") == true,
          "structured state preserves both optional research policy extensions");
    check(nlohmann::json::parse(grid::observation_json(s,c)).at("state") == value &&
          nlohmann::json::parse(grid::transition_json({s,{}, {},true},c)).at("after").at("state") == value,
          "observation and transition use the same structured state schema");
}
void sweep_scope_reseed() {
    auto c=context(); c.policy.max_open_orders=100;
    c.sweep_orders=grid::SweepOrderContext{
        grid::sweep::orders::PairPolicy({{"step_pct","5"},{"tp_pct","8"}}),
        grid::sweep::orders::Rules({{"price_mode","tick"},{"price_tick",".01"},{"amount_tick",".001"},
                                   {"min_amount",".001"},{"min_cost","5"}})};
    auto s=initial(c); s.round_id=7; s.last_executed_sell_price=q("80"); s.sweep_reseed=true;
    check(grid::engine_state_value(s,c).at("sweep_reseed") == true,
          "pending scope reseed is represented durably");
    const auto result=grid::reduce(s,grid::StartEvent{s.scope},c);
    check(!result.commands.empty() && result.state.anchor == q("100") && !result.state.sweep_reseed &&
          result.state.full_grid_placed && result.state.orders.front().role == "seed" &&
          result.state.orders.front().price == q("100"),
          "completed scope exit starts a full new grid with fresh-book seed and anchor");
    check(!grid::engine_state_value(result.state,c).contains("sweep_reseed"),
          "consumed scope reseed flag preserves the ordinary serialized schema");
    auto starved=s; starved.quote_cash=grid::Units::exact(q("1"),c.quote_quantum);
    const auto waiting=grid::reduce(starved,grid::StartEvent{starved.scope},c);
    check(waiting.state.orders.empty() && !waiting.state.full_grid_placed && waiting.state.sweep_reseed,
          "insufficient full-grid funding retains the pending fresh scope reseed");
    s.sweep_reseed=false;
    const auto ordinary=grid::reduce(s,grid::StartEvent{s.scope},c);
    check(!ordinary.commands.empty() && ordinary.state.anchor == q("80") &&
          ordinary.state.orders.front().role == "ladder" && ordinary.state.orders.front().price < q("80"),
          "ordinary pair reentry keeps its last-sell anchor and lower grid without seed");
}
} // namespace
int main() {
    try { direct_admission(); public_transition_guards(); gap_and_policies(); exchange_limit_guards(); structured_state_serialization(); sweep_scope_reseed(); std::cout << checks << " engine integration checks passed\n"; return 0; }
    catch (const std::exception& error) { std::cerr << "engine check " << checks << ": " << error.what() << '\n'; return 1; }
}
