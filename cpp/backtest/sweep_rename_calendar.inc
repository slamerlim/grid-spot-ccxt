// A new symbol is not evidence of a conversion. Only a signed-off 1:1
// calendar row may connect two input files. Unit conversions use a separate
// calendar. Do not infer a stop from the old file's last price.
void bind_renames(const J& plan, std::vector<Source>& sources, bool limits) {
    if (!plan.contains("renames_v1")) return;
    const auto& calendar = plan.at("renames_v1");
    const auto& events = calendar.at("events");
    require(limits && calendar.is_object() && calendar.size() == 2 && events.is_array() &&
            events.size() <= sources.size(), "invalid LIMIT rename calendar");
    (void)parse_digest(calendar.at("calendar_sha256").get<std::string>());
    std::map<std::pair<std::string, std::int64_t>, std::string> stops;
    for (const auto& e : plan.at("delistings_v1").at("events"))
        if (e.at("stop_ms") == e.at("block_ms"))
            stops.emplace(std::pair{e.at("id").get<std::string>(), e.at("stop_ms").get<std::int64_t>()},
                          e.at("evidence_sha256").get<std::string>());
    for (const auto& c : plan.at("configurations"))
        require(!c.value("first_buy_only_v1", false) && !c.value("global_minimum_restart_v1", false),
                "unsupported rename strategy");
    std::map<std::string, std::size_t> roster;
    for (std::size_t i = 0; i < sources.size(); ++i) roster.emplace(sources[i].id, i);
    std::set<std::string> bound;
    for (const auto& row : events) {
        const auto id = row.at("id").get<std::string>();
        const auto to = row.at("to").get<std::string>();
        require(row.is_object() && row.size() == 8 && roster.contains(id) &&
                bound.insert(id).second && bound.insert(to).second, "ambiguous rename source or target");
        const auto from = roster.at(id);
        auto& s = sources[from];
        require(id == s.venue + ":" + s.symbol && id.ends_with("/USDT") &&
                s.exclusion_reason.empty() && s.actions.empty() && row.at("sha256") == s.sha256 &&
                to.starts_with(s.venue + ":") && to.ends_with("/USDT") &&
                to.find_first_of(":/", s.venue.size() + 1) == to.size() - 5 &&
                to.size() > s.venue.size() + 6, "invalid or unbound spot rename");
        (void)parse_digest(row.at("evidence_sha256").get<std::string>());
        const auto time = [&](const char* key) {
            const auto& field = row.at(key);
            require(field.is_number_integer(), "invalid rename time");
            const auto t = field.get<std::int64_t>();
            require(t >= 0 && t <= max_timestamp_ms && t % minute_ms == 0, "invalid rename minute");
            return t;
        };
        const auto published = time("published_ms"), stop = time("stop_ms"), resume = time("resume_ms");
        require(published > 0 && published < stop && (!resume || resume > stop),
                "unannounced or inconsistent rename");
        s.rename_at = stop;
        s.rename_to = to;
        // A real ticker reuse can follow this stop. Keep the later identity
        // boundary, but a 1:1 change must not also initiate a delisting SELL.
        const auto notice = stops.find({id, stop});
        require(notice != stops.end() && notice->second == row.at("evidence_sha256") &&
                !s.listing_changes.empty() && s.listing_changes.front() == std::pair{stop, Listing::Stopped},
                "rename conflicts with prior listing restriction");
        if (!roster.contains(to)) {
            require(row.at("to_sha256") == "", "unbound rename target");
            continue; // no market: keep marked inventory, no fabricated exit
        }
        auto& dest = sources[roster.at(to)];
        require(dest.venue == s.venue && dest.id == dest.venue + ":" + dest.symbol &&
                dest.exclusion_reason.empty() && dest.actions.empty() && row.at("to_sha256") == dest.sha256 &&
                dest.first_ms > stop && (!resume || dest.first_ms >= resume) &&
                (dest.listing_changes.empty() || dest.listing_changes.front().first > dest.first_ms),
                "ineligible or already trading rename target");
        dest.listing_changes.insert(dest.listing_changes.begin(), {stop, Listing::Stopped});
        if (!resume) {
            require(dest.listing_changes.size() == 1, "unconfirmed rename target relisting");
            continue;
        }
        // Schedule at the first observable eligible quote, never at a prior
        // announcement or an inferred price from a later minute.
        dest.rename_from = from;
        dest.rename_at = dest.first_ms;
        dest.listing_changes.insert(dest.listing_changes.begin() + 1, {dest.rename_at, Listing::Trading});
        // Use a shared integer quantum without changing either venue lot rule.
        // This also keeps every old FIFO layer exact on the new market.
        const auto quantum = units::common_scale(Scale::for_value(s.rules.amount_tick),
            Scale::for_value(dest.rules.amount_tick)).decode(Integer(1));
        const auto normalize = [&](Rules& r) {
            const auto multiple = Integer::from_rational_integer(r.amount_tick / quantum);
            r.stride = r.stride * multiple;
            r.minimum_lots = r.minimum_lots * multiple;
            r.amount_tick = quantum;
        };
        for (auto* market : {&s, &dest}) {
            normalize(market->rules);
            for (auto& change : market->changes) normalize(change.terms);
            if (market->changes.empty() && market->rules.max_amount.sign())
                market->maximum_lots = Integer::from_rational_integer(
                    (market->rules.max_amount / quantum).rounded(Rational(1), false));
        }
        dest.prior_lot_stride = s.rules.stride;
        for (const auto& change : s.changes)
            dest.prior_lot_stride = std::max(dest.prior_lot_stride, change.terms.stride);
    }
}
