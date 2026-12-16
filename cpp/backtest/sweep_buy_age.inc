// Research-only BUY expiry. Deadlines belong to filled positions, not market quotes.
std::int64_t addition_age_ms = 0;
unsigned max_additions = 0;
bool young_five_buys = false;
bool keep_resting_addition = false;
std::set<std::pair<std::int64_t, std::size_t>> addition_deadlines;

void configure_additions(const J& row, bool study) {
    if (row.contains("max_additions_v1")) {
        const auto& cap = row.at("max_additions_v1");
        require(study && cap.is_number_unsigned() && (cap == 2 || cap == 3),
                "invalid maximum number of filled additions");
        max_additions = cap.get<unsigned>();
    }
    if (row.contains("young_five_buys_v1")) {
        require(study && row.at("young_five_buys_v1") == true && !max_additions,
                "invalid young position BUY cap");
        young_five_buys = true;
    }
    if (!row.contains("addition_age_v1")) return;
    const auto& rule = row.at("addition_age_v1");
    require(study && rule.is_object() && rule.size() == 2 && rule.contains("days") &&
        rule.contains("resting_buy") && rule.at("days").is_number_unsigned() &&
        ((rule.at("days") == 1 && rule.at("resting_buy") == "cancel") ||
         rule.at("days") == 14 || rule.at("days") == 21 || rule.at("days") == 30 ||
         rule.at("days") == 45 || rule.at("days") == 60) &&
        (rule.at("resting_buy") == "cancel" || rule.at("resting_buy") == "keep"),
        "invalid BUY age study policy");
    addition_age_ms = rule.at("days").get<std::int64_t>() * 1440 * minute_ms;
    keep_resting_addition = rule.at("resting_buy") == "keep";
}
unsigned addition_limit(const Pair& p) const {
    // Use age at the first fill of this position. Turning 30 days old while
    // holding it must not unlock further buys. The initial BUY is separate.
    if (young_five_buys && p.entry_ms > 0 &&
        p.entry_ms - p.source->first_ms < 30 * 1440 * minute_ms) return 4;
    return max_additions;
}
auto addition_deadline(const Pair& p) const {
    require(p.entry_ms <= std::numeric_limits<std::int64_t>::max() - addition_age_ms,
        "BUY age deadline overflow");
    return std::make_pair(p.entry_ms + addition_age_ms, static_cast<std::size_t>(&p - pairs.data()));
}
void clear_pending_addition(Pair& p) {
    if (strict_grid) p.withdraw_buy();
    p.deferred_buy_ms = 0;
    p.buy = Rational(); p.buy_bits = 0; p.balance_order_dirty = true;
}
void expire_additions(std::int64_t timestamp) {
    while (!addition_deadlines.empty() || !rank_deadlines.empty()) {
        if (!rank_deadlines.empty() && (addition_deadlines.empty() ||
            rank_deadlines.begin()->first < addition_deadlines.begin()->first)) {
            const auto [due, index] = *rank_deadlines.begin();
            if (due > timestamp) break;
            advance_performance(due);
            auto& p = pairs[index];
            end_rank_grace(p);
            if (balance_enabled)
                balance_order_event(p, *p.source, (*p.source->price_coefficient)(p.last_bits), due, false);
            continue;
        }
        if (addition_deadlines.begin()->first > timestamp) break;
        const auto [deadline, index] = *addition_deadlines.begin();
        addition_deadlines.erase(addition_deadlines.begin());
        auto& p = pairs[index];
        const auto& source = *p.source;
        require(p.quantity.sign() > 0 && !p.additions_expired, "stale BUY age deadline");
        advance_performance(deadline);
        end_rank_grace(p);
        p.additions_expired = true;
        if (keep_resting_addition && purchase_permitted(p, deadline) &&
            !pair_exit_blocks_buy(p, source.venue_index)) continue;
        clear_pending_addition(p);
        if (balance_enabled)
            balance_order_event(p, source, (*source.price_coefficient)(p.last_bits), deadline, false);
    }
}
