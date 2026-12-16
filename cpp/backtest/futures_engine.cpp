#include "futures_engine.hpp"

#include <algorithm>
#include <limits>
#include <utility>

namespace grid::futures {
namespace {
void require(bool condition, const char* message) {
    if (!condition) throw Error(message);
}
Rational positive_part(const Rational& value) { return max(value, Rational()); }
Rational direction(Side side) { return Rational(side == Side::Long ? 1 : -1); }
void advance(std::uint64_t& value, const char* message) {
    require(value < std::numeric_limits<std::uint64_t>::max(), message);
    ++value;
}
Settlement declined(std::string reason) {
    Settlement result;
    result.decision = {false, std::move(reason)};
    return result;
}
}

void Rules::validate() const {
    require(contract_size.sign() > 0 && quantity_step.sign() > 0 && price_tick.sign() > 0 &&
            min_quantity.sign() >= 0 && min_notional.sign() >= 0 && fee_quantum.sign() >= 0,
            "invalid futures contract increments or minima");
    for (const auto& rate : {entry_fee_rate, exit_fee_rate, liquidation_fee_rate})
        require(rate.sign() >= 0 && rate < Rational(1), "invalid futures fee rate");
    require(tier_basis == TierBasis::Quote || tier_basis == TierBasis::Contracts,
            "invalid futures tier basis");
    require(!tiers.empty() && tiers.size() <= 256, "invalid futures risk tier count");
    Rational previous;
    for (const auto& row : tiers) {
        require(row.cap > previous && row.initial_rate.sign() > 0 && row.initial_rate <= Rational(1) &&
                row.maintenance_rate.sign() >= 0 && row.maintenance_rate <= row.initial_rate &&
                row.initial_deduction.sign() >= 0 && row.maintenance_deduction.sign() >= 0 &&
                row.max_leverage > 0 && row.max_leverage <= 1000,
                "invalid futures risk tier");
        previous = row.cap;
    }
}

std::int64_t Order::remaining() const { return checked_sub(lots, filled_lots); }

Engine::Engine(Rules rules, Settings settings)
    : rules_(std::move(rules)), settings_(std::move(settings)) {
    rules_.validate(); validate_settings();
    state_.wallet = settings_.initial_collateral;
    validate_state();
}

Engine::Engine(Rules rules, Settings settings, State restored)
    : rules_(std::move(rules)), settings_(std::move(settings)), state_(std::move(restored)) {
    rules_.validate(); validate_settings(); validate_state();
}

void Engine::validate_settings() const {
    require(settings_.initial_collateral.sign() > 0, "positive futures collateral required");
    require(settings_.leverage == 1 || settings_.leverage == 2 || settings_.leverage == 3 ||
            settings_.leverage == 5, "unsupported futures research leverage");
    require(settings_.side == Side::Long || settings_.side == Side::Short,
            "invalid futures position side");
    require(!settings_.max_entry_notional || settings_.max_entry_notional->sign() > 0,
            "invalid futures entry notional cap");
}

Rational Engine::quantity(std::int64_t lots) const {
    require(lots >= 0, "negative futures lot count");
    return Rational(lots) * rules_.quantity_step * rules_.contract_size;
}
Rational Engine::amount(std::int64_t lots, const Rational& price) const {
    require(price.sign() > 0, "positive futures price required");
    return quantity(lots) * price;
}
Rational Engine::fee(const Rational& notional_value, const Rational& rate) const {
    const auto value = notional_value * rate;
    return rules_.fee_quantum.sign() > 0 ? value.rounded(rules_.fee_quantum, true) : value;
}
const MarginTier& Engine::tier(const Rational& quote_notional, std::int64_t lots) const {
    const auto exposure = rules_.tier_basis == TierBasis::Quote ? quote_notional :
        Rational(lots) * rules_.quantity_step;
    for (const auto& row : rules_.tiers) if (exposure <= row.cap) return row;
    throw Error("futures risk tier unavailable");
}
Rational Engine::margin(const Rational& quote_notional, std::int64_t lots, bool maintenance) const {
    if (!lots) {
        require(quote_notional.sign() == 0, "futures empty position has nonzero notional");
        return Rational();
    }
    const auto& row = tier(quote_notional, lots);
    if (maintenance)
        return positive_part(quote_notional * row.maintenance_rate - row.maintenance_deduction);
    require(settings_.leverage <= row.max_leverage, "futures leverage exceeds tier");
    return max(quote_notional / Rational(settings_.leverage),
               positive_part(quote_notional * row.initial_rate - row.initial_deduction));
}

Rational Engine::contracts() const { return Rational(state_.lots) * rules_.quantity_step; }
Rational Engine::signed_quantity() const { return direction(settings_.side) * quantity(state_.lots); }
Rational Engine::average_entry() const {
    return state_.lots ? state_.entry_notional / quantity(state_.lots) : Rational();
}
Rational Engine::notional(const Rational& price) const { return amount(state_.lots, price); }
Rational Engine::unrealized(const State& state) const {
    if (!state.lots) return Rational();
    require(state.last_mark.has_value(), "futures position mark is unavailable");
    return direction(settings_.side) * (amount(state.lots, *state.last_mark) - state.entry_notional);
}
Rational Engine::unrealized_pnl() const { return unrealized(state_); }
Rational Engine::equity() const { return state_.wallet + unrealized_pnl(); }
Rational Engine::initial_margin() const { return margin(state_.entry_notional, state_.lots, false); }
Rational Engine::maintenance_margin() const {
    if (!state_.lots) return Rational();
    require(state_.last_mark.has_value(), "futures position mark is unavailable");
    return margin(notional(*state_.last_mark), state_.lots, true);
}
Rational Engine::liquidation_fee_buffer() const {
    if (!state_.lots) return Rational();
    require(state_.last_mark.has_value(), "futures position mark is unavailable");
    const auto value = notional(*state_.last_mark);
    return fee(value, rules_.exit_fee_rate) + fee(value, rules_.liquidation_fee_rate);
}
Rational Engine::available_collateral() const {
    return min(state_.wallet, equity()) - initial_margin() - state_.entry_reserve;
}
Rational Engine::bankruptcy_deficit() const { return positive_part(Rational() - state_.wallet); }
bool Engine::maintenance_breached() const {
    return state_.lots > 0 && equity() <= maintenance_margin() + liquidation_fee_buffer();
}

std::int64_t Engine::minimum_lots(const Rational& price) const {
    require(price.sign() > 0, "positive futures price required");
    const auto contracts_required = max(rules_.quantity_step,
        max(rules_.min_quantity, rules_.min_notional / (price * rules_.contract_size)));
    return contracts_required.rounded(rules_.quantity_step, true).exact_units(rules_.quantity_step);
}

Rational Engine::reserve(const State& state) const {
    if (!state.entry_order) return Rational();
    const auto& order = *state.entry_order;
    const auto remaining = order.remaining();
    const auto requested = amount(remaining, order.price);
    const auto combined = margin(state.entry_notional + requested,
                                 checked_add(state.lots, remaining), false);
    return positive_part(combined - margin(state.entry_notional, state.lots, false)) +
           fee(requested, rules_.entry_fee_rate);
}

void Engine::validate_order(const Order& order) const {
    require(order.id > 0 && order.lots > 0 && order.filled_lots >= 0 &&
            order.filled_lots < order.lots && order.price.sign() > 0,
            "invalid futures order");
    require(order.price.rounded(rules_.price_tick, false) == order.price,
            "futures order price is off tick");
    require(order.lots >= minimum_lots(order.price), "futures order below minimum");
}

void Engine::validate_state() const {
    require(state_.lots >= 0 && state_.entry_notional.sign() >= 0 &&
            ((state_.lots == 0) == (state_.entry_notional.sign() == 0)) &&
            state_.fees.sign() >= 0 && state_.liquidation_fees.sign() >= 0 &&
            state_.entry_reserve.sign() >= 0, "invalid futures position state");
    require(state_.wallet == settings_.initial_collateral + state_.realized_pnl - state_.fees -
            state_.liquidation_fees + state_.funding_cashflow, "futures wallet conservation failed");
    require((!state_.last_mark || state_.last_mark->sign() > 0) &&
            (!(state_.lots || state_.entry_order || state_.take_profit_order) || state_.last_mark),
            "invalid futures saved mark");
    require(state_.liquidations <= 1 && state_.liquidated == (state_.liquidations == 1) &&
            (!state_.liquidated || (!state_.lots && !state_.entry_order && !state_.take_profit_order)),
            "invalid futures liquidation state");
    if (state_.entry_order) {
        validate_order(*state_.entry_order);
        require(state_.entry_order->kind == OrderKind::Entry &&
                state_.entry_order->id <= state_.last_order_id,
                "invalid futures entry order identity");
    }
    if (state_.take_profit_order) {
        validate_order(*state_.take_profit_order);
        require(state_.take_profit_order->kind == OrderKind::TakeProfit &&
                state_.take_profit_order->id <= state_.last_order_id &&
                state_.take_profit_order->remaining() <= state_.lots &&
                (!state_.entry_order || state_.take_profit_order->id != state_.entry_order->id),
                "invalid futures reduce-only ownership");
    }
    require(state_.entry_reserve == reserve(state_), "futures order reserve mismatch");
    const auto requested = state_.entry_order ? amount(state_.entry_order->remaining(), state_.entry_order->price) : Rational();
    require(!settings_.max_entry_notional || state_.entry_notional + requested <= *settings_.max_entry_notional,
            "futures entry notional cap exceeded");
    if (state_.lots) {
        (void)initial_margin(); (void)maintenance_margin();
    }
}

bool Engine::mark(const Rational& price) {
    require(price.sign() > 0, "positive futures mark required");
    bool breached = false;
    if (state_.lots) {
        const auto value = notional(price);
        const auto required = margin(value, state_.lots, true) + fee(value, rules_.exit_fee_rate) +
                              fee(value, rules_.liquidation_fee_rate);
        breached = state_.wallet + direction(settings_.side) * (value - state_.entry_notional) <= required;
    }
    state_.last_mark = price;
    return breached;
}

Decision Engine::place_entry(std::uint64_t id, const Rational& price, std::int64_t lots) {
    require(id > state_.last_order_id && id > 0, "futures order identity must advance");
    const Order proposed{id, OrderKind::Entry, price, lots, 0}; validate_order(proposed);
    if (state_.liquidated) return {false, "futures account liquidated"};
    if (!state_.last_mark) return {false, "futures entry requires a mark"};
    if (state_.entry_order) return {false, "futures entry order already active"};
    if (maintenance_breached()) return {false, "futures maintenance breached"};
    if (settings_.max_entry_notional && state_.entry_notional + amount(lots, price) > *settings_.max_entry_notional)
        return {false, "futures entry notional cap exceeded"};
    auto next = state_; next.entry_order = proposed; next.last_order_id = id;
    try { next.entry_reserve = reserve(next); }
    catch (const Error& error) { return {false, error.what()}; }
    if (min(next.wallet, next.wallet + unrealized(next)) < initial_margin() + next.entry_reserve)
        return {false, "insufficient futures collateral"};
    state_ = std::move(next);
    return {true, {}};
}

Decision Engine::place_take_profit(std::uint64_t id, const Rational& price, std::int64_t lots) {
    require(id > state_.last_order_id && id > 0, "futures order identity must advance");
    const Order proposed{id, OrderKind::TakeProfit, price, lots, 0}; validate_order(proposed);
    if (state_.liquidated) return {false, "futures account liquidated"};
    if (state_.take_profit_order) return {false, "futures take-profit order already active"};
    if (lots > state_.lots) return {false, "futures reduce-only exceeds position"};
    if (direction(settings_.side) * (price - average_entry()) <= Rational())
        return {false, "futures take-profit price is not profitable"};
    if (maintenance_breached()) return {false, "futures maintenance breached"};
    state_.take_profit_order = proposed; state_.last_order_id = id;
    return {true, {}};
}

void Engine::cancel(std::uint64_t order_id) {
    if (state_.entry_order && state_.entry_order->id == order_id) {
        state_.entry_order.reset(); state_.entry_reserve = Rational();
    } else if (state_.take_profit_order && state_.take_profit_order->id == order_id) {
        state_.take_profit_order.reset();
    } else throw Error("unknown futures order identity");
}

Settlement Engine::fill(std::uint64_t order_id, const Rational& price, std::int64_t lots,
                        std::uint64_t execution_id) {
    require(execution_id > state_.last_execution_id && execution_id > 0,
            "futures execution identity must advance");
    const Order* order = nullptr;
    if (state_.entry_order && state_.entry_order->id == order_id) order = &*state_.entry_order;
    else if (state_.take_profit_order && state_.take_profit_order->id == order_id) order = &*state_.take_profit_order;
    require(order != nullptr, "unknown futures order identity");
    require(lots > 0 && lots <= order->remaining(), "futures fill exceeds outstanding quantity");
    require(price.sign() > 0 && price.rounded(rules_.price_tick, false) == price,
            "invalid futures execution price");
    const bool entry = order->kind == OrderKind::Entry;
    const bool buy = entry == (settings_.side == Side::Long);
    require(buy ? price <= order->price : price >= order->price,
            "futures execution violates limit price");
    if (maintenance_breached()) return declined("futures maintenance breached");
    auto next = state_;
    Settlement result{{true, {}}, amount(lots, price), Rational(), Rational(), Rational(), lots, false};
    result.fee = fee(result.notional, entry ? rules_.entry_fee_rate : rules_.exit_fee_rate);
    next.fees = next.fees + result.fee;
    next.wallet = next.wallet - result.fee;
    auto& working = entry ? next.entry_order : next.take_profit_order;
    working->filled_lots = checked_add(working->filled_lots, lots);
    if (!working->remaining()) working.reset();
    if (entry) {
        next.lots = checked_add(next.lots, lots);
        next.entry_notional = next.entry_notional + result.notional;
        const auto requested = next.entry_order ? amount(next.entry_order->remaining(), next.entry_order->price) : Rational();
        if (settings_.max_entry_notional && next.entry_notional + requested > *settings_.max_entry_notional)
            return declined("futures entry notional cap exceeded");
        try {
            next.entry_reserve = reserve(next);
            const auto required = margin(next.entry_notional, next.lots, false) + next.entry_reserve;
            if (min(next.wallet, next.wallet + unrealized(next)) < required)
                return declined("insufficient futures fill collateral");
            const auto marked = amount(next.lots, *next.last_mark);
            const auto liquidation = margin(marked, next.lots, true) + fee(marked, rules_.exit_fee_rate) +
                                     fee(marked, rules_.liquidation_fee_rate);
            if (next.wallet + unrealized(next) <= liquidation)
                return declined("futures fill would breach maintenance");
        } catch (const Error& error) { return declined(error.what()); }
    } else {
        require(lots <= next.lots, "futures reduce-only exceeds position");
        const auto basis = next.entry_notional * Rational(lots) / Rational(next.lots);
        result.realized_pnl = direction(settings_.side) * (result.notional - basis);
        next.wallet = next.wallet + result.realized_pnl;
        next.realized_pnl = next.realized_pnl + result.realized_pnl;
        next.entry_notional = next.entry_notional - basis;
        next.lots = checked_sub(next.lots, lots);
        if (!next.lots) {
            next.entry_order.reset(); next.take_profit_order.reset(); result.closed = true;
            advance(next.completed_cycles, "futures cycle counter overflow");
        }
        next.entry_reserve = reserve(next);
    }
    next.last_execution_id = execution_id;
    Engine checked(rules_, settings_, std::move(next));
    state_ = std::move(checked.state_);
    return result;
}

Rational Engine::funding(std::uint64_t id, const Rational& rate, const Rational& settlement_mark) {
    require(id > state_.last_funding_id && id > 0, "futures funding identity must advance");
    require(rate >= Rational(-1) && rate <= Rational(1) && settlement_mark.sign() > 0,
            "invalid futures funding observation");
    const auto cashflow = Rational() - direction(settings_.side) * amount(state_.lots, settlement_mark) * rate;
    auto wallet = state_.wallet + cashflow;
    auto cumulative = state_.funding_cashflow + cashflow;
    state_.wallet = std::move(wallet);
    state_.funding_cashflow = std::move(cumulative);
    state_.last_funding_id = id;
    return cashflow;
}

Settlement Engine::liquidate(std::uint64_t execution_id, const Rational& execution_price) {
    require(execution_id > state_.last_execution_id && execution_id > 0,
            "futures execution identity must advance");
    require(maintenance_breached(), "futures liquidation requires maintenance breach");
    require(execution_price.sign() > 0, "positive futures liquidation price required");
    auto next = state_;
    Settlement result{{true, {}}, amount(next.lots, execution_price), Rational(), Rational(), Rational(), next.lots, true};
    result.realized_pnl = direction(settings_.side) * (result.notional - next.entry_notional);
    result.fee = fee(result.notional, rules_.exit_fee_rate);
    result.liquidation_fee = fee(result.notional, rules_.liquidation_fee_rate);
    next.wallet = next.wallet + result.realized_pnl - result.fee - result.liquidation_fee;
    next.realized_pnl = next.realized_pnl + result.realized_pnl;
    next.fees = next.fees + result.fee;
    next.liquidation_fees = next.liquidation_fees + result.liquidation_fee;
    next.entry_notional = Rational(); next.lots = 0; next.entry_reserve = Rational();
    next.entry_order.reset(); next.take_profit_order.reset();
    next.liquidated = true; next.liquidations = 1; next.last_execution_id = execution_id;
    Engine checked(rules_, settings_, std::move(next));
    state_ = std::move(checked.state_);
    return result;
}

} // namespace grid::futures
