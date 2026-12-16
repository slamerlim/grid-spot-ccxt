#include "sweep.hpp"
#include "sweep_units.hpp"
#include "sweep_selection_features.hpp"
#include "portfolio_peer.hpp"
#include "history.hpp"
#include <json.hpp>

#include <algorithm>
#include <array>
#include <atomic>
#include <bit>
#include <chrono>
#include <cmath>
#include <charconv>
#include <condition_variable>
#include <csignal>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <functional>
#include <iomanip>
#include <iostream>
#include <limits>
#include <map>
#include <mutex>
#include <openssl/sha.h>
#include <optional>
#include <queue>
#include <set>
#include <sstream>
#include <string_view>
#include <thread>
#include <tuple>
#include <fcntl.h>
#include <sys/file.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <unistd.h>

namespace grid::sweep {
namespace {
using J = nlohmann::json;
using Clock = std::chrono::steady_clock;
using units::Integer;
using units::Scale;
namespace fs = std::filesystem;
constexpr std::uint32_t last_float = 0x7f7fffffU;
constexpr std::size_t default_source_buffer_records = 4096;
constexpr std::size_t trace_limit = 100000;
constexpr std::size_t maximum_plan_bytes = 64U * 1024U * 1024U;
volatile std::sig_atomic_t interrupted = 0;
void signal_stop(int) { interrupted = 1; }

void require(bool condition, std::string_view message) { if (!condition) throw Error(std::string(message)); }
std::string hex(const unsigned char* bytes, std::size_t count) {
    static constexpr char digits[] = "0123456789abcdef";
    std::string out(count * 2, '0');
    for (std::size_t i = 0; i < count; ++i) {
        out[i * 2] = digits[bytes[i] >> 4U]; out[i * 2 + 1] = digits[bytes[i] & 15U];
    }
    return out;
}
std::string sha(const std::string& text) {
    std::array<unsigned char, SHA256_DIGEST_LENGTH> result {};
    require(SHA256(reinterpret_cast<const unsigned char*>(text.data()), text.size(), result.data()) != nullptr,
            "SHA256 failed");
    return hex(result.data(), result.size());
}
using Digest = std::array<unsigned char, SHA256_DIGEST_LENGTH>;
void chain(Digest& digest, std::string& payload) {
    // The caller reserves the first digest.size() bytes in its reusable trade
    // buffer. Replacing only that prefix preserves SHA256(digest || JSON) while
    // feeding the contiguous bytes through one provider update per chain.
    std::memcpy(payload.data(), digest.data(), digest.size());
    // Bind SHA256 once: repeating EVP_sha256() here makes OpenSSL fetch the
    // provider under shared locks on every trade. A null type reuses the bound
    // implementation after Final_ex without resetting/freeing its context.
    thread_local const auto context = [] {
        auto initialized = std::unique_ptr<EVP_MD_CTX, decltype(&EVP_MD_CTX_free)>(EVP_MD_CTX_new(), EVP_MD_CTX_free);
        require(initialized && EVP_DigestInit_ex(initialized.get(), EVP_sha256(), nullptr) == 1,
                "trade hash initialization failed");
        return initialized;
    }();
    unsigned length = 0;
    require(EVP_DigestInit_ex(context.get(), nullptr, nullptr) == 1 &&
            EVP_DigestUpdate(context.get(), payload.data(), payload.size()) == 1 &&
            EVP_DigestFinal_ex(context.get(), digest.data(), &length) == 1 && length == digest.size(), "trade hash failed");
}
Digest parse_digest(const std::string& value) {
    require(value.size() == 64, "invalid SHA256");
    Digest result {};
    const auto digit = [](char c) -> unsigned {
        if (c >= '0' && c <= '9') return static_cast<unsigned>(c - '0');
        if (c >= 'a' && c <= 'f') return static_cast<unsigned>(c - 'a' + 10);
        throw Error("SHA256 must be lowercase hexadecimal");
    };
    for (std::size_t i = 0; i < result.size(); ++i)
        result[i] = static_cast<unsigned char>((digit(value[i * 2]) << 4U) | digit(value[i * 2 + 1]));
    return result;
}
struct File {
    int fd = -1;
    explicit File(int value = -1) : fd(value) {}
    File(const File&) = delete;
    File& operator=(const File&) = delete;
    ~File() { if (fd >= 0) ::close(fd); }
};
void write_all(int fd, std::string_view value) {
    while (!value.empty()) {
        const auto count = ::write(fd, value.data(), value.size());
        if (count < 0 && errno == EINTR) continue;
        if (count <= 0) throw Error("research output write failed: " + std::string(std::strerror(errno)));
        value.remove_prefix(static_cast<std::size_t>(count));
    }
}
void sync_directory(const fs::path& path) {
    File file(::open(path.c_str(), O_RDONLY | O_DIRECTORY | O_CLOEXEC));
    require(file.fd >= 0 && ::fsync(file.fd) == 0, "directory synchronization failed");
}
void atomic_json(const fs::path& path, const J& value, bool durable = true) {
    const fs::path temp = path.string() + ".tmp";
    File file(::open(temp.c_str(), O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC | O_NOFOLLOW, 0600));
    require(file.fd >= 0, "cannot create atomic research output");
    write_all(file.fd, value.dump() + "\n");
    if (durable) require(::fsync(file.fd) == 0, "research output fsync failed");
    require(::rename(temp.c_str(), path.c_str()) == 0, "research output rename failed");
    if (durable) sync_directory(path.parent_path());
}
J read_json(const fs::path& path, std::uintmax_t cap = maximum_plan_bytes) {
    require(fs::is_regular_file(path) && fs::file_size(path) <= cap, "missing or oversized JSON input");
    std::ifstream input(path); require(bool(input), "cannot read JSON input");
    return J::parse(input);
}
Rational read_number(const J& value) {
    require(value.is_string(), "exact research values must be decimal strings");
    return Rational(value.get<std::string>());
}
// Checkpoint ratios may be wider than the public 96-digit decimal-input bound.
// Decode bounded integer chunks through the same exact arithmetic, never a float.
Rational checkpoint_number(const J& value) {
    const auto text = value.get<std::string>();
    require(text.size() <= 16384, "checkpoint number too large");
    const auto slash = text.find('/');
    if (slash == std::string::npos) return Rational(text);
    std::int64_t native_numerator = 0, native_denominator = 0;
    const auto n = std::from_chars(text.data(), text.data() + slash, native_numerator);
    const auto d = std::from_chars(text.data() + slash + 1, text.data() + text.size(), native_denominator);
    if (n.ec == std::errc{} && n.ptr == text.data() + slash && d.ec == std::errc{} &&
            d.ptr == text.data() + text.size() && native_denominator > 0)
        return Rational(native_numerator) / Rational(native_denominator);
    const auto integer = [](std::string_view part) {
        bool negative = false;
        if (!part.empty() && part.front() == '-') { negative = true; part.remove_prefix(1); }
        require(!part.empty(), "invalid checkpoint integer");
        Rational number;
        while (!part.empty()) {
            const auto count = std::min<std::size_t>(18, part.size());
            std::int64_t chunk = 0;
            const auto parsed = std::from_chars(part.data(), part.data() + count, chunk);
            require(parsed.ec == std::errc{} && parsed.ptr == part.data() + count && chunk >= 0 &&
                    part.front() >= '0' && part.front() <= '9', "invalid checkpoint integer");
            number = number * Rational(10).power(static_cast<unsigned>(count)) + Rational(chunk);
            part.remove_prefix(count);
        }
        return negative ? Rational() - number : number;
    };
    const auto denominator = integer(std::string_view(text).substr(slash + 1));
    require(denominator.sign() > 0, "invalid checkpoint denominator");
    return integer(std::string_view(text).substr(0, slash)) / denominator;
}
std::string number(const Rational& value) { return units::render_ratio(value); }
bool same_identity(const struct stat& a, const struct stat& b) {
    return a.st_dev == b.st_dev && a.st_ino == b.st_ino && a.st_size == b.st_size &&
        a.st_mtim.tv_sec == b.st_mtim.tv_sec && a.st_mtim.tv_nsec == b.st_mtim.tv_nsec &&
        a.st_ctim.tv_sec == b.st_ctim.tv_sec && a.st_ctim.tv_nsec == b.st_ctim.tv_nsec;
}

struct Rules {
    bool significant = false;
    unsigned digits = 0, max_decimals = 0;
    Rational price_tick, amount_tick, min_amount, min_cost;
    Rational significant_divisor{1};
    const std::vector<Rational>* decimal_powers = nullptr;
    Integer minimum_lots{1};
    explicit Rules(const J& j)
        : amount_tick(read_number(j.at("amount_tick"))), min_amount(read_number(j.at("min_amount"))),
          min_cost(read_number(j.at("min_cost"))) {
        const auto mode = j.at("price_mode").get<std::string>();
        require(mode == "tick" || mode == "significant", "unsupported price precision mode");
        significant = mode == "significant";
        if (significant) {
            digits = j.at("price_digits").get<unsigned>();
            max_decimals = j.at("max_price_decimals").get<unsigned>();
            require(digits > 0 && digits <= 18 && max_decimals <= 18, "invalid significant precision");
            price_tick = Rational("1e-" + std::to_string(max_decimals));
            static const auto powers = [] {
                std::vector<Rational> result; result.reserve(1026);
                auto value = Rational(1) / Rational(10).power(512);
                for (unsigned exponent = 0; exponent < 1026; ++exponent) {
                    result.push_back(value); (void)result.back().ratio(); value = value * Rational(10);
                }
                return result;
            }();
            decimal_powers = &powers;
            significant_divisor = Rational(10).power(digits - 1); (void)significant_divisor.ratio();
        } else price_tick = read_number(j.at("price_tick"));
        require(price_tick.sign() > 0 && amount_tick.sign() > 0 &&
                min_amount.sign() >= 0 && min_cost.sign() >= 0, "invalid market minima or increments");
        // These shared constants must not lazily mutate from worker threads.
        (void)price_tick.ratio(); (void)amount_tick.ratio();
        (void)min_amount.ratio(); (void)min_cost.ratio();
        minimum_lots = Integer::from_rational_integer(max(amount_tick, min_amount).rounded(amount_tick, true) / amount_tick);
    }
    Rational round(const Rational& value, bool up = false) const {
        require(value.sign() > 0, "positive price required");
        if (!significant) return value.rounded(price_tick, up);
        const auto upper = std::upper_bound(decimal_powers->begin(), decimal_powers->end(), value);
        require(upper != decimal_powers->begin() && upper != decimal_powers->end(), "price exponent outside research bound");
        const Rational quantum = max(price_tick, *std::prev(upper) / significant_divisor);
        return value.rounded(quantum, up);
    }
    Integer minimum(const Integer& cost_per_lot, const Integer& minimum_cost_units) const {
        require(cost_per_lot.sign() > 0, "positive minimum lot cost required");
        auto lots = minimum_lots;
        if (minimum_cost_units.sign() > 0) {
            const auto cost_lots = Integer::ceil_div_positive(minimum_cost_units, cost_per_lot);
            if (cost_lots > lots) lots = cost_lots;
        }
        require(lots * cost_per_lot >= minimum_cost_units && lots >= minimum_lots && lots.sign() > 0,
                "minimum lot calculation failed");
        const auto previous = lots - Integer(1);
        require(previous.sign() <= 0 || previous < minimum_lots || previous * cost_per_lot < minimum_cost_units,
                "minimum lot is not minimal");
        return lots;
    }
};
struct Source {
    std::string id, venue, symbol, path, sha256, encoded_id, encoded_venue, encoded_symbol;
    std::uint64_t records = 0;
    std::int64_t first_ms = 0, last_ms = 0;
    std::size_t venue_index = 0;
    std::uint32_t render_group = 0;
    struct stat identity {};
    Rules rules;
    unsigned dyadic_places = 0;
    Scale money_scale;
    Scale quantity_scale;
    Integer quantity_coefficient{1}, minimum_cost_units;
    std::unique_ptr<units::Float32Coefficient> price_coefficient;
    Integer to_total{1}, to_venue{1};
    std::uint32_t order_cutoff(const Rational& price, bool buy) const {
        return units::strict_float32_cutoff(price, buy);
    }
    bool shared_mark_scale = false;
    void add_mark_change(const Integer& change, Integer& total_value, Integer& venue_value) const {
        const auto venue_change = change * to_venue;
        venue_value += venue_change;
        if (shared_mark_scale) total_value += venue_change;
        else total_value += change * to_total;
    }
    std::array<const std::vector<units::PreparedProduct>*, 20> grid_products {};
    explicit Source(const J& j) : id(j.at("id")), venue(j.at("venue")), symbol(j.at("symbol")),
        path(j.at("path")), sha256(j.at("sha256")), records(j.at("records")),
        first_ms(j.at("first_ms")), last_ms(j.at("last_ms")), rules(j.at("rules")) {
        require(!id.empty() && id.size() <= 256 && symbol.size() <= 128 && symbol.ends_with("/USDT") &&
                symbol.find(':') == std::string::npos, "only explicitly scoped spot USDT sources are admitted");
        static const std::set<std::string> venues {"okx", "htx", "gate", "xt", "bingx", "kucoin", "bitfinex"};
        require(venues.contains(venue), "unsupported research venue");
        (void)parse_digest(sha256);
        require(records > 0 && records <= static_cast<std::uint64_t>(std::numeric_limits<off_t>::max()) / record_bytes,
                "invalid source record count");
        require(first_ms > 0 && last_ms >= first_ms && first_ms % minute_ms == 0 && last_ms % minute_ms == 0,
                "invalid declared source timestamps");
        require(fs::path(path).is_absolute(), "absolute source paths required");
        encoded_id = J(id).dump(); encoded_venue = J(venue).dump(); encoded_symbol = J(symbol).dump();
    }
    void check_identity() const {
        struct stat current {};
        require(::stat(path.c_str(), &current) == 0 && same_identity(identity, current), "source changed: " + id);
    }
};

struct Audit {
    std::uint64_t bytes = 0, rows = 0, gaps = 0, missing_minutes = 0;
};
struct BatchAudit {
    Audit audit;
    std::string sources_sha256;
    std::vector<struct stat> identities;
    std::vector<unsigned> dyadic_places;
};
Audit audit_source(Source& source, bool initial) {
    File file(::open(source.path.c_str(), O_RDONLY | O_CLOEXEC | O_NOFOLLOW));
    require(file.fd >= 0, "cannot open source: " + source.id);
    struct stat before {}, after {};
    require(::fstat(file.fd, &before) == 0 && S_ISREG(before.st_mode) && before.st_size >= 0 &&
            static_cast<std::uint64_t>(before.st_size) == source.records * record_bytes, "source length mismatch: " + source.id);
    if (!initial) require(same_identity(source.identity, before), "source identity changed: " + source.id);
    auto hash = std::unique_ptr<EVP_MD_CTX, decltype(&EVP_MD_CTX_free)>(EVP_MD_CTX_new(), EVP_MD_CTX_free);
    require(hash && EVP_DigestInit_ex(hash.get(), EVP_sha256(), nullptr) == 1, "source hash initialization failed");
    std::array<std::byte, record_bytes * 4096> buffer {};
    Audit result;
    std::int64_t previous = 0;
    while (result.rows < source.records) {
        const auto count = static_cast<std::size_t>(std::min<std::uint64_t>(4096, source.records - result.rows)) * record_bytes;
        std::size_t got = 0;
        while (got < count) {
            const auto amount = ::read(file.fd, buffer.data() + got, count - got);
            if (amount < 0 && errno == EINTR) continue;
            require(amount > 0, "short source read: " + source.id);
            got += static_cast<std::size_t>(amount);
        }
        require(EVP_DigestUpdate(hash.get(), buffer.data(), got) == 1, "source hash update failed");
        if (!initial) result.rows += got / record_bytes;
        else for (std::size_t index = 0; index < got; index += record_bytes) {
            const auto bar = decode(std::span(buffer).subspan(index, record_bytes));
            if (initial) for (const auto& price : bar.prices) {
                const unsigned exponent = (price.bits >> 23U) & 255U;
                const auto significand = exponent == 0 ? price.bits & 0x7fffffU : (price.bits & 0x7fffffU) | 0x800000U;
                const unsigned raw_places = exponent == 0 ? 149U : (exponent < 150U ? 150U - exponent : 0U);
                const auto zeros = static_cast<unsigned>(std::countr_zero(significand));
                const unsigned places = raw_places > zeros ? raw_places - zeros : 0;
                source.dyadic_places = std::max(source.dyadic_places, places);
            }
            require(bar.timestamp > previous, "source timestamps are not strictly increasing: " + source.id);
            if (result.rows == 0) require(bar.timestamp == source.first_ms, "source first timestamp mismatch");
            if (previous != 0 && bar.timestamp - previous > minute_ms) {
                ++result.gaps;
                result.missing_minutes += static_cast<std::uint64_t>((bar.timestamp - previous) / minute_ms - 1);
            }
            previous = bar.timestamp;
            ++result.rows;
        }
        result.bytes += got;
        if (interrupted) throw Error("interrupted during source validation");
    }
    require(!initial || previous == source.last_ms, "source last timestamp mismatch");
    Digest digest {}; unsigned length = 0;
    require(EVP_DigestFinal_ex(hash.get(), digest.data(), &length) == 1 && length == digest.size(), "source hash finalization failed");
    require(hex(digest.data(), digest.size()) == source.sha256, "source SHA256 mismatch: " + source.id);
    require(::fstat(file.fd, &after) == 0 && same_identity(before, after), "source changed during validation: " + source.id);
    if (initial) source.identity = before;
    source.check_identity();
    return result;
}

Audit audit_sources(std::vector<Source>& sources, bool initial, unsigned count,
                    const std::function<void(std::size_t)>& progress) {
    std::vector<Audit> results(sources.size());
    std::atomic<std::size_t> next{0}, completed{0};
    std::atomic<bool> failed{false};
    std::mutex mutex;
    std::condition_variable changed;
    std::exception_ptr error;
    std::vector<std::thread> workers;
    const auto stop = [&] {
        failed.store(true, std::memory_order_relaxed);
        for (auto& worker : workers) if (worker.joinable()) worker.join();
    };
    try {
        for (unsigned i = 0; i < std::min<std::size_t>(count, sources.size()); ++i) workers.emplace_back([&] {
            try {
                while (!failed.load(std::memory_order_relaxed)) {
                    const auto index = next.fetch_add(1, std::memory_order_relaxed);
                    if (index >= sources.size()) break;
                    results[index] = audit_source(sources[index], initial);
                    completed.fetch_add(1, std::memory_order_relaxed);
                    changed.notify_one();
                }
            } catch (...) {
                { std::lock_guard lock(mutex); if (!error) error = std::current_exception(); }
                failed.store(true, std::memory_order_relaxed); changed.notify_one();
            }
        });
        while (completed.load(std::memory_order_relaxed) != sources.size() && !failed.load(std::memory_order_relaxed)) {
            { std::unique_lock lock(mutex); changed.wait_for(lock, std::chrono::milliseconds(100)); }
            if (progress) progress(completed.load(std::memory_order_relaxed));
        }
        stop();
    } catch (...) { stop(); throw; }
    if (error) std::rethrow_exception(error);
    if (progress) progress(sources.size());
    Audit total;
    for (const auto& result : results) {
        total.bytes += result.bytes; total.rows += result.rows;
        total.gaps += result.gaps; total.missing_minutes += result.missing_minutes;
    }
    return total;
}

struct Metrics {
    const Scale* scale = nullptr;
    Integer spent, realized, fees, value, peak_spent, pnl_peak, drawdown;
    // Only trades change the cash basis. The drawdown floor is the lowest
    // current PnL that would set a new lifetime drawdown at the present peak.
    Integer cash_basis, drawdown_floor;
    std::int64_t peak_ms = 0, drawdown_ms = 0, longest = 0;
    std::uint64_t buys = 0, sells = 0;
    void update_cash_basis() { cash_basis = realized - spent - fees; }
    Integer pnl() const { return cash_basis + value; }
    std::string render(const Integer& amount) const { require(scale != nullptr, "unbound monetary scale"); return scale->render(amount); }
    void observe(std::int64_t timestamp, const Integer& current) {
        if (spent > peak_spent) { peak_spent = spent; peak_ms = timestamp; }
        if (current > pnl_peak) { pnl_peak = current; drawdown_floor = pnl_peak - drawdown; return; }
        if (current < drawdown_floor) {
            drawdown = pnl_peak - current; drawdown_floor = current; drawdown_ms = timestamp;
        }
    }
    void observe(std::int64_t timestamp) { observe(timestamp, pnl()); }
    void observe_price(std::int64_t timestamp, bool rising) {
        // With unchanged inventory/cash the sign of a positive float32 price
        // change is also the sign of PnL. Spent cannot establish a new peak.
        const auto current = pnl();
        if (rising) {
            if (current > pnl_peak) { pnl_peak = current; drawdown_floor = pnl_peak - drawdown; }
        } else if (current < drawdown_floor) {
            drawdown = pnl_peak - current; drawdown_floor = current; drawdown_ms = timestamp;
        }
    }
    J report() const {
        const auto current_pnl = pnl();
        return {{"realized_gross", render(realized)}, {"unrealized_gross", render(value - spent)},
            {"fees", render(fees)}, {"total_pnl", render(current_pnl)}, {"spent", render(spent)}, {"open_value", render(value)},
            {"peak_spent", render(peak_spent)}, {"peak_spent_ms", peak_ms},
            {"return_pct", peak_spent.sign() > 0 ? J((current_pnl * Integer(100)).fraction(peak_spent)) : J(nullptr)},
            {"max_drawdown", render(drawdown)}, {"max_drawdown_ms", drawdown_ms},
            {"longest_hold_ms", longest}, {"buy_count", buys}, {"sell_count", sells}};
    }
    J save() const {
        // Reports include derived PnL/return fields. Recovery needs only the
        // exact independent state, not another reduction of every percentage.
        return {{"spent", render(spent)}, {"realized_gross", render(realized)},
            {"fees", render(fees)}, {"value", render(value)}, {"peak_spent", render(peak_spent)},
            {"pnl_peak", render(pnl_peak)}, {"max_drawdown", render(drawdown)},
            {"peak_spent_ms", peak_ms}, {"max_drawdown_ms", drawdown_ms},
            {"longest_hold_ms", longest}, {"buy_count", buys}, {"sell_count", sells}};
    }
    void restore(const J& j) {
        const auto read = [&](const char* key) { return scale->encode(checkpoint_number(j.at(key))); };
        spent = read("spent"); realized = read("realized_gross");
        fees = read("fees"); value = read("value");
        peak_spent = read("peak_spent"); pnl_peak = read("pnl_peak");
        drawdown = read("max_drawdown"); peak_ms = j.at("peak_spent_ms");
        drawdown_ms = j.at("max_drawdown_ms"); longest = j.at("longest_hold_ms");
        buys = j.at("buy_count"); sells = j.at("sell_count");
        update_cash_basis(); drawdown_floor = pnl_peak - drawdown;
        require(spent.sign() >= 0 && fees.sign() >= 0 && value.sign() >= 0 && peak_spent >= spent &&
                drawdown.sign() >= 0 && longest >= 0, "invalid checkpoint accounting");
    }
};

// Calendar statistics are independent of trading state. Money and the moments
// behind risk ratios remain exact integers in the existing monetary scale.
// Only the displayed square root is truncated, to 24 decimal places; its exact
// squared ratio is retained so presentation never becomes accounting input.
std::int64_t month_boundary(std::int64_t timestamp, bool next) {
    using namespace std::chrono;
    const year_month_day date{floor<days>(sys_time<milliseconds>{milliseconds{timestamp}})};
    auto month = date.year() / date.month();
    if (next) month += months{1};
    return duration_cast<milliseconds>(sys_days{month / day{1}}.time_since_epoch()).count();
}
std::string exact_root_display(const Integer& numerator, const Integer& denominator, int sign) {
    Integer decimal_scale(1);
    for (unsigned i = 0; i < 24; ++i) decimal_scale *= Integer(10);
    const auto scaled = Integer::floor_div_positive(numerator * decimal_scale * decimal_scale, denominator);
    Integer root;
    if (scaled.sign() > 0) {
        root = Integer(1).shifted(static_cast<int>((scaled.bit_width() + 1) / 2));
        for (;;) {
            auto next = Integer::floor_div_positive(root + Integer::floor_div_positive(scaled, root), Integer(2));
            if (next >= root) break;
            root = std::move(next);
        }
    }
    auto digits = root.str();
    if (digits.size() <= 24) digits.insert(0, 25 - digits.size(), '0');
    digits.insert(digits.size() - 24, 1, '.');
    while (digits.back() == '0') digits.pop_back();
    if (digits.back() == '.') digits.pop_back();
    if (sign < 0 && root.sign() != 0) digits.insert(digits.begin(), '-');
    return digits;
}
struct MonthMoments {
    std::uint64_t count = 0;
    Integer sum, squares, downside;
    void add(const Integer& pnl) {
        ++count; sum += pnl;
        const auto square = pnl * pnl;
        squares += square;
        if (pnl.sign() < 0) downside += square;
    }
    void append(J& row) const {
        row["sample_months"] = count;
        row["monthly_sum_units"] = sum.str();
        row["monthly_square_sum_units"] = squares.str();
        row["monthly_downside_square_sum_units"] = downside.str();
        const auto emit = [&](const char* name, const Integer& numerator, const Integer& denominator,
                              const char* unavailable) {
            row[name] = nullptr; row[std::string(name) + "_squared"] = nullptr;
            row[std::string(name) + "_status"] = unavailable;
            if (denominator.sign() > 0) {
                row[name] = exact_root_display(numerator, denominator, sum.sign());
                row[std::string(name) + "_squared"] = numerator.fraction(denominator);
                row[std::string(name) + "_status"] = "available";
            }
        };
        if (count < 2) {
            emit("sharpe", Integer(), Integer(), "insufficient_months");
            emit("sortino", Integer(), Integer(), "insufficient_months");
            return;
        }
        const Integer n(static_cast<std::int64_t>(count));
        const auto sum_squared = sum * sum;
        const auto variance = n * squares - sum_squared;
        require(variance.sign() >= 0, "negative exact monthly variance");
        // Sample SD for Sharpe; downside RMS divides by all observations for
        // Sortino. Zero risk-free/target return and sqrt(12) annualization.
        emit("sharpe", sum_squared * Integer(12) * Integer(static_cast<std::int64_t>(count - 1)),
             n * variance, "zero_variance");
        emit("sortino", sum_squared * Integer(12), n * downside, "no_downside");
    }
};
struct MonthRecord {
    std::int64_t start_ms = 0, end_ms = 0, peak_ms = 0;
    Integer spent_open, spent, peak, pnl, realized, fees, profit, loss;
    Integer drawdown;
    std::int64_t drawdown_ms = 0;
    std::uint64_t buys = 0, sells = 0, wins = 0, losses = 0, breakevens = 0;
    bool complete() const { return start_ms == month_boundary(start_ms, false) && end_ms == month_boundary(start_ms, true); }
    J save(bool detailed = false) const {
        auto row = J::array({start_ms, end_ms, peak_ms, spent_open.str(), spent.str(), peak.str(), pnl.str(),
            realized.str(), fees.str(), profit.str(), loss.str(), buys, sells, wins, losses, breakevens});
        if (detailed) { row.push_back(drawdown.str()); row.push_back(drawdown_ms); }
        return row;
    }
    static MonthRecord restore(const J& row, bool active = false) {
        require(row.is_array() && (row.size() == 16 || row.size() == 18), "invalid monthly checkpoint record");
        MonthRecord result;
        result.start_ms = row.at(0); result.end_ms = row.at(1); result.peak_ms = row.at(2);
        std::array<Integer*, 8> money {&result.spent_open, &result.spent, &result.peak, &result.pnl,
            &result.realized, &result.fees, &result.profit, &result.loss};
        for (std::size_t i = 0; i < money.size(); ++i) *money[i] = Integer(row.at(i + 3).get<std::string>());
        result.buys = row.at(11); result.sells = row.at(12); result.wins = row.at(13);
        result.losses = row.at(14); result.breakevens = row.at(15);
        if (row.size() == 18) { result.drawdown = Integer(row.at(16).get<std::string>()); result.drawdown_ms = row.at(17); }
        require(result.start_ms >= 0 && (active || result.end_ms >= result.start_ms) && result.spent_open.sign() >= 0 &&
                result.spent.sign() >= 0 && result.peak >= result.spent && result.peak >= result.spent_open &&
                result.fees.sign() >= 0 && result.profit.sign() >= 0 && result.loss.sign() >= 0 &&
                (active || result.wins + result.losses + result.breakevens == result.sells),
                "invalid monthly checkpoint accounting");
        return result;
    }
    J report(const Scale& scale) const {
        return {{"start_ms", start_ms}, {"end_ms", end_ms}, {"complete_month", complete()},
            {"spent_open", scale.render(spent_open)}, {"spent", scale.render(spent)},
            {"peak_spent", scale.render(peak)}, {"peak_spent_ms", peak_ms},
            {"total_pnl", scale.render(pnl)}, {"realized_gross", scale.render(realized)}, {"fees", scale.render(fees)},
            {"buy_count", buys}, {"sell_count", sells}, {"net_profit_closed", scale.render(profit)},
            {"net_loss_closed", scale.render(loss)}, {"winning_closures", wins},
            {"losing_closures", losses}, {"breakeven_closures", breakevens}};
    }
};
struct Performance {
    const Scale* scale = nullptr;
    MonthRecord current;
    Integer pnl_base, realized_base, fee_base;
    std::uint64_t buys_base = 0, sells_base = 0;
    std::vector<MonthRecord> months;
    std::int64_t next_month = 0;
    bool detailed = false;
    void observe_drawdown(const Metrics& metrics, std::int64_t timestamp) {
        if (!detailed) return;
        const auto value = metrics.pnl_peak - metrics.pnl();
        require(value.sign() >= 0, "detail PnL peak is behind current PnL");
        if (value > current.drawdown) { current.drawdown = value; current.drawdown_ms = timestamp; }
    }
    void start(std::int64_t origin, const Metrics& metrics) {
        scale = metrics.scale; current.start_ms = origin; next_month = month_boundary(origin, true);
    }
    void observe_spent(const Metrics& metrics, std::int64_t timestamp) {
        if (metrics.spent > current.peak) { current.peak = metrics.spent; current.peak_ms = timestamp; }
    }
    void closed(const Integer& net) {
        if (net.sign() > 0) { current.profit += net; ++current.wins; }
        else if (net.sign() < 0) { current.loss -= net; ++current.losses; }
        else ++current.breakevens;
    }
    MonthRecord ending(std::int64_t end, const Metrics& metrics) const {
        auto row = current; row.end_ms = end; row.spent = metrics.spent;
        row.pnl = metrics.pnl() - pnl_base; row.realized = metrics.realized - realized_base;
        row.fees = metrics.fees - fee_base; row.buys = metrics.buys - buys_base; row.sells = metrics.sells - sells_base;
        return row;
    }
    void advance(std::int64_t timestamp, const Metrics& metrics) {
        while (timestamp >= next_month) {
            require(months.size() < 2400, "monthly history exceeds bounded research capacity");
            months.push_back(ending(next_month, metrics));
            pnl_base = metrics.pnl(); realized_base = metrics.realized; fee_base = metrics.fees;
            buys_base = metrics.buys; sells_base = metrics.sells;
            current = MonthRecord(); current.start_ms = next_month;
            current.spent_open = current.peak = metrics.spent;
            if (metrics.spent.sign() > 0) current.peak_ms = next_month;
            observe_drawdown(metrics, next_month);
            next_month = month_boundary(current.start_ms, true);
        }
    }
    J save() const {
        J rows = J::array(); for (const auto& row : months) rows.push_back(row.save(detailed));
        return {{"current", current.save(detailed)}, {"months", std::move(rows)}, {"next_month", next_month},
            {"pnl_base", pnl_base.str()}, {"realized_base", realized_base.str()}, {"fee_base", fee_base.str()},
            {"buys_base", buys_base}, {"sells_base", sells_base}};
    }
    void restore(const J& row, const Metrics& metrics) {
        current = MonthRecord::restore(row.at("current"), true); months.clear();
        require(row.at("months").is_array() && row.at("months").size() <= 2400, "invalid monthly checkpoint capacity");
        for (const auto& item : row.at("months")) months.push_back(MonthRecord::restore(item));
        next_month = row.at("next_month"); pnl_base = Integer(row.at("pnl_base").get<std::string>());
        realized_base = Integer(row.at("realized_base").get<std::string>()); fee_base = Integer(row.at("fee_base").get<std::string>());
        buys_base = row.at("buys_base"); sells_base = row.at("sells_base"); scale = metrics.scale;
        require(next_month == month_boundary(current.start_ms, true) && buys_base <= metrics.buys &&
                sells_base <= metrics.sells && fee_base >= Integer() && fee_base <= metrics.fees &&
                current.wins + current.losses + current.breakevens == metrics.sells - sells_base,
                "invalid monthly checkpoint baseline");
        Integer pnl, realized, fees; std::uint64_t buys = 0, sells = 0;
        for (std::size_t i = 0; i < months.size(); ++i) {
            const auto& item = months[i];
            require(item.end_ms == month_boundary(item.start_ms, true) &&
                    (i == 0 || months[i - 1].end_ms == item.start_ms), "monthly checkpoint calendar gap");
            pnl += item.pnl; realized += item.realized; fees += item.fees; buys += item.buys; sells += item.sells;
        }
        require(pnl == pnl_base && realized == realized_base && fees == fee_base && buys == buys_base && sells == sells_base &&
                (months.empty() || months.back().end_ms == current.start_ms), "monthly checkpoint cumulative mismatch");
    }
    J report(std::int64_t end, const Metrics& metrics) const {
        MonthMoments moments; MonthRecord whole; J rows = J::array();
        // A bounded diagnostic replay can finish before this venue's first
        // observation. Its monthly history is empty at the diagnostic end.
        whole.start_ms = months.empty() ? std::min(current.start_ms, end) : months.front().start_ms;
        const auto append = [&](const MonthRecord& item) {
            if (item.complete()) moments.add(item.pnl);
            auto row = item.report(*scale); moments.append(row); rows.push_back(std::move(row));
            whole.profit += item.profit; whole.loss += item.loss;
            whole.wins += item.wins; whole.losses += item.losses; whole.breakevens += item.breakevens;
        };
        for (const auto& item : months) append(item);
        if (current.start_ms < end) append(ending(end, metrics));
        whole.end_ms = end; whole.spent = metrics.spent; whole.peak = metrics.peak_spent;
        whole.peak_ms = metrics.peak_ms; whole.pnl = metrics.pnl(); whole.realized = metrics.realized;
        whole.fees = metrics.fees; whole.buys = metrics.buys; whole.sells = metrics.sells;
        auto overall = whole.report(*scale); overall.erase("complete_month"); moments.append(overall);
        return {{"money_scale_denominator", scale->denominator().str()}, {"overall", std::move(overall)}, {"monthly", std::move(rows)}};
    }
    J drawdown_report(std::int64_t end, const Metrics& metrics) const {
        J rows = J::array();
        const auto append = [&](const MonthRecord& row) {
            rows.push_back({{"start_ms", row.start_ms}, {"end_ms", row.end_ms},
                {"max_drawdown", scale->render(row.drawdown)}, {"max_drawdown_ms", row.drawdown_ms},
                {"max_drawdown_pct", row.peak.sign() > 0 ? J((row.drawdown * Integer(100)).fraction(row.peak)) : J(nullptr)},
                {"percentage_status", row.peak.sign() > 0 ? "available" : "zero_peak_spent"}});
        };
        for (const auto& row : months) append(row);
        if (current.start_ms < end) append(ending(end, metrics));
        return rows;
    }
};
#include "sweep_balance_scope.inc"
#include "sweep_joint_daily.inc"

enum class RankTarget : unsigned { Ordinary, Pending, Active, AwaitingConfirmation };
struct Pair {
    RankTarget rank_target = RankTarget::Ordinary;
    std::int64_t rank_grace_until = 0;
    // Earliest observed minute for posting a replacement BUY. It is neither
    // executable nor reserved until posted. Zero means no pending delay.
    std::int64_t deferred_buy_ms = 0;
    // V2 tracks eligibility separately from acceptance. The cooldown belongs
    // to the market and survives a sale, a rank change and an aggregate TP.
    std::int64_t buy_not_before = 0, posted_ms = -1;
    std::uint32_t posted_bits = 0, above_buy_bits = 0;
    // Only the multi-order experiment has followers. They retain the quote
    // and time of their own acceptance when a nearer level fills.
    struct LowerBuy {
        unsigned level;
        Rational price;
        std::int64_t posted_ms;
        std::uint32_t posted_bits;
    };
    std::vector<LowerBuy> lower;
    bool refill = false;
    void withdraw_buy() { posted_ms = -1; posted_bits = 0; lower.clear(); refill = false; }
    bool rank_reduced_sell = false, rank_observed = false;
    bool balance_order_dirty = true, balance_buy_permitted = false;
    bool additions_expired = false;
    unsigned capped_position_buys = 0;
    bool tp_has_addition = false;
    bool pending_global_sell = false;
    bool awaiting_exit_quote = false;
    bool pending_venue_sell = false;
    bool detached_global_sell = false;
    std::int64_t next_exit_review_ms = 0, first_exit_signal_ms = -1;
    Metrics metrics;
    const Source* source = nullptr;
    Integer quantity, accepted_sell_lots;
    bool limit_accounting = false;
    Rational anchor, floor, buy, sell;
    bool started = false, reseed = false;
    unsigned level = 0;
    std::uint32_t buy_bits = 0, sell_bits = last_float + 1, last_bits = 0;
    std::int64_t last_ms = 0, entry_ms = 0;
    std::int64_t anchor_ms = 0, third_buy_ms = 0;
    unsigned profile_buys = 0;
    bool coin_tp = false, initial_tp = false;
    Digest digest {};
    Rational exact_quantity() const { return source->quantity_scale.decode(quantity * source->quantity_coefficient); }
    std::string render_quantity() const { return source->quantity_scale.render(quantity * source->quantity_coefficient); }
    J save() const {
        J result {{"metrics", metrics.save()}, {"quantity", render_quantity()}, {"anchor", number(anchor)},
            {"buy", number(buy)}, {"sell", number(sell)}, {"started", started}, {"level", level},
            {"last_bits", last_bits}, {"last_ms", last_ms}, {"entry_ms", entry_ms},
            {"trade_hash", hex(digest.data(), digest.size())}};
        if (reseed) result["reseed"] = true;
        if (deferred_buy_ms) result["deferred_buy_ms"] = deferred_buy_ms;
        if (buy_not_before || posted_bits)
            result["buy_placement_v2"] = J::array({buy_not_before, posted_ms, posted_bits});
        if (!lower.empty() || refill) {
            auto& queue = result["lower_buys_v1"];
            queue = J::array({refill});
            for (const auto& b : lower)
                queue.push_back(J::array({b.level, number(b.price), b.posted_ms, b.posted_bits}));
        }
        if (rank_observed) result["rank_observed"] = true;
        if (rank_target != RankTarget::Ordinary || rank_grace_until)
            result["rank_position"] = {static_cast<unsigned>(rank_target), rank_grace_until, rank_reduced_sell};
        if (additions_expired) result["additions_expired"] = true;
        if (tp_has_addition) result["tp_has_addition"] = true;
        if (capped_position_buys) result["capped_position_buys"] = capped_position_buys;
        if (limit_accounting) result["accepted_sell_lots"] = accepted_sell_lots.str();
        if (anchor_ms || third_buy_ms || profile_buys || coin_tp || initial_tp)
            result["control_profile"] = J::array({anchor_ms, third_buy_ms, profile_buys, coin_tp, initial_tp});
        if (awaiting_exit_quote) result["awaiting_exit_quote"] = true;
        if (pending_global_sell) result["pending_global_sell"] = true;
        if (pending_venue_sell) result["pending_venue_sell"] = true;
        if (detached_global_sell) result["detached_global_sell"] = true;
        if (next_exit_review_ms) result["next_exit_review_ms"] = next_exit_review_ms;
        if (first_exit_signal_ms >= 0) result["first_exit_signal_ms"] = first_exit_signal_ms;
        return result;
    }
    void restore(const J& j, const Rational& floor_factor, bool one_time_review) {
        metrics.restore(j.at("metrics")); quantity = Integer::from_rational_integer(checkpoint_number(j.at("quantity")) / source->rules.amount_tick);
        anchor = checkpoint_number(j.at("anchor")); buy = checkpoint_number(j.at("buy"));
        sell = checkpoint_number(j.at("sell")); started = j.at("started"); level = j.at("level");
        reseed = j.value("reseed", false);
        rank_observed = j.value("rank_observed", false);
        if (j.contains("rank_position")) {
            const auto& a = j.at("rank_position");
            require(a.is_array() && a.size() == 3 && a[0].is_number_unsigned() && a[0] <= static_cast<unsigned>(RankTarget::AwaitingConfirmation) &&
                a[1].is_number_integer() && a[2].is_boolean(), "invalid rank position checkpoint");
            rank_target = static_cast<RankTarget>(a[0].get<unsigned>());
            rank_grace_until = a[1].get<std::int64_t>(); rank_reduced_sell = a[2].get<bool>();
        } else { rank_target = RankTarget::Ordinary; rank_grace_until = 0; rank_reduced_sell = false; }
        deferred_buy_ms = j.value("deferred_buy_ms", std::int64_t{});
        buy_not_before = 0; withdraw_buy();
        if (j.contains("buy_placement_v2")) {
            const auto& a = j.at("buy_placement_v2");
            require(a.is_array() && a.size() == 3 && a[0].is_number_unsigned() &&
                a[1].is_number_integer() && a[2].is_number_unsigned() && a[2] <= last_float,
                "invalid BUY placement checkpoint");
            buy_not_before = a[0]; posted_ms = a[1]; posted_bits = a[2];
        }
        if (j.contains("lower_buys_v1")) {
            const auto& a = j.at("lower_buys_v1");
            require(posted_bits && a.is_array() && !a.empty() && a.size() <= 3 && a[0].is_boolean() &&
                    (a.size() > 1 || a[0] == true), "invalid lower BUY checkpoint");
            refill = a[0];
            for (std::size_t i = 1; i < a.size(); ++i) {
                const auto& b = a[i];
                require(b.is_array() && b.size() == 4 && b[0].is_number_unsigned() && b[0] <= 184 &&
                        b[2].is_number_unsigned() && b[3].is_number_unsigned() && b[3] <= last_float,
                        "invalid resting BUY order");
                lower.push_back({b[0], checkpoint_number(b[1]), b[2], b[3]});
            }
        }
        additions_expired = j.value("additions_expired", false);
        tp_has_addition = j.value("tp_has_addition", false);
        require(!tp_has_addition || quantity.sign() > 0, "second BUY without open position");
        capped_position_buys = j.value("capped_position_buys", 0U);
        if (limit_accounting) accepted_sell_lots = Integer(j.at("accepted_sell_lots").get<std::string>());
        last_bits = j.at("last_bits"); last_ms = j.at("last_ms"); entry_ms = j.at("entry_ms");
        digest = parse_digest(j.at("trade_hash"));
        awaiting_exit_quote = j.value("awaiting_exit_quote", false);
        pending_global_sell = j.value("pending_global_sell", false);
        pending_venue_sell = j.value("pending_venue_sell", false);
        detached_global_sell = j.value("detached_global_sell", false);
        next_exit_review_ms = j.value("next_exit_review_ms", std::int64_t{});
        first_exit_signal_ms = j.value("first_exit_signal_ms", std::int64_t{-1});
        require(first_exit_signal_ms == -1 || (quantity.sign() > 0 &&
                first_exit_signal_ms >= entry_ms && (awaiting_exit_quote || first_exit_signal_ms <= last_ms)),
                "invalid first scope TP signal in checkpoint");
        require(!next_exit_review_ms || (next_exit_review_ms > 0 && quantity.sign() > 0 &&
                (one_time_review || next_exit_review_ms > last_ms)),
                "invalid pending exit review time");
        require(!pending_venue_sell || (limit_accounting && quantity.sign() > 0 && !pending_global_sell),
                "venue SELL checkpoint without exclusively owned inventory");
        require(!pending_global_sell || (limit_accounting && quantity.sign() > 0),
                "global SELL checkpoint without owned inventory");
        const auto profile = j.value("control_profile", J::array({0, 0, 0, false, false}));
        anchor_ms = profile.at(0); third_buy_ms = profile.at(1); profile_buys = profile.at(2);
        coin_tp = profile.at(3); initial_tp = profile.at(4);
        require(anchor_ms >= 0 && third_buy_ms >= 0 && profile_buys <= 3 &&
                (quantity.sign() > 0 || (profile_buys == 0 && third_buy_ms == 0 && !initial_tp)),
                "invalid control profile checkpoint state");
        require(level <= 184 && quantity.sign() >= 0 && buy.sign() >= 0 && sell.sign() >= 0 &&
                ((started && anchor.sign() > 0 && last_bits > 0 && last_bits <= last_float) ||
                 (!started && quantity.sign() == 0 && (last_bits == 0 || (limit_accounting && last_bits <= last_float)))),
                "invalid checkpoint position");
        require(accepted_sell_lots.sign() >= 0 && accepted_sell_lots <= quantity &&
                (accepted_sell_lots.sign() == 0 || sell.sign() > 0), "invalid checkpoint SELL reservation");
        require(!reseed || (quantity.sign() == 0 && buy.sign() == 0 && sell.sign() == 0), "invalid checkpoint reseed");
        floor = anchor * floor_factor;
        require(buy.sign() == 0 || buy >= floor, "checkpoint BUY below floor");
        buy_bits = buy.sign() > 0 ? buy_cutoff(buy) : 0;
        sell_bits = sell.sign() > 0 ? sell_cutoff(sell) : last_float + 1;
    }
};
#include "sweep_pair_monthly.inc"

// Only immutable numeric text is cached. Config ID, sequence, trade time,
// quote time and digest are always generated for the actual trade. A direct
// mapped per-thread table bounds memory and needs no locks or entry allocation.
struct TradeRenderCache {
    static constexpr std::size_t capacity = 4096;
    static constexpr std::size_t maximum_text_bytes = 2048;
    static constexpr std::size_t maximum_string_capacity = 4096;
    struct Entry {
        std::uint32_t group = std::numeric_limits<std::uint32_t>::max();
        __int128 price_units = 0, lots = 0;
        std::string cost, tail;
    };
    std::array<Entry, capacity> entries;
};
const TradeRenderCache::Entry* rendered_trade(const Source& source, const Rational& price,
        const Integer& lots, const Integer& cost_per_lot, const Integer& cost, const Integer& fee,
        std::uint64_t& hits, std::uint64_t& misses, std::uint64_t& bypasses) {
    __int128 price_units = 0, quantity = 0;
    if (!cost_per_lot.native_value(price_units) || !lots.native_value(quantity)) { ++bypasses; return nullptr; }
    const auto mix = [](std::uint64_t value) {
        value ^= value >> 30U; value *= 0xbf58476d1ce4e5b9ULL;
        value ^= value >> 27U; value *= 0x94d049bb133111ebULL;
        return value ^ (value >> 31U);
    };
    const auto p = static_cast<unsigned __int128>(price_units), q = static_cast<unsigned __int128>(quantity);
    const auto key = mix(source.render_group) ^
        mix(static_cast<std::uint64_t>(p) ^ static_cast<std::uint64_t>(p >> 64U)) ^
        mix(static_cast<std::uint64_t>(q) ^ std::rotl(static_cast<std::uint64_t>(q >> 64U), 23));
    thread_local auto cache = std::make_unique<TradeRenderCache>();
    auto& entry = cache->entries[key & (TradeRenderCache::capacity - 1U)];
    if (entry.group == source.render_group && entry.price_units == price_units && entry.lots == quantity) { ++hits; return &entry; }
    ++misses;
    entry.group = std::numeric_limits<std::uint32_t>::max(); entry.cost.clear(); entry.tail.clear();
    source.money_scale.append(entry.cost, cost);
    entry.tail += "\",\"fee\":\""; source.money_scale.append(entry.tail, fee);
    entry.tail += "\",\"price\":\""; units::append_ratio(entry.tail, price);
    entry.tail += "\",\"quantity\":\""; source.quantity_scale.append(entry.tail, lots * source.quantity_coefficient);
    entry.tail.push_back('"');
    if (entry.cost.size() + entry.tail.size() > TradeRenderCache::maximum_text_bytes ||
        entry.cost.capacity() + entry.tail.capacity() > TradeRenderCache::maximum_string_capacity) {
        std::string().swap(entry.cost); std::string().swap(entry.tail); ++bypasses; return nullptr;
    }
    entry.price_units = price_units; entry.lots = quantity; entry.group = source.render_group;
    return &entry;
}
struct GridLevelCache {
    static constexpr std::size_t capacity = 16384;
    struct Entry {
        const std::vector<units::PreparedProduct>* table = nullptr;
        std::int64_t anchor_n = 0, anchor_d = 1;
        unsigned level = 0;
        std::uint32_t cutoff = 0;
        Rational price;
    };
    // Only native Rational prices enter this table: no dynamic BIGNUM storage
    // can grow with history. A wide anchor/price takes the exact uncached path.
    std::array<Entry, capacity> entries;
};
std::pair<Rational, std::uint32_t> grid_level(const std::vector<units::PreparedProduct>& products,
        const Rational& anchor, unsigned level, bool cached,
        std::uint64_t& hits, std::uint64_t& misses, std::uint64_t& bypasses) {
    std::int64_t numerator = 0, denominator = 1;
    GridLevelCache::Entry* entry = nullptr;
    if (cached && units::native_ratio(anchor, numerator, denominator)) {
        auto key = static_cast<std::uint64_t>(reinterpret_cast<std::uintptr_t>(&products));
        key ^= static_cast<std::uint64_t>(numerator) * 0x9e3779b97f4a7c15ULL;
        key ^= std::rotl(static_cast<std::uint64_t>(denominator), 23);
        key ^= static_cast<std::uint64_t>(level) * 0xbf58476d1ce4e5b9ULL;
        key ^= key >> 30U; key *= 0xbf58476d1ce4e5b9ULL; key ^= key >> 27U;
        thread_local auto cache = std::make_unique<GridLevelCache>();
        entry = &cache->entries[key & (GridLevelCache::capacity - 1U)];
        if (entry->table == &products && entry->anchor_n == numerator && entry->anchor_d == denominator && entry->level == level) {
            ++hits; return {entry->price, entry->cutoff};
        }
        ++misses;
    } else ++bypasses;
    auto price = products.at(level)(anchor);
    const auto cutoff = price.sign() > 0 ? buy_cutoff(price) : 0;
    std::int64_t price_n = 0, price_d = 1;
    if (entry && units::native_ratio(price, price_n, price_d)) {
        entry->price = price; entry->cutoff = cutoff; entry->anchor_n = numerator; entry->anchor_d = denominator;
        entry->level = level; entry->table = &products;
    }
    return {std::move(price), cutoff};
}

// Lifetime accounting never resets. Only these scoped baselines and the
// attained simultaneous capital peak restart after an aggregate exit.
struct Cycle {
    Integer baseline_realized, baseline_fees, peak_spent, threshold, baseline_target;
    // Retained TP exits keep their orders and real balances.
    // Only later TP decisions exclude that inventory and its eventual result.
    Integer detached_spent, detached_value;
    std::size_t detached_count = 0;
    void detach(const Metrics& position, const Integer& scale) {
        ++detached_count;
        detached_spent += position.spent * scale;
        detached_value += position.value * scale;
        invalidate();
    }
    void settle_detached(const Integer& principal, const Integer& value, const Integer& gross,
                         const Integer& fee, const Integer& scale, unsigned target) {
        require(detached_count > 0, "old scope SELL without reserved inventory");
        --detached_count;
        detached_spent -= principal * scale;
        detached_value -= value * scale;
        baseline_realized += gross * scale;
        baseline_fees += (fee + principal / Integer(500)) * scale;
        baseline_target = (baseline_realized - baseline_fees) * Integer(1000);
        set_threshold(target);
        invalidate();
    }
    Integer value_cutoff;
    bool cutoff_dirty = true, cutoff_fallback = false, exiting = false, mature_target = false;
    std::int64_t peak_ms = 0, last_exit_ms = 0;
    std::uint64_t completed = 0;
    void invalidate() { cutoff_dirty = true; }
    void set_threshold(unsigned half_percent) {
        if (half_percent == 0) return;
        threshold = baseline_target + (mature_target ? peak_spent * Integer(73) +
            Integer::ceil_div_positive(peak_spent * Integer(3), Integer(4)) :
            peak_spent * Integer(static_cast<std::int64_t>(half_percent) * 5));
    }
    void observe(const Metrics& metrics, std::int64_t timestamp, unsigned half_percent, bool matured = false) {
        const bool new_peak = metrics.spent > peak_spent &&
            (!detached_count || metrics.spent - detached_spent > peak_spent);
        if (new_peak) {
            peak_spent = detached_count ? metrics.spent - detached_spent : metrics.spent;
            peak_ms = timestamp;
        }
        if (!new_peak && mature_target == matured) return;
        mature_target = matured; invalidate(); set_threshold(half_percent);
    }
    bool triggered(const Metrics& metrics, const Integer& pnl, unsigned half_percent,
                   const Integer* current_value = nullptr) {
        if (exiting || half_percent == 0 || peak_spent.sign() == 0) return false;
        if (detached_count) {
            const auto active_value = current_value ? *current_value : metrics.value - detached_value;
            const auto cash = metrics.cash_basis + detached_spent + detached_spent / Integer(500);
            return (cash + active_value) * Integer(1000) - active_value * Integer(2) >= threshold;
        }
        if (cutoff_dirty) {
            // 1000 * (cash_basis + value) - 2 * value >= threshold.
            // Value is a nonnegative exact integer in this scope's scale, so
            // ceil((threshold - 1000 * cash_basis) / 998) is the same boundary.
            // Only trades, a new spent peak, or a cycle reset can change it.
            // Near the bounded-bigint limit, cancellation in the original
            // expression can succeed even if forming 1000*cash_basis cannot.
            // Keep that original path for these exceptional magnitudes.
            cutoff_fallback = metrics.cash_basis.bit_width() > 131060 || threshold.bit_width() > 131070;
            if (!cutoff_fallback) {
                const auto numerator = threshold - metrics.cash_basis * Integer(1000);
                value_cutoff = numerator.sign() <= 0 ? Integer() : Integer::ceil_div_positive(numerator, Integer(998));
            }
            cutoff_dirty = false;
        }
        const auto& value = current_value ? *current_value : metrics.value;
        if (cutoff_fallback || (!value.is_small() && value.bit_width() > 131060))
            return (current_value ? metrics.cash_basis + value : pnl) * Integer(1000) - value * Integer(2) >= threshold;
        return value >= value_cutoff;
    }
    void reset(const Metrics& metrics, std::int64_t timestamp, std::optional<unsigned> carry_tp = std::nullopt,
               bool count_completion = true) {
        exiting = false;
        require(carry_tp || (metrics.spent.sign() == 0 && metrics.value.sign() == 0),
                "aggregate cycle reset with open exposure");
        if (count_completion && peak_spent.sign() > 0) ++completed;
        baseline_realized = metrics.realized; baseline_fees = metrics.fees;
        // Fees on the new, still-owned inventory belong to its eventual closure.
        if (carry_tp) baseline_fees -= metrics.spent / Integer(500);
        baseline_target = (baseline_realized - baseline_fees) * Integer(1000);
        peak_spent = Integer(); threshold = Integer(); peak_ms = 0; mature_target = false;
        invalidate();
        last_exit_ms = timestamp;
        if (carry_tp) observe(metrics, timestamp, *carry_tp);
    }
    J report(const Metrics& metrics) const {
        J result {{"baseline_realized_gross", metrics.render(baseline_realized)},
            {"baseline_fees", metrics.render(baseline_fees)}, {"peak_spent", metrics.render(peak_spent)},
            {"peak_spent_ms", peak_ms}, {"last_exit_ms", last_exit_ms}, {"completed_count", completed}};
        if (mature_target) result["mature_target"] = true;
        return result;
    }
    void restore(const J& j, const Metrics& metrics, unsigned half_percent) {
        exiting = j.value("exiting", false);
        baseline_realized = metrics.scale->encode(checkpoint_number(j.at("baseline_realized_gross")));
        baseline_fees = metrics.scale->encode(checkpoint_number(j.at("baseline_fees")));
        peak_spent = metrics.scale->encode(checkpoint_number(j.at("peak_spent")));
        peak_ms = j.at("peak_spent_ms"); last_exit_ms = j.at("last_exit_ms"); completed = j.at("completed_count");
        require(baseline_fees.sign() >= 0 && baseline_fees <= metrics.fees &&
                detached_spent <= metrics.spent && peak_spent >= metrics.spent - detached_spent &&
                peak_ms >= 0 && last_exit_ms >= 0, "invalid checkpoint aggregate cycle");
        baseline_target = (baseline_realized - baseline_fees) * Integer(1000);
        mature_target = j.value("mature_target", false);
        set_threshold(half_percent);
        invalidate();
    }
};

struct Chart {
    const Scale* scale = nullptr;
    bool active = false;
    std::int64_t bin = -1, first_ms = 0, last_ms = 0;
    std::int64_t pnl_min_ms = 0, pnl_max_ms = 0, spent_min_ms = 0, spent_max_ms = 0;
    Integer first_pnl, last_pnl, min_pnl, max_pnl, first_spent, last_spent, min_spent, max_spent;
    bool detailed = false;
    Integer first_dd, last_dd, min_dd, max_dd;
    std::array<std::uint64_t, 8> orders {};
    std::int64_t dd_min_ms = 0, dd_max_ms = 0;
    std::string render(const Integer& value) const { return scale->render(value); }
    J save() const {
        J row {{"active", active}, {"bin", bin}, {"first_ms", first_ms}, {"last_ms", last_ms},
            {"pnl_first", render(first_pnl)}, {"pnl_last", render(last_pnl)},
            {"pnl_min", render(min_pnl)}, {"pnl_max", render(max_pnl)},
            {"spent_first", render(first_spent)}, {"spent_last", render(last_spent)},
            {"spent_min", render(min_spent)}, {"spent_max", render(max_spent)},
            {"pnl_min_ms", pnl_min_ms}, {"pnl_max_ms", pnl_max_ms},
            {"spent_min_ms", spent_min_ms}, {"spent_max_ms", spent_max_ms}};
        if (detailed) row["detail"] = {{"orders", orders}, {"dd_first", render(first_dd)},
            {"dd_last", render(last_dd)}, {"dd_min", render(min_dd)}, {"dd_max", render(max_dd)},
            {"dd_min_ms", dd_min_ms}, {"dd_max_ms", dd_max_ms}};
        return row;
    }
    void restore(const J& j) {
        active = j.at("active"); bin = j.at("bin"); first_ms = j.at("first_ms"); last_ms = j.at("last_ms");
        const auto read = [&](const char* key) { return scale->encode(checkpoint_number(j.at(key))); };
        first_pnl = read("pnl_first"); last_pnl = read("pnl_last");
        min_pnl = read("pnl_min"); max_pnl = read("pnl_max");
        first_spent = read("spent_first"); last_spent = read("spent_last");
        min_spent = read("spent_min"); max_spent = read("spent_max");
        pnl_min_ms = j.at("pnl_min_ms"); pnl_max_ms = j.at("pnl_max_ms");
        spent_min_ms = j.at("spent_min_ms"); spent_max_ms = j.at("spent_max_ms");
        require(!active || (bin >= 0 && last_ms >= first_ms), "invalid checkpoint chart");
        if (detailed) {
            const auto& extra = j.at("detail"); orders = extra.at("orders").get<std::array<std::uint64_t, 8>>();
            first_dd = scale->encode(checkpoint_number(extra.at("dd_first")));
            last_dd = scale->encode(checkpoint_number(extra.at("dd_last")));
            min_dd = scale->encode(checkpoint_number(extra.at("dd_min")));
            max_dd = scale->encode(checkpoint_number(extra.at("dd_max")));
            dd_min_ms = extra.at("dd_min_ms"); dd_max_ms = extra.at("dd_max_ms");
        }
    }
};
struct Record {
    std::int64_t timestamp; std::uint32_t source; std::array<std::uint32_t, 4> prices;
    std::array<Integer, 4> coefficients;
};
struct Block {
    // A dense minute window for ranked daily replays. Zero cannot be a valid
    // price. Missing cells never produce a quote or count toward coverage.
    using Prices = std::array<std::uint32_t, 4>;
    std::vector<Prices> columns;
    std::vector<std::size_t> last_slot;
    std::int64_t origin = 0;
    std::size_t column_stride = 0, observations = 0;
    std::size_t count() const { return column_stride ? observations : records.size(); }
    std::int64_t group_ms(std::size_t group) const {
        const auto ix = group_offsets[group];
        return column_stride ? origin + static_cast<std::int64_t>(ix) * minute_ms : records[ix].timestamp;
    }
    std::size_t record_capacity_bytes() const {
        return columns.capacity() * sizeof(Prices) + records.capacity() * sizeof(Record);
    }
    std::vector<Record> records; std::vector<std::uint64_t> positions;
    std::vector<std::size_t> group_offsets;
    std::vector<unsigned> group_venue_masks;
    std::size_t coefficient_heap_estimate = 0;
    bool filled = false;
    std::size_t decoded_bytes() const { return records.size() * sizeof(Record) + coefficient_heap_estimate; }
    std::size_t capacity_bytes_estimate() const {
        return record_capacity_bytes() + last_slot.capacity() * sizeof(std::size_t) + coefficient_heap_estimate +
            group_offsets.capacity() * sizeof(std::size_t) + group_venue_masks.capacity() * sizeof(unsigned) +
            positions.capacity() * sizeof(std::uint64_t);
    }
};

// The dispatcher prepares each hour once for all workers. Pair ownership and
// the selected top remain local to each configuration.
struct SelectionObservation {
    selection::Feature feature;
    double protected_score = 0;
    Rational raw_anchor, rounded_anchor;
    std::int64_t sqrt_weight = 0;
};
#include "portfolio_peer_reader.inc"

struct SelectionHour {
    std::int64_t timestamp = -1;
    std::vector<SelectionObservation> observations;
    std::array<std::vector<std::size_t>, 2> ranked;
};
struct SelectionBoundary {
    std::size_t group;
    std::shared_ptr<const SelectionHour> hour;
};
std::int64_t selection_sqrt_weight(std::int64_t weight) {
    const auto radicand = weight * 1000000000000LL;
    auto root = static_cast<std::int64_t>(std::sqrt(static_cast<double>(radicand)));
    while ((root + 1) * (root + 1) <= radicand) ++root;
    while (root * root > radicand) --root;
    return root;
}
double selection_protected_score(const selection::Feature& f) {
    return f.sigma7 * (1 - f.T7) / (1 + f.DD30 / std::max(f.sigma7, 1e-8));
}

// The same hourly price, rules and geometric step recur across top sizes and
// rankings. Keep one bounded cache per replay, never cached financial state.
struct SelectionLadderCache {
    struct Entry {
        std::uint64_t key = 0;
        Rational cost;
    };
    static constexpr std::size_t entries_per_stripe = 512;
    std::array<Entry, entries_per_stripe * 128> entries;
    std::array<std::mutex, 128> locks;
};

struct Configuration {
    bool delay_buy = false, stability_audit = false;
    bool strict_grid = false, skip_crossed = false;
    unsigned resting_grid_buys = 1;
    JointTape joint;
    J phase_audit;
    #include "sweep_balance_observer.inc"
    #include "sweep_limit_orders.inc"
    #include "sweep_buy_age.inc"
    #include "sweep_rank_exit.inc"
    #include "sweep_position_tp.inc"
    bool low_before_high = false;
    bool selection_control = false;
    unsigned stale_entry_depth_quarters = 0;
    Rational stale_first_factor;
    std::int64_t mature_global_after_days = 0, third_buy_pause_days = 0;
    std::string id, encoded_id, trade_buffer;
    Rational step, tp, ratio, tp_factor, floor_factor;
    unsigned grid_depth_pct = 60;
    bool explicit_grid_depth = false;
    const std::vector<Rational>* factors = nullptr;
    unsigned grid_index = 20;
    std::vector<Pair> pairs;
    Metrics total;
    std::vector<Metrics> venues;
    unsigned exchange_tp_half_percent = 0, global_tp_half_percent = 0;
    bool aggregate_reporting = false;
    bool require_current_quotes = false;
    bool record_month_reserves = false;
    J month_end_reserves = J::array();
    std::size_t open_positions = 0;
    std::array<std::size_t, 7> venue_open_positions {};
    bool performance_enabled = false;
    bool detail_enabled = false;
    unsigned performance_spent_mask = 0;
    std::vector<Performance> performance;
    std::vector<std::int64_t> venue_performance_starts, venue_performance_ends;
    std::int64_t performance_window_end = 0;
    std::int64_t next_performance_month = 0;
    Cycle global_cycle;
    std::vector<Cycle> venue_cycles;
    std::vector<std::pair<std::size_t, std::size_t>> venue_pair_ranges;
    J pair_fingerprint;
    std::vector<Chart> charts;
    std::vector<J> pending_series, pending_trades;
    Digest digest {};
    bool trace = false, trade_trace = false;
    bool chart_enabled = true;
    std::size_t chart_pair_index = std::numeric_limits<std::size_t>::max();
    std::uint64_t traced = 0;
    bool render_cache_enabled = true;
    std::uint64_t render_cache_hits = 0, render_cache_misses = 0, render_cache_bypasses = 0;
    bool grid_cache_enabled = true;
    std::uint64_t grid_cache_hits = 0, grid_cache_misses = 0, grid_cache_bypasses = 0;
    std::int64_t chart_origin = 0, chart_width = 1;
    double worker_seconds = 0;
    double last_worker_seconds = 0;
    bool pair_monthly_enabled = false;
    std::vector<PairMonthState> pair_months;
    std::int64_t pair_month_start = 0, next_pair_month = 0;
    unsigned pair_month_ordinal = 0;
    std::vector<std::size_t> exposure_asset;
    std::vector<WindowExposure> exposure;
    ExposureShare exposure_venue_share;
    unsigned exposure_dirty_venues = 0;
    #include "sweep_monthly_holding.inc"
    #include "portfolio_selection.inc"

    void bind_exposure(const std::vector<Source>& sources) {
        std::map<std::string_view, std::size_t> assets;
        exposure_asset.reserve(sources.size());
        if (selection_k) {
            for (const auto& state : allocations) exposure_asset.push_back(state.asset);
        } else for (const auto& source : sources) {
                const std::string_view symbol(source.symbol);
                const auto base = symbol.substr(0, symbol.find('/'));
                exposure_asset.push_back(assets.try_emplace(base, assets.size()).first->second);
            }
        exposure.resize(venues.size() + 1);
        for (auto& scope : exposure) {
            scope.assets.resize(selection_k ? selection_assets.size() : assets.size());
            scope.observed_at = chart_origin;
        }
    }
    void change_exposure(const Pair& pair, const Integer& delta) {
        const auto asset = exposure_asset[static_cast<std::size_t>(&pair - pairs.data())];
        const auto& source = *pair.source;
        auto& all = exposure[0];
        auto& venue = exposure[source.venue_index + 1];
        if (!all.asset_share.complete()) all.change(asset, delta * source.to_total);
        if (!venue.asset_share.complete()) venue.change(asset, delta * source.to_venue);
        exposure_dirty_venues |= 1U << source.venue_index;
    }
    void observe_exposure(std::int64_t timestamp) {
        if (!exposure_dirty_venues) return;
        exposure[0].observe(total, timestamp, open_positions);
        const bool venue_peak_possible = !exposure_venue_share.complete();
        Integer largest_venue;
        for (std::size_t i = 0; i < venues.size(); ++i) {
            if (exposure_dirty_venues & (1U << i))
                exposure[i + 1].observe(venues[i], timestamp, venue_open_positions[i]);
            if (venue_peak_possible) largest_venue = std::max(largest_venue, venues[i].spent * venue_to_portfolio[i]);
        }
        if (venue_peak_possible) exposure_venue_share.observe(largest_venue, total.spent);
        exposure_dirty_venues = 0;
    }
    J exposure_checkpoint() const {
        require(!exposure_dirty_venues, "cannot checkpoint an unobserved exposure phase");
        J scopes = J::array();
        for (const auto& scope : exposure) scopes.push_back(scope.save());
        return J::array({exposure_venue_share.save(), std::move(scopes)});
    }
    void restore_exposure(const J& state) {
        require(state.is_array() && state.size() == 2 && state.at(1).size() == exposure.size(),
                "invalid exposure checkpoint roster");
        exposure_venue_share.restore(state.at(0));
        for (std::size_t i = 0; i < exposure.size(); ++i) {
            const auto& metrics = i == 0 ? total : venues[i - 1];
            exposure[i].restore(state.at(1).at(i), metrics, chart_origin, performance_window_end);
            require(exposure[i].peak_positions >= (i == 0 ? open_positions : venue_open_positions[i - 1]),
                    "invalid exposure checkpoint peak positions");
        }
        for (const auto& pair : pairs) if (pair.metrics.spent.sign()) change_exposure(pair, pair.metrics.spent);
        exposure_dirty_venues = 0;
    }
    J exposure_report(std::int64_t end, const std::vector<std::string>& venue_names) const {
        struct Ending {
            Integer draining;
            std::int64_t oldest = -1, oldest_draining = -1;
        };
        std::vector<Ending> ending(exposure.size());
        const auto count_open = [&](std::size_t scope, const Integer& coefficient, const Pair& pair) {
            auto& row = ending[scope];
            const auto age = end - pair.entry_ms;
            row.oldest = std::max(row.oldest, age);
            if (selection_k && !allocation(pair).allowed) {
                row.draining += pair.metrics.spent * coefficient;
                row.oldest_draining = std::max(row.oldest_draining, age);
            }
        };
        for (const auto& pair : pairs) if (pair.quantity.sign()) {
            count_open(0, pair.source->to_total, pair);
            count_open(pair.source->venue_index + 1, pair.source->to_venue, pair);
        }
        const auto row = [&](std::size_t i, const Metrics& metrics, std::size_t positions) {
            auto report = exposure[i].report(metrics, end);
            report["end_open_positions"] = positions;
            report["end_oldest_open_ms"] = ending[i].oldest < 0 ? J(nullptr) : J(ending[i].oldest);
            report["end_draining_spent"] = metrics.render(ending[i].draining);
            report["end_oldest_draining_ms"] = ending[i].oldest_draining < 0 ? J(nullptr) : J(ending[i].oldest_draining);
            return report;
        };
        auto overall = row(0, total, open_positions);
        overall["peak_venue_cost_share"] = exposure_venue_share.report();
        J scoped = J::array();
        for (std::size_t i = 0; i < venues.size(); ++i) {
            auto report = row(i + 1, venues[i], venue_open_positions[i]);
            report["venue"] = venue_names[i];
            scoped.push_back(std::move(report));
        }
        return {{"schema", "grid-exposure-v1"}, {"total", std::move(overall)}, {"venues", std::move(scoped)}};
    }

    void pair_decision(std::size_t index, PairDecision reason) {
        if (!pair_monthly_enabled) return;
        const auto& pair = pairs[index];
        if (reason < PairDecision::CycleRefused && !pair.quantity.sign() &&
            (selection_epoch + selection_review_ms <= pair.source->first_ms ||
                selection_epoch > pair.source->last_ms))
            return;
        pair_months[index].count(reason);
    }
    void pair_selection_change(std::size_t index, std::int64_t timestamp, bool enabled) {
        if (!pair_monthly_enabled) return;
        // A pending BUY backed by a saved reserve remains observable across
        // recovery, even before the first quote refreshes transient order flags.
        pair_months[index].eligibility(enabled, pair_reserves[index].sign() > 0, timestamp);
    }
    void advance_pair_months(std::int64_t timestamp) {
        while (timestamp >= next_pair_month) {
            require(pair_month_ordinal < 2400, "pair-month history exceeds bounded research capacity");
            for (std::size_t i = 0; i < pairs.size(); ++i)
                pair_months[i].advance(pairs[i], pair_month_ordinal, pair_month_start, next_pair_month);
            ++pair_month_ordinal;
            pair_month_start = next_pair_month;
            next_pair_month = month_boundary(pair_month_start, true);
        }
    }
    J pair_month_report(std::int64_t end) const {
        J scopes = J::array();
        for (std::size_t i = 0; i < pairs.size(); ++i)
            scopes.push_back(pair_months[i].report(pairs[i], i, selection_k != 0, pair_month_ordinal,
                pair_month_start, end));
        return {{"schema", "grid-pair-months-v1"}, {"start_ms", chart_origin}, {"end_ms", end},
            {"fields", {"ordinal", "p", "rp", "pnl", "fees", "peak_spent", "spent", "quantity", "value",
                "last_ms", "buy_count", "sell_count", "decisions"}},
            {"decision_fields", {"allowed_ms", "admitted", "cancelled", "no_features", "other_venue",
                "invalid_ladder", "outside_top", "cycle_refused", "limit_refused"}},
            {"pairs", std::move(scopes)}};
    }
    void restore_pair_months(const J& state) {
        require(state.is_array() && state.size() == 3 && state.at(2).size() == pairs.size(),
                "invalid pair-month checkpoint roster");
        pair_month_start = state.at(0);
        pair_month_ordinal = state.at(1);
        require(pair_month_ordinal <= 2400, "pair-month checkpoint exceeds calendar capacity");
        auto expected = chart_origin;
        for (unsigned i = 0; i < pair_month_ordinal; ++i) expected = month_boundary(expected, true);
        require(pair_month_start == expected && pair_month_start <= performance_window_end,
                "invalid pair-month checkpoint month");
        next_pair_month = month_boundary(pair_month_start, true);
        for (std::size_t i = 0; i < pairs.size(); ++i)
            pair_months[i].restore(state.at(2).at(i), pairs[i], selection_k != 0, pair_month_ordinal, pair_month_start);
    }
    void bind_scales(const std::vector<Source>& sources, const Scale& total_scale, const std::vector<Scale>& venue_scales) {
        total.scale = &total_scale; charts[0].scale = &total_scale;
        for (std::size_t i = 0; i < venues.size(); ++i) {
            venues[i].scale = &venue_scales[i]; charts[i + 1].scale = &venue_scales[i];
        }
        for (std::size_t i = 0; i < pairs.size(); ++i) {
            pairs[i].source = &sources[i]; pairs[i].metrics.scale = &sources[i].money_scale;
            pairs[i].limit_accounting = limit_orders;
        }
        if (chart_pair_index < pairs.size()) charts.back().scale = &sources[chart_pair_index].money_scale;
        if (performance_enabled) {
            performance.resize(venues.size() + 1);
            performance[0].start(chart_origin, total);
            venue_performance_starts.assign(venues.size(), chart_origin);
            venue_performance_ends.assign(venues.size(), performance_window_end);
            if (require_current_quotes) {
                venue_performance_starts.assign(venues.size(), performance_window_end);
                venue_performance_ends.assign(venues.size(), chart_origin);
                std::vector<std::int64_t> venue_firsts(venues.size(), performance_window_end);
                std::vector<bool> observed(venues.size());
                for (const auto& source : sources) {
                    const auto venue = source.venue_index;
                    venue_firsts[venue] = std::min(venue_firsts[venue], source.first_ms);
                    if (source.last_ms < chart_origin || source.first_ms >= performance_window_end) continue;
                    observed[venue] = true;
                    venue_performance_starts[venue] = std::min(venue_performance_starts[venue],
                        std::clamp(source.first_ms, chart_origin, performance_window_end));
                    venue_performance_ends[venue] = std::max(venue_performance_ends[venue],
                        std::clamp(source.last_ms + minute_ms, chart_origin, performance_window_end));
                }
                for (std::size_t i = 0; i < venues.size(); ++i) if (!observed[i]) {
                    const auto empty_at = venue_firsts[i] < chart_origin ? chart_origin : performance_window_end;
                    venue_performance_starts[i] = venue_performance_ends[i] = empty_at;
                }
            }
            for (std::size_t i = 0; i < venues.size(); ++i) {
                require(venue_performance_starts[i] <= venue_performance_ends[i], "invalid venue research calendar");
                performance[i + 1].start(venue_performance_starts[i], venues[i]);
            }
            next_performance_month = performance[0].next_month;
            if (detail_enabled) {
                for (auto& scope : performance) scope.detailed = true;
                for (auto& chart : charts) chart.detailed = true;
            }
        }
        if (pair_monthly_enabled) {
            pair_months.resize(sources.size());
            pair_month_start = chart_origin;
            next_pair_month = month_boundary(chart_origin, true);
            bind_exposure(sources);
        }
        bind_balances(sources);
        venue_pair_ranges.assign(venues.size(), {sources.size(), 0});
        for (std::size_t i = 0; i < sources.size(); ++i) {
            auto& range = venue_pair_ranges[sources[i].venue_index];
            range.first = std::min(range.first, i); range.second = i + 1;
        }
    }
    Configuration(const J& j, std::size_t source_count, std::size_t venue_count, bool tracing,
                  std::int64_t origin, std::int64_t end, std::int64_t width, bool aggregate_matrix = false, bool buy_age_study = false)
      : id(j.at("id")), step(read_number(j.at("step_pct")) / Rational(100)),
        tp(read_number(j.at("tp_pct")) / Rational(100)), ratio(Rational(1) - step), tp_factor(Rational(1) + tp),
        pairs(source_count), venues(venue_count), aggregate_reporting(aggregate_matrix),
        performance_window_end(end), venue_cycles(venue_count), charts(venue_count + 1), trace(tracing),
        chart_origin(origin), chart_width(width) {
        require(!id.empty() && id.size() <= 128 && step >= Rational(".005") && step <= Rational(".10") &&
                tp >= Rational(".02") && tp <= Rational(".15"), "configuration outside approved parameter range");
        explicit_grid_depth = j.contains("grid_depth_pct");
        if (explicit_grid_depth) {
            const auto depth = read_number(j.at("grid_depth_pct"));
            bool allowed = false;
            for (unsigned value = 30; value <= 60; value += 5) if (depth == Rational(value)) {
                grid_depth_pct = value; allowed = true; break;
            }
            require(allowed, "grid depth outside approved 30..60 percent five-point matrix");
        }
        floor_factor = Rational(static_cast<std::int64_t>(100 - grid_depth_pct)) / Rational(100);
        configure_additions(j, buy_age_study);
        configure_rank_exit(j, buy_age_study);
        configure_position_tp(j, buy_age_study);
        const auto aggregate_tp = [&](const char* field) -> unsigned {
            if (!j.contains(field) || j.at(field).is_null()) return 0;
            require(aggregate_matrix, "aggregate TP requires aggregate_tp_v1 matrix");
            const auto value = read_number(j.at(field)) * Rational(2);
            if (buy_age_study && std::string_view(field) == "global_tp_pct" && value == Rational(2)) return 2;
            for (unsigned half_percent = 4; half_percent <= 30; ++half_percent)
                if (value == Rational(static_cast<std::int64_t>(half_percent))) return half_percent;
            throw Error("aggregate TP outside approved 2..15 percent half-point matrix");
        };
        exchange_tp_half_percent = aggregate_tp("exchange_tp_pct");
        global_tp_half_percent = aggregate_tp("global_tp_pct");
        if (aggregate_matrix) {
            require(step * Rational(200) == (step * Rational(200)).rounded(Rational(1), false) &&
                    tp * Rational(200) == (tp * Rational(200)).rounded(Rational(1), false), "configuration outside approved half-point matrix");
            for (unsigned i = 0; i < 20; ++i)
                if (step * Rational(200) == Rational(static_cast<std::int64_t>(i) + 1)) { grid_index = i; break; }
        }
        encoded_id = J(id).dump(); trade_buffer.reserve(1024);
    }
    void bind_frozen_profile(const J& row) {
        const auto& mature = row.at("mature_global_tp_v1");
        const auto& days = mature.at("days");
        const auto age = days.get<std::uint64_t>();
        const auto& depth = row.at("stale_first_buy_depth_pct");
        const auto depth_pct = depth.is_string() ? read_number(depth) :
            depth.is_number_integer() && depth == 15 ? Rational(15) : Rational();
        const bool has_pause = row.contains("slow_third_buy_pause_days");
        constexpr std::array<unsigned, 5> exchange_targets {19, 21, 22, 23, 25};
        require(step == Rational(".10") && tp == Rational(".025") && grid_depth_pct == 50 &&
            std::binary_search(exchange_targets.begin(), exchange_targets.end(), exchange_tp_half_percent) &&
            global_tp_half_percent == 15 && mature.is_object() && mature.size() == 2 &&
            days.is_number_unsigned() && (age == 0 || age == 150 || age == 180) &&
            read_number(mature.at("tp_pct")) == Rational("7.375") &&
            row.at("stale_first_buy_age_days") == 70 &&
            (depth_pct == Rational(15) || depth_pct == Rational("15.75") || depth_pct == Rational(16)) &&
            row.at("stale_first_buy_only_first_entry_v1") == true &&
            read_number(row.at("stale_initial_position_tp_pct")) == Rational(4) &&
            row.at("first_coin_tp_unlock_v1") == true && row.at("first_coin_tp_unlock_age_days") == 30 &&
            row.at("first_coin_tp_sample_age_at_entry") == true && row.at("slow_third_buy_cap_v1") == true &&
            row.at("slow_third_buy_days") == 6 &&
            (!has_pause || (row.at("slow_third_buy_pause_days").is_number_unsigned() &&
                row.at("slow_third_buy_pause_days") == 21)) &&
            row.size() == 16U + has_pause + row.contains("portfolio_selection_v1"),
            "unsupported frozen LIMIT control profile");
        selection_control = true;
        mature_global_after_days = static_cast<std::int64_t>(age);
        third_buy_pause_days = has_pause ? 21 : 0;
        stale_entry_depth_quarters = depth_pct == Rational(15) ? 60U : depth_pct == Rational("15.75") ? 63U : 64U;
        stale_first_factor = Rational(400 - static_cast<std::int64_t>(stale_entry_depth_quarters)) / Rational(400);
    }
    std::pair<Rational, std::uint32_t> next_level(Pair& pair, const Source& source,
                                                  const Rational& preceding, unsigned& level) {
        const auto& rules = source.rules;
        const auto selected_step = selected_cycle_step(pair);
        const auto index = selected_step ? selected_step * 2 - 1 : grid_index;
        const auto* prepared = index < 20 ? source.grid_products[index] : nullptr;
        const auto& levels = selected_step ? selection_factors->at(selected_step - 1) : *factors;
        for (;;) {
            ++level;
            require(level <= 184, "geometric bound exceeded");
            require(factors != nullptr, "missing precomputed geometric multipliers");
            const auto& factor = levels.at(level);
            auto computed = prepared ? grid_level(*prepared, pair.anchor, level, grid_cache_enabled,
                grid_cache_hits, grid_cache_misses, grid_cache_bypasses) :
                std::pair<Rational, std::uint32_t>{rules.significant ? rules.round(pair.anchor * factor) :
                    units::rounded_product(pair.anchor, factor, rules.price_tick), 0};
            const auto& price = computed.first;
            if (price.sign() <= 0 || price < pair.floor) return {Rational(), 0};
            if (price == preceding || (selected_step && price > preceding)) continue;
            require(price < preceding, "non-descending BUY price");
            if (!selection_level_fits(pair, source, price)) {
                pair_decision(static_cast<std::size_t>(&pair - pairs.data()), PairDecision::LimitRefused);
                return {Rational(), 0};
            }
            if (!prepared) computed.second = buy_cutoff(price);
            return computed;
        }
    }
    void next_buy(Pair& pair, const Source& source, const Rational& preceding) {
        pair.balance_order_dirty = true;
        if (!pair.lower.empty()) {
            auto& next = pair.lower.front();
            pair.level = next.level; pair.buy = std::move(next.price);
            pair.buy_bits = buy_cutoff(pair.buy); pair.above_buy_bits = sell_cutoff(pair.buy);
            pair.posted_ms = next.posted_ms; pair.posted_bits = next.posted_bits;
            pair.lower.erase(pair.lower.begin());
            pair.refill = true;
            return;
        }
        if (strict_grid) pair.withdraw_buy();
        const unsigned cap = addition_limit(pair);
        if (pair.additions_expired || (cap && pair.capped_position_buys > cap)) {
            clear_pending_addition(pair);
            return;
        }
        std::tie(pair.buy, pair.buy_bits) = next_level(pair, source, preceding, pair.level);
        if (strict_grid && pair.buy_bits) pair.above_buy_bits = sell_cutoff(pair.buy);
    }
    void post_grid(Pair& p, const Source& source, std::int64_t now, std::uint32_t bits) {
        if (!p.buy_bits || now < p.buy_not_before || !selection_buy_allowed(p) ||
            p.additions_expired || pair_exit_blocks_buy(p, source.venue_index)) return;
        if (p.posted_bits) {
            // The current observation must reach all older eligible levels
            // before we can replenish. Never insert a BUY above the quote.
            if (!p.refill || bits < p.above_buy_bits) return;
        } else {
            while (bits < p.above_buy_bits) {
                if (!skip_crossed) return;
                const auto previous = p.buy;
                next_buy(p, source, previous);
                if (!p.buy_bits) return;
            }
            p.posted_ms = now; p.posted_bits = bits;
        }
        if (resting_grid_buys > 1) {
            // An already accepted head is strictly below the observed
            // quote. The remaining distinct grid levels are lower still.
            auto level = p.lower.empty() ? p.level : p.lower.back().level;
            while (p.lower.size() + 1 < resting_grid_buys) {
                const auto& previous = p.lower.empty() ? p.buy : p.lower.back().price;
                auto [price, cutoff] = next_level(p, source, previous, level);
                if (!cutoff) break;
                p.lower.push_back({level, std::move(price), now, bits});
            }
            p.refill = false;
        }
        p.balance_order_dirty = true;
    }
    void fill(Pair& pair, const Source& source, std::int64_t timestamp, bool is_buy,
              const Rational& price, const Integer& quantity_lots, const Integer& cost_per_lot,
              const char* exit_scope = nullptr, std::uint32_t sale_bits = 0) {
        const auto cost_units = cost_per_lot * quantity_lots;
        const auto fee_units = cost_units / Integer(500);
        // nlohmann's canonical map-key order and numeric/string encodings are
        // preserved, without allocating a JSON tree for every research fill.
        trade_buffer.resize(SHA256_DIGEST_LENGTH);
        const auto* cached = render_cache_enabled ? rendered_trade(source, price, quantity_lots, cost_per_lot,
            cost_units, fee_units, render_cache_hits, render_cache_misses, render_cache_bypasses) : nullptr;
        trade_buffer += "{\"config_id\":"; trade_buffer += encoded_id;
        trade_buffer += ",\"cost\":\"";
        if (cached) trade_buffer += cached->cost; else source.money_scale.append(trade_buffer, cost_units);
        if (exit_scope) { trade_buffer += "\",\"exit_scope\":\""; trade_buffer += exit_scope; }
        if (cached) trade_buffer += cached->tail;
        else {
            trade_buffer += "\",\"fee\":\""; source.money_scale.append(trade_buffer, fee_units);
            trade_buffer += "\",\"price\":\""; units::append_ratio(trade_buffer, price);
            trade_buffer += "\",\"quantity\":\""; source.quantity_scale.append(trade_buffer, quantity_lots * source.quantity_coefficient);
            trade_buffer += '"';
        }
        if (exit_scope) { trade_buffer += ",\"quote_timestamp_ms\":"; trade_buffer += std::to_string(pair.last_ms); }
        trade_buffer += ",\"sequence\":"; trade_buffer += std::to_string(pair.metrics.buys + pair.metrics.sells + 1);
        trade_buffer += is_buy ? ",\"side\":\"BUY\",\"source_id\":" : ",\"side\":\"SELL\",\"source_id\":";
        trade_buffer += source.encoded_id;
        trade_buffer += ",\"timestamp_ms\":"; trade_buffer += std::to_string(timestamp); trade_buffer += '}';
        chain(pair.digest, trade_buffer); chain(digest, trade_buffer);
        if (trace) {
            require(++traced <= trace_limit, "validation trade trace limit exceeded");
            pending_trades.push_back(J::parse(trade_buffer.begin() + SHA256_DIGEST_LENGTH, trade_buffer.end()));
        }
        if (trade_trace) pending_series.push_back({{"kind", "trade_v1"},
            {"trade", J::parse(trade_buffer.begin() + SHA256_DIGEST_LENGTH, trade_buffer.end())}});
        if (balance_enabled) balances[0].dirty = balances[source.venue_index + 1].dirty = true;
        if (!holding_clocks.empty())
            holding_fill(source.venue_index, timestamp, (is_buy ? cost_units : -pair.metrics.spent) * source.to_venue, is_buy);
        if (portfolio_phases) {
            if (stability_audit) {
                const bool seed = is_buy && pair.level == 0;
                const auto kind = is_buy ? (seed ? "seed" : "grid") :
                    (exit_scope ? exit_scope : (pair.rank_reduced_sell ? "reduced" : "individual"));
                require(current_mark && (is_buy ? purchase_permitted(pair, timestamp) &&
                        !pair_exit_blocks_buy(pair, source.venue_index) &&
                        quantity_lots == source.rules.minimum(cost_per_lot, source.minimum_cost_units) &&
                        (seed ? *current_mark <= cost_per_lot : *current_mark < cost_per_lot) :
                        *current_mark > cost_per_lot && quantity_lots == pair.quantity &&
                        (exit_scope || cost_units - fee_units > pair.metrics.spent + pair.metrics.spent / Integer(500))),
                        "invalid order eligibility, minimum lot, crossing or individual TP");
                phase_audit.push_back(J::array({kind, source.money_scale.render(*current_mark),
                    number(source.rules.amount_tick), quantity_lots.str(),
                    allocation(pair).enabled_ms, pair.rank_grace_until}));
                if (strict_grid) {
                    const bool grid = is_buy && !seed;
                    const auto& reserve = pair_reserves.at(static_cast<std::size_t>(&pair - pairs.data()));
                    require(!grid || (pair.posted_ms >= (resting_grid_buys > 1 ? 0 : pair.buy_not_before) &&
                        pair.posted_ms < timestamp && pair.posted_bits >= pair.above_buy_bits &&
                        reserve == (pair.lower.empty() ? cost_units : resting_quote(pair, source))),
                        "grid BUY without an earlier funded limit below a fresh quote");
                    phase_audit.back().push_back(grid ? pair.posted_ms : std::int64_t{-1});
                    phase_audit.back().push_back(grid ?
                        source.money_scale.render((*source.price_coefficient)(pair.posted_bits)) : "0");
                    if (resting_grid_buys > 1) {
                        phase_audit.back().push_back(grid ? source.money_scale.render(reserve) : "0");
                        phase_audit.back().push_back(grid ? 1U + pair.lower.size() : 0U);
                    }
                }
            }
            const auto delta = is_buy ? cost_units : -pair.metrics.spent;
            phase_fills.push_back(J::array({source.id, is_buy, number(price), source.money_scale.render(delta)}));
        }
        if (is_buy && position_tp != PositionTp::Ordinary && pair.quantity.sign() > 0) pair.tp_has_addition = true;
        pair.metrics.fees += fee_units;
        if (pair.rank_grace_until) {
            if (is_buy) ++rank_buy_fills;
            end_rank_grace(pair);
        }
        if (!is_buy) {
            if (pair.rank_observed) {
                rank_event(pair, timestamp, "fill", J::array({number(price), exit_scope ? exit_scope :
                    pair.rank_reduced_sell ? "reduced" : "individual"}));
                pair.rank_observed = false;
            }
            if (!exit_scope && pair.rank_reduced_sell) ++reduced_closures;
            pair.rank_target = RankTarget::Ordinary; pair.rank_reduced_sell = false;
        }
        if (is_buy) {
            if (strict_grid) {
                pair.buy_not_before = timestamp - timestamp % minute_ms + minute_ms;
                if (pair.lower.empty()) pair.withdraw_buy();
            }
            if (performance_enabled) performance_spent_mask |= 1U << source.venue_index;
            if (pair.quantity.sign() == 0) {
                pair.entry_ms = timestamp;
                if (addition_age_ms) addition_deadlines.insert(addition_deadline(pair));
                mark_selection_position(pair, true);
                if (require_current_quotes || limit_orders) { ++open_positions; ++venue_open_positions[source.venue_index]; }
            }
            if (selection_control && pair.profile_buys < 3 && ++pair.profile_buys == 3 &&
                timestamp / minute_ms - pair.entry_ms / minute_ms >= 6 * 1440)
                pair.third_buy_ms = timestamp;
            pair.quantity += quantity_lots;
            if (const unsigned cap = addition_limit(pair)) {
                require(pair.capped_position_buys <= cap, "filled BUY exceeds position cap");
                ++pair.capped_position_buys;
            }
            pair.metrics.spent += cost_units;
            ++pair.metrics.buys;
            if (pair_monthly_enabled) {
                auto& peak = pair_months[static_cast<std::size_t>(&pair - pairs.data())].spent_peak;
                peak = std::max(peak, pair.metrics.spent);
                change_exposure(pair, cost_units);
            }
            if (limit_orders && balance_enabled) balance_buy_event(pair, source, *current_mark, timestamp, cost_units);
        } else {
            if (strict_grid) pair.withdraw_buy();
            if (limit_orders) {
                require(quantity_lots == pair.accepted_sell_lots && quantity_lots == pair.quantity,
                        "SELL fill exceeds accepted order or position");
                pair.accepted_sell_lots = Integer();
            }
            if (performance_enabled) {
                const auto net = cost_units - pair.metrics.spent - fee_units - pair.metrics.spent / Integer(500);
                performance[0].closed(net * source.to_total);
                performance[source.venue_index + 1].closed(net * source.to_venue);
                if (pair_monthly_enabled) {
                    auto& pair_month = pair_months[static_cast<std::size_t>(&pair - pairs.data())];
                    pair_month.rp += net;
                    if (net.sign() > 0) pair_month.profit += net;
                    change_exposure(pair, -pair.metrics.spent);
                }
            }
            pair.metrics.realized += cost_units - pair.metrics.spent;
            pair.metrics.longest = std::max(pair.metrics.longest, timestamp - pair.entry_ms);
            if (require_current_quotes || limit_orders) {
                require(open_positions > 0 && venue_open_positions[source.venue_index] > 0,
                        "open-position counter underflow");
                --open_positions; --venue_open_positions[source.venue_index];
            }
            if (addition_age_ms) {
                if (!pair.additions_expired) addition_deadlines.erase(addition_deadline(pair));
                pair.additions_expired = false;
            }
            pair.deferred_buy_ms = 0;
            ++pair.metrics.sells; pair.quantity = Integer(); pair.metrics.spent = Integer();
            pair.capped_position_buys = 0;
            pair.tp_has_addition = false;
            mark_selection_position(pair, false);
            if (limit_orders && balance_enabled) balance_sell_event(pair, source, *current_mark, timestamp);
            if (selection_control) {
                if (!exit_scope) pair.coin_tp = true;
                pair.profile_buys = 0; pair.third_buy_ms = 0; pair.initial_tp = false;
            }
            if (!exit_scope) {
                place_cycle_grid(pair, source, price, timestamp);
                if (strict_grid) post_grid(pair, source, timestamp, sale_bits);
                if (limit_orders && balance_enabled)
                    balance_order_event(pair, source, *current_mark, timestamp, purchase_permitted(pair, timestamp));
            }
            pair.sell = Rational(); pair.sell_bits = last_float + 1;
        }
    }
    void place_cycle_grid(Pair& pair, const Source& source, const Rational& anchor, std::int64_t timestamp) {
        if (!plan_selection_cycle(pair, anchor, false, timestamp)) {
            pair.buy = Rational(); pair.buy_bits = 0; pair.reseed = true; pair.balance_order_dirty = true;
            return;
        }
        pair.anchor = anchor; pair.floor = anchor * floor_factor; pair.level = 0;
        if (selection_control) pair.anchor_ms = timestamp;
        next_buy(pair, source, anchor);
    }
    std::int64_t holding_tp_ms = 0;
    unsigned holding_tp_half = 0;
    Rational holding_tp_factor;
    std::array<std::uint64_t, 2> holding_tp_counts {};
    Rational basket_tp_price(const Pair& p, const Source& source, bool mature) const {
        auto target = p.initial_tp ? Rational("1.04") : tp_factor;
        if (mature && holding_tp_factor < target) target = holding_tp_factor;
        return source.rules.round(source.money_scale.decode(p.metrics.spent) / p.exact_quantity() * target, true);
    }
    void age_working_sell(Pair& p, const Source& source, const Integer& mark, std::int64_t previous, std::int64_t now) {
        if (!p.quantity.sign()) return;
        const auto deadline = p.entry_ms + holding_tp_ms;
        if (previous >= deadline || now < deadline) return;
        ++holding_tp_counts[0];
        const auto price = basket_tp_price(p, source, true);
        // Keep an existing valid order when tick rounding yields the same price.
        // Every permitted basket TP is strictly profitable after both fees.
        if (!(price < p.sell)) return;
        const auto unit = source.money_scale.encode(price * source.rules.amount_tick);
        if (p.quantity < source.rules.minimum_lots || unit * p.quantity < source.minimum_cost_units) return;
        p.sell = price; p.sell_bits = sell_cutoff(price);
        accept_individual_sell(p, source, mark, now);
        ++holding_tp_counts[1];
    }
    void point(std::size_t source_index, const Source& source, std::uint32_t bits,
               const Integer& coefficient, std::int64_t timestamp) {
        auto& pair = pairs[source_index];
        if (strict_grid && pair.buy_bits && (!pair.posted_bits || pair.refill) && bits < pair.sell_bits)
            post_grid(pair, source, timestamp, bits);
        const bool posting = pair.deferred_buy_ms && timestamp >= pair.deferred_buy_ms &&
            selection_buy_allowed(pair);
        if (posting) {
            pair.deferred_buy_ms = 0;
            pair.balance_order_dirty = true;
        }
        const bool allowed = !posting && purchase_permitted(pair, timestamp) && (!selection_k ||
            !pair.quantity.sign() || pair.rank_grace_until > timestamp || timestamp > allocation(pair).enabled_ms);
        if (selection_control && allowed && !pair.quantity.sign() && !pair.entry_ms && pair.level == 1 &&
            pair.buy_bits && bits <= pair.buy_bits && timestamp / minute_ms - pair.anchor_ms / minute_ms >= 70 * 1440) {
            const auto deep = source.rules.round(pair.anchor * stale_first_factor);
            require(deep <= pair.buy, "old BUY grid replacement moved the limit up");
            if (deep.sign() <= 0 || deep < pair.floor) {
                pair.buy = Rational(); pair.buy_bits = 0; pair.balance_order_dirty = true;
            } else if (selection_level_fits(pair, source, deep)) {
                pair.buy = deep; pair.buy_bits = buy_cutoff(deep); pair.balance_order_dirty = true;
            }
        }
        // Most flat observations need only time metadata. This does not skip a crossing.
        const bool may_trade = (allowed && (!pair.started || pair.reseed || (pair.buy_bits != 0 && bits <= pair.buy_bits))) ||
            (pair.quantity.sign() > 0 && bits >= pair.sell_bits);
        if (!may_trade && pair.last_bits == bits) {
            pair.last_ms = timestamp;
            if (pair.quantity.sign() > 0) pair.metrics.longest = std::max(pair.metrics.longest, timestamp - pair.entry_ms);
            total.longest = std::max(total.longest, pair.metrics.longest);
            venues[source.venue_index].longest = std::max(venues[source.venue_index].longest, pair.metrics.longest);
            return;
        }
        if (!may_trade && pair.quantity.sign() == 0) {
            pair.last_bits = bits; pair.last_ms = timestamp;
            return;
        }
        if (!may_trade) {
            if (limit_orders && pair.quantity != pair.accepted_sell_lots) pair.balance_order_dirty = true;
            const bool rising = bits > pair.last_bits;
            auto value = pair.quantity * coefficient;
            const auto change = value - pair.metrics.value;
            pair.metrics.value = std::move(value); pair.last_bits = bits; pair.last_ms = timestamp;
            pair.metrics.longest = std::max(pair.metrics.longest, timestamp - pair.entry_ms);
            pair.metrics.observe_price(timestamp, rising);
            auto& venue = venues[source.venue_index];
            source.add_mark_change(change, total.value, venue.value);
            total.longest = std::max(total.longest, pair.metrics.longest);
            venue.longest = std::max(venue.longest, pair.metrics.longest);
            return;
        }
        const auto before_value = pair.metrics.value;
        const auto before_spent = may_trade ? pair.metrics.spent : Integer();
        const auto before_realized = may_trade ? pair.metrics.realized : Integer();
        const auto before_fees = may_trade ? pair.metrics.fees : Integer();
        const auto before_buys = pair.metrics.buys, before_sells = pair.metrics.sells;
        if (limit_orders && balance_enabled) balance_before_point(pair, source, coefficient, timestamp);
        const auto set_sell_after_buy = [&] {
            pair.sell = basket_tp_price(pair, source, holding_tp_ms && pair.last_ms - pair.entry_ms >= holding_tp_ms);
            if (position_tp != PositionTp::Ordinary && lower_position_tp(pair, timestamp))
                cap_position_sell(pair, source);
            if (pair.rank_target == RankTarget::Active) pair.sell = rank_sell_price(pair, source, pair.sell);
            pair.sell_bits = sell_cutoff(pair.sell);
            if (limit_orders) accept_individual_sell(pair, source, coefficient, timestamp);
            if (pair.rank_observed && pair.rank_reduced_sell && pair.accepted_sell_lots.sign())
                rank_event(pair, timestamp, "replacement", number(pair.sell));
        };
        if (allowed && (!pair.started || pair.reseed)) {
            const bool seed = !selection_control;
            const auto observed = Float32Price{bits}.exact();
            const auto price = seed ? seed_limit_price(source, observed) : observed;
            if (price.sign() <= 0 || !plan_selection_cycle(pair, price, seed, timestamp, bits)) {
                pair.last_ms = timestamp; pair.last_bits = bits;
                if (limit_orders && balance_enabled) balance_after_point();
                return;
            }
            const auto seed_cost = seed_coefficient(source, price, coefficient);
            pair.started = true; pair.reseed = false; pair.level = 0; pair.anchor = price; pair.floor = price * floor_factor;
            if (selection_control) pair.anchor_ms = timestamp;
            if (seed) {
                const auto seed_lots = source.rules.minimum(seed_cost, source.minimum_cost_units);
                if (limit_orders && balance_enabled) balance_seed_order(pair, source, seed_lots * seed_cost, coefficient, timestamp);
                fill(pair, source, timestamp, true, price, seed_lots, seed_cost);
                if (limit_orders) set_sell_after_buy();
            }
            next_buy(pair, source, price);
            if (delay_buy && !strict_grid && seed && pair.buy_bits)
                pair.deferred_buy_ms = timestamp - timestamp % minute_ms + minute_ms;
            if (limit_orders && balance_enabled)
                balance_order_event(pair, source, coefficient, timestamp, purchase_permitted(pair, timestamp));
        }
        while (allowed && purchase_permitted(pair, timestamp) && pair.buy_bits != 0 && bits <= pair.buy_bits) {
            const auto executed = pair.buy;
            const auto cost_per_lot = source.money_scale.encode(executed * source.rules.amount_tick);
            if (selection_control && !pair.entry_ms && pair.level == 1 &&
                timestamp / minute_ms - pair.anchor_ms / minute_ms >= 70 * 1440)
                pair.initial_tp = executed < source.rules.round(pair.anchor * selection_levels(selected_cycle_step(pair)).at(1));
            fill(pair, source, timestamp, true, executed, source.rules.minimum(cost_per_lot, source.minimum_cost_units), cost_per_lot);
            if (limit_orders) set_sell_after_buy();
            next_buy(pair, source, executed);
            if (delay_buy && !strict_grid && pair.buy_bits)
                pair.deferred_buy_ms = timestamp - timestamp % minute_ms + minute_ms;
            if (limit_orders && balance_enabled)
                balance_order_event(pair, source, coefficient, timestamp, purchase_permitted(pair, timestamp));
        }
        if (!limit_orders && pair.metrics.buys != before_buys) set_sell_after_buy();
        if (pair.quantity.sign() > 0 && bits >= pair.sell_bits) {
            const auto cost_per_lot = source.money_scale.encode(pair.sell * source.rules.amount_tick);
            fill(pair, source, timestamp, false, pair.sell, pair.quantity, cost_per_lot, nullptr, bits);
        }
        pair.metrics.value = pair.quantity * coefficient; pair.last_bits = bits; pair.last_ms = timestamp;
        if (pair.quantity.sign() > 0) pair.metrics.longest = std::max(pair.metrics.longest, timestamp - pair.entry_ms);
        const bool traded = pair.metrics.buys != before_buys || pair.metrics.sells != before_sells;
        if (traded) pair.metrics.update_cash_basis();
        pair.metrics.observe(timestamp);
        const auto value_change = pair.metrics.value - before_value;
        const auto spent_change = traded ? pair.metrics.spent - before_spent : Integer();
        const auto realized_change = traded ? pair.metrics.realized - before_realized : Integer();
        const auto fees_change = traded ? pair.metrics.fees - before_fees : Integer();
        const std::array<std::pair<Metrics*, const Integer*>, 2> aggregates {{
            {&total, &source.to_total}, {&venues[source.venue_index], &source.to_venue}}};
        for (auto [aggregate, factor] : aggregates) {
            if (traded) {
                aggregate->spent += spent_change * *factor;
                aggregate->realized += realized_change * *factor;
                aggregate->fees += fees_change * *factor;
                aggregate->buys += pair.metrics.buys - before_buys; aggregate->sells += pair.metrics.sells - before_sells;
                aggregate->update_cash_basis();
            }
            if (value_change.sign() != 0) aggregate->value += value_change * *factor;
            aggregate->longest = std::max(aggregate->longest, pair.metrics.longest);
        }
        if (traded && aggregate_reporting) {
            global_cycle.invalidate(); venue_cycles[source.venue_index].invalidate();
        }
        if (limit_orders && balance_enabled) balance_after_point();
    }
    void flush_chart(std::size_t index) {
        if (!chart_enabled || !charts[index].active) return;
        auto item = charts[index].save(); item["config_id"] = id; item["scope_index"] = index;
        pending_series.push_back(std::move(item)); charts[index].active = false;
        require(pending_series.size() <= (balance_series ? 2001U + 3U * 4096U : 2001U) * charts.size(),
                "chart output bound exceeded");
    }
    void chart(std::size_t index, const Metrics& metrics, std::int64_t timestamp, const Integer& pnl) {
        if (balance_enabled) observe_balance(index, metrics, timestamp, pnl);
        if (!chart_enabled) return;
        if (detail_enabled && index < performance.size()) performance[index].observe_drawdown(metrics, timestamp);
        const auto bin = (timestamp - chart_origin) / chart_width;
        auto& c = charts[index];
        if (c.active && bin != c.bin) flush_chart(index);
        const bool first = !c.active;
        const bool lower_pnl = first || pnl < c.min_pnl, higher_pnl = first || pnl > c.max_pnl;
        const bool lower_spent = first || metrics.spent < c.min_spent, higher_spent = first || metrics.spent > c.max_spent;
        if (!c.active) {
            c.active = true; c.bin = bin; c.first_ms = timestamp;
            c.first_pnl = c.min_pnl = c.max_pnl = pnl;
            c.first_spent = c.min_spent = c.max_spent = metrics.spent;
            c.pnl_min_ms = c.pnl_max_ms = c.spent_min_ms = c.spent_max_ms = timestamp;
        }
        c.last_ms = timestamp; c.last_pnl = pnl; c.last_spent = metrics.spent;
        if (pnl < c.min_pnl) { c.min_pnl = pnl; c.pnl_min_ms = timestamp; }
        if (pnl > c.max_pnl) { c.max_pnl = pnl; c.pnl_max_ms = timestamp; }
        if (metrics.spent < c.min_spent) { c.min_spent = metrics.spent; c.spent_min_ms = timestamp; }
        if (metrics.spent > c.max_spent) { c.max_spent = metrics.spent; c.spent_max_ms = timestamp; }
        if (detail_enabled) {
            const auto order = ++c.orders[1];
            if (first) c.orders[0] = order;
            if (lower_pnl) c.orders[2] = order;
            if (higher_pnl) c.orders[3] = order;
            if (lower_spent) c.orders[4] = order;
            if (higher_spent) c.orders[5] = order;
            const auto drawdown = metrics.pnl_peak - pnl;
            if (first) c.first_dd = drawdown;
            c.last_dd = drawdown;
            if (first || drawdown < c.min_dd) { c.min_dd = drawdown; c.dd_min_ms = timestamp; c.orders[6] = order; }
            if (first || drawdown > c.max_dd) { c.max_dd = drawdown; c.dd_max_ms = timestamp; c.orders[7] = order; }
        }
    }
    void prepare_limit_reentry(Pair& pair, const Source& source, const Rational* sale, std::int64_t timestamp) {
        if (selection_control) {
            if (sale) { pair.reseed = false; place_cycle_grid(pair, source, *sale, timestamp); }
            return;
        }
        pair.reseed = true; pair.buy = Rational(); pair.sell = Rational();
        pair.buy_bits = 0; pair.sell_bits = last_float + 1; pair.balance_order_dirty = true;
    }
    void sync_limit_reentry(Pair& pair, const Source& source, std::int64_t timestamp) {
        pair.balance_order_dirty = true;
        if (pair.last_bits != 0)
            balance_order_event(pair, source, (*source.price_coefficient)(pair.last_bits), timestamp,
                purchase_permitted(pair, timestamp));
    }
    void close_scope(const std::vector<Source>& sources, std::int64_t timestamp, std::size_t venue_index) {
        if (record_tp_signals) {
            const auto month = month_boundary(timestamp, false);
            if (tp_signal_months.empty() || tp_signal_months.back().first != month)
                tp_signal_months.emplace_back(month, std::array<std::uint64_t, 8>{});
            ++tp_signal_months.back().second[venue_index == venues.size() ? 0 : venue_index + 1];
        }
        if (limit_orders) { start_limit_scope(sources, timestamp, venue_index); return; }
        const bool global = venue_index == venues.size();
        const auto [begin, end] = global ? std::pair<std::size_t, std::size_t>{0, pairs.size()} : venue_pair_ranges[venue_index];
        for (auto i = begin; i < end; ++i) {
            auto& pair = pairs[i]; const auto& source = sources[i];
            if (pair.quantity.sign() > 0) {
                require(pair.last_bits != 0, "aggregate exit lacks an observed price");
                require(!require_current_quotes || pair.last_ms == timestamp,
                        "aggregate exit requires a current quote for every open position");
                const auto before_spent = pair.metrics.spent, before_value = pair.metrics.value;
                const auto price = Float32Price{pair.last_bits}.exact();
                const auto coefficient = (*source.price_coefficient)(pair.last_bits);
                const auto cost = pair.quantity * coefficient, fee = cost / Integer(500);
                fill(pair, source, timestamp, false, price, pair.quantity, coefficient, global ? "global" : "venue");
                pair.metrics.value = Integer(); pair.metrics.update_cash_basis(); pair.metrics.observe(timestamp);
                const auto realized_change = cost - before_spent;
                const std::array<std::pair<Metrics*, const Integer*>, 2> aggregates {{
                    {&total, &source.to_total}, {&venues[source.venue_index], &source.to_venue}}};
                for (auto [aggregate, factor] : aggregates) {
                    aggregate->spent -= before_spent * *factor; aggregate->value -= before_value * *factor;
                    aggregate->realized += realized_change * *factor; aggregate->fees += fee * *factor;
                    aggregate->update_cash_basis();
                    ++aggregate->sells; aggregate->longest = std::max(aggregate->longest, pair.metrics.longest);
                }
                global_cycle.invalidate(); venue_cycles[source.venue_index].invalidate();
            }
            // This includes empty and not-yet-observed pairs. A later real
            // observation, never the retained mark, supplies the next seed.
            pair.reseed = true; pair.buy = Rational(); pair.sell = Rational();
            pair.buy_bits = 0; pair.sell_bits = last_float + 1;
        }
        if (balance_enabled) for (auto i = begin; i < end; ++i) {
            pairs[i].balance_order_dirty = true;
            balance_sync_order(pairs[i], sources[i]);
        }
        if (global) {
            global_cycle.reset(total, timestamp);
            for (std::size_t i = 0; i < venues.size(); ++i) venue_cycles[i].reset(venues[i], timestamp);
        } else venue_cycles[venue_index].reset(venues[venue_index], timestamp);
    }
    J cycle_report() const {
        J venue_states = J::array();
        for (std::size_t i = 0; i < venues.size(); ++i) venue_states.push_back(venue_cycles[i].report(venues[i]));
        auto global_state = global_cycle.report(total);
        if (limit_orders) {
            global_state["exiting"] = global_cycle.exiting;
            global_state["open_positions"] = open_positions;
            if (release_global_pairs) global_state["pending_original_positions"] = pending_global_count;
            for (std::size_t i = 0; i < venues.size(); ++i) {
                venue_states[i]["exiting"] = venue_cycles[i].exiting;
                venue_states[i]["open_positions"] = venue_open_positions[i];
                if (release_global_pairs) venue_states[i]["pending_original_positions"] = pending_global_by_venue[i];
                if (release_venue_pairs) venue_states[i]["pending_venue_positions"] = pending_venue_by_venue[i];
            }
        }
        J report {{"global", std::move(global_state)}, {"venues", std::move(venue_states)}};
        if (independent_minute_cycles) report["independent_minute_tp_cycles_v1"] = true;
        if (!sell_wait.empty()) {
            J state = J::array();
            for (const auto& w : sell_wait) state.push_back(w.checkpoint());
            report["filled_sell_wait_v1"] = std::move(state);
        }
        if (record_exit_episodes) report["exit_episode_state_v1"] = exit_episode_state();
        if (record_tp_signals) report["monthly_tp_signals_v1"] = tp_signal_months;
        if (!holding_clocks.empty()) report["monthly_holding_v1"] = holding_checkpoint();
        if (record_trade_days) report["monthly_trade_days_v1"] = trade_days_report();
        if (record_month_reserves) report["month_end_reserves_v1"] = month_end_reserves;
        return report;
    }
    void advance_performance(std::int64_t timestamp) {
        if (!performance_enabled || timestamp < next_performance_month) return;
        if (!holding_clocks.empty())
            for (auto edge = next_performance_month; edge <= timestamp; edge = month_boundary(edge, true))
                close_holding_month(edge);
        if (record_month_reserves) {
            for (auto edge = next_performance_month; edge <= timestamp; edge = month_boundary(edge, true)) {
                J reserves = J::array();
                for (std::size_t i = 0; i < balances.size(); ++i) {
                    const auto& scale = *(i == 0 ? total : venues[i - 1]).scale;
                    reserves.push_back(scale.render(balances[i].quote_used));
                }
                month_end_reserves.push_back(J::array({edge, std::move(reserves)}));
            }
        }
        performance[0].advance(timestamp, total);
        for (std::size_t i = 0; i < venues.size(); ++i)
            performance[i + 1].advance(std::min(timestamp, venue_performance_ends[i]), venues[i]);
        next_performance_month = performance[0].next_month;
    }
    J performance_report(std::int64_t end, const std::vector<std::string>& venue_names) const {
        J scoped = J::array();
        for (std::size_t i = 0; i < venues.size(); ++i) {
            auto row = performance[i + 1].report(std::min(end, venue_performance_ends[i]), venues[i]);
            row["venue"] = venue_names[i]; scoped.push_back(std::move(row));
        }
        return {{"schema", "grid-monthly-performance-v2"}, {"total", performance[0].report(end, total)}, {"venues", std::move(scoped)}};
    }
    J performance_save() const {
        J rows = J::array(); for (const auto& scope : performance) rows.push_back(scope.save()); return rows;
    }
    void process(const Block& block, const std::vector<Source>& sources,
                 const std::vector<SelectionBoundary>& selection_boundary) {
        const auto began = Clock::now();
        joint.reset();
        std::size_t selection_cursor = 0;
        const bool columnar = block.column_stride != 0;
        Block quotes;
        const Block& view = columnar ? quotes : block;
        std::vector<std::size_t> active;
        // Until the next ranking or exit boundary an empty, disabled pair
        // cannot trade. Only its most recent observation is visible. Restore
        // that observation before anything can read it, including checkpoints.
        const auto sync_marks = [&](std::size_t slot, unsigned price_phase, unsigned phase) {
            for (std::size_t i = 0; i < pairs.size(); ++i) {
                auto n = std::min(block.last_slot[i], slot + 1);
                if (!n) continue;
                const auto* col = block.columns.data() + i * block.column_stride;
                while (n && !col[n - 1][0]) --n;
                if (!n) continue;
                const auto at = n - 1;
                const auto t = block.origin + static_cast<std::int64_t>(at) * minute_ms +
                    static_cast<std::int64_t>(at == slot ? phase : 3U) * 1000;
                auto& p = pairs[i];
                if (t <= p.last_ms) continue;
                require(!p.quantity.sign() && !allocations[i].allowed, "missing active price");
                p.last_bits = col[at][at == slot ? price_phase : 3U]; p.last_ms = t;
            }
        };
        const auto refresh = [&] {
            active.clear();
            for (std::size_t i = 0; i < pairs.size(); ++i) {
                if (!block.last_slot[i]) continue;
                const auto& p = pairs[i];
                if (allocations[i].allowed || p.quantity.sign() || p.balance_order_dirty || p.balance_buy_permitted ||
                    p.rank_grace_until || p.rank_target != RankTarget::Ordinary)
                    active.push_back(i);
            }
        };
        for (std::size_t group = 0; group + 1 < block.group_offsets.size(); ++group) {
            const auto group_time = block.group_ms(group);
            const auto slot = block.group_offsets[group];
            const auto begin = columnar ? std::size_t{0} : slot;
            auto end = block.group_offsets[group + 1];
            bool rebuild = columnar && group == 0;
            if (addition_age_ms || !rank_deadlines.empty()) expire_additions(group_time);
            if (pair_monthly_enabled && group_time >= next_pair_month)
                advance_pair_months(group_time);
            if (selection_k && selection_cursor < selection_boundary.size() &&
                    selection_boundary[selection_cursor].group == group) {
                if (columnar && group) sync_marks(block.group_offsets[group - 1], 3, 3);
                update_selection(group_time, selection_boundary[selection_cursor].hour.get());
                rebuild = columnar;
                ++selection_cursor;
            }
            for (unsigned phase = 0; phase < 4; ++phase) {
                const auto timestamp = group_time + static_cast<std::int64_t>(phase) * 1000;
                const auto price_phase = low_before_high && (phase == 1 || phase == 2) ? 3 - phase : phase;
                if (phase && (addition_age_ms || !rank_deadlines.empty())) expire_additions(timestamp);
                advance_performance(timestamp);
                performance_spent_mask = 0;
                const auto fills_before = selection_k ? total.buys + total.sells : 0;
                std::size_t quoted_open_positions = 0;
                std::array<std::size_t, 7> venue_quoted_open_positions {};
                const auto sells_before = total.sells;
                if (columnar && (rebuild || !phase)) {
                    if (rebuild) { refresh(); rebuild = false; }
                    quotes.records.clear();
                    for (auto i : active) {
                        const auto& prices = block.columns[i * block.column_stride + slot];
                        if (!prices[0]) continue;
                        auto& r = quotes.records.emplace_back();
                        r.source = static_cast<std::uint32_t>(i); r.timestamp = group_time;
                        r.prices = prices;
                        for (unsigned k = 0; k < 4; ++k) {
                            if (k && prices[k] == prices[0]) r.coefficients[k] = r.coefficients[0];
                            else r.coefficients[k] = (*sources[i].price_coefficient)(prices[k]);
                        }
                    }
                    end = quotes.records.size();
                }
                if (limit_orders && balance_series) balance_phase_marks(view, begin, end, price_phase, timestamp);
                for (auto row = begin; row < end; ++row) {
                    const auto& r = view.records[row];
                    if (row == balance_next_row) balance_consume_mark(sources[r.source], end);
                    if (!limit_orders || !process_limit_point(r.source, sources[r.source], r.prices[price_phase],
                                                              r.coefficients[price_phase], timestamp)) {
                        const auto previous = pairs[r.source].last_ms;
                        point(r.source, sources[r.source], r.prices[price_phase], r.coefficients[price_phase], timestamp);
                        if (pairs[r.source].rank_target == RankTarget::Pending)
                            apply_pending_rank_sell(pairs[r.source], sources[r.source], r.coefficients[price_phase], timestamp);
                        if (position_tp_uses_age()) review_position_age(pairs[r.source], sources[r.source],
                            r.coefficients[price_phase], previous, timestamp);
                        if (holding_tp_ms) age_working_sell(pairs[r.source], sources[r.source],
                            r.coefficients[price_phase], previous, timestamp);
                    }
                    if (balance_enabled) {
                        auto& pair = pairs[r.source];
                        if (pair.balance_order_dirty) balance_sync_order(pair, sources[r.source], purchase_permitted(pair, timestamp));
                        else if (selection_control && pair.balance_buy_permitted != purchase_permitted(pair, timestamp) &&
                                 !pair_exit_blocks_buy(pair, sources[r.source].venue_index))
                            balance_sync_order(pair, sources[r.source], purchase_permitted(pair, timestamp));
                    }
                    // Count during the existing event walk, after ordinary
                    // trades. EOF positions remain in open_positions but
                    // cannot manufacture a fresh quote from their retained mark.
                    if (require_current_quotes && pairs[r.source].quantity.sign() > 0 &&
                        !pairs[r.source].detached_global_sell &&
                        !(independent_minute_cycles && pairs[r.source].pending_global_sell)) {
                        ++quoted_open_positions;
                        if (!independent_minute_cycles || !pairs[r.source].pending_venue_sell)
                            ++venue_quoted_open_positions[sources[r.source].venue_index];
                    }
                }
                if (portfolio_phases && !phase_fills.empty()) {
                    pending_series.push_back({{"kind", "portfolio_phase_v1"}, {"config_id", id},
                        {"at", timestamp}, {"spent", total.render(total.spent)}, {"fills", std::move(phase_fills)}});
                    if (stability_audit) {
                        pending_series.back()["audit"] = std::move(phase_audit);
                        phase_audit = nullptr;
                    }
                    phase_fills = nullptr;
                }
                const auto total_pnl = total.pnl();
                if (performance_enabled && performance_spent_mask != 0) {
                    performance[0].observe_spent(total, timestamp);
                    for (std::size_t venue = 0; venue < venues.size(); ++venue)
                        if ((performance_spent_mask & (1U << venue)) != 0)
                            performance[venue + 1].observe_spent(venues[venue], timestamp);
                }
                total.observe(timestamp, total_pnl); chart(0, total, timestamp, total_pnl);
                if (chart_pair_index < pairs.size() && pairs[chart_pair_index].started) {
                    const auto& selected = pairs[chart_pair_index].metrics;
                    chart(charts.size() - 1, selected, timestamp, selected.pnl());
                }
                if (!aggregate_reporting) {
                    for (std::size_t venue = 0; venue < venues.size(); ++venue) {
                        if (!chart_enabled && (block.group_venue_masks[group] & (1U << venue)) == 0) {
                            if (balance_series) observe_balance(venue + 1, venues[venue], timestamp, venues[venue].pnl());
                            continue;
                        }
                        const auto venue_pnl = venues[venue].pnl();
                        venues[venue].observe(timestamp, venue_pnl); chart(venue + 1, venues[venue], timestamp, venue_pnl);
                    }
                    if (exposure_dirty_venues) observe_exposure(timestamp);
                    continue;
                }
                bool global_exit = false;
                std::array<bool, 7> venue_exits {};
                const auto cycle_start = global_cycle.last_exit_ms ? global_cycle.last_exit_ms : chart_origin;
                global_cycle.observe(total, timestamp, global_tp_half_percent,
                    selection_control && timestamp / minute_ms - cycle_start / minute_ms >= mature_global_after_days * 1440);
                // Stale marks are an upper bound for a zero-valued missing quote.
                // Re-sum only on a possible signal. Never alter the actual balances.
                auto reached = [&](Cycle& cycle, const Metrics& metrics, const Integer& pnl,
                                   unsigned target, bool complete, std::size_t scope) {
                    if (complete || !require_current_quotes) return cycle.triggered(metrics, pnl, target);
                    const bool global = scope == venues.size();
                    if (!zero_missing_quotes(global) || !cycle.triggered(metrics, pnl, target)) return false;
                    Integer fresh;
                    for (auto row = begin; row < end; ++row) {
                        const auto i = view.records[row].source;
                        const auto& source = sources[i];
                        if ((!global && source.venue_index != scope) || pairs[i].quantity.sign() == 0 ||
                            pairs[i].detached_global_sell) continue;
                        fresh += pairs[i].metrics.value * (global ? source.to_total : source.to_venue);
                    }
                    return cycle.triggered(metrics, pnl, target, &fresh);
                };
                global_exit = reached(global_cycle, total, total_pnl, global_tp_half_percent,
                                      quoted_open_positions + global_cycle.detached_count == open_positions, venues.size());
                for (std::size_t venue = 0; venue < venues.size(); ++venue) {
                    if (!chart_enabled && (block.group_venue_masks[group] & (1U << venue)) == 0) {
                        if (balance_series) observe_balance(venue + 1, venues[venue], timestamp, venues[venue].pnl());
                        continue;
                    }
                    const auto venue_pnl = venues[venue].pnl();
                    venues[venue].observe(timestamp, venue_pnl); chart(venue + 1, venues[venue], timestamp, venue_pnl);
                    venue_cycles[venue].observe(venues[venue], timestamp, exchange_tp_half_percent);
                    if (!global_exit && (!limit_orders || !venue_exit_blocked(venue)))
                        venue_exits[venue] = reached(venue_cycles[venue], venues[venue], venue_pnl,
                            exchange_tp_half_percent, venue_quoted_open_positions[venue] + venue_cycles[venue].detached_count ==
                            venue_open_positions[venue], venue);
                }
                bool exited = global_exit;
                if (columnar && (global_exit ||
                        std::any_of(venue_exits.begin(), venue_exits.end(), [](bool v) { return v; }) ||
                        (total.sells != sells_before && (global_cycle.exiting ||
                            std::any_of(venue_cycles.begin(), venue_cycles.end(), [](const auto& c) { return c.exiting; }))))) {
                    sync_marks(slot, price_phase, phase);
                    rebuild = true;
                }
                if (global_exit) close_scope(sources, timestamp, venues.size());
                else for (std::size_t venue = 0; venue < venues.size(); ++venue) if (venue_exits[venue]) {
                    close_scope(sources, timestamp, venue); exited = true;
                }
                if (limit_orders) finish_ready_limit_scopes(sources, timestamp);
                if (selection_k && total.buys + total.sells != fills_before) observe_selection(timestamp, true);
                if (exposure_dirty_venues) observe_exposure(timestamp);
                if (exited) {
                    const auto after_total_pnl = total.pnl();
                    total.observe(timestamp, after_total_pnl); chart(0, total, timestamp, after_total_pnl);
                    for (std::size_t venue = 0; venue < venues.size(); ++venue) if (global_exit || venue_exits[venue]) {
                        const auto after_venue_pnl = venues[venue].pnl();
                        venues[venue].observe(timestamp, after_venue_pnl); chart(venue + 1, venues[venue], timestamp, after_venue_pnl);
                    }
                    if (chart_pair_index < pairs.size() && pairs[chart_pair_index].started &&
                            (global_exit || venue_exits[sources[chart_pair_index].venue_index])) {
                        const auto& selected = pairs[chart_pair_index].metrics;
                        chart(charts.size() - 1, selected, timestamp, selected.pnl());
                    }
                }
                if (!joint.marks.empty()) for (std::size_t s = 0; s < balances.size(); ++s) {
                    const auto& v = balances[s];
                    if (timestamp >= v.begin && timestamp < v.end)
                        joint.sample(s, timestamp, v.candle[3], true);
                }
            }
            if (rebuild && group + 2 < block.group_offsets.size()) refresh();
        }
        if (columnar) sync_marks(block.group_offsets[block.group_venue_masks.size() - 1], 3, 3);
        last_worker_seconds = std::chrono::duration<double>(Clock::now() - began).count();
        worker_seconds += last_worker_seconds;
    }
    J save() const {
        J positions = J::array(), venue_states = J::array(), chart_states = J::array();
        for (const auto& pair : pairs) positions.push_back(pair.save());
        for (const auto& venue : venues) venue_states.push_back(venue.save());
        for (const auto& item : charts) chart_states.push_back(item.save());
        J result {{"id", id}, {"pairs", std::move(positions)}, {"total", total.save()},
            {"venues", std::move(venue_states)}, {"charts", std::move(chart_states)},
            {"trade_hash", hex(digest.data(), digest.size())}, {"traced", traced}};
        if (balance_enabled) result["balances"] = balance_save();
        if (addition_age_ms) result["addition_age_policy"] = J::array({addition_age_ms, keep_resting_addition});
        if (max_additions) result["max_additions_v1"] = max_additions;
        if (young_five_buys) result["young_five_buys_v1"] = young_five_buys;
        if (resting_grid_buys > 1) result["resting_grid_buys_v1"] = resting_grid_buys;
        if (!position_tp_name.empty()) result["position_tp_v1"] = position_tp_name;
        if (rank_exit_enabled()) { result["rank_exit_v1"] = rank_terms(); result["rank_counts"] = rank_counts(); }
        if (holding_tp_ms) result["holding_tp_counts"] = holding_tp_counts;
        if (aggregate_reporting) result["aggregate_cycles"] = cycle_report();
        if (performance_enabled) result["performance"] = performance_save();
        if (pair_monthly_enabled) {
            J rows = J::array();
            for (const auto& state : pair_months) rows.push_back(state.save(selection_k != 0));
            result["pair_monthly"] = J::array({pair_month_start, pair_month_ordinal, std::move(rows)});
            result["exposure"] = exposure_checkpoint();
        }
        if (explicit_grid_depth) result["grid_depth_pct"] = number(Rational(grid_depth_pct));
        if (selection_k) result["selection"] = selection_snapshot();
        return result;
    }
    void restore(const J& j) {
        require(j.contains("holding_tp_counts") == (holding_tp_ms != 0), "checkpoint held-position TP differs");
        if (holding_tp_ms) {
            holding_tp_counts = j.at("holding_tp_counts").get<std::array<std::uint64_t,2>>();
            require(holding_tp_counts[1] <= holding_tp_counts[0], "invalid held-position TP counts");
        }
        require(j.at("id") == id && j.at("pairs").size() == pairs.size() &&
                j.at("venues").size() == venues.size() && j.at("charts").size() == charts.size(), "checkpoint roster mismatch");
        require(j.contains("grid_depth_pct") == explicit_grid_depth &&
                (!explicit_grid_depth || checkpoint_number(j.at("grid_depth_pct")) == Rational(grid_depth_pct)),
                "checkpoint grid depth mismatch");
        for (std::size_t i = 0; i < pairs.size(); ++i) pairs[i].restore(j.at("pairs").at(i), floor_factor, review_once);
        // Derived counters are rebuilt from exact restored inventory, never
        // accepted as a second checkpoint authority for position ownership.
        require(j.contains("addition_age_policy") == (addition_age_ms != 0) &&
                (!addition_age_ms || j.at("addition_age_policy") == J::array({addition_age_ms, keep_resting_addition})),
                "checkpoint BUY age policy mismatch");
        require(j.value("position_tp_v1", std::string()) == position_tp_name, "position TP checkpoint differs");
        require(j.contains("rank_exit_v1") == rank_exit_enabled() && j.contains("rank_counts") == rank_exit_enabled(),
            "rank exit checkpoint policy mismatch");
        if (rank_exit_enabled()) {
            require(j.at("rank_exit_v1") == rank_terms(), "rank exit checkpoint settings changed");
            const auto& c = j.at("rank_counts");
            rank_offers = c.at("offers"); missing_offers = c.at("missing_offers");
            rank_buy_fills = c.at("retained_buy_fills"); reduced_closures = c.at("reduced_tp_closures");
            require(rank_buy_fills <= rank_offers && missing_offers <= rank_offers, "rank counters differ");
        }
        rank_deadlines.clear();
        addition_deadlines.clear();
        require(j.contains("max_additions_v1") == (max_additions != 0) &&
                j.value("max_additions_v1", 0U) == max_additions, "checkpoint addition cap mismatch");
        require(j.contains("young_five_buys_v1") == young_five_buys &&
                j.value("young_five_buys_v1", false) == young_five_buys, "checkpoint young BUY cap mismatch");
        require(j.contains("resting_grid_buys_v1") == (resting_grid_buys > 1) &&
                j.value("resting_grid_buys_v1", 1U) == resting_grid_buys, "checkpoint resting BUY width mismatch");
        for (const auto& p : pairs) {
            const unsigned cap = addition_limit(p);
            require((p.capped_position_buys > 0) == (cap && p.quantity.sign() > 0) &&
                    p.capped_position_buys <= cap + 1 &&
                    (p.capped_position_buys <= cap || p.buy.sign() == 0),
                    "invalid capped BUY checkpoint");
            require(!p.additions_expired || (addition_age_ms && p.quantity.sign() > 0 &&
                    (keep_resting_addition || p.buy.sign() == 0)), "invalid expired BUY checkpoint");
            if (addition_age_ms && p.quantity.sign() > 0 && !p.additions_expired)
                addition_deadlines.insert(addition_deadline(p));
        }
        open_positions = 0; venue_open_positions.fill(0);
        if (require_current_quotes || limit_orders) for (const auto& pair : pairs) if (pair.quantity.sign() > 0) {
            ++open_positions; ++venue_open_positions[pair.source->venue_index];
        }
        total.restore(j.at("total"));
        for (std::size_t i = 0; i < venues.size(); ++i) venues[i].restore(j.at("venues").at(i));
        for (std::size_t i = 0; i < charts.size(); ++i) charts[i].restore(j.at("charts").at(i));
        if (aggregate_reporting) {
            const auto& cycles = j.at("aggregate_cycles");
            require(cycles.contains("independent_minute_tp_cycles_v1") == independent_minute_cycles &&
                    cycles.value("independent_minute_tp_cycles_v1", false) == independent_minute_cycles,
                    "independent TP checkpoint policy mismatch");
            require(cycles.contains("monthly_holding_v1") == !holding_clocks.empty(), "monthly holding checkpoint policy");
            if (!holding_clocks.empty()) restore_holding(cycles.at("monthly_holding_v1"));
            require(cycles.contains("monthly_trade_days_v1") == record_trade_days, "trade day checkpoint policy");
            if (record_trade_days) restore_trade_days(cycles.at("monthly_trade_days_v1"));
            require(cycles.contains("month_end_reserves_v1") == record_month_reserves,
                    "checkpoint month-end reserve policy mismatch");
            if (record_month_reserves) {
                month_end_reserves = cycles.at("month_end_reserves_v1");
                auto edge = month_boundary(chart_origin, true);
                for (const auto& obs : month_end_reserves) {
                    require(obs.size() == 2 && obs[0] == edge && edge <= performance_window_end &&
                            obs[1].size() == 1 + venues.size(), "invalid checkpoint month-end reserves");
                    edge = month_boundary(edge, true);
                }
            }
            require(cycles.contains("monthly_tp_signals_v1") == record_tp_signals,
                    "checkpoint TP signal reporting mismatch");
            if (record_tp_signals) {
                tp_signal_months = cycles.at("monthly_tp_signals_v1").get<std::vector<TpMonth>>();
                std::int64_t previous = -1;
                for (const auto& [month, counts] : tp_signal_months) {
                    require(month > previous && month == month_boundary(month, false) &&
                            month >= month_boundary(chart_origin, false) && month < performance_window_end &&
                            std::all_of(counts.begin() + 1 + venues.size(), counts.end(), [](auto n) { return n == 0; }),
                            "checkpoint TP signal calendar mismatch");
                    previous = month;
                }
            }
            require(cycles.at("venues").size() == venues.size(), "checkpoint cycle scope mismatch");
            if (independent_minute_cycles) for (const auto& p : pairs) if (p.pending_global_sell || p.pending_venue_sell) {
                require(p.quantity.sign() > 0 && p.accepted_sell_lots == p.quantity && !p.awaiting_exit_quote &&
                        !p.detached_global_sell && p.sell.sign() > 0, "invalid independent TP inventory");
                if (p.pending_global_sell) global_cycle.detach(p.metrics, p.source->to_total);
                venue_cycles[p.source->venue_index].detach(p.metrics, p.source->to_venue);
            }
            for (const auto& p : pairs) if (p.detached_global_sell) {
                require(restart_global_minimum && !p.pending_global_sell && !p.pending_venue_sell &&
                        p.quantity.sign() > 0 && p.accepted_sell_lots == p.quantity &&
                        p.next_exit_review_ms > 0 && p.last_ms >= p.next_exit_review_ms,
                        "invalid retained global SELL");
                global_cycle.detach(p.metrics, p.source->to_total);
                venue_cycles[p.source->venue_index].detach(p.metrics, p.source->to_venue);
            }
            global_cycle.restore(cycles.at("global"), total, global_tp_half_percent);
            for (std::size_t i = 0; i < venues.size(); ++i)
                venue_cycles[i].restore(cycles.at("venues").at(i), venues[i], exchange_tp_half_percent);
            if (limit_orders) {
                restore_exit_owners(cycles);
                require(cycles.at("global").at("open_positions") == open_positions, "checkpoint global exposure count mismatch");
                for (std::size_t i = 0; i < venues.size(); ++i)
                    require(cycles.at("venues").at(i).at("open_positions") == venue_open_positions[i],
                            "checkpoint venue exposure count mismatch");
            }
        }
        if (performance_enabled) {
            require(j.at("performance").size() == performance.size(), "checkpoint performance scope mismatch");
            performance[0].restore(j.at("performance").at(0), total);
            for (std::size_t i = 0; i < venues.size(); ++i) performance[i + 1].restore(j.at("performance").at(i + 1), venues[i]);
            next_performance_month = performance[0].next_month;
            require((performance[0].months.empty() ? performance[0].current.start_ms : performance[0].months.front().start_ms)
                    == chart_origin, "checkpoint portfolio calendar mismatch");
            for (std::size_t i = 0; i < venues.size(); ++i)
                require((performance[i + 1].months.empty() ? performance[i + 1].current.start_ms :
                         performance[i + 1].months.front().start_ms) == venue_performance_starts[i] &&
                        performance[i + 1].current.start_ms <= venue_performance_ends[i] &&
                        (require_current_quotes || performance[i + 1].next_month == next_performance_month),
                        "checkpoint venue calendar mismatch");
        }
        if (balance_enabled) restore_balances(j.at("balances"));
        if (selection_k) restore_selection(j.at("selection"));
        for (auto& p : pairs) {
            require(p.lower.size() < resting_grid_buys && (!p.refill || (resting_grid_buys > 1 &&
                p.posted_ms < p.buy_not_before && p.lower.size() + 1 < resting_grid_buys)),
                "invalid resting BUY width in checkpoint");
            if (strict_grid) {
                const auto& reserve = pair_reserves.at(static_cast<std::size_t>(&p - pairs.data()));
                if (p.buy_bits) p.above_buy_bits = sell_cutoff(p.buy);
                require(!p.deferred_buy_ms && (p.metrics.buys > 0) == (p.buy_not_before > 0) &&
                    p.buy_not_before % minute_ms == 0 && p.buy_not_before <= p.last_ms + minute_ms &&
                    (p.posted_bits ? p.buy_bits && p.posted_ms >= (resting_grid_buys > 1 ? 0 : p.buy_not_before) &&
                        p.posted_ms <= p.last_ms && p.posted_bits >= p.above_buy_bits &&
                        !pair_exit_blocks_buy(p, p.source->venue_index) &&
                        (selection_buy_allowed(p) || p.rank_grace_until) &&
                        reserve.sign() > 0 && reserve == resting_quote(p, *p.source)
                        : p.posted_ms == -1 && !reserve.sign()), "inconsistent strict grid checkpoint");
                if (resting_grid_buys > 1 && p.posted_bits) {
                    auto level = p.level;
                    auto when = p.posted_ms;
                    const auto* previous = &p.buy;
                    require(level && p.buy == p.source->rules.round(p.anchor * factors->at(level)),
                            "resting BUY does not match checkpoint grid");
                    for (const auto& b : p.lower) {
                        const auto [price, cutoff] = next_level(p, *p.source, *previous, level);
                        require(cutoff && level == b.level && b.price == price && b.posted_ms >= when &&
                            b.posted_ms <= p.last_ms && b.posted_bits >= sell_cutoff(price),
                            "inconsistent lower BUY in checkpoint");
                        previous = &b.price;
                        when = b.posted_ms;
                    }
                }
            } else require(!p.buy_not_before && !p.posted_bits && p.posted_ms == -1,
                "unexpected strict grid checkpoint");
            if (p.deferred_buy_ms)
                require(delay_buy && p.quantity.sign() > 0 && p.buy_bits && !p.additions_expired &&
                    !p.rank_grace_until && p.deferred_buy_ms % minute_ms == 0 &&
                    p.deferred_buy_ms >= p.entry_ms && p.deferred_buy_ms <= p.last_ms + minute_ms &&
                    !pair_reserves.at(static_cast<std::size_t>(&p - pairs.data())).sign(),
                    "invalid deferred BUY checkpoint");
            if (p.rank_target != RankTarget::Ordinary)
                require(rank_tp_points && p.quantity.sign() > 0 && !pair_exit_blocks_buy(p, p.source->venue_index),
                    "rank TP without an owned regular position");
            require(!p.rank_observed || (rank_audit && p.quantity.sign() > 0), "unbound rank observation");
            require(p.rank_target != RankTarget::AwaitingConfirmation ||
                (rank_trigger == RankTrigger::FirstConfirmedOutside && p.rank_observed && !allocation(p).allowed),
                "invalid deferred rank confirmation");
            require(!p.rank_reduced_sell || p.rank_target == RankTarget::Active, "unbound reduced SELL");
            if (p.rank_grace_until) {
                require(rank_grace_policy != GracePolicy::Cancel && p.rank_grace_until > selection_observed &&
                    p.quantity.sign() > 0 && p.buy_bits && !p.additions_expired && !allocation(p).allowed &&
                    !pair_exit_blocks_buy(p, p.source->venue_index), "invalid retained BUY checkpoint");
                rank_deadlines.emplace(p.rank_grace_until, static_cast<std::size_t>(&p - pairs.data()));
            }
        }
        require(j.contains("pair_monthly") == pair_monthly_enabled, "pair-month checkpoint option mismatch");
        if (pair_monthly_enabled) {
            restore_pair_months(j.at("pair_monthly"));
            restore_exposure(j.at("exposure"));
            if (selection_k) for (std::size_t i = 0; i < pairs.size(); ++i)
                require((pair_months[i].allowed_since >= 0) == allocations[i].allowed,
                        "pair-month checkpoint eligibility mismatch");
        }
        digest = parse_digest(j.at("trade_hash")); traced = j.at("traced");
    }
};

#include "sweep_joint_reduce.inc"

struct ReaderTiming {
    double read_seconds = 0;
    std::uint64_t bytes = 0, refills = 0, seek_probes = 0, decoded_records = 0, prepared_prices = 0, reused_prices = 0;
    J report() const {
        return {{"read_seconds", read_seconds}, {"read_bytes", bytes}, {"buffer_refills", refills},
                {"timestamp_seek_probes", seek_probes}, {"decoded_records", decoded_records},
                {"prepared_prices", prepared_prices}, {"reused_prices", reused_prices}};
    }
};
struct Cursor {
    Source* source;
    ReaderTiming* timing;
    std::size_t buffer_records;
    std::uint64_t position = 0, buffer_start = 0;
    std::uint64_t head_position = std::numeric_limits<std::uint64_t>::max();
    Bar head{};
    std::uint32_t last_price_bits = 0;
    Integer last_coefficient;
    std::vector<std::byte> buffer;
    explicit Cursor(Source& value, std::size_t capacity, ReaderTiming& stats) : source(&value), timing(&stats), buffer_records(capacity) {}
    void seek(std::int64_t timestamp) {
        const auto began = Clock::now();
        source->check_identity();
        File file(::open(source->path.c_str(), O_RDONLY | O_CLOEXEC | O_NOFOLLOW));
        struct stat identity {};
        require(file.fd >= 0 && ::fstat(file.fd, &identity) == 0 && same_identity(source->identity, identity), "source seek identity changed");
        std::uint64_t lower = 0, upper = source->records;
        while (lower < upper) {
            const auto middle = lower + (upper - lower) / 2;
            std::array<unsigned char, 8> bytes{};
            std::size_t got = 0;
            while (got < bytes.size()) {
                const auto amount = ::pread(file.fd, bytes.data() + got, bytes.size() - got,
                    static_cast<off_t>(middle * record_bytes + got));
                if (amount < 0 && errno == EINTR) continue;
                require(amount > 0, "short timestamp seek read"); got += static_cast<std::size_t>(amount);
            }
            std::uint64_t value = 0;
            ++timing->seek_probes; timing->bytes += bytes.size();
            for (unsigned i = 0; i < bytes.size(); ++i) value |= static_cast<std::uint64_t>(bytes[i]) << (i * 8U);
            require(value <= static_cast<std::uint64_t>(max_timestamp_ms), "invalid source seek timestamp");
            if (value < static_cast<std::uint64_t>(timestamp)) lower = middle + 1; else upper = middle;
        }
        require(::fstat(file.fd, &identity) == 0 && same_identity(source->identity, identity), "source changed during seek");
        source->check_identity(); position = lower;
        timing->read_seconds += std::chrono::duration<double>(Clock::now() - began).count();
    }
    const Bar& peek() {
        require(position < source->records, "source cursor past end");
        if (head_position == position) return head;
        if (buffer.empty() || position < buffer_start || position >= buffer_start + buffer.size() / record_bytes) {
            const auto began = Clock::now();
            source->check_identity();
            File file(::open(source->path.c_str(), O_RDONLY | O_CLOEXEC | O_NOFOLLOW));
            struct stat identity {};
            require(file.fd >= 0 && ::fstat(file.fd, &identity) == 0 && same_identity(source->identity, identity), "cannot reopen unchanged source");
            const auto records = std::min<std::uint64_t>(buffer_records, source->records - position);
            buffer.resize(static_cast<std::size_t>(records) * record_bytes); buffer_start = position;
            std::size_t got = 0;
            while (got < buffer.size()) {
                const auto n = ::pread(file.fd, buffer.data() + got, buffer.size() - got,
                    static_cast<off_t>(position * record_bytes + got));
                if (n < 0 && errno == EINTR) continue;
                require(n > 0, "short source replay read"); got += static_cast<std::size_t>(n);
            }
            timing->bytes += got; ++timing->refills;
            timing->read_seconds += std::chrono::duration<double>(Clock::now() - began).count();
        }
        head = decode(std::span(buffer).subspan(static_cast<std::size_t>(position - buffer_start) * record_bytes, record_bytes));
        ++timing->decoded_records;
        head_position = position; return head;
    }
};
struct Merger {
    using Head = std::pair<std::int64_t, std::size_t>;
    ReaderTiming timing;
    std::vector<Cursor> cursors;
    std::priority_queue<Head, std::vector<Head>, std::greater<Head>> heap;
    std::int64_t start, end;
    std::uint64_t max_records, generated = 0;
    std::size_t block_bytes;
    unsigned max_groups;
    std::int64_t warmup_until;
    Merger(std::vector<Source>& sources, const std::vector<std::uint64_t>& positions,
           std::int64_t from, std::int64_t until, std::uint64_t cap, std::size_t bytes,
           unsigned groups, std::int64_t warmup, std::size_t reader_records)
      : start(from), end(until), max_records(cap), block_bytes(bytes), max_groups(groups), warmup_until(warmup) {
        cursors.reserve(sources.size());
        for (std::size_t i = 0; i < sources.size(); ++i) {
            cursors.emplace_back(sources[i], reader_records, timing); auto& cursor = cursors.back();
            if (!positions.empty()) cursor.position = positions[i];
            else if (start > sources[i].first_ms) cursor.seek(start);
            if (cursor.position < sources[i].records) {
                const auto timestamp = cursor.peek().timestamp;
                if (timestamp < end) heap.emplace(timestamp, i);
            }
        }
    }
    // Read each cursor sequentially once. A block ends before the same UTC
    // boundary for every source, so cursor positions remain checkpoint-safe.
    bool read_columns(Block& out) {
        auto first = end;
        for (auto& c : cursors)
            if (c.position < c.source->records) first = std::min(first, c.peek().timestamp);
        if (first >= end) return false;
        const auto width = std::min<std::size_t>(max_groups,
            std::max<std::size_t>(1, block_bytes / (sizeof(Block::Prices) * cursors.size())));
        const auto limit = std::min(end, first + static_cast<std::int64_t>(width) * minute_ms);
        out.origin = first; out.column_stride = width; out.observations = 0;
        out.columns.assign(cursors.size() * width, Block::Prices{});
        out.last_slot.assign(cursors.size(), 0);
        out.positions.clear(); out.group_offsets.clear(); out.group_venue_masks.clear();
        std::vector<unsigned> masks(width);
        for (std::size_t index = 0; index < cursors.size(); ++index) {
            auto& c = cursors[index];
            const auto mask = 1U << c.source->venue_index;
            auto* column = out.columns.data() + index * width;
            while (c.position < c.source->records) {
                const auto& bar = c.peek();
                if (bar.timestamp >= limit) break;
                const auto slot = static_cast<std::size_t>((bar.timestamp - first) / minute_ms);
                require(slot < width && slot >= out.last_slot[index], "source ordering changed during replay");
                for (unsigned k = 0; k < 4; ++k) column[slot][k] = bar.prices[k].bits;
                masks[slot] |= mask;
                out.last_slot[index] = slot + 1;
                ++c.position; ++out.observations;
            }
            if (c.position < c.source->records)
                require(c.peek().timestamp >= limit, "source ordering changed at window boundary");
            out.positions.push_back(c.position);
        }
        for (std::size_t slot = 0; slot < width; ++slot) {
            if (!masks[slot]) continue;
            out.group_offsets.push_back(slot);
            out.group_venue_masks.push_back(masks[slot]);
        }
        out.group_offsets.push_back(width);
        generated += out.observations;
        out.filled = limit < end && (width + 1) * sizeof(Block::Prices) * cursors.size() > block_bytes;
        return true;
    }
    bool next(Block& output) {
        if (output.column_stride) return read_columns(output);
        output.records.clear(); output.group_offsets.clear(); output.group_venue_masks.clear(); output.filled = false;
        output.coefficient_heap_estimate = 0;
        unsigned groups = 0;
        while (!heap.empty()) {
            const auto timestamp = heap.top().first;
            if (!output.records.empty()) {
                output.filled = output.decoded_bytes() >= block_bytes;
                if (output.filled || groups >= max_groups ||
                    (output.records.front().timestamp < warmup_until && timestamp >= warmup_until)) break;
            }
            std::vector<std::size_t> members;
            while (!heap.empty() && heap.top().first == timestamp) { members.push_back(heap.top().second); heap.pop(); }
            if (max_records != 0 && generated + members.size() > max_records) {
                for (auto index : members) heap.emplace(timestamp, index);
                break;
            }
            ++groups;
            output.group_offsets.push_back(output.records.size());
            unsigned venue_mask = 0;
            for (auto index : members) {
                auto& cursor = cursors[index]; const auto& bar = cursor.peek();
                venue_mask |= 1U << cursor.source->venue_index;
                Record row; row.timestamp = bar.timestamp; row.source = static_cast<std::uint32_t>(index);
                for (std::size_t phase = 0; phase < 4; ++phase) {
                    row.prices[phase] = bar.prices[phase].bits;
                    if (row.prices[phase] == cursor.last_price_bits) {
                        row.coefficients[phase] = cursor.last_coefficient; ++timing.reused_prices;
                    } else if (phase > 0 && row.prices[phase] == row.prices[0]) {
                        row.coefficients[phase] = row.coefficients[0]; ++timing.reused_prices;
                    } else {
                        row.coefficients[phase] = (*cursor.source->price_coefficient)(row.prices[phase]); ++timing.prepared_prices;
                    }
                    cursor.last_price_bits = row.prices[phase]; cursor.last_coefficient = row.coefficients[phase];
                    output.coefficient_heap_estimate += row.coefficients[phase].storage_bytes_estimate();
                }
                output.records.push_back(std::move(row)); ++cursor.position; ++generated;
                if (cursor.position < cursor.source->records) {
                    const auto following = cursor.peek().timestamp;
                    require(following > timestamp, "source ordering changed during replay");
                    if (following < end) heap.emplace(following, index);
                }
            }
            output.group_venue_masks.push_back(venue_mask);
        }
        output.positions.clear();
        for (const auto& cursor : cursors) output.positions.push_back(cursor.position);
        output.group_offsets.push_back(output.records.size());
        output.filled = output.decoded_bytes() >= block_bytes;
        return !output.records.empty();
    }
};

struct WorkerTiming {
    double wall_seconds = 0, worker_wall_seconds = 0, worker_cpu_seconds = 0, tail_wait_seconds = 0;
    void add(const WorkerTiming& other) {
        wall_seconds += other.wall_seconds; worker_wall_seconds += other.worker_wall_seconds;
        worker_cpu_seconds += other.worker_cpu_seconds; tail_wait_seconds += other.tail_wait_seconds;
    }
};
class Workers {
    std::vector<std::thread> threads_;
    mutable std::mutex mutex_;
    std::condition_variable ready_, finished_;
    std::vector<Configuration>& configurations_;
    const std::vector<Source>& sources_;
    std::function<void(std::size_t)> job_;
    std::function<void(std::exception_ptr)> on_failure_;
    std::vector<std::size_t> order_;
    std::vector<double> completion_seconds_;
    std::atomic<std::size_t> next_{0};
    std::atomic<bool> failed_{false};
    std::uint64_t generation_ = 0;
    std::size_t active_ = 0;
    bool stopping_ = false, dynamic_ = true, job_dynamic_ = true, strategy_job_ = false;
    std::exception_ptr error_;
    Clock::time_point submitted_;
    WorkerTiming last_timing_, strategy_timing_;
    const Configuration* selection_schema_ = nullptr;
    bool prepare_selection_ = false, protected_score_ = false, sqrt_weight_ = false, rounded_anchor_ = false;
    std::shared_ptr<const SelectionHour> latest_selection_hour_;
    std::vector<SelectionBoundary> selection_boundaries_;
    double selection_feature_seconds_ = 0;

    void prepare_selection_hours(const Block& block) {
        selection_boundaries_.clear();
        if (!selection_schema_) return;
        const auto began = Clock::now();
        std::int64_t previous = -1;
        for (std::size_t group = 0; group + 1 < block.group_offsets.size(); ++group) {
            const auto timestamp = block.group_ms(group);
            const auto hour = peer::epoch(timestamp, selection_schema_->selection_review_ms, selection_schema_->selection_offset_ms);
            if (selection_schema_->selection_offset_ms && hour < selection_schema_->chart_origin) continue;
            if (hour == previous) continue;
            previous = hour;
            if (prepare_selection_ && (!latest_selection_hour_ || latest_selection_hour_->timestamp != hour)) {
                auto frame = std::make_shared<SelectionHour>();
                frame->timestamp = hour;
                frame->observations.reserve(sources_.size());
                for (std::size_t i = 0; i < sources_.size(); ++i) {
                    auto& row = frame->observations.emplace_back();
                    row.feature = selection_schema_->selection_features->lookup(selection_schema_->allocations[i].feature, hour);
                    const auto& f = row.feature;
                    if ((f.flags & (selection::anchor_valid | selection::sigma_valid)) !=
                            (selection::anchor_valid | selection::sigma_valid) || !f.E || !f.P) continue;
                    row.raw_anchor = Float32Price{f.anchor_bits}.exact();
                    if (rounded_anchor_) row.rounded_anchor = sources_[i].rules.round(row.raw_anchor);
                    if (protected_score_) row.protected_score = selection_protected_score(f);
                    if (sqrt_weight_) row.sqrt_weight = selection_sqrt_weight(static_cast<std::int64_t>(f.E) * f.P);
                }
                if (sources_.size() > 256) for (std::size_t ranking = 0; ranking < 2; ++ranking) {
                    if (ranking == 1 && !protected_score_) continue;
                    auto& order = frame->ranked[ranking];
                    const auto basic = selection::anchor_valid | selection::sigma_valid;
                    const auto flags = ranking == 0 ? basic : basic | selection::trend_valid | selection::drawdown_valid;
                    for (std::size_t i = 0; i < frame->observations.size(); ++i) {
                        const auto& f = frame->observations[i].feature;
                        if ((f.flags & flags) == flags && f.E && f.P) order.push_back(i);
                    }
                    const auto score = [&](std::size_t i) {
                        const auto& row = frame->observations[i];
                        return ranking == 0 ? row.feature.sigma7 : row.protected_score;
                    };
                    std::sort(order.begin(), order.end(), [&](auto a, auto b) {
                        const auto left = score(a), right = score(b);
                        return left == right ? a < b : left > right;
                    });
                }
                latest_selection_hour_ = std::move(frame);
            }
            selection_boundaries_.push_back({group, latest_selection_hour_});
        }
        selection_feature_seconds_ += std::chrono::duration<double>(Clock::now() - began).count();
    }

    static double cpu_seconds() {
        struct rusage usage {};
        require(::getrusage(RUSAGE_THREAD, &usage) == 0, "worker CPU measurement failed");
        return static_cast<double>(usage.ru_utime.tv_sec) + static_cast<double>(usage.ru_stime.tv_sec) +
            (static_cast<double>(usage.ru_utime.tv_usec) + static_cast<double>(usage.ru_stime.tv_usec)) / 1000000.;
    }
    void fail(std::exception_ptr error) {
        std::lock_guard lock(mutex_);
        if (!error_) error_ = error;
        failed_.store(true, std::memory_order_relaxed);
    }
    void dispatch(std::vector<std::size_t> order, std::function<void(std::size_t)> job, bool dynamic, bool strategy,
                  std::function<void(std::exception_ptr)> on_failure = {}) {
        std::lock_guard lock(mutex_);
        require(active_ == 0 && !stopping_, "worker job overlap");
        order_ = std::move(order); job_ = std::move(job); on_failure_ = std::move(on_failure);
        job_dynamic_ = dynamic; strategy_job_ = strategy;
        next_.store(0, std::memory_order_relaxed); failed_.store(false, std::memory_order_relaxed);
        error_ = nullptr; last_timing_ = {}; submitted_ = Clock::now();
        active_ = threads_.size(); ++generation_; ready_.notify_all();
    }
public:
    Workers(unsigned count, std::vector<Configuration>& configurations, const std::vector<Source>& sources,
            bool dynamic = true)
      : configurations_(configurations), sources_(sources), completion_seconds_(count), dynamic_(dynamic) {
        require(count > 0 && count <= 64, "research worker count outside 1..64");
        for (const auto& config : configurations_) if (config.selection_k) {
            if (!selection_schema_ || config.selection_review_ms < selection_schema_->selection_review_ms)
                selection_schema_ = &config;
            prepare_selection_ = prepare_selection_ || config.selection_optimizations;
            protected_score_ = protected_score_ || config.selection_score == "protected";
            sqrt_weight_ = sqrt_weight_ || config.selection_weight == "sqrt";
            rounded_anchor_ = rounded_anchor_ || !config.selection_control;
        }
        threads_.reserve(count);
        try {
            for (unsigned worker = 0; worker < count; ++worker) threads_.emplace_back([this, worker, count] {
                std::uint64_t generation = 0;
                for (;;) {
                    { std::unique_lock lock(mutex_); ready_.wait(lock, [&] { return stopping_ || generation_ != generation; });
                      if (stopping_) return;
                      generation = generation_; }
                    const auto began = Clock::now();
                    double cpu_begin = 0, cpu_used = 0;
                    try {
                        cpu_begin = cpu_seconds();
                        if (job_dynamic_) {
                            while (!failed_.load(std::memory_order_relaxed)) {
                                const auto index = next_.fetch_add(1, std::memory_order_relaxed);
                                if (index >= order_.size()) break;
                                job_(order_[index]);
                            }
                        } else {
                            for (std::size_t index = worker; index < order_.size() && !failed_.load(std::memory_order_relaxed); index += count)
                                job_(order_[index]);
                        }
                        cpu_used = cpu_seconds() - cpu_begin;
                    } catch (...) {
                        const auto error = std::current_exception();
                        if (on_failure_) { try { on_failure_(error); } catch (...) {} }
                        fail(error);
                    }
                    const auto done = Clock::now();
                    { std::lock_guard lock(mutex_);
                      completion_seconds_[worker] = std::chrono::duration<double>(done - submitted_).count();
                      last_timing_.worker_wall_seconds += std::chrono::duration<double>(done - began).count();
                      last_timing_.worker_cpu_seconds += cpu_used;
                      --active_;
                      if (active_ == 0) {
                          last_timing_.wall_seconds = *std::max_element(completion_seconds_.begin(), completion_seconds_.end());
                          for (const auto ended : completion_seconds_)
                              last_timing_.tail_wait_seconds += std::max(0., last_timing_.wall_seconds - ended);
                          if (strategy_job_) strategy_timing_.add(last_timing_);
                          finished_.notify_one();
                      } }
                }
            });
        } catch (...) {
            { std::lock_guard lock(mutex_); stopping_ = true; }
            ready_.notify_all(); for (auto& worker : threads_) worker.join(); throw;
        }
    }
    Workers(const Workers&) = delete;
    ~Workers() {
        { std::lock_guard lock(mutex_); stopping_ = true; } ready_.notify_all();
        for (auto& worker : threads_) worker.join();
    }
    [[nodiscard]] std::size_t size() const noexcept { return threads_.size(); }
    [[nodiscard]] WorkerTiming last_timing() const { std::lock_guard lock(mutex_); return last_timing_; }
    [[nodiscard]] WorkerTiming strategy_timing() const { std::lock_guard lock(mutex_); return strategy_timing_; }
    [[nodiscard]] double selection_feature_seconds() const { return selection_feature_seconds_; }
    void submit(const Block& block) {
        { std::lock_guard lock(mutex_); require(active_ == 0 && !stopping_, "worker job overlap"); }
        std::vector<std::size_t> order(configurations_.size());
        for (std::size_t i = 0; i < order.size(); ++i) order[i] = i;
        if (dynamic_) std::stable_sort(order.begin(), order.end(), [&](auto a, auto b) {
            return configurations_[a].last_worker_seconds > configurations_[b].last_worker_seconds;
        });
        prepare_selection_hours(block);
        dispatch(std::move(order), [this, &block](std::size_t i) {
            configurations_[i].process(block, sources_, selection_boundaries_);
        }, dynamic_, true);
    }
    void submit_jobs(std::size_t count, std::function<void(std::size_t)> job,
                     std::function<void(std::exception_ptr)> on_failure = {}) {
        std::vector<std::size_t> order(count);
        for (std::size_t i = 0; i < count; ++i) order[i] = i;
        dispatch(std::move(order), std::move(job), true, false, std::move(on_failure));
    }
    void wait(const std::function<void()>& pulse = {}) {
        std::unique_lock lock(mutex_);
        std::exception_ptr pulse_error;
        while (active_ != 0) {
            if (!pulse) finished_.wait(lock, [&] { return active_ == 0; });
            else if (!finished_.wait_for(lock, std::chrono::seconds(1), [&] { return active_ == 0; })) {
                lock.unlock();
                try { pulse(); }
                catch (...) { pulse_error = std::current_exception(); failed_.store(true, std::memory_order_relaxed); }
                lock.lock();
            }
        }
        job_ = {}; on_failure_ = {};
        if (pulse_error) std::rethrow_exception(pulse_error);
        if (error_) std::rethrow_exception(error_);
    }
};

struct Limits {
    std::uint64_t rss = 0, available = 0, disk = 0, output = 0;
};
std::uint64_t rss_bytes() {
    std::ifstream in("/proc/self/statm"); std::uint64_t total = 0, resident = 0;
    require(bool(in >> total >> resident), "cannot inspect process RSS");
    return resident * static_cast<std::uint64_t>(::sysconf(_SC_PAGESIZE));
}
std::uint64_t available_bytes() {
    std::ifstream in("/proc/meminfo"); std::string line;
    while (std::getline(in, line)) if (line.starts_with("MemAvailable:")) {
        std::istringstream values(line.substr(13)); std::uint64_t amount = 0;
        require(bool(values >> amount), "cannot inspect available memory"); return amount * 1024;
    }
    throw Error("available memory unavailable");
}
std::uint64_t output_bytes(const fs::path& output, bool recursive = false) {
    std::uint64_t bytes = 0;
    if (recursive) {
        for (const auto& entry : fs::recursive_directory_iterator(output)) if (entry.is_regular_file()) bytes += entry.file_size();
    } else for (const auto& entry : fs::directory_iterator(output)) if (entry.is_regular_file()) bytes += entry.file_size();
    return bytes;
}
void resources(const Limits& limits, const fs::path& output, bool recursive = false) {
    if (limits.rss) require(rss_bytes() <= limits.rss, "research RSS limit exceeded");
    if (limits.available) require(available_bytes() >= limits.available, "host available-memory floor reached");
    if (limits.disk) {
        struct statvfs stats {}; require(::statvfs(output.c_str(), &stats) == 0, "disk capacity unavailable");
        require(static_cast<std::uint64_t>(stats.f_bavail) * stats.f_frsize >= limits.disk, "free-disk floor reached");
    }
    if (limits.output) require(output_bytes(output, recursive) <= limits.output, "research output limit exceeded");
}
std::string executable_hash() {
    std::ifstream input("/proc/self/exe", std::ios::binary); require(bool(input), "cannot bind research executable");
    std::string all((std::istreambuf_iterator<char>(input)), std::istreambuf_iterator<char>());
    require(all.size() <= 256U * 1024U * 1024U, "research executable size bound exceeded"); return sha(all);
}
std::string scientific_hash(J plan) {
    for (const auto* key : {"output_dir", "threads", "block_bytes", "checkpoint_seconds", "resume", "stop_after_blocks",
                            "runtime_limits", "duration_seconds", "scheduler", "max_timestamp_groups",
                            "reader_buffer_records", "audit_threads", "progress_interval_ms", "keep_results", "summary_stdout", "trade_render_cache", "grid_level_cache",
                            "selection_optimizations", "selection_profile", "tmpfs_frame_staging_v1"}) plan.erase(key);
    if (plan.contains("selection_features")) {
        auto& feature = plan.at("selection_features");
        feature.erase("path");
        if (feature.contains("parts")) for (auto& part : feature.at("parts")) part.erase("path");
    }
    return sha(plan.dump());
}
} // namespace

std::uint32_t buy_cutoff(const Rational& limit) {
    return units::strict_float32_cutoff(limit, true);
}
std::uint32_t sell_cutoff(const Rational& limit) {
    return units::strict_float32_cutoff(limit, false);
}

namespace {
struct SignalGuard {
    using Handler = void (*)(int);
    Handler interrupt_handler, terminate_handler;
    SignalGuard() : interrupt_handler(std::signal(SIGINT, signal_stop)),
                    terminate_handler(std::signal(SIGTERM, signal_stop)) { interrupted = 0; }
    ~SignalGuard() { std::signal(SIGINT, interrupt_handler); std::signal(SIGTERM, terminate_handler); }
};
struct StreamHash {
    std::unique_ptr<EVP_MD_CTX, decltype(&EVP_MD_CTX_free)> context {EVP_MD_CTX_new(), EVP_MD_CTX_free};
    std::uint64_t bytes = 0;
    StreamHash() { require(context && EVP_DigestInit_ex(context.get(), EVP_sha256(), nullptr) == 1, "checkpoint hash init failed"); }
    void add(std::string_view value) {
        require(value.size() <= std::numeric_limits<std::uint64_t>::max() - bytes, "output hash byte count overflow");
        require(EVP_DigestUpdate(context.get(), value.data(), value.size()) == 1, "checkpoint hash update failed");
        bytes += value.size();
    }
    std::string finish() const {
        std::unique_ptr<EVP_MD_CTX, decltype(&EVP_MD_CTX_free)> copy(EVP_MD_CTX_new(), EVP_MD_CTX_free);
        require(copy && EVP_MD_CTX_copy_ex(copy.get(), context.get()) == 1, "checkpoint hash copy failed");
        Digest digest {}; unsigned length = 0;
        require(EVP_DigestFinal_ex(copy.get(), digest.data(), &length) == 1 && length == digest.size(), "checkpoint hash failed");
        return hex(digest.data(), digest.size());
    }
};
std::uint64_t offset(int fd) {
    const auto result = ::lseek(fd, 0, SEEK_CUR); require(result >= 0, "output offset unavailable");
    return static_cast<std::uint64_t>(result);
}
std::string prefix_hash(int fd, std::uint64_t size, StreamHash* seed = nullptr) {
    StreamHash hash;
    std::array<char, 65536> buffer {};
    std::uint64_t position = 0;
    while (position < size) {
        const auto count = static_cast<std::size_t>(std::min<std::uint64_t>(buffer.size(), size - position));
        const auto got = ::pread(fd, buffer.data(), count, static_cast<off_t>(position));
        if (got < 0 && errno == EINTR) continue;
        require(got > 0, "checkpoint committed output prefix is missing");
        hash.add(std::string_view(buffer.data(), static_cast<std::size_t>(got))); position += static_cast<std::uint64_t>(got);
    }
    const auto result = hash.finish();
    if (seed) *seed = std::move(hash);
    return result;
}
void restore_output(int fd, std::uint64_t size, const std::string& expected = {}, StreamHash* seed = nullptr) {
    struct stat stats {};
    require(::fstat(fd, &stats) == 0 && S_ISREG(stats.st_mode) && stats.st_size >= 0 &&
            size <= static_cast<std::uint64_t>(stats.st_size) && size <= static_cast<std::uint64_t>(std::numeric_limits<off_t>::max()),
            "checkpoint output is missing or shorter than committed offset");
    const auto observed = prefix_hash(fd, size, seed);
    require(expected.empty() || observed == expected, "checkpoint committed output prefix hash mismatch");
    require(::ftruncate(fd, static_cast<off_t>(size)) == 0 && ::lseek(fd, static_cast<off_t>(size), SEEK_SET) >= 0 &&
            ::fsync(fd) == 0, "cannot restore committed output offset");
}
struct CheckpointTiming;
std::string framed_msgpack(const J& row) {
    const auto bytes = J::to_msgpack(row);
    require(!bytes.empty() && bytes.size() <= 16U * 1024U * 1024U, "detail frame exceeds bound");
    const std::string payload(reinterpret_cast<const char*>(bytes.data()), bytes.size());
    const auto digest = parse_digest(sha(payload));
    std::string frame(8, '\0');
    for (std::size_t i = 0; i < 8; ++i)
        frame[i] = static_cast<char>((static_cast<std::uint64_t>(bytes.size()) >> (8U * i)) & 255U);
    frame.append(reinterpret_cast<const char*>(digest.data()), digest.size()); frame.append(payload);
    return frame;
}
CheckpointTiming append_pending(std::vector<Configuration>& configurations, int series, int trades,
    const std::vector<std::string>& venues, Workers& workers, StreamHash* series_hash = nullptr, StreamHash* trades_hash = nullptr);
struct CheckpointTiming {
    double preparation_wall_seconds = 0, preparation_worker_wall_seconds = 0, preparation_worker_cpu_seconds = 0;
    double serialization_wait_seconds = 0, write_seconds = 0, fsync_seconds = 0;
    std::uint64_t buffer_budget_bytes = 0;
    void add(const CheckpointTiming& other) {
        preparation_wall_seconds += other.preparation_wall_seconds;
        preparation_worker_wall_seconds += other.preparation_worker_wall_seconds;
        preparation_worker_cpu_seconds += other.preparation_worker_cpu_seconds;
        serialization_wait_seconds += other.serialization_wait_seconds; write_seconds += other.write_seconds;
        fsync_seconds += other.fsync_seconds; buffer_budget_bytes = std::max(buffer_budget_bytes, other.buffer_budget_bytes);
    }
};
// Match Configuration::save().dump() exactly, including lexicographic key order,
// while retaining only one pair/chart/venue JSON object per producer at a time.
void stream_configuration(const Configuration& config, const std::function<void(std::string_view)>& append) {
    const auto item = [&](const J& value) {
        const auto encoded = value.dump();
        require(encoded.size() <= 8U * 1024U * 1024U, "checkpoint state item exceeds serialization bound");
        append(encoded);
    };
    append("{");
    if (config.addition_age_ms) { append("\"addition_age_policy\":"); item(J::array({config.addition_age_ms, config.keep_resting_addition})); append(","); }
    if (config.aggregate_reporting) { append("\"aggregate_cycles\":"); item(config.cycle_report()); append(","); }
    if (config.balance_enabled) { append("\"balances\":"); config.stream_balance_checkpoint(append); append(","); }
    append("\"charts\":[");
    for (std::size_t i = 0; i < config.charts.size(); ++i) { if (i) append(","); item(config.charts[i].save()); }
    append("]");
    if (config.holding_tp_ms) { append(",\"holding_tp_counts\":"); item(config.holding_tp_counts); }
    if (config.pair_monthly_enabled) { append(",\"exposure\":"); item(config.exposure_checkpoint()); }
    if (config.explicit_grid_depth) { append(",\"grid_depth_pct\":"); item(number(Rational(config.grid_depth_pct))); }
    append(",\"id\":"); item(config.id);
    if (!config.position_tp_name.empty()) { append(",\"position_tp_v1\":"); item(config.position_tp_name); }
    if (config.rank_exit_enabled()) {
        append(",\"rank_exit_v1\":"); item(config.rank_terms());
        append(",\"rank_counts\":"); item(config.rank_counts());
    }
    if (config.max_additions) { append(",\"max_additions_v1\":"); item(config.max_additions); }
    if (config.young_five_buys) { append(",\"young_five_buys_v1\":"); item(config.young_five_buys); }
    if (config.pair_monthly_enabled) {
        append(",\"pair_monthly\":[");
        item(config.pair_month_start); append(","); item(config.pair_month_ordinal); append(",[");
        for (std::size_t i = 0; i < config.pair_months.size(); ++i) {
            if (i) append(",");
            item(config.pair_months[i].save(config.selection_k != 0));
        }
        append("]]");
    }
    append(",\"pairs\":[");
    for (std::size_t i = 0; i < config.pairs.size(); ++i) { if (i) append(","); item(config.pairs[i].save()); }
    append("]");
    if (config.performance_enabled) { append(",\"performance\":"); item(config.performance_save()); }
    if (config.resting_grid_buys > 1) { append(",\"resting_grid_buys_v1\":"); item(config.resting_grid_buys); }
    if (config.selection_k) { append(",\"selection\":"); item(config.selection_snapshot()); }
    append(",\"total\":"); item(config.total.save());
    append(",\"traced\":"); item(config.traced);
    append(",\"trade_hash\":"); item(hex(config.digest.data(), config.digest.size()));
    append(",\"venues\":[");
    for (std::size_t i = 0; i < config.venues.size(); ++i) { if (i) append(","); item(config.venues[i].save()); }
    append("]}");
}
using ChunkSink = std::function<void(std::string_view)>;
CheckpointTiming parallel_stream(std::size_t item_count, Workers& workers,
        const std::function<void(std::size_t, const ChunkSink&)>& produce,
        const ChunkSink& emit, const std::function<void(std::size_t, bool)>& boundary = {},
        std::size_t maximum_producers = 32, std::size_t scratch_bytes = 16U * 1024U * 1024U) {
    CheckpointTiming timing;
    const auto seconds = [](Clock::time_point began) { return std::chrono::duration<double>(Clock::now() - began).count(); };
    constexpr std::size_t chunk_bytes = 1024U * 1024U;
    constexpr std::size_t queued_chunks = 2;
    // Fixed scalar shapes + 131072-bit numeric bound keep one serialized item
    // and its temporary JSON/string storage below the 16 MiB scratch allowance.
    // 32 producers * (2 queued + 1 building + 16 scratch) MiB + writer < 1 GiB.
    const auto batch_capacity = std::min(maximum_producers, workers.size());
    require(batch_capacity > 0, "empty serialization pool");
    timing.buffer_budget_bytes = batch_capacity * ((queued_chunks + 1) * chunk_bytes + scratch_bytes) + chunk_bytes;
    require(timing.buffer_budget_bytes <= 1024U * 1024U * 1024U, "checkpoint serialization budget exceeded");
    struct Channel {
        std::mutex mutex;
        std::condition_variable changed;
        std::queue<std::string> chunks;
        bool done = false;
    };
    for (std::size_t batch = 0; batch < item_count; batch += batch_capacity) {
        const auto count = std::min(batch_capacity, item_count - batch);
        auto channels = std::make_unique<Channel[]>(count);
        std::atomic<bool> aborted{false};
        std::mutex error_mutex;
        std::exception_ptr preparation_error;
        const auto cancel = [&](std::exception_ptr error) {
            { std::lock_guard lock(error_mutex); if (!preparation_error) preparation_error = error; }
            aborted.store(true);
            // Pair each wakeup with the channel mutex: otherwise cancellation
            // between predicate inspection and wait registration can be lost.
            for (std::size_t i = 0; i < count; ++i) {
                { std::lock_guard lock(channels[i].mutex); }
                channels[i].changed.notify_all();
            }
        };
        const auto producer = [&](std::size_t index) {
            auto& channel = channels[index];
            std::string chunk; chunk.reserve(chunk_bytes);
            const auto flush = [&] {
                if (chunk.empty()) return;
                std::unique_lock lock(channel.mutex);
                channel.changed.wait(lock, [&] { return aborted.load() || channel.chunks.size() < queued_chunks; });
                require(!aborted.load(), "checkpoint serialization canceled");
                channel.chunks.push(std::move(chunk)); lock.unlock(); channel.changed.notify_all();
                chunk.clear(); chunk.reserve(chunk_bytes);
            };
            const auto append = [&](std::string_view value) {
                while (!value.empty()) {
                    require(!aborted.load(), "checkpoint serialization canceled");
                    const auto take = std::min(chunk_bytes - chunk.size(), value.size());
                    chunk.append(value.data(), take); value.remove_prefix(take);
                    if (chunk.size() == chunk_bytes) flush();
                }
            };
            produce(batch + index, append); flush();
            { std::lock_guard lock(channel.mutex); channel.done = true; } channel.changed.notify_all();
        };
        workers.submit_jobs(count, producer, cancel);
        try {
            for (std::size_t index = 0; index < count; ++index) {
                auto& channel = channels[index];
                if (boundary) boundary(batch + index, true);
                for (;;) {
                    const auto waiting = Clock::now();
                    std::string chunk;
                    { std::unique_lock lock(channel.mutex);
                      channel.changed.wait(lock, [&] { return aborted.load() || channel.done || !channel.chunks.empty(); });
                      timing.serialization_wait_seconds += seconds(waiting);
                      if (aborted.load()) {
                          std::lock_guard error_lock(error_mutex);
                          if (preparation_error) std::rethrow_exception(preparation_error);
                          throw Error("checkpoint serialization canceled");
                      }
                      if (channel.chunks.empty()) { require(channel.done, "checkpoint producer ended without final chunk"); break; }
                      chunk = std::move(channel.chunks.front()); channel.chunks.pop(); }
                    channel.changed.notify_all(); emit(chunk);
                }
                if (boundary) boundary(batch + index, false);
            }
            workers.wait();
        } catch (...) {
            const auto error = std::current_exception(); cancel(error);
            try { workers.wait(); } catch (...) {}
            std::rethrow_exception(error);
        }
        const auto prepared = workers.last_timing();
        timing.preparation_wall_seconds += prepared.wall_seconds;
        timing.preparation_worker_wall_seconds += prepared.worker_wall_seconds;
        timing.preparation_worker_cpu_seconds += prepared.worker_cpu_seconds;
    }
    return timing;
}
CheckpointTiming append_pending(std::vector<Configuration>& configurations, int series, int trades,
        const std::vector<std::string>& venues, Workers& workers, StreamHash* series_hash, StreamHash* trades_hash) {
    std::uint64_t traced = 0;
    bool have_series = false, have_trades = false;
    for (const auto& config : configurations) {
        traced += config.traced;
        require(traced <= trace_limit, "validation total trade trace limit exceeded");
        have_series = have_series || !config.pending_series.empty();
        have_trades = have_trades || !config.pending_trades.empty();
    }
    CheckpointTiming timing;
    const auto seconds = [](Clock::time_point began) { return std::chrono::duration<double>(Clock::now() - began).count(); };
    const bool rank_series = std::any_of(configurations.begin(), configurations.end(), [](const auto& c){ return c.rank_audit || c.portfolio_phases; });
    if (have_series) timing.add(parallel_stream(configurations.size(), workers, [&](std::size_t index, const ChunkSink& append) {
        for (auto& row : configurations[index].pending_series) {
            const auto kind = row.value("kind", "");
            if (kind == "joint_slice_v1" || kind == "selection_decision_v1" || kind == "trade_v1" || kind == "rank_sell_v1" || kind == "portfolio_phase_v1") {
                append(framed_msgpack(row));
                continue;
            }
            const auto scope = row.at("scope_index").get<std::size_t>();
            if (scope == 0) row["scope"] = "all";
            else if (scope <= venues.size()) row["scope"] = "venue:" + venues.at(scope - 1);
            else {
                const auto& config = configurations[index];
                require(scope == venues.size() + 1 && config.chart_pair_index < config.pairs.size(), "invalid pair chart scope");
                row["scope"] = "pair:" + config.pairs[config.chart_pair_index].source->id;
            }
            const bool day = kind == "balance_day_v1";
            if (day) row["config_id"] = configurations[index].id;
            // A gap carries one state across any number of empty UTC intervals.
            // Expand at the bounded output sink, rather than in worker memory.
            const auto repeats = row.value("repeat_buckets", std::int64_t{1});
            if (row.contains("repeat_buckets")) row.erase("repeat_buckets");
            for (std::int64_t i = 0; i < repeats; ++i) {
                if (i) {
                    auto& stamp = row.at(day ? "day_ms" : "hour_ms");
                    stamp = stamp.get<std::int64_t>() + (day ? BalanceScope::day_ms : BalanceScope::hour_ms);
                }
                const auto encoded = (rank_series || configurations[index].detail_enabled || configurations[index].balance_series) ?
                    framed_msgpack(row) : row.dump() + "\n";
                require(encoded.size() <= 8U * 1024U * 1024U, "series row exceeds serialization bound");
                append(encoded);
            }
        }
    }, [&](std::string_view chunk) {
        const auto began = Clock::now(); write_all(series, chunk); if (series_hash) series_hash->add(chunk);
        timing.write_seconds += seconds(began);
    }));
    if (have_trades) timing.add(parallel_stream(configurations.size(), workers, [&](std::size_t index, const ChunkSink& append) {
        for (const auto& row : configurations[index].pending_trades) { append(row.dump()); append("\n"); }
    }, [&](std::string_view chunk) {
        const auto began = Clock::now(); write_all(trades, chunk); if (trades_hash) trades_hash->add(chunk);
        timing.write_seconds += seconds(began);
    }));
    for (auto& config : configurations) { config.pending_series.clear(); config.pending_trades.clear(); }
    return timing;
}
CheckpointTiming checkpoint(const fs::path& output, J header, const std::vector<Configuration>& configurations,
                            int series, int trades, Workers& workers, const StreamHash& series_hash,
                            const StreamHash& trades_hash, const std::function<void()>& check_resources = {}) {
    CheckpointTiming timing;
    const auto seconds = [](Clock::time_point began) { return std::chrono::duration<double>(Clock::now() - began).count(); };
    auto began = Clock::now();
    require(::fsync(series) == 0 && (trades < 0 || ::fsync(trades) == 0), "checkpoint outputs fsync failed");
    timing.fsync_seconds += seconds(began);
    if (check_resources) check_resources();
    header["series_offset"] = offset(series); header["trace_offset"] = trades < 0 ? 0 : offset(trades);
    require(series_hash.bytes == header.at("series_offset").get<std::uint64_t>() &&
            (trades < 0 || trades_hash.bytes == header.at("trace_offset").get<std::uint64_t>()),
            "checkpoint incremental output hash offset mismatch");
    header["trace_enabled"] = trades >= 0;
    header["series_sha256"] = series_hash.finish();
    header["trace_sha256"] = trades < 0 ? sha("") : trades_hash.finish();
    const auto temporary = output / "checkpoint.tmp";
    File file(::open(temporary.c_str(), O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC | O_NOFOLLOW, 0600));
    require(file.fd >= 0, "cannot create checkpoint");
    StreamHash hash;
    std::uint64_t checked_at = 0;
    const auto emit = [&](std::string_view value) {
        const auto write_begin = Clock::now();
        write_all(file.fd, value); hash.add(value);
        timing.write_seconds += seconds(write_begin);
        if (check_resources && hash.bytes - checked_at >= 64U * 1024U * 1024U) {
            check_resources(); checked_at = hash.bytes;
        }
    };
    auto first = header.dump(); first.pop_back(); first += ",\"configurations\":[\n"; emit(first);
    timing.add(parallel_stream(configurations.size(), workers, [&](std::size_t index, const ChunkSink& append) {
        std::size_t bytes = 0;
        stream_configuration(configurations[index], [&](std::string_view value) {
            require(value.size() <= 256U * 1024U * 1024U - bytes, "checkpoint configuration exceeds recovery size bound");
            bytes += value.size(); append(value);
        });
        if (index + 1 < configurations.size()) append(",");
        append("\n");
    }, emit));
    const auto footer = "],\"payload_sha256\":\"" + hash.finish() + "\"}\n";
    began = Clock::now(); write_all(file.fd, footer); timing.write_seconds += seconds(began);
    began = Clock::now(); require(::fsync(file.fd) == 0, "checkpoint fsync failed"); timing.fsync_seconds += seconds(began);
    if (check_resources) check_resources();
    const auto latest = output / "checkpoint.latest.json", previous = output / "checkpoint.previous.json";
    if (fs::exists(latest)) require(::rename(latest.c_str(), previous.c_str()) == 0, "checkpoint rotation failed");
    require(::rename(temporary.c_str(), latest.c_str()) == 0, "checkpoint publication failed");
    began = Clock::now(); sync_directory(output); timing.fsync_seconds += seconds(began);
    return timing;
}

J load_checkpoint(const fs::path& path, const std::string& plan_hash, const std::string& build_hash,
                  std::vector<Configuration>& configurations, const std::vector<Source>& sources,
                  Workers& workers, const std::function<void()>& pulse) {
    std::ifstream input(path); require(bool(input), "checkpoint unavailable");
    std::string line; require(bool(std::getline(input, line)), "checkpoint header missing");
    const std::string suffix = ",\"configurations\":[";
    require(line.size() < maximum_plan_bytes && line.ends_with(suffix), "invalid checkpoint header");
    StreamHash hash; hash.add(line + "\n");
    const auto header = J::parse(line.substr(0, line.size() - suffix.size()) + "}");
    require(header.at("schema") == "grid-research-sweep-checkpoint-v1" && header.at("plan_sha256") == plan_hash &&
            header.at("build_sha256") == build_hash, "checkpoint plan or executable mismatch");
    require(header.at("positions").size() == sources.size(), "checkpoint source count mismatch");
    for (std::size_t i = 0; i < sources.size(); ++i)
        require(header.at("positions").at(i).get<std::uint64_t>() <= sources[i].records, "checkpoint cursor outside source");
    const auto verify_configuration = [&](const Configuration& config) {
        Metrics total; std::vector<Metrics> venues(config.venues.size());
        for (std::size_t i = 0; i < sources.size(); ++i) {
            const auto& p = config.pairs[i];
            require(p.last_ms <= header.at("last_ms").get<std::int64_t>() &&
                    ((p.quantity.sign() == 0) == (p.metrics.spent.sign() == 0)), "checkpoint position inconsistency");
            const std::array<std::pair<Metrics*, const Integer*>, 2> aggregates {{
                {&total, &sources[i].to_total}, {&venues[sources[i].venue_index], &sources[i].to_venue}}};
            for (auto [m, factor] : aggregates) {
                m->spent += p.metrics.spent * *factor; m->value += p.metrics.value * *factor;
                m->realized += p.metrics.realized * *factor; m->fees += p.metrics.fees * *factor;
                m->buys += p.metrics.buys; m->sells += p.metrics.sells;
            }
        }
        const auto equal = [](const Metrics& a, const Metrics& b) {
            return a.spent == b.spent && a.value == b.value && a.realized == b.realized &&
                a.fees == b.fees && a.buys == b.buys && a.sells == b.sells;
        };
        require(equal(total, config.total), "checkpoint aggregate accounting mismatch");
        for (std::size_t i = 0; i < venues.size(); ++i)
            require(equal(venues[i], config.venues[i]), "checkpoint venue accounting mismatch");
    };
    // Restore independent configurations on the existing pool. Limit both the
    // number of parsed JSON trees and their combined input; large exceptional
    // configurations retain the original single-item path. In ordinary fixed
    // checkpoint shapes, 32 MiB of encoded data leaves ample space for parser
    // objects within a 1 GiB temporary budget, including one pending line.
    constexpr std::size_t encoded_budget = 32U * 1024U * 1024U;
    std::string pending;
    for (std::size_t begin = 0; begin < configurations.size();) {
        std::vector<std::string> encoded;
        encoded.reserve(std::min<std::size_t>(8, workers.size()));
        std::size_t bytes = 0;
        while (encoded.size() < std::min<std::size_t>(8, workers.size()) && begin + encoded.size() < configurations.size()) {
            if (!pending.empty()) { line = std::move(pending); pending.clear(); }
            else require(bool(std::getline(input, line)), "checkpoint state missing");
            require(line.size() <= 256U * 1024U * 1024U, "checkpoint state oversized");
            if (!encoded.empty() && bytes + line.size() > encoded_budget) { pending = std::move(line); break; }
            hash.add(line); hash.add("\n"); bytes += line.size();
            if (!line.empty() && line.back() == ',') line.pop_back();
            encoded.push_back(std::move(line));
            if (bytes >= encoded_budget) break;
        }
        workers.submit_jobs(encoded.size(), [&](std::size_t offset_index) {
            auto& config = configurations[begin + offset_index];
            config.restore(J::parse(encoded[offset_index])); verify_configuration(config);
        });
        workers.wait(pulse); begin += encoded.size();
        if (pulse) pulse();
    }
    require(pending.empty() && bool(std::getline(input, line)) && line.starts_with("],"), "checkpoint footer missing");
    const auto footer = J::parse("{" + line.substr(2));
    require(footer.at("payload_sha256") == hash.finish() && !std::getline(input, line), "checkpoint integrity mismatch");
    for (const auto* name : {"series", "trace"}) {
        const bool trace = std::string_view(name) == "trace";
        if (trace && !header.at("trace_enabled").get<bool>()) continue;
        const auto filename = path.parent_path() / (trace ? "trades.jsonl" : header.value("binary_series", false) ? "series.bin" : "series.jsonl");
        File file(::open(filename.c_str(), O_RDONLY | O_CLOEXEC | O_NOFOLLOW));
        require(file.fd >= 0 && prefix_hash(file.fd, header.at(std::string(name) + "_offset").get<std::uint64_t>()) ==
                header.at(std::string(name) + "_sha256").get<std::string>(), "checkpoint committed output prefix mismatch");
    }
    return header;
}
// The canonical pair bytes are part of replay verification. Reuse one buffer
// per producer instead of constructing and freeing a JSON map for every pair.
void append_pair_report(std::string& output, const Configuration& config, const Pair& pair, const Source& source) {
    const auto& metrics = pair.metrics;
    const auto integer = [&](auto value) {
        char digits[24]; const auto end = std::to_chars(digits, digits + sizeof(digits), value);
        output.append(digits, end.ptr);
    };
    const auto money = [&](const Integer& value) {
        output.push_back('"'); metrics.scale->append(output, value); output.push_back('"');
    };
    output += "{\"buy_count\":"; integer(metrics.buys);
    output += ",\"config_id\":"; output += config.encoded_id;
    output += ",\"fees\":"; money(metrics.fees);
    output += ",\"last_price\":";
    if (pair.last_bits == 0) output += "null";
    else { output.push_back('"'); units::append_ratio(output, Float32Price{pair.last_bits}.exact()); output.push_back('"'); }
    output += ",\"last_price_ms\":"; integer(pair.last_ms);
    output += ",\"longest_hold_ms\":"; integer(metrics.longest);
    output += ",\"max_drawdown\":"; money(metrics.drawdown);
    output += ",\"max_drawdown_ms\":"; integer(metrics.drawdown_ms);
    output += ",\"open_qty\":\"";
    source.quantity_scale.append(output, pair.quantity * source.quantity_coefficient); output.push_back('"');
    output += ",\"open_value\":"; money(metrics.value);
    output += ",\"peak_spent\":"; money(metrics.peak_spent);
    output += ",\"peak_spent_ms\":"; integer(metrics.peak_ms);
    output += ",\"realized_gross\":"; money(metrics.realized);
    output += ",\"return_pct\":";
    const auto pnl = metrics.pnl();
    if (metrics.peak_spent.sign() == 0) output += "null";
    else { output.push_back('"'); output += (pnl * Integer(100)).fraction(metrics.peak_spent); output.push_back('"'); }
    output += ",\"sell_count\":"; integer(metrics.sells);
    output += ",\"source_id\":"; output += source.encoded_id;
    output += ",\"spent\":"; money(metrics.spent);
    output += ",\"symbol\":"; output += source.encoded_symbol;
    output += ",\"total_pnl\":"; money(pnl);
    output += ",\"trade_hash\":\""; output += hex(pair.digest.data(), pair.digest.size());
    output += "\",\"unrealized_gross\":"; money(metrics.value - metrics.spent);
    output += ",\"venue\":"; output += source.encoded_venue; output.push_back('}');
}
J publish_pairs(const fs::path& output, std::vector<Configuration>& configurations,
                const std::vector<Source>& sources, Workers& workers, bool keep_results,
                CheckpointTiming& timing, const std::function<void()>& check_resources) {
    const bool binary_pairs = configurations.front().detail_enabled;
    const auto pair_name = binary_pairs ? "pairs.bin" : "pairs.jsonl";
    const auto temporary = output / (std::string(pair_name) + ".tmp");
    File file(keep_results ? ::open(temporary.c_str(), O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC | O_NOFOLLOW, 0600) : -1);
    require(!keep_results || file.fd >= 0, "cannot create pair report");
    J index = J::object();
    StreamHash hash;
    std::uint64_t checked_at = 0;
    const auto seconds = [](Clock::time_point began) { return std::chrono::duration<double>(Clock::now() - began).count(); };
    const bool compact_matrix = !keep_results && configurations.front().aggregate_reporting;
    const auto produce = [&](std::size_t config_index, const ChunkSink& append) {
        auto& config = configurations[config_index];
        StreamHash config_hash;
        std::string encoded; encoded.reserve(2048);
        for (std::size_t i = 0; i < sources.size(); ++i) {
            const auto& pair = config.pairs[i]; const auto& source = sources[i];
            encoded.clear(); append_pair_report(encoded, config, pair, source);
            require(encoded.size() <= 8U * 1024U * 1024U, "pair report row exceeds serialization bound");
            if (!compact_matrix) {
                if (binary_pairs) append(framed_msgpack(J::parse(encoded)));
                else { append(encoded); append("\n"); }
            }
            if (config.aggregate_reporting) { config_hash.add(encoded); config_hash.add("\n"); }
        }
        if (config.aggregate_reporting)
            config.pair_fingerprint = {{"sha256", config_hash.finish()}, {"rows", sources.size()}, {"bytes", config_hash.bytes}};
    };
    if (compact_matrix) {
        // No pair file is retained. Each worker proves its exact canonical
        // pair bytes locally; the manifest binds the ordered list of those
        // hashes. Do not move/re-hash gigabytes through a single writer merely
        // to compute a second hash for a nonexistent aggregate pair file.
        const auto began = Clock::now();
        const ChunkSink discard = [](std::string_view) {};
        workers.submit_jobs(configurations.size(), [&](std::size_t ordinal) { produce(ordinal, discard); });
        workers.wait(check_resources);
        const auto prepared = workers.last_timing();
        timing.preparation_wall_seconds += seconds(began);
        timing.preparation_worker_wall_seconds += prepared.worker_wall_seconds;
        timing.preparation_worker_cpu_seconds += prepared.worker_cpu_seconds;
        J fingerprints = J::array();
        std::uint64_t bytes = 0;
        for (const auto& config : configurations) {
            auto item = config.pair_fingerprint; item["config_id"] = config.id;
            fingerprints.push_back(std::move(item));
            bytes += config.pair_fingerprint.at("bytes").get<std::uint64_t>();
        }
        check_resources();
        return {{"pairs_hash_scope", "per_configuration"}, {"pairs_fingerprints_sha256", sha(fingerprints.dump())},
                {"pair_rows", configurations.size() * sources.size()}, {"pairs_bytes", bytes},
                {"configuration_count", configurations.size()}};
    }
    timing.add(parallel_stream(configurations.size(), workers, produce, [&](std::string_view chunk) {
        const auto began = Clock::now();
        if (keep_results) write_all(file.fd, chunk);
        hash.add(chunk); timing.write_seconds += seconds(began);
        if (hash.bytes - checked_at >= 64U * 1024U * 1024U) { check_resources(); checked_at = hash.bytes; }
    }, [&](std::size_t i, bool first) { index[configurations[i].id][first ? "offset" : "end"] = hash.bytes; }));
    if (keep_results) {
        const auto began = Clock::now();
        require(::fsync(file.fd) == 0 && ::rename(temporary.c_str(), (output / pair_name).c_str()) == 0,
                "cannot publish pair report");
        sync_directory(output); atomic_json(output / "pairs.index.json", index);
        timing.fsync_seconds += seconds(began);
    }
    return {{"pairs_sha256", hash.finish()}, {"pair_rows", configurations.size() * sources.size()},
            {"pairs_bytes", hash.bytes}, {"configuration_count", configurations.size()}};
}
double elapsed(Clock::time_point begin) { return std::chrono::duration<double>(Clock::now() - begin).count(); }
} // namespace

int run_plan(const J& plan, BatchAudit* batch = nullptr, const std::function<void(const J&)>& forward_progress = {}) {
    require(plan.at("schema") == "grid-research-sweep-plan-v1", "unsupported research sweep plan");
    const auto mode = plan.at("mode").get<std::string>();
    require(std::set<std::string>{"validation", "calibration", "rehearsal", "full", "endurance", "matrix_batch"}.contains(mode), "invalid research mode");
    const bool aggregate_matrix = plan.value("matrix_kind", std::string()) == "aggregate_tp_v1";
    const auto execution_model = plan.value("execution_model", std::string("legacy"));
    require(execution_model == "legacy" || execution_model == "limit_orders_v1", "unsupported execution model");
    const bool release_global_pairs = plan.value("release_closed_pairs_on_global_tp_v1", false);
    const bool release_venue_pairs = plan.value("release_closed_pairs_on_venue_tp_v1", false);
    const bool reprice_on_scope_tp = plan.value("reprice_sell_on_scope_tp_v1", false);
    const bool hourly_exit_reprice = plan.value("hourly_pending_sell_reprice_v1", false);
    std::int64_t sell_review_minutes = hourly_exit_reprice ? 60 : 0;
    if (plan.contains("pending_sell_reprice_minutes_v1")) {
        const auto& value = plan.at("pending_sell_reprice_minutes_v1");
        require(!plan.contains("hourly_pending_sell_reprice_v1") && value.is_number_integer() &&
                value > 0 && value <= std::numeric_limits<int>::max(),
                "pending_sell_reprice_minutes_v1 must be a positive integer and cannot be combined with hourly review");
        sell_review_minutes = value.get<std::int64_t>();
    }
    require(!sell_review_minutes || reprice_on_scope_tp, "periodic exit review requires TP repricing");
    const bool each_quote = plan.value("reprice_on_each_observation_v1", false);
    require(!each_quote || (reprice_on_scope_tp && !plan.contains("hourly_pending_sell_reprice_v1") &&
            !plan.contains("pending_sell_reprice_minutes_v1")), "every-observation TP review requires exclusive scope repricing");
    const bool once_after_day = plan.value("review_pending_sell_once_after_day_v1", false);
    const bool once_after_hour = plan.value("review_pending_sell_once_after_hour_v1", false);
    require(!(once_after_hour && once_after_day), "one-time TP SELL review has two deadlines");
    const bool one_time_review = once_after_hour || once_after_day;
    const bool each_minute = plan.value("reprice_sell_on_new_minute_v1", false);
    require(!plan.contains("independent_minute_tp_cycles_v1"),
            "independent_minute_tp_cycles_v1 belongs to individual configurations");
    require(!each_minute || (reprice_on_scope_tp && !each_quote && !one_time_review &&
            !plan.contains("hourly_pending_sell_reprice_v1") && !plan.contains("pending_sell_reprice_minutes_v1")),
            "new-minute TP SELL review requires exclusive scope repricing");
    const bool keep_scope_sell = plan.value("keep_accepted_sell_on_scope_tp_v1", false);
    require(!keep_scope_sell || (execution_model == "limit_orders_v1" && aggregate_matrix && !reprice_on_scope_tp),
            "keeping an accepted scope SELL requires exclusive aggregate LIMIT execution");
    require(!one_time_review || (reprice_on_scope_tp && !each_quote && !sell_review_minutes),
            "one-time TP SELL review requires exclusive scope repricing");
    if (one_time_review) sell_review_minutes = once_after_hour ? 60 : 24 * 60;
    const bool stale_zero = plan.value("stale_zero_tp_v1", false);
    require(!stale_zero || (reprice_on_scope_tp && release_global_pairs && release_venue_pairs),
            "stale_zero_tp_v1 requires scope repricing and pair release on both LIMIT exits");
    const bool record_episodes = plan.value("record_exit_episodes_v1", false);
    require(!record_episodes || (aggregate_matrix && execution_model == "limit_orders_v1"),
            "TP episodes require aggregate LIMIT execution");
    const bool record_sell_wait = plan.value("record_tp_sell_wait_v1", false);
    require(!record_sell_wait || (aggregate_matrix && execution_model == "limit_orders_v1"),
            "TP SELL wait requires aggregate LIMIT execution");
    const bool record_tp_signals = plan.value("record_tp_signals_v1", false);
    require(!reprice_on_scope_tp || (execution_model == "limit_orders_v1" && aggregate_matrix),
            "TP repricing requires aggregate LIMIT execution");
    require(!record_tp_signals || aggregate_matrix, "TP signal statistics require aggregate scopes");
    require(!release_venue_pairs || (execution_model == "limit_orders_v1" && aggregate_matrix),
            "venue pair release requires LIMIT aggregate TP");
    require(!release_global_pairs || (execution_model == "limit_orders_v1" &&
            plan.value("matrix_kind", std::string()) == "aggregate_tp_v1"), "global pair release requires LIMIT aggregate TP");
    const auto statistics_mode = plan.value("statistics_mode", std::string("none"));
    require(statistics_mode == "none" || (aggregate_matrix && statistics_mode == "monthly_v1"), "unsupported research statistics mode");
    require(!plan.contains("matrix_kind") || aggregate_matrix, "unsupported research matrix kind");
    const bool matrix_batch = mode == "matrix_batch";
    require(!matrix_batch || aggregate_matrix, "matrix batch requires aggregate_tp_v1 matrix");
    require(mode != "full" || !aggregate_matrix, "aggregate matrix must use bounded matrix_batch mode");
    const bool gap_free = plan.contains("source_selection");
    if (gap_free) {
        const auto& selection = plan.at("source_selection");
        require(selection.is_object() && selection.size() == 5 && aggregate_matrix && mode != "full" &&
                selection.value("history_policy", std::string()) == "gap_free_own_span",
                "unsupported source-selection history policy");
        (void)parse_digest(selection.at("manifest_sha256").get<std::string>());
        const J expected = {"bingx", "gate", "htx", "kucoin", "okx"};
        require(selection.at("expected_venues") == expected && selection.at("source_ids").is_array(),
                "gap-free selection requires the approved five venues and source IDs");
        for (const auto* field : {"source_ids", "selected_source_ids"}) {
            const auto& ids = selection.at(field);
            require(ids.is_array() && !ids.empty() && ids.size() <= 10000,
                    "invalid gap-free source roster");
            std::string previous;
            for (const auto& id : ids) {
                require(id.is_string(), "invalid gap-free source identity");
                const auto value = id.get<std::string>();
                require(!value.empty() && value.size() <= 256 && value > previous,
                        "gap-free source IDs must be sorted and unique");
                previous = value;
            }
        }
        require(!matrix_batch || selection.at("source_ids") == selection.at("selected_source_ids"),
                "matrix batch differs from the full gap-free selected roster");
    }
    const bool full = mode == "full", whole_history = full || matrix_batch;
    const bool validation = mode == "validation", resume = plan.value("resume", false);
    const bool tracing = plan.value("trace", false);
    const bool trade_trace = plan.value("trade_trace_v1", false);
    const auto duration = plan.value("duration_seconds", 0U);
    const auto stop_after = plan.value("stop_after_blocks", std::uint64_t{0});
    require(!tracing || validation, "trade trace is validation-only");
    require(stop_after == 0 || validation, "block-stop hook is validation-only");
    require(!whole_history || (!plan.contains("start_ms") && !plan.contains("end_ms") && !plan.contains("max_records") &&
                     duration == 0 && stop_after == 0), "full replay cannot use diagnostic windows or stops");
    const auto thread_count = plan.value("threads", 1U), chart_bins = plan.value("chart_bins", 2000U);
    const auto block_bytes = plan.value("block_bytes", std::size_t{1024U * 1024U});
    const auto source_buffer_records = plan.value("reader_buffer_records", default_source_buffer_records);
    const auto audit_threads = plan.value("audit_threads", 8U);
    const auto progress_interval_ms = plan.value("progress_interval_ms", 1000U);
    const auto chart_mode = plan.value("chart_mode", std::string("eager"));
    const bool detailed = plan.value("detail_mode", std::string()) == "monthly_drawdown_v1";
    require(!plan.contains("detail_mode") || detailed, "unsupported detail mode");
    require(!detailed || (chart_mode == "eager" && statistics_mode == "monthly_v1" && !tracing &&
            plan.at("configurations").size() == 1), "detail replay requires one untraced monthly configuration");
    require(batch != nullptr || aggregate_matrix || plan.value("keep_results", true), "compact results require a benchmark or aggregate matrix");
    require(chart_mode == "eager" || chart_mode == "on_demand", "invalid research chart mode");
    require(!plan.contains("chart_pair_source_id") || (validation && chart_mode == "eager"), "pair chart requires eager validation replay");
    require(source_buffer_records >= 256 && source_buffer_records <= 65536 && audit_threads >= 1 && audit_threads <= 32 &&
            progress_interval_ms >= 100 && progress_interval_ms <= 10000, "invalid research reader, audit or progress bound");
    const auto balance_mode = plan.value("balance_statistics", std::string("none"));
    const bool pair_monthly = plan.value("pair_monthly_v1", false);
    require(!pair_monthly || (statistics_mode == "monthly_v1" && balance_mode != "none" &&
            execution_model == "limit_orders_v1" &&
            plan.value("result_output", std::string("json")) == "framed_msgpack_v1"),
            "pair-month results require monthly framed LIMIT research with balances");
    const bool balance_daily = balance_mode == "daily";
    const bool balance_series = balance_mode == "hourly" || balance_daily;
    require(balance_mode == "none" || (statistics_mode == "monthly_v1" &&
            (balance_mode == "summary" || balance_daily || (balance_series && plan.at("configurations").size() == 1))),
            "balance statistics require monthly research; hourly replay requires one configuration");
    const auto intraminute_order = plan.value("intraminute_order_v1", std::string("OHLC"));
    require(intraminute_order == "OHLC" || intraminute_order == "OLHC", "invalid intraminute order");
    require(!plan.contains("intraminute_order_v1") || (statistics_mode == "monthly_v1" &&
            (validation || matrix_batch || mode == "calibration")), "intraminute order requires monthly research");
    const auto checkpoint_seconds = plan.value("checkpoint_seconds", 900U);
    const auto max_groups = plan.value("max_timestamp_groups", 64U);
    require(!trade_trace || (validation && !tracing && plan.at("configurations").size() == 1 &&
            execution_model == "limit_orders_v1" && max_groups <= 128),
            "binary trade trace requires one bounded LIMIT validation trajectory");
    const auto warmup_until = plan.value("warmup_until_ms", std::int64_t{0});
    const auto scheduler = plan.value("scheduler", std::string("static"));
    require(thread_count >= 1 && thread_count <= 64 && chart_bins >= 1 && chart_bins <= 2000 &&
            block_bytes >= 4096 && block_bytes <= 64U * 1024U * 1024U && (checkpoint_seconds > 0 || validation),
            "invalid research memory, thread, chart or checkpoint bound");
    require(max_groups >= 1 && max_groups <= 4096 && warmup_until >= 0 && (!whole_history || warmup_until == 0),
            "invalid diagnostic warmup or timestamp-group bound");
    require(scheduler == "static" || scheduler == "dynamic", "invalid research configuration scheduler");
    const auto& limits_json = plan.at("runtime_limits");
    const Limits limits {limits_json.at("rss_bytes"), limits_json.at("min_available_bytes"),
                         limits_json.at("min_free_disk_bytes"), limits_json.at("max_output_bytes")};
    require(validation || (limits.rss && limits.available && limits.disk && limits.output), "non-validation resource limits must be positive");
    require(plan.at("sources").is_array() && !plan.at("sources").empty() && plan.at("sources").size() <= 10000,
            "research source count outside bound");
    require(plan.at("configurations").is_array() && !plan.at("configurations").empty() &&
            plan.at("configurations").size() <= (aggregate_matrix ? 8192U : 540U),
            "research configuration count outside bound");
    std::vector<Source> sources; sources.reserve(plan.at("sources").size());
    std::set<std::string> source_ids, source_paths, markets, venue_set, config_ids;
    std::uint64_t input_rows = 0;
    for (const auto& row : plan.at("sources")) {
        sources.emplace_back(row); const auto& source = sources.back();
        require(source_ids.insert(source.id).second && source_paths.insert(source.path).second &&
                markets.insert(source.venue + ":" + source.symbol).second, "duplicate research source or market");
        venue_set.insert(source.venue);
        require(input_rows <= std::numeric_limits<std::uint64_t>::max() - source.records, "source row total overflow");
        input_rows += source.records;
    }
    std::sort(sources.begin(), sources.end(), [](const Source& a, const Source& b) {
        return std::tie(a.venue, a.symbol, a.id) < std::tie(b.venue, b.symbol, b.id);
    });
    const std::vector<std::string> venues(venue_set.begin(), venue_set.end());
    if (gap_free) {
        const auto& selection = plan.at("source_selection");
        require(J(venues) == selection.at("expected_venues") &&
                J(std::vector<std::string>(source_ids.begin(), source_ids.end())) == selection.at("source_ids"),
                "gap-free selection source roster differs from its manifest binding");
    }
    std::int64_t earliest = sources.front().first_ms, latest = sources.front().last_ms;
    for (auto& source : sources) {
        source.venue_index = static_cast<std::size_t>(std::lower_bound(venues.begin(), venues.end(), source.venue) - venues.begin());
        earliest = std::min(earliest, source.first_ms); latest = std::max(latest, source.last_ms);
        (void)source.rules.price_tick.ratio(); (void)source.rules.amount_tick.ratio();
        (void)source.rules.min_amount.ratio(); (void)source.rules.min_cost.ratio();
    }
    require(latest <= std::numeric_limits<std::int64_t>::max() - minute_ms, "source horizon overflow");
    const auto start = plan.value("start_ms", earliest), end = plan.value("end_ms", latest + minute_ms);
    require(start >= 0 && end > start && end <= max_timestamp_ms + minute_ms, "invalid half-open replay window");
    const bool selection_control = plan.value("selection_control_v1", false);
    const bool uses_selection = std::any_of(plan.at("configurations").begin(), plan.at("configurations").end(),
        [](const J& row) { return row.contains("portfolio_selection_v1"); });
    const bool selection_optimizations = plan.value("selection_optimizations", true);
    const bool selection_profile = plan.value("selection_profile", false);
    const auto review_minutes = plan.value("selection_review_minutes", 60U);
    require(!plan.contains("selection_review_minutes") || (uses_selection && plan.at("selection_review_minutes").is_number_unsigned() &&
            (review_minutes == 15 || review_minutes == 30 || review_minutes == 60 || review_minutes == 120 || review_minutes == 240)),
            "invalid portfolio review interval");
    const auto review_offset = plan.value("selection_review_offset_minutes_v1", 0U);
    require(!plan.contains("selection_review_offset_minutes_v1") ||
            (plan.at("selection_review_offset_minutes_v1").is_number_unsigned() && uses_selection &&
             plan.value("buy_age_tp_study_v1", false) && (review_minutes==60 || review_minutes==120) &&
             review_offset*2ULL==review_minutes), "invalid offset of portfolio review");
    const bool uses_peer = std::any_of(plan.at("configurations").begin(), plan.at("configurations").end(),
        [](const J& c) { return c.contains("peer_first_buy_v1"); });
    require(uses_peer == plan.contains("primary_book_v1"), "unbound primary book");
    std::optional<peer::Book> peer_positions;
    const bool selection_decision_trace = plan.value("selection_decision_trace", false);
    require(!selection_decision_trace || (uses_selection && (balance_series || trade_trace) &&
            plan.at("configurations").size() == 1),
        "decision trace requires one portfolio selection configuration and binary series");
    require(!plan.contains("selection_features") || uses_selection, "unused portfolio selection feature cache");
    require(!(selection_control || uses_selection) || (!whole_history && aggregate_matrix &&
        execution_model == "limit_orders_v1" && statistics_mode == "monthly_v1" && balance_mode != "none" &&
        sources.size() <= (plan.value("wide_control_risk_v1", false) && !selection_control ? 8192U : 256U) && plan.at("configurations").size() <= 1024),
        "portfolio selection requires bounded monthly LIMIT research with balances");
    std::unique_ptr<selection::FeatureReader> feature_reader;
    std::unique_ptr<SelectionLadderCache> ladder_cache;
    std::array<std::vector<Rational>, 10> selection_factors;
    if (uses_selection) {
        require(plan.contains("selection_features"), "portfolio selection feature cache is required");
        const auto& feature = plan.at("selection_features");
        feature_reader = std::make_unique<selection::FeatureReader>(feature);
        require(plan.value("observed_bars_v1", false) == feature_reader->metadata().value("observed_bars_v1", false),
                "selection observation policy and feature cache disagree");
        const auto feature_minutes = feature_reader->metadata().value("bar_minutes", 60U);
        require(review_minutes % feature_minutes == 0 && review_offset % feature_minutes == 0, "selection review must use complete feature bars");
        require(feature_reader->metadata().at("start_ms").get<std::int64_t>() <= start - start % (review_minutes * minute_ms) &&
            feature_reader->metadata().at("end_ms").get<std::int64_t>() >= end &&
            feature_reader->metadata().at("trade_source_ids").size() == sources.size(),
            "feature cache does not cover the replay window or trade roster");
        if (uses_peer) peer_positions.emplace(read_peer_book(plan.at("primary_book_v1"), sources,
                                                               *feature_reader, intraminute_order, start, end));
        ladder_cache = std::make_unique<SelectionLadderCache>();
        for (std::size_t i = 0; i < selection_factors.size(); ++i) {
            auto& levels = selection_factors[i];
            const auto ratio = Rational(99 - static_cast<std::int64_t>(i)) / Rational(100);
            levels.reserve(185); levels.emplace_back(1);
            for (unsigned n = 1; n <= 184; ++n) levels.push_back(levels.back() * ratio);
            for (const auto& factor : levels) (void)factor.ratio();
        }
    }
    const auto chart_width = std::max<std::int64_t>(1, (end - start + static_cast<std::int64_t>(chart_bins) - 1) / chart_bins);
    const auto minimum_state_bytes = static_cast<std::uint64_t>(sources.size()) * plan.at("configurations").size() * sizeof(Pair) +
        static_cast<std::uint64_t>(sources.size()) * source_buffer_records * record_bytes +
        2 * ((block_bytes / sizeof(Record) + 1 + sources.size()) * sizeof(Record));
    require(!limits.rss || rss_bytes() + minimum_state_bytes <= limits.rss, "declared RSS limit cannot hold minimum research state");
    require(!limits.available || available_bytes() >= limits.available + minimum_state_bytes,
            "available-memory floor cannot hold minimum research state");
    std::vector<Configuration> configurations; configurations.reserve(plan.at("configurations").size());
    std::map<std::string, std::vector<Rational>> factor_tables;
    std::map<std::pair<unsigned, std::string>, std::vector<units::PreparedProduct>> product_tables;
    const bool buy_age_study = plan.value("buy_age_tp_study_v1", false);
    const bool rank_review_120 = plan.value("rank_review_120m_v1", false);
    require(!rank_review_120 || (buy_age_study && uses_selection && !selection_control && review_minutes == 120),
            "two-hour rank exit requires the observed BUY age study");
    require(!buy_age_study || (aggregate_matrix && execution_model == "limit_orders_v1"),
            "BUY age / global 1% study requires aggregate LIMIT replay");
    const bool single_daily = plan.contains("single_daily_v1");
    if (single_daily) {
        require(plan.at("single_daily_v1") == true && !plan.contains("joint_daily_v1") &&
                !plan.contains("shared_joint_right_v1") && balance_daily && buy_age_study &&
                plan.value("grid_buy_policy_v2", "") == "skip" && plan.value("delay_buy_1m_v1", false),
                "invalid single_daily_v1 study");
    }
    using GridIdentity = std::tuple<std::string, std::string, unsigned, unsigned, unsigned, std::int64_t, bool, unsigned, bool, unsigned, unsigned, unsigned, unsigned>;
    using ProfileIdentity = std::tuple<unsigned, std::int64_t, std::int64_t, std::int64_t, unsigned>;
    using SelectionIdentity = std::tuple<unsigned, std::string, std::string, unsigned, bool, bool, bool, bool>;
    std::set<std::tuple<GridIdentity, ProfileIdentity, SelectionIdentity, Configuration::PositionTp, bool, bool, bool, bool>> matrix;
    std::size_t chart_pair_index = sources.size();
    if (plan.contains("chart_pair_source_id")) {
        for (std::size_t i = 0; i < sources.size(); ++i) if (sources[i].id == plan.at("chart_pair_source_id")) chart_pair_index = i;
        require(chart_pair_index < sources.size(), "pair chart source is outside research roster");
    }
    for (const auto& row : plan.at("configurations")) {
        configurations.emplace_back(row, sources.size(), venues.size(), tracing, start, end, chart_width, aggregate_matrix, buy_age_study);
        auto& config = configurations.back();
        if (plan.contains("delay_buy_1m_v1")) {
            require(plan.at("delay_buy_1m_v1").is_boolean() && buy_age_study && !selection_control &&
                row.contains("portfolio_selection_v1") && balance_mode != "none", "invalid delayed BUY study");
            config.delay_buy = plan.at("delay_buy_1m_v1");
        }
        if (plan.contains("grid_buy_policy_v2")) {
            const auto& buy_policy = plan.at("grid_buy_policy_v2");
            require((buy_policy == "wait" || buy_policy == "skip") && config.delay_buy &&
                (single_daily || (plan.contains("joint_daily_v1") && config.addition_age_ms)) &&
                !config.keep_resting_addition &&
                row.at("portfolio_selection_v1").at("weight") == "fixed",
                "strict grid requires a delayed, fixed-weight daily LIMIT study");
            config.strict_grid = true;
            config.skip_crossed = buy_policy == "skip";
        }
        if (row.contains("record_portfolio_phases_v1")) {
            require(row.at("record_portfolio_phases_v1") == true && buy_age_study &&
                    statistics_mode == "monthly_v1" && balance_mode != "none",
                    "portfolio observations require monthly LIMIT accounting");
            config.portfolio_phases = true;
        }
        if (single_daily) {
            require(config.portfolio_phases, "single_daily_v1 requires ranked phase tapes");
            config.stability_audit = true;
        }
        require(config.position_tp_name.empty() || (!selection_control && !row.contains("holding_tp_cap_v1")),
                "conditional position TP requires ordinary selected baskets");
        require(!rank_review_120 || config.rank_exit_enabled(), "two-hour rank exit requires a rank exit rule");
        require(!config.rank_exit_enabled() || ((review_minutes == 60 || rank_review_120) && !selection_control &&
            !row.contains("holding_tp_cap_v1") && plan.value("balance_statistics", std::string("none")) != "none"),
            "rank exit requires an admitted observed LIMIT review with balances");
        config.selection_optimizations = selection_optimizations;
        config.selection_profile = selection_profile;
        config.selection_decision_trace = selection_decision_trace;
        if (selection_control) config.bind_frozen_profile(row);
        if (row.contains("holding_tp_cap_v1")) {
            const auto& rule = row.at("holding_tp_cap_v1");
            require(execution_model == "limit_orders_v1" && (selection_control || aggregate_matrix) &&
                rule.is_object() && rule.size() == 2 && rule.contains("days") && rule.contains("tp_half"), "invalid held-position TP");
            const auto& days = rule.at("days"); const auto& take = rule.at("tp_half");
            require(days.is_number_unsigned() && days >= 1 && days <= 365 && take.is_number_unsigned() &&
                take >= 1 && take <= 30, "invalid held-position TP");
            config.holding_tp_ms = days.get<std::int64_t>() * 86400000;
            config.holding_tp_half = take.get<unsigned>();
            config.holding_tp_factor = Rational(1) + Rational(config.holding_tp_half) / Rational(200);
        }
        if (row.contains("peer_first_buy_v1")) {
            const auto& policy = row.at("peer_first_buy_v1");
            require(peer_positions && row.contains("portfolio_selection_v1") && buy_age_study &&
                    row.at("portfolio_selection_v1").value("one_per_venue", false) &&
                    row.at("portfolio_selection_v1").value("weight", std::string()) == "fixed" &&
                    policy.size()==2 && policy.is_object() &&
                    (policy.at("scope")=="market" || policy.at("scope")=="asset") &&
                    (policy.at("replacement")=="inside" || policy.at("replacement")=="venue"),
                    "invalid peer entry policy");
            config.peer_book = &*peer_positions;
            config.peer_asset = policy.at("scope")=="asset";
            config.peer_extend = policy.at("replacement")=="venue";
        }
        if (row.contains("portfolio_selection_v1")) {
            const auto& policy = row.at("portfolio_selection_v1");
            const bool confirm = policy.contains("first_buy_confirm_reviews");
            const bool seats = policy.contains("one_per_venue");
            require(policy.is_object() && policy.size() == 3U + confirm + seats && policy.at("top_k").is_number_unsigned(),
                "invalid portfolio selection policy");
            if (seats) {
                require(policy.at("one_per_venue") == true, "portfolio selection one_per_venue must be true");
                config.one_per_venue = true;
            }
            if (confirm) {
                const auto& reviews = policy.at("first_buy_confirm_reviews");
                require(reviews.is_number_unsigned() && (reviews == 1 || reviews == 2),
                    "portfolio selection first BUY confirmation must be one or two reviews");
                config.first_buy_confirm_reviews = reviews.get<unsigned>();
            }
            config.selection_k = policy.at("top_k");
            config.selection_review_ms = review_minutes * minute_ms;
            if (row.contains("two_hour_review_v1")) {
                require(row.at("two_hour_review_v1") == true && buy_age_study && review_minutes == 60 &&
                    !review_offset && config.rank_exit_enabled(), "invalid mixed review cadence");
                config.selection_review_ms *= 2;
            }
            config.selection_offset_ms = review_offset * minute_ms;
            config.selection_score = policy.at("score");
            config.selection_weight = policy.at("weight");
            require(config.selection_k > 0 && config.selection_k <= 92 &&
                (config.selection_score == "sigma" || config.selection_score == "protected") &&
                (config.selection_weight == "fixed" || config.selection_weight == "raw" || config.selection_weight == "sqrt"),
                "invalid portfolio selection policy value");
            config.selection_features = feature_reader.get();
            config.selection_ladder_cache = ladder_cache.get();
            config.selection_factors = &selection_factors;
            config.selection_observed = start;
            std::map<std::string, std::size_t> assets;
            config.allocations.resize(sources.size());
            config.selection_open_pairs.resize((sources.size() + 63) / 64);
            for (std::size_t i = 0; i < sources.size(); ++i) {
                auto& state = config.allocations[i];
                require(sources[i].id == sources[i].venue + ":" + sources[i].symbol, "invalid portfolio selection source identity");
                state.feature = feature_reader->source_index(sources[i].id, sources[i].sha256);
                const auto& asset = feature_reader->asset_id(state.feature);
                auto [entry, inserted] = assets.try_emplace(asset, assets.size());
                state.asset = entry->second;
                if (inserted) config.selection_assets.push_back(asset);
            }
        }
        configurations.back().require_current_quotes = gap_free;
        configurations.back().limit_orders = execution_model == "limit_orders_v1";
        configurations.back().release_global_pairs = release_global_pairs;
        configurations.back().release_venue_pairs = release_venue_pairs;
        configurations.back().reprice_on_scope_tp = reprice_on_scope_tp;
        config.zero_venue_tp = config.zero_global_tp = stale_zero;
        if (row.contains("tp_freshness_v1")) {
            const auto& policy = row.at("tp_freshness_v1");
            require(!plan.contains("stale_zero_tp_v1") && reprice_on_scope_tp &&
                    release_global_pairs && release_venue_pairs &&
                    (policy == "fresh" || policy == "venue" || policy == "portfolio" || policy == "zero"),
                    "invalid or conflicting tp_freshness_v1");
            config.zero_venue_tp = policy == "venue" || policy == "zero";
            config.zero_global_tp = policy == "portfolio" || policy == "zero";
        }
        if (row.contains("global_minimum_restart_v1")) {
            require(row.at("global_minimum_restart_v1") == true && once_after_hour && record_episodes &&
                    record_sell_wait && row.value("tp_freshness_v1", "") == "portfolio" &&
                    config.global_tp_half_percent > 0, "invalid global_minimum_restart_v1");
            config.restart_global_minimum = true;
        }
        if (row.contains("independent_minute_tp_cycles_v1")) {
            require(row.at("independent_minute_tp_cycles_v1") == true && each_minute && release_global_pairs &&
                    release_venue_pairs && record_episodes && record_sell_wait && !config.zero_venue_tp &&
                    !config.zero_global_tp, "invalid independent_minute_tp_cycles_v1");
            config.independent_minute_cycles = true;
        }
        if (row.contains("resting_grid_buys_v1")) {
            const auto& width = row.at("resting_grid_buys_v1");
            require(width.is_number_unsigned() && (width == 2 || width == 3) && config.skip_crossed &&
                    config.restart_global_minimum && config.addition_age_ms == 30 * 1440 * minute_ms &&
                    !config.max_additions && !config.young_five_buys && !config.peer_book &&
                    config.first_buy_confirm_reviews == 1 && config.position_tp_name.empty() && !config.holding_tp_ms,
                    "invalid resting_grid_buys_v1");
            config.resting_grid_buys = width.get<unsigned>();
        }
        config.review_each_observation = each_quote;
        config.review_each_minute = each_minute;
        config.review_once = one_time_review;
        config.keep_accepted_scope_sell = keep_scope_sell;
        config.record_exit_episodes = record_episodes;
        configurations.back().sell_review_interval_ms = sell_review_minutes * minute_ms;
        if (record_sell_wait) configurations.back().sell_wait.resize(venues.size());
        if (plan.value("record_monthly_holding_v1", false)) {
            require(aggregate_matrix && statistics_mode == "monthly_v1", "monthly holding requires monthly statistics");
            config.holding_clocks.resize(venues.size());
            for (auto& c : config.holding_clocks) c.last = start;
        }
        config.record_trade_days = plan.value("record_trade_days_v1", false);
        require(!config.record_trade_days || !config.holding_clocks.empty(), "trade days require monthly holding");
        configurations.back().record_tp_signals = record_tp_signals;
        configurations.back().record_month_reserves = plan.value("record_month_end_reserves_v1", false);
        require(!configurations.back().record_month_reserves ||
                (aggregate_matrix && balance_mode != "none" && statistics_mode != "none"),
                "month-end reserves require monthly and balance statistics");
        configurations.back().trade_trace = trade_trace;
        if (configurations.back().limit_orders) configurations.back().require_current_quotes = true;
        configurations.back().chart_enabled = chart_mode == "eager";
        configurations.back().performance_enabled = statistics_mode == "monthly_v1";
        configurations.back().pair_monthly_enabled = pair_monthly;
        configurations.back().detail_enabled = detailed;
        configurations.back().balance_series = balance_series;
        configurations.back().balance_daily = balance_daily;
        configurations.back().balance_enabled = balance_mode != "none";
        configurations.back().low_before_high = intraminute_order == "OLHC";
        configurations.back().render_cache_enabled = plan.value("trade_render_cache", true);
        configurations.back().grid_cache_enabled = plan.value("grid_level_cache", true);
        if (chart_pair_index < sources.size()) {
            configurations.back().chart_pair_index = chart_pair_index;
            configurations.back().charts.emplace_back();
        }
        const bool inserted = matrix.emplace(
            GridIdentity{number(config.step), number(config.tp), config.exchange_tp_half_percent,
                config.global_tp_half_percent, config.grid_depth_pct, config.addition_age_ms, config.keep_resting_addition,
                config.max_additions, config.young_five_buys, config.rank_tp_points, static_cast<unsigned>(config.rank_grace_policy), static_cast<unsigned>(config.rank_trigger),
                config.resting_grid_buys},
            ProfileIdentity{config.stale_entry_depth_quarters, config.mature_global_after_days,
                config.third_buy_pause_days, config.holding_tp_ms, config.holding_tp_half},
            SelectionIdentity{config.selection_k, config.selection_score, config.selection_weight,
                config.first_buy_confirm_reviews, config.one_per_venue, config.peer_book != nullptr, config.peer_asset, config.peer_extend},
            config.position_tp, config.zero_venue_tp, config.zero_global_tp, config.restart_global_minimum,
            config.independent_minute_cycles).second;
        require(config_ids.insert(config.id).second && inserted,
                "duplicate research configuration");
    }
    std::vector<std::pair<std::size_t, std::size_t>> joint_pairs;
    const bool shared_right = plan.contains("shared_joint_right_v1");
    require(!shared_right || (plan.at("shared_joint_right_v1") == true && plan.contains("joint_daily_v1")),
            "missing shared joint group");
    if (plan.contains("joint_daily_v1")) {
        const auto& groups = plan.at("joint_daily_v1");
        const auto cycle_study = std::any_of(configurations.begin(), configurations.end(),
            [](const auto& c) { return c.restart_global_minimum; });
        require(balance_daily && buy_age_study && groups.is_array() && !groups.empty() &&
                groups.size() <= (cycle_study ? 6U : 4U) && block_bytes <= (32U << 20), "invalid joint balance study");
        for (const auto& group : groups) {
            require(group.is_array() && group.size() == 2 && group.at(0).is_number_unsigned() &&
                    group.at(1).is_number_unsigned(), "invalid joint book indices");
            const auto i = group[0].get<std::size_t>(), j = group[1].get<std::size_t>();
            require(i < configurations.size() && j < configurations.size() && i != j &&
                configurations[i].joint.marks.empty() &&
                (shared_right && !joint_pairs.empty() ? j == joint_pairs.front().second
                                                       : configurations[j].joint.marks.empty()),
                "repeated or missing joint book");
            joint_pairs.emplace_back(i, j);
            configurations[i].joint.marks.resize(venues.size()+1);
            // Workers write only the unique left book. A shared right tape
            // remains read-only until all joint reductions have completed.
            if (configurations[j].joint.marks.empty())
                configurations[j].joint.marks.resize(venues.size()+1);
        }
        for (auto& config : configurations) {
            require(config.portfolio_phases && config.selection_k, "joint study requires ranked phase tapes");
            config.stability_audit = true;
        }
    }
    const auto prepare_grid_products = [&](unsigned step_index, const std::vector<Rational>& factors) {
        for (auto& source : sources) {
            if (source.rules.significant || source.grid_products[step_index]) continue;
            const auto key = std::make_pair(step_index, number(source.rules.price_tick));
            auto [products, added] = product_tables.try_emplace(key);
            if (added) {
                products->second.reserve(factors.size());
                for (const auto& factor : factors)
                    products->second.emplace_back(factor, source.rules.price_tick);
            }
            source.grid_products[step_index] = &products->second;
        }
    };
    for (auto& config : configurations) {
        auto [entry, inserted] = factor_tables.try_emplace(number(config.step));
        if (inserted) {
            auto& table = entry->second; table.reserve(185); table.emplace_back(1);
            for (unsigned i = 1; i <= 184; ++i) table.push_back(table.back() * config.ratio);
            for (const auto& factor : table) (void)factor.ratio();
        }
        config.factors = &entry->second;
        if (inserted && aggregate_matrix) prepare_grid_products(config.grid_index, entry->second);
    }
    if (selection_optimizations && std::any_of(configurations.begin(), configurations.end(), [](const auto& config) {
        return config.selection_k && config.selection_weight != "fixed";
    })) for (unsigned i = 0; i < selection_factors.size(); ++i)
        prepare_grid_products(i * 2 + 1, selection_factors[i]);
    if (full) {
        require(venues.size() == 7 && configurations.size() == 540, "full replay requires all seven venues and 540 configurations");
        for (std::int64_t step = 1; step <= 20; ++step) for (std::int64_t tp = 4; tp <= 30; ++tp)
            require(matrix.contains({{number(Rational(step) / Rational(200)),
                number(Rational(tp) / Rational(200)), 0, 0, 60, 0, false, 0, false, 0, 0, 0, 1}, {}, {}, Configuration::PositionTp::Ordinary, false, false, false, false}),
                    "full replay matrix differs from the approved 20 by 27 matrix");
    }
    if (matrix_batch && !gap_free) require(venues.size() == 7, "aggregate matrix batch requires all seven venues");
    fs::path output(plan.at("output_dir").get<std::string>());
    require(output.is_absolute() && output != output.root_path(), "absolute dedicated output directory required");
    output = fs::weakly_canonical(output);
    for (const auto* protected_root : {"/opt/datasets", "/opt/module1_n", "/opt/module_1_multi"}) {
        const auto relative = output.lexically_relative(protected_root).string();
        require(relative.starts_with("..") || relative.empty(), "research output cannot modify protected inputs");
    }
    require(!fs::is_symlink(output), "output directory cannot be a symlink");
    if (!resume) require(!fs::exists(output) || fs::is_empty(output), "fresh research output directory must be empty");
    else require(fs::is_directory(output) && !fs::exists(output / "summary.json"), "resume requires an unfinished research directory");
    fs::create_directories(output);
    File lock(::open((output / ".lock").c_str(), O_RDWR | O_CREAT | O_CLOEXEC | O_NOFOLLOW, 0600));
    require(lock.fd >= 0 && ::flock(lock.fd, LOCK_EX | LOCK_NB) == 0, "research output already has an owner");
    const auto plan_hash = scientific_hash(plan), build_hash = executable_hash();
    const auto wall_start = Clock::now();
    J progress { {"schema", "grid-research-sweep-progress-v1"}, {"status", "VALIDATING"}, {"mode", mode},
        {"plan_sha256", plan_hash}, {"build_sha256", build_hash}, {"source_count", sources.size()},
        {"configuration_count", configurations.size()}, {"input_records", input_rows}, {"processed_records", 0},
        {"processed_blocks", 0}, {"validated_sources", 0}, {"checkpoint_count", 0},
        {"chart_mode", chart_mode}, {"charts_available", chart_mode == "eager"} };
    auto last_progress = Clock::time_point{};
    std::string published_status;
    const auto report_progress = [&](bool force = false) {
        const auto now = Clock::now();
        const auto status = progress.at("status").get<std::string>();
        if (!force && status == published_status && now - last_progress < std::chrono::milliseconds(progress_interval_ms)) return;
        progress["elapsed_seconds"] = elapsed(wall_start); progress["rss_bytes"] = rss_bytes();
        atomic_json(output / "progress.json", progress, false);
        if (forward_progress) forward_progress(progress);
        last_progress = now; published_status = status;
    };
    auto last_resource_check = Clock::time_point{};
    const auto check_resources = [&](bool force = false) {
        const auto now = Clock::now();
        if (!force && now - last_resource_check < std::chrono::seconds(1)) return;
        resources(limits, output); last_resource_check = now;
    };
    try {
        check_resources(); report_progress();
        if (!resume) atomic_json(output / "plan.json", plan);
        Audit audited; const auto audit_begin = Clock::now();
        if (batch && !batch->identities.empty()) {
            require(batch->sources_sha256 == sha(plan.at("sources").dump()) && batch->identities.size() == sources.size(),
                    "benchmark source roster changed");
            for (std::size_t i = 0; i < sources.size(); ++i) {
                sources[i].identity = batch->identities[i]; sources[i].dyadic_places = batch->dyadic_places[i];
                sources[i].check_identity();
            }
            audited = batch->audit; progress["validated_sources"] = sources.size();
        } else {
            audited = audit_sources(sources, true, audit_threads, [&](std::size_t count) {
                progress["validated_sources"] = count; check_resources(); report_progress();
            });
            if (batch) {
                batch->sources_sha256 = sha(plan.at("sources").dump()); batch->audit = audited;
                for (const auto& source : sources) {
                    batch->identities.push_back(source.identity); batch->dyadic_places.push_back(source.dyadic_places);
                }
            }
        }
        require(!gap_free || (audited.gaps == 0 && audited.missing_minutes == 0),
                "gap-free selection contains missing source minutes");
        const double audit_seconds = elapsed(audit_begin);
        Scale total_scale;
        std::vector<Scale> venue_scales(venues.size());
        std::map<std::tuple<unsigned, unsigned, std::string>, std::uint32_t> render_groups;
        for (auto& source : sources) {
            const auto amount_scale = Scale::for_value(source.rules.amount_tick);
            source.quantity_scale = amount_scale;
            source.quantity_coefficient = amount_scale.encode(source.rules.amount_tick);
            const auto price_scale = Scale::for_value(source.rules.price_tick);
            source.money_scale = Scale(std::max(source.dyadic_places, price_scale.twos()) + amount_scale.twos() + 2,
                                       price_scale.fives() + amount_scale.fives() + 3);
            source.minimum_cost_units = Integer::from_rational_integer(
                (source.rules.min_cost * Scale().decode(source.money_scale.denominator())).rounded(Rational(1), true));
            // Identical scales and amount ticks imply identical exact numeric
            // trade text. Venue/symbol/time/sequence stay outside this cache.
            const auto key = std::make_tuple(source.money_scale.twos(), source.money_scale.fives(), number(source.rules.amount_tick));
            source.render_group = render_groups.try_emplace(key, static_cast<std::uint32_t>(render_groups.size())).first->second;
            total_scale = units::common_scale(total_scale, source.money_scale);
            venue_scales[source.venue_index] = units::common_scale(venue_scales[source.venue_index], source.money_scale);
        }
        for (auto& source : sources) {
            source.to_total = source.money_scale.coefficient_to(total_scale);
            source.to_venue = source.money_scale.coefficient_to(venue_scales[source.venue_index]);
            source.shared_mark_scale = source.to_total == source.to_venue;
            source.price_coefficient = std::make_unique<units::Float32Coefficient>(source.rules.amount_tick, source.money_scale);
        }
        for (auto& config : configurations) config.bind_scales(sources, total_scale, venue_scales);
        // Buffers outlive the pool, including an input error after submission.
        Block current, next;
        Workers workers(static_cast<unsigned>(std::min<std::size_t>(thread_count, configurations.size())), configurations, sources,
                        scheduler == "dynamic");
        std::vector<std::uint64_t> positions;
        std::uint64_t processed = 0, blocks = 0, checkpoint_count = 0; std::int64_t last_ms = 0;
        J restored;
        double checkpoint_restore_seconds = 0;
        if (resume) {
            const auto restore_begin = Clock::now();
            progress["status"] = "RESTORING"; report_progress(true);
            const auto pulse = [&] { check_resources(); report_progress(); };
            try { restored = load_checkpoint(output / "checkpoint.latest.json", plan_hash, build_hash, configurations, sources, workers, pulse); }
            catch (const std::exception&) {
                restored = load_checkpoint(output / "checkpoint.previous.json", plan_hash, build_hash, configurations, sources, workers, pulse);
                progress["checkpoint_fallback"] = true;
            }
            positions = restored.at("positions").get<std::vector<std::uint64_t>>();
            processed = restored.at("processed_records"); blocks = restored.at("processed_blocks"); last_ms = restored.at("last_ms");
            checkpoint_count = restored.value("checkpoint_count", std::uint64_t{0});
            progress["checkpoint_count"] = checkpoint_count;
            checkpoint_restore_seconds = elapsed(restore_begin);
        }
        const bool rank_events = std::any_of(configurations.begin(), configurations.end(),
            [](const auto& c){ return c.rank_audit; });
        const bool portfolio_events = std::any_of(configurations.begin(), configurations.end(),
            [](const auto& c){ return c.portfolio_phases; });
        const bool binary_series = detailed || balance_series || trade_trace || rank_events || portfolio_events;
        File series(::open((output / (binary_series ? "series.bin" : "series.jsonl")).c_str(), O_RDWR | O_CREAT | O_CLOEXEC | O_NOFOLLOW, 0600));
        File trades(tracing ? ::open((output / "trades.jsonl").c_str(), O_RDWR | O_CREAT | O_CLOEXEC | O_NOFOLLOW, 0600) : -1);
        require(series.fd >= 0 && (!tracing || trades.fd >= 0), "cannot open bounded research outputs");
        StreamHash series_hash, trades_hash;
        restore_output(series.fd, resume ? restored.at("series_offset").get<std::uint64_t>() : 0,
                       resume ? restored.at("series_sha256").get<std::string>() : "", &series_hash);
        if (tracing) restore_output(trades.fd, resume ? restored.at("trace_offset").get<std::uint64_t>() : 0,
                                    resume ? restored.at("trace_sha256").get<std::string>() : "", &trades_hash);
        const auto reader_setup_begin = Clock::now();
        Merger merger(sources, positions, start, end, plan.value("max_records", std::uint64_t{0}), block_bytes, max_groups, warmup_until,
                      source_buffer_records);
        const double reader_setup_seconds = elapsed(reader_setup_begin);
        merger.generated = processed;
        const auto record_capacity = block_bytes / sizeof(Record) + 1 + sources.size();
        const bool ranked_daily = balance_daily && !warmup_until && !plan.contains("max_records") &&
            std::all_of(configurations.begin(), configurations.end(), [](const Configuration& c) {
                return c.selection_k && c.selection_optimizations && c.limit_orders && !c.pair_monthly_enabled;
            });
        if (ranked_daily) current.column_stride = next.column_stride = 1;
        else { current.records.reserve(record_capacity); next.records.reserve(record_capacity); }
        auto checkpoint_time = Clock::now();
        double checkpoint_elapsed = 0, output_elapsed = 0;
        CheckpointTiming checkpoint_timing, output_timing;
        const auto update_timings = [&] {
            const auto strategy = workers.strategy_timing();
            progress["reader"] = merger.timing.report();
            progress["timings"] = {{"strategy_wall_seconds", strategy.wall_seconds},
                {"checkpoint_restore_seconds", checkpoint_restore_seconds},
                {"reader_setup_seconds", reader_setup_seconds}, {"source_read_seconds", merger.timing.read_seconds},
                {"strategy_worker_wall_seconds", strategy.worker_wall_seconds},
                {"strategy_worker_cpu_seconds", strategy.worker_cpu_seconds},
                {"thread_boundary_wait_seconds", strategy.tail_wait_seconds},
                {"checkpoint_seconds", checkpoint_elapsed},
                {"checkpoint_preparation_wall_seconds", checkpoint_timing.preparation_wall_seconds},
                {"checkpoint_preparation_worker_wall_seconds", checkpoint_timing.preparation_worker_wall_seconds},
                {"checkpoint_preparation_worker_cpu_seconds", checkpoint_timing.preparation_worker_cpu_seconds},
                {"checkpoint_serialization_wait_seconds", checkpoint_timing.serialization_wait_seconds},
                {"checkpoint_write_seconds", checkpoint_timing.write_seconds},
                {"checkpoint_fsync_seconds", checkpoint_timing.fsync_seconds}, {"output_seconds", output_elapsed},
                {"output_preparation_worker_cpu_seconds", output_timing.preparation_worker_cpu_seconds},
                {"output_preparation_worker_wall_seconds", output_timing.preparation_worker_wall_seconds},
                {"output_serialization_wait_seconds", output_timing.serialization_wait_seconds},
                {"output_write_seconds", output_timing.write_seconds}};
        };
        const auto save_checkpoint = [&] {
            if (feature_reader) feature_reader->verify_unchanged();
            const auto began = Clock::now();
            progress["status"] = "CHECKPOINTING"; update_timings(); report_progress();
            const J header { {"schema", "grid-research-sweep-checkpoint-v1"}, {"plan_sha256", plan_hash},
                {"build_sha256", build_hash}, {"processed_records", processed}, {"processed_blocks", blocks},
                {"checkpoint_count", checkpoint_count + 1},
                {"binary_series", binary_series},
                {"last_ms", last_ms}, {"positions", positions} };
            checkpoint_timing.add(checkpoint(output, header, configurations, series.fd, trades.fd, workers,
                series_hash, trades_hash, [&] { check_resources(true); report_progress(); }));
            checkpoint_time = Clock::now();
            ++checkpoint_count; progress["checkpoint_count"] = checkpoint_count;
            checkpoint_elapsed += elapsed(began);
            progress["status"] = "RUNNING"; update_timings();
        };
        const auto replay_begin = Clock::now(); double merge_seconds = 0, wait_seconds = 0;
        std::size_t input_buffers_peak_bytes_estimate = 0, input_coefficients_peak_bytes_estimate = 0;
        auto measured_begin = replay_begin;
        bool measuring = warmup_until == 0;
        std::uint64_t measured_records = 0, measured_blocks = 0, measured_filled_blocks = 0;
        auto merge_begin = Clock::now(); bool have = merger.next(current); merge_seconds += elapsed(merge_begin);
        bool duration_stopped = false;
        progress["status"] = "RUNNING"; update_timings(); report_progress(true);
        while (have) {
            if (!measuring && current.group_ms(0) >= warmup_until) {
                measured_begin = Clock::now(); measuring = true;
            }
            workers.submit(current);
            merge_begin = Clock::now(); const bool have_next = merger.next(next); merge_seconds += elapsed(merge_begin);
            input_buffers_peak_bytes_estimate = std::max(input_buffers_peak_bytes_estimate,
                current.capacity_bytes_estimate() + next.capacity_bytes_estimate());
            input_coefficients_peak_bytes_estimate = std::max(input_coefficients_peak_bytes_estimate,
                current.coefficient_heap_estimate + next.coefficient_heap_estimate);
            const auto wait_begin = Clock::now(); workers.wait(); wait_seconds += elapsed(wait_begin);
            if (!joint_pairs.empty()) {
                workers.submit_jobs(joint_pairs.size(), [&](std::size_t index) {
                    const auto [i,j] = joint_pairs[index];
                    joint_slices(configurations[i], configurations[j], venues);
                });
                workers.wait();
            }
            processed += current.count(); ++blocks; positions = current.positions;
            if (measuring) {
                measured_records += current.count(); ++measured_blocks;
                if (current.filled) ++measured_filled_blocks;
            }
            last_ms = current.group_ms(current.group_venue_masks.size() - 1) + 3000;
            const auto output_begin = Clock::now();
            if (chart_mode == "eager" || balance_series || tracing || trade_trace || rank_events || portfolio_events)
                output_timing.add(append_pending(configurations, series.fd, trades.fd, venues, workers, &series_hash, &trades_hash));
            output_elapsed += elapsed(output_begin);
            progress["status"] = "RUNNING"; progress["processed_records"] = processed;
            progress["processed_blocks"] = blocks; progress["last_ms"] = last_ms;
            update_timings();
            progress["timings"]["merge_seconds"] = merge_seconds;
            progress["timings"]["worker_wait_seconds"] = wait_seconds;
            progress["measured_records"] = measured_records;
            progress["measured_filled_blocks"] = measured_filled_blocks;
            progress["input_buffers_peak_bytes_estimate"] = input_buffers_peak_bytes_estimate;
            check_resources();
            if (interrupted || (stop_after != 0 && blocks >= stop_after)) {
                save_checkpoint(); progress["status"] = "CHECKPOINTED"; report_progress(); return 3;
            }
            if (checkpoint_seconds == 0 || elapsed(checkpoint_time) >= checkpoint_seconds) save_checkpoint();
            report_progress();
            if (duration != 0 && elapsed(replay_begin) >= duration) { duration_stopped = true; save_checkpoint(); break; }
            std::swap(current, next); have = have_next;
        }
        const double replay_seconds = elapsed(replay_begin);
        const double measured_replay_seconds = measuring ? elapsed(measured_begin) : 0;
        for (auto& config : configurations) for (std::size_t i = 0; i < config.charts.size(); ++i) config.flush_chart(i);
        if (feature_reader) feature_reader->verify_unchanged();
        const auto balance_end = (plan.contains("max_records") || duration_stopped) ?
            (processed ? std::min(end, last_ms - last_ms % minute_ms + minute_ms) : start) : end;
        for (auto& config : configurations) config.flush_balance_series(balance_end);
        const auto final_output_begin = Clock::now();
        if (chart_mode == "eager" || balance_series || tracing || trade_trace || rank_events || portfolio_events)
            output_timing.add(append_pending(configurations, series.fd, trades.fd, venues, workers, &series_hash, &trades_hash));
        require(::fsync(series.fd) == 0 && (trades.fd < 0 || ::fsync(trades.fd) == 0), "final series synchronization failed");
        output_elapsed += elapsed(final_output_begin);
        progress["status"] = "VERIFYING"; report_progress();
        const auto verification_begin = Clock::now();
        if (batch) for (const auto& source : sources) source.check_identity();
        else (void)audit_sources(sources, false, audit_threads, [&](std::size_t count) {
            progress["verified_sources"] = count; check_resources(); report_progress();
        });
        const double verification_seconds = elapsed(verification_begin);
        const auto publication_begin = Clock::now();
        const auto statistics_end = plan.contains("max_records") || duration_stopped ? std::min(end, last_ms + 1) : end;
        const auto result_output = plan.value("result_output", std::string("json"));
        require(result_output == "json" || result_output == "framed_msgpack_v1", "unsupported result output");
        const bool binary_results = result_output == "framed_msgpack_v1";
        const auto statistics_begin = Clock::now();
        if (statistics_mode == "monthly_v1") {
            workers.submit_jobs(configurations.size(), [&](std::size_t index) {
                auto& config = configurations[index];
                if (config.addition_age_ms || !config.rank_deadlines.empty()) config.expire_additions(statistics_end - 1);
                config.advance_performance(statistics_end);
                if (!config.holding_clocks.empty() && statistics_end > start &&
                    (config.holding_months.empty() || config.holding_months.back()[0] != statistics_end))
                    config.close_holding_month(statistics_end);
                if (pair_monthly) config.advance_pair_months(statistics_end);
            });
            workers.wait([&] { check_resources(); report_progress(); });
        }
        double statistics_report_seconds = elapsed(statistics_begin);
        auto fingerprint = publish_pairs(output, configurations, sources, workers, plan.value("keep_results", true), output_timing,
            [&] { check_resources(true); report_progress(); }); check_resources();
        J results = J::array();
        double worker_seconds = 0;
        std::uint64_t render_hits = 0, render_misses = 0, render_bypasses = 0;
        std::uint64_t grid_hits = 0, grid_misses = 0, grid_bypasses = 0;
        for (const auto& config : configurations) {
            render_hits += config.render_cache_hits; render_misses += config.render_cache_misses;
            render_bypasses += config.render_cache_bypasses;
            grid_hits += config.grid_cache_hits; grid_misses += config.grid_cache_misses;
            grid_bypasses += config.grid_cache_bypasses;
            worker_seconds += config.worker_seconds;
        }
        const auto report = [&](std::size_t index) {
            const auto& config = configurations[index];
            J venue_results = J::array();
            for (std::size_t i = 0; i < venues.size(); ++i) {
                auto row = config.venues[i].report(); row["venue"] = venues[i]; venue_results.push_back(std::move(row));
            }
            J result {{"id", config.id}, {"step_pct", number(config.step * Rational(100))},
                {"tp_pct", number(config.tp * Rational(100))}, {"trade_hash", hex(config.digest.data(), config.digest.size())},
                {"total", config.total.report()}, {"venues", std::move(venue_results)}};
            if (!config.position_tp_name.empty()) result["position_tp_v1"] = config.position_tp_name;
            if (config.rank_exit_enabled()) {
                result["rank_exit_v1"] = config.rank_terms(); result["rank_counts"] = config.rank_counts();
            }
            if (config.max_additions) result["max_additions_v1"] = config.max_additions;
            if (config.young_five_buys) result["young_five_buys_v1"] = config.young_five_buys;
            if (config.resting_grid_buys > 1) result["resting_grid_buys_v1"] = config.resting_grid_buys;
            if (config.addition_age_ms) result["addition_age_v1"] = {{"days", config.addition_age_ms / (1440 * minute_ms)},
                {"resting_buy", config.keep_resting_addition ? "keep" : "cancel"}};
            if (config.explicit_grid_depth) result["grid_depth_pct"] = number(Rational(config.grid_depth_pct));
            if (config.aggregate_reporting) {
                result["exchange_tp_pct"] = config.exchange_tp_half_percent == 0 ? J(nullptr) :
                    J(number(Rational(config.exchange_tp_half_percent) / Rational(2)));
                result["global_tp_pct"] = config.global_tp_half_percent == 0 ? J(nullptr) :
                    J(number(Rational(config.global_tp_half_percent) / Rational(2)));
                result["aggregate_cycles"] = config.cycle_report();
                if (!config.holding_clocks.empty()) result["aggregate_cycles"]["monthly_holding_v1"] = config.holding_months;
                if (record_episodes) {
                    result["aggregate_cycles"].erase("exit_episode_state_v1");
                    result["aggregate_cycles"]["tp_exit_episodes_v1"] = config.exit_episode_report(venues);
                }
                if (record_sell_wait) {
                    result["aggregate_cycles"].erase("filled_sell_wait_v1");
                    result["aggregate_cycles"]["tp_sell_wait_v1"] = config.sell_wait_report(statistics_end, venues);
                }
                for (std::size_t i = 0; i < venues.size(); ++i) result["aggregate_cycles"]["venues"][i]["venue"] = venues[i];
                result["pair_fingerprint"] = config.pair_fingerprint;
            }
            if (config.performance_enabled) result["performance"] = config.performance_report(statistics_end, venues);
            if (config.balance_enabled) result["balances"] = config.balance_report(balance_end, venues);
            if (config.pair_monthly_enabled) {
                result["pair_months"] = config.pair_month_report(statistics_end);
                result["exposure"] = config.exposure_report(statistics_end, venues);
            }
            if (config.holding_tp_ms) result["holding_tp_counts"] = config.holding_tp_counts;
            if (config.peer_book) result["peer_first_buy_v1"] = {{"scope", config.peer_asset ? "asset" : "market"},
                {"replacement", config.peer_extend ? "venue" : "inside"}};
            if (config.selection_offset_ms) result["selection_review_offset_minutes_v1"] = review_offset;
            if (config.delay_buy) result["delay_buy_1m_v1"] = true;
            if (config.restart_global_minimum) result["global_minimum_restart_v1"] = true;
            if (config.independent_minute_cycles) result["independent_minute_tp_cycles_v1"] = true;
            if (stale_zero) result["stale_zero_tp_v1"] = true;
            if (plan.at("configurations").at(index).contains("tp_freshness_v1"))
                result["tp_freshness_v1"] = config.zero_venue_tp ? (config.zero_global_tp ? "zero" : "venue")
                                                                : (config.zero_global_tp ? "portfolio" : "fresh");
            if (config.strict_grid) result["grid_buy_policy_v2"] = config.skip_crossed ? "skip" : "wait";
            if (single_daily) result["single_daily_v1"] = true;
            if (config.selection_k && config.selection_review_ms != review_minutes * minute_ms)
                result["selection_review_minutes"] = config.selection_review_ms / minute_ms;
            if (config.selection_k) result["portfolio_selection"] = config.selection_report(balance_end);
            if (config.detail_enabled) {
                J scoped = J::array();
                for (std::size_t i = 0; i < venues.size(); ++i)
                    scoped.push_back({{"venue", venues[i]}, {"monthly", config.performance[i + 1].drawdown_report(
                        std::min(statistics_end, config.venue_performance_ends[i]), config.venues[i])}});
                result["detail"] = {{"schema", "grid-detail-risk-v1"},
                    {"definition", "maximum_lifetime_peak_shortfall_attained_in_month"},
                    {"total", config.performance[0].drawdown_report(statistics_end, config.total)}, {"venues", std::move(scoped)}};
            }
            return result;
        };
        J binary_descriptor;
        std::uint64_t tmpfs_staged_bytes = 0;
        if (binary_results) {
            const auto began = Clock::now();
            const auto temporary = output / "configurations.bin.tmp";
            File file(::open(temporary.c_str(), O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC | O_NOFOLLOW, 0600));
            require(file.fd >= 0, "cannot create framed result output");
            StreamHash file_hash, canonical_hash;
            // Only the transient frame stream may enter tmpfs. The native frame,
            // checkpoints and all published catalog files still commit on disk.
            constexpr std::uint64_t staging_cap = 64U * 1024U * 1024U;
            File staging;
            if (plan.value("tmpfs_frame_staging_v1", false) &&
                available_bytes() >= limits.available + staging_cap) {
                struct statvfs shm {};
                if (::statvfs("/dev/shm", &shm) == 0 &&
                    static_cast<std::uint64_t>(shm.f_bavail) * shm.f_frsize >= staging_cap)
                    staging.fd = ::open("/dev/shm", O_TMPFILE | O_RDWR | O_CLOEXEC, 0600);
            }
            std::uint64_t staged = 0;
            const auto drain = [&] {
                if (!staged) return;
                std::uint64_t offset = 0;
                std::array<char, 64U * 1024U> block;
                while (offset < staged) {
                    const auto count = ::pread(staging.fd, block.data(),
                        std::min<std::uint64_t>(block.size(), staged - offset), static_cast<off_t>(offset));
                    if (count < 0 && errno == EINTR) continue;
                    require(count > 0, "cannot read staged frames");
                    write_all(file.fd, {block.data(), static_cast<std::size_t>(count)});
                    offset += static_cast<std::uint64_t>(count);
                }
                tmpfs_staged_bytes += staged; staged = 0;
                require(::ftruncate(staging.fd, 0) == 0 && ::lseek(staging.fd, 0, SEEK_SET) == 0,
                    "cannot release temporary frame space");
            };
            const auto emit = [&](std::string_view bytes) {
                if (staging.fd >= 0) {
                    if (staged + bytes.size() > staging_cap) drain();
                    require(bytes.size() <= staging_cap, "oversized frame staging chunk");
                    write_all(staging.fd, bytes); staged += bytes.size();
                } else write_all(file.fd, bytes);
                file_hash.add(bytes);
            };
            emit("GRIDMP1\n"); canonical_hash.add("[");
            // Only four configuration reports are prepared concurrently. Include
            // DOM, canonical text, MessagePack and bounded queue storage in the
            // existing 1 GiB serialization budget; never hold all monthly reports.
            std::vector<std::string> canonical(configurations.size());
            output_timing.add(parallel_stream(configurations.size(), workers,
                [&](std::size_t index, const ChunkSink& append) {
                    auto row = report(index);
                    canonical[index] = row.dump();
                    require(canonical[index].size() <= 16U * 1024U * 1024U, "configuration report exceeds frame bound");
                    const auto bytes = J::to_msgpack(row);
                    require(bytes.size() <= 16U * 1024U * 1024U, "configuration MessagePack exceeds frame bound");
                    const std::string_view payload(reinterpret_cast<const char*>(bytes.data()), bytes.size());
                    const auto checksum = parse_digest(sha(std::string(payload)));
                    std::string header(8, '\0');
                    for (std::size_t i = 0; i < 8; ++i) header[i] = static_cast<char>((static_cast<std::uint64_t>(bytes.size()) >> (8U * i)) & 255U);
                    header.append(reinterpret_cast<const char*>(checksum.data()), checksum.size());
                    append(header); append(payload);
                }, emit, [&](std::size_t index, bool before) {
                    if (!before) {
                        if (index) canonical_hash.add(",");
                        canonical_hash.add(canonical[index]);
                        std::string().swap(canonical[index]);
                        check_resources(true); report_progress();
                    }
                }, 4, 224U * 1024U * 1024U));
            canonical_hash.add("]");
            drain();
            require(::fsync(file.fd) == 0, "framed result synchronization failed");
            require(::rename(temporary.c_str(), (output / "configurations.bin").c_str()) == 0, "framed result publication failed");
            sync_directory(output);
            fingerprint["configurations_sha256"] = canonical_hash.finish();
            binary_descriptor = {{"format", "framed-msgpack-v1"}, {"file", "configurations.bin"},
                {"bytes", file_hash.bytes}, {"sha256", file_hash.finish()}};
            statistics_report_seconds += elapsed(began);
        } else {
            for (std::size_t index = 0; index < configurations.size(); ++index) results.push_back(report(index));
            fingerprint["configurations_sha256"] = sha(results.dump());
        }
        output_elapsed += elapsed(publication_begin);
        const std::string status = batch ? "PENDING_BATCH_VERIFICATION" :
            (full ? "COMPLETE" : (matrix_batch ? "COMPLETE_BATCH" : "COMPLETE_DIAGNOSTIC"));
        const auto strategy_timing = workers.strategy_timing();
        J summary { {"schema", "grid-research-sweep-result-v1"}, {"status", status}, {"mode", mode},
            {"assumption_based", true}, {"certified_historical_performance", false}, {"plan_sha256", plan_hash},
            {"build_sha256", build_hash}, {"source_count", sources.size()}, {"venue_order", venues},
            {"configuration_count", configurations.size()}, {"input_records", input_rows}, {"processed_records", processed},
            {"tmpfs_staged_frame_bytes", tmpfs_staged_bytes},
            {"measured_records", measured_records}, {"measured_blocks", measured_blocks},
            {"processed_blocks", blocks}, {"last_ms", last_ms}, {"duration_stopped", duration_stopped},
            {"checkpoint_count", checkpoint_count}, {"chart_mode", chart_mode}, {"charts_available", chart_mode == "eager"},
            {"statistics_mode", statistics_mode}, {"balance_statistics", balance_mode}, {"execution_model", execution_model},
            {"intraminute_order_v1", intraminute_order},
            {"fingerprint", fingerprint}, {"detailed_results_retained", plan.value("keep_results", true)},
            {"grid_level_cache", {{"enabled", plan.value("grid_level_cache", true)}, {"counting_scope", "current_process"},
                {"hits", grid_hits}, {"misses", grid_misses}, {"bypasses", grid_bypasses},
                {"entries_per_thread", GridLevelCache::capacity}, {"data_bytes_per_thread", sizeof(GridLevelCache)}}},
            {"trade_render_cache", {{"enabled", plan.value("trade_render_cache", true)},
                {"counting_scope", "current_process"},
                {"hits", render_hits}, {"misses", render_misses}, {"bypasses", render_bypasses},
                {"numeric_groups", render_groups.size()},
                {"entries_per_thread", TradeRenderCache::capacity},
                {"data_capacity_bound_per_thread", sizeof(TradeRenderCache) +
                    TradeRenderCache::capacity * TradeRenderCache::maximum_string_capacity}}},
            {"reader", merger.timing.report()},
            {"audit", {{"bytes", audited.bytes}, {"records", audited.rows}, {"gaps", audited.gaps},
                       {"missing_minutes", audited.missing_minutes}, {"source_sha256_verified", true}}},
            {"timings", {{"initial_audit_seconds", audit_seconds}, {"replay_seconds", replay_seconds},
                         {"statistics_report_seconds", statistics_report_seconds},
                         {"checkpoint_restore_seconds", checkpoint_restore_seconds},
                         {"reader_setup_seconds", reader_setup_seconds}, {"source_read_seconds", merger.timing.read_seconds},
                         {"input_decode_prepare_merge_seconds", std::max(0.0, reader_setup_seconds + merge_seconds - merger.timing.read_seconds)},
                         {"measured_replay_seconds", measured_replay_seconds},
                         {"merge_seconds", merge_seconds}, {"worker_wait_seconds", wait_seconds},
                         {"strategy_metrics_worker_seconds", worker_seconds}, {"checkpoint_seconds", checkpoint_elapsed},
                         {"strategy_wall_seconds", strategy_timing.wall_seconds},
                         {"strategy_worker_wall_seconds", strategy_timing.worker_wall_seconds},
                         {"strategy_worker_cpu_seconds", strategy_timing.worker_cpu_seconds},
                         {"thread_boundary_wait_seconds", strategy_timing.tail_wait_seconds},
                         {"checkpoint_preparation_wall_seconds", checkpoint_timing.preparation_wall_seconds},
                         {"checkpoint_preparation_worker_wall_seconds", checkpoint_timing.preparation_worker_wall_seconds},
                         {"checkpoint_preparation_worker_cpu_seconds", checkpoint_timing.preparation_worker_cpu_seconds},
                         {"checkpoint_serialization_wait_seconds", checkpoint_timing.serialization_wait_seconds},
                         {"checkpoint_write_seconds", checkpoint_timing.write_seconds},
                         {"checkpoint_fsync_seconds", checkpoint_timing.fsync_seconds},
                         {"output_preparation_worker_cpu_seconds", output_timing.preparation_worker_cpu_seconds},
                         {"output_preparation_worker_wall_seconds", output_timing.preparation_worker_wall_seconds},
                         {"output_serialization_wait_seconds", output_timing.serialization_wait_seconds},
                         {"output_write_seconds", output_timing.write_seconds}, {"output_fsync_seconds", output_timing.fsync_seconds},
                         {"output_seconds", output_elapsed}, {"final_verification_seconds", verification_seconds},
                         {"wall_seconds", elapsed(wall_start)}}},
            {"resources", {{"rss_bytes", rss_bytes()}, {"output_bytes", output_bytes(output)},
                           {"threads", thread_count}, {"block_bytes", block_bytes}, {"max_timestamp_groups_per_block", max_groups},
                           {"scheduler", scheduler}, {"measured_filled_blocks", measured_filled_blocks},
                           {"checkpoint_buffer_budget_bytes", checkpoint_timing.buffer_budget_bytes},
                           {"minimum_state_bytes", minimum_state_bytes}, {"reader_buffer_records", source_buffer_records},
                           {"audit_threads", audit_threads}, {"decoded_record_bytes", sizeof(Record)},
                           {"input_record_capacity_bytes", current.record_capacity_bytes() + next.record_capacity_bytes()},
                           {"input_buffers_peak_bytes_estimate", input_buffers_peak_bytes_estimate},
                           {"input_coefficients_peak_bytes_estimate", input_coefficients_peak_bytes_estimate},
                           {"output_buffer_budget_bytes", output_timing.buffer_budget_bytes}}},
            {"configurations", std::move(results)} };
        if (statistics_mode == "monthly_v1" && gap_free)
            summary["statistics_calendar_scope"] = "venue_own_observed_span_v1";
        if (uses_selection && selection_profile) {
            double update = 0, ladder = 0, exposure = 0, ladder_wait = 0;
            std::uint64_t ladder_hits = 0, ladder_misses = 0;
            for (const auto& config : configurations) {
                update += config.selection_update_seconds;
                ladder += config.selection_ladder_seconds;
                exposure += config.selection_exposure_seconds;
                ladder_wait += config.selection_lock_seconds;
                ladder_hits += config.selection_ladder_hits;
                ladder_misses += config.selection_ladder_misses;
            }
            summary["selection_profile"] = {
                {"optimized", selection_optimizations}, {"dispatch_feature_seconds", workers.selection_feature_seconds()},
                {"hourly_update_worker_seconds", update}, {"ladder_compute_worker_seconds", ladder},
                {"exposure_worker_seconds", exposure}, {"ladder_lock_wait_worker_seconds", ladder_wait}, {"ladder_cache_hits", ladder_hits},
                {"ladder_computations", ladder_misses}};
        }
        if (release_global_pairs) summary["release_closed_pairs_on_global_tp_v1"] = true;
        if (release_venue_pairs) summary["release_closed_pairs_on_venue_tp_v1"] = true;
        if (reprice_on_scope_tp) summary["reprice_sell_on_scope_tp_v1"] = true;
        if (hourly_exit_reprice) summary["hourly_pending_sell_reprice_v1"] = true;
        if (plan.contains("pending_sell_reprice_minutes_v1"))
            summary["pending_sell_reprice_minutes_v1"] = sell_review_minutes;
        if (each_quote) summary["reprice_on_each_observation_v1"] = true;
        if (each_minute) summary["reprice_sell_on_new_minute_v1"] = true;
        if (once_after_day) summary["review_pending_sell_once_after_day_v1"] = true;
        if (stale_zero) summary["stale_zero_tp_v1"] = true;
        if (once_after_hour) summary["review_pending_sell_once_after_hour_v1"] = true;
        if (keep_scope_sell) summary["keep_accepted_sell_on_scope_tp_v1"] = true;
        if (record_episodes) summary["record_exit_episodes_v1"] = true;
        if (record_sell_wait) summary["record_tp_sell_wait_v1"] = true;
        if (record_tp_signals) summary["record_tp_signals_v1"] = true;
        if (feature_reader && feature_reader->metadata().value("observed_bars_v1", false)) summary["observed_bars_v1"] = true;
        if (plan.contains("selection_review_minutes")) {
            summary["selection_review_minutes"] = review_minutes;
            summary["selection_bar_minutes"] = feature_reader->metadata().value("bar_minutes", 60U);
        }
        if (single_daily) summary["single_daily_v1"] = true;
        if (portfolio_events) {
            require(::fsync(series.fd) == 0, "portfolio phase synchronization failed");
            summary["portfolio_phases_v1"] = {{"file", "series.bin"}, {"bytes", series_hash.bytes},
                {"sha256", series_hash.finish()}};
        }
        if (rank_events) {
            require(::fsync(series.fd) == 0, "rank SELL evidence synchronization failed");
            summary["rank_sell_series_v1"] = {{"file", "series.bin"}, {"bytes", series_hash.bytes},
                {"sha256", series_hash.finish()}};
        }
        if (balance_daily) {
            require(::fsync(series.fd) == 0, "daily balance synchronization failed");
            summary["daily_balance_series_v1"] = {{"file", "series.bin"}, {"bytes", series_hash.bytes},
                {"sha256", series_hash.finish()}, {"workers", workers.size()}, {"tp_starts", execution_model == "limit_orders_v1"}};
        }
        if (binary_results) { summary.erase("configurations"); summary["binary_configurations"] = std::move(binary_descriptor); }
        atomic_json(output / "summary.json", summary);
        progress["status"] = status; progress["processed_records"] = processed; progress["processed_blocks"] = blocks;
        update_timings(); report_progress();
        if (!batch && plan.value("summary_stdout", true)) std::cout << summary.dump() << '\n';
        return 0;
    } catch (const std::exception& error) {
        progress["status"] = "FAILED"; progress["error"] = error.what();
        try { report_progress(); } catch (const std::exception&) {}
        throw;
    }
}
int run(const std::string& plan_path) {
    SignalGuard signals;
    auto plan = read_json(plan_path);
    if (!plan.contains("benchmark_variants")) return run_plan(plan);
    const auto variants = plan.at("benchmark_variants");
    require(plan.at("schema") == "grid-research-sweep-plan-v1" && plan.at("mode") == "calibration" &&
            plan.value("threads", 0U) == 32 && plan.value("chart_mode", std::string("eager")) == "on_demand" &&
            !plan.value("resume", false) && !plan.value("trace", false) && plan.value("duration_seconds", 0U) == 0 &&
            plan.value("stop_after_blocks", std::uint64_t{0}) == 0,
            "benchmark batch requires fresh on-demand calibration with 32 calculation threads");
    require(variants.is_array() && !variants.empty() && variants.size() <= 64 &&
            plan.value("max_records", std::uint64_t{0}) > 0 &&
            plan.at("max_records").get<std::uint64_t>() <= 16777216,
            "benchmark batch requires 1..64 variants and bounded frozen input");
    std::set<std::string> ids;
    const std::set<std::string> allowed {"id", "repeat", "scheduler", "block_bytes", "reader_buffer_records",
                                         "max_timestamp_groups", "keep_results"};
    for (const auto& variant : variants) {
        require(variant.is_object(), "invalid benchmark variant");
        for (auto it = variant.begin(); it != variant.end(); ++it) require(allowed.contains(it.key()), "benchmark variant changes frozen inputs");
        const auto id = variant.at("id").get<std::string>();
        require(!id.empty() && id.size() <= 128 && id != "." && id != ".." && ids.insert(id).second &&
                std::all_of(id.begin(), id.end(), [](unsigned char c) {
                    return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '-' || c == '_' || c == '.';
                }), "invalid or duplicate benchmark variant id");
    }
    require(variants.front().value("keep_results", true), "first benchmark variant must retain detailed results");
    fs::path output(plan.at("output_dir").get<std::string>());
    require(output.is_absolute() && output != output.root_path() && !fs::is_symlink(output), "absolute fresh benchmark output required");
    output = fs::weakly_canonical(output);
    for (const auto* root : {"/opt/datasets", "/opt/module1_n", "/opt/module_1_multi"}) {
        const auto relative = output.lexically_relative(root).string();
        require(relative.starts_with(".."), "benchmark output cannot modify protected inputs");
    }
    require(!fs::exists(output) || fs::is_empty(output), "benchmark output directory must be empty");
    fs::create_directories(output);
    File lock(::open((output / ".lock").c_str(), O_RDWR | O_CREAT | O_CLOEXEC | O_NOFOLLOW, 0600));
    require(lock.fd >= 0 && ::flock(lock.fd, LOCK_EX | LOCK_NB) == 0, "benchmark output already has an owner");
    atomic_json(output / "plan.json", plan);
    const auto batch_plan_hash = sha(plan.dump());
    const auto& limits_json = plan.at("runtime_limits");
    const Limits limits {limits_json.at("rss_bytes"), limits_json.at("min_available_bytes"),
                         limits_json.at("min_free_disk_bytes"), limits_json.at("max_output_bytes")};
    const auto began = Clock::now();
    BatchAudit audit;
    J results = J::array(), expected_fingerprint;
    J progress {{"schema", "grid-research-sweep-progress-v1"}, {"mode", "calibration"}, {"status", "VALIDATING"},
                {"variant_count", variants.size()}, {"processed_records", 0}, {"threads", 32}};
    plan.erase("benchmark_variants");
    try {
        for (std::size_t i = 0; i < variants.size(); ++i) {
            const auto& variant = variants[i];
            auto member = plan;
            for (auto it = variant.begin(); it != variant.end(); ++it)
                if (it.key() != "id" && it.key() != "repeat") member[it.key()] = it.value();
            const auto id = variant.at("id").get<std::string>();
            const auto directory = output / id;
            member["output_dir"] = directory.string();
            member["keep_results"] = variant.value("keep_results", i == 0);
            const int status = run_plan(member, &audit, [&](const J& value) {
                progress = value; progress["variant_id"] = id; progress["variant_index"] = i;
                progress["variant_count"] = variants.size(); progress["batch_elapsed_seconds"] = elapsed(began);
                resources(limits, output, true); atomic_json(output / "progress.json", progress, false);
            });
            require(status == 0 && !interrupted, "benchmark batch interrupted; remaining members were not started");
            const auto summary = read_json(directory / "summary.json");
            const auto fingerprint = summary.at("fingerprint");
            if (expected_fingerprint.is_null()) expected_fingerprint = fingerprint;
            else require(expected_fingerprint == fingerprint, "benchmark variant exact financial fingerprint mismatch");
            results.push_back({{"id", id}, {"repeat", variant.value("repeat", 0U)}, {"result_dir", directory.string()},
                {"summary_path", (directory / "summary.json").string()}, {"fingerprint", fingerprint}});
            resources(limits, output, true);
        }
        progress["status"] = "VERIFYING"; atomic_json(output / "progress.json", progress, false);
        std::vector<Source> sources; sources.reserve(plan.at("sources").size());
        for (const auto& source : plan.at("sources")) sources.emplace_back(source);
        std::sort(sources.begin(), sources.end(), [](const Source& a, const Source& b) {
            return std::tie(a.venue, a.symbol, a.id) < std::tie(b.venue, b.symbol, b.id);
        });
        require(sources.size() == audit.identities.size(), "benchmark final source roster mismatch");
        for (std::size_t i = 0; i < sources.size(); ++i) sources[i].identity = audit.identities[i];
        const auto verify_begin = Clock::now();
        auto last_progress = Clock::time_point{};
        (void)audit_sources(sources, false, plan.value("audit_threads", 8U), [&](std::size_t count) {
            const auto now = Clock::now();
            if (count != sources.size() && now - last_progress < std::chrono::seconds(1)) return;
            progress["verified_sources"] = count; progress["batch_elapsed_seconds"] = elapsed(began);
            resources(limits, output, true); atomic_json(output / "progress.json", progress, false); last_progress = now;
        });
        const auto verify_seconds = elapsed(verify_begin);
        for (const auto& variant : results) {
            const fs::path directory(variant.at("result_dir").get<std::string>());
            auto summary = read_json(directory / "summary.json");
            summary["status"] = "COMPLETE_DIAGNOSTIC"; summary["batch_source_sha256_verified"] = true;
            atomic_json(directory / "summary.json", summary);
            auto child_progress = read_json(directory / "progress.json"); child_progress["status"] = "COMPLETE_DIAGNOSTIC";
            child_progress["batch_source_sha256_verified"] = true; atomic_json(directory / "progress.json", child_progress, false);
        }
        const J summary {{"schema", "grid-research-sweep-benchmark-batch-v1"}, {"status", "COMPLETE_DIAGNOSTIC"},
            {"mode", "calibration"}, {"variants", results}, {"fingerprint", expected_fingerprint},
            {"source_count", sources.size()}, {"configuration_count", plan.at("configurations").size()},
            {"plan_sha256", batch_plan_hash}, {"sources_sha256", audit.sources_sha256},
            {"build_sha256", executable_hash()}, {"source_sha256_verified", true},
            {"source_audit_passes", 2}, {"final_verification_seconds", verify_seconds}, {"wall_seconds", elapsed(began)}};
        atomic_json(output / "batch-summary.json", summary); atomic_json(output / "summary.json", summary);
        progress["status"] = "COMPLETE_DIAGNOSTIC"; progress["batch_elapsed_seconds"] = elapsed(began);
        atomic_json(output / "progress.json", progress, false); std::cout << summary.dump() << '\n'; return 0;
    } catch (const std::exception& error) {
        progress["status"] = "FAILED"; progress["error"] = error.what();
        try { atomic_json(output / "progress.json", progress, false); } catch (...) {}
        throw;
    }
}
} // namespace grid::sweep
