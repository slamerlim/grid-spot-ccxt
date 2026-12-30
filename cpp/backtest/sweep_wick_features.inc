// Hourly, causal risk observations. Prices originate as positive binary32.
// Products by 97/100/103 are exact in binary64, including equality at a touch.
namespace wick {
constexpr std::string_view tag = "GRIDWCK1";
constexpr std::size_t window = 30 * 24;
constexpr std::string_view windows_tag = "GRIDWIN1", upper_tag = "GRIDWINU";
constexpr std::array<std::size_t, 6> horizons{7*24, 14*24, window, 60*24, 90*24, 180*24};
std::size_t cache_bytes(std::size_t observations) {
    require(observations && observations <= ((4ULL << 30) - abn::header) / 17,
            "window observations exceed limit");
    return abn::header + observations * 17;
}
struct Counts {
    std::uint64_t bars = 0, down = 0, up = 0, low_return = 0, high_return = 0;
    void add(const Counts& x) {
        bars += x.bars; down += x.down; up += x.up;
        low_return += x.low_return; high_return += x.high_return;
    }
    void remove(const Counts& x) {
        bars -= x.bars; down -= x.down; up -= x.up;
        low_return -= x.low_return; high_return -= x.high_return;
    }
    unsigned flags() const {
        return unsigned(low_return >= 2 && 2 * low_return > down) |
               (unsigned(high_return >= 2 && 2 * high_return > up) << 1);
    }
    void observe(const Bar& bar) {
        const auto value = [&](std::size_t i) -> double { return std::bit_cast<float>(bar.prices[i].bits); };
        const auto o = value(0), c = value(3) * 100;
        ++bars;
        if (value(2) * 100 < o * 97) { ++down; low_return += c >= o * 97; }
        if (value(1) * 100 > o * 103) { ++up; high_return += c <= o * 103; }
    }
};

struct LastClose { std::int64_t stamp = 0; std::uint32_t bits = 0; };

// Raw minutes are scanned only once. A nonempty 15-minute bin contributes
// its last observed close at the end of the bin. Keep nominal conversions
// continuous for returns but split histories at identity/relisting boundaries.
void volatility(const abn::Market& market, std::int64_t origin,
                const std::vector<LastClose>& closes, std::byte* output) {
    constexpr auto width = 15 * minute_ms;
    ObservedMoments month(width, 30), quarter(width, 90);
    auto reset = market.identities.begin();
    auto unit = market.units.begin();
    long double scale = 1;
    const auto advance = [&](std::int64_t t) {
        while (reset != market.identities.end() && *reset <= t) {
            while (unit != market.units.end() && unit->at < *reset) ++unit;
            ++reset;
            month = ObservedMoments(width, 30);
            quarter = ObservedMoments(width, 90);
            scale = 1;
        }
        while (unit != market.units.end() && unit->at <= t) {
            scale = scale * unit->new_units / unit->old_units;
            ++unit;
        }
    };
    for (std::size_t j = 0; j < closes.size(); ++j) {
        const auto t = origin + static_cast<std::int64_t>(j) * width;
        advance(t);
        if (j % 4 == 0 && j >= 4 * horizons.back()) {
            for (double sigma : {month.volatility_at(t), quarter.volatility_at(t)}) {
                put(output, std::bit_cast<std::uint64_t>(sigma), 8);
                output += 8;
            }
        }
        if (!closes[j].bits) continue;
        advance(closes[j].stamp);
        if (reset != market.identities.end() && *reset <= t + width) continue;
        month.close(t + width, closes[j].bits, scale);
        quarter.close(t + width, closes[j].bits, scale);
    }
}

// Diagnostics only. Classify the *following* hour by the flag, listing count
// and minimum notional available at its start. Never feed this table to replay.
using Diagnostic = std::array<Counts, 2 * 3 * 3 * 4>;
std::uint64_t measure(const FeatureReader& features, const abn::Layout& layout, std::size_t row,
                      std::byte* out, Diagnostic& diagnostic, std::byte* sigmas, bool upper_only) {
    const auto& market = layout.markets[row];
    const auto& src = market.source;
    const auto hours = layout.count * 24;
    const auto start = layout.first * abn::day;
    const auto lookback = sigmas ? horizons.back() : window;
    const auto origin = start - static_cast<std::int64_t>(lookback) * feature_hour_ms;
    std::vector<Counts> bins(hours + lookback);
    std::vector<LastClose> closes(sigmas ? 4 * bins.size() : 0);
    std::vector<bool> reset(bins.size());
    for (auto t : market.resets) if (t >= origin && t < origin + static_cast<std::int64_t>(bins.size()) * feature_hour_ms)
        reset[static_cast<std::size_t>((t - origin) / feature_hour_ms)] = true;
    auto boundary = market.resets.begin();
    const auto scan = [&](const std::string& path, const std::string& digest, std::uint64_t records) {
        RawReader reader(path, digest);
        require(reader.total_records() == records, "wick record count mismatch: " + src.id);
        Bar bar;
        while (reader.next(bar)) {
            if (bar.timestamp < origin) continue;
            const auto i = static_cast<std::size_t>((bar.timestamp - origin) / feature_hour_ms);
            if (i >= bins.size()) continue;
            if (sigmas) {
                const auto slot = static_cast<std::size_t>((bar.timestamp - origin) / (15 * minute_ms));
                closes[slot] = {bar.timestamp, bar.prices[3].bits};
            }
            // When a boundary falls within an hour, discard the old identity's
            // observations even if the first new observation comes much later.
            while (boundary != market.resets.end() && *boundary <= bar.timestamp) ++boundary;
            if (boundary != market.resets.end() && (*boundary - origin) / feature_hour_ms ==
                    static_cast<std::int64_t>(i)) continue;
            bins[i].observe(bar);
        }
        require(reader.stats().complete && !reader.stats().rejected && reader.stats().records == records,
                "invalid wick input: " + src.id);
    };
    scan(src.path, src.sha256, src.records);
    auto scanned = src.records;
    if (!src.tail.is_null()) {
        const auto n = src.tail.at("records").get<std::uint64_t>();
        scan(src.tail.at("path"), src.tail.at("sha256"), n);
        scanned += n;
    }
    if (sigmas) {
        volatility(market, origin, closes, sigmas);
        for (std::size_t k = 0; k < horizons.size(); ++k) {
            Counts rolling;
            std::size_t first = 0;
            for (std::size_t i = 0; i < bins.size(); ++i) {
                const auto t = origin + static_cast<std::int64_t>(i) * feature_hour_ms;
                const bool cut = reset[i] && std::binary_search(market.resets.begin(), market.resets.end(), t);
                if (cut) { rolling = {}; first = i; }
                // Use completed hours only. Upper-only protection never penalizes a low by itself.
                if (i >= lookback && (rolling.flags() & (upper_only ? 2U : 3U)))
                    out[i - lookback] |= static_cast<std::byte>(1U << k);
                if (i >= first + horizons[k]) rolling.remove(bins[i - horizons[k]]);
                if (reset[i] && !cut) { rolling = {}; first = i; }
                rolling.add(bins[i]);
            }
        }
        return scanned;
    }
    Counts history;
    std::size_t epoch = 0, earliest = 0;
    unsigned cost = 0;
    for (std::size_t i = 0; i < bins.size(); ++i) {
        const auto t = origin + static_cast<std::int64_t>(i) * feature_hour_ms;
        const bool cut = reset[i] && std::binary_search(market.resets.begin(), market.resets.end(), t);
        if (cut) { history = {}; earliest = i; }
        while (epoch < market.rules.size() && market.rules[epoch].first <= t) {
            const auto& terms = *market.rules[epoch++].second;
            const Rational floor(terms.value("min_cost", "0"));
            cost = !floor.sign() ? 0U : floor <= Rational(1) ? 1U : 2U;
        }
        if (i >= window) {
            const auto flags = history.flags();
            out[i - window] = static_cast<std::byte>(flags);
            if (bins[i].bars && !reset[i] && t >= start + 30 * abn::day) {
                const auto paths = std::min(2U, features.lookup(row, t).P);
                const unsigned recent = unsigned(i + 365 * 24 >= bins.size());
                diagnostic[((recent * 3 + paths) * 3 + cost) * 4 + flags].add(bins[i]);
            }
        }
        // The hour starting exactly at t - 30 days belongs to the current
        // decision. Expire it only when moving the window to the next hour.
        if (i >= earliest + window) history.remove(bins[i - window]);
        if (reset[i] && !cut) { history = {}; earliest = i; }
        history.add(bins[i]);
    }
    return scanned;
}
J report(const std::vector<Diagnostic>& per_market) {
    J rows = J::array();
    for (unsigned i = 0; i < Diagnostic{}.size(); ++i) {
        Counts c;
        for (const auto& m : per_market) c.add(m[i]);
        if (c.bars) rows.push_back({{"last_365d", i >= 36}, {"paths_0_1_2plus", i / 12 % 3},
            {"min_cost_band", i / 4 % 3}, {"flags", i % 4}, {"bars", c.bars},
            {"down", c.down}, {"up", c.up}, {"low_return", c.low_return}, {"high_return", c.high_return}});
    }
    return rows;
}
} // namespace wick
