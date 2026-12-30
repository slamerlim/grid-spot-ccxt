#pragma once

namespace grid::funding {
// Both replay and the runtime account in the venue's own currency scale.
// Required includes the whole grid and its fee reserve. Other commitments
// remain unavailable even when their submission outcome is unknown.
template<class Number>
bool admits(const Number& cash, const Number& other, const Number& required) {
    return other + required <= cash;
}
template<class Number>
Number free_cash(const Number& cash, const Number& committed) {
    return cash - committed;
}
} // namespace grid::funding
