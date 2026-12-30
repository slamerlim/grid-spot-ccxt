// Configuration-owned observer; no calculation below grants execution permission.
bool balance_enabled = false, balance_series = false, balance_daily = false;
std::vector<BalanceScope> balances;
std::optional<std::size_t> minute_balances;
std::vector<Integer> pair_reserves, pair_unreserved_base;
std::vector<Integer> stopped_values;
std::vector<Integer> venue_to_portfolio;
// During point() the pair's trades are posted before its delta is applied to
// venue/portfolio totals. Preserve that one pair's opening balances so order
// events can see the actual intermediate totals without posting trades twice.
const Pair* balance_point_pair = nullptr;
Integer balance_point_cash, balance_point_value, balance_point_rp;
// Only open positions can revalue. Store their converted deltas once, in the
// same source order as the merged block. Both caches are rebuilt on restore.
struct BalanceDelta {
    std::size_t row;
    Integer value, portfolio, venue;
};
std::vector<std::size_t> balance_open;
std::vector<BalanceDelta> balance_deltas;
std::size_t balance_cursor = 0, balance_next_row = std::numeric_limits<std::size_t>::max();
std::vector<Integer> balance_remaining_mark_changes;

void bind_balances(const std::vector<Source>& sources) {
    if (!balance_enabled) return;
    balances.resize(venues.size() + 1);
    if (balance_daily) for (auto& b : balances) b.interval_ms = BalanceScope::day_ms;
    if (balance_daily && limit_orders) {
        for (auto& b : balances) b.free_history = true;
        stopped_values.resize(pairs.size());
    }
    balances[0].start(chart_origin, performance_window_end);
    pair_reserves.resize(pairs.size()); pair_unreserved_base.resize(pairs.size());
    if (balance_series && limit_orders) {
        balance_open.reserve(pairs.size());
        balance_remaining_mark_changes.resize(balances.size());
    }
    venue_to_portfolio.resize(venues.size());
    for (std::size_t i = 0; i < venues.size(); ++i) {
        balances[i + 1].start(venue_performance_starts[i], venue_performance_ends[i]);
        venue_to_portfolio[i] = venues[i].scale->coefficient_to(*total.scale);
        if (!wallets.empty()) {
            auto& w = wallets[i];
            w.initial *= Scale(6, 6).coefficient_to(*venues[i].scale);
            w.minimum_free = w.initial;
        }
    }
    if (minute_balances) for (auto& scope : balances) {
        scope.minute_stream = std::make_unique<minutes::Stream>();
        scope.minute_stream->start = scope.begin;
        scope.minute_stream->config = *minute_balances;
    }
    require(sources.size() == pairs.size(), "balance source roster mismatch");
}
void minute_fill(const Source& s, std::int64_t t, bool buy, const Integer& net) {
    balances[0].minute_stream->fill(t, buy, net * s.to_total);
    balances[1 + s.venue_index].minute_stream->fill(t, buy, net * s.to_venue);
}
void balance_set_quote(Pair& p, const Source& source, Integer cost, bool consumed = false) {
    const auto index = static_cast<std::size_t>(&p - pairs.data());
    auto& previous = pair_reserves[index];
    if (cost == previous) return;
    // A flat grid can enter or leave the working set without a fill.
    if (mr.venue_mean && !p.position()) venue_cycles[source.venue_index].invalidate();
    auto& venue = balances[source.venue_index + 1];
    auto& all = balances[0];
    const auto change = cost - previous;
    venue.quote_used += change * source.to_venue; all.quote_used += change * source.to_total;
    previous = std::move(cost); venue.dirty = all.dirty = true;
    if (measure_venue_funding || !wallets.empty()) {
        if (!wallets.empty() && change.sign() < 0 && !consumed) wallets[source.venue_index].waiting.clear();
        observe_wallet(p, source);
    }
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
Integer resting_quote(const Pair& p, const Source& current) const {
    const auto cost = [&](const Rational& price, std::int64_t placed, unsigned level) {
        const auto& source = current.at_time(placed);
        const auto amount = order_buy_principal(p, source, price, level, mr.study.av_tenths >= 0);
        require(amount.sign() && source.fits_maximum(amount), "reserved BUY exceeds market maximum");
        return amount;
    };
    auto reserved = cost(p.buy, p.posted_ms, p.level);
    for (const auto& b : p.lower) reserved += cost(b.price, b.posted_ms, b.level);
    if (resting_grid_buys > 1) {
        // quote_used tracks order principal. Include both held and pending
        // purchase fees in the independent ladder funding check.
        const auto committed = p.metrics.spent + reserved;
        require(allocation(p).planned && current.money_scale.at_most(buy_with_fees(committed),
                allocation(p).cycle_limit), "resting BUYs exceed the funded grid");
    }
    return reserved;
}
void balance_sync_quote(Pair& p, const Source& source, bool permitted, const Integer* checked = nullptr) {
    if (limit_orders && pair_exit_blocks_buy(p, source.venue_index)) permitted = false;
    if (strict_grid && !permitted) p.withdraw_buy();
    if (p.balance_order_dirty || permitted != p.balance_buy_permitted) {
        Integer cost;
        // Reuse only the principal passed by the immediately preceding
        // admission or audited fill. Changes of rules and restores reprice.
        if (permitted && p.buy.sign() > 0)
            cost = p.posted_bits && checked && checked->sign() > 0 ? *checked : resting_quote(p, source);
        balance_set_quote(p, source, std::move(cost));
        p.balance_order_dirty = false; p.balance_buy_permitted = permitted;
    }
}
void balance_sync_order(Pair& p, const Source& source, bool permitted = true, bool sell_active = true) {
    balance_sync_quote(p, source, permitted);
    if (!limit_orders) {
        balance_set_free(p, source, sell_active ? Integer() : p.metrics.value);
    } else if (p.quantity == p.accepted_sell_lots && !p.residue()) {
        balance_set_free(p, source, Integer());
    } else {
        require(p.last_bits && p.accepted_sell_lots <= p.quantity, "invalid accepted SELL quantity or mark");
        balance_set_free(p, source, p.available((*source.price_coefficient)(p.last_bits)));
    }
}
// All markets in a shared O/H/L/C point are marked simultaneously. Their order
// acknowledgements are then observed in the engine's stable source order. A
// sequential partial revaluation could otherwise invent a peak or a trough
// (two positions moving by equal and opposite amounts are a simple example).
void balance_phase_marks(const Block& block, std::size_t begin, std::size_t end, unsigned phase,
                         std::int64_t) {
    balance_deltas.clear();
    balance_cursor = 0;
    const auto prepare = [&](std::size_t row) {
        const auto& record = block.records[row];
        if (record.ignored & (1U << phase)) return;
        const auto index = record.source;
        const auto& pair = pairs[index];
        if (pair.stopped()) return;
        if ((record.prices[phase] == pair.last_bits && !(pair.units && pair.units->reopen)) || (!pair.quantity.sign() && !pair.residue())) return;
        const auto& mark = record.coefficients[phase];
        const auto& source = *pair.source;
        auto value = pair.marked(mark);
        const auto change = value - pair.metrics.value;
        const auto& delta = balance_deltas.emplace_back(BalanceDelta{
            row, std::move(value), change * source.to_total, change * source.to_venue});
        balance_remaining_mark_changes[0] += delta.portfolio;
        balance_remaining_mark_changes[source.venue_index + 1] += delta.venue;
        if (!pair.accepted_sell_lots.sign())
            balance_set_free(pairs[index], source, delta.value);
        else if (pair.quantity != pair.accepted_sell_lots || pair.residue())
            balance_set_free(pairs[index], source, pair.available(mark));
    };
    // The merger orders records by (timestamp, source). For a sparse book
    // search only for held markets, including ones no longer in the top set.
    if (balance_open.size() * 8 < end - begin) {
        const auto* first = block.records.data();
        const auto* it = first + begin;
        const auto* limit = first + end;
        for (auto index : balance_open) {
            it = std::lower_bound(it, limit, index, [](const Record& r, std::size_t i) { return r.source < i; });
            if (it == limit) break;
            if (it->source == index) prepare(static_cast<std::size_t>(it++ - first));
        }
    } else {
        for (auto row = begin; row < end; ++row) prepare(row);
    }
    balance_next_row = balance_deltas.empty() ? end : balance_deltas.front().row;
}
BalanceDelta* balance_consume_mark(const Source& source, std::size_t end) {
    auto& delta = balance_deltas[balance_cursor++];
    balance_remaining_mark_changes[0] -= delta.portfolio;
    balance_remaining_mark_changes[source.venue_index + 1] -= delta.venue;
    balance_next_row = balance_cursor == balance_deltas.size() ? end : balance_deltas[balance_cursor].row;
    return &delta;
}
// Only a price-only update can reuse this phase's pre-trade valuation.
// The same pass has already marked any free base without changing orders.
void apply_prepared_mark(Pair& p, const Source& source, BalanceDelta& delta) {
    p.metrics.value = std::move(delta.value);
    venues[source.venue_index].value += delta.venue;
    total.value += delta.portfolio;
}
void balance_before_point(Pair& p, const Source& source, const Integer& mark, std::int64_t timestamp) {
    require(balance_point_pair == nullptr, "nested balance observations");
    balance_point_pair = &p;
    balance_point_cash = p.metrics.cash_basis;
    if (balance_series) {
        balance_point_value = p.metrics.value;
        balance_point_rp = BalanceScope::realized_net(p.metrics);
        balance_snapshot(p, source, mark, timestamp);
    } else {
        // A ranking change can restore a BUY reserve just before a SELL
        // releases cash in the same phase. Sample the pre-fill requirement
        // exactly as the series observer does. Portfolio funding sums venues.
        auto& scope = balances[source.venue_index + 1];
        if (scope.dirty && timestamp >= scope.begin && timestamp < scope.end)
            scope.observe_cash(venues[source.venue_index].cash_basis);
    }
}
void balance_after_point() { balance_point_pair = nullptr; }
void balance_snapshot(Pair& p, const Source& source, const Integer& mark, std::int64_t timestamp,
                      bool cash_or_quote_changed = true) {
    require(p.accepted_sell_lots.sign() >= 0 && p.accepted_sell_lots <= p.quantity,
            "accepted SELL exceeds owned base");
    balance_set_free(p, source, p.available(mark));
    // A SELL acknowledgement only redistributes owned base. Summary runs do
    // not need intermediate prices or a redundant cash-capital calculation.
    if (!balance_series && !cash_or_quote_changed) return;
    require(!balance_point_pair || balance_point_pair == &p, "misattributed balance observation");
    Integer cash_change, value_change, rp_change;
    if (balance_point_pair) {
        cash_change = p.metrics.realized - p.metrics.spent - p.metrics.fees - balance_point_cash;
        if (balance_series) {
            value_change = p.marked(mark) - balance_point_value;
            rp_change = BalanceScope::realized_net(p.metrics) - balance_point_rp;
        }
    }
    const auto sample = [&](std::size_t index, const Metrics& m, const Integer& factor) {
        auto& b = balances[index];
        if (timestamp < b.begin || timestamp >= b.end) return;
        const auto cash = m.cash_basis + cash_change * factor;
        b.observe_cash(cash);
        if (!balance_series) return;
        const auto value = m.value + value_change * factor + balance_remaining_mark_changes[index];
        require(b.base_free.sign() >= 0 && b.base_free <= value, "invalid aggregate free base");
        b.observe_bucket(index, *m.scale, {
            cash + value, BalanceScope::realized_net(m) + rp_change * factor,
            cash, cash - b.quote_used, b.quote_used, value, b.base_free, value - b.base_free,
            // Spent and its reported peak are sampled after all simultaneous
            // markets have traded. A BUY in one market preceding a SELL in a
            // different one must not create a source-order-dependent peak.
            b.held_spent}, timestamp, pending_series);
        if (!joint.marks.empty()) joint.sample(index, timestamp, b.candle[3], false);
    };
    sample(0, total, source.to_total);
    sample(source.venue_index + 1, venues[source.venue_index], source.to_venue);
    if (!stopped_values.empty()) {
        const auto index = static_cast<std::size_t>(&p - pairs.data());
        auto& previous = stopped_values[index];
        if (p.stopped() || previous.sign()) {
            const auto next = p.stopped() ? pair_unreserved_base[index] : Integer();
            const auto delta = next - previous;
            balances[0].note_free(timestamp, delta * source.to_total, false);
            balances[1 + source.venue_index].note_free(timestamp, delta * source.to_venue, false);
            previous = next;
        }
    }
}
void balance_buy_event(Pair& p, const Source& source, const Integer& mark, std::int64_t timestamp,
                       const Integer& principal) {
    if (!balance_enabled) return;
    if (balance_series) {
        const auto index = static_cast<std::size_t>(&p - pairs.data());
        auto it = std::lower_bound(balance_open.begin(), balance_open.end(), index);
        if (it == balance_open.end() || *it != index) balance_open.insert(it, index);
    }
    if (p.accepted_sell_lots.sign() > 0) {
        for (auto* scope : {&balances[0], &balances[1 + source.venue_index]})
            if (scope->first_buy_replacement_ms < 0) scope->first_buy_replacement_ms = timestamp;
    }
    if (!p.lower.empty()) {
        const auto& previous = pair_reserves.at(static_cast<std::size_t>(&p - pairs.data()));
        require(previous > principal, "unfunded remaining BUYs");
        balance_set_quote(p, source, previous - principal, true);
    } else balance_set_quote(p, source, Integer(), true);
    p.balance_order_dirty = true;
    balance_snapshot(p, source, mark, timestamp);
}
void balance_sell_event(Pair& p, const Source& source, const Integer& mark, std::int64_t timestamp) {
    // Every filled SELL releases quote on this venue. Only the last
    // order retires the position and releases the remaining BUY reserve.
    if (!wallets.empty()) wallets[source.venue_index].waiting.clear();
    if (!p.quantity.sign() && (measure_venue_funding || !wallets.empty())) {
        balance_set_quote(p, source, Integer());
    }
    if (balance_series && !p.quantity.sign() && !p.residue()) {
        const auto index = static_cast<std::size_t>(&p - pairs.data());
        auto it = std::lower_bound(balance_open.begin(), balance_open.end(), index);
        require(it != balance_open.end() && *it == index, "missing open balance at SELL");
        balance_open.erase(it);
    }
    if (balance_enabled) balance_snapshot(p, source, mark, timestamp);
}
void balance_seed_order(Pair& p, const Source& source, const Integer& cost,
                        const Integer& mark, std::int64_t timestamp) {
    if (!balance_enabled) return;
    balance_set_quote(p, source, cost);
    balance_snapshot(p, source, mark, timestamp);
}
void balance_order_event(Pair& p, const Source& source, const Integer& mark, std::int64_t timestamp,
                         bool permitted = true, const Integer* checked = nullptr) {
    if (!balance_enabled) return;
    balance_sync_quote(p, source, permitted, checked);
    balance_snapshot(p, source, mark, timestamp);
}
void balance_replace_sell(Pair& p, const Source& source, const Integer& new_lots,
                          const Integer& mark, std::int64_t timestamp) {
    require(new_lots.sign() >= 0 && new_lots <= p.quantity, "invalid replacement SELL quantity");
    const bool replacing = p.accepted_sell_lots.sign() > 0;
    if (replacing) {
        p.accepted_sell_lots = Integer();
        if (balance_enabled) balance_snapshot(p, source, mark, timestamp, false);
    }
    if (new_lots.sign() > 0) {
        require(!p.posted_bits || p.buy < p.sell, "overlapping BUY and SELL limits");
        p.accepted_sell_lots = new_lots;
        if (source.origin || exit_on_delisting) p.sell_posted_ms = timestamp;
        if (balance_enabled) balance_snapshot(p, source, mark, timestamp, false);
        if (balance_daily && replacing) {
            const auto reserved = new_lots * mark;
            balances[0].note_free(timestamp, reserved * source.to_total, true);
            balances[1 + source.venue_index].note_free(timestamp, reserved * source.to_venue, true);
        }
    }
}
void observe_balance(std::size_t index, const Metrics& metrics, std::int64_t timestamp, const Integer& pnl) {
    if (index >= balances.size()) return;
    auto& scope = balances[index];
    if (timestamp < scope.begin || timestamp >= scope.end) return;
    const bool changed = scope.dirty;
    if (changed) scope.track(metrics, timestamp);
    if (balance_series && (changed || !scope.observe_mark(metrics, pnl, timestamp)))
        scope.observe_bucket(index, *metrics.scale, scope.point(metrics, pnl), timestamp, pending_series);
}
void flush_balance_series(std::int64_t until) {
    if (!balance_series) return;
    for (std::size_t i = 0; i < balances.size(); ++i) {
        auto& scope = balances[i];
        scope.finish_buckets(i, *(i == 0 ? total : venues[i - 1]).scale, std::min(until, scope.end), pending_series);
        if (scope.minute_stream) {
            const auto& stream = *scope.minute_stream;
            const auto& m = i == 0 ? total : venues[i - 1];
            auto profit = performance[i].current.profit;
            for (const auto& month : performance[i].months) profit += month.profit;
            const auto span = std::max<std::int64_t>(0, std::min(until, scope.end) - scope.begin);
            require(stream.totals[0] == profit && stream.totals[1] == Integer(static_cast<std::int64_t>(m.buys)) &&
                    stream.totals[2] == Integer(static_cast<std::int64_t>(m.sells)) &&
                    stream.rows == static_cast<std::uint64_t>(span / minute_ms),
                    "minute coverage, profit or fill totals disagree");
        }
    }
}
J balance_report(std::int64_t until, const std::vector<std::string>& names) const {
    J scoped = J::array(); Integer capital;
    for (std::size_t i = 0; i < venues.size(); ++i) {
        const auto& scope = balances[i + 1];
        const auto& initial = wallets.empty() ? scope.capital : wallets[i].initial;
        auto row = scope.report(venues[i], initial, until);
        if (limit_orders) row["first_buy_replacement_ms"] = scope.first_buy_replacement_ms >= 0 ?
            J(scope.first_buy_replacement_ms) : J(nullptr);
        row["venue"] = names[i]; scoped.push_back(std::move(row));
        capital += initial * venue_to_portfolio[i];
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
void stream_balance_checkpoint(const std::function<void(std::string_view)>& append,
                               const std::function<void(std::string_view)>& histogram_chunk) const {
    // Same JSON as balance_save(). Each distribution is independently framed
    // by JSON whitespace so recovery can materialize its map without a DOM.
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
            if (f != 9 && f != 16) { append(scalar[f].dump()); continue; }
            append("[");
            histogram_chunk("\n");
            std::string chunk;
            chunk.reserve(65536);
            const auto& histogram = f == 9 ? balances[i].weights : balances[i].committed_weights;
            auto remaining = (balances[i].run_start - balances[i].begin) / minute_ms;
            bool first = true;
            for (const auto& [value, count] : histogram) {
                require(count > 0 && count <= remaining, "invalid checkpoint histogram minutes");
                remaining -= count;
                if (!first) chunk += ',';
                chunk += "[\""; value.append_to(chunk); chunk += "\",";
                char digits[24];
                chunk.append(digits, std::to_chars(digits, digits + sizeof(digits), count).ptr);
                chunk += ']'; first = false;
                if (chunk.size() >= 32768) { chunk += '\n'; histogram_chunk(chunk); chunk.clear(); }
            }
            require(remaining == 0, "checkpoint histogram minutes mismatch");
            if (!chunk.empty()) { chunk += '\n'; histogram_chunk(chunk); }
            append("]");
        }
        append("]");
    }
    append("]}");
}
void restore_balances(const J& state, bool streamed) {
    require(state.at("scopes").size() == balances.size() && state.at("pairs").size() == pairs.size(),
            "balance checkpoint roster mismatch");
    for (std::size_t i = 0; i < balances.size(); ++i)
        balances[i].restore(state.at("scopes").at(i), streamed);
    balance_open.clear();
    std::vector<Integer> check_quote(balances.size()), check_base(balances.size());
    for (std::size_t i = 0; i < pairs.size(); ++i) {
        const auto& row = state.at("pairs").at(i);
        pair_reserves[i] = Integer(row.at(0).get<std::string>());
        pair_unreserved_base[i] = Integer(row.at(1).get<std::string>());
        const auto& p = pairs[i]; const auto& source = *p.source;
        if (!stopped_values.empty()) stopped_values[i] = p.stopped() ? pair_unreserved_base[i] : Integer();
        require(p.buy_listed() || !pair_reserves[i].sign(), "delisted pair still reserves BUY funds");
        require(pair_reserves[i].sign() >= 0 && pair_unreserved_base[i].sign() >= 0 &&
                pair_unreserved_base[i] <= p.metrics.value, "invalid balance checkpoint pair amounts");
        if (limit_orders) {
            if (balance_series && (p.quantity.sign() || p.residue())) balance_open.push_back(i);
            const auto free_lots = p.quantity - p.accepted_sell_lots;
            require(free_lots.sign() == 0 || p.last_bits != 0, "restored free base lacks a mark");
            const auto free_value = !free_lots.sign() && !p.residue() ? Integer() :
                p.available((*source.price_coefficient)(p.last_bits));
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
