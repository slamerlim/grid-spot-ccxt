#pragma once

#include "numeric.hpp"
#include "vendor/json.hpp"
#include <array>
#include <filesystem>
#include <functional>
#include <optional>
#include <span>
#include <vector>

namespace grid::runtime {
using Json = nlohmann::json;
using Bytes = std::vector<unsigned char>;
using Digest = std::array<unsigned char, 32>;
inline constexpr std::size_t record_limit = 16 * 1024 * 1024;
// Explicit little-endian tagged values. Decimal strings have a binary signed
// coefficient/scale representation; strings remain strings on decoding.
[[nodiscard]] Bytes encode(const Json&);
[[nodiscard]] Json decode(std::span<const unsigned char>);
[[nodiscard]] Digest digest(std::span<const unsigned char>);
[[nodiscard]] std::string hex(const Digest&);
[[nodiscard]] std::string identity(const Json&);

class Store {
public:
    explicit Store(const std::filesystem::path& directory);
    ~Store();
    Store(const Store&) = delete;
    Store& operator=(const Store&) = delete;
    void replay(const std::function<void(const Json&)>&);
    void append(const Json&);
    [[nodiscard]] std::optional<Json> lookup(const std::string& key) const;
    void checkpoint(const Json&);
    void backup(const std::filesystem::path& destination);
    // Ordinary journal verification reports backup_verified=false. Explicit
    // backup verification requires a receipt and syncs its durable publication.
    [[nodiscard]] static Json verify(const std::filesystem::path& directory,
                                     bool require_backup_receipt = false);
    [[nodiscard]] std::uint64_t sequence() const { return sequence_; }
    [[nodiscard]] const std::filesystem::path& directory() const { return directory_; }
    [[nodiscard]] bool healthy() const { return healthy_; }
    // Injected only by native fault tests, never configuration or environment.
    void fault_after_bytes_for_test(std::size_t bytes) { fault_after_ = bytes; }
private:
    std::filesystem::path directory_;
    int directory_fd_ = -1, lock_ = -1, journal_ = -1, index_ = -1, heads_ = -1;
    std::uint64_t sequence_ = 0, end_ = 0;
    Digest previous_{};
    bool healthy_ = true, replayed_ = false;
    std::optional<std::size_t> fault_after_;
    void index(const Json&, std::uint64_t offset, std::uint64_t sequence);
};
} // namespace grid::runtime
