// Versioned offline LIMIT execution. Each configuration owns its outstanding orders.
bool limit_orders = false;
const Integer* current_mark = nullptr;

bool scope_is_exiting(std::size_t venue) const {
    return global_cycle.exiting || venue_cycles[venue].exiting;
}
Rational seed_limit_price(const Source& source, const Rational& observed) const {
    return limit_orders ? source.rules.round(observed, true) : observed;
}
Integer seed_coefficient(const Source& source, const Rational& limit, const Integer& observed) const {
    return limit_orders ? source.money_scale.encode(limit * source.rules.amount_tick) : observed;
}
void accept_individual_sell(Pair& p, const Source& source, const Integer& mark, std::int64_t timestamp) {
    const bool accepted = p.sell.sign() > 0 && p.quantity >= source.rules.minimum_lots &&
        source.money_scale.encode(p.sell * source.rules.amount_tick) * p.quantity >= source.minimum_cost_units;
    balance_replace_sell(p, source, accepted ? p.quantity : Integer(), mark, timestamp);
    if (!accepted) p.sell_bits = last_float + 1;
}

void start_limit_scope(const std::vector<Source>& sources, std::int64_t timestamp, std::size_t venue_index) {
    const bool global = venue_index == venues.size();
    auto& cycle = global ? global_cycle : venue_cycles[venue_index];
    if (cycle.exiting || global_cycle.exiting) return;
    cycle.exiting = true;
    const auto [begin, end] = global ? std::pair<std::size_t, std::size_t>{0, pairs.size()} : venue_pair_ranges[venue_index];
    for (auto index = begin; index < end; ++index) {
        auto& p = pairs[index]; const auto& source = sources[index];
        // The global cycle takes over accepted venue orders at their original prices.
        if (global && venue_cycles[source.venue_index].exiting) continue;
        if (p.last_bits != 0 && balance_enabled)
            balance_order_event(p, source, (*source.price_coefficient)(p.last_bits), timestamp, false);
        if (!p.quantity.sign()) { prepare_limit_reentry(p, source, nullptr, timestamp); continue; }
        require(p.last_bits > 0 && p.last_ms == timestamp, "cannot start a LIMIT exit without a fresh price");
        const auto mark = (*source.price_coefficient)(p.last_bits);
        if (p.quantity >= source.rules.minimum_lots) {
            const auto lowest = source.rules.min_cost / p.exact_quantity();
            p.sell = source.rules.round(max(Float32Price{p.last_bits}.exact(), lowest), true);
            p.sell_bits = sell_cutoff(p.sell);
            balance_replace_sell(p, source, p.quantity, mark, timestamp);
        } else {
            p.sell = Rational(); p.sell_bits = last_float + 1;
            balance_replace_sell(p, source, Integer(), mark, timestamp);
        }
    }
}

// Called instead of the strategy for every observed pair in a frozen scope.
// New exit orders are placed only at the shared boundary *after* this event walk.
bool process_limit_point(std::size_t index, const Source& source, std::uint32_t bits,
                         const Integer& mark, std::int64_t timestamp) {
    current_mark = &mark;
    if (!scope_is_exiting(source.venue_index)) return false;
    auto& p = pairs[index];
    const bool quote_changed = p.last_bits != bits;
    p.last_bits = bits; p.last_ms = timestamp;
    if (!p.quantity.sign()) return true;
    auto& venue = venues[source.venue_index];
    p.metrics.longest = std::max(p.metrics.longest, timestamp - p.entry_ms);
    venue.longest = std::max(venue.longest, p.metrics.longest);
    total.longest = std::max(total.longest, p.metrics.longest);
    if (!p.accepted_sell_lots.sign() || bits < p.sell_bits) {
        if (!quote_changed) return true;
        auto value = p.quantity * mark;
        const auto difference = value - p.metrics.value;
        if (p.quantity != p.accepted_sell_lots) p.balance_order_dirty = true;
        p.metrics.value = std::move(value); p.metrics.observe_price(timestamp, difference.sign() > 0);
        source.add_mark_change(difference, total.value, venue.value);
        return true;
    }
    const auto price = p.sell;
    const auto cost_per_lot = source.money_scale.encode(price * source.rules.amount_tick);
    const auto cost = p.quantity * cost_per_lot, fee = cost / Integer(500);
    const auto before_spent = p.metrics.spent, before_value = p.metrics.value;
    if (balance_enabled) balance_before_point(p, source, mark, timestamp);
    fill(p, source, timestamp, false, price, p.quantity, cost_per_lot, global_cycle.exiting ? "global" : "venue");
    p.metrics.value = Integer(); p.metrics.update_cash_basis(); p.metrics.observe(timestamp);
    const auto realized = cost - before_spent;
    for (const auto& [metrics, scale] : std::array<std::pair<Metrics*, const Integer*>, 2>{{
            {&total, &source.to_total}, {&venue, &source.to_venue}}}) {
        metrics->spent -= before_spent * *scale; metrics->value -= before_value * *scale;
        metrics->realized += realized * *scale; metrics->fees += fee * *scale;
        metrics->update_cash_basis(); ++metrics->sells;
    }
    if (balance_enabled) balance_after_point();
    global_cycle.invalidate(); venue_cycles[source.venue_index].invalidate();
    prepare_limit_reentry(p, source, &price, timestamp);
    return true;
}
void finish_limit_scope(const std::vector<Source>& sources, std::int64_t timestamp, std::size_t venue_index) {
    const bool global = venue_index == venues.size();
    if (global) {
        global_cycle.reset(total, timestamp);
        for (std::size_t i = 0; i < venues.size(); ++i) venue_cycles[i].reset(venues[i], timestamp);
    } else venue_cycles[venue_index].reset(venues[venue_index], timestamp);
    if (balance_enabled) {
        const auto [begin, end] = global ? std::pair<std::size_t, std::size_t>{0, pairs.size()} : venue_pair_ranges[venue_index];
        for (auto i = begin; i < end; ++i) sync_limit_reentry(pairs[i], sources[i], timestamp);
        // Re-enabled resting BUYs change the final quote reserve even at EOF.
        observe_balance(0, total, timestamp, total.pnl());
        for (std::size_t v = 0; v < venues.size(); ++v)
            if (global || v == venue_index) observe_balance(v + 1, venues[v], timestamp, venues[v].pnl());
    }
}
void finish_ready_limit_scopes(const std::vector<Source>& sources, std::int64_t timestamp) {
    if (global_cycle.exiting) {
        if (!open_positions) finish_limit_scope(sources, timestamp, venues.size());
    } else {
        for (std::size_t v = 0; v < venues.size(); ++v)
            if (venue_cycles[v].exiting && !venue_open_positions[v]) finish_limit_scope(sources, timestamp, v);
    }
}
