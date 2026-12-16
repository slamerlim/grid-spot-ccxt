// Order eligibility shared by the ten frozen profiles. These profiles cap
// additions until the first coin TP and, optionally, after a late third BUY.
bool profile_buy_permitted(const Pair& p, const Source& source) const {
    const bool first_cap = first_coin_tp_unlock && !p.coin_tp_observed && p.quantity.sign() != 0 &&
        (first_coin_tp_unlock_age_days == 0 ||
         p.entry_ms / minute_ms - source.first_ms / minute_ms < first_coin_tp_unlock_age_days * 1440);
    return !p.additions_locked && !first_cap && (!limit_orders || !pair_exit_blocks_buy(p, source.venue_index));
}
void sync_profile_order(Pair& p, const Source& source) {
    balance_sync_order(p, source, profile_buy_permitted(p, source), !p.sell_deferred);
}
void observe_profile_buy_order(Pair& p, const Source& source, const Integer& mark, std::int64_t timestamp) {
    if (limit_orders && balance_enabled)
        balance_order_event(p, source, mark, timestamp, profile_buy_permitted(p, source));
}
void prepare_limit_reentry(Pair& p, const Source& source, const Rational* sale_price, std::int64_t timestamp) {
    const bool entry_window = entry_rules.active(timestamp);
    const bool delay_reentry = entry_window && entry_rules.after_aggregate;
    if (sale_price) {
        p.pending_aggregate_reentry = entry_rules.enabled();
        if (delay_reentry) {
            p.reseed = false;
            place_buy_grid(p, source, *sale_price, timestamp);
            return;
        }
    } else if (delay_reentry || (entry_window && entry_rules.first_entry && p.entry_ms == 0)) {
        return; // Preserve an unfilled, delayed-entry grid through a scope exit.
    }
    p.reseed = true; p.buy = Rational(); p.sell = Rational();
    p.buy_bits = 0; p.sell_bits = last_float + 1; p.balance_order_dirty = true;
}
void sync_limit_reentry(Pair& p, const Source& source, std::int64_t timestamp) {
    p.balance_order_dirty = true;
    if (p.last_bits != 0)
        observe_profile_buy_order(p, source, (*source.price_coefficient)(p.last_bits), timestamp);
}
