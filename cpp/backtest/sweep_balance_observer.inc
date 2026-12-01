// Configuration-owned observer; no calculation below grants execution permission.
bool balance_enabled = false, balance_hourly = false;
std::vector<BalanceScope> balances;
std::vector<Integer> pair_reserves, pair_unreserved_base;
std::vector<Integer> venue_to_portfolio;
// During point() the pair's trades are posted before its delta is applied to
// venue/portfolio totals. Preserve that one pair's opening balances so order
// events can see the actual intermediate totals without posting trades twice.
const Pair* balance_point_pair = nullptr;
Integer balance_point_cash, balance_point_value, balance_point_rp;
std::vector<Integer> balance_pair_mark_changes, balance_remaining_mark_changes;

void bind_balances(const std::vector<Source>& sources) {
    if (!balance_enabled) return;
    balances.resize(venues.size() + 1);
    balances[0].start(chart_origin, performance_window_end);
    pair_reserves.resize(pairs.size()); pair_unreserved_base.resize(pairs.size());
    if (balance_hourly && limit_orders) {
        balance_pair_mark_changes.resize(pairs.size());
        balance_remaining_mark_changes.resize(balances.size());
    }
    venue_to_portfolio.resize(venues.size());
    for (std::size_t i = 0; i < venues.size(); ++i) {
        balances[i + 1].start(venue_performance_starts[i], venue_performance_ends[i]);
        venue_to_portfolio[i] = venues[i].scale->coefficient_to(*total.scale);
    }
    require(sources.size() == pairs.size(), "balance source roster mismatch");
}
void balance_set_quote(Pair& p, const Source& source, Integer cost) {
    const auto index = static_cast<std::size_t>(&p - pairs.data());
    auto& previous = pair_reserves[index];
    if (cost == previous) return;
    auto& venue = balances[source.venue_index + 1];
    auto& all = balances[0];
    const auto change = cost - previous;
    venue.quote_used += change * source.to_venue; all.quote_used += change * source.to_total;
    previous = std::move(cost); venue.dirty = all.dirty = true;
}
void balance_set_free(Pair& p, const Source& source, Integer free_value) {
    auto& previous = pair_unreserved_base[static_cast<std::size_t>(&p - pairs.data())];
    if (free_value == previous) return;
    const auto change = free_value - previous;
    auto& venue = balances[source.venue_index + 1];
    auto& all = balances[0];
    venue.base_free += change * source.to_venue; all.base_free += change * source.to_total;
    previous = std::move(free_value); venue.dirty = all.dirty = true;
}
void balance_sync_quote(Pair& p, const Source& source, bool permitted) {
    if (limit_orders && scope_is_exiting(source.venue_index)) permitted = false;
    if (p.balance_order_dirty || permitted != p.balance_buy_permitted) {
        Integer cost;
        if (permitted && p.buy.sign() > 0) {
            const auto unit_cost = source.money_scale.encode(p.buy * source.rules.amount_tick);
            cost = source.rules.minimum(unit_cost, source.minimum_cost_units) * unit_cost;
        }
        balance_set_quote(p, source, std::move(cost));
        p.balance_order_dirty = false; p.balance_buy_permitted = permitted;
    }
}
void balance_sync_order(Pair& p, const Source& source, bool permitted = true, bool sell_active = true) {
    balance_sync_quote(p, source, permitted);
    if (!limit_orders) {
        balance_set_free(p, source, sell_active ? Integer() : p.metrics.value);
    } else if (p.quantity == p.accepted_sell_lots) {
        balance_set_free(p, source, Integer());
    } else {
        require(p.last_bits && p.accepted_sell_lots < p.quantity, "invalid accepted SELL quantity or mark");
        balance_set_free(p, source, (p.quantity - p.accepted_sell_lots) * (*source.price_coefficient)(p.last_bits));
    }
}
// All markets in a shared O/H/L/C point are marked simultaneously. Their order
// acknowledgements are then observed in the engine's stable source order. A
// sequential partial revaluation could otherwise invent a peak or a trough
// (two positions moving by equal and opposite amounts are a simple example).
void balance_phase_marks(const Block& block, std::size_t begin, std::size_t end, unsigned phase,
                         std::int64_t) {
    for (auto row = begin; row < end; ++row) {
        const auto& record = block.records[row];
        const auto index = record.source;
        const auto& mark = record.coefficients[phase];
        auto& pair = pairs[index];
        const auto& source = *pair.source;
        auto& change = balance_pair_mark_changes[index];
        if (pair.quantity.sign() == 0 || record.prices[phase] == pair.last_bits) {
            change = Integer();
            continue;
        }
        change = pair.quantity * mark - pair.metrics.value;
        balance_remaining_mark_changes[0] += change * source.to_total;
        balance_remaining_mark_changes[source.venue_index + 1] += change * source.to_venue;
        if (pair.quantity != pair.accepted_sell_lots)
            balance_set_free(pair, source, (pair.quantity - pair.accepted_sell_lots) * mark);
    }
}
void balance_consume_mark(std::size_t index, const Source& source) {
    const auto& change = balance_pair_mark_changes[index];
    if (change.sign() == 0) return;
    balance_remaining_mark_changes[0] -= change * source.to_total;
    balance_remaining_mark_changes[source.venue_index + 1] -= change * source.to_venue;
}
void balance_before_point(Pair& p, const Source& source, const Integer& mark, std::int64_t timestamp) {
    require(balance_point_pair == nullptr, "nested balance observations");
    balance_point_pair = &p;
    balance_point_cash = p.metrics.cash_basis;
    if (balance_hourly) {
        balance_point_value = p.metrics.value;
        balance_point_rp = BalanceScope::realized_net(p.metrics);
        balance_snapshot(p, source, mark, timestamp);
    }
}
void balance_after_point() { balance_point_pair = nullptr; }
void balance_snapshot(Pair& p, const Source& source, const Integer& mark, std::int64_t timestamp,
                      bool cash_or_quote_changed = true) {
    require(p.accepted_sell_lots.sign() >= 0 && p.accepted_sell_lots <= p.quantity,
            "accepted SELL exceeds owned base");
    balance_set_free(p, source, (p.quantity - p.accepted_sell_lots) * mark);
    // A SELL acknowledgement only redistributes owned base. Summary runs do
    // not need intermediate prices or a redundant cash-capital calculation.
    if (!balance_hourly && !cash_or_quote_changed) return;
    require(!balance_point_pair || balance_point_pair == &p, "misattributed balance observation");
    Integer cash_change, value_change, rp_change;
    if (balance_point_pair) {
        cash_change = p.metrics.realized - p.metrics.spent - p.metrics.fees - balance_point_cash;
        if (balance_hourly) {
            value_change = p.quantity * mark - balance_point_value;
            rp_change = BalanceScope::realized_net(p.metrics) - balance_point_rp;
        }
    }
    const auto sample = [&](std::size_t index, const Metrics& m, const Integer& factor) {
        auto& b = balances[index];
        if (timestamp < b.begin || timestamp >= b.end) return;
        const auto cash = m.cash_basis + cash_change * factor;
        b.observe_cash(cash);
        if (!balance_hourly) return;
        const auto value = m.value + value_change * factor + balance_remaining_mark_changes[index];
        require(b.base_free.sign() >= 0 && b.base_free <= value, "invalid aggregate free base");
        b.observe_hour(index, *m.scale, {
            cash + value, BalanceScope::realized_net(m) + rp_change * factor,
            cash, cash - b.quote_used, b.quote_used, value, b.base_free, value - b.base_free,
            // Spent and its reported peak are sampled after all simultaneous
            // markets have traded. A BUY in one market preceding a SELL in a
            // different one must not create a source-order-dependent peak.
            b.held_spent}, timestamp, pending_series);
    };
    sample(0, total, source.to_total);
    sample(source.venue_index + 1, venues[source.venue_index], source.to_venue);
}
void balance_buy_event(Pair& p, const Source& source, const Integer& mark, std::int64_t timestamp) {
    if (!balance_enabled) return;
    if (p.accepted_sell_lots.sign() > 0) {
        for (auto* scope : {&balances[0], &balances[1 + source.venue_index]})
            if (scope->first_buy_replacement_ms < 0) scope->first_buy_replacement_ms = timestamp;
    }
    balance_set_quote(p, source, Integer());
    p.balance_order_dirty = true;
    balance_snapshot(p, source, mark, timestamp);
}
void balance_sell_event(Pair& p, const Source& source, const Integer& mark, std::int64_t timestamp) {
    if (balance_enabled) balance_snapshot(p, source, mark, timestamp);
}
void balance_seed_order(Pair& p, const Source& source, const Integer& cost,
                        const Integer& mark, std::int64_t timestamp) {
    if (!balance_enabled) return;
    balance_set_quote(p, source, cost);
    balance_snapshot(p, source, mark, timestamp);
}
void balance_order_event(Pair& p, const Source& source, const Integer& mark, std::int64_t timestamp,
                         bool permitted = true) {
    if (!balance_enabled) return;
    balance_sync_quote(p, source, permitted);
    balance_snapshot(p, source, mark, timestamp);
}
void balance_replace_sell(Pair& p, const Source& source, const Integer& new_lots,
                          const Integer& mark, std::int64_t timestamp) {
    require(new_lots.sign() >= 0 && new_lots <= p.quantity, "invalid replacement SELL quantity");
    if (p.accepted_sell_lots.sign() > 0) {
        p.accepted_sell_lots = Integer();
        if (balance_enabled) balance_snapshot(p, source, mark, timestamp, false);
    }
    if (new_lots.sign() > 0) {
        p.accepted_sell_lots = new_lots;
        if (balance_enabled) balance_snapshot(p, source, mark, timestamp, false);
    }
}
void observe_balance(std::size_t index, const Metrics& metrics, std::int64_t timestamp, const Integer& pnl) {
    if (index >= balances.size()) return;
    auto& scope = balances[index];
    if (timestamp < scope.begin || timestamp >= scope.end) return;
    const bool changed = scope.dirty;
    if (changed) scope.track(metrics, timestamp);
    if (balance_hourly && (changed || !scope.observe_mark(metrics, pnl, timestamp)))
        scope.observe_hour(index, *metrics.scale, scope.point(metrics, pnl), timestamp, pending_series);
}
void flush_balance_hours(std::int64_t until) {
    if (!balance_hourly) return;
    for (std::size_t i = 0; i < balances.size(); ++i) {
        auto& scope = balances[i];
        scope.finish_hours(i, *(i == 0 ? total : venues[i - 1]).scale, std::min(until, scope.end), pending_series);
    }
}
J balance_report(std::int64_t until, const std::vector<std::string>& names) const {
    J scoped = J::array(); Integer capital;
    for (std::size_t i = 0; i < venues.size(); ++i) {
        const auto& scope = balances[i + 1];
        auto row = scope.report(venues[i], scope.capital, until);
        if (limit_orders) row["first_buy_replacement_ms"] = scope.first_buy_replacement_ms >= 0 ?
            J(scope.first_buy_replacement_ms) : J(nullptr);
        row["venue"] = names[i]; scoped.push_back(std::move(row));
        capital += scope.capital * venue_to_portfolio[i];
    }
    auto aggregate = balances[0].report(total, capital, until);
    if (limit_orders) aggregate["first_buy_replacement_ms"] = balances[0].first_buy_replacement_ms >= 0 ?
        J(balances[0].first_buy_replacement_ms) : J(nullptr);
    return {{"schema", "grid-balance-statistics-v1"}, {"venues", std::move(scoped)}, {"total", std::move(aggregate)}};
}
J balance_save() const {
    J scopes = J::array(), held = J::array();
    for (const auto& scope : balances) scopes.push_back(scope.save());
    for (std::size_t i = 0; i < pairs.size(); ++i)
        held.push_back(J::array({pair_reserves[i].str(), pair_unreserved_base[i].str()}));
    return {{"pairs", std::move(held)}, {"scopes", std::move(scopes)}};
}
void stream_balance_checkpoint(const std::function<void(std::string_view)>& append) const {
    // Identical to balance_save().dump(), with bounded scratch per worker.
    append("{\"pairs\":[");
    for (std::size_t i = 0; i < pairs.size(); ++i) {
        if (i) append(",");
        append(J::array({pair_reserves[i].str(), pair_unreserved_base[i].str()}).dump());
    }
    append("],\"scopes\":[");
    for (std::size_t i = 0; i < balances.size(); ++i) {
        if (i) append(",");
        append("[");
        const auto scalar = balances[i].save(false);
        for (std::size_t f = 0; f < scalar.size(); ++f) {
            if (f) append(",");
            if (f != 9) { append(scalar[f].dump()); continue; }
            std::string chunk = "[";
            bool first = true;
            for (const auto& [value, count] : balances[i].weights) {
                if (!first) chunk += ',';
                chunk += "[\""; value.append_to(chunk); chunk += "\",";
                chunk += std::to_string(count); chunk += ']'; first = false;
                if (chunk.size() >= 32768) { append(chunk); chunk.clear(); }
            }
            chunk += ']'; append(chunk);
        }
        append("]");
    }
    append("]}");
}
void restore_balances(const J& state) {
    require(state.at("scopes").size() == balances.size() && state.at("pairs").size() == pairs.size(),
            "balance checkpoint roster mismatch");
    for (std::size_t i = 0; i < balances.size(); ++i) balances[i].restore(state.at("scopes").at(i));
    std::vector<Integer> check_quote(balances.size()), check_base(balances.size());
    for (std::size_t i = 0; i < pairs.size(); ++i) {
        const auto& row = state.at("pairs").at(i);
        pair_reserves[i] = Integer(row.at(0).get<std::string>());
        pair_unreserved_base[i] = Integer(row.at(1).get<std::string>());
        const auto& p = pairs[i]; const auto& source = *p.source;
        require(pair_reserves[i].sign() >= 0 && pair_unreserved_base[i].sign() >= 0 &&
                pair_unreserved_base[i] <= p.metrics.value, "invalid balance checkpoint pair amounts");
        if (limit_orders) {
            const auto free_lots = p.quantity - p.accepted_sell_lots;
            require(free_lots.sign() == 0 || p.last_bits != 0, "restored free base lacks a mark");
            const auto free_value = free_lots.sign() == 0 ? Integer() :
                free_lots * (*source.price_coefficient)(p.last_bits);
            require(free_value == pair_unreserved_base[i],
                    "checkpoint free base disagrees with accepted SELL and mark");
        }
        const auto v = source.venue_index + 1;
        check_quote[v] += pair_reserves[i] * source.to_venue; check_base[v] += pair_unreserved_base[i] * source.to_venue;
        check_quote[0] += pair_reserves[i] * source.to_total; check_base[0] += pair_unreserved_base[i] * source.to_total;
        pairs[i].balance_order_dirty = true;
    }
    for (std::size_t i = 0; i < balances.size(); ++i)
        require(balances[i].quote_used == check_quote[i] && balances[i].base_free == check_base[i],
                "balance checkpoint aggregate disagrees with pair reserves");
}
