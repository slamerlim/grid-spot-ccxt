// Research observer. An original position may belong to a venue signal and
// later to a global signal. A reopened position belongs to neither old signal.
bool record_exit_episodes = false;
struct ExitEpisode {
    std::size_t scope = 0, original = 0, remaining = 0;
    std::int64_t start = 0, last_sale = -1;
};
std::vector<ExitEpisode> exit_episodes;
using DetachedOrder = std::tuple<std::size_t, std::size_t, std::int64_t>;
std::vector<DetachedOrder> detached_orders;  // one-based episode, source, review time
// Sparse ownership of still-open original positions, one-based episode indices.
std::map<std::size_t, std::array<std::size_t, 2>> exit_owners;
void observe_exit_member(std::size_t index, bool global) {
    auto& e = exit_episodes.back();
    auto& tag = exit_owners[index][global ? 1U : 0U];
    require(tag == 0, "overlapping TP exits in the same scope");
    tag = exit_episodes.size(); ++e.original; ++e.remaining;
}
void observe_exit_fill(std::size_t index, std::int64_t now) {
    const auto it = exit_owners.find(index);
    require(it != exit_owners.end(), "scope SELL has no original TP signal");
    for (const auto tag : it->second) if (tag) {
        auto& e = exit_episodes.at(tag - 1);
        require(e.remaining && now > e.start, "invalid TP episode fill");
        --e.remaining; e.last_sale = now;
        // R12 resets targets immediately. Only an actual final fill completes
        // an exit, and a global takeover must not complete two scopes.
        if (independent_minute_cycles && !e.remaining && (!e.scope || !it->second[1]))
            ++(e.scope ? venue_cycles[e.scope - 1] : global_cycle).completed;
    }
    exit_owners.erase(it);
}
J exit_episode_state() const {
    J rows = J::array(), owners = J::array();
    for (const auto& e : exit_episodes)
        rows.push_back({e.scope, e.start, e.original, e.remaining, e.last_sale});
    for (const auto& [i, tags] : exit_owners) owners.push_back({i, tags[0], tags[1]});
    J state = {{"signals", std::move(rows)}, {"owners", std::move(owners)}};
    if (restart_global_minimum) state["detached"] = detached_orders;
    return state;
}
void restore_exit_episodes(const J& cycles) {
    require(cycles.contains("exit_episode_state_v1") == record_exit_episodes, "TP episode policy mismatch");
    if (!record_exit_episodes) return;
    const auto& state = cycles.at("exit_episode_state_v1");
    exit_episodes.clear(); exit_owners.clear();
    for (const auto& row : state.at("signals")) {
        require(row.size() == 5, "invalid TP episode");
        ExitEpisode e;
        e.scope = row[0]; e.start = row[1]; e.original = row[2]; e.remaining = row[3]; e.last_sale = row[4];
        require(e.scope <= venues.size() && e.original <= pairs.size() && e.remaining <= e.original &&
                (exit_episodes.empty() || e.start >= exit_episodes.back().start) &&
                (e.remaining == e.original ? e.last_sale == -1 : e.last_sale > e.start), "invalid TP episode state");
        exit_episodes.push_back(e);
    }
    std::vector<std::size_t> remaining(exit_episodes.size());
    for (const auto& row : state.at("owners")) {
        require(row.size() == 3, "invalid TP owner");
        const auto i = row[0].get<std::size_t>();
        require(i < pairs.size() && pairs[i].quantity.sign() > 0, "TP owner lacks inventory");
        const std::array<std::size_t,2> tags {row[1].get<std::size_t>(), row[2].get<std::size_t>()};
        require((tags[0] || tags[1]) && exit_owners.emplace(i, tags).second, "duplicate or empty TP owner");
        for (std::size_t k = 0; k < tags.size(); ++k) if (tags[k]) {
            const auto j = tags[k] - 1;
            require(j < remaining.size() && exit_episodes[j].scope == (k ? 0U : pairs[i].source->venue_index + 1),
                    "invalid original TP owner scope");
            ++remaining[j];
        }
        if (independent_minute_cycles) {
            const auto& p = pairs[i];
            require(p.pending_global_sell == (tags[1] != 0) &&
                    p.pending_venue_sell == (tags[1] == 0) &&
                    (!tags[0] || !tags[1] || tags[0] < tags[1]) &&
                    p.first_exit_signal_ms == exit_episodes[(tags[0] ? tags[0] : tags[1]) - 1].start,
                    "invalid independent TP ownership");
        }
    }
    for (std::size_t j = 0; j < remaining.size(); ++j)
        require(remaining[j] == exit_episodes[j].remaining, "incomplete TP ownership");
    require(state.contains("detached") == restart_global_minimum, "wrong global restart policy");
    if (restart_global_minimum) {
        detached_orders = state.at("detached").get<std::vector<DetachedOrder>>();
        std::set<std::pair<std::size_t, std::size_t>> labels;
        for (auto [tag, i, at] : detached_orders) {
            require(tag && tag <= exit_episodes.size() && i < pairs.size() &&
                    labels.emplace(tag, i).second && !exit_episodes[tag - 1].scope &&
                    at >= exit_episodes[tag - 1].start + sell_review_interval_ms && at <= pairs[i].last_ms,
                    "invalid retained TP order");
        }
        for (const auto& [i, tags] : exit_owners)
            require(pairs[i].detached_global_sell == labels.contains({tags[1], i}),
                    "checkpoint retained order owner mismatch");
    }
    for (std::size_t i = 0; i < pairs.size(); ++i)
        require(exit_owners.contains(i) == (pairs[i].quantity.sign() > 0 &&
                pair_exit_blocks_buy(pairs[i], pairs[i].source->venue_index)), "missing original TP position");
}
J exit_episode_report(const std::vector<std::string>& names) const {
    std::vector<Integer> pending(exit_episodes.size());
    for (const auto& [i, tags] : exit_owners) {
        const auto cost = pairs[i].metrics.spent * pairs[i].source->to_total;
        for (const auto tag : tags) if (tag) pending[tag - 1] += cost;
    }
    J rows = J::array();
    for (std::size_t i = 0; i < exit_episodes.size(); ++i) {
        const auto& e = exit_episodes[i];
        rows.push_back({{"scope", e.scope ? names.at(e.scope - 1) : "total"}, {"start_ms", e.start},
            {"last_fill_ms", e.last_sale < 0 ? J(nullptr) : J(e.last_sale)}, {"original", e.original},
            {"remaining", e.remaining}, {"remaining_spent", total.scale->render(pending[i])}});
    }
    for (auto [tag, i, at] : detached_orders)
        rows.at(tag - 1)["detached"].push_back({pairs[i].source->id, at});
    return rows;
}
