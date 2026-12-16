#pragma once

#include "history.hpp"
#include "vendor/json.hpp"

#include <string>
#include <vector>

namespace grid::futures {
struct FundingEvent {
    std::int64_t time_ms;
    Rational rate;
};

struct PriceTape {
    std::string path;
    std::string sha256;
};

struct Dataset {
    nlohmann::json manifest;
    std::string manifest_sha256;
    std::int64_t start_ms, end_ms, instrument_from_ms;
    PriceTape trades, marks;
    std::vector<FundingEvent> funding;
};

[[nodiscard]] Dataset read_dataset(const std::string& manifest_path);
}
