#include "futures_dataset.hpp"

#include <algorithm>
#include <array>
#include <bit>
#include <filesystem>
#include <fstream>
#include <openssl/sha.h>
#include <set>

namespace grid::futures {
namespace {
using Json = nlohmann::json;
namespace fs = std::filesystem;

void require(bool condition, const char* detail) {
    if (!condition) throw Error(detail);
}

std::string read_bounded(const fs::path& path, std::size_t max_bytes) {
    require(fs::is_regular_file(path) && !fs::is_symlink(path), "regular futures input required");
    const auto size = fs::file_size(path);
    require(size <= max_bytes, "futures input exceeded its size limit");
    std::ifstream in(path, std::ios::binary);
    require(bool(in), "cannot open futures input");
    std::string data(static_cast<std::size_t>(size), '\0');
    in.read(data.data(), static_cast<std::streamsize>(data.size()));
    require(bool(in) && in.peek() == std::char_traits<char>::eof(), "futures input size changed during read");
    return data;
}

std::string sha(const std::string& bytes) {
    std::array<std::byte, SHA256_DIGEST_LENGTH> digest {};
    SHA256(reinterpret_cast<const unsigned char*>(bytes.data()), bytes.size(),
           reinterpret_cast<unsigned char*>(digest.data()));
    return hex(digest);
}

PriceTape tape(const fs::path& directory, const Json& row) {
    const fs::path relative(row.at("path").get<std::string>());
    require(!relative.empty() && relative.is_relative() &&
        std::none_of(relative.begin(), relative.end(), [](const auto& item) { return item == ".."; }),
        "futures tape path must be relative to the manifest");
    const auto absolute = directory / relative;
    require(fs::is_regular_file(absolute) && !fs::is_symlink(absolute) &&
            fs::canonical(absolute) == absolute.lexically_normal(),
            "futures tape must be a regular file without symlink components");
    const auto digest = row.at("sha256").get<std::string>();
    require(digest.size() == 64 && digest.find_first_not_of("0123456789abcdef") == std::string::npos,
            "invalid futures tape SHA-256");
    return {absolute.string(), digest};
}

std::int64_t little_int64(const char* bytes) {
    std::uint64_t number = 0;
    for (unsigned i = 0; i < 8; ++i)
        number |= static_cast<std::uint64_t>(static_cast<unsigned char>(bytes[i])) << (8 * i);
    return std::bit_cast<std::int64_t>(number);
}
}

Dataset read_dataset(const std::string& manifest_path) {
    const auto path = fs::absolute(manifest_path).lexically_normal();
    const auto data = read_bounded(path, 1024 * 1024);
    auto manifest = Json::parse(data);
    require(manifest.at("schema") == "grid-futures-dataset-v1", "unsupported futures dataset");
    const auto venue = manifest.at("venue").get<std::string>();
    static const std::set<std::string> venues {"bingx", "bitfinex", "gate", "htx", "kucoin", "okx", "xt"};
    require(venues.contains(venue), "unsupported futures venue");
    for (const auto* key : {"symbol", "base"}) {
        const auto value = manifest.at(key).get<std::string>();
        require(!value.empty() && value.size() <= 128, "invalid futures instrument identity");
    }
    require(manifest.at("settlement") == (venue == "bitfinex" ? "USDt0" : "USDT"),
            "unsupported futures settlement currency");
    const auto basis = manifest.at("rule_basis").get<std::string>();
    require(basis == "historical" || basis == "snapshot" || basis == "synthetic",
            "invalid futures rules provenance");
    const std::int64_t start = manifest.at("start_ms"), end = manifest.at("end_ms");
    require(start >= 0 && start % minute_ms == 0 && end > start && end <= max_timestamp_ms &&
            end % minute_ms == 0 && (end - start) / minute_ms <= 6'000'000,
            "invalid futures replay window");
    const std::int64_t rules_from = manifest.at("rules_from_ms");
    require(rules_from >= 0 && rules_from <= max_timestamp_ms && (basis != "historical" || rules_from <= start),
            "invalid futures rules effective timestamp");
    const auto listed = manifest.value("instrument_from_ms", start);
    require(listed >= 0 && listed <= start, "futures replay starts before instrument listing");
    const auto parent = fs::canonical(path.parent_path());
    const auto trades = tape(parent, manifest.at("trade"));
    const auto marks = tape(parent, manifest.at("mark"));
    const auto& funding_spec = manifest.at("funding");
    const auto scale = funding_spec.value("rate_scale", std::int64_t{1'000'000'000'000LL});
    require(scale > 0 && scale <= 1'000'000'000'000'000'000LL, "invalid futures funding rate scale");
    auto scale_check = scale;
    while (scale_check % 10 == 0) scale_check /= 10;
    require(scale_check == 1, "futures funding rate scale must be a power of ten");
    const std::int64_t coverage_start = funding_spec.at("coverage_start_ms"), coverage_end = funding_spec.at("coverage_end_ms");
    require(coverage_start >= 0 && coverage_start <= start && coverage_end >= end && coverage_end <= max_timestamp_ms,
            "funding tape does not cover the replay window");
    const auto funding_path = tape(parent, funding_spec);
    require(trades.path != marks.path && trades.path != funding_path.path && marks.path != funding_path.path,
            "futures tapes require separate files");
    const auto events = read_bounded(funding_path.path, 16 * 1024 * 1024);
    require(events.size() % 16 == 0 && sha(events) == funding_path.sha256, "invalid futures funding tape or SHA-256");
    std::vector<FundingEvent> funding;
    std::int64_t previous = -1;
    for (std::size_t i = 0; i < events.size(); i += 16) {
        const auto time = little_int64(events.data() + i);
        const auto rate = little_int64(events.data() + i + 8);
        require(time > previous && time >= coverage_start && time < coverage_end,
                "duplicate or out-of-coverage futures funding event");
        require(rate >= -scale && rate <= scale, "invalid futures funding rate");
        previous = time;
        if (time >= start && time < end)
            funding.push_back({time, Rational(rate) / Rational(scale)});
    }
    return {std::move(manifest), sha(data), start, end, listed, trades, marks, std::move(funding)};
}
}
