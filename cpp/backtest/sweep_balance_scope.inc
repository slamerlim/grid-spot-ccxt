// Included in the sweep engine's private namespace. All monetary values in one
// scope share its exact Scale. Cash OHLC is kept relative to zero until the
// venue capital can be derived from the whole replay.
struct BalanceScope {
    static constexpr std::int64_t hour_ms = 3'600'000, day_ms = 24 * hour_ms;
    std::int64_t interval_ms = hour_ms;
    using Point = std::array<Integer, 9>;
    using Candle = std::array<Point, 4>; // open, high, low, close
    std::int64_t begin = 0, end = 0, run_start = 0, last_minute = -1, bucket = -1;
    std::int64_t first_buy_replacement_ms = -1;
    Integer held_spent, capital, quote_used, base_free, last_quote_used, last_base_free;
    using Histogram = std::map<Integer, std::int64_t>;
    Histogram weights, committed_weights;
    Integer committed_peak;
    Candle candle;
    std::unique_ptr<minutes::Stream> minute_stream;
    bool dirty = true;

    // Independent of OHLC. A replacement has no duration, so retain just
    // its largest successfully reserved value per minute. Calendar stops
    // are signed changes, including releases on a verified token migration.
    using Samples = std::vector<std::pair<std::int64_t, Integer>>;
    Samples replacements, stops;
    bool free_history = false;
    void note_free(std::int64_t at, const Integer& amount, bool replace) {
        if (!free_history || at < begin || at >= end || !amount.sign()) return;
        require(bucket == at - at % day_ms, "free-balance observation outside current day");
        auto& samples = replace ? replacements : stops;
        if (samples.empty() || (replace ? samples.back().first / minute_ms != at / minute_ms :
                                samples.back().first != at)) {
            samples.emplace_back(at, amount);
        } else if (!replace) {
            samples.back().second += amount;
        } else if (amount > samples.back().second) {
            samples.back() = {at, amount};
        }
    }
    J free_samples(const Scale* scale) const {
        J out = J::array();
        for (const auto* samples : {&replacements, &stops}) {
            auto points = J::array();
            for (const auto& [at, v] : *samples)
                points.push_back(J::array({at, scale ? scale->render(v) : v.str()}));
            out.push_back(std::move(points));
        }
        return out;
    }

    void start(std::int64_t first, std::int64_t last) {
        require(first % minute_ms == 0 && last % minute_ms == 0 && last >= first,
                "balance statistics require a half-open UTC minute window");
        begin = run_start = first; end = last;
    }
    // Sample only at synchronized portfolio phases, including both sides of
    // a common TP. A BUY moves its principal from the reserve to inventory.
    // Counting it between these postings would create an artificial peak.
    void change_commitment(const Integer& spent, std::int64_t minute) {
        if (spent == held_spent && quote_used == last_quote_used) return;
        const auto elapsed = (minute - run_start) / minute_ms;
        if (elapsed > 0) {
            weights[held_spent] += elapsed;
            committed_weights[held_spent + last_quote_used] += elapsed;
        }
        run_start = minute; held_spent = spent; last_quote_used = quote_used;
        committed_peak = std::max(committed_peak, spent + quote_used);
    }
    static Integer realized_net(const Metrics& m) {
        // Realized PnL excludes the BUY fees on inventory still held.
        return m.realized - m.fees + m.spent / Integer(500);
    }
    void observe_cash(const Integer& cash) {
        const auto required = quote_used - cash;
        if (required > capital) capital = required;
    }
    void track(const Metrics& m, std::int64_t timestamp) {
        change_commitment(m.spent, timestamp - timestamp % minute_ms);
        observe_cash(m.cash_basis);
        last_base_free = base_free;
        dirty = false;
    }
    Point point(const Metrics& m, const Integer& pnl) const {
        return {pnl, realized_net(m), m.cash_basis, m.cash_basis - quote_used, quote_used,
                m.value, base_free, m.value - base_free, m.spent};
    }
    J candle_row(std::size_t scope, const Scale& scale, std::int64_t until) {
        if (minute_stream) {
            while (minute_stream->start < until) {
                const auto day_end = minute_stream->start - minute_stream->start % day_ms + day_ms;
                minute_stream->finish_day(scope, scale, candle, std::min(until, day_end));
            }
        }
        J rows = J::array();
        for (std::size_t k = 0; k < candle.front().size(); ++k) {
            J prices = J::array();
            for (const auto& edge : candle) prices.push_back(scale.render(edge[k]));
            rows.push_back(std::move(prices));
        }
        const bool daily = interval_ms == day_ms;
        J row = {{"scope_index", scope}, {"kind", daily ? "balance_day_v1" : "balance_hour_v1"},
                {daily ? "day_ms" : "hour_ms", bucket},
                {"ohlc", std::move(rows)}};
        if (free_history) {
            row["free_balance_v1"] = free_samples(&scale);
            replacements.clear();
            stops.clear();
        }
        return row;
    }
    void new_candle(const Point& first, std::int64_t t) {
        bucket = t - t % interval_ms; candle.fill(first);
    }
    void set_close(std::size_t field, const Integer& value) {
        if (value > candle[1][field]) candle[1][field] = value;
        if (value < candle[2][field]) candle[2][field] = value;
        candle[3][field] = value;
    }
    bool observe_mark(const Metrics& m, const Integer& pnl, std::int64_t timestamp) {
        if (bucket != timestamp - timestamp % interval_ms) return false;
        last_minute = timestamp - timestamp % minute_ms;
        const bool revalued = m.value != candle[3][5];
        if (revalued) {
            set_close(0, pnl);
            set_close(5, m.value);
            set_close(7, m.value - base_free);
        }
        if (minute_stream && (revalued || !minute_stream->active || minute_stream->next() != last_minute))
            minute_stream->observe(candle[3], timestamp, candle[0]);
        return true;
    }
    void quiet_buckets(std::size_t scope, const Scale& scale, const Point& carried,
                     std::int64_t first, std::int64_t limit, std::vector<J>& pending) {
        if (first >= limit) return;
        new_candle(carried, first);
        auto row = candle_row(scope, scale, limit);
        row["repeat_buckets"] = 1 + (limit - first - 1) / interval_ms;
        pending.push_back(std::move(row));
    }
    void observe_bucket(std::size_t scope, const Scale& scale, const Point& value,
                      std::int64_t timestamp, std::vector<J>& pending) {
        const auto minute = timestamp - timestamp % minute_ms;
        const auto next = minute - minute % interval_ms;
        if (bucket != next) {
            if (bucket >= 0) {
                pending.push_back(candle_row(scope, scale, bucket + interval_ms));
                auto carried = candle[3];
                // Quiet intervals inside the reporting horizon have constant balances.
                quiet_buckets(scope, scale, carried, bucket + interval_ms, next, pending);
                new_candle(last_minute + minute_ms < minute && next < minute ? carried : value, minute);
            } else {
                const Point zero;
                new_candle(zero, begin);
                quiet_buckets(scope, scale, zero, bucket, next, pending);
                new_candle(minute == begin || minute == next ? value : zero, minute);
            }
        }
        for (std::size_t k = 0; k < value.size(); ++k) {
            if (value[k] > candle[1][k]) candle[1][k] = value[k];
            if (value[k] < candle[2][k]) candle[2][k] = value[k];
        }
        candle[3] = value;
        if (minute_stream) minute_stream->observe(value, timestamp, candle[0]);
        last_minute = minute;
    }
    void finish_buckets(std::size_t scope, const Scale& scale, std::int64_t limit,
                      std::vector<J>& pending) {
        if (limit <= begin) return;
        if (bucket < 0) { const Point zero; new_candle(zero, begin); }
        pending.push_back(candle_row(scope, scale, std::min(bucket + interval_ms, limit)));
        const auto carried = candle[3];
        quiet_buckets(scope, scale, carried, bucket + interval_ms, limit, pending);
        bucket = -1;
    }
    J save(bool include_histogram = true) const {
        const auto histogram = [include_histogram](const Histogram& values) {
            J rows = J::array();
            if (include_histogram) for (const auto& [amount, count] : values)
                rows.push_back(J::array({amount.str(), count}));
            return rows;
        };
        J edges = J::array();
        if (bucket >= 0) for (const auto& edge : candle) {
            J values = J::array();
            for (const auto& amount : edge) values.push_back(amount.str());
            edges.push_back(std::move(values));
        }
        auto row = J::array({begin, end, run_start, held_spent.str(), capital.str(), quote_used.str(),
            base_free.str(), last_quote_used.str(), last_base_free.str(), histogram(weights),
            last_minute, bucket, std::move(edges), dirty, first_buy_replacement_ms,
            committed_peak.str(), histogram(committed_weights)});
        if (minute_stream) row.push_back(minute_stream->save());
        if (free_history) row.push_back(free_samples(nullptr));
        return row;
    }
    void restore(const J& row, bool streamed) {
        require(row.is_array() && row.size() == (minute_stream ? 18U : 17U) + (free_history ? 1U : 0U) &&
                begin == row.at(0) && end == row.at(1),
                "balance checkpoint scope/window mismatch");
        if (minute_stream) minute_stream->restore(row.at(17), begin, end);
        run_start = row.at(2); held_spent = Integer(row.at(3).get<std::string>());
        capital = Integer(row.at(4).get<std::string>()); quote_used = Integer(row.at(5).get<std::string>());
        base_free = Integer(row.at(6).get<std::string>());
        last_quote_used = Integer(row.at(7).get<std::string>()); last_base_free = Integer(row.at(8).get<std::string>());
        require(run_start >= begin && run_start <= end && run_start % minute_ms == 0 &&
                capital.sign() >= 0 && quote_used.sign() >= 0 && held_spent.sign() >= 0 &&
                base_free.sign() >= 0 && last_quote_used.sign() >= 0 && last_base_free.sign() >= 0,
                "invalid balance checkpoint amounts");
        committed_peak = Integer(row.at(15).get<std::string>());
        require(committed_peak >= held_spent + last_quote_used, "invalid committed capital peak");
        const auto restore_histogram = [&](Histogram& values, const J& entries) {
            auto remaining = (run_start - begin) / minute_ms;
            require(entries.is_array(), "invalid balance checkpoint distribution");
            if (streamed) {
                // load_checkpoint decoded the ordered rows straight into values.
                // Only the empty array delimiters remain in the parsed state.
                require(entries.empty() && (values.empty() || values.rbegin()->first <= committed_peak),
                        "invalid streamed checkpoint distribution");
                for (const auto& item : values) remaining -= item.second;
                require(remaining == 0, "balance checkpoint minutes mismatch");
                return;
            }
            values.clear();
            for (const auto& item : entries) {
                auto value = Integer(item.at(0).get<std::string>());
                const auto count = item.at(1).get<std::int64_t>();
                require(count > 0 && value.sign() >= 0 && value <= committed_peak && count <= remaining &&
                        values.emplace(std::move(value), count).second, "invalid balance checkpoint distribution");
                remaining -= count;
            }
            require(remaining == 0, "balance checkpoint minutes mismatch");
        };
        restore_histogram(weights, row.at(9));
        restore_histogram(committed_weights, row.at(16));
        last_minute = row.at(10); bucket = row.at(11); const auto& edges = row.at(12);
        if (free_history) {
            const auto& data = row.back();
            require(data.is_array() && data.size() == 2, "invalid free-balance journal");
            replacements.clear();
            stops.clear();
            for (std::size_t i = 0; i < 2; ++i) {
                require(data[i].is_array() && data[i].size() <= 1440, "invalid free-balance samples");
                std::int64_t last = -1;
                for (const auto& item : data[i]) {
                    auto at = item.at(0).get<std::int64_t>();
                    Integer amount(item.at(1).get<std::string>());
                    require(item.size() == 2 && at >= begin && at < end && at >= bucket &&
                            at < bucket + day_ms && at < last_minute + minute_ms && at > last &&
                            (i || amount.sign() > 0), "invalid free-balance checkpoint event");
                    (i ? stops : replacements).emplace_back(at, std::move(amount));
                    last = at;
                }
            }
        }
        require(edges.is_array() && edges.size() == (bucket < 0 ? 0U : 4U), "invalid balance checkpoint intervals");
        if (bucket >= 0) {
            require(bucket % interval_ms == 0 && last_minute >= bucket && last_minute < bucket + interval_ms &&
                    last_minute >= begin && last_minute < end, "invalid balance checkpoint bucket");
            for (std::size_t i = 0; i < 4; ++i) {
                require(edges.at(i).size() == candle[i].size(), "invalid balance checkpoint candle");
                for (std::size_t k = 0; k < candle[i].size(); ++k)
                    candle[i][k] = Integer(edges.at(i).at(k).get<std::string>());
            }
        }
        dirty = row.at(13);
        first_buy_replacement_ms = row.at(14).get<std::int64_t>();
        require(first_buy_replacement_ms == -1 || (first_buy_replacement_ms >= begin && first_buy_replacement_ms < end),
                "invalid balance checkpoint BUY replacement time");
    }
    static std::pair<Integer, Integer> distribution(const Histogram& values, const Integer& held,
                                                    std::int64_t n, std::int64_t tail) {
        Integer sum, median_twice;
        std::int64_t seen = 0;
        const auto take = [&](const Integer& value, std::int64_t count) {
            if (count == 0) return;
            for (const auto rank : {(n - 1) / 2, n / 2})
                if (seen <= rank && rank < seen + count) median_twice += value;
            sum += value * Integer(count); seen += count;
        };
        // Merge the still-active run with the ordered distribution, without copying it.
        bool tail_taken = false;
        for (const auto& [value, count] : values) {
            if (!tail_taken && held <= value) { take(held, tail); tail_taken = true; }
            take(value, count);
        }
        if (!tail_taken) take(held, tail);
        require(seen == n, "balance minute distribution is incomplete");
        return {sum, median_twice};
    }
    J report(const Metrics& m, const Integer& initial, std::int64_t until) const {
        const auto limit = std::clamp(until, begin, end);
        require(limit >= run_start, "balance history ends before last observation");
        const auto n = (limit - begin) / minute_ms;
        const auto tail = (limit - run_start) / minute_ms;
        const auto [sum, median_twice] = distribution(weights, held_spent, n, tail);
        const auto [committed_sum, committed_twice] =
            distribution(committed_weights, held_spent + last_quote_used, n, tail);
        const auto rp = realized_net(m), scaled = rp * Integer(30 * 1440);
        const auto& unit = m.scale->denominator();
        const auto ratio = [](const Integer& a, const Integer& b) -> J {
            return b.sign() > 0 ? J(a.fraction(b)) : J(nullptr);
        };
        const auto spent_peak = m.peak_spent;
        const auto nominal = [&](const Integer& amount) { return m.scale->render(amount); };
        return {{"start_ms", begin}, {"end_ms", limit}, {"minutes", n}, {"rp_total", nominal(rp)},
            {"rp_30d", ratio(scaled, Integer(n) * unit)}, {"spent_max", nominal(spent_peak)},
            {"spent_mean", ratio(sum, Integer(n) * unit)},
            {"spent_median", n ? J(median_twice.fraction(Integer(2) * unit)) : J(nullptr)},
            {"rp_30d_over_peak_pct", ratio(scaled * Integer(100), Integer(n) * spent_peak)},
            {"rp_30d_over_mean_pct", ratio(scaled * Integer(100), sum)},
            {"rp_30d_over_median_pct", ratio(scaled * Integer(200), Integer(n) * median_twice)},
            {"committed_max", nominal(committed_peak)},
            {"committed_mean", ratio(committed_sum, Integer(n) * unit)},
            {"committed_median", n ? J(committed_twice.fraction(Integer(2) * unit)) : J(nullptr)},
            {"rp_30d_over_committed_peak_pct", ratio(scaled * Integer(100), Integer(n) * committed_peak)},
            {"rp_30d_over_committed_mean_pct", ratio(scaled * Integer(100), committed_sum)},
            {"rp_30d_over_committed_median_pct", ratio(scaled * Integer(200), Integer(n) * committed_twice)},
            {"capital", nominal(initial)}, {"equity", nominal(m.pnl())}, {"spent", nominal(m.spent)},
            {"quote_total", nominal(initial + m.cash_basis)}, {"quote_used", nominal(last_quote_used)},
            {"quote_free", nominal(initial + m.cash_basis - last_quote_used)}, {"base_cost_total", nominal(m.value)},
            {"base_cost_free", nominal(last_base_free)}, {"base_cost_used", nominal(m.value - last_base_free)}};
    }
};
