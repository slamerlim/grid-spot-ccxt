#include "instrument_policy.hpp"
#include "instrument_policy_data.hpp"
#include <json.hpp>
#include <algorithm>
#include <stdexcept>

namespace grid {
std::string_view instrument_policy_sha256() { return instrument_digest; }

std::string instrument_exclusion(std::string_view venue, std::string_view base, bool leveraged) {
    if (leveraged) return "embedded_leverage";
    static const auto policy = [] {
        auto data = nlohmann::json::parse(instrument_policy_json);
        if (data.at("schema") != "grid-instrument-policy-v1")
            throw std::runtime_error("unsupported instrument policy");
        return data;
    }();
    std::string exchange(venue), asset(base);
    for (char& c : exchange)
        if ('A' <= c && c <= 'Z') c = static_cast<char>(c + ('a' - 'A'));
    for (char& c : asset)
        if ('a' <= c && c <= 'z') c = static_cast<char>(c - ('a' - 'A'));
    exchange = policy.at("venue_aliases").value(exchange, exchange);
    const auto listed = [&](const char* key) {
        const auto& table = policy.at(key);
        const auto it = table.find(exchange);
        return it != table.end() && std::find(it->begin(), it->end(), asset) != it->end();
    };
    if (listed("leveraged_funds")) return "leveraged_fund";
    for (const auto& value : policy.at("multiplier_endings")) {
        const auto& suffix = value.get_ref<const std::string&>();
        if (asset.size() > suffix.size() && asset.ends_with(suffix)) {
            const char digit = asset[asset.size() - suffix.size() - 1];
            if (digit >= '0' && digit <= '9') return "embedded_leverage";
        }
    }
    for (const auto& value : policy.at("direction_suffixes"))
        if (asset.ends_with(value.get_ref<const std::string&>()) && !listed("reviewed_plain"))
            return "suspect_leveraged_name";
    return {};
}
}
