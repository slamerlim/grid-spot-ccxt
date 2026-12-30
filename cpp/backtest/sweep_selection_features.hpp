#pragma once

#include "vendor/json.hpp"

#include <array>
#include <cstddef>
#include <cstdint>
#include <memory>
#include <string>
#include <vector>

namespace grid::sweep::selection {
inline constexpr std::int64_t feature_hour_ms = 3'600'000;
inline constexpr std::uint32_t anchor_valid = 1;
inline constexpr std::uint32_t sigma_valid = 2;
inline constexpr std::uint32_t trend_valid = 4;
inline constexpr std::uint32_t drawdown_valid = 8;

// These floating values are dimensionless statistical observations, never money.
struct Feature {
    std::int64_t available_ms = 0;
    std::uint32_t E = 0, P = 0, anchor_bits = 0, flags = 0;
    double sigma7 = 0, T7 = 0, DD30 = 0;
    // A zero ABN score is a valid observation. A negative value is unavailable.
    double abn10 = -1, abn_eqb = -1;
    unsigned wick_windows = 0; // either direction for 7, 14, 30, 60, 90, 180 days
    double sigma30 = 0, sigma90 = 0;
    unsigned shadow_flags = 0; // five upper, five lower, falling seven-day closes
    bool dense_wicks = false; // 30 or more long-wick minutes in the previous 24 hours
    unsigned usdt_paths = 0; // optional hourly listing study, outside legacy wire format
    unsigned wick_flags = 0; // hourly, previous 30 days: bit 0 down, bit 1 up
};

// Streaming facade over exactly the same observed-bar accumulator as the
// research feature producer. Replay closed observations to rebuild its cache.
class ObservedStream {
public:
    explicit ObservedStream(std::int64_t width = feature_hour_ms);
    ~ObservedStream();
    void close(std::int64_t end_ms, std::uint32_t close_bits, long double scale = 1);
    [[nodiscard]] Feature at(std::int64_t decision_ms);
private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

// Publishes one exclusive immutable binary file; failed .partial files survive.
// The command prints its compact receipt to stdout. It makes no exchange calls.
int prepare_features(const std::string& plan_path);
nlohmann::json prepare_abn(const nlohmann::json& plan, const std::string& output, unsigned workers, bool wicks = false, bool windows = false);

// One read-only, content-verified mapping may be shared by calculation threads.
// Bind each source once, then use integer indexes without maps in the hot path.
class FeatureReader {
public:
    explicit FeatureReader(const nlohmann::json& descriptor, unsigned audit_threads = 1);
    FeatureReader(const std::string& path, const std::string& expected_sha256,
                  const std::string& expected_plan_sha256);
    ~FeatureReader();
    FeatureReader(const FeatureReader&) = delete;
    FeatureReader& operator=(const FeatureReader&) = delete;
    [[nodiscard]] std::size_t source_index(const std::string& id,
                                         const std::string& expected_source_sha256,
                                         const nlohmann::json& expected_tail = nullptr) const;
    [[nodiscard]] const std::string& asset_id(std::size_t source_index) const;
    [[nodiscard]] const std::string& asset_id(std::size_t source_index, std::int64_t decision_ms) const;
    [[nodiscard]] Feature lookup(std::size_t source_index, std::int64_t decision_ms) const;
    void attach_usdt_counts(const nlohmann::json& plan, std::int64_t start, std::int64_t end);
    void attach_windows(const nlohmann::json& plan);
    void attach_wicks(const nlohmann::json& plan);
    void attach_abn(const nlohmann::json& plan);
    [[nodiscard]] const nlohmann::json& metadata() const;
    void verify_unchanged() const;

private:
    struct Impl;
    [[nodiscard]] Feature basic_lookup(std::size_t index, std::int64_t decision_ms) const;
    std::unique_ptr<Impl> impl_;
    std::vector<std::unique_ptr<FeatureReader>> parts_;
    std::vector<std::int64_t> starts_;
    nlohmann::json coverage_;
    std::int64_t first_day_ = 0;
    std::size_t day_count_ = 0;
    std::vector<std::array<double, 2>> daily_;
    std::vector<std::byte> usdt_counts_;
    std::int64_t usdt_start_ = 0;
    std::size_t usdt_markets_ = 0;
    bool shadow_table_ = false;
    std::vector<std::byte> wicks_, density_;
    std::int64_t density_first_ms_ = 0;
    std::size_t density_hours_ = 0;
    struct WindowCache;
    std::shared_ptr<WindowCache> windows_;
    std::int64_t wick_first_ms_ = 0;
    std::size_t wick_hours_ = 0;
    std::vector<std::vector<std::int64_t>> boundaries_;
};
} // namespace grid::sweep::selection
