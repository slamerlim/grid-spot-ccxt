#pragma once
#include "sweep_selection_features.hpp"
#include "numeric.hpp"
#include <algorithm>
#include <map>

namespace grid::sweep::selection {
inline bool valid_review_minutes(std::uint64_t minutes) {
    return minutes == 15 || minutes == 30 || minutes == 60 || minutes == 120 || minutes == 240;
}
inline bool valid_selection_count(std::uint64_t count, std::uint64_t maximum = 92) {
    return count > 0 && count <= maximum;
}
inline double protected_score(const Feature& f) {
    return f.sigma7 * (1 - f.T7) / (1 + f.DD30 / std::max(f.sigma7, 1e-8));
}
inline bool better(double a_score, const Rational& a_cost, const std::string& a_id,
                   double b_score, const Rational& b_cost, const std::string& b_id) {
    if (a_score != b_score) return a_score > b_score;
    if (a_cost != b_cost) return a_cost < b_cost;
    return a_id < b_id;
}
// Input contains the best eligible market for each asset. Shared by historical
// sweep and the fill-aware controller; venue seats never enlarge top-K.
template<class Less, class Venue>
void rank_and_limit(std::vector<std::size_t>& best, std::size_t count, bool venue_seats,
                    Less less, Venue venue, unsigned seats_per_venue = 1) {
    std::sort(best.begin(), best.end(), less);
    if (best.size() <= count) return;
    if (venue_seats) {
        std::vector<bool> reserved(best.size());
        std::map<std::size_t, unsigned> represented;
        std::size_t seats = 0;
        for (std::size_t n = 0; n < best.size() && seats < count; ++n)
            if (represented[venue(best[n])]++ < seats_per_venue) { reserved[n] = true; ++seats; }
        auto remaining = count-seats; std::size_t out = 0;
        for (std::size_t n = 0; n < best.size(); ++n) {
            if (!reserved[n]) { if (!remaining) continue; --remaining; }
            best[out++] = best[n];
        }
    }
    best.resize(count);
}
template<class Number>
bool net_target_reached(const Number& cash_basis, const Number& value,
                        const Number& exit_fees, const Number& threshold) {
    return cash_basis + value - exit_fees >= threshold;
}
} // namespace grid::sweep::selection
