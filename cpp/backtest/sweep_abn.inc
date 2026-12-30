// Offline only. Daily statistical measurements use the MR08 / volmetric.md
// independent-level grid. No hypothetical orders enter the execution ledger.
namespace {
namespace abn {
constexpr std::int64_t day = 24 * feature_hour_ms, horizon = 90;
constexpr std::string_view tag = "GRIDABN1";
constexpr std::size_t header = tag.size() + 64, record = 2 * sizeof(double);
using Scores = std::array<double, 2>;
using Minute = std::array<float, 4>;

struct Levels {
    std::vector<double> prices;
    std::vector<long double> prefix{0};

    Levels(const J& terms, unsigned step) {
        const orders::Rules rules(terms);
        const auto factor = Rational(100 - step) / Rational(100);
        const Rational floor("1e-12");
        auto p = Rational(1'000'000);
        while ((p = rules.round(p * factor)) >= floor) {
            // Exact recursive truncation in market ticks. MR08 compares the
            // resulting binary64 levels to promoted binary32 archive prices.
            const double level = std::stod(p.str());
            if (!prices.empty())
                prefix.push_back(prefix.back() + (static_cast<long double>(prices.back()) - level) / level);
            prices.push_back(level);
        }
        require(prices.size() >= 2, "insufficient ABN levels");
    }
};

// A single day's clamp represents its entire O/H/L/C path for every possible
// incoming inventory k. Above cap, additional starting levels have sold once.
// This lets adjacent windows reuse each minute without carrying forward a
// previous window's initial inventory or its realized return.
struct Segment {
    std::size_t low = 0, high = 0, cap = 0, initial = 0;
    long double gain = 0;
    bool outside = false;

    void measure(const Levels& g, std::span<const Minute> candles) {
        const auto& levels = g.prices;
        const auto n = levels.size() - 1;
        high = cap = n;
        double bottom = 0, top = 0;
        for (const auto& bar : candles) {
            if (bar[2] > bottom && bar[1] < top) continue;
            if (bar[2] < levels.back() || bar[1] > levels.front()) { outside = true; return; }
            for (double p : bar) {
                if (bottom < p && p < top) continue; // identical clamp
                const auto i = static_cast<std::size_t>(
                    std::lower_bound(levels.begin(), levels.end(), p, std::greater<>()) - levels.begin());
                const bool touch = levels[i] == p;
                const auto buys = i ? i - 1 : 0;       // B > p
                const auto sells = std::min(n, i + touch); // S >= p
                if (!top) initial = i + touch - 1;    // B >= first Open
                bottom = levels[i];
                top = touch ? p : levels[i - 1];
                if (low < high) cap = std::clamp(sells, low, high);
                if (low > sells) gain += g.prefix[low] - g.prefix[sells];
                low = std::clamp(low, buys, sells);
                high = std::clamp(high, buys, sells);
            }
        }
    }
    long double apply(const Levels& g, std::size_t& k) const {
        const auto extra = k > cap ? g.prefix[k] - g.prefix[cap] : 0;
        k = std::clamp(k, low, high);
        return gain + extra;
    }
};

struct Market {
    Source source;
    std::vector<std::pair<std::int64_t, const J*>> rules;
    std::vector<std::int64_t> resets, identities;
    std::vector<UnitChange> units;
};

// Bind the complete regular feature file(s), including the observed topology,
// source and tail hashes, asset and unit calendars, then the price rule epochs.
// Execution parameters and a narrower replay interval do not affect the scores.
struct Layout {
    std::int64_t first;
    std::size_t count;
    std::vector<Market> markets;
    std::string signature;
    std::size_t bytes() const { return header + record * count * markets.size(); }

    Layout(const J& plan, const FeatureReader& features) {
        const auto& meta = features.metadata();
        const auto start = meta.at("start_ms").get<std::int64_t>();
        const auto end = meta.at("end_ms").get<std::int64_t>();
        require(start % day == 0, "ABN features must start at UTC midnight");
        first = start / day;
        count = static_cast<std::size_t>((end - 1) / day + 1 - first);
        require(count <= 3660, "ABN cache exceeds ten years");
        markets.resize(meta.at("trade_source_ids").size());
        std::map<std::string, std::size_t> rows;
        for (const auto& input : meta.at("sources")) if (input.at("trade")) {
            auto source = source_from(input);
            const auto i = features.source_index(source.id, source.sha256, source.tail);
            rows.emplace(source.id, i);
            markets[i].source = std::move(source);
        }
        for (const auto* name : {"ticker_resets_v1", "token_units_v1", "asset_identity_v1"}) {
            if (!meta.contains(name)) continue;
            for (const auto& e : meta.at(name)) {
                const std::string id = e.contains("id") ? e.at("id").get<std::string>()
                    : e.at("venue").get<std::string>() + ":" + e.at("ticker").get<std::string>() + "/USDT";
                auto& m = markets[rows.at(id)];
                m.resets.push_back(e.at("at_ms"));
                if (std::string_view(name) == "token_units_v1")
                    m.units.push_back({e.at("before_ms"), e.at("at_ms"), e.at("old_units"), e.at("new_units")});
                else m.identities.push_back(e.at("at_ms"));
            }
        }
        auto parts = plan.at("selection_features");
        if (parts.contains("parts")) {
            for (auto& part : parts.at("parts")) part.erase("path");
        } else parts.erase("path");
        J binding = {{"features", parts}, {"plan_sha256", meta.at("plan_sha256")},
                     {"manifest", meta.at("source_manifest_sha256")}, {"schema", tag}};
        if (plan.contains("market_rules_v1")) {
            const auto& rules = plan.at("market_rules_v1");
            require(rules.at("events").is_array() && rules.at("events").size() <= 500'000,
                    "invalid ABN rule calendar");
            for (const auto& event : rules.at("events")) {
                auto& m = markets[rows.at(event.at("id"))];
                const auto t = event.at("at_ms").get<std::int64_t>();
                require(event.at("sha256") == m.source.sha256 && t > 0 && t % minute_ms == 0 &&
                        (m.rules.empty() || t > m.rules.back().first), "unbound ABN rule epoch");
                m.rules.emplace_back(t, &event.at("rules"));
            }
        } else {
            for (const auto& s : plan.at("sources")) {
                auto& m = markets[rows.at(s.at("id"))];
                require(s.at("sha256") == m.source.sha256 && m.rules.empty(), "unbound ABN rules");
                m.rules.emplace_back(0, &s.at("rules"));
            }
        }
        for (auto& m : markets) {
            require(!m.rules.empty(), "missing ABN precision");
            std::sort(m.identities.begin(), m.identities.end());
            std::sort(m.resets.begin(), m.resets.end());
            m.resets.erase(std::unique(m.resets.begin(), m.resets.end()), m.resets.end());
            auto& epochs = binding["precision"][m.source.id];
            for (const auto& [t, terms] : m.rules) {
                epochs.push_back({t, terms->at("price_mode"), terms->at("price_tick"),
                                  terms->value("price_digits", 0U), terms->value("max_price_decimals", 0U)});
            }
        }
        signature = std::string(tag) + digest_text(binding.dump());
    }
};

// Read one market per worker. Only the requested days and their 90-day
// lookback are retained. The full source and any tail still pass RawReader.
std::uint64_t measure(const FeatureReader& features, const Layout& layout, std::size_t row,
                      std::span<Scores> out) {
    const auto& market = layout.markets[row];
    const auto& src = market.source;
    const auto first_day = layout.first - horizon;
    const auto last_day = layout.first + static_cast<std::int64_t>(layout.count) - 1;
    std::vector<Minute> candles;
    std::vector<std::size_t> offsets(layout.count + horizon);
    std::vector<std::int64_t> origins(market.resets.size() + 1);
    std::size_t next = 0, era = 0;
    const auto scan = [&](const std::string& path, const std::string& digest, std::uint64_t records, bool tail) {
        RawReader reader(path, digest);
        require(reader.total_records() == records, "ABN record count mismatch: " + src.id);
        Bar bar;
        while (reader.next(bar)) {
            const auto d = bar.timestamp / day;
            if (d >= last_day) continue;
            while (era < market.resets.size() && bar.timestamp >= market.resets[era]) ++era;
            if (!origins[era]) origins[era] = (bar.timestamp + day - 1) / day + 7 + horizon;
            if (d < first_day) continue;
            while (next <= static_cast<std::size_t>(d - first_day)) offsets[next++] = candles.size();
            auto& item = candles.emplace_back();
            for (std::size_t j = 0; j < item.size(); ++j) item[j] = std::bit_cast<float>(bar.prices[j].bits);
        }
        const auto& stats = reader.stats();
        require(stats.complete && !stats.rejected && stats.records == records, "damaged ABN source: " + src.id);
        if (tail) require(stats.first_ms == src.tail.at("first_ms").get<std::int64_t>() &&
                         stats.last_ms == src.tail.at("last_ms").get<std::int64_t>(), "ABN tail timestamps changed");
        else if (!src.tail.is_null())
            require(*stats.last_ms < src.tail.at("first_ms").get<std::int64_t>(), "ABN overlapping tail");
    };
    scan(src.path, src.sha256, src.records, false);
    std::uint64_t scanned = src.records;
    if (!src.tail.is_null()) {
        const auto n = src.tail.at("records").get<std::uint64_t>();
        scan(src.tail.at("path"), src.tail.at("sha256"), n, true);
        scanned += n;
    }
    std::fill(offsets.begin() + static_cast<std::ptrdiff_t>(next), offsets.end(), candles.size());
    // For each (precision epoch, step), process just the union of its windows.
    std::map<std::pair<std::size_t, unsigned>, std::vector<std::size_t>> needed;
    std::vector<unsigned> steps(layout.count);
    era = 0;
    std::size_t epoch = 0;
    for (std::size_t i = 0; i < layout.count; ++i) {
        const auto d = layout.first + static_cast<std::int64_t>(i);
        const auto t = d * day;
        while (era < market.resets.size() && market.resets[era] <= t) ++era;
        while (epoch + 1 < market.rules.size() && market.rules[epoch + 1].first <= t) ++epoch;
        if (!origins[era] || d < origins[era] || market.rules[epoch].first > t) continue;
        if (offsets[i + horizon] - offsets[i] < 2) { out[i] = {-2, -2}; continue; }
        needed[{epoch, 10}].push_back(i);
        const auto paths = features.lookup(row, t).P;
        if (!paths) { out[i][1] = -4; continue; }
        steps[i] = listing_step_pct(paths);
        if (steps[i] != 10) needed[{epoch, steps[i]}].push_back(i);
    }
    for (const auto& [key, decisions] : needed) {
        const auto [rule, step] = key;
        const Levels levels(*market.rules[rule].second, step);
        std::vector<Segment> days(offsets.size() - 1);
        next = 0;
        for (auto i : decisions) {
            std::size_t k = 0;
            bool first = true, outside = false;
            long double gain = 0;
            for (std::size_t d = i; d < i + horizon; ++d) {
                if (offsets[d] == offsets[d + 1]) continue;
                auto& block = days[d];
                if (d >= next) {
                    block.measure(levels, std::span(candles).subspan(offsets[d], offsets[d + 1] - offsets[d]));
                    next = d + 1;
                }
                if (block.outside) { outside = true; break; }
                if (first) { k = block.initial; first = false; }
                gain += block.apply(levels, k);
            }
            const double score = outside ? -3 : static_cast<double>(gain * step / 2);
            if (step == 10) out[i][0] = score;
            if (steps[i] == step) out[i][1] = score;
        }
    }
    return scanned;
}
} // namespace abn
#include "sweep_wick_features.inc"
} // namespace

J prepare_abn(const J& plan, const std::string& output, unsigned workers, bool wicks, bool windows) {
    using Clock = std::chrono::steady_clock;
    const auto began = Clock::now();
    require(workers >= 1 && workers <= 32, "invalid ABN thread count");
    validate_output(output);
    FeatureReader features(plan.at("selection_features"));
    const abn::Layout layout(plan, features);
    const auto ready = Clock::now();
    const auto hours = layout.count * 24;
    require(!windows || (!wicks && bar_minutes(features.metadata()) == 15 &&
            features.metadata().value("observed_bars_v1", false)), "windows need observed 15-minute bars");
    const auto observations = hours * layout.markets.size();
    std::vector<std::byte> data(windows ? wick::cache_bytes(observations) : wicks ? abn::header + hours * layout.markets.size() : layout.bytes());
    auto signature = layout.signature;
    const bool upper = plan.contains("upper_wicks_v1");
    require(!upper || (windows && plan.at("upper_wicks_v1") == true), "upper wicks require rolling windows");
    if (windows) signature.replace(0, abn::tag.size(), upper ? wick::upper_tag : wick::windows_tag);
    if (wicks) signature.replace(0, abn::tag.size(), wick::tag);
    std::memcpy(data.data(), signature.data(), abn::header);
    std::vector<wick::Diagnostic> coverage(wicks || windows ? layout.markets.size() : 0);
    std::atomic<std::size_t> next{0};
    std::atomic<std::uint64_t> scanned{0};
    std::mutex failure;
    std::exception_ptr error;
    const auto work = [&] {
        try {
            while (true) {
                const auto i = next.fetch_add(1);
                if (i >= layout.markets.size()) return;
                if (wicks || windows) {
                    if (layout.markets[i].source.eligible)
                        scanned += wick::measure(features, layout, i, data.data() + abn::header + i * hours, coverage[i],
                            windows ? data.data() + abn::header + observations + i * hours * 16 : nullptr, upper);
                    continue;
                }
                std::vector<abn::Scores> scores(layout.count, {-1, -1});
                if (layout.markets[i].source.eligible)
                    scanned += abn::measure(features, layout, i, scores);
                auto* p = data.data() + abn::header + i * layout.count * abn::record;
                for (auto pair : scores) for (double score : pair) {
                    put(p, std::bit_cast<std::uint64_t>(score), 8);
                    p += 8;
                }
            }
        } catch (...) {
            next.store(layout.markets.size());
            std::lock_guard guard(failure);
            if (!error) error = std::current_exception();
        }
    };
    {
        std::vector<std::jthread> team;
        for (unsigned i = 0; i < workers && i < layout.markets.size(); ++i) team.emplace_back(work);
    }
    if (error) std::rethrow_exception(error);
    features.verify_unchanged();
    J counts;
    if (windows) counts = J::object();
    else if (wicks) counts = wick::report(coverage);
    else {
        std::array<std::array<std::size_t, 6>, 2> histogram{};
        for (std::size_t offset = abn::header; offset < data.size(); offset += 8) {
            const auto score = std::bit_cast<double>(get(data.data() + offset, 8));
            const auto bin = score > 0 ? 5U : static_cast<unsigned>(-score);
            require(bin < 6, "unrecognized ABN measurement status");
            ++histogram[((offset - abn::header) / 8) % 2][bin];
        }
        for (std::size_t k = 0; k < histogram.size(); ++k) {
            const auto& h = histogram[k];
            counts[k ? "abn_eqb" : "abn10"] = {{"zero", h[0]}, {"warmup_or_excluded", h[1]},
                {"sparse", h[2]}, {"outside", h[3]}, {"missing_P", h[4]}, {"positive", h[5]}};
        }
    }
    const auto digest = digest_bytes(data.data(), data.size());
    const auto temporary = output + ".partial";
    OwnedFd out(::open(temporary.c_str(), O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC | O_NOFOLLOW, 0600));
    require(out.fd >= 0, "cannot exclusively create ABN cache");
    write_all(out.fd, data.data(), data.size());
    require(::fsync(out.fd) == 0 && ::link(temporary.c_str(), output.c_str()) == 0 &&
            ::unlink(temporary.c_str()) == 0, "cannot publish ABN cache");
    const auto parent = std::filesystem::absolute(output).parent_path();
    OwnedFd directory(::open(parent.c_str(), O_RDONLY | O_DIRECTORY | O_CLOEXEC));
    require(directory.fd >= 0 && ::fsync(directory.fd) == 0, "ABN directory fsync failed");
    return {{"schema", windows ? "grid-windows-receipt-v1" : wicks ? "grid-wick-receipt-v1" : "grid-abn-receipt-v1"}, {"path", output}, {"sha256", digest},
            {"binding_sha256", layout.signature.substr(abn::tag.size())}, {"bytes", data.size()},
            {"trade_count", layout.markets.size()}, {"day_count", layout.count}, {"counts", counts},
            {"start_ms", layout.first * abn::day}, {"scanned_records", scanned.load()},
            {"feature_load_seconds", std::chrono::duration<double>(ready - began).count()},
            {"wall_seconds", std::chrono::duration<double>(Clock::now() - began).count()}};
}

static std::vector<std::byte> verified_observations(const J& file, std::size_t bytes,
                                                    const std::string& signature) {
    require(file.is_object() && file.size() == 2, "invalid observation descriptor");
    const std::string path = file.at("path"), digest = file.at("sha256");
    require(path.find('\0') == std::string::npos, "invalid MR path");
    check_digest(digest);
    OwnedFd in(::open(path.c_str(), O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK));
    struct stat st {};
    require(in.fd >= 0 && ::fstat(in.fd, &st) == 0 && S_ISREG(st.st_mode) &&
            st.st_size == static_cast<off_t>(bytes), "invalid MR cache size or type");
    // Preload into private memory. Subsequent replacement cannot change scores.
    std::vector<std::byte> data(bytes);
    for (std::size_t done = 0; done < data.size();) {
        const auto n = ::read(in.fd, data.data() + done, data.size() - done);
        if (n < 0 && errno == EINTR) continue;
        require(n > 0, "short MR cache read");
        done += static_cast<std::size_t>(n);
    }
    require(digest_bytes(data.data(), data.size()) == digest, "MR cache SHA256 mismatch");
    require(!signature.empty() && signature.size() <= data.size() && std::memcmp(data.data(), signature.data(), signature.size()) == 0, "MR feature or rule mismatch");
    return data;
}

// GRIDPUS1 is a dense hour-major table in the EQB cache's trade-source
// order. Its digest binds the bytes; the embedded plan digest binds identities,
// source order, calendar revisions and observation policy to this exact table.
void FeatureReader::attach_usdt_counts(const J& plan, std::int64_t start, std::int64_t end) {
    const auto& meta = metadata();
    const auto& descriptor = plan.at("usdt_counts_v1");
    const auto count = meta.at("trade_source_ids").size();
    const auto size = std::filesystem::file_size(descriptor.at("path").get<std::string>());
    require(meta.value("all_quote_listings_v1",false) && !meta.contains("listing_days_v1") &&
            count && count <= 8192 && size > 64 && size <= (512ULL << 20) &&
            usdt_counts_.empty(), "invalid USDT count layer");
    auto data = verified_observations(descriptor,size,"GRIDPUS1");
    const auto* p = data.data();
    const auto first = get(p+8,8), hours = get(p+16,8);
    require(first <= static_cast<std::uint64_t>(start) && first % feature_hour_ms == 0 &&
            first >= meta.at("start_ms").get<std::uint64_t>() &&
            get(p+24,8) == count && hours && hours <= 100000 &&
            64 + hours*count*2 == size &&
            first + hours*feature_hour_ms >= static_cast<std::uint64_t>(end) &&
            first + hours*feature_hour_ms <= meta.at("end_ms").get<std::uint64_t>() &&
            grid::hex(std::span<const std::byte>(p+32,32)) == meta.at("plan_sha256"),
            "USDT counts misaligned with EQB");
    usdt_start_ = static_cast<std::int64_t>(first);
    usdt_markets_ = count;
    usdt_counts_ = std::move(data);
}

void FeatureReader::attach_windows(const J& plan) {
    require(!windows_ && wicks_.empty(), "duplicate window cache");
    abn::Layout layout(plan, *this);
    // The two caches share a layout but not the meaning of their flags.
    bool upper = false, either = false;
    if (plan.contains("configurations")) for (const auto& row : plan.at("configurations")) {
        if (!row.contains("mr_v1") || !row.at("mr_v1").contains("wick_days")) continue;
        if (row.at("mr_v1").value("wick_signal", "") == "up") upper = true;
        else either = true;
    }
    require(!(upper && either), "different wick directions require separate window packets");
    layout.signature.replace(0, abn::tag.size(), upper ? wick::upper_tag : wick::windows_tag);
    const auto& descriptor = plan.at("windows_features_v1");
    require(descriptor.is_object() && descriptor.size() == 2, "invalid window descriptor");
    auto cache = std::make_shared<WindowCache>();
    cache->path = descriptor.at("path");
    const std::string digest = descriptor.at("sha256");
    check_digest(digest);
    require(cache->path.find('\0') == std::string::npos, "invalid window path");
    cache->observations = layout.count * 24 * layout.markets.size();
    cache->bytes = wick::cache_bytes(cache->observations);
    cache->file.fd = ::open(cache->path.c_str(), O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
    require(cache->file.fd >= 0 && ::fstat(cache->file.fd, &cache->initial) == 0 &&
            S_ISREG(cache->initial.st_mode) && cache->initial.st_size == static_cast<off_t>(cache->bytes),
            "invalid window cache size or type");
    cache->mapping = ::mmap(nullptr, cache->bytes, PROT_READ, MAP_PRIVATE, cache->file.fd, 0);
    require(cache->mapping != MAP_FAILED && digest_bytes(cache->data(), cache->bytes) == digest &&
            std::memcmp(cache->data(), layout.signature.data(), abn::header) == 0,
            "window digest or feature binding mismatch");
    const auto* flags = cache->data() + abn::header;
    require(std::all_of(flags, flags + cache->observations, [](std::byte b){return b < std::byte{64};}),
            "invalid window flags");
    for (auto* p = flags + cache->observations; p < cache->data() + cache->bytes; p += 8) {
        const double sigma = std::bit_cast<double>(get(p, 8));
        require(sigma >= 0 && std::isfinite(sigma), "invalid window sigma");
    }
    wick_first_ms_ = layout.first * abn::day;
    wick_hours_ = layout.count * 24;
    shadow_table_ = plan.contains("shadow_flags_v1");
    if (shadow_table_ || plan.contains("wick_density_v1")) {
        const auto& desc = plan.at(shadow_table_ ? "shadow_flags_v1" : "wick_density_v1");
        require(desc.is_object() && desc.size() == 4 && desc.at("start_ms").is_number_integer() &&
                desc.at("end_ms").is_number_integer(), "invalid wick density descriptor");
        density_first_ms_ = desc.at("start_ms");
        const std::int64_t end = desc.at("end_ms");
        require(density_first_ms_ >= 0 && density_first_ms_ <= plan.at("start_ms").get<std::int64_t>() &&
                end >= plan.at("end_ms").get<std::int64_t>() && end > density_first_ms_ &&
                end - density_first_ms_ <= 3660 * abn::day && density_first_ms_ % feature_hour_ms == 0 &&
                end % feature_hour_ms == 0, "invalid wick density horizon");
        density_hours_ = static_cast<std::size_t>((end - density_first_ms_) / feature_hour_ms);
        std::string ids;
        for (const auto& market : layout.markets) ids += market.source.id + '\n';
        density_ = verified_observations(J{{"path", desc.at("path")}, {"sha256", desc.at("sha256")}},
            abn::header + density_hours_ * layout.markets.size(), (shadow_table_ ? "GRIDSHD1" : "GRIDDEN1") + digest_text(ids));
        require(std::all_of(density_.begin() + abn::header, density_.end(),
            [this](std::byte b) { return std::to_integer<unsigned>(b) <= (shadow_table_ ? 7U : 1U); }), "invalid wick density flags");
    }
    windows_ = std::move(cache);
    verify_unchanged();
}

void FeatureReader::attach_wicks(const J& plan) {
    require(!windows_ && wicks_.empty(), "duplicate wick cache");
    abn::Layout layout(plan, *this);
    layout.signature.replace(0, abn::tag.size(), wick::tag);
    const auto hours = layout.count * 24;
    auto data = verified_observations(plan.at("wick_features_v1"),
        abn::header + hours * layout.markets.size(), layout.signature);
    require(std::all_of(data.begin() + abn::header, data.end(),
            [](std::byte b) { return b <= std::byte{3}; }), "invalid wick flags");
    wick_first_ms_ = layout.first * abn::day;
    wick_hours_ = hours;
    wicks_ = std::move(data);
}

void FeatureReader::attach_abn(const J& plan) {
    require(daily_.empty(), "duplicate ABN cache");
    abn::Layout layout(plan, *this);
    auto data = verified_observations(plan.at("abn_features_v1"), layout.bytes(), layout.signature);
    std::vector<abn::Scores> scores(layout.count * layout.markets.size());
    const auto* p = data.data() + abn::header;
    for (auto& pair : scores) for (auto& value : pair) {
        value = std::bit_cast<double>(get(p, 8));
        require(std::isfinite(value) && (value >= 0 || value == -1 || value == -2 || value == -3 || value == -4),
                "invalid ABN score");
        if (value < 0) value = -1;
        p += 8;
    }
    for (auto& market : layout.markets) boundaries_.push_back(std::move(market.resets));
    daily_ = std::move(scores);
    first_day_ = layout.first;
    day_count_ = layout.count;
}

Feature FeatureReader::lookup(std::size_t index, std::int64_t decision_ms) const {
    auto result = basic_lookup(index, decision_ms);
    if (!result.available_ms) return result;
    if (!usdt_counts_.empty()) {
        const auto hour = (decision_ms-usdt_start_)/feature_hour_ms;
        const auto offset = 64+2*(static_cast<std::size_t>(hour)*usdt_markets_ + index);
        require(decision_ms >= usdt_start_ && decision_ms % feature_hour_ms == 0 &&
                index < usdt_markets_ && offset + 2 <= usdt_counts_.size(), "invalid USDT count hour");
        result.usdt_paths = static_cast<unsigned>(get(usdt_counts_.data()+offset,2));
        require(result.usdt_paths <= result.P, "USDT count exceeds EQB count");
    }
    if (windows_) {
        const auto hour = static_cast<std::size_t>((decision_ms - wick_first_ms_) / feature_hour_ms);
        require(hour < wick_hours_ && decision_ms % feature_hour_ms == 0, "invalid window lookup time");
        const auto i = index * wick_hours_ + hour;
        const auto* flags = windows_->data() + abn::header;
        result.wick_windows = std::to_integer<unsigned>(flags[i]);
        if (!density_.empty()) {
            const auto t = static_cast<std::size_t>((decision_ms - density_first_ms_) / feature_hour_ms);
            require(decision_ms >= density_first_ms_ && t < density_hours_, "invalid wick density lookup");
            const auto value = density_[abn::header + index * density_hours_ + t];
            if (shadow_table_) result.shadow_flags = std::to_integer<unsigned>(value);
            else result.dense_wicks = value == std::byte{1};
        }
        const auto* sigmas = flags + windows_->observations + i * 16;
        result.sigma30 = std::bit_cast<double>(get(sigmas, 8));
        result.sigma90 = std::bit_cast<double>(get(sigmas + 8, 8));
    }
    if (!wicks_.empty()) {
        const auto hour = static_cast<std::size_t>((decision_ms - wick_first_ms_) / feature_hour_ms);
        require(hour < wick_hours_ && decision_ms % feature_hour_ms == 0, "invalid wick lookup time");
        result.wick_flags = std::to_integer<unsigned>(wicks_[abn::header + index * wick_hours_ + hour]);
    }
    if (daily_.empty()) return result;
    const auto d = decision_ms / abn::day;
    // An intraday unit conversion or reassignment invalidates even a score
    // that was legitimate at midnight. Never pass it to the new instrument.
    const auto& cuts = boundaries_[index];
    if (!cuts.empty()) {
        const auto it = std::upper_bound(cuts.begin(), cuts.end(), decision_ms);
        if (it != cuts.begin() && *std::prev(it) > d * abn::day) return result;
    }
    const auto& pair = daily_[index * day_count_ + static_cast<std::size_t>(d - first_day_)];
    result.abn10 = pair[0];
    result.abn_eqb = pair[1];
    return result;
}
