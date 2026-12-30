#pragma once
#include <string>
#include <string_view>

namespace grid {
// Empty means the product passed this check. Spot and order rules are still required.
std::string instrument_exclusion(std::string_view venue, std::string_view base,
                                 bool leveraged = false);
std::string_view instrument_policy_sha256();
}
