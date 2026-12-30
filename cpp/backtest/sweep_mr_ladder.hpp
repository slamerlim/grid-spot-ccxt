#pragma once

#include "numeric.hpp"
#include <array>
#include <string_view>
#include <vector>

// Offline sweep only. The fixed-step policy used by native execution retains
// its original admission range.
namespace grid::sweep {
inline unsigned listing_step_pct(unsigned listings) {
    if (!listings) throw Error("listing-based step requires a positive observed count");
    return listings >= 9 ? 10U : 55U - 5U * listings;
}

// The first 20 product slots are the existing half-percent grid steps.
// The next 40 slots are the integer steps 11..50, within a 6-bit field.
inline constexpr unsigned grid_product_count = 60;
using SelectionFactors = std::array<std::vector<Rational>, 50>;
inline unsigned grid_product_index(unsigned selected_step, unsigned fixed_index) {
    if (!selected_step) return fixed_index;
    if (selected_step <= 10) return selected_step * 2 - 1;
    if (selected_step > 50) throw Error("invalid listing-based step");
    return selected_step + 9;
}

inline std::vector<Rational> wide_grid_factors(unsigned step_pct) {
    if (step_pct < 11 || step_pct > 50) throw Error("invalid wide grid step");
    const auto ratio = Rational(100 - step_pct) / Rational(100);
    std::vector<Rational> levels{Rational(1)};
    // Include the first observation below the deepest admitted floor as the
    // usual stopping sentinel. Materialize exact factors before sharing.
    while (levels.back() >= Rational(".4")) levels.push_back(levels.back() * ratio);
    for (const auto& level : levels) (void)level.ratio();
    return levels;
}

inline Rational step_tp_factor(std::string_view formula, const Rational& step_pct) {
    if (formula == "half") return Rational(1) + step_pct / Rational(200);
    if (formula == "step") return Rational(1) + step_pct / Rational(100);
    if (formula == "double") return Rational(1) + step_pct / Rational(50);
    if (formula == "recover") return Rational(100) / (Rational(100) - step_pct);
    throw Error("unsupported step-based TP formula");
}
} // namespace grid::sweep
