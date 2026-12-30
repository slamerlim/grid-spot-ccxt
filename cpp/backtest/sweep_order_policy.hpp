#pragma once

#include "numeric.hpp"
#include "sweep_units.hpp"
#include "vendor/json.hpp"
#include <algorithm>
#include <vector>

// Shared order economics of the current LIMIT sweep. Exchange observations and
// simulated fills belong to their adapters, never to this policy.
namespace grid::sweep::orders {
using units::Integer;
using J = nlohmann::json;
inline void require(bool condition, const char* message) {
    if (!condition) throw Error(message);
}
inline Rational read_number(const J& value) {
    require(value.is_string(), "exact research values must be decimal strings");
    return Rational(value.get<std::string>());
}
inline constexpr unsigned max_grid_level = 184;
struct Rules {
    bool significant = false;
    unsigned digits = 0, max_decimals = 0;
    Rational price_tick, amount_tick, min_amount, min_cost, max_cost, max_amount;
    Integer stride{1};
    Rational significant_divisor{1};
    const std::vector<Rational>* decimal_powers = nullptr;
    Integer minimum_lots{1};
    explicit Rules(const J& j)
        : amount_tick(read_number(j.at("amount_tick"))), min_amount(read_number(j.at("min_amount"))),
          min_cost(read_number(j.at("min_cost"))) {
        if (j.contains("max_amount")) {
            max_amount = read_number(j.at("max_amount"));
            require(max_amount.sign() > 0 && max_amount >= min_amount, "invalid max_amount");
            (void)max_amount.ratio();
        }
        if (j.contains("max_cost")) {
            max_cost = read_number(j.at("max_cost"));
            require(max_cost.sign() > 0 && max_cost >= min_cost, "invalid max_cost");
            (void)max_cost.ratio();
        }
        const auto mode = j.at("price_mode").get<std::string>();
        require(mode == "tick" || mode == "significant", "unsupported price precision mode");
        significant = mode == "significant";
        if (significant) {
            digits = j.at("price_digits").get<unsigned>();
            max_decimals = j.at("max_price_decimals").get<unsigned>();
            require(digits > 0 && digits <= 18 && max_decimals <= 18, "invalid significant precision");
            price_tick = Rational("1e-" + std::to_string(max_decimals));
            static const auto powers = [] {
                std::vector<Rational> result; result.reserve(1026);
                auto value = Rational(1) / Rational(10).power(512);
                for (unsigned exponent = 0; exponent < 1026; ++exponent) {
                    result.push_back(value); (void)result.back().ratio(); value = value * Rational(10);
                }
                return result;
            }();
            decimal_powers = &powers;
            significant_divisor = Rational(10).power(digits - 1); (void)significant_divisor.ratio();
        } else price_tick = read_number(j.at("price_tick"));
        require(price_tick.sign() > 0 && amount_tick.sign() > 0 &&
                min_amount.sign() >= 0 && min_cost.sign() >= 0, "invalid market minima or increments");
        prepare_shared();
        minimum_lots = Integer::from_rational_integer(max(amount_tick, min_amount).rounded(amount_tick, true) / amount_tick);
    }
    // Copying a small Rational drops its lazy big-number representation.
    // Materialize on the final shared object, before any worker reads it.
    void prepare_shared() const {
        (void)price_tick.ratio(); (void)amount_tick.ratio();
        (void)min_amount.ratio(); (void)min_cost.ratio();
        (void)max_amount.ratio(); (void)max_cost.ratio();
        (void)significant_divisor.ratio();
    }
    Rational round(const Rational& value, bool up = false) const {
        require(value.sign() > 0, "positive price required");
        if (!significant) return value.rounded(price_tick, up);
        const auto upper = std::upper_bound(decimal_powers->begin(), decimal_powers->end(), value);
        require(upper != decimal_powers->begin() && upper != decimal_powers->end(), "price exponent outside research bound");
        const Rational quantum = max(price_tick, *std::prev(upper) / significant_divisor);
        return value.rounded(quantum, up);
    }
    Integer minimum(const Integer& cost_per_lot, const Integer& minimum_cost_units) const {
        require(cost_per_lot.sign() > 0, "positive minimum lot cost required");
        auto lots = minimum_lots;
        if (minimum_cost_units.sign() > 0) {
            const auto cost_lots = Integer::ceil_div_positive(minimum_cost_units, cost_per_lot);
            if (cost_lots > lots) lots = cost_lots;
        }
        if (stride != Integer(1)) lots = Integer::ceil_div_positive(lots, stride) * stride;
        require(lots * cost_per_lot >= minimum_cost_units && lots >= minimum_lots && lots.sign() > 0,
                "minimum lot calculation failed");
        const auto previous = lots - stride;
        require(previous.sign() <= 0 || previous < minimum_lots || previous * cost_per_lot < minimum_cost_units,
                "minimum lot is not minimal");
        return lots;
    }
};

struct PairPolicy {
    Rational step, tp, ratio, tp_factor, floor_factor;
    unsigned depth = 60;
    explicit PairPolicy(const J& row)
        : step(read_number(row.at("step_pct")) / Rational(100)),
          tp(read_number(row.at("tp_pct")) / Rational(100)),
          ratio(Rational(1) - step), tp_factor(Rational(1) + tp) {
        require(step >= Rational(".005") && step <= Rational(".10") &&
                tp >= Rational(".02") && tp <= Rational(".15"),
                "configuration outside approved parameter range");
        if (row.contains("grid_depth_pct")) {
            const auto requested = read_number(row.at("grid_depth_pct"));
            bool found = false;
            for (unsigned n = 30; n <= 60; n += 5) if (requested == Rational(n)) {
                depth = n; found = true; break;
            }
            require(found, "grid depth outside approved 30..60 percent five-point matrix");
        }
        floor_factor = Rational(100 - static_cast<std::int64_t>(depth)) / Rational(100);
    }
};

inline void validate_aggregate_pair(const PairPolicy& policy) {
    const auto step = policy.step * Rational(200), tp = policy.tp * Rational(200);
    require(step == step.rounded(Rational(1), false) && tp == tp.rounded(Rational(1), false),
            "configuration outside approved half-point matrix");
}
inline unsigned aggregate_tp_half_percent(const J& row, const char* field,
                                           bool aggregate_matrix, bool buy_age_study = false) {
    if (!row.contains(field) || row.at(field).is_null()) return 0;
    require(aggregate_matrix, "aggregate TP requires aggregate_tp_v1 matrix");
    const auto value = read_number(row.at(field)) * Rational(2);
    if (buy_age_study && std::string_view(field) == "global_tp_pct" && value == Rational(2)) return 2;
    for (unsigned half_percent = 4; half_percent <= 30; ++half_percent)
        if (value == Rational(static_cast<std::int64_t>(half_percent))) return half_percent;
    throw Error("aggregate TP outside approved 2..15 percent half-point matrix");
}

inline std::vector<Rational> factors(const Rational& ratio) {
    require(ratio >= Rational(".90") && ratio <= Rational(".995"), "invalid grid ratio");
    std::vector<Rational> result;
    result.reserve(max_grid_level + 1); result.emplace_back(1);
    for (unsigned n = 1; n <= max_grid_level; ++n) result.push_back(result.back() * ratio);
    for (const auto& factor : result) (void)factor.ratio();
    return result;
}

// Gross principal per net owned unit: the selected sweep's pair TP is a gross
// percentage, not the older funded engine's absolute net-profit target.
inline Rational take_profit(const Rules& rules, const Rational& unit_principal,
                            const Rational& factor) {
    require(unit_principal.sign() > 0 && factor > Rational(1), "invalid basket TP basis");
    return rules.round(unit_principal * factor, true);
}

struct BuyLevel {
    unsigned level;
    Rational price, amount;
};
inline Rational minimum_amount(const Rules& rules, const Rational& price) {
    const auto scale = units::common_scale(units::Scale::for_value(price * rules.amount_tick),
                                          units::Scale::for_value(rules.min_cost));
    const auto lots = rules.minimum(scale.encode(price * rules.amount_tick), scale.encode(rules.min_cost));
    return units::Scale().decode(lots) * rules.amount_tick;
}
inline bool fits(const Rules& rules, const Rational& price, const Rational& amount) {
    const auto tick = units::Scale().decode(rules.stride) * rules.amount_tick;
    return price.sign() > 0 && amount.sign() > 0 && rules.round(price) == price &&
        amount.rounded(tick, false) == amount && amount >= rules.min_amount &&
        price * amount >= rules.min_cost &&
        (!rules.max_amount.sign() || amount <= rules.max_amount) &&
        (!rules.max_cost.sign() || price * amount <= rules.max_cost);
}
// Fixed-weight ranking budgets all geometric minimum lots at the observed
// anchor. Exchange maxima are checked later for actual executable orders.
// The research fee convention is 0.2%; account execution fees are separate.
template<class Principal, class Price>
inline auto ranking_principal(const PairPolicy& policy, const Rational& anchor, std::size_t size,
                              Principal principal, Price price_at) {
    const auto floor = anchor * policy.floor_factor;
    auto cost = principal(anchor);
    auto preceding = anchor;
    for (std::size_t n = 1; n < size; ++n) {
        auto price = price_at(n);
        if (price.sign() <= 0 || price < floor) break;
        if (price >= preceding) continue;
        cost = cost + principal(price);
        preceding = std::move(price);
    }
    return cost;
}
inline Rational ranking_cost(const PairPolicy& policy, const Rules& rules, const Rational& anchor,
                             const std::vector<Rational>* prepared = nullptr) {
    const auto computed = prepared ? std::vector<Rational>{} : factors(policy.ratio);
    const auto& levels = prepared ? *prepared : computed;
    return ranking_principal(policy, anchor, levels.size(),
        [&](const Rational& p) { return p * minimum_amount(rules, p); },
        [&](std::size_t n) { return rules.round(anchor * levels[n]); }) * Rational("1.002");
}
inline std::vector<BuyLevel> full_grid(const PairPolicy& policy, const Rules& rules,
                                     const Rational& anchor, bool seed,
                                     const Rational& fresh_quote) {
    require(anchor.sign() > 0 && fresh_quote.sign() > 0, "positive grid anchor and quote required");
    const auto levels = factors(policy.ratio);
    const auto floor = anchor * policy.floor_factor;
    std::vector<BuyLevel> result;
    if (seed) {
        const auto amount = minimum_amount(rules, anchor);
        require(fits(rules, anchor, amount), "seed violates current market rules");
        result.push_back({0, anchor, amount});
    }
    auto preceding = anchor;
    for (unsigned level = 1; level <= max_grid_level; ++level) {
        const auto price = rules.round(anchor * levels[level]);
        if (price.sign() <= 0 || price < floor) break;
        if (price >= preceding) continue;
        const auto amount = minimum_amount(rules, price);
        if (!fits(rules, price, amount)) continue;
        // The selected strict-grid skip policy can omit already crossed levels.
        // It never truncates a valid grid because of insufficient funds.
        if (price >= fresh_quote) continue;
        result.push_back({level, price, amount});
        preceding = price;
    }
    require(!result.empty(), "no eligible BUY levels");
    return result;
}
} // namespace grid::sweep::orders
