struct RuleStep { std::int64_t at; std::size_t index; const Source::Change* change; };
std::vector<RuleStep> rule_steps;

void schedule_rules(std::int64_t through) {
    rule_steps.clear();
    for (std::size_t i = 0; i < pairs.size(); ++i) {
        auto& p = pairs[i];
        const auto& root = p.source->origin ? *p.source->origin : *p.source;
        if (root.changes.empty()) continue;
        p.source = &root.at_time(through);
        for (const auto& v : root.changes)
            if (v.at > through) rule_steps.push_back({v.at, i, &v});
    }
    std::sort(rule_steps.begin(), rule_steps.end(), [](const auto& a, const auto& b) {
        return std::tie(a.at, a.index) > std::tie(b.at, b.index);
    });
}

void apply_rules(std::int64_t through) {
    while (!rule_steps.empty() && rule_steps.back().at <= through) {
        const auto [at, index, change] = rule_steps.back();
        rule_steps.pop_back();
        advance_performance(at);
        auto& p = pairs[index];
        const auto& s = *change->view;
        p.source = &s;
        // The rule event, not the presence of a warm threshold cache, ends
        // the old confirmation interval. This also holds just after restore.
        if (mr.trail_minimum) {
            p.trail_since = -1; p.trail_low = 0; p.trail_terms = nullptr;
        }
        if (!wallets.empty()) wallets[s.venue_index].waiting.erase(index);
        if (p.stopped()) continue;
        const auto cancelled = [&](const Rational& price) {
            return change->cancel || (change->off_tick && price.sign() && s.rules.round(price) != price);
        };
        if (s.block_buy) {
            if (selection_k && allocation(p).allowed) {
                revoke_listing_slot(p, at);
                observe_selection(at, false);
            }
            end_rank_grace(p);
            clear_pending_addition(p);
            if (!p.position()) p.reseed = true;
        } else if (p.buy_bits) {
            // Keep accepted levels at their own terms unless the venue
            // explicitly cancelled them. Unposted prices have no such right.
            std::erase_if(p.lower, [&](const auto& b) { return cancelled(b.price); });
            if (p.posted_bits && cancelled(p.buy) && !p.lower.empty())
                next_buy(p, s, p.buy);
            else if (!p.posted_bits || cancelled(p.buy)) {
                clear_pending_addition(p);
                if (p.level) {
                    --p.level;
                    next_buy(p, s, p.anchor);
                }
            }
            p.balance_order_dirty = true;
        }
        if (p.position() && p.last_bits && !(p.units && (p.units->paused || p.units->stranded || p.units->reopen)) &&
            (!p.accepted_sell_lots.sign() || cancelled(p.sell) ||
             std::any_of(p.sell_grid.begin(), p.sell_grid.end(), [&](const auto& o) { return cancelled(o.price); }))) {
            if (pair_exit_blocks_buy(p, s.venue_index)) {
                p.accepted_sell_lots = Integer();
                p.awaiting_exit_quote = true;
                p.next_exit_review_ms = 0;
                p.sell = Rational(); p.sell_bits = last_float + 1;
            } else if (delisting_order(p)) {
                p.accepted_sell_lots = Integer();
                p.sell = Rational(); p.sell_bits = last_float + 1;
                offer_delisting(p, s, at);
            } else {
                p.sell = basket_tp_price(p, s, holding_tp_ms && at - p.entry_ms >= holding_tp_ms);
                if (p.sell_per_anchor.sign()) {
                    p.sell = max(p.sell, s.rules.round(p.sell_per_anchor * p.anchor, true));
                    p.sell_per_anchor = Rational();
                }
                if (position_tp != PositionTp::Ordinary && lower_position_tp(p, at)) cap_position_sell(p, s);
                if (p.rank_target == RankTarget::Active) p.sell = rank_sell_price(p, s, p.sell);
                p.sell_bits = sell_cutoff(p.sell);
                accept_individual_sell(p, s, (*s.price_coefficient)(p.last_bits), at);
            }
        }
        if (balance_enabled && p.last_bits && (p.position() || p.balance_order_dirty)) {
            balance_order_event(p, s, (*s.price_coefficient)(p.last_bits), at, purchase_permitted(p, at));
            observe_balance(0, total, at, total.pnl());
            observe_balance(s.venue_index + 1, venues[s.venue_index], at, venues[s.venue_index].pnl());
        }
    }
}
