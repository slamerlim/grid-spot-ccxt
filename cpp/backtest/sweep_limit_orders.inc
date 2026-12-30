// Versioned offline LIMIT execution. Each configuration owns its outstanding orders.
bool limit_orders = false;
bool release_global_pairs = false;
bool release_venue_pairs = false;
bool reprice_on_scope_tp = false;
bool zero_venue_tp = false, zero_global_tp = false;
bool last_known_tp = false;
bool equity_tp = false;
Integer portfolio_initial;
// Read only a mark seen by this pair in the current listing and denomination.
// Never move its observation time forward or synthesize a price event.
bool has_exit_mark(const Pair& p, std::int64_t timestamp) const {
    return p.last_bits && p.last_ms <= timestamp && p.last_ms >= p.relisted_ms &&
        !p.stopped() && !(p.units && (p.units->paused || p.units->reopen || p.units->stranded));
}
bool restart_global_minimum = false;
// Offline study: rearm the TP calculation at its signal while each original
// LIMIT remains assigned to that signal, funded, and ineligible for BUY.
bool independent_minute_cycles = false;
bool global_exit_net_check = false;
// Paired offline control only. The normal path never resets a grid without inventory.
bool empty_reset_control = false;
bool active_for_tp(const Pair& p, bool global) const {
    return p.position() && !p.stopped() && !delisting_order(p) && !(p.units && (p.units->paused || p.units->stranded)) && !p.detached_global_sell &&
        (!independent_minute_cycles || (!p.pending_global_sell && (global || !p.pending_venue_sell)));
}
bool zero_missing_quotes(bool global) const {
    return global ? zero_global_tp : zero_venue_tp;
}
Rational scope_limit(const Pair& p, const Source& source, const Integer& lots) const {
    const auto lowest = source.rules.min_cost / source.quantity_scale.decode(lots * source.quantity_coefficient);
    return source.rules.round(max(Float32Price{p.last_bits}.exact(), lowest), true);
}
// Called only after the full portfolio mark has passed the threshold. Both
// scopes use the same last observed marks, even when every quote is fresh.
// Keep losses, but never finance an exit with a gain on unofferable inventory.
struct TpInventory {
    Integer excluded;
    bool eligible = false, fresh_member = false;
};
TpInventory tp_inventory(std::size_t scope, std::int64_t timestamp) const {
    const bool global = scope == venues.size();
    TpInventory inventory;
    // Open indices remain sorted across fills and restore. Sources from
    // each venue are contiguous, including positions no longer selected.
    auto first = balance_open.begin(), end = balance_open.end();
    if (!global) {
        const auto [lo, hi] = venue_pair_ranges[scope];
        first = std::lower_bound(first, end, lo);
        end = std::lower_bound(first, end, hi);
    }
    for (; first != end; ++first) {
        const auto& p = pairs[*first];
        const auto& s = *p.source;
        const bool pending = delisting_order(p) || p.detached_global_sell || p.pending_global_sell || (!global && p.pending_venue_sell);
        if (pending && !equity_tp) continue;
        // Cycle thresholds use thousandths. Remove only the positive net
        // contribution after both fees, independently for each remainder.
        const auto cap = [&](const Integer& value, const Integer& basis) {
            const auto net = value * Integer(998) - basis * Integer(1002);
            if (net.sign() > 0) inventory.excluded += net * (global ? s.to_total : s.to_venue);
        };
        const auto lots = s.sell_lots(p.quantity);
        const bool offer = has_exit_mark(p, timestamp) && lots >= s.rules.minimum_lots &&
            (!s.maximum_lots || lots <= *s.maximum_lots) &&
            (!s.maximum_cost_units || s.sell_fits(scope_limit(p, s, lots), lots));
        inventory.eligible |= offer && !pending;
        if (mr.confirm_minutes && !mr.carry_gaps && !inventory.fresh_member && p.last_ms == timestamp && active_for_tp(p, false))
            inventory.fresh_member = true;
        if (!p.residue() && lots == p.quantity) {
            // A valid LIMIT may need a higher price to meet minimum notional.
            // Do not use a paper gain below that minimum to trigger the exit.
            if (!offer || p.metrics.value < s.minimum_cost_units) cap(p.metrics.value, p.metrics.spent);
            continue;
        }
        const auto mark = (*s.price_coefficient)(p.last_bits);
        if (p.residue()) cap(p.units->value(mark), p.units->basis);
        Integer tail_cost;
        // A newly coarser step can also leave a tail inside the basket
        // outside a full SELL. Use the same FIFO basis as SELL.
        if (lots < p.quantity) {
            require(p.units != nullptr, "missing cost basis for changed SELL step");
            const auto tail = p.quantity - lots;
            tail_cost = p.units->tail_basis(s, tail);
            cap(tail * mark, tail_cost);
        }
        const auto value = lots * mark;
        if (!offer || value < s.minimum_cost_units) cap(value, p.principal() - tail_cost);
    }
    return inventory;
}
bool capped_tp_reached(const Cycle& cycle, const Metrics& metrics, std::size_t scope,
                       std::int64_t timestamp) const {
    const auto [excluded, eligible, fresh_member] = tp_inventory(scope, timestamp);
    if (mr.confirm_minutes && !mr.carry_gaps && !fresh_member) return false;
    if (!eligible || !excluded.sign()) return eligible;
    const auto cash = equity_tp ? metrics.cash_basis :
        metrics.cash_basis + cycle.detached_spent + cycle.detached_spent / Integer(500);
    const auto value = equity_tp ? metrics.value : metrics.value - cycle.detached_value;
    return selection::net_target_reached(cash * Integer(1000), value * Integer(1000),
                                         value * Integer(2), cycle.threshold + excluded);
}

// Only the original policy requires consecutive observations.
// Offsets 0,1,2,3 seconds are the replay's four synchronized price phases.
bool confirmed_equity_tp(Cycle& cycle, const Metrics& metrics, const Integer& pnl,
                         unsigned target, std::size_t scope, std::int64_t timestamp) {
    if (!mr.carry_gaps && cycle.confirmation_start_ms >= 0) {
        const auto last = cycle.confirmation_last_ms;
        const auto expected = last % minute_ms == 3000 ? minute_ms - 3000 : 1000;
        if (timestamp - last != expected) cycle.clear_confirmation();
    }
    const bool mean = mr.venue_mean && scope != venues.size();
    if (mean && cycle.confirmation_start_ms < 0 && (cycle.cutoff_dirty || cycle.mean_pending)) {
        // A changed order or fill invalidates the working set. Below the
        // smallest possible step even the uncapped mark cannot qualify.
        // Defer scanning the venue until the cached lower bound is reached.
        const auto minimum = mr.listings ? 20U : mr.wick_days ? 6U : grid_index + 1; // half points
        if (cycle.cutoff_dirty) {
            cycle.set_equity_target(wallets[scope].initial, minimum);
            cycle.mean_pending = true;
        }
        if (!cycle.triggered(metrics, pnl, target)) return false;
        cycle.mean_pending = false;
        // Count each working grid once, including a flat grid waiting for a
        // resting BUY. Exclude unfunded grids and prior scope exits.
        const auto [first, end] = venue_pair_ranges[scope];
        cycle.working_grids = cycle.grid_step_sum = 0;
        for (auto i = first; i < end; ++i) {
            const auto& p = pairs[i];
            if (!allocation(p).planned || (!p.posted_bits && !active_for_tp(p, false))) continue;
            cycle.grid_step_sum += cycle_step_half_pct(p);
            ++cycle.working_grids;
        }
        if (cycle.grid_step_sum > minimum * cycle.working_grids)
            cycle.set_equity_target(wallets[scope].initial, cycle.grid_step_sum, cycle.working_grids);
    }
    if (mean && !cycle.working_grids) return false;
    if (!cycle.triggered(metrics, pnl, target) || !capped_tp_reached(cycle, metrics, scope, timestamp)) {
        cycle.clear_confirmation();
        return false;
    }
    if (!mr.confirm_minutes) return true;
    if (cycle.confirmation_start_ms < 0) cycle.confirmation_start_ms = timestamp;
    cycle.confirmation_last_ms = timestamp;
    return timestamp - cycle.confirmation_start_ms >= minute_ms * mr.confirm_minutes;
}

void restore_tp_confirmation(Cycle& cycle, const J& row, std::size_t scope, std::int64_t checkpoint_ms) {
    if (!row.contains("tp_confirmation_v1")) return;
    const auto& state = row.at("tp_confirmation_v1");
    const auto start = state.at("start_ms").get<std::int64_t>();
    const auto& count = state.at("working_grids");
    const auto& sum = state.at("grid_step_sum_half_pct");
    const bool mean = mr.venue_mean && scope != venues.size();
    const auto size = mean ? venue_pair_ranges[scope].second - venue_pair_ranges[scope].first : 0;
    require(mr.confirm_minutes && !cycle.exiting && state.at("start_ms").is_number_integer() &&
            start >= chart_origin && start >= cycle.last_exit_ms && start <= checkpoint_ms &&
            start % minute_ms <= 3000 && start % 1000 == 0 &&
            state.at("last_ms") == checkpoint_ms && checkpoint_ms - start < minute_ms * mr.confirm_minutes &&
            count.is_number_unsigned() && sum.is_number_unsigned() && count <= size &&
            (mean ? count > 0 && sum <= count.get<unsigned>() * 100 : count == 0 && sum == 0),
            "invalid TP confirmation checkpoint");
    cycle.confirmation_start_ms = start;
    cycle.confirmation_last_ms = checkpoint_ms;
    if (mean) {
        cycle.working_grids = count;
        cycle.grid_step_sum = sum;
        require(mr.wick_days ? cycle.grid_step_sum >= 6 * cycle.working_grids &&
                               cycle.grid_step_sum <= 2 * mr.listing_ceiling() * cycle.working_grids &&
                               cycle.grid_step_sum % 2 == 0
              : mr.listings ? cycle.grid_step_sum >= 20 * cycle.working_grids && cycle.grid_step_sum % 10 == 0
                            : cycle.grid_step_sum == (grid_index + 1) * cycle.working_grids,
                "invalid frozen venue TP step in checkpoint");
        cycle.set_equity_target(wallets[scope].initial, cycle.grid_step_sum, cycle.working_grids);
    }
}

// Snapshot before cancelling orders. Reserved quote is already in wallet cash.
// Every venue participates in a global reset, including idle venues.
void snapshot_tp_equity(std::size_t scope, std::int64_t timestamp, J& event) {
    const bool global = scope == venues.size();
    const auto& cycle = global ? global_cycle : venue_cycles[scope];
    const auto& metrics = global ? total : venues[scope];
    if (mr.confirm_minutes) event["confirmation_start_ms"] = cycle.confirmation_start_ms;
    if (!global && mr.venue_mean) {
        event["working_grids"] = cycle.working_grids;
        event["grid_step_sum_half_pct"] = cycle.grid_step_sum;
        event["target_pct"] = number(Rational(cycle.grid_step_sum) / Rational(2 * cycle.working_grids));
    } else if (mr.confirm_minutes) {
        event["target_pct"] = number(Rational(global ? global_tp_half_percent : exchange_tp_half_percent) / Rational(2));
    }
    event["equity_before"] = Cycle::equity_scale(metrics).render(*cycle.equity_reference);
    Integer sum;
    for (std::size_t i = global ? 0 : scope; i < (global ? venues.size() : scope + 1); ++i) {
        const auto& m = venues[i];
        const auto& initial = wallets[i].initial;
        const auto net = (initial + m.cash_basis) * Integer(1000) + m.value * Integer(998)
            - tp_inventory(i, timestamp).excluded;
        venue_cycles[i].set_equity(initial, net, exchange_tp_half_percent);
        if (global) {
            sum += net * venue_to_portfolio[i];
            event["venue_equity_at_signal"].push_back(Cycle::equity_scale(m).render(net));
        }
    }
    if (global) global_cycle.set_equity(portfolio_initial, std::move(sum), global_tp_half_percent);
    event["equity_at_signal"] = Cycle::equity_scale(metrics).render(*cycle.equity_reference);
}
// Test the inventory entering this global exit, without any prior realized
// gains. Earlier global exits already own their orders and their cost.
bool global_exit_covers_cost(const Block& view, std::size_t begin, std::size_t end,
                             unsigned price_phase) const {
    const auto cost = total.spent - global_cycle.detached_spent;
    // Both sides charge 1/500. Old marks are only an upper bound on fresh proceeds.
    const auto required = cost * Integer(501);
    if (!cost.sign() || (total.value - global_cycle.detached_value) * Integer(499) < required)
        return false;
    Integer proceeds;
    for (auto row = begin; row < end; ++row) {
        const auto& r = view.records[row];
        const auto& p = pairs[r.source];
        if (!active_for_tp(p, true)) continue;
        const auto& s = *p.source;
        const auto lots = s.sell_lots(p.quantity);
        if (lots < s.rules.minimum_lots || (s.maximum_lots && lots > *s.maximum_lots)) continue;
        // Keep missing prices and unsellable remainders at zero proceeds.
        // A minimum notional can raise the LIMIT, never the observed price.
        if (s.maximum_cost_units && !s.sell_fits(scope_limit(p, s, lots), lots)) continue;
        proceeds += lots * r.coefficients[price_phase] * s.to_total;
    }
    return proceeds * Integer(499) >= required;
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
                (filled_positions > 0 || !filled_cost.sign()) &&
                (!filled_positions || filled_cost.sign()) &&
                filled_cost.sign() == filled_cost_ms.sign(), "invalid filled TP SELL statistics");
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
    // The head is the highest remaining funded BUY. After an elevated
    // addition, average cost + TP can fall back inside the resting grid.
    // Keep every BUY and raise only the new aggregate SELL.
    if (p.posted_bits && p.sell <= p.buy) {
        p.sell = local_tp_price(p, source, p.buy, holding_tp_ms && timestamp - p.entry_ms >= holding_tp_ms);
        p.sell_bits = sell_cutoff(p.sell);
        if (p.sell_per_anchor.sign()) p.sell_per_anchor = p.sell / p.anchor;
    }
    const auto lots = source.sell_lots(p.quantity);
    if (mr.study.split())
        p.sell_grid = split::rebuild(source, p.sell_grid, lots, p.sell,
                                      allocation(p).frozen_sell_pct);
    const bool accepted = mr.study.split() ? !p.sell_grid.empty() : source.sell_fits(p.sell, lots);
    if (accepted && stability_audit) {
        const auto basis = lots == p.quantity ? p.principal() :
            p.principal() - p.units->tail_basis(source, p.quantity - lots);
        const auto gross = source.money_scale.encode(p.sell * source.rules.amount_tick) * lots;
        require(gross - gross / Integer(500) > buy_with_fees(basis), "unprofitable individual SELL offer");
    }
    balance_replace_sell(p, source, accepted ? lots : Integer(), mark, timestamp);
    if (!accepted) {
        p.sell_bits = last_float + 1;
        if (mr.study.split()) p.sell_per_anchor = Rational();
    }
}

void execute_sell(Pair& p, const Source& source, std::int64_t timestamp, std::uint32_t bits,
                  const char* exit_scope) {
    const auto cost_per_lot = source.money_scale.encode(p.sell * source.rules.amount_tick);
    // A change of lot size can leave units outside the accepted order.
    if (limit_orders && p.sell_grid.size() <= 1) p.settle_offer(source);
    const auto order_lots = p.sell_grid.empty() ? p.quantity : p.sell_grid.front().lots;
    fill(p, source, timestamp, false, p.sell, order_lots, cost_per_lot, exit_scope, bits);
}

void place_scope_sell(Pair& p, const Source& source, const Integer& mark, std::int64_t timestamp, bool review) {
    require(last_known_tp ? has_exit_mark(p, timestamp) : (p.last_bits > 0 && p.last_ms == timestamp),
            "cannot price a scope SELL without a permitted price");
    if (!delisting_order(p) && sell_review_interval_ms && !(review && review_once)) {
        require(timestamp <= std::numeric_limits<std::int64_t>::max() - sell_review_interval_ms,
                "TP SELL review timestamp overflow");
        p.next_exit_review_ms = timestamp + sell_review_interval_ms;
    }
    const auto lots = source.sell_lots(p.quantity);
    // Repricing is discretionary. Preserve a grandfathered order when a
    // changed minimum or step prevents a valid replacement. Explicit venue
    // cancellations have already cleared accepted_sell_lots.
    const bool working = p.accepted_sell_lots.sign() > 0 && review && p.sell_grid.empty();
    p.sell_grid.clear();
    if (lots >= source.rules.minimum_lots) {
        const auto price = scope_limit(p, source, lots);
        // Keep the position and TP ownership if its whole basket cannot be
        // offered at this tick. Only a later eligible quote can place a SELL.
        if (!source.sell_fits(price, lots)) {
            if (working) return;
            p.sell = price;
            p.sell_bits = last_float + 1;
            balance_replace_sell(p, source, Integer(), mark, timestamp);
            return;
        }
        if (working && p.sell == price) return;
        if (review && working && !sell_wait.empty() && !delisting_order(p))
            ++sell_wait[source.venue_index].periodic_replacements;
        p.sell = price;
        p.sell_bits = sell_cutoff(p.sell);
        balance_replace_sell(p, source, lots, mark, timestamp);
    } else {
        if (working) return;
        p.sell = Rational(); p.sell_bits = last_float + 1;
        balance_replace_sell(p, source, Integer(), mark, timestamp);
    }
}

void start_limit_scope(const std::vector<Source>&, std::int64_t timestamp, std::size_t venue_index) {
    const bool global = venue_index == venues.size();
    auto& cycle = global ? global_cycle : venue_cycles[venue_index];
    if (global ? cycle.exiting : venue_exit_blocked(venue_index)) return;
    cycle.exiting = true;
    // An accepted exit belongs to exactly one scope. Taking over an older
    // venue order, repricing it, or filling it later never emits a new signal.
    if (balance_daily) {
        pending_series.push_back({{"kind", "balance_tp_start_v1"}, {"config_id", id},
            {"scope_index", global ? 0U : venue_index + 1}, {"timestamp_ms", timestamp}});
        if (equity_tp) snapshot_tp_equity(venue_index, timestamp, pending_series.back());
    }
    if (record_exit_episodes) exit_episodes.push_back({global ? 0U : venue_index + 1, 0, 0, timestamp, -1});
    const auto [begin, end] = global ? std::pair<std::size_t, std::size_t>{0, pairs.size()} : venue_pair_ranges[venue_index];
    for (auto index = begin; index < end; ++index) {
        auto& p = pairs[index]; const auto& source = *p.source;
        if (p.detached_global_sell || delisting_order(p) ||
            (p.stopped() && (exit_on_delisting || p.source->rename_at))) continue;
        const auto v = source.venue_index;
        if (independent_minute_cycles) {
            // Global may take over a pending venue sale. That position has
            // already been removed from venue targets, but still counts globally.
            if (p.pending_global_sell || (!global && p.pending_venue_sell)) continue;
            if (p.position()) {
                if (!p.pending_venue_sell) venue_cycles[v].detach(p.metrics, source.to_venue);
                if (global) global_cycle.detach(p.metrics, source.to_total);
            }
        }
        if (record_exit_episodes && p.position()) observe_exit_member(index, global);
        // Only the positions present at a venue signal own its accepted exit orders.
        const bool inherit_venue_sell = global && venue_cycles[v].exiting &&
            (!release_venue_pairs || p.pending_venue_sell);
        if (global && p.pending_venue_sell) {
            require(pending_venue_by_venue[v] > 0, "venue SELL ownership underflow at takeover");
            p.pending_venue_sell = false;
            --pending_venue_by_venue[v];
        } else if (!global && release_venue_pairs && p.position()) {
            p.pending_venue_sell = true;
            ++pending_venue_by_venue[v];
        }
        if (global && release_global_pairs && p.position()) {
            p.pending_global_sell = true;
            ++pending_global_count; ++pending_global_by_venue[source.venue_index];
        }
        if (!sell_wait.empty() && p.position() && p.first_exit_signal_ms < 0)
            p.first_exit_signal_ms = timestamp;
        end_rank_grace(p);
        if (strict_grid) p.withdraw_buy();
        if (p.sell_per_anchor.sign()) p.sell_per_anchor = Rational();
        if (p.rank_observed && p.rank_target != RankTarget::Ordinary) rank_event(p, timestamp, "scope_takeover");
        p.rank_target = RankTarget::Ordinary; p.rank_reduced_sell = false;
        if (p.additions_expired) clear_pending_addition(p);
        if (inherit_venue_sell && !reprice_on_scope_tp && !keep_accepted_scope_sell) {
            if (release_global_pairs && !p.pending_global_sell) p.balance_order_dirty = true;
            continue;
        }
        if (p.last_bits != 0 && balance_enabled)
            balance_order_event(p, source, (*source.price_coefficient)(p.last_bits), timestamp, false);
        if (!p.position()) { prepare_limit_reentry(p, source, nullptr, timestamp); continue; }
        if (keep_accepted_scope_sell && p.accepted_sell_lots.sign() > 0 && p.sell_grid.empty()) continue;
        const auto mark = (*source.price_coefficient)(p.last_bits);
        if (p.stopped() || (p.units && (p.units->paused || p.units->stranded)) ||
            (last_known_tp && !has_exit_mark(p, timestamp)) ||
            (zero_missing_quotes(global) && p.last_ms != timestamp)) {
            // Preserve ownership while the venue or the price is unavailable.
            p.awaiting_exit_quote = true;
            p.sell_grid.clear();
            p.sell = Rational(); p.sell_bits = last_float + 1; p.next_exit_review_ms = 0;
            balance_replace_sell(p, source, Integer(), mark, timestamp);
            continue;
        }
        if (last_known_tp) p.awaiting_exit_quote = false;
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
                         const Integer& mark, std::int64_t timestamp, BalanceDelta* prepared, bool can_fill) {
    auto& p = pairs[index];
    if (p.units && unit_quote(p, source, bits, mark, timestamp)) return true;
    if (!pair_exit_blocks_buy(p, source.venue_index)) return false;
    const bool quote_changed = p.last_bits != bits;
    const auto previous_observation = p.last_ms;
    p.last_bits = bits; p.last_ms = timestamp;
    if (!p.quantity.sign()) return true;
    auto& venue = venues[source.venue_index];
    p.metrics.longest = std::max(p.metrics.longest, timestamp - p.entry_ms);
    venue.longest = std::max(venue.longest, p.metrics.longest);
    total.longest = std::max(total.longest, p.metrics.longest);
    // The resting order sees the price first. Review any surviving amount afterwards.
    const bool due = sell_review_interval_ms && timestamp >= p.next_exit_review_ms &&
        (!review_once || previous_observation < p.next_exit_review_ms);
    const bool new_minute = review_each_minute && timestamp / minute_ms > previous_observation / minute_ms;
    const bool review = (review_each_observation && quote_changed) || due || new_minute;
    if (!can_fill || !p.accepted_sell_lots.sign() || bits < p.sell_bits ||
        (exit_on_delisting && p.sell_posted_ms >= timestamp)) {
        if (quote_changed && prepared) {
            apply_prepared_mark(p, source, *prepared);
            p.metrics.observe_price(timestamp, prepared->venue.sign() > 0);
            if (p.detached_global_sell) {
                global_cycle.detached_value += prepared->portfolio;
                venue_cycles[source.venue_index].detached_value += prepared->venue;
            }
            if (independent_minute_cycles) {
                venue_cycles[source.venue_index].detached_value += prepared->venue;
                if (p.pending_global_sell) global_cycle.detached_value += prepared->portfolio;
            }
        } else if (quote_changed) {
            auto value = p.marked(mark);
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
        if (review) place_scope_sell(p, source, mark, timestamp, true);
        if (due && restart_global_minimum && p.pending_global_sell &&
            p.accepted_sell_lots.sign() > 0 && p.sell > source.rules.round(Float32Price{bits}.exact(), true)) {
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
    const auto price = p.sell;
    const auto before_spent = p.metrics.spent, before_value = p.metrics.value;
    const auto before_realized = p.metrics.realized, before_fees = p.metrics.fees;
    if (balance_enabled) balance_before_point(p, source, mark, timestamp);
    const bool global_sell = release_global_pairs ? (p.pending_global_sell || p.detached_global_sell) : global_cycle.exiting;
    execute_sell(p, source, timestamp, bits, global_sell ? "global" : "venue");
    const auto released = before_spent - p.metrics.spent;
    const auto realized = p.metrics.realized - before_realized, fee = p.metrics.fees - before_fees;
    p.next_exit_review_ms = 0;
    if (record_exit_episodes) observe_exit_fill(index, timestamp);
    if (!sell_wait.empty()) {
        require(p.first_exit_signal_ms >= 0 && timestamp > p.first_exit_signal_ms,
                "TP SELL fill without a previous signal");
        auto& w = sell_wait[source.venue_index];
        const auto principal = released * source.to_total;
        w.filled_cost += principal; w.filled_cost_ms += principal * Integer(timestamp - p.first_exit_signal_ms);
        ++w.filled_positions;
        p.first_exit_signal_ms = -1;
    }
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
    p.metrics.value = p.marked(mark); p.metrics.update_cash_basis(); p.metrics.observe(timestamp);
    if (p.detached_global_sell || independent_minute_cycles) {
        if (global_sell)
            global_cycle.settle_detached(before_spent, before_value, realized, fee,
                source.to_total, global_tp_half_percent, p.metrics.spent);
        venue_cycles[source.venue_index].settle_detached(before_spent, before_value, realized, fee,
                                                        source.to_venue, exchange_tp_half_percent, p.metrics.spent);
        p.detached_global_sell = false;
    }
    for (const auto& [metrics, scale] : std::array<std::pair<Metrics*, const Integer*>, 2>{{
            {&total, &source.to_total}, {&venue, &source.to_venue}}}) {
        metrics->spent -= released * *scale; metrics->value += (p.metrics.value - before_value) * *scale;
        metrics->realized += realized * *scale; metrics->fees += fee * *scale;
        metrics->update_cash_basis(); ++metrics->sells;
    }
    if (balance_enabled) balance_after_point();
    global_cycle.invalidate(); venue_cycles[source.venue_index].invalidate();
    prepare_limit_reentry(p, source, &price, timestamp);
    return true;
}
void finish_limit_scope(const std::vector<Source>&, std::int64_t timestamp, std::size_t venue_index) {
    const bool global = venue_index == venues.size();
    // An otherwise completed cycle can still own a sub-lot. Never write off its basis.
    const auto reset = [&](Cycle& cycle, const Metrics& m, unsigned target) {
        if (m.spent.sign()) {
            Integer remaining;
            for (const auto& pair : pairs)
                if (pair.residue() && (&m == &total || &m == &venues[pair.source->venue_index]))
                    remaining += pair.units->basis * (&m == &total ? pair.source->to_total : pair.source->to_venue);
            require(remaining == m.spent, "aggregate cycle reset with tradable exposure");
            cycle.reset(m, timestamp, target);
        } else cycle.reset(m, timestamp);
    };
    if (global) {
        reset(global_cycle, total, global_tp_half_percent);
        for (std::size_t i = 0; i < venues.size(); ++i) reset(venue_cycles[i], venues[i], exchange_tp_half_percent);
    } else if (release_venue_pairs) {
        venue_cycles[venue_index].reset(venues[venue_index], timestamp, exchange_tp_half_percent,
                                        !independent_minute_cycles);
    } else reset(venue_cycles[venue_index], venues[venue_index], exchange_tp_half_percent);
    if (balance_enabled) {
        const auto [begin, end] = global ? std::pair<std::size_t, std::size_t>{0, pairs.size()} : venue_pair_ranges[venue_index];
        for (auto i = begin; i < end; ++i) sync_limit_reentry(pairs[i], *pairs[i].source, timestamp);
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
        const bool pending = p.position() && pair_exit_blocks_buy(p, p.source->venue_index);
        require(!p.awaiting_exit_quote || ((p.stopped() || p.source->origin || zero_missing_quotes(p.pending_global_sell) || (p.units && (p.units->paused || p.units->stranded))) && pending && !p.accepted_sell_lots.sign() &&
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
