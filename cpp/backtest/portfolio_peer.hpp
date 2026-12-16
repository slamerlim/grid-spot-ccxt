// Offline observations from the independently verified primary book.
#pragma once
#include <algorithm>
#include <cstdint>
#include <iterator>
#include <utility>
#include <vector>

namespace grid::sweep::peer {
using Interval = std::pair<std::int64_t, std::int64_t>;
using Intervals = std::vector<Interval>;

// At a decision only fills strictly earlier than that observation are visible.
// At the exact close timestamp the previous open position is still visible.
inline bool held(const Intervals& intervals, std::int64_t at) {
    auto it = std::lower_bound(intervals.begin(), intervals.end(), at,
        [](const Interval& interval, std::int64_t time) { return interval.first < time; });
    return it != intervals.begin() && std::prev(it)->second >= at;
}

struct Book {
    std::vector<Intervals> markets, assets;
    void merge_assets() {
        for (auto& rows : assets) {
            std::sort(rows.begin(), rows.end());
            std::size_t used = 0;
            for (const auto& p : rows) {
                if (used && p.first <= rows[used-1].second)
                    rows[used-1].second = std::max(rows[used-1].second, p.second);
                else rows[used++] = p;
            }
            rows.resize(used);
        }
    }
};

inline std::int64_t epoch(std::int64_t at, std::int64_t interval, std::int64_t offset) {
    auto remainder = (at - offset) % interval;
    if (remainder < 0) remainder += interval;
    return at - remainder;
}
}  // namespace grid::sweep::peer
