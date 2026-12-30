// Versioned, read-only terms. The order book and its reservations use the
// placement version. Only the strategy-local Pair cursor changes during replay.
void bind_market_rules(const J& calendar, std::vector<Source>& sources, std::int64_t start) {
    const auto policy = calendar.at("policy").get<std::string>();
    require(policy == "B1" || policy == "B2", "unsupported market rules policy");
    (void)parse_digest(calendar.at("sha256").get<std::string>());
    const auto& events = calendar.at("events");
    require(events.is_array() && events.size() <= 500000, "invalid market rules calendar");
    std::map<std::string, std::vector<const J*>> grouped;
    for (const auto& e : events) grouped[e.at("id").get<std::string>()].push_back(&e);
    require(grouped.size() == sources.size(), "market rules roster mismatch");
    for (auto& s : sources) {
        const auto& list = grouped.at(s.id);
        std::int64_t last = 0;
        Scale quantity_precision;
        const J* previous = nullptr;
        for (const auto* item : list) {
            const auto& e = *item;
            const auto at = e.at("at_ms").get<std::int64_t>();
            require(e.at("sha256") == s.sha256 && e.at("at_ms").is_number_integer() &&
                at > last && at <= max_timestamp_ms && at % minute_ms == 0 &&
                e.at("cancel").is_boolean() && e.at("block_buy").is_boolean(),
                "invalid or unbound market rule epoch");
            last = at;
            const bool block = policy == "B2" && e.at("block_buy").get<bool>();
            const bool cancel = e.at("cancel").get<bool>(), off = e.value("cancel_off_tick", false);
            if (previous && !cancel && !off && previous->at("rules") == e.at("rules") &&
                s.changes.back().block == block) continue;
            previous = item;
            auto& v = s.changes.emplace_back(at, Rules(e.at("rules")), block, cancel, off);
            quantity_precision = units::common_scale(quantity_precision, Scale::for_value(v.terms.amount_tick));
            s.rule_price_scale = units::common_scale(s.rule_price_scale, Scale::for_value(v.terms.price_tick));
        }
        require(!s.changes.empty() && s.changes.front().at <= start, "missing initial market rules");
        // Integer balances use a constant quantum even across amount-step changes.
        // Each placement still has to be an integral multiple of the active step.
        const auto quantum = quantity_precision.decode(Integer(1));
        for (auto& v : s.changes) {
            auto& r = v.terms;
            r.stride = Integer::from_rational_integer(r.amount_tick / quantum);
            r.minimum_lots = r.minimum_lots * r.stride;
            r.amount_tick = quantum;
            (void)r.amount_tick.ratio();
        }
        s.rules = s.changes.front().terms;
    }
}
void prepare_market_rules(Source& s) {
    if (s.changes.empty()) return;
    auto changes = std::move(s.changes);
    s.changes.clear();
    for (auto& v : changes) {
        auto& view = *(v.view = std::make_shared<Source>(s));
        view.origin = &s;
        view.rules = v.terms;
        view.rules.prepare_shared();
        view.block_buy = v.block;
        view.minimum_cost_units = Integer::from_rational_integer(
            (view.rules.min_cost * Scale().decode(s.money_scale.denominator())).rounded(Rational(1), true));
        view.maximum_cost_units.reset();
        if (view.rules.max_cost.sign())
            view.maximum_cost_units = Integer::from_rational_integer(
                (view.rules.max_cost * Scale().decode(s.money_scale.denominator())).rounded(Rational(1), false));
        if (view.rules.max_amount.sign())
            view.maximum_lots = Integer::from_rational_integer(
                (view.rules.max_amount / view.rules.amount_tick).rounded(Rational(1), false));
    }
    s.changes = std::move(changes);
}
