#pragma once

#include "sweep_order_policy.hpp"

// Research profile 9A. A sale always fills one complete LIMIT. The next
// LIMIT remains at its original price until an addition or a grid lift.
namespace grid::sweep::split {
using units::Integer;
struct Offer {
    Rational price;
    Integer lots;
};
using Book = std::vector<Offer>;

inline Rational factor(unsigned pct) {
    if (pct < 3 || pct > 9) throw Error("missing frozen SELL spacing");
    return Rational(100 + pct) / Rational(100);
}

// Keep one allocation per remaining entry where venue minima permit.
// The new allocation is nearest. Satisfy minima by moving whole lots from
// the nearest orders first, then merge the last two if the total is too small.
template<class Market>
Book rebuild(const Market& s, const Book& old, const Integer& available,
             const Rational& first, unsigned pct) {
    if (!available.sign()) return {};
    const auto ratio = factor(pct);
    Book next;
    next.reserve(old.size() + 1);
    Integer prior;
    for (const auto& o : old) prior += o.lots;
    if (available > prior) next.push_back({first, available - prior});
    auto left = available > prior ? prior : available;
    for (const auto& o : old) {
        const auto lots = s.sell_lots(std::min(left, o.lots));
        if (lots.sign()) next.push_back({first, lots});
        left -= lots;
    }
    if (left.sign()) {
        if (next.empty()) next.push_back({first, left});
        else next.back().lots += left;
    }
    Integer need;
    std::vector<Integer> minima;
    for (std::size_t i = 0; i < next.size(); ++i) {
        if (i) next[i].price = s.rules.round(next[i-1].price * ratio, true);
        minima.push_back(s.rules.minimum(s.lot_cost(next[i].price), s.minimum_cost_units));
        need += minima.back();
    }
    while (need > available && next.size() > 1) {
        need -= minima.back(); minima.pop_back();
        next[next.size()-2].lots += next.back().lots;
        next.pop_back();
    }
    if (need > available) return {};
    Integer shortage;
    for (std::size_t i = 0; i < next.size(); ++i) {
        if (next[i].lots < minima[i]) {
            shortage += minima[i] - next[i].lots;
            next[i].lots = minima[i];
        }
    }
    Integer sum;
    for (std::size_t i = 0; i < next.size(); ++i) {
        const auto transfer = std::min(shortage, next[i].lots - minima[i]);
        next[i].lots -= transfer;
        shortage -= transfer;
        if (!s.sell_fits(next[i].price, next[i].lots)) return {};
        sum += next[i].lots;
    }
    if (shortage.sign() || sum != available) throw Error("inconsistent split SELL reservation");
    return next;
}
} // namespace grid::sweep::split
