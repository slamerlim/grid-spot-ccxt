// A symbol change has no cash flow, commission or fill. Persist both edges
// so replay and audit can reconcile two per-market histories without counting
// a synthetic SELL/BUY or resetting the holding clock.
J rename_log = J::array();

void note_rename(const Pair& p, const char* action, std::int64_t at) {
    if (!p.position() && !p.residue()) return;
    const auto& s = *p.source;
    const auto amount = p.exact_quantity() + p.units->remainder * s.rules.amount_tick;
    rename_log.push_back({{"kind", "rename_v1"}, {"config_id", id}, {"source_id", s.id},
        {"target_id", s.rename_to}, {"timestamp_ms", at}, {"action", action},
        {"quantity", number(amount)}, {"spent", s.money_scale.render(p.metrics.spent)}, {"entry_ms", p.entry_ms}});
    if (portfolio_phases || balance_daily || trade_trace) pending_series.push_back(rename_log.back());
}

void transfer_rename(std::size_t index, std::int64_t at) {
    auto& dest = pairs[index];
    const auto& target = *dest.source;
    const auto from = *target.rename_from;
    auto& old = pairs[from];
    if (!old.position() && !old.residue()) return;
    const auto& original = *old.source;
    require(old.stopped() && old.last_ms < original.rename_at && !old.posted_bits &&
            !old.accepted_sell_lots.sign() && !old.detached_global_sell && original.rename_to == target.id &&
            !dest.position() && !dest.residue() && !dest.posted_bits && !dest.last_bits &&
            !dest.metrics.buys && !dest.metrics.sells && target.venue_index == original.venue_index,
            "unsafe rename transfer");
    old.units->check(original, old.quantity, old.metrics.spent);
    note_rename(old, "transfer", at);
    const bool open = old.position();
    const bool deadline = addition_age_ms && open && !old.additions_expired;
    if (deadline) addition_deadlines.erase(addition_deadline(old));
    if (!wallets.empty()) {
        wallets[target.venue_index].waiting.erase(from);
        wallets[target.venue_index].waiting.erase(index);
    }
    if (auto owner = exit_owners.extract(from); !owner.empty()) {
        owner.key() = index;
        require(exit_owners.insert(std::move(owner)).inserted, "rename TP ownership conflict");
    }
    // Preserve the original venue's history on its old symbol. Only the
    // inventory and the already committed exit move to the new market.
    std::swap(old.metrics.spent, dest.metrics.spent);
    std::swap(old.metrics.value, dest.metrics.value);
    std::swap(old.quantity, dest.quantity);
    std::swap(old.units, dest.units);
    std::swap(old.pending_global_sell, dest.pending_global_sell);
    std::swap(old.pending_venue_sell, dest.pending_venue_sell);
    std::swap(old.awaiting_exit_quote, dest.awaiting_exit_quote);
    std::swap(old.first_exit_signal_ms, dest.first_exit_signal_ms);
    std::swap(old.additions_expired, dest.additions_expired);
    std::swap(old.capped_position_buys, dest.capped_position_buys);
    std::swap(old.tp_has_addition, dest.tp_has_addition);
    std::swap(old.profile_buys, dest.profile_buys);
    std::swap(old.third_buy_ms, dest.third_buy_ms);
    std::swap(old.initial_tp, dest.initial_tp);
    std::swap(old.coin_tp, dest.coin_tp);
    std::swap(old.rank_observed, dest.rank_observed);
    dest.anchor = old.anchor; dest.anchor_ms = old.anchor_ms;
    dest.level = old.level; dest.floor = old.floor;
    dest.entry_ms = old.entry_ms; dest.last_bits = old.last_bits; dest.last_ms = old.last_ms;
    dest.started = true; dest.reseed = !open;
    old.reentry_capped = false;
    old.lift_budget.reset();
    if (deadline) addition_deadlines.insert(addition_deadline(dest));
    // unit_quote consumes the first real mark before accepting any new
    // LIMIT. An old grid is never submitted at a new venue tick or lot size.
    dest.units->reopen = true;
    dest.units->check(target, dest.quantity, dest.metrics.spent);
    for (auto* p : {&old, &dest}) {
        p->metrics.update_cash_basis();
        p->metrics.observe(at);
        p->balance_order_dirty = true;
    }
    if (selection_k && open) {
        restore_listing_asset(index, at);
        const auto& prior = allocation(old);
        auto& next = allocation(dest);
        next.planned = prior.planned; next.counted = prior.counted;
        next.frozen_listing = prior.frozen_listing;
        next.frozen_top = prior.frozen_top;
        next.frozen_sell_pct = prior.frozen_sell_pct;
        next.step = prior.step; next.cycle_P = prior.cycle_P;
        next.cycle_rank = prior.cycle_rank; next.cycle_count = prior.cycle_count;
        next.cycle_wick = prior.cycle_wick; next.cycle_limit = prior.cycle_limit;
        mark_selection_position(old, false);
        mark_selection_position(dest, true);
        observe_selection(at, true);
    }
    if (pair_monthly_enabled) {
        change_exposure(old, -dest.metrics.spent);
        change_exposure(dest, dest.metrics.spent);
        auto& peak = pair_months[index].spent_peak;
        peak = std::max(peak, dest.metrics.spent);
    }
    if (balance_series) {
        const auto it = std::lower_bound(balance_open.begin(), balance_open.end(), from);
        require(it != balance_open.end() && *it == from, "missing balance at rename");
        balance_open.erase(it);
        balance_open.insert(std::lower_bound(balance_open.begin(), balance_open.end(), index), index);
    }
    if (balance_enabled) {
        // Move both free balances before sampling. The venue and portfolio
        // must never see a transient zero or a double credit.
        balance_set_free(old, original, Integer());
        balance_set_free(dest, target, dest.metrics.value);
        balance_order_event(old, original, (*original.price_coefficient)(old.last_bits), at, false);
        balance_order_event(dest, target, (*target.price_coefficient)(dest.last_bits), at, false);
    }
}

void release_rename_slot(Pair& p, std::int64_t at) {
    if (!selection_k || p.entry_ms >= p.source->rename_at) return;
    const auto held = allocation(p).asset;
    const bool remainder = pair_monthly_enabled && p.metrics.spent.sign();
    if (remainder) change_exposure(p, -p.metrics.spent);
    restore_listing_asset(static_cast<std::size_t>(&p - pairs.data()), at);
    if (remainder) change_exposure(p, p.metrics.spent);
    // A different identity has not won the old position's funding slot.
    if (held != allocation(p).asset) revoke_listing_slot(p, at);
}
