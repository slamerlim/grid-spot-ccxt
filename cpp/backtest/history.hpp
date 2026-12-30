#pragma once

#include "numeric.hpp"

#include <array>
#include <bit>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <functional>
#include <map>
#include <memory>
#include <openssl/evp.h>
#include <optional>
#include <span>
#include <string>
#include <sys/stat.h>
#include <type_traits>
#include <vector>

namespace grid {
constexpr std::int64_t minute_ms = 60000;
constexpr std::int64_t max_timestamp_ms = 253402300740000;
constexpr std::size_t record_bytes = 24;

struct Float32Price {
    std::uint32_t bits;
    [[nodiscard]] Rational exact() const;
    [[nodiscard]] Rational rounding_radius() const;
    [[nodiscard]] bool tick_compatible(const Rational& tick) const;
    [[nodiscard]] bool buy_crossed(const Rational& limit, bool strict) const;
    [[nodiscard]] bool sell_crossed(const Rational& limit, bool strict) const;
};
struct Bar {
    std::int64_t timestamp;
    std::array<Float32Price, 4> prices; // open, high, low, close
    std::array<std::byte, record_bytes> raw;
};
// Sweep readers already own the original bytes in a block buffer.
struct CandleValues {
    std::int64_t timestamp;
    std::array<Float32Price, 4> prices;
};
namespace detail {
[[nodiscard]] CandleValues decode_checked(std::span<const std::byte> raw);
}
[[nodiscard]] inline CandleValues decode_values(std::span<const std::byte> raw) {
    if constexpr (std::endian::native == std::endian::little) {
        static_assert(std::is_trivially_copyable_v<CandleValues> && sizeof(CandleValues) == record_bytes &&
                      offsetof(CandleValues, timestamp) == 0 && offsetof(CandleValues, prices) == 8 &&
                      sizeof(Float32Price) == 4);
        if (raw.size() == record_bytes) {
            CandleValues bar;
            std::memcpy(&bar, raw.data(), sizeof(bar)); // unaligned archive buffers
            const auto& [open, high, low, close] = bar.prices;
            // Within the positive finite IEEE-754 range, unsigned bit order is
            // price order. Bounding both endpoints also validates open and close.
            if (bar.timestamp > 0 && bar.timestamp <= max_timestamp_ms && bar.timestamp % minute_ms == 0 &&
                low.bits > 0 && high.bits < 0x7f800000U &&
                low.bits <= open.bits && open.bits <= high.bits &&
                low.bits <= close.bits && close.bits <= high.bits)
                return bar;
        }
    }
    // Keep portable decoding and the original precedence of error reasons.
    return detail::decode_checked(raw);
}
[[nodiscard]] Bar decode(std::span<const std::byte> raw);

struct Gap {
    std::int64_t previous_ms;
    std::int64_t next_ms;
    std::uint64_t missing_minutes;
};
struct Rejection {
    std::uint64_t record;
    std::string reason;
    std::string raw_hex;
};
struct ScanStats {
    std::uint64_t bytes = 0;
    std::uint64_t records = 0;
    std::uint64_t accepted = 0;
    std::uint64_t rejected = 0;
    std::uint64_t missing_minutes = 0;
    std::uint64_t gap_count = 0;
    std::optional<std::int64_t> first_ms;
    std::optional<std::int64_t> last_ms;
    std::map<std::string, std::uint64_t> reasons;
    std::vector<Rejection> examples; // at most 16; full gaps may stream to caller
    std::string sha256;
    bool complete = false;
};

// At most 98,304 source bytes buffered; no writable source descriptor/mapping.
// The immutable identity is checked on both the open fd and its original path.
class RawReader {
public:
    explicit RawReader(std::string path, std::string expected_sha256 = {},
                       std::function<void(const Gap&)> gap_sink = {});
    ~RawReader();
    RawReader(const RawReader&) = delete;
    RawReader& operator=(const RawReader&) = delete;
    [[nodiscard]] bool next(Bar& result);
    [[nodiscard]] const ScanStats& stats() const { return stats_; }
    [[nodiscard]] const std::string& path() const { return path_; }
    [[nodiscard]] std::uint64_t total_records() const {
        return static_cast<std::uint64_t>(initial_.st_size) / record_bytes;
    }

private:
    std::string path_;
    std::string expected_sha256_;
    int fd_ = -1;
    struct stat initial_ {};
    std::unique_ptr<EVP_MD_CTX, decltype(&EVP_MD_CTX_free)> hash_;
    std::array<std::byte, record_bytes * 4096> buffer_ {};
    std::size_t cursor_ = 0;
    std::size_t available_ = 0;
    ScanStats stats_;
    std::function<void(const Gap&)> gap_sink_;
    [[nodiscard]] bool read_record(std::array<std::byte, record_bytes>& raw);
    void finish();
};

[[nodiscard]] std::string hex(std::span<const std::byte> raw);
[[nodiscard]] std::string json_quote(std::string_view value);
[[nodiscard]] std::string stats_json(const ScanStats& stats);

} // namespace grid
