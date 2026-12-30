#include "sweep_selection_features.hpp"

#include "history.hpp"
#include "instrument_policy.hpp"
#include "sweep_order_policy.hpp"
#include "sweep_mr_ladder.hpp"

#include <algorithm>
#include <array>
#include <atomic>
#include <bit>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <future>
#include <iostream>
#include <limits>
#include <map>
#include <mutex>
#include <set>
#include <span>
#include <thread>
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
// The wide seven-venue v2 archive has 7,562 inputs, 5,212 traded pairs and
// 5.7B minutes. Match its existing reader and original preparation bounds.
constexpr std::size_t wide_sources = 10000, wide_trade = 8192;
// Nine years at 15-minute resolution, still published in bounded 4 GiB parts.
constexpr std::uint64_t max_frames = 327680;
constexpr std::int64_t drawdown_window = 30 * 24 * feature_hour_ms;
constexpr std::string_view magic = "GRSFTR01";
constexpr std::uint64_t part_limit = 4ULL << 30, logical_limit = 64ULL << 30;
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
// The file is created exclusively. Holes for long runs before listings read as
// exact zeroes, preserving both the wire format and the digest of the full row.
void write_sparse(int fd, const void* input, std::size_t size) {
    static constexpr std::array<std::byte, 64 * 1024> zeros {};
    const auto* bytes = static_cast<const std::byte*>(input);
    std::size_t first = 0;
    for (std::size_t i = 0; i < size;) {
        const auto blank = [&] { return std::memcmp(bytes + i, zeros.data(), std::min(zeros.size(), size - i)) == 0; };
        if (!blank()) { i += zeros.size(); continue; }
        write_all(fd, bytes + first, i - first);
        const auto begin = i;
        do { i += std::min(zeros.size(), size - i); } while (i < size && blank());
        require(::lseek(fd, static_cast<off_t>(i - begin), SEEK_CUR) >= 0, "cache sparse seek failed");
        first = i;
    }
    write_all(fd, bytes + first, size - first);
}
struct OwnedFd {
    int fd = -1;
    explicit OwnedFd(int value) : fd(value) {}
    ~OwnedFd() { if (fd >= 0) ::close(fd); }
    OwnedFd(const OwnedFd&) = delete;
    OwnedFd& operator=(const OwnedFd&) = delete;
};
void validate_output(const std::string& output) {
    require(std::filesystem::path(output).is_absolute() && output.find('\0') == std::string::npos &&
            !std::filesystem::exists(output), "output must be an unused absolute path");
    const auto canonical_output = std::filesystem::weakly_canonical(output).string();
    for (const std::string root : {"/opt/datasets", "/opt/module1_n", "/opt/module_1_multi"})
        require(canonical_output != root && !canonical_output.starts_with(root + "/"),
                "output must not be in an immutable input tree");
}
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
    J tail = nullptr;
    bool trade = false, topology = false, eligible = false;
};
bool insert_paths(std::set<std::string>& paths, const Source& s) {
    return paths.insert(s.path).second &&
        (s.tail.is_null() || paths.insert(s.tail.at("path").get<std::string>()).second);
}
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
    require(j.at("records").is_number_unsigned() && s.records > 0 && s.records <= 100'000'000 &&
            s.path.find('\0') == std::string::npos && (s.trade || s.topology), "invalid source bounds");
    if (j.contains("tail_v1")) {
        const auto& tail = j.at("tail_v1");
        require(tail.is_object() && tail.size() == 5 && tail.at("records").is_number_unsigned() &&
                tail.at("first_ms").is_number_unsigned() && tail.at("last_ms").is_number_unsigned(),
                "invalid tail descriptor: " + s.id);
        const std::string path = tail.at("path");
        const auto records = tail.at("records").get<std::uint64_t>();
        const auto first = tail.at("first_ms").get<std::int64_t>(), last = tail.at("last_ms").get<std::int64_t>();
        require(path.find('\0') == std::string::npos && std::filesystem::path(path).is_absolute() &&
                records > 0 && records <= 100'000'000 - s.records && first > 0 && first <= last &&
                last <= max_timestamp_ms && first % minute_ms == 0 && last % minute_ms == 0,
                "invalid tail bounds: " + s.id);
        check_digest(tail.at("sha256"));
        s.tail = tail;
    }
    require(!s.trade || s.quote == "USDT", "trade source must be USDT quoted");
    // Preserve source order, hashes and calendar checks, but remove both ends
    // of excluded markets from the graph used to score other instruments.
    s.eligible = grid::instrument_exclusion(s.venue, s.base, j.value("leveraged", false)).empty() &&
                 grid::instrument_exclusion(s.venue, s.quote).empty();
    s.topology = s.topology && s.eligible;
    check_digest(s.sha256); return s;
}

// A ticker can identify a different asset after a relisting. The exchange and
// ticker also identify its occurrences on either side of a topology market.
using Ticker = std::pair<std::string, std::string>;
using AssetHistory = std::vector<std::pair<std::int64_t, std::string>>;
using AssetCalendar = std::map<Ticker, AssetHistory>;
AssetCalendar asset_calendar(const J& plan, bool variable) {
    AssetCalendar result;
    if (!plan.contains("asset_identity_v1")) return result;
    const auto& rows = plan.at("asset_identity_v1");
    require(variable && rows.is_array() && !rows.empty() && rows.size() <= 100000,
            "invalid asset identity calendar");
    std::set<Ticker> traded, aliases;
    for (const auto& s : plan.at("sources")) {
        const std::string venue = s.at("venue"), base = s.at("base"), quote = s.at("quote");
        if (s.at("trade").get<bool>()) traded.emplace(venue, base);
        if (s.value("base_asset_id", base) != base) aliases.emplace(venue, base);
        if (s.value("quote_asset_id", quote) != quote) aliases.emplace(venue, quote);
    }
    std::pair<std::int64_t, Ticker> last;
    for (const auto& row : rows) {
        const Ticker key{row.at("venue"), row.at("ticker")};
        const std::string asset = row.at("asset_id");
        const auto at = row.at("at_ms").get<std::int64_t>();
        require(row.is_object() && row.size() == 4 && traded.contains(key) && !aliases.contains(key) &&
                row.at("at_ms").is_number_integer() && at > 0 && at <= max_timestamp_ms && at % minute_ms == 0 &&
                last < std::pair{at, key} && !asset.empty() && asset.size() <= 128 && asset != "USDT" &&
                asset.find_first_of("/ \t\r\n") == std::string::npos && asset.find('\0') == std::string::npos,
                "invalid or unbound asset identity");
        result[key].emplace_back(at, asset);
        last = {at, key};
    }
    return result;
}
const AssetHistory& history_for(const AssetCalendar& assets, const std::string& venue, const std::string& ticker) {
    static const AssetHistory empty;
    const auto entry = assets.find({venue, ticker});
    return entry == assets.end() ? empty : entry->second;
}
const std::string& asset_at(const std::string& initial, const AssetHistory& history, std::int64_t at) {
    const auto next = std::upper_bound(history.begin(), history.end(), at,
        [](auto t, const auto& change) { return t < change.first; });
    return next == history.begin() ? initial : std::prev(next)->second;
}

struct UnitChange {
    std::int64_t before, at, old_units, new_units;
};
using Calendar = std::map<std::string, std::vector<UnitChange>>;
Calendar unit_changes(const J& plan, const std::vector<Source>& sources) {
    Calendar calendar;
    if (!plan.contains("token_units_v1")) return calendar;
    const auto& events = plan.at("token_units_v1");
    require(events.is_array() && !events.empty() && events.size() <= 100000, "invalid token unit calendar");
    std::map<std::string, std::string> hashes;
    for (const auto& source : sources) if (source.trade) hashes.emplace(source.id, source.sha256);
    std::pair<std::int64_t, std::string> last;
    for (const auto& row : events) {
        const auto id = row.at("id").get<std::string>();
        require(hashes.contains(id) && row.at("sha256") == hashes.at(id) &&
                row.at("url").get<std::string>().starts_with("https://"), "unbound token action");
        const auto positive = [&](const char* key) {
            const auto& item = row.at(key);
            require(item.is_number_integer() && item.get<std::int64_t>() > 0, "invalid token action field");
            return item.get<std::int64_t>();
        };
        const auto halt = positive("suspension_ms");
        UnitChange c{positive("before_ms"), positive("at_ms"), positive("old_units"), positive("new_units")};
        auto& changes = calendar[id];
        const auto previous = changes.empty() ? 0 : changes.back().at;
        require(c.before < c.at && halt <= c.at && halt > previous && c.before >= previous &&
                c.at % minute_ms == 0 && c.before % minute_ms == 0 && halt % minute_ms == 0 &&
                c.old_units != c.new_units && c.old_units <= 1000000000000LL && c.new_units <= 1000000000000LL &&
                last < std::pair{c.at, id}, "invalid or duplicate token action");
        last = {c.at, id};
        changes.push_back(c);
    }
    return calendar;
}

// Express a close in the units of the first observation for dimensionless
// comparisons only. The anchor used by the execution layer stays in native units.
double comparable_price(std::uint32_t bits, long double scale) {
    const auto value = static_cast<double>(std::bit_cast<float>(bits) * scale);
    require(std::isfinite(value) && value > 0, "token price scale out of range");
    return value;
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
    Feature observe(std::int64_t timestamp, std::uint32_t close_bits, long double scale) {
        if (last_hour_ != 0 && timestamp != last_hour_ + bar_ms_) reset();
        const auto close = comparable_price(close_bits, scale);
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
    std::int64_t previous_ms_ = 0, width_, horizon_;
    std::uint32_t last_bits_ = 0;
    double previous_price_ = 0;
    // Parallel sample variance (Chan). Dropping an expired group never
    // subtracts floating moments accumulated outside the selected window.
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
            if (old_changes_.empty() || old_changes_.back().start >= ms - horizon_) break;
            old_changes_.pop_back();
        }
        for (;;) {
            rotate();
            if (front_.empty() || front_.back().ms > ms - drawdown_window) break;
            front_.pop_back();
        }
    }
    Stats changes_in_window() const {
        return combine(old_changes_.empty() ? Stats{} : old_changes_.back().aggregate,
                       new_changes_.empty() ? Stats{} : new_changes_.back().aggregate);
    }
    double sigma(const Stats& changes) const {
        if (changes.n < 2) return 0;
        const auto var = changes.m2 / (changes.n - 1);
        return static_cast<double>(std::sqrt(var * (24 * feature_hour_ms / width_)));
    }
public:
    // Longer volatility windows may retain returns after the 30-day anchor
    // expires. Eligibility remains a separate test on the original features.
    double volatility_at(std::int64_t ms) {
        trim(ms);
        return sigma(changes_in_window());
    }
    explicit ObservedMoments(std::int64_t width, int days = 7)
        : width_(width), horizon_(days * 24 * feature_hour_ms) {}
    void close(std::int64_t ms, std::uint32_t bits, long double scale) {
        trim(ms);
        const auto price = comparable_price(bits, scale);
        if (previous_ms_ && previous_ms_ >= ms - horizon_) {
            const auto bars = (ms - previous_ms_) / width_;
            require(bars > 0, "observed bar order");
            const long double raw = std::log(static_cast<long double>(price) / previous_price_);
            const long double adjusted = raw / std::sqrt(static_cast<long double>(bars));
            Stats c{1, adjusted, 0, raw, std::abs(raw)};
            new_changes_.push_back({previous_ms_, c, combine(new_changes_.empty() ? Stats{} : new_changes_.back().aggregate, c)});
        }
        back_.push_back({ms, price, join(back_.empty() ? PriceSpan{} : back_.back().span, single(price))});
        previous_ms_ = ms; last_bits_ = bits; previous_price_ = price;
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
        const auto changes = changes_in_window();
        if (changes.n >= 2) {
            f.sigma7 = sigma(changes);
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
// The original unlabelled graph predates listing stops. Both explicit
// graphs share the same stop/resume policy and the same USDT trading set.
bool calendar_listings(const J& plan) {
    const bool usdt = plan.contains("usdt_listings_v1");
    const bool all = plan.contains("all_quote_listings_v1");
    require(!(usdt && all) && plan.contains("observation_delistings_v1") == (usdt || all) &&
            (!(usdt || all) || (plan.at(usdt ? "usdt_listings_v1" : "all_quote_listings_v1") == true &&
             plan.value("observed_bars_v1", false) && plan.contains("delistings_v1"))),
            "select one listing policy with observed bars and a delisting calendar");
    return usdt || all;
}
unsigned listing_days(const J& plan) {
    if (!plan.contains("listing_days_v1")) return 30;
    const auto& days = plan.at("listing_days_v1");
    require((plan.contains("usdt_listings_v1") || plan.contains("all_quote_listings_v1")) &&
            days.is_number_unsigned() && (days == 7 || days == 30 || days == 90),
            "listing_days_v1 requires 7, 30 or 90 days of observed listings");
    return days.get<unsigned>();
}
J bar_contract(unsigned minutes, bool observed, unsigned days) {
    if (observed) return {{"bar_minutes",minutes},{"observations","closed_nonempty_UTC_bars_last_observed_minute_close"},
        {"topology_days", days}, {"topology_window","completed_valid_candle_in_(decision-" + std::to_string(days) + "d,decision]"},
        {"sigma","two_or_more_observed_log_returns_with_both_ends_in_7d_scaled_by_sqrt_elapsed_bars"},
        {"trend","abs_sum_raw_log_returns_over_sum_absolute_raw_log_returns_7d"},
        {"drawdown","observed_closes_in_(decision-30d,decision]"},{"anchor","last_observed_close_for_ranking_only"}};
    return {{"bar_minutes", minutes}, {"topology_days", 30}, {"topology_window", "completed_valid_candle_in_(decision-30d,decision]"},
        {"sigma_returns", 7 * 1440 / minutes}, {"sigma_scale", "sample_std_log_returns_times_sqrt_bars_per_day"},
        {"trend", "abs_sum_log_returns_over_sum_absolute_log_returns"}, {"drawdown_closes", 30 * 1440 / minutes},
        {"anchor", "completed_UTC_bar_close_exact_float32_bits"}, {"missing_minute_resets_statistics", true}};
}
} // namespace

struct ObservedStream::Impl {
    ObservedMoments moments;
    std::int64_t width, last = 0;
    explicit Impl(std::int64_t w) : moments(w), width(w) {}
};
ObservedStream::ObservedStream(std::int64_t width) : impl_(std::make_unique<Impl>(width)) {
    require(width > 0 && width % minute_ms == 0, "invalid streaming feature interval");
}
ObservedStream::~ObservedStream() = default;
void ObservedStream::close(std::int64_t end_ms, std::uint32_t bits, long double scale) {
    require(end_ms > impl_->last && end_ms % impl_->width == 0, "unordered streaming feature bar");
    impl_->moments.close(end_ms, bits, scale); impl_->last = end_ms;
}
Feature ObservedStream::at(std::int64_t decision_ms) {
    require(decision_ms >= impl_->last, "streaming feature lookahead");
    return impl_->moments.at(decision_ms);
}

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
    const bool calendar_bound = calendar_listings(plan);
    const bool usdt = plan.contains("usdt_listings_v1");
    // Listing expiry affects E and P only. The ranking history keeps its own horizon.
    const auto days = listing_days(plan);
    const auto topology_window = days * 24 * feature_hour_ms;
    const auto width = minutes * minute_ms;
    const std::string output = plan.at("output_file");
    const std::string manifest_hash = plan.at("source_manifest_sha256"); check_digest(manifest_hash);
    const std::int64_t start = plan.at("start_ms"), end = plan.at("end_ms");
    require(start > 0 && start % width == 0 && end > start && end % width == 0 &&
            end <= max_timestamp_ms - std::max(drawdown_window, topology_window), "invalid hourly output interval");
    const auto frames = static_cast<std::uint64_t>((end - start) / width);
    require(frames <= max_frames, "too many hourly frames");
    const auto& inputs = plan.at("sources");
    const bool wide = variable && plan.contains("token_units_v1");
    const auto source_limit = wide ? wide_sources : max_sources;
    require(inputs.is_array() && !inputs.empty() && inputs.size() <= source_limit, "invalid source roster");
    require(digest_text(inputs.dump()) == manifest_hash, "source manifest SHA256 mismatch");
    auto identity = plan; identity.erase("output_file"); const auto plan_hash = digest_text(identity.dump());
    std::vector<Source> sources; std::map<std::string, std::size_t> trade_indexes;
    std::set<std::string> ids, paths; std::set<std::tuple<std::string, std::string, std::string>> markets;
    std::uint64_t total_source_records = 0;
    for (const auto& input : inputs) {
        auto source = source_from(input);
        require(!calendar_bound || input.at("topology") == true, "missing listing topology");
        require(!usdt || source.quote == "USDT", "USDT listing counts require USDT markets only");
        require(ids.insert(source.id).second && insert_paths(paths, source) &&
                markets.emplace(source.venue, source.base, source.quote).second, "duplicate source or market");
        if (source.trade) trade_indexes.emplace(source.id, 0);
        total_source_records += source.records;
        if (!source.tail.is_null()) total_source_records += source.tail.at("records").get<std::uint64_t>();
        require(total_source_records <= (wide ? 8'000'000'000ULL : 5'000'000'000ULL), "aggregate source record bound exceeded");
        sources.push_back(std::move(source));
    }
    require(!trade_indexes.empty() && trade_indexes.size() <= (wide ? wide_trade : max_trade), "invalid trade source count");
    auto calendar = unit_changes(plan, sources);
    // A relisting starts an independent price history. Unlike a unit conversion
    // there is no valid ratio between prices on opposite sides of the break.
    std::map<std::string, std::vector<std::int64_t>> relistings;
    if (plan.contains("ticker_resets_v1")) {
        const auto& rows = plan.at("ticker_resets_v1");
        require(variable && rows.is_array() && rows.size() <= 100000, "invalid ticker reset calendar");
        std::map<std::string, std::string> hashes;
        for (const auto& s : sources) if (s.trade) hashes.emplace(s.id, s.sha256);
        std::pair<std::int64_t, std::string> last;
        for (const auto& row : rows) {
            const auto id = row.at("id").get<std::string>();
            const auto& timestamp = row.at("at_ms");
            const auto at = timestamp.get<std::int64_t>();
            require(row.is_object() && row.size() == 3 && hashes.contains(id) && row.at("sha256") == hashes.at(id) &&
                    timestamp.is_number_integer() && at > 0 && at <= max_timestamp_ms && at % minute_ms == 0 &&
                    last < std::pair{at, id}, "invalid or unbound ticker reset");
            last = {at, id};
            relistings[id].push_back(at);
        }
    }
    // An announcement blocks new orders, but the listing remains observable
    // until its effective stop. A withdrawal (resume == stop) never removes it.
    // Each actual resumption already separates price histories below.
    using Pause = std::pair<std::int64_t, std::int64_t>;
    std::map<std::string, std::vector<Pause>> pauses;
    if (calendar_bound) {
        std::map<std::string, const Source*> markets_by_id;
        for (const auto& source : sources) markets_by_id.emplace(source.id, &source);
        const auto add_pause = [&](const J& event, bool trade) {
            const auto id = event.at("id").get<std::string>();
            const auto stop = event.at("stop_ms").get<std::int64_t>();
            const auto resume = event.at("resume_ms").get<std::int64_t>();
            auto& intervals = pauses[id];
            auto& resets = relistings[id];
            require(markets_by_id.contains(id) && markets_by_id.at(id)->trade == trade &&
                    event.at("sha256") == markets_by_id.at(id)->sha256 &&
                    event.at("stop_ms").is_number_integer() && event.at("resume_ms").is_number_integer() &&
                    stop > 0 && stop <= max_timestamp_ms && stop % minute_ms == 0 &&
                    (!resume || (resume >= stop && resume <= max_timestamp_ms && resume % minute_ms == 0)) &&
                    (intervals.empty() || intervals.back().second <= stop), "invalid or unbound USDT listing stop");
            if (resume > stop) {
                // Keep observation-only resets out of trading and GRIDWIN1 rule calendars.
                if (!trade) resets.push_back(resume);
                else require(std::binary_search(resets.begin(), resets.end(), resume), "unbound USDT listing resumption");
            }
            if (resume != stop) intervals.emplace_back(stop, resume ? resume : max_timestamp_ms);
        };
        for (bool trade : {true, false}) {
            const auto& events = trade ? plan.at("delistings_v1").at("events") : plan.at("observation_delistings_v1");
            require(events.is_array() && events.size() <= 100000, "invalid USDT listing calendar");
            for (const auto& event : events) add_pause(event, trade);
        }
    }
    require(frames * trade_indexes.size() <= (variable ? logical_limit : max_data_bytes) / wire_size,
            "feature cache exceeds logical data bound");
    const auto data_bytes = static_cast<std::size_t>(frames * trade_indexes.size() * wire_size);
    std::size_t next_index = 0;
    for (auto& [id, index] : trade_indexes) { (void)id; index = next_index++; }
    std::vector<std::string> trade_ids(trade_indexes.size()), trade_assets(trade_indexes.size());
    const auto identities = asset_calendar(plan, variable);
    struct Membership { std::size_t row, first, stop; };
    std::map<std::string, std::vector<Membership>> asset_trades;
    for (const auto& source : sources) if (source.trade) {
        const auto index = trade_indexes.at(source.id); trade_ids[index] = source.id; trade_assets[index] = source.base_asset;
        if (!source.eligible) continue;
        const auto* owner = &source.base_asset;
        std::size_t first = 0;
        for (const auto& [at, asset] : history_for(identities, source.venue, source.base)) {
            const auto stop = static_cast<std::size_t>((std::clamp(ceil_bar(at, width), start, end) - start) / width);
            if (first < stop) asset_trades[*owner].push_back({index, first, stop});
            first = stop;
            owner = &asset;
        }
        if (first < frames) asset_trades[*owner].push_back({index, first, static_cast<std::size_t>(frames)});
    }
    J metadata {{"schema", "grid-portfolio-selection-cache-v1"}, {"plan_sha256", plan_hash},
        {"instrument_policy_sha256", grid::instrument_policy_sha256()},
        {"source_manifest_sha256", manifest_hash}, {"start_ms", start}, {"end_ms", end},
        {"frame_count", frames}, {"sources", inputs}, {"trade_source_ids", trade_ids},
        {"trade_asset_ids", trade_assets}, {"feature_contract", contract()}};
    if (plan.contains("token_units_v1")) metadata["token_units_v1"] = plan.at("token_units_v1");
    if (plan.contains("ticker_resets_v1")) metadata["ticker_resets_v1"] = plan.at("ticker_resets_v1");
    if (calendar_bound) {
        metadata[usdt ? "usdt_listings_v1" : "all_quote_listings_v1"] = true;
        if (plan.contains("listing_days_v1")) metadata["listing_days_v1"] = days;
        metadata["delistings_v1"] = plan.at("delistings_v1");
        metadata["observation_delistings_v1"] = plan.at("observation_delistings_v1");
    }
    if (!identities.empty()) metadata["asset_identity_v1"] = plan.at("asset_identity_v1");
    if (variable) {
        metadata["schema"] = "grid-portfolio-selection-cache-v2";
        metadata["bar_minutes"] = minutes;
        metadata["feature_contract"] = bar_contract(minutes, observed, days);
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
    validate_output(output);
    require(!paths.contains(output) && !paths.contains(output + ".partial"), "output aliases source");
    const std::string temporary = output + ".partial";
    OwnedFd fd(::open(temporary.c_str(), O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC | O_NOFOLLOW, 0600));
    require(fd.fd >= 0, "cannot exclusively create partial output");
    std::vector<std::byte> data(data_bytes);
    std::map<std::string, std::vector<Event>> events;
    const std::map<std::string, std::size_t> venue_index {{"bingx", 0}, {"bitfinex", 1}, {"gate", 2},
        {"htx", 3}, {"kucoin", 4}, {"okx", 5}, {"xt", 6}};
    std::size_t event_count = 0;
    std::uint64_t invalid_topology = 0, scanned_records = 0;
    std::vector<std::pair<std::string, struct stat>> source_identities;
    source_identities.reserve(paths.size());
    const auto scan_begin = Clock::now();
    for (const auto& source : sources) {
        const auto source_trade = trade_indexes.find(source.id);
        const auto& base_ids = history_for(identities, source.venue, source.base);
        const auto& quote_ids = history_for(identities, source.venue, source.quote);
        const auto halted = pauses.find(source.id);
        auto add_interval = [&](std::int64_t first, std::int64_t last, std::int64_t until = max_timestamp_ms) {
            if (!source.topology || first == 0) return;
            // first is a minute close, so the first observation in the new
            // epoch must be strictly later than the resumption timestamp.
            if (halted != pauses.end()) {
                const auto& periods = halted->second;
                const auto p = std::lower_bound(periods.begin(), periods.end(), first,
                    [](const Pause& x, auto t) { return x.second < t; });
                if (p != periods.end()) until = std::min(until, p->first);
            }
            const auto begin = std::max(start, ceil_bar(first, width));
            const auto stop = std::min(end, ceil_bar(std::min(until, last + topology_window), width));
            if (begin >= stop) return;
            const auto first_frame = static_cast<std::size_t>((begin - start) / width);
            const auto last_frame = static_cast<std::size_t>((stop - start) / width);
            // An interval starts at the close of its first observed minute.
            const std::set<std::string> assets {asset_at(source.base_asset, base_ids, first - minute_ms),
                                                asset_at(source.quote_asset, quote_ids, first - minute_ms)};
            for (const auto& asset : assets) if (asset_trades.contains(asset)) {
                require(event_count <= max_events - 2, "topology event bound exceeded"); event_count += 2;
                events[asset].push_back({first_frame, venue_index.at(source.venue), 1});
                events[asset].push_back({last_frame, venue_index.at(source.venue), -1});
            }
        };
        Moments moments(minutes);
        ObservedMoments sparse(width);
        std::int64_t next_frame = start, pending_end = 0;
        std::uint32_t pending_close = 0;
        const auto& changes = calendar[source.id];
        auto change = changes.begin();
        std::int64_t previous_bar = 0;
        long double scale = 1, pending_scale = 1;
        const auto write_until = [&](std::int64_t upper) {
            while (next_frame < upper) {
                const auto frame = static_cast<std::size_t>((next_frame-start)/width);
                encode(data.data() + (source_trade->second*frames+frame)*wire_size, sparse.at(next_frame));
                next_frame += width;
            }
        };
        const auto finish_observed_bar = [&] {
            if (!pending_end || pending_end < start-drawdown_window || pending_end >= end) return;
            write_until(pending_end);
            sparse.close(pending_end, pending_close, pending_scale);
        };
        std::int64_t interval_first = 0, interval_last = 0, hour_start = -1, minute_previous = 0;
        unsigned hour_count = 0; bool hour_complete = false;
        const auto& listing_resets = relistings[source.id];
        auto resets = listing_resets;
        for (const auto* side : {&base_ids, &quote_ids})
            for (const auto& change_id : *side) resets.push_back(change_id.first);
        std::sort(resets.begin(), resets.end());
        resets.erase(std::unique(resets.begin(), resets.end()), resets.end());
        auto reset = resets.begin();
        const auto reset_through = [&](std::int64_t through) {
            while (reset != resets.end() && *reset <= through) {
                const auto at = *reset++;
                add_interval(interval_first, interval_last, at);
                interval_first = interval_last = 0;
                if (!source.trade || !source.eligible) continue;
                if (observed) {
                    if (pending_end < at) finish_observed_bar();
                    write_until(std::min(at, end));
                    pending_end = 0;
                    sparse = ObservedMoments(width);
                } else {
                    moments.reset();
                    hour_start = -1;
                }
                scale = 1;
            }
        };
        const auto observe = [&](const Bar& bar) {
            if (reset != resets.end() && bar.timestamp >= *reset) reset_through(bar.timestamp);
            if (change != changes.end()) {
                if (bar.timestamp >= change->at) {
                    require(bar.timestamp == change->at && previous_bar == change->before,
                            "token action boundary mismatch: " + source.id);
                    scale = scale * change->new_units / change->old_units;
                    ++change;
                }
                previous_bar = bar.timestamp;
            }
            const auto completed = bar.timestamp + minute_ms;
            if (completed > end) return; // Hash/validate the tail, never expose future observations.
            if (source.topology) {
                if (interval_first == 0) interval_first = completed;
                else if (completed - interval_last > topology_window) {
                    add_interval(interval_first, interval_last); interval_first = completed;
                }
                interval_last = completed;
            }
            if (!source.eligible || source_trade == trade_indexes.end()) return;
            const auto this_hour = (bar.timestamp / width) * width;
            if (observed) {
                if (pending_end != this_hour + width) finish_observed_bar();
                pending_end = this_hour + width; pending_close = bar.prices[3].bits; pending_scale = scale;
                return;
            }
            if (this_hour != hour_start) {
                if (hour_start >= 0 && (!hour_complete || this_hour != hour_start + width)) moments.reset();
                hour_start = this_hour; hour_count = 0; hour_complete = bar.timestamp == hour_start;
            } else if (bar.timestamp != minute_previous + minute_ms) hour_complete = false;
            minute_previous = bar.timestamp; ++hour_count;
            if (completed == hour_start + width) {
                hour_complete = hour_complete && hour_count == minutes;
                if (!hour_complete) { moments.reset(); return; }
                const auto feature = moments.observe(completed, bar.prices[3].bits, scale);
                if (completed >= start && completed < end && (reset == resets.end() || completed < *reset)) {
                    const auto frame = static_cast<std::size_t>((completed - start) / width);
                    encode(data.data() + (source_trade->second * static_cast<std::size_t>(frames) + frame) * wire_size, feature);
                }
            }
        };
        // Only the byte stream changes at the join. A bar in progress, the
        // rolling windows, topology and calendar cursors all span both files.
        const auto scan = [&](const std::string& path, const std::string& digest,
                              std::uint64_t records, bool tail) {
            struct stat initial {};
            require(::lstat(path.c_str(), &initial) == 0 && S_ISREG(initial.st_mode),
                    "source must be a regular nonsymlink file");
            source_identities.emplace_back(path, initial);
            RawReader reader(path, digest);
            require(reader.total_records() == records, "source record count mismatch: " + source.id);
            Bar bar;
            while (reader.next(bar)) observe(bar);
            const auto& stats = reader.stats();
            require(stats.complete && stats.records == records, "incomplete source verification");
            if (tail || source.trade) require(stats.rejected == 0, "invalid source records: " + source.id);
            else invalid_topology += stats.rejected;
            scanned_records += stats.records;
            if (tail) require(stats.first_ms == source.tail.at("first_ms").get<std::int64_t>() &&
                              stats.last_ms == source.tail.at("last_ms").get<std::int64_t>(),
                              "tail timestamps differ from manifest: " + source.id);
            else if (!source.tail.is_null())
                require(stats.last_ms && *stats.last_ms < source.tail.at("first_ms").get<std::int64_t>(),
                        "tail overlaps source: " + source.id);
            return stats.first_ms;
        };
        const auto first_ms = scan(source.path, source.sha256, source.records, false);
        if (!source.tail.is_null())
            scan(source.tail.at("path"), source.tail.at("sha256"), source.tail.at("records"), true);
        if (reset != resets.end()) reset_through(end);
        require(change == changes.end(), "missing token action boundary: " + source.id);
        if (source.eligible && observed && source_trade != trade_indexes.end()) {
            finish_observed_bar(); write_until(end);
        }
        if (source.trade) for (const auto& change_id : base_ids) {
            require(first_ms && (change_id.first <= *first_ms ||
                    std::binary_search(listing_resets.begin(), listing_resets.end(), change_id.first)),
                    "asset identity changed outside a listing boundary: " + source.id);
        }
        add_interval(interval_first, interval_last);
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
                require(count >= 0 && count <= static_cast<int>(source_limit), "invalid topology count");
                if (count > 0) ++E;
                P += static_cast<std::uint32_t>(count);
            }
            for (const auto& [row, first, stop] : trade_rows) {
                if (frame < first || frame >= stop) continue;
                auto* bytes = data.data() + (row * static_cast<std::size_t>(frames) + frame) * wire_size;
                put(bytes, E, 4); put(bytes + 4, P, 4);
            }
        }
    }
    const auto topology_seconds = elapsed(topology_begin);
    const auto publication_begin = Clock::now();
    for (const auto& [path, initial] : source_identities) {
        struct stat current {};
        require(::lstat(path.c_str(), &current) == 0 && same_identity(initial, current),
                "source changed during cache preparation: " + path);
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
            write_sparse(out, buf, length);
            require(EVP_DigestUpdate(hash.get(), buf, length) == 1, "cache digest failed");
        };
        append(header.data(), header.size()); append(encoded.data(), encoded.size());
        for (std::size_t row = 0; row < trade_ids.size(); ++row)
            append(data.data() + (row * frames + first) * wire_size, count * wire_size);
        require(::ftruncate(out, static_cast<off_t>(size)) == 0, "cannot finalize sparse cache size");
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
    if (calendar_bound) receipt[usdt ? "usdt_listings_v1" : "all_quote_listings_v1"] = true;
    if (plan.contains("listing_days_v1")) receipt["listing_days_v1"] = days;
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
    std::vector<J> tails;
    std::vector<bool> eligible;
    std::vector<AssetHistory> identities;
    std::map<std::string, std::size_t> indexes;
    explicit Impl(std::string input) : path(std::move(input)), fd(::open(path.c_str(), O_RDONLY | O_CLOEXEC | O_NOFOLLOW)) {}
    ~Impl() { if (mapped != MAP_FAILED) ::munmap(mapped, bytes); }
};
FeatureReader::FeatureReader(const J& descriptor, unsigned audit_threads) {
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
    // Independent, read-only parts. Check every full SHA-256 in parallel,
    // but consume in manifest order for all chronological checks.
    const auto width = std::clamp(audit_threads, 1U, 4U);
    std::vector<std::future<std::unique_ptr<FeatureReader>>> pending;
    std::size_t frames = 0;
    for (std::size_t i = 0; i < files.size(); ++i) {
        if (i % width == 0) {
            pending.clear();
            for (auto j = i + 1; j < std::min(i + width, files.size()); ++j)
                pending.push_back(std::async(std::launch::async, open, std::cref(files.at(j))));
        }
        auto part = i % width ? pending[i % width - 1].get() : open(files.at(i));
        const auto& meta = part->metadata();
        require(meta.at("schema") == "grid-portfolio-selection-cache-v2", "expected cadence feature part");
        if (parts_.empty()) coverage_ = meta;
        else require(meta.at("start_ms") == coverage_.at("end_ms") &&
                meta.at("plan_sha256") == coverage_.at("plan_sha256") &&
                meta.at("source_manifest_sha256") == coverage_.at("source_manifest_sha256") &&
                meta.at("trade_source_ids") == coverage_.at("trade_source_ids") &&
                meta.at("trade_asset_ids") == coverage_.at("trade_asset_ids") &&
                meta.contains("usdt_listings_v1") == coverage_.contains("usdt_listings_v1") &&
                meta.contains("all_quote_listings_v1") == coverage_.contains("all_quote_listings_v1") &&
                meta.contains("listing_days_v1") == coverage_.contains("listing_days_v1") &&
                (!meta.contains("observation_delistings_v1") || (meta.at("delistings_v1") == coverage_.at("delistings_v1") &&
                 meta.at("observation_delistings_v1") == coverage_.at("observation_delistings_v1"))) &&
                meta.contains("token_units_v1") == coverage_.contains("token_units_v1") &&
                (!meta.contains("token_units_v1") || meta.at("token_units_v1") == coverage_.at("token_units_v1")) &&
                meta.contains("ticker_resets_v1") == coverage_.contains("ticker_resets_v1") &&
                (!meta.contains("ticker_resets_v1") || meta.at("ticker_resets_v1") == coverage_.at("ticker_resets_v1")) &&
                meta.contains("asset_identity_v1") == coverage_.contains("asset_identity_v1") &&
                (!meta.contains("asset_identity_v1") || meta.at("asset_identity_v1") == coverage_.at("asset_identity_v1")) &&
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
            trade_count <= wide_trade && p.frames * trade_count <= part_limit / wire_size, "invalid cache dimensions");
    p.data_offset = header_size + metadata_bytes;
    require(p.data_offset + p.frames * trade_count * wire_size == p.bytes, "cache size mismatch");
    p.metadata = J::parse(reinterpret_cast<const char*>(data + header_size),
                         reinterpret_cast<const char*>(data + p.data_offset));
    const bool variable = p.metadata.at("schema") == "grid-portfolio-selection-cache-v2";
    require((variable || p.metadata.at("schema") == "grid-portfolio-selection-cache-v1") &&
            p.metadata.at("plan_sha256") == expected_plan_sha256, "cache plan identity mismatch");
    require(variable ? (p.bytes <= part_limit && p.metadata.contains("bar_minutes") &&
            p.metadata.at("feature_contract") == bar_contract(bar_minutes(p.metadata), p.metadata.value("observed_bars_v1",false),
                                                              listing_days(p.metadata))) :
            (!p.metadata.contains("observed_bars_v1") && !p.metadata.contains("bar_minutes") &&
             !p.metadata.contains("listing_days_v1") && p.frames * trade_count <= max_data_bytes / wire_size),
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
    const bool calendar_bound = calendar_listings(p.metadata);
    require(p.metadata.at("sources").size() <= wide_sources, "cached source roster too large");
    for (const auto& input : p.metadata.at("sources")) {
        auto source = source_from(input); const auto id = source.id;
        require(!calendar_bound || (input.at("topology") == true &&
                (!p.metadata.contains("usdt_listings_v1") || source.quote == "USDT")),
                "invalid cached listing market");
        require(insert_paths(paths, source) && markets.emplace(source.venue, source.base, source.quote).second,
                "duplicate cached source path or market");
        if (source.trade) ++declared_trades;
        require(sources.emplace(id, std::move(source)).second, "duplicate cached source");
    }
    require(declared_trades == trade_count, "cached trade roster differs from sources");
    // Old files remain readable only when none of their inputs could have
    // inflated another asset's topology under the previous policy.
    if (p.metadata.contains("instrument_policy_sha256") ||
        std::any_of(sources.begin(), sources.end(), [](const auto& pair) { return !pair.second.eligible; }))
        require(p.metadata.value("instrument_policy_sha256", "") == grid::instrument_policy_sha256(),
                "instrument policy mismatch: rebuild selection features");
    const auto identities = asset_calendar(p.metadata, variable);
    for (std::size_t i = 0; i < p.ids.size(); ++i) {
        require(p.indexes.emplace(p.ids[i], i).second && sources.contains(p.ids[i]), "invalid cached trade source");
        const auto& source = sources.at(p.ids[i]); require(source.trade, "nontrade source in trade cache");
        p.eligible.push_back(source.eligible);
        p.assets.push_back(source.base_asset); p.hashes.push_back(source.sha256);
        p.tails.push_back(source.tail);
        if (!identities.empty()) p.identities.push_back(history_for(identities, source.venue, source.base));
    }
    if (p.metadata.contains("trade_asset_ids")) require(p.metadata.at("trade_asset_ids") == p.assets, "cached asset identity mismatch");
}
FeatureReader::~FeatureReader() = default;
std::size_t FeatureReader::source_index(const std::string& id, const std::string& expected_source_sha256,
                                        const J& expected_tail) const {
    if (!parts_.empty()) return parts_.front()->source_index(id, expected_source_sha256, expected_tail);
    const auto found = impl_->indexes.find(id);
    require(found != impl_->indexes.end(), "trade source missing from cache: " + id);
    require(impl_->hashes[found->second] == expected_source_sha256, "trade source SHA256 differs from cache: " + id);
    require(impl_->tails[found->second] == expected_tail, "trade source tail differs from cache: " + id);
    return found->second;
}
const std::string& FeatureReader::asset_id(std::size_t index) const {
    if (!parts_.empty()) return parts_.front()->asset_id(index);
    require(index < impl_->assets.size(), "invalid source index"); return impl_->assets[index];
}
const std::string& FeatureReader::asset_id(std::size_t index, std::int64_t decision_ms) const {
    if (!parts_.empty()) return parts_.front()->asset_id(index, decision_ms);
    const auto& initial = asset_id(index);
    return impl_->identities.empty() ? initial : asset_at(initial, impl_->identities[index], decision_ms);
}
Feature FeatureReader::basic_lookup(std::size_t index, std::int64_t decision_ms) const {
    if (!parts_.empty()) {
        const auto it = std::upper_bound(starts_.begin(), starts_.end(), decision_ms);
        if (it == starts_.begin()) return {};
        return parts_[static_cast<std::size_t>(it - starts_.begin() - 1)]->basic_lookup(index, decision_ms);
    }
    const auto& p = *impl_; require(index < p.ids.size(), "invalid source index");
    if (!p.eligible[index] || decision_ms < p.start || decision_ms >= p.end) return {};
    const auto frame = static_cast<std::size_t>((decision_ms - p.start) / p.width);
    const auto* bytes = static_cast<const std::byte*>(p.mapped) + p.data_offset + (index * p.frames + frame) * wire_size;
    return decode_feature(bytes, p.start + static_cast<std::int64_t>(frame) * p.width);
}
const nlohmann::json& FeatureReader::metadata() const { return parts_.empty() ? impl_->metadata : coverage_; }
struct FeatureReader::WindowCache {
    std::string path;
    OwnedFd file{-1};
    struct stat initial {};
    void* mapping = MAP_FAILED;
    std::size_t bytes = 0, observations = 0;
    ~WindowCache() { if (mapping != MAP_FAILED) ::munmap(mapping, bytes); }
    const std::byte* data() const { return static_cast<const std::byte*>(mapping); }
};

void FeatureReader::verify_unchanged() const {
    if (windows_) {
        struct stat actual {}, named {};
        require(::fstat(windows_->file.fd, &actual) == 0 && ::lstat(windows_->path.c_str(), &named) == 0 &&
                same_identity(windows_->initial, actual) && same_identity(windows_->initial, named),
                "window cache changed during use");
    }
    if (!parts_.empty()) { for (const auto& part : parts_) part->verify_unchanged(); return; }
    struct stat current {}, named {};
    require(::fstat(impl_->fd.fd, &current) == 0 && ::lstat(impl_->path.c_str(), &named) == 0 &&
            same_identity(impl_->initial, current) && same_identity(impl_->initial, named), "cache changed during use");
}

#include "sweep_abn.inc"
} // namespace grid::sweep::selection
