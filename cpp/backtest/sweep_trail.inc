// A crossed resting SELL executes at the old price, even on the observation
// completing the timer. Scope exits retain their own lifecycle.
bool can_lift_open(Pair& p, const Source& source, std::uint32_t bits) const {
    if (!p.quantity.sign() || p.accepted_sell_lots != p.quantity ||
        pair_exit_blocks_buy(p, source.venue_index))
        return false;
    // A touch is not a fill, but is too late to move this offer. Only the
    // float immediately below the strict cutoff can be exactly equal.
    if (bits >= p.sell_bits || (bits + 1 == p.sell_bits && Float32Price{bits}.exact() == p.sell)) {
        p.trail_since = -1;
        p.trail_low = 0;
        return false;
    }
    return true;
}

bool trail_ready(Pair& p, const Source& source, std::uint32_t bits, std::int64_t now,
                 std::uint32_t& proposed_anchor) {
    // Until the order or its terms change, the rounded first BUY crosses the
    // current BUY at one precise float32 boundary, including significant prices.
    if (p.trail_terms != &source) {
        // A cold cache on restart must preserve the checkpointed interval.
        // apply_rules resets the interval on an actual change of terms.
        const auto selected = selected_cycle_step(p);
        const auto level = p.position() ? p.level : 1U;
        const auto& factor = selection_levels(selected).at(level);
        const auto& rules = source.rules;
        const auto base = rules.significant ? rules.round(p.buy) : p.buy;
        if (first_level_on_floor(selected, level)) {
            p.trail_threshold = base.sign() ? sell_cutoff(base / factor) : 1;
        } else {
            // The smallest decimal tick followed by upward rounding gives
            // the successor even when the significant quantum changes at 10^n.
            auto next = base + rules.price_tick;
            if (rules.significant) next = rules.round(next, true);
            p.trail_threshold = buy_cutoff(next / factor) + 1;
        }
        p.trail_terms = &source;
    }
    if (bits < p.trail_threshold) {
        p.trail_since = -1; p.trail_low = 0;
    } else if (p.trail_since < 0 || (!mr.carry_gaps && p.last_ms / minute_ms + 1 < now / minute_ms)) {
        p.trail_since = now;
        if (mr.trail_minimum) p.trail_low = bits;
    } else {
        if (mr.trail_minimum) p.trail_low = std::min(p.trail_low, bits);
        if (now - p.trail_since >= mr.trail_minutes * minute_ms) {
            if (mr.trail_minimum) proposed_anchor = p.trail_low;
            p.trail_since = -1; p.trail_low = 0;
            return true;
        }
    }
    return false;
}

void raise_grid_orders(Pair& p, const Source& source, std::uint32_t bits,
                      std::uint32_t anchor_bits, const Integer& mark, std::int64_t now) {
    const auto anchor = Float32Price{anchor_bits}.exact();
    const bool open = p.position();
    // Confirm against the resting grid. Reprice only an empty replacement,
    // after a genuine upward move and before checking the full new reserve.
    const bool refresh = mr.study.top && !open && allocation(p).allowed;
    const auto selected = refresh ? allocation(p).next_listing[3] : selected_cycle_step(p);
    if (refresh && anchor <= p.anchor) return;
    const auto& levels = selection_levels(selected);
    const auto level = open ? p.level : 1U;
    const auto first = source.rules.round(anchor * levels.at(level), first_level_on_floor(selected, level));
    if (first <= p.buy || first >= anchor || !source.buy_fits(first)) return;
    Rational lift_ratio, new_sell;
    if (open) {
        if (anchor <= p.anchor || source.sell_lots(p.quantity) != p.quantity) return;
        lift_ratio = p.sell_per_anchor.sign() ? p.sell_per_anchor : p.sell / p.anchor;
        new_sell = source.rules.round(anchor * lift_ratio, true);
        if (new_sell <= p.sell) return;
        if (mr.study.split()) {
            if (split::rebuild(source, p.sell_grid, p.quantity, new_sell,
                               allocation(p).frozen_sell_pct).empty()) return;
        } else if (!source.sell_fits(new_sell, p.quantity)) return;
    }
    const auto i = static_cast<std::size_t>(&p - pairs.data());
    const auto need = open || source.maximum_cost_units || source.maximum_lots
        ? full_ladder(source, anchor, selected, false, !p.entry_ms, true, open ? &p : nullptr)
        : cached_ladder(i, anchor_bits, anchor, selected, false, false);
    if (!need.sign()) return;
    const auto v = source.venue_index;
    const auto other = balances[v + 1].quote_used - pair_reserves[i] * source.to_venue;
    if (!funding::admits(venue_cash(p, source), buy_with_fees(other), venues[v].scale->encode(need)))
        return; // no cancellation, no wallet wait, old BUYs still executable
    if (refresh) {
        auto& state = allocation(p);
        state.step = selected;
        state.cycle_P = state.P;
        state.frozen_listing = state.next_listing;
        state.frozen_top = state.next_top;
        state.frozen_sell_pct = state.next_sell_pct;
        ++planned_by_step.at(selected);
    }
    p.withdraw_buy();
    p.anchor = anchor; p.floor = anchor * floor_factor; p.level = level - 1;
    allocation(p).cycle_limit = need;
    if (open) allocation(p).cycle_limit = need + source.money_scale.decode(buy_with_fees(p.metrics.spent));
    next_buy(p, source, anchor);
    Integer admitted;
    post_grid(p, source, now, bits, &admitted);
    require(p.posted_bits && p.buy == first, "inconsistent funded grid uplift");
    if (open) {
        require(source.money_scale.decode(buy_with_fees(admitted)) == need, "incomplete remaining BUY lift");
        p.lift_budget = Pair::LiftBudget{level, p.metrics.spent, now};
        p.sell_per_anchor = std::move(lift_ratio);
        p.sell = std::move(new_sell);
        p.sell_bits = sell_cutoff(p.sell);
        accept_individual_sell(p, source, mark, now);
        ++p.sell_uplifts;
    }
    if (mr.trail_minimum) { ++p.uplifts; p.raised_head = true; }
    balance_order_event(p, source, mark, now, true, &admitted);
}
