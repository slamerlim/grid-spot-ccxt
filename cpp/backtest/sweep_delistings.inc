// Calendar transitions run on portfolio time, even when the affected pair
// has no more observations. The immutable plan and checkpoint watermark are
// sufficient to rebuild this queue, so no second mutable cursor is persisted.
struct ListingStep {
    std::int64_t at;
    std::size_t index;
    Listing next;
};
std::vector<ListingStep> listing_steps;
bool has_stops = false;
bool exit_on_delisting = false;
// Calendar ownership is derived on replay and restore. An older TP already
// manages the same position at the minute LIMIT, so it keeps its own fills.
bool delisting_order(const Pair& p) const {
    return exit_on_delisting && p.listing == Listing::SellOnly &&
        !p.pending_venue_sell && !p.pending_global_sell && !p.detached_global_sell;
}
void offer_delisting(Pair& p, const Source& s, std::int64_t at) {
    if (!p.quantity.sign() || !has_exit_mark(p, at)) return;
    p.sell_per_anchor = Rational();
    p.awaiting_exit_quote = false;
    place_scope_sell(p, s, (*s.price_coefficient)(p.last_bits), at, true);
}

void restore_listing_asset(std::size_t index, std::int64_t at) {
    const auto& p = pairs[index];
    if (!selection_k || (!p.source->rename_from && !selection_features->metadata().contains("asset_identity_v1"))) return;
    auto& state = allocations[index];
    // A transferred holding still owns its original risk slot, even if an
    // unrelated asset uses the destination ticker elsewhere. Recover the
    // slot from the original entry, never from a later reuse of its ticker.
    const bool inherited = p.source->rename_from && p.position() && p.entry_ms < p.source->rename_at;
    const auto feature = inherited ? allocations[*p.source->rename_from].feature : state.feature;
    const auto& asset_key = selection_features->asset_id(feature, inherited ? p.entry_ms : at);
    const auto it = std::find(selection_assets.begin(), selection_assets.end(), asset_key);
    require(it != selection_assets.end(), "unbound relisted asset");
    state.asset = static_cast<std::size_t>(it - selection_assets.begin());
    if (!exposure_asset.empty()) exposure_asset[index] = state.asset;
}
void change_listing(Pair& p, const ListingStep& notice) {
    if (p.stopped()) {
        // A relisted symbol may represent a different token. Never expose
        // old inventory to its new prices. A later last_ms during recovery
        // denotes inventory entered in a subsequent listing.
        if ((p.position() || p.residue()) && p.last_ms < notice.at) return;
        if (notice.next == Listing::Trading) {
            p.relisted_ms = notice.at;
            restore_listing_asset(notice.index, notice.at);
        }
    }
    p.listing = notice.next;
    if (p.stopped() && p.position()) has_stops = true;
}
void schedule_listings(std::int64_t checkpoint_ms) {
    listing_steps.clear();
    has_stops = false;
    for (std::size_t i = 0; i < pairs.size(); ++i) {
        auto& p = pairs[i];
        p.listing = Listing::Trading;
        // A failed newer checkpoint may have crossed a ticker reuse. Rewind
        // its identity before applying the older checkpoint's calendar.
        if (p.relisted_ms) restore_listing_asset(i, p.source->first_ms);
        p.relisted_ms = 0;
        for (const auto& [at, next] : p.source->listing_changes) {
            if (at <= checkpoint_ms) change_listing(p, {at, i, next});
            else listing_steps.push_back({at, i, next});
        }
        require(p.buy_listed() || (!p.buy_bits && !p.posted_bits && !p.rank_grace_until),
                "BUY after delisting restriction in checkpoint");
        require(!p.stopped() || (!p.accepted_sell_lots.sign() && !p.sell.sign()),
                "SELL after delisting in checkpoint");
    }
    std::stable_sort(listing_steps.begin(), listing_steps.end(),
        [](const auto& a, const auto& b) { return a.at < b.at; });
    std::reverse(listing_steps.begin(), listing_steps.end());
}
void revoke_listing_slot(Pair& p, std::int64_t at) {
    if (!selection_k || !allocation(p).allowed) return;
    const auto index = static_cast<std::size_t>(&p - pairs.data());
    pair_selection_change(index, at, false);
    auto& state = allocations[index];
    state.allowed = state.first_buy_confirmed = state.peer_fallback = false;
    // A checkpoint may precede the next review. Leave other ranks unchanged.
    state.funding_rank = 0;
    state.enabled_ms = at;
    ++selection_rotations;
}
void apply_listings(std::int64_t through) {
    while (!listing_steps.empty() && listing_steps.back().at <= through) {
        const auto notice = listing_steps.back();
        listing_steps.pop_back();
        const auto at = std::max(notice.at, chart_origin);
        if (addition_age_ms || !rank_deadlines.empty()) expire_additions(at);
        advance_performance(at);
        if (pair_monthly_enabled && at >= next_pair_month) advance_pair_months(at);
        auto& p = pairs[notice.index];
        const auto& source = *p.source;
        const bool withdrawn = delisting_order(p) && notice.next == Listing::Trading;
        change_listing(p, notice);
        if (p.listing == Listing::Trading) {
            if (withdrawn && p.quantity.sign() && has_exit_mark(p, at)) {
                // The withdrawal itself is the first information allowing a return to local TP.
                p.sell = basket_tp_price(p, source, false);
                p.sell_bits = sell_cutoff(p.sell);
                accept_individual_sell(p, source, (*source.price_coefficient)(p.last_bits), at);
                balance_order_event(p, source, (*source.price_coefficient)(p.last_bits), at, false);
            }
            if (!p.position()) p.reseed = true;
            if (notice.at == p.relisted_ms) {
                p.reentry_capped = false;
                p.last_bits = 0; p.last_ms = 0; p.started = false;
            }
            if (source.rename_from && source.rename_at == notice.at)
                transfer_rename(notice.index, at);
            continue;
        }
        if (p.buy_listed()) continue; // held grid in the entry-only variant
        if (selection_k && allocation(p).allowed) {
            revoke_listing_slot(p, at);
            observe_selection(at, false);
        }
        end_rank_grace(p);
        clear_pending_addition(p);
        if (exit_on_delisting && p.listing == Listing::SellOnly) offer_delisting(p, source, at);
        if (p.stopped()) {
            if (!source.rename_to.empty() && source.rename_at == notice.at)
                note_rename(p, "halt", at);
            p.rank_target = RankTarget::Ordinary; p.rank_reduced_sell = false;
            p.sell_per_anchor = Rational();
            p.accepted_sell_lots = Integer();
            p.sell_grid.clear();
            p.sell = Rational(); p.sell_bits = last_float + 1;
            p.next_exit_review_ms = 0;
            p.awaiting_exit_quote = p.position() && pair_exit_blocks_buy(p, source.venue_index);
        }
        if (balance_enabled && p.last_bits) {
            balance_order_event(p, source, (*source.price_coefficient)(p.last_bits), at, false);
            // There may be no subsequent price to commit this last order change.
            observe_balance(0, total, at, total.pnl());
            const auto v = source.venue_index;
            observe_balance(v + 1, venues[v], at, venues[v].pnl());
        }
    }
}
