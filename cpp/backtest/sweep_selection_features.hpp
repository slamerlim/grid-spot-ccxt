#pragma once

#include "vendor/json.hpp"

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
};

// Publishes one exclusive immutable binary file; failed .partial files survive.
// The command prints its compact receipt to stdout. It makes no exchange calls.
int prepare_features(const std::string& plan_path);

// One read-only, content-verified mapping may be shared by calculation threads.
// Bind each source once, then use integer indexes without maps in the hot path.
class FeatureReader {
public:
    explicit FeatureReader(const nlohmann::json& descriptor);
    FeatureReader(const std::string& path, const std::string& expected_sha256,
                  const std::string& expected_plan_sha256);
    ~FeatureReader();
    FeatureReader(const FeatureReader&) = delete;
    FeatureReader& operator=(const FeatureReader&) = delete;
    [[nodiscard]] std::size_t source_index(const std::string& id,
                                         const std::string& expected_source_sha256) const;
    [[nodiscard]] const std::string& asset_id(std::size_t source_index) const;
    [[nodiscard]] Feature lookup(std::size_t source_index, std::int64_t decision_ms) const;
    [[nodiscard]] const nlohmann::json& metadata() const;
    void verify_unchanged() const;

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
    std::vector<std::unique_ptr<FeatureReader>> parts_;
    std::vector<std::int64_t> starts_;
    nlohmann::json coverage_;
};
} // namespace grid::sweep::selection
