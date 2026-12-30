// A prefunded study uses one isolated USDT wallet per venue. All monetary
// amounts are in that venue's scale. quote_used still reports BUY principal.
// Refused requests are retried together whenever cash is released. Keep one
// bit per market instead of allocating a tree node on every refused quote.
struct WalletWait {
    std::vector<std::uint64_t> words;
    bool contains(std::size_t index) const {
        return index / 64 < words.size() && ((words[index / 64] >> (index % 64)) & 1U);
    }
    bool insert(std::size_t index) {
        const auto word = index / 64;
        if (word >= words.size()) words.resize(word + 1);
        const auto mask = std::uint64_t{1} << (index % 64);
        if (words[word] & mask) return false;
        words[word] |= mask;
        return true;
    }
    void erase(std::size_t index) {
        if (index / 64 < words.size()) words[index / 64] &= ~(std::uint64_t{1} << (index % 64));
    }
    void clear() { words.clear(); }
    std::vector<std::size_t> ordered() const {
        std::vector<std::size_t> result;
        for (std::size_t w = 0; w < words.size(); ++w)
            for (auto rest = words[w]; rest; rest &= rest - 1)
                result.push_back(w * 64 + static_cast<std::size_t>(std::countr_zero(rest)));
        return result;
    }
};
struct VenueWallet {
    Integer initial, minimum_free;
    std::uint64_t refusals = 0;
    WalletWait waiting;
};
std::vector<VenueWallet> wallets;
// A quote for a refused flat grid is a memoized *requirement*, never an
// admission. Re-check the current venue wallet in rank order on every retry.
struct RejectedLadder {
    const Source* terms = nullptr;
    unsigned level = 0, step = 0;
    bool converted = false;
    Rational anchor, floor, buy, limit;
    Integer required;
};
std::vector<RejectedLadder> rejected_ladders;
std::uint64_t avoided_rebuilds = 0;
// In measurement mode no opening wallets exist. Record the largest deficit
// per venue, including outstanding BUY fees, without gating any orders.
bool measure_venue_funding = false;

void configure_wallets(const J& amounts, const std::vector<std::string>& names) {
    require(amounts.is_object() && amounts.size() == names.size(), "venue funding roster differs");
    for (const auto& name : names) {
        require(amounts.contains(name) && amounts.at(name).is_string(), "missing exact venue funding");
        const auto& v = amounts.at(name).get_ref<const std::string&>();
        const auto point = v.find('.');
        require(!v.empty() && v.size() <= 96 && v.find_first_not_of("0123456789.") == std::string::npos &&
                (v.size() == 1 || v.front() != '0' || point == 1) &&
                (point == std::string::npos ||
                 (point && point + 1 < v.size() && v.size() - point <= 7 && v.back() != '0' &&
                  v.rfind('.') == point)), "venue funding must be canonical nonnegative USDT with at most six decimals");
        wallets.emplace_back().initial = Scale(6, 6).encode(Rational(v));
    }
}
static Integer buy_with_fees(const Integer& principal) {
    return principal + principal / Integer(500);
}
Integer venue_cash(const Pair& p, const Source& source) const {
    const auto v = source.venue_index;
    auto cash = venues[v].cash_basis;
    if (!measure_venue_funding) cash += wallets[v].initial;
    // An individual SELL can rearm its grid before point() posts that
    // pair's delta to the venue. Include its proceeds and fees exactly once.
    if (balance_point_pair) {
        require(balance_point_pair == &p, "wallet event belongs to another market");
        cash += (p.metrics.realized - p.metrics.spent - p.metrics.fees - balance_point_cash) * source.to_venue;
    }
    return cash;
}
bool waiting_for_cash(const Pair& p) const {
    return !wallets.empty() && wallets[p.source->venue_index].waiting.contains(
        static_cast<std::size_t>(&p - pairs.data()));
}
bool ranked_funding() const {
    return mr.enabled && mr.trail_minimum && !wallets.empty();
}

// The quote stream is in source order, not investment priority. Only new,
// flat ladders compete here. Fills, existing positions and atomic uplifts
// retain their normal processing, including the current reservation.
// Ranks are unique across venues. A sparse bitset avoids sorting thousands
// of waiting pairs on every quote. These requests never cross a price phase.
std::vector<std::size_t> funding_sources;
std::vector<std::uint64_t> funding_requests;
void request_grid(Pair& p, const Source& source, std::int64_t now, std::uint32_t bits,
                  Integer* admitted = nullptr) {
    if (!ranked_funding() || p.posted_bits || p.position()) {
        post_grid(p, source, now, bits, admitted);
        return;
    }
    if (!p.buy_bits || !selection_buy_allowed(p)) return;
    const auto rank = allocation(p).funding_rank;
    require(rank && rank <= pairs.size(), "missing grid funding rank");
    const std::size_t slot = rank - 1;
    if (funding_sources.empty()) funding_sources.resize(pairs.size());
    if (funding_requests.size() <= slot / 64) funding_requests.resize(slot / 64 + 1);
    funding_sources[slot] = static_cast<std::size_t>(&p - pairs.data());
    funding_requests[slot / 64] |= std::uint64_t{1} << (slot % 64);
}
void fund_requested_grids(std::int64_t now) {
    // A SELL or cancellation later in the same phase may have released
    // cash. Check the wait set only now, once all those events have posted.
    for (std::size_t word = 0; word < funding_requests.size(); ++word) {
        auto pending = funding_requests[word];
        while (pending) {
            const auto slot = word * 64 + static_cast<std::size_t>(std::countr_zero(pending));
            pending &= pending - 1;
            auto& p = pairs[funding_sources[slot]];
            require(p.last_ms == now && !p.posted_bits && !p.position(), "stale grid funding request");
            const auto& source = *p.source;
            Integer admitted;
            post_grid(p, source, now, p.last_bits, &admitted);
            if (p.posted_bits) {
                balance_order_event(p, source, (*source.price_coefficient)(p.last_bits), now, true, &admitted);
            } else if (p.balance_order_dirty) {
                balance_sync_quote(p, source, purchase_permitted(p, now));
            }
        }
    }
    funding_requests.clear();
}
bool admit_grid(const Pair& p, const Source& source, const Integer& required) {
    const auto i = static_cast<std::size_t>(&p - pairs.data());
    const auto v = source.venue_index;
    const auto other = balances[v + 1].quote_used - pair_reserves[i] * source.to_venue;
    if (measure_venue_funding) {
        // The seed and all executable levels must be affordable together.
        auto& peak = balances[v + 1].capital;
        peak = std::max(peak, buy_with_fees(other) + required - venue_cash(p, source));
        return true;
    }
    if (funding::admits(venue_cash(p, source), buy_with_fees(other), required)) return true;
    auto& wallet = wallets[v];
    if (wallet.waiting.insert(i)) ++wallet.refusals;
    return false;
}
void observe_wallet(const Pair& p, const Source& source) {
    const auto v = source.venue_index;
    const auto free = funding::free_cash(venue_cash(p, source), buy_with_fees(balances[v + 1].quote_used));
    if (measure_venue_funding) {
        auto& peak = balances[v + 1].capital;
        peak = std::max(peak, Integer() - free);
        return;
    }
    require(free.sign() >= 0, "venue BUY commitments exceed available funds");
    wallets[v].minimum_free = std::min(wallets[v].minimum_free, free);
}
J funding_report(const std::vector<std::string>& names) const {
    J result = J::object();
    for (std::size_t v = 0; v < wallets.size(); ++v) {
        const auto& w = wallets[v];
        result[names[v]] = {{"initial", venues[v].render(w.initial)}, {"refusals", w.refusals},
                            {"minimum_free", venues[v].render(w.minimum_free)}};
    }
    return result;
}
J funding_checkpoint() const {
    J rows = J::array();
    for (const auto& w : wallets)
        rows.push_back(J::array({w.initial.str(), w.minimum_free.str(), w.refusals, w.waiting.ordered()}));
    return rows;
}
void restore_wallets(const J& state) {
    require(state.contains("venue_funding_v1") == !wallets.empty(), "checkpoint funding policy mismatch");
    if (wallets.empty()) return;
    const auto& rows = state.at("venue_funding_v1");
    require(rows.is_array() && rows.size() == wallets.size(), "checkpoint funding roster mismatch");
    for (std::size_t v = 0; v < wallets.size(); ++v) {
        auto& w = wallets[v];
        const auto& row = rows.at(v);
        require(row.is_array() && row.size() == 4 && row[0] == w.initial.str() &&
            row[2].is_number_unsigned() && row[3].is_array(), "checkpoint venue funding mismatch");
        w.minimum_free = Integer(row[1].get<std::string>());
        w.refusals = row[2];
        const auto pending = row[3].get<std::set<std::size_t>>();
        const auto free = w.initial + venues[v].cash_basis - buy_with_fees(balances[v + 1].quote_used);
        require(w.minimum_free.sign() >= 0 && w.minimum_free <= w.initial && w.minimum_free <= free &&
                pending.size() == row[3].size() && pending.size() <= w.refusals,
                "inconsistent checkpoint wallet");
        w.waiting.clear();
        for (const auto i : pending) {
            require(i < pairs.size() && pairs[i].source->venue_index == v &&
                    pairs[i].source->exclusion_reason.empty() && !pairs[i].posted_bits,
                    "invalid pending funding request");
            w.waiting.insert(i);
        }
    }
}
