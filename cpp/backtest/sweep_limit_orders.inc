// Versioned offline LIMIT execution. Each configuration owns its outstanding orders.
bool limit_orders = false;
bool release_global_pairs = false;
bool release_venue_pairs = false;
bool reprice_on_scope_tp = false;
bool zero_venue_tp = false, zero_global_tp = false;
bool restart_global_minimum = false;
// Offline study: rearm the TP calculation at its signal while each original
// LIMIT remains assigned to that signal, funded, and ineligible for BUY.
bool independent_minute_cycles = false;
bool zero_missing_quotes(bool global) const {
    return global ? zero_global_tp : zero_venue_tp;
}
bool review_each_observation = false;
bool review_each_minute = false;
bool review_once = false;
bool keep_accepted_scope_sell = false;
#include "sweep_exit_episodes.inc"
std::int64_t sell_review_interval_ms = 0;
struct SellWait {
    Integer filled_cost, filled_cost_ms, open_cost, open_cost_ms;
    std::uint64_t filled_positions = 0, open_positions = 0, periodic_replacements = 0;
    J checkpoint() const {
        return J::array({filled_cost.str(), filled_cost_ms.str(), filled_positions, periodic_replacements});
    }
    void restore(const J& state) {
        require(state.is_array() && state.size() == 4 && state[2].is_number_unsigned() &&
                state[3].is_number_unsigned(), "invalid TP SELL wait checkpoint");
        filled_cost = Integer(state[0].get<std::string>()); filled_cost_ms = Integer(state[1].get<std::string>());
        filled_positions = state[2]; periodic_replacements = state[3];
        require(filled_cost.sign() >= 0 && filled_cost_ms.sign() >= 0 &&
                (filled_positions > 0) == (filled_cost.sign() > 0) &&
                (filled_positions > 0) == (filled_cost_ms.sign() > 0), "invalid filled TP SELL statistics");
    }
    void add(const SellWait& v) {
        filled_cost += v.filled_cost; filled_cost_ms += v.filled_cost_ms;
        open_cost += v.open_cost; open_cost_ms += v.open_cost_ms;
        filled_positions += v.filled_positions; open_positions += v.open_positions;
        periodic_replacements += v.periodic_replacements;
    }
    J report(const Scale& scale) const {
        return {{"filled_cost", scale.render(filled_cost)}, {"filled_cost_ms", scale.render(filled_cost_ms)},
                {"open_cost", scale.render(open_cost)}, {"open_cost_ms", scale.render(open_cost_ms)},
                {"filled_positions", filled_positions}, {"open_positions", open_positions},
                {"periodic_replacements", periodic_replacements}};
    }
};
// All wait amounts use the portfolio scale, including venue subtotals. Open
// cost and its censored time are evaluated once at EOF from owned inventory.
std::vector<SellWait> sell_wait;
J sell_wait_report(std::int64_t end, const std::vector<std::string>& names) const {
    auto by_venue = sell_wait;
    for (const auto& p : pairs) if (p.first_exit_signal_ms >= 0) {
        require(end >= p.first_exit_signal_ms, "TP SELL observation ends before its first signal");
        auto& w = by_venue[p.source->venue_index];
        const auto cost = p.metrics.spent * p.source->to_total;
        w.open_cost += cost; w.open_cost_ms += cost * Integer(end - p.first_exit_signal_ms);
        ++w.open_positions;
    }
    SellWait combined;
    J scoped = J::object();
    for (std::size_t v = 0; v < by_venue.size(); ++v) {
        combined.add(by_venue[v]); scoped[names[v]] = by_venue[v].report(*total.scale);
    }
    return {{"total", combined.report(*total.scale)}, {"venues", std::move(scoped)}};
}
bool record_tp_signals = false;
// Slot zero is the portfolio. Slots 1..N follow the reported venue order.
using TpMonth = std::pair<std::int64_t, std::array<std::uint64_t, 8>>;
std::vector<TpMonth> tp_signal_months;
std::array<std::size_t, 7> pending_venue_by_venue {};
std::size_t pending_global_count = 0;
std::array<std::size_t, 7> pending_global_by_venue {};
// Set at the signal and cleared once, at the shared boundary after the last original SELL.
unsigned venues_to_rearm = 0;
const Integer* current_mark = nullptr;

bool pair_exit_blocks_buy(const Pair& p, std::size_t venue) const {
    if (independent_minute_cycles) return p.pending_venue_sell || p.pending_global_sell;
    return p.detached_global_sell ||
        (venue_cycles[venue].exiting && (!release_venue_pairs || p.pending_venue_sell)) ||
        (global_cycle.exiting && (!release_global_pairs || p.pending_global_sell));
}
bool venue_exit_blocked(std::size_t venue) const {
    return venue_cycles[venue].exiting || (global_cycle.exiting &&
        (!release_global_pairs || (venues_to_rearm & (1U << venue))));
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

void place_scope_sell(Pair& p, const Source& source, const Integer& mark, std::int64_t timestamp, bool review) {
    require(p.last_bits > 0 && p.last_ms == timestamp, "cannot price a scope SELL without a fresh price");
    if (sell_review_interval_ms && !(review && review_once)) {
        require(timestamp <= std::numeric_limits<std::int64_t>::max() - sell_review_interval_ms,
                "TP SELL review timestamp overflow");
        p.next_exit_review_ms = timestamp + sell_review_interval_ms;
    }
    if (p.quantity >= source.rules.minimum_lots) {
        const auto lowest = source.rules.min_cost / p.exact_quantity();
        const auto price = source.rules.round(max(Float32Price{p.last_bits}.exact(), lowest), true);
        if (review && p.sell == price && p.accepted_sell_lots == p.quantity) return;
        if (review && !sell_wait.empty() && p.accepted_sell_lots.sign() > 0)
            ++sell_wait[source.venue_index].periodic_replacements;
        p.sell = price;
        p.sell_bits = sell_cutoff(p.sell);
        balance_replace_sell(p, source, p.quantity, mark, timestamp);
    } else {
        p.sell = Rational(); p.sell_bits = last_float + 1;
        balance_replace_sell(p, source, Integer(), mark, timestamp);
    }
}

void start_limit_scope(const std::vector<Source>& sources, std::int64_t timestamp, std::size_t venue_index) {
    const bool global = venue_index == venues.size();
    auto& cycle = global ? global_cycle : venue_cycles[venue_index];
    if (global ? cycle.exiting : venue_exit_blocked(venue_index)) return;
    cycle.exiting = true;
    // An accepted exit belongs to exactly one scope. Taking over an older
    // venue order, repricing it, or filling it later never emits a new signal.
    if (balance_daily) {
        pending_series.push_back({{"kind", "balance_tp_start_v1"}, {"config_id", id},
            {"scope_index", global ? 0U : venue_index + 1}, {"timestamp_ms", timestamp}});
    }
    if (record_exit_episodes) exit_episodes.push_back({global ? 0U : venue_index + 1, 0, 0, timestamp, -1});
    const auto [begin, end] = global ? std::pair<std::size_t, std::size_t>{0, pairs.size()} : venue_pair_ranges[venue_index];
    for (auto index = begin; index < end; ++index) {
        auto& p = pairs[index]; const auto& source = sources[index];
        if (p.detached_global_sell) continue;
        const auto v = source.venue_index;
        if (independent_minute_cycles) {
            // Global may take over a pending venue sale. That position has
            // already been removed from venue targets, but still counts globally.
            if (p.pending_global_sell || (!global && p.pending_venue_sell)) continue;
            if (p.quantity.sign() > 0) {
                if (!p.pending_venue_sell) venue_cycles[v].detach(p.metrics, source.to_venue);
                if (global) global_cycle.detach(p.metrics, source.to_total);
            }
        }
        if (record_exit_episodes && p.quantity.sign() > 0) observe_exit_member(index, global);
        // Only the positions present at a venue signal own its accepted exit orders.
        const bool inherit_venue_sell = global && venue_cycles[v].exiting &&
            (!release_venue_pairs || p.pending_venue_sell);
        if (global && p.pending_venue_sell) {
            require(pending_venue_by_venue[v] > 0, "venue SELL ownership underflow at takeover");
            p.pending_venue_sell = false;
            --pending_venue_by_venue[v];
        } else if (!global && release_venue_pairs && p.quantity.sign() > 0) {
            p.pending_venue_sell = true;
            ++pending_venue_by_venue[v];
        }
        if (global && release_global_pairs && p.quantity.sign() > 0) {
            p.pending_global_sell = true;
            ++pending_global_count; ++pending_global_by_venue[source.venue_index];
        }
        if (!sell_wait.empty() && p.quantity.sign() > 0 && p.first_exit_signal_ms < 0)
            p.first_exit_signal_ms = timestamp;
        end_rank_grace(p);
        if (strict_grid) p.withdraw_buy();
        p.deferred_buy_ms = 0;
        if (p.rank_observed && p.rank_target != RankTarget::Ordinary) rank_event(p, timestamp, "scope_takeover");
        p.rank_target = RankTarget::Ordinary; p.rank_reduced_sell = false;
        if (p.additions_expired) clear_pending_addition(p);
        if (inherit_venue_sell && !reprice_on_scope_tp && !keep_accepted_scope_sell) {
            if (release_global_pairs && !p.pending_global_sell) p.balance_order_dirty = true;
            continue;
        }
        if (p.last_bits != 0 && balance_enabled)
            balance_order_event(p, source, (*source.price_coefficient)(p.last_bits), timestamp, false);
        if (!p.quantity.sign()) { prepare_limit_reentry(p, source, nullptr, timestamp); continue; }
        if (keep_accepted_scope_sell && p.accepted_sell_lots == p.quantity) continue;
        const auto mark = (*source.price_coefficient)(p.last_bits);
        if (zero_missing_quotes(global) && p.last_ms != timestamp) {
            // Cancel the old reservation without trading at a stale or zero price.
            p.awaiting_exit_quote = true;
            p.sell = Rational(); p.sell_bits = last_float + 1; p.next_exit_review_ms = 0;
            balance_replace_sell(p, source, Integer(), mark, timestamp);
            continue;
        }
        place_scope_sell(p, source, mark, timestamp, false);
    }
    if (global && (release_global_pairs || release_venue_pairs)) {
        if (release_global_pairs) venues_to_rearm = (1U << venues.size()) - 1;
        for (auto& venue : venue_cycles) venue.exiting = false;
    }
}

// Called instead of the strategy for every observed pair in a frozen scope.
// New exit orders are placed only at the shared boundary *after* this event walk.
bool process_limit_point(std::size_t index, const Source& source, std::uint32_t bits,
                         const Integer& mark, std::int64_t timestamp) {
    current_mark = &mark;
    auto& p = pairs[index];
    if (!pair_exit_blocks_buy(p, source.venue_index)) return false;
    const bool quote_changed = p.last_bits != bits;
    const auto previous_observation = p.last_ms;
    p.last_bits = bits; p.last_ms = timestamp;
    if (!p.quantity.sign()) return true;
    auto& venue = venues[source.venue_index];
    p.metrics.longest = std::max(p.metrics.longest, timestamp - p.entry_ms);
    venue.longest = std::max(venue.longest, p.metrics.longest);
    total.longest = std::max(total.longest, p.metrics.longest);
    if (!p.accepted_sell_lots.sign() || bits < p.sell_bits) {
        if (quote_changed) {
            auto value = p.quantity * mark;
            const auto difference = value - p.metrics.value;
            if (p.quantity != p.accepted_sell_lots) p.balance_order_dirty = true;
            p.metrics.value = std::move(value); p.metrics.observe_price(timestamp, difference.sign() > 0);
            source.add_mark_change(difference, total.value, venue.value);
            if (p.detached_global_sell)
                source.add_mark_change(difference, global_cycle.detached_value, venue_cycles[source.venue_index].detached_value);
            if (independent_minute_cycles) {
                venue_cycles[source.venue_index].detached_value += difference * source.to_venue;
                if (p.pending_global_sell) global_cycle.detached_value += difference * source.to_total;
            }
        }
        if (p.awaiting_exit_quote) {
            p.awaiting_exit_quote = false;
            place_scope_sell(p, source, mark, timestamp, false);
            return true;
        }
        // The previously resting limit saw this price first. A replacement may fill only later.
        // A one-time deadline is crossed only by the first fresh observation at or after it.
        const bool due = sell_review_interval_ms && timestamp >= p.next_exit_review_ms &&
            (!review_once || previous_observation < p.next_exit_review_ms);
        // The next observed UTC minute can start less than 60 seconds after the signal.
        // An unchanged open can still differ from the resting LIMIT set earlier in the last bar.
        const bool new_minute = review_each_minute && timestamp / minute_ms > previous_observation / minute_ms;
        if ((review_each_observation && quote_changed) || due || new_minute)
            place_scope_sell(p, source, mark, timestamp, true);
        if (due && restart_global_minimum && p.pending_global_sell &&
            p.accepted_sell_lots == p.quantity && p.sell > source.rules.round(Float32Price{bits}.exact(), true)) {
            // A valid order exists, but only above the tick-rounded quote due to min_cost.
            // Keep its original owner until it actually crosses. Never simulate a fill here.
            const auto v = source.venue_index;
            require(pending_global_count && pending_global_by_venue[v], "global restart ownership underflow");
            p.pending_global_sell = false;
            p.detached_global_sell = true;
            --pending_global_count; --pending_global_by_venue[v];
            global_cycle.detach(p.metrics, source.to_total);
            venue_cycles[v].detach(p.metrics, source.to_venue);
            const auto tag = exit_owners.at(index)[1];
            require(tag > 0, "detached SELL has no global owner");
            detached_orders.emplace_back(tag, index, timestamp);
        }
        return true;
    }
    p.next_exit_review_ms = 0;
    if (record_exit_episodes) observe_exit_fill(index, timestamp);
    if (!sell_wait.empty()) {
        require(p.first_exit_signal_ms >= 0 && timestamp > p.first_exit_signal_ms,
                "TP SELL fill without a previous signal");
        auto& w = sell_wait[source.venue_index];
        const auto principal = p.metrics.spent * source.to_total;
        w.filled_cost += principal; w.filled_cost_ms += principal * Integer(timestamp - p.first_exit_signal_ms);
        ++w.filled_positions;
        p.first_exit_signal_ms = -1;
    }
    const auto price = p.sell;
    const auto cost_per_lot = source.money_scale.encode(price * source.rules.amount_tick);
    const auto cost = p.quantity * cost_per_lot, fee = cost / Integer(500);
    const auto before_spent = p.metrics.spent, before_value = p.metrics.value;
    if (balance_enabled) balance_before_point(p, source, mark, timestamp);
    const bool global_sell = release_global_pairs ? (p.pending_global_sell || p.detached_global_sell) : global_cycle.exiting;
    fill(p, source, timestamp, false, price, p.quantity, cost_per_lot, global_sell ? "global" : "venue");
    if (p.pending_venue_sell) {
        require(pending_venue_by_venue[source.venue_index] > 0, "venue SELL ownership underflow");
        p.pending_venue_sell = false;
        --pending_venue_by_venue[source.venue_index];
    }
    if (p.pending_global_sell) {
        require(pending_global_count && pending_global_by_venue[source.venue_index], "global SELL ownership underflow");
        p.pending_global_sell = false;
        --pending_global_count; --pending_global_by_venue[source.venue_index];
    }
    p.metrics.value = Integer(); p.metrics.update_cash_basis(); p.metrics.observe(timestamp);
    const auto realized = cost - before_spent;
    if (p.detached_global_sell || independent_minute_cycles) {
        if (global_sell)
            global_cycle.settle_detached(before_spent, before_value, realized, fee,
                source.to_total, global_tp_half_percent);
        venue_cycles[source.venue_index].settle_detached(before_spent, before_value, realized, fee,
                                                        source.to_venue, exchange_tp_half_percent);
        p.detached_global_sell = false;
    }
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
    } else if (release_venue_pairs) {
        venue_cycles[venue_index].reset(venues[venue_index], timestamp, exchange_tp_half_percent,
                                        !independent_minute_cycles);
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
        if (!release_global_pairs) {
            if (!open_positions) finish_limit_scope(sources, timestamp, venues.size());
            return;
        }
        for (std::size_t v = 0; v < venues.size(); ++v) {
            if ((venues_to_rearm & (1U << v)) && (independent_minute_cycles || !pending_global_by_venue[v])) {
                venue_cycles[v].reset(venues[v], timestamp, exchange_tp_half_percent, !independent_minute_cycles);
                venues_to_rearm &= ~(1U << v);
            }
        }
        if (independent_minute_cycles || !pending_global_count)
            global_cycle.reset(total, timestamp, global_tp_half_percent, !independent_minute_cycles);
    }
    for (std::size_t v = 0; v < venues.size(); ++v) {
        const auto waiting = release_venue_pairs ? pending_venue_by_venue[v] : venue_open_positions[v];
        if (venue_cycles[v].exiting && (independent_minute_cycles || !waiting))
            finish_limit_scope(sources, timestamp, v);
    }
}

void restore_exit_owners(const J& cycles) {
    restore_exit_episodes(cycles);
    require(cycles.contains("filled_sell_wait_v1") == !sell_wait.empty(), "checkpoint TP SELL wait policy mismatch");
    if (!sell_wait.empty()) {
        const auto& saved = cycles.at("filled_sell_wait_v1");
        require(saved.is_array() && saved.size() == sell_wait.size(), "checkpoint TP SELL venue count mismatch");
        for (std::size_t v = 0; v < sell_wait.size(); ++v) sell_wait[v].restore(saved[v]);
    }
    for (const auto& p : pairs) {
        const bool pending = p.quantity.sign() > 0 && pair_exit_blocks_buy(p, p.source->venue_index);
        require(!p.awaiting_exit_quote || (zero_missing_quotes(p.pending_global_sell) && pending && !p.accepted_sell_lots.sign() &&
                !p.sell.sign() && !p.next_exit_review_ms), "invalid missing-quote exit in checkpoint");
        require((p.next_exit_review_ms != 0) == (sell_review_interval_ms && pending && !p.awaiting_exit_quote) &&
                (!p.next_exit_review_ms || (p.next_exit_review_ms - p.last_ms <= sell_review_interval_ms &&
                 (!review_once || p.next_exit_review_ms - sell_review_interval_ms >=
                  std::max(p.entry_ms, p.first_exit_signal_ms)))),
                "checkpoint exit review ownership mismatch");
        require((p.first_exit_signal_ms >= 0) == (!sell_wait.empty() && pending),
                "checkpoint first exit signal ownership mismatch");
    }
    pending_venue_by_venue.fill(0);
    for (const auto& p : pairs) if (p.pending_venue_sell) {
        const auto v = p.source->venue_index;
        require(release_venue_pairs && (independent_minute_cycles || venue_cycles[v].exiting) && !p.pending_global_sell,
                "unexpected pending venue SELL");
        ++pending_venue_by_venue[v];
    }
    for (std::size_t v = 0; v < venues.size(); ++v) {
        const auto& saved = cycles.at("venues").at(v);
        require(saved.contains("pending_venue_positions") == release_venue_pairs, "venue exit policy mismatch");
        if (release_venue_pairs)
            require(saved.at("pending_venue_positions") == pending_venue_by_venue[v] &&
                    venue_cycles[v].exiting == (!independent_minute_cycles && pending_venue_by_venue[v] > 0),
                    "checkpoint venue exit inventory mismatch");
    }
    pending_global_count = 0; pending_global_by_venue.fill(0); venues_to_rearm = 0;
    for (const auto& p : pairs) if (p.pending_global_sell) {
        require(release_global_pairs && (independent_minute_cycles || global_cycle.exiting), "unexpected pending global SELL");
        ++pending_global_count; ++pending_global_by_venue[p.source->venue_index];
        if (!independent_minute_cycles) venues_to_rearm |= 1U << p.source->venue_index;
    }
    const auto& global = cycles.at("global");
    require(global.contains("pending_original_positions") == release_global_pairs, "global exit policy mismatch");
    if (!release_global_pairs) return;
    require(global.at("pending_original_positions") == pending_global_count &&
            global_cycle.exiting == (!independent_minute_cycles && pending_global_count > 0), "checkpoint global SELL ownership mismatch");
    for (std::size_t v = 0; v < venues.size(); ++v)
        require(cycles.at("venues").at(v).at("pending_original_positions") == pending_global_by_venue[v] &&
                !(venue_cycles[v].exiting && pending_global_by_venue[v]), "checkpoint venue SELL ownership mismatch");
}
