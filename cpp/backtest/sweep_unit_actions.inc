// The schedule is derived from the immutable plan and each checkpointed pair cursor.
using UnitStep = std::tuple<std::int64_t, std::size_t, bool>;
std::vector<UnitStep> unit_steps;
void schedule_units() {
    unit_steps.clear();
    for (std::size_t i = 0; i < pairs.size(); ++i) {
        const auto& p = pairs[i];
        if (!p.units) continue;
        const auto& events = p.source->actions;
        for (auto n = p.units->next; n < events.size(); ++n) {
            if (n != p.units->next || !p.units->paused) unit_steps.emplace_back(events[n].halt, i, false);
            unit_steps.emplace_back(events[n].at, i, true);
        }
    }
    std::sort(unit_steps.rbegin(), unit_steps.rend());
}

void apply_units(std::int64_t now) {
    while (!unit_steps.empty() && std::get<0>(unit_steps.back()) <= now) {
        const auto [at, index, convert] = unit_steps.back();
        unit_steps.pop_back();
        auto& p = pairs[index];
        const auto& s = *p.source;
        if (!wallets.empty()) wallets[s.venue_index].waiting.erase(index);
        auto& u = *p.units;
        const auto& event = s.actions.at(u.next);
        if (p.stopped()) {
            // Never convert a previous listing's inventory through an action
            // on the new token sharing its ticker.
            u.paused = !convert;
            if (convert) ++u.next;
            u.restore_grid = false;
            continue;
        }
        if (!convert) {
            // A halt cancels the exchange orders, not the intent to finish an exit.
            require(!u.paused && at == event.halt, "duplicate token halt");
            u.paused = true;
            u.restore_grid = p.buy_bits && p.level;
            p.sell_per_anchor = Rational();
            p.lift_budget.reset();
            end_rank_grace(p);
            p.withdraw_buy();
            p.buy_bits = 0; p.buy = Rational();
            p.sell_bits = last_float + 1; p.sell = Rational();
            p.accepted_sell_lots = Integer();
            p.sell_grid.clear();
            p.balance_order_dirty = true;
            p.next_exit_review_ms = 0;
            if (pair_exit_blocks_buy(p, s.venue_index) && p.position()) p.awaiting_exit_quote = true;
            if (balance_enabled) {
                balance_set_quote(p, s, Integer());
                balance_set_free(p, s, p.metrics.value);
            }
            continue;
        }
        require(u.paused && at == event.at && at == now, "missing first quote after token change");
        const auto before = p.exact_quantity() + u.remainder * s.rules.amount_tick;
        const bool owned = p.position();
        p.quantity = u.convert(s, p.quantity, p.metrics.spent);
        if (p.quantity.sign() && !owned) {
            // A forward split can make an old sub-lot tradable again.
            p.reentry_capped = false;
            ++open_positions; ++venue_open_positions[s.venue_index];
            mark_selection_position(p, true);
            p.entry_ms = now;
            if (addition_age_ms) addition_deadlines.insert(addition_deadline(p));
        }
        if (before.sign() && (portfolio_phases || balance_daily || trade_trace)) {
            auto entry = u.log.back();
            entry["kind"] = "token_units_v1"; entry["config_id"] = id; entry["source_id"] = s.id;
            entry["old_units"] = event.old_units; entry["new_units"] = event.new_units;
            pending_series.push_back(std::move(entry));
        }
        p.anchor = p.anchor * Rational(event.old_units) / Rational(event.new_units);
        p.floor = p.anchor * floor_factor;
        p.balance_order_dirty = true;
        if (!p.position() && (!u.restore_grid || p.reseed)) {
            u.reopen = false;
            u.restore_grid = false;
        }
    }
}

// The first new-unit mark is observed BEFORE any replacement. It must never
// fill an old-unit order or a LIMIT that it just caused to be submitted.
bool unit_quote(Pair& p, const Source& source, std::uint32_t bits,
                const Integer& mark, std::int64_t timestamp) {
    auto& u = *p.units;
    if (!u.paused && !u.reopen && !u.stranded) return false;
    const auto v = source.venue_index;
    const auto difference = p.marked(mark) - p.metrics.value;
    p.metrics.value += difference;
    p.last_bits = bits; p.last_ms = timestamp;
    p.metrics.observe(timestamp);
    source.add_mark_change(difference, total.value, venues[v].value);
    if (p.detached_global_sell || (independent_minute_cycles && p.pending_global_sell))
        global_cycle.detached_value += difference * source.to_total;
    if (p.detached_global_sell || (independent_minute_cycles && (p.pending_global_sell || p.pending_venue_sell)))
        venue_cycles[v].detached_value += difference * source.to_venue;
    if (balance_enabled) balance_set_free(p, source, p.metrics.value);
    if (u.paused) return true;
    u.reopen = false;
    const bool restore_grid = u.restore_grid;
    u.restore_grid = false;
    if (!p.quantity.sign()) {
        if (restore_grid && !p.residue() && p.level && !pair_exit_blocks_buy(p, v)) {
            --p.level;
            next_buy(p, source, p.anchor);
            if (strict_grid) request_grid(p, source, timestamp, bits);
        }
        return true;
    }
    if (pair_exit_blocks_buy(p, v)) {
        p.awaiting_exit_quote = false;
        place_scope_sell(p, source, mark, timestamp, false);
    } else if (delisting_order(p)) {
        offer_delisting(p, source, timestamp);
    } else {
        p.sell = basket_tp_price(p, source, holding_tp_ms && timestamp - p.entry_ms >= holding_tp_ms);
        if (position_tp != PositionTp::Ordinary && lower_position_tp(p, timestamp)) cap_position_sell(p, source);
        if (p.rank_target == RankTarget::Active) p.sell = rank_sell_price(p, source, p.sell);
        p.sell_bits = sell_cutoff(p.sell);
        accept_individual_sell(p, source, mark, timestamp);
        if (restore_grid && p.level && !p.additions_expired) {
            --p.level;
            next_buy(p, source, p.anchor);
            if (strict_grid) post_grid(p, source, timestamp, bits);
        }
    }
    return true;
}
J unit_report() const {
    J report = J::object();
    for (const auto& p : pairs) if (p.units && !p.units->log.empty()) {
        const auto& u = *p.units;
        report[p.source->id] = {{"adjustments", u.log},
            {"residue", number(u.remainder * p.source->rules.amount_tick)},
            {"residue_spent", p.source->money_scale.render(u.basis)}};
    }
    return report;
}
