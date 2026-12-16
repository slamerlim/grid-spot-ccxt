#pragma once

#include "numeric.hpp"

#include <cstdint>
#include <optional>
#include <string>
#include <vector>

namespace grid::futures {

enum class Side { Long, Short };
enum class TierBasis { Quote, Contracts };
enum class OrderKind { Entry, TakeProfit };

struct MarginTier {
    Rational cap;
    Rational initial_rate, maintenance_rate;
    Rational initial_deduction, maintenance_deduction;
    unsigned max_leverage = 1;
};

struct Rules {
    Rational contract_size{1}; // Base units per contract.
    Rational quantity_step{1}; // Contracts per indivisible lot.
    Rational price_tick{"0.01"};
    Rational min_quantity{1}, min_notional;
    Rational entry_fee_rate, exit_fee_rate, liquidation_fee_rate;
    // Zero means the declared research assumption of exact unrounded fees.
    Rational fee_quantum;
    TierBasis tier_basis = TierBasis::Quote;
    std::vector<MarginTier> tiers;
    void validate() const;
};

struct Settings {
    Rational initial_collateral{100};
    unsigned leverage = 1;
    Side side = Side::Long;
    // Entry-cost notional plus resting entry requests, never mark notional.
    std::optional<Rational> max_entry_notional;
};

struct Order {
    std::uint64_t id = 0;
    OrderKind kind = OrderKind::Entry;
    Rational price;
    std::int64_t lots = 0, filled_lots = 0;
    [[nodiscard]] std::int64_t remaining() const;
};

// Exact checkpoint payload. The outer replay owns version/hash/source bindings.
// Each sequence is monotone, so duplicate events need no unbounded ID cache.
struct State {
    Rational wallet, entry_notional, realized_pnl, fees, liquidation_fees, funding_cashflow;
    Rational entry_reserve;
    std::int64_t lots = 0;
    std::optional<Rational> last_mark;
    std::optional<Order> entry_order, take_profit_order;
    std::uint64_t last_order_id = 0, last_execution_id = 0, last_funding_id = 0;
    std::uint64_t completed_cycles = 0, liquidations = 0;
    bool liquidated = false;
};

struct Decision {
    bool accepted = false;
    std::string reason;
};

struct Settlement {
    Decision decision;
    Rational notional, realized_pnl, fee, liquidation_fee;
    std::int64_t lots = 0;
    bool closed = false;
};

class Engine {
public:
    Engine(Rules rules, Settings settings);
    Engine(Rules rules, Settings settings, State restored);
    [[nodiscard]] const State& state() const { return state_; }
    [[nodiscard]] const Rules& rules() const { return rules_; }
    [[nodiscard]] const Settings& settings() const { return settings_; }
    [[nodiscard]] Rational contracts() const;
    [[nodiscard]] Rational signed_quantity() const; // Base quantity.
    [[nodiscard]] Rational average_entry() const;
    [[nodiscard]] Rational notional(const Rational& price) const;
    [[nodiscard]] Rational unrealized_pnl() const;
    [[nodiscard]] Rational equity() const;
    [[nodiscard]] Rational initial_margin() const;
    [[nodiscard]] Rational maintenance_margin() const;
    [[nodiscard]] Rational liquidation_fee_buffer() const;
    [[nodiscard]] Rational available_collateral() const;
    [[nodiscard]] Rational bankruptcy_deficit() const;
    [[nodiscard]] bool maintenance_breached() const;
    [[nodiscard]] std::int64_t minimum_lots(const Rational& price) const;

    // Mark prices need not align to the execution tick. No implicit liquidation.
    // Unsupported tiers reject before changing the mark.
    bool mark(const Rational& price);
    [[nodiscard]] Decision place_entry(std::uint64_t id, const Rational& price,
                                       std::int64_t lots);
    [[nodiscard]] Decision place_take_profit(std::uint64_t id, const Rational& price,
                                            std::int64_t lots);
    void cancel(std::uint64_t order_id);
    [[nodiscard]] Settlement fill(std::uint64_t order_id, const Rational& price,
                                 std::int64_t lots, std::uint64_t execution_id);
    // Positive rate: long pays, short receives. The explicit mark belongs to
    // this settlement; no time is inferred or fetched by the pure ledger.
    [[nodiscard]] Rational funding(std::uint64_t id, const Rational& rate,
                                   const Rational& settlement_mark);
    [[nodiscard]] Settlement liquidate(std::uint64_t execution_id,
                                      const Rational& execution_price);
    void validate_state() const;

private:
    Rules rules_;
    Settings settings_;
    State state_;
    [[nodiscard]] Rational quantity(std::int64_t lots) const;
    [[nodiscard]] Rational amount(std::int64_t lots, const Rational& price) const;
    [[nodiscard]] Rational fee(const Rational& notional, const Rational& rate) const;
    [[nodiscard]] const MarginTier& tier(const Rational& quote_notional,
                                         std::int64_t lots) const;
    [[nodiscard]] Rational margin(const Rational& quote_notional,
                                   std::int64_t lots, bool maintenance) const;
    [[nodiscard]] Rational reserve(const State& state) const;
    [[nodiscard]] Rational unrealized(const State& state) const;
    void validate_order(const Order& order) const;
    void validate_settings() const;
};

} // namespace grid::futures
