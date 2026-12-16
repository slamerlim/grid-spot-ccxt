#include "sweep_selection_features.hpp"

#include "history.hpp"

#include <algorithm>
#include <array>
#include <bit>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <limits>
#include <map>
#include <set>
#include <span>
#include <tuple>
#include <vector>
#include <fcntl.h>
#include <openssl/evp.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

namespace grid::sweep::selection {
namespace {
using J = nlohmann::json;
constexpr std::size_t header_size = 32, wire_size = 40;
constexpr std::uint64_t max_data_bytes = 512ULL * 1024 * 1024;
constexpr std::size_t max_metadata_bytes = 16 * 1024 * 1024;
constexpr std::size_t max_sources = 2048, max_trade = 256, max_events = 4'000'000;
constexpr std::uint64_t max_frames = 131072;
constexpr std::int64_t topology_window = 30 * 24 * feature_hour_ms;
constexpr std::string_view magic = "GRSFTR01";
constexpr std::uint64_t part_limit = 4ULL << 30, logical_limit = 32ULL << 30;
static_assert(sizeof(float) == 4 && sizeof(double) == 8 && std::numeric_limits<float>::is_iec559 &&
              std::numeric_limits<double>::is_iec559);

void require(bool condition, const std::string& message) {
    if (!condition) throw Error("selection features: " + message);
}
bool same_identity(const struct stat& a, const struct stat& b) {
    return a.st_dev == b.st_dev && a.st_ino == b.st_ino && a.st_size == b.st_size &&
        a.st_mtim.tv_sec == b.st_mtim.tv_sec && a.st_mtim.tv_nsec == b.st_mtim.tv_nsec &&
        a.st_ctim.tv_sec == b.st_ctim.tv_sec && a.st_ctim.tv_nsec == b.st_ctim.tv_nsec;
}
void check_digest(const std::string& value) {
    require(value.size() == 64 && value.find_first_not_of("0123456789abcdef") == std::string::npos,
            "SHA256 must be 64 lowercase hexadecimal digits");
}
std::string digest_bytes(const void* bytes, std::size_t size) {
    std::array<std::byte, 32> digest {};
    unsigned length = 0;
    require(EVP_Digest(bytes, size, reinterpret_cast<unsigned char*>(digest.data()), &length,
                       EVP_sha256(), nullptr) == 1 && length == 32,
            "SHA256 failed");
    return grid::hex(digest);
}
std::string digest_text(const std::string& value) { return digest_bytes(value.data(), value.size()); }
void put(std::byte* out, std::uint64_t value, std::size_t count) {
    for (std::size_t i = 0; i < count; ++i) out[i] = static_cast<std::byte>((value >> (i * 8)) & 255U);
}
std::uint64_t get(const std::byte* in, std::size_t count) {
    std::uint64_t value = 0;
    for (std::size_t i = 0; i < count; ++i)
        value |= static_cast<std::uint64_t>(std::to_integer<unsigned char>(in[i])) << (i * 8);
    return value;
}
void encode(std::byte* out, const Feature& f) {
    put(out, f.E, 4); put(out + 4, f.P, 4); put(out + 8, f.anchor_bits, 4); put(out + 12, f.flags, 4);
    put(out + 16, std::bit_cast<std::uint64_t>(f.sigma7), 8);
    put(out + 24, std::bit_cast<std::uint64_t>(f.T7), 8);
    put(out + 32, std::bit_cast<std::uint64_t>(f.DD30), 8);
}
Feature decode_feature(const std::byte* in, std::int64_t available) {
    Feature f;
    f.available_ms = available;
    f.E = static_cast<std::uint32_t>(get(in, 4)); f.P = static_cast<std::uint32_t>(get(in + 4, 4));
    f.anchor_bits = static_cast<std::uint32_t>(get(in + 8, 4));
    f.flags = static_cast<std::uint32_t>(get(in + 12, 4));
    f.sigma7 = std::bit_cast<double>(get(in + 16, 8));
    f.T7 = std::bit_cast<double>(get(in + 24, 8));
    f.DD30 = std::bit_cast<double>(get(in + 32, 8));
    require(f.flags <= 15 && f.E <= 7 && f.P <= 10000 && f.E <= f.P,
            "invalid feature counts or flags");
    require(std::isfinite(f.sigma7) && f.sigma7 >= 0 && std::isfinite(f.T7) && f.T7 >= 0 && f.T7 <= 1 &&
            std::isfinite(f.DD30) && f.DD30 >= 0 && f.DD30 <= 1, "invalid statistical feature");
    require((f.flags & anchor_valid) != 0 ? f.anchor_bits > 0 && f.anchor_bits < 0x7f800000U : f.anchor_bits == 0,
            "invalid anchor bits");
    require(((f.flags & sigma_valid) != 0 || f.sigma7 == 0) &&
            ((f.flags & trend_valid) != 0 || f.T7 == 0) &&
            ((f.flags & drawdown_valid) != 0 || f.DD30 == 0), "nonzero unavailable feature");
    return f;
}
void write_all(int fd, const void* input, std::size_t size) {
    const auto* bytes = static_cast<const std::byte*>(input);
    while (size != 0) {
        const auto n = ::write(fd, bytes, size);
        if (n < 0 && errno == EINTR) continue;
        require(n > 0, "output write failed");
        const auto count = static_cast<std::size_t>(n); bytes += count; size -= count;
    }
}
struct OwnedFd {
    int fd = -1;
    explicit OwnedFd(int value) : fd(value) {}
    ~OwnedFd() { if (fd >= 0) ::close(fd); }
    OwnedFd(const OwnedFd&) = delete;
    OwnedFd& operator=(const OwnedFd&) = delete;
};
J read_plan(const std::string& path) {
    require(std::filesystem::file_size(path) <= max_metadata_bytes, "plan exceeds bound");
    std::ifstream in(path); require(in.good(), "cannot read plan");
    J plan; in >> plan; require(in.good() || in.eof(), "plan read failed"); return plan;
}
unsigned bar_minutes(const J& j) {
    const auto minutes = j.value("bar_minutes", 60U);
    require(!j.contains("bar_minutes") || j.at("bar_minutes").is_number_unsigned(), "bar minutes must be an integer");
    require(minutes == 15 || minutes == 30 || minutes == 60 || minutes == 120 || minutes == 240,
            "unsupported feature bar duration");
    return minutes;
}
std::int64_t ceil_bar(std::int64_t timestamp, std::int64_t width) {
    return ((timestamp + width - 1) / width) * width;
}
struct Source {
    std::string id, venue, base, quote, base_asset, quote_asset, path, sha256;
    std::uint64_t records = 0;
    bool trade = false, topology = false;
};
Source source_from(const J& j) {
    Source s;
    s.id = j.at("id"); s.venue = j.at("venue"); s.base = j.at("base"); s.quote = j.at("quote");
    s.path = j.at("path"); s.sha256 = j.at("sha256"); s.records = j.at("records");
    s.trade = j.at("trade"); s.topology = j.at("topology");
    s.base_asset = j.value("base_asset_id", s.base); s.quote_asset = j.value("quote_asset_id", s.quote);
    require(!s.id.empty() && s.id.size() <= 256 && !s.base.empty() && !s.quote.empty() &&
            !s.base_asset.empty() && !s.quote_asset.empty() && s.base_asset.size() <= 128 &&
            s.quote_asset.size() <= 128 && s.base != s.quote, "invalid source identity");
    static const std::set<std::string> venues {"bingx", "bitfinex", "gate", "htx", "kucoin", "okx", "xt"};
    require(venues.contains(s.venue), "unsupported venue");
    require(s.id == s.venue + ":" + s.base + "/" + s.quote, "source id differs from venue and currencies");
    require(s.records > 0 && s.records <= 100'000'000 && (s.trade || s.topology), "invalid source bounds");
    require(!s.trade || s.quote == "USDT", "trade source must be USDT quoted");
    check_digest(s.sha256); return s;
}

// Concatenating two chronological segments preserves their worst peak-to-later-low
// ratio. A 720-element circular segment tree gives exact rolling DD in O(log720).
struct PriceSpan {
    double high = 0, low = 0, ratio = 1;
};
PriceSpan join(PriceSpan a, PriceSpan b) {
    if (a.high == 0) return b;
    if (b.high == 0) return a;
    return {std::max(a.high, b.high), std::min(a.low, b.low), std::min({a.ratio, b.ratio, b.low / a.high})};
}
class Moments {
    const unsigned per_day_, closes_, leaf_;
    const std::int64_t bar_ms_;
    std::vector<long double> returns_;
    std::vector<PriceSpan> prices_;
    std::size_t return_count_ = 0, return_next_ = 0, close_count_ = 0, close_next_ = 0;
    long double sum_ = 0, squares_ = 0, absolute_ = 0;
    double previous_ = 0;
    std::int64_t last_hour_ = 0;
    PriceSpan query(std::size_t begin, std::size_t end) const {
        PriceSpan left, right;
        for (begin += leaf_, end += leaf_; begin < end; begin /= 2, end /= 2) {
            if ((begin & 1U) != 0) left = join(left, prices_[begin++]);
            if ((end & 1U) != 0) right = join(prices_[--end], right);
        }
        return join(left, right);
    }
public:
    explicit Moments(unsigned minutes) : per_day_(1440 / minutes), closes_(30 * per_day_),
        leaf_(std::bit_ceil(closes_)), bar_ms_(minutes * minute_ms), returns_(7 * per_day_), prices_(2 * leaf_) {}
    void reset() {
        return_count_ = return_next_ = close_count_ = close_next_ = 0;
        sum_ = squares_ = absolute_ = 0;
        previous_ = 0; last_hour_ = 0;
        // Before DD is available every live leaf is overwritten. Unused leaves are always empty.
    }
    Feature observe(std::int64_t timestamp, std::uint32_t close_bits) {
        if (last_hour_ != 0 && timestamp != last_hour_ + bar_ms_) reset();
        const auto close = static_cast<double>(std::bit_cast<float>(close_bits));
        if (previous_ > 0) {
            const long double r = std::log(static_cast<long double>(close) / previous_);
            if (return_count_ == returns_.size()) {
                const auto old = returns_[return_next_]; sum_ -= old; squares_ -= old * old; absolute_ -= std::abs(old);
            } else ++return_count_;
            returns_[return_next_] = r; return_next_ = (return_next_ + 1) % returns_.size();
            sum_ += r; squares_ += r * r; absolute_ += std::abs(r);
        }
        previous_ = close; last_hour_ = timestamp;
        auto node = close_next_ + leaf_; prices_[node] = {close, close, 1};
        while (node > 1) { node /= 2; prices_[node] = join(prices_[node * 2], prices_[node * 2 + 1]); }
        close_next_ = (close_next_ + 1) % closes_; close_count_ = std::min(close_count_ + 1, std::size_t(closes_));
        Feature f; f.available_ms = timestamp; f.anchor_bits = close_bits; f.flags = anchor_valid;
        if (return_count_ == returns_.size()) {
            const auto variance = std::max(0.0L, (squares_ - sum_ * sum_ / returns_.size()) / (returns_.size() - 1));
            f.sigma7 = static_cast<double>(std::sqrt(variance * per_day_));
            f.T7 = absolute_ > 0 ? static_cast<double>(std::clamp(std::abs(sum_) / absolute_, 0.0L, 1.0L)) : 0;
            f.flags |= sigma_valid | trend_valid;
        }
        if (close_count_ == closes_) {
            f.DD30 = std::clamp(1 - join(query(close_next_, closes_), query(0, close_next_)).ratio, 0.0, 1.0);
            f.flags |= drawdown_valid;
        }
        return f;
    }
};
// Nonempty UTC bars only. Two ordered stacks aggregate peak-to-later-low in a
// sliding calendar window. Every real observation enters and leaves once.
class ObservedMoments {
    struct Point { std::int64_t ms; double price; PriceSpan span; };
    struct Stats {
        unsigned n = 0;
        long double mean = 0, m2 = 0, raw_sum = 0, raw_abs = 0;
    };
    struct Change { std::int64_t start; Stats single, aggregate; };
    std::vector<Point> back_, front_;
    std::vector<Change> new_changes_, old_changes_;
    std::int64_t previous_ms_ = 0, width_;
    std::uint32_t last_bits_ = 0;
    // Parallel sample variance (Chan). Dropping an expired group never
    // subtracts floating moments accumulated outside the seven-day window.
    static Stats combine(Stats a, Stats b) {
        if (!a.n) return b;
        if (!b.n) return a;
        const auto n = a.n + b.n;
        const auto delta = b.mean - a.mean;
        return {n, a.mean + delta*b.n/n, a.m2 + b.m2 + delta*delta*a.n*b.n/n,
                a.raw_sum + b.raw_sum, a.raw_abs + b.raw_abs};
    }
    static PriceSpan single(double p) { return {p, p, 1}; }
    void rotate() {
        if (!front_.empty()) return;
        while (!back_.empty()) {
            auto p = back_.back(); back_.pop_back();
            p.span = join(single(p.price), front_.empty() ? PriceSpan{} : front_.back().span);
            front_.push_back(p);
        }
    }
    void trim(std::int64_t ms) {
        for (;;) {
            if (old_changes_.empty()) while (!new_changes_.empty()) {
                auto c = new_changes_.back(); new_changes_.pop_back();
                c.aggregate = combine(c.single, old_changes_.empty() ? Stats{} : old_changes_.back().aggregate);
                old_changes_.push_back(c);
            }
            if (old_changes_.empty() || old_changes_.back().start >= ms - 7 * 24 * feature_hour_ms) break;
            old_changes_.pop_back();
        }
        for (;;) {
            rotate();
            if (front_.empty() || front_.back().ms > ms - topology_window) break;
            front_.pop_back();
        }
    }
public:
    explicit ObservedMoments(std::int64_t width) : width_(width) {}
    void close(std::int64_t ms, std::uint32_t bits) {
        trim(ms);
        const double price = std::bit_cast<float>(bits);
        if (previous_ms_ && previous_ms_ >= ms - 7 * 24 * feature_hour_ms) {
            const auto bars = (ms - previous_ms_) / width_;
            require(bars > 0, "observed bar order");
            const long double raw = std::log(static_cast<long double>(price) / std::bit_cast<float>(last_bits_));
            const long double adjusted = raw / std::sqrt(static_cast<long double>(bars));
            Stats c{1, adjusted, 0, raw, std::abs(raw)};
            new_changes_.push_back({previous_ms_, c, combine(new_changes_.empty() ? Stats{} : new_changes_.back().aggregate, c)});
        }
        back_.push_back({ms, price, join(back_.empty() ? PriceSpan{} : back_.back().span, single(price))});
        previous_ms_ = ms; last_bits_ = bits;
    }
    Feature at(std::int64_t ms) {
        trim(ms);
        Feature f; f.available_ms = ms;
        if (front_.empty() && back_.empty()) return f;
        f.anchor_bits = last_bits_; f.flags = anchor_valid;
        const auto span = join(front_.empty() ? PriceSpan{} : front_.back().span,
                               back_.empty() ? PriceSpan{} : back_.back().span);
        if (front_.size()+back_.size() >= 2) {
            f.DD30 = std::clamp(1 - span.ratio, 0.0, 1.0); f.flags |= drawdown_valid;
        }
        const auto changes = combine(old_changes_.empty() ? Stats{} : old_changes_.back().aggregate,
                                     new_changes_.empty() ? Stats{} : new_changes_.back().aggregate);
        if (changes.n >= 2) {
            const auto var = changes.m2 / (changes.n - 1);
            f.sigma7 = static_cast<double>(std::sqrt(var * (24 * feature_hour_ms / width_)));
            f.T7 = changes.raw_abs > 0 ? static_cast<double>(std::clamp(std::abs(changes.raw_sum)/changes.raw_abs, 0.0L, 1.0L)) : 0;
            f.flags |= sigma_valid | trend_valid;
        }
        return f;
    }
};
struct Event { std::size_t frame, venue; int delta; };
J contract() {
    return {{"topology_days", 30}, {"topology_window", "completed_valid_candle_in_(decision-30d,decision]"},
        {"sigma_returns", 168}, {"sigma_scale", "sample_std_log_hourly_times_sqrt24"},
        {"trend", "abs_sum_log_returns_over_sum_absolute_log_returns"}, {"drawdown_closes", 720},
        {"complete_hours_required", true}, {"missing_hour_resets_statistics", true},
        {"anchor", "last_complete_UTC_hour_close_exact_float32_bits"}};
}
J bar_contract(unsigned minutes, bool observed=false) {
    if (observed) return {{"bar_minutes",minutes},{"observations","closed_nonempty_UTC_bars_last_observed_minute_close"},
        {"topology_days",30},{"topology_window","completed_valid_candle_in_(decision-30d,decision]"},
        {"sigma","two_or_more_observed_log_returns_with_both_ends_in_7d_scaled_by_sqrt_elapsed_bars"},
        {"trend","abs_sum_raw_log_returns_over_sum_absolute_raw_log_returns_7d"},
        {"drawdown","observed_closes_in_(decision-30d,decision]"},{"anchor","last_observed_close_for_ranking_only"}};
    return {{"bar_minutes", minutes}, {"topology_days", 30}, {"topology_window", "completed_valid_candle_in_(decision-30d,decision]"},
        {"sigma_returns", 7 * 1440 / minutes}, {"sigma_scale", "sample_std_log_returns_times_sqrt_bars_per_day"},
        {"trend", "abs_sum_log_returns_over_sum_absolute_log_returns"}, {"drawdown_closes", 30 * 1440 / minutes},
        {"anchor", "completed_UTC_bar_close_exact_float32_bits"}, {"missing_minute_resets_statistics", true}};
}
} // namespace

int prepare_features(const std::string& plan_path) {
    using Clock = std::chrono::steady_clock;
    const auto elapsed = [](Clock::time_point start) {
        return std::chrono::duration<double>(Clock::now() - start).count();
    };
    const auto began = Clock::now();
    const auto plan = read_plan(plan_path);
    const bool variable = plan.at("schema") == "grid-portfolio-selection-features-v2";
    require(variable || (plan.at("schema") == "grid-portfolio-selection-features-v1" &&
            !plan.contains("bar_minutes") && !plan.contains("part_bytes")), "unsupported plan schema");
    const auto minutes = bar_minutes(plan);
    const bool observed = plan.value("observed_bars_v1",false);
    require(!observed || variable,"observed bars require the variable-bar cache");
    const auto width = minutes * minute_ms;
    const std::string output = plan.at("output_file");
    const std::string manifest_hash = plan.at("source_manifest_sha256"); check_digest(manifest_hash);
    const std::int64_t start = plan.at("start_ms"), end = plan.at("end_ms");
    require(start > 0 && start % width == 0 && end > start && end % width == 0 &&
            end <= max_timestamp_ms - topology_window, "invalid hourly output interval");
    const auto frames = static_cast<std::uint64_t>((end - start) / width);
    require(frames <= max_frames, "too many hourly frames");
    const auto& inputs = plan.at("sources");
    require(inputs.is_array() && !inputs.empty() && inputs.size() <= max_sources, "invalid source roster");
    require(digest_text(inputs.dump()) == manifest_hash, "source manifest SHA256 mismatch");
    auto identity = plan; identity.erase("output_file"); const auto plan_hash = digest_text(identity.dump());
    std::vector<Source> sources; std::map<std::string, std::size_t> trade_indexes;
    std::set<std::string> ids, paths; std::set<std::tuple<std::string, std::string, std::string>> markets;
    std::uint64_t total_source_records = 0;
    for (const auto& input : inputs) {
        auto source = source_from(input);
        require(ids.insert(source.id).second && paths.insert(source.path).second &&
                markets.emplace(source.venue, source.base, source.quote).second, "duplicate source or market");
        if (source.trade) trade_indexes.emplace(source.id, 0);
        total_source_records += source.records;
        require(total_source_records <= 5'000'000'000ULL, "aggregate source record bound exceeded");
        sources.push_back(std::move(source));
    }
    require(!trade_indexes.empty() && trade_indexes.size() <= max_trade, "invalid trade source count");
    require(frames * trade_indexes.size() <= (variable ? logical_limit : max_data_bytes) / wire_size,
            "feature cache exceeds logical data bound");
    const auto data_bytes = static_cast<std::size_t>(frames * trade_indexes.size() * wire_size);
    std::size_t next_index = 0;
    for (auto& [id, index] : trade_indexes) { (void)id; index = next_index++; }
    std::vector<std::string> trade_ids(trade_indexes.size()), trade_assets(trade_indexes.size());
    std::map<std::string, std::vector<std::size_t>> asset_trades;
    for (const auto& source : sources) if (source.trade) {
        const auto index = trade_indexes.at(source.id); trade_ids[index] = source.id; trade_assets[index] = source.base_asset;
        asset_trades[source.base_asset].push_back(index);
    }
    J metadata {{"schema", "grid-portfolio-selection-cache-v1"}, {"plan_sha256", plan_hash},
        {"source_manifest_sha256", manifest_hash}, {"start_ms", start}, {"end_ms", end},
        {"frame_count", frames}, {"sources", inputs}, {"trade_source_ids", trade_ids},
        {"trade_asset_ids", trade_assets}, {"feature_contract", contract()}};
    if (variable) {
        metadata["schema"] = "grid-portfolio-selection-cache-v2";
        metadata["bar_minutes"] = minutes;
        metadata["feature_contract"] = bar_contract(minutes, observed);
        if (observed) metadata["observed_bars_v1"] = true;
    }
    const auto metadata_text = metadata.dump();
    const auto part_bytes = plan.value("part_bytes", part_limit);
    const std::uint64_t overhead = header_size + metadata_text.size() + 128;
    require(!variable || (part_bytes <= part_limit && part_bytes >= overhead + wire_size * trade_ids.size()),
            "feature part cannot contain a frame");
    const auto per_part = variable ? std::min(frames, (part_bytes - overhead) / (wire_size * trade_ids.size())) : frames;
    require((frames - 1) / per_part < 64, "too many feature parts");
    require(metadata_text.size() <= max_metadata_bytes, "cache metadata exceeds bound");
    require(std::filesystem::path(output).is_absolute() && !std::filesystem::exists(output), "output must be an unused absolute path");
    const auto canonical_output = std::filesystem::weakly_canonical(output).string();
    for (const std::string root : {"/opt/datasets", "/opt/module1_n", "/opt/module_1_multi"})
        require(canonical_output != root && !canonical_output.starts_with(root + "/"),
                "output must not be in an immutable input tree");
    for (const auto& source : sources) require(output != source.path && output + ".partial" != source.path, "output aliases source");
    const std::string temporary = output + ".partial";
    OwnedFd fd(::open(temporary.c_str(), O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC | O_NOFOLLOW, 0600));
    require(fd.fd >= 0, "cannot exclusively create partial output");
    std::vector<std::byte> data(data_bytes);
    std::map<std::string, std::vector<Event>> events;
    const std::map<std::string, std::size_t> venue_index {{"bingx", 0}, {"bitfinex", 1}, {"gate", 2},
        {"htx", 3}, {"kucoin", 4}, {"okx", 5}, {"xt", 6}};
    std::size_t event_count = 0;
    std::uint64_t invalid_topology = 0, scanned_records = 0;
    std::vector<struct stat> source_identities;
    source_identities.reserve(sources.size());
    const auto scan_begin = Clock::now();
    for (const auto& source : sources) {
        struct stat initial {};
        require(::lstat(source.path.c_str(), &initial) == 0 && S_ISREG(initial.st_mode),
                "source must be a regular nonsymlink file");
        source_identities.push_back(initial);
        const auto source_trade = trade_indexes.find(source.id);
        auto add_interval = [&](std::int64_t first, std::int64_t last) {
            if (!source.topology || first == 0) return;
            const auto begin = std::max(start, ceil_bar(first, width));
            const auto stop = std::min(end, ceil_bar(last + topology_window, width));
            if (begin >= stop) return;
            const auto first_frame = static_cast<std::size_t>((begin - start) / width);
            const auto last_frame = static_cast<std::size_t>((stop - start) / width);
            const std::set<std::string> assets {source.base_asset, source.quote_asset};
            for (const auto& asset : assets) if (asset_trades.contains(asset)) {
                require(event_count <= max_events - 2, "topology event bound exceeded"); event_count += 2;
                events[asset].push_back({first_frame, venue_index.at(source.venue), 1});
                events[asset].push_back({last_frame, venue_index.at(source.venue), -1});
            }
        };
        RawReader reader(source.path, source.sha256);
        require(reader.total_records() == source.records, "source record count mismatch: " + source.id);
        Moments moments(minutes);
        ObservedMoments sparse(width);
        std::int64_t next_frame = start, pending_end = 0;
        std::uint32_t pending_close = 0;
        const auto write_until = [&](std::int64_t upper) {
            while (next_frame < upper) {
                const auto frame = static_cast<std::size_t>((next_frame-start)/width);
                encode(data.data() + (source_trade->second*frames+frame)*wire_size, sparse.at(next_frame));
                next_frame += width;
            }
        };
        const auto finish_observed_bar = [&] {
            if (!pending_end || pending_end < start-topology_window || pending_end >= end) return;
            write_until(pending_end);
            sparse.close(pending_end, pending_close);
        };
        std::int64_t interval_first = 0, interval_last = 0, hour_start = -1, minute_previous = 0;
        unsigned hour_count = 0; bool hour_complete = false;
        Bar bar;
        while (reader.next(bar)) {
            const auto completed = bar.timestamp + minute_ms;
            if (completed > end) continue; // Hash/validate the tail, never expose future observations.
            if (source.topology) {
                if (interval_first == 0) interval_first = completed;
                else if (completed - interval_last > topology_window) {
                    add_interval(interval_first, interval_last); interval_first = completed;
                }
                interval_last = completed;
            }
            if (source_trade == trade_indexes.end()) continue;
            const auto this_hour = (bar.timestamp / width) * width;
            if (observed) {
                if (pending_end != this_hour + width) finish_observed_bar();
                pending_end = this_hour + width; pending_close = bar.prices[3].bits;
                continue;
            }
            if (this_hour != hour_start) {
                if (hour_start >= 0 && (!hour_complete || this_hour != hour_start + width)) moments.reset();
                hour_start = this_hour; hour_count = 0; hour_complete = bar.timestamp == hour_start;
            } else if (bar.timestamp != minute_previous + minute_ms) hour_complete = false;
            minute_previous = bar.timestamp; ++hour_count;
            if (completed == hour_start + width) {
                hour_complete = hour_complete && hour_count == minutes;
                if (!hour_complete) { moments.reset(); continue; }
                const auto feature = moments.observe(completed, bar.prices[3].bits);
                if (completed >= start && completed < end) {
                    const auto frame = static_cast<std::size_t>((completed - start) / width);
                    encode(data.data() + (source_trade->second * static_cast<std::size_t>(frames) + frame) * wire_size, feature);
                }
            }
        }
        if (observed && source_trade != trade_indexes.end()) {
            finish_observed_bar(); write_until(end);
        }
        require(reader.stats().complete && reader.stats().records == source.records, "incomplete source verification");
        if (source.trade) require(reader.stats().rejected == 0, "invalid trade source records: " + source.id);
        else invalid_topology += reader.stats().rejected;
        scanned_records += reader.stats().records; add_interval(interval_first, interval_last);
    }
    const auto scan_seconds = elapsed(scan_begin);
    const auto topology_begin = Clock::now();
    for (const auto& [asset, trade_rows] : asset_trades) {
        auto& changes = events[asset];
        std::sort(changes.begin(), changes.end(), [](const Event& a, const Event& b) {
            return std::tie(a.frame, a.venue, a.delta) < std::tie(b.frame, b.venue, b.delta);
        });
        std::array<int, 7> venue_counts {}; std::size_t cursor = 0;
        for (std::size_t frame = 0; frame < frames; ++frame) {
            while (cursor < changes.size() && changes[cursor].frame == frame) {
                venue_counts[changes[cursor].venue] += changes[cursor].delta; ++cursor;
            }
            std::uint32_t E = 0, P = 0;
            for (const auto count : venue_counts) {
                require(count >= 0 && count <= static_cast<int>(max_sources), "invalid topology count");
                if (count > 0) ++E;
                P += static_cast<std::uint32_t>(count);
            }
            for (const auto row : trade_rows) {
                auto* bytes = data.data() + (row * static_cast<std::size_t>(frames) + frame) * wire_size;
                put(bytes, E, 4); put(bytes + 4, P, 4);
            }
        }
    }
    const auto topology_seconds = elapsed(topology_begin);
    const auto publication_begin = Clock::now();
    for (std::size_t i = 0; i < sources.size(); ++i) {
        struct stat current {};
        require(::lstat(sources[i].path.c_str(), &current) == 0 && same_identity(source_identities[i], current),
                "source changed during cache preparation: " + sources[i].id);
    }
    J parts = J::array();
    std::uint64_t bytes_written = 0;
    for (std::uint64_t first = 0; first < frames; first += per_part) {
        const auto count = std::min(frames - first, per_part);
        const auto path = first ? output + ".part-" + std::to_string(parts.size()) : output;
        auto part_metadata = metadata;
        part_metadata["start_ms"] = start + static_cast<std::int64_t>(first) * width;
        part_metadata["end_ms"] = start + static_cast<std::int64_t>(first + count) * width;
        part_metadata["frame_count"] = count;
        const auto encoded = part_metadata.dump();
        std::array<std::byte, header_size> header {};
        std::memcpy(header.data(), magic.data(), magic.size());
        put(header.data() + 8, encoded.size(), 4); put(header.data() + 12, wire_size, 4);
        put(header.data() + 16, count, 8); put(header.data() + 24, trade_ids.size(), 4);
        const auto size = header.size() + encoded.size() + count * wire_size * trade_ids.size();
        require(!variable || size <= part_bytes, "cache part exceeds bound");
        OwnedFd next(first ? ::open((path + ".partial").c_str(), O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC | O_NOFOLLOW, 0600) : -1);
        const int out = first ? next.fd : fd.fd;
        require(out >= 0, "cannot exclusively create feature part");
        auto hash = std::unique_ptr<EVP_MD_CTX, decltype(&EVP_MD_CTX_free)>(EVP_MD_CTX_new(), EVP_MD_CTX_free);
        require(hash && EVP_DigestInit_ex(hash.get(), EVP_sha256(), nullptr) == 1, "cache digest initialization failed");
        const auto append = [&](const void* buf, std::size_t length) {
            write_all(out, buf, length);
            require(EVP_DigestUpdate(hash.get(), buf, length) == 1, "cache digest failed");
        };
        append(header.data(), header.size()); append(encoded.data(), encoded.size());
        for (std::size_t row = 0; row < trade_ids.size(); ++row)
            append(data.data() + (row * frames + first) * wire_size, count * wire_size);
        require(::fsync(out) == 0 && ::link((path + ".partial").c_str(), path.c_str()) == 0,
                "exclusive cache publication failed");
        require(::unlink((path + ".partial").c_str()) == 0, "published partial cleanup failed");
        std::array<std::byte, 32> digest {}; unsigned length = 0;
        require(EVP_DigestFinal_ex(hash.get(), reinterpret_cast<unsigned char*>(digest.data()), &length) == 1 &&
                length == 32, "cache digest finalization failed");
        parts.push_back({{"path", path}, {"sha256", grid::hex(digest)}, {"plan_sha256", plan_hash}});
        bytes_written += size;
    }
    OwnedFd directory(::open(std::filesystem::path(output).parent_path().c_str(), O_RDONLY | O_DIRECTORY | O_CLOEXEC));
    require(directory.fd >= 0 && ::fsync(directory.fd) == 0, "output directory fsync failed");
    J receipt = {{"schema", variable ? "grid-portfolio-selection-feature-receipt-v2" : "grid-portfolio-selection-feature-receipt-v1"},
        {"plan_sha256", plan_hash}, {"source_manifest_sha256", manifest_hash},
        {"frame_count", frames}, {"trade_count", trade_ids.size()}, {"bytes", bytes_written},
        {"scanned_records", scanned_records}, {"invalid_topology_records", invalid_topology},
        {"timings", {{"source_scan_seconds", scan_seconds}, {"topology_seconds", topology_seconds},
            {"publication_seconds", elapsed(publication_begin)}, {"wall_seconds", elapsed(began)}}}};
    if (variable) { receipt["parts"] = parts; receipt["bar_minutes"] = minutes; }
    else receipt.update(parts.front());
    std::cout << receipt.dump() << '\n';
    return 0;
}

struct FeatureReader::Impl {
    std::string path;
    OwnedFd fd;
    struct stat initial {};
    void* mapped = MAP_FAILED;
    std::size_t bytes = 0, data_offset = 0, frames = 0;
    std::int64_t start = 0, end = 0, width = feature_hour_ms;
    J metadata;
    std::vector<std::string> assets, ids, hashes;
    std::map<std::string, std::size_t> indexes;
    explicit Impl(std::string input) : path(std::move(input)), fd(::open(path.c_str(), O_RDONLY | O_CLOEXEC | O_NOFOLLOW)) {}
    ~Impl() { if (mapped != MAP_FAILED) ::munmap(mapped, bytes); }
};
FeatureReader::FeatureReader(const J& descriptor) {
    const auto open = [](const J& part) {
        require(part.is_object() && part.size() == 3, "invalid feature file descriptor");
        return std::make_unique<FeatureReader>(part.at("path").get<std::string>(),
                part.at("sha256").get<std::string>(), part.at("plan_sha256").get<std::string>());
    };
    if (!descriptor.contains("parts")) {
        impl_ = std::move(open(descriptor)->impl_);
        return;
    }
    const auto& files = descriptor.at("parts");
    require(descriptor.size() == 1 && files.is_array() && !files.empty() && files.size() <= 64,
            "invalid feature parts descriptor");
    std::size_t frames = 0;
    for (const auto& file : files) {
        auto part = open(file);
        const auto& meta = part->metadata();
        require(meta.at("schema") == "grid-portfolio-selection-cache-v2", "expected cadence feature part");
        if (parts_.empty()) coverage_ = meta;
        else require(meta.at("start_ms") == coverage_.at("end_ms") &&
                meta.at("plan_sha256") == coverage_.at("plan_sha256") &&
                meta.at("source_manifest_sha256") == coverage_.at("source_manifest_sha256") &&
                meta.at("trade_source_ids") == coverage_.at("trade_source_ids") &&
                meta.at("trade_asset_ids") == coverage_.at("trade_asset_ids") &&
                meta.at("bar_minutes") == coverage_.at("bar_minutes") &&
                meta.at("feature_contract") == coverage_.at("feature_contract"), "incompatible or noncontiguous feature parts");
        starts_.push_back(meta.at("start_ms").get<std::int64_t>());
        coverage_["end_ms"] = meta.at("end_ms");
        frames += meta.at("frame_count").get<std::size_t>();
        parts_.push_back(std::move(part));
    }
    require(frames <= max_frames, "too many composite frames");
    coverage_["frame_count"] = frames;
}
FeatureReader::FeatureReader(const std::string& path, const std::string& expected_sha256,
                             const std::string& expected_plan_sha256) : impl_(std::make_unique<Impl>(path)) {
    check_digest(expected_sha256); check_digest(expected_plan_sha256);
    auto& p = *impl_;
    require(p.fd.fd >= 0 && ::fstat(p.fd.fd, &p.initial) == 0 && S_ISREG(p.initial.st_mode) &&
            p.initial.st_size >= static_cast<off_t>(header_size) &&
            p.initial.st_size <= static_cast<off_t>(header_size + max_metadata_bytes + part_limit), "invalid cache file");
    p.bytes = static_cast<std::size_t>(p.initial.st_size);
    p.mapped = ::mmap(nullptr, p.bytes, PROT_READ, MAP_PRIVATE, p.fd.fd, 0);
    require(p.mapped != MAP_FAILED, "cache mapping failed");
    require(digest_bytes(p.mapped, p.bytes) == expected_sha256, "cache SHA256 mismatch");
    verify_unchanged();
    const auto* data = static_cast<const std::byte*>(p.mapped);
    require(std::memcmp(data, magic.data(), magic.size()) == 0 && get(data + 12, 4) == wire_size && get(data + 28, 4) == 0,
            "unsupported binary cache format");
    const auto metadata_bytes = static_cast<std::size_t>(get(data + 8, 4));
    p.frames = static_cast<std::size_t>(get(data + 16, 8));
    const auto trade_count = static_cast<std::size_t>(get(data + 24, 4));
    require(metadata_bytes <= max_metadata_bytes && p.frames > 0 && p.frames <= max_frames && trade_count > 0 &&
            trade_count <= 8192 && p.frames * trade_count <= part_limit / wire_size, "invalid cache dimensions");
    p.data_offset = header_size + metadata_bytes;
    require(p.data_offset + p.frames * trade_count * wire_size == p.bytes, "cache size mismatch");
    p.metadata = J::parse(reinterpret_cast<const char*>(data + header_size),
                         reinterpret_cast<const char*>(data + p.data_offset));
    const bool variable = p.metadata.at("schema") == "grid-portfolio-selection-cache-v2";
    require((variable || p.metadata.at("schema") == "grid-portfolio-selection-cache-v1") &&
            p.metadata.at("plan_sha256") == expected_plan_sha256, "cache plan identity mismatch");
    require(variable ? (p.bytes <= part_limit && p.metadata.contains("bar_minutes") &&
            p.metadata.at("feature_contract") == bar_contract(bar_minutes(p.metadata),p.metadata.value("observed_bars_v1",false))) :
            (!p.metadata.contains("observed_bars_v1") && !p.metadata.contains("bar_minutes") && p.frames * trade_count <= max_data_bytes / wire_size),
            "invalid cache duration or size");
    p.width = bar_minutes(p.metadata) * minute_ms;
    const std::string manifest = p.metadata.at("source_manifest_sha256"); check_digest(manifest);
    require(digest_text(p.metadata.at("sources").dump()) == manifest, "cached source manifest mismatch");
    p.start = p.metadata.at("start_ms"); p.end = p.metadata.at("end_ms");
    require(p.start > 0 && p.start % p.width == 0 && p.end > p.start && p.end <= max_timestamp_ms &&
            p.end % p.width == 0 && static_cast<std::uint64_t>((p.end - p.start) / p.width) == p.frames &&
            p.metadata.at("frame_count") == p.frames, "invalid cache time interval");
    p.ids = p.metadata.at("trade_source_ids").get<std::vector<std::string>>();
    require(p.ids.size() == trade_count && std::is_sorted(p.ids.begin(), p.ids.end()), "invalid trade source ordering");
    std::map<std::string, Source> sources;
    std::set<std::string> paths;
    std::set<std::tuple<std::string, std::string, std::string>> markets;
    std::size_t declared_trades = 0;
    require(p.metadata.at("sources").size() <= 10000, "cached source roster too large");
    for (const auto& input : p.metadata.at("sources")) {
        auto source = source_from(input); const auto id = source.id;
        require(paths.insert(source.path).second && markets.emplace(source.venue, source.base, source.quote).second,
                "duplicate cached source path or market");
        if (source.trade) ++declared_trades;
        require(sources.emplace(id, std::move(source)).second, "duplicate cached source");
    }
    require(declared_trades == trade_count, "cached trade roster differs from sources");
    for (std::size_t i = 0; i < p.ids.size(); ++i) {
        require(p.indexes.emplace(p.ids[i], i).second && sources.contains(p.ids[i]), "invalid cached trade source");
        const auto& source = sources.at(p.ids[i]); require(source.trade, "nontrade source in trade cache");
        p.assets.push_back(source.base_asset); p.hashes.push_back(source.sha256);
    }
    if (p.metadata.contains("trade_asset_ids")) require(p.metadata.at("trade_asset_ids") == p.assets, "cached asset identity mismatch");
}
FeatureReader::~FeatureReader() = default;
std::size_t FeatureReader::source_index(const std::string& id, const std::string& expected_source_sha256) const {
    if (!parts_.empty()) return parts_.front()->source_index(id, expected_source_sha256);
    const auto found = impl_->indexes.find(id);
    require(found != impl_->indexes.end(), "trade source missing from cache: " + id);
    require(impl_->hashes[found->second] == expected_source_sha256, "trade source SHA256 differs from cache: " + id);
    return found->second;
}
const std::string& FeatureReader::asset_id(std::size_t index) const {
    if (!parts_.empty()) return parts_.front()->asset_id(index);
    require(index < impl_->assets.size(), "invalid source index"); return impl_->assets[index];
}
Feature FeatureReader::lookup(std::size_t index, std::int64_t decision_ms) const {
    if (!parts_.empty()) {
        const auto it = std::upper_bound(starts_.begin(), starts_.end(), decision_ms);
        if (it == starts_.begin()) return {};
        return parts_[static_cast<std::size_t>(it - starts_.begin() - 1)]->lookup(index, decision_ms);
    }
    const auto& p = *impl_; require(index < p.ids.size(), "invalid source index");
    if (decision_ms < p.start || decision_ms >= p.end) return {};
    const auto frame = static_cast<std::size_t>((decision_ms - p.start) / p.width);
    const auto* bytes = static_cast<const std::byte*>(p.mapped) + p.data_offset + (index * p.frames + frame) * wire_size;
    return decode_feature(bytes, p.start + static_cast<std::int64_t>(frame) * p.width);
}
const nlohmann::json& FeatureReader::metadata() const { return parts_.empty() ? impl_->metadata : coverage_; }
void FeatureReader::verify_unchanged() const {
    if (!parts_.empty()) { for (const auto& part : parts_) part->verify_unchanged(); return; }
    struct stat current {}, named {};
    require(::fstat(impl_->fd.fd, &current) == 0 && ::lstat(impl_->path.c_str(), &named) == 0 &&
            same_identity(impl_->initial, current) && same_identity(impl_->initial, named), "cache changed during use");
}
} // namespace grid::sweep::selection
