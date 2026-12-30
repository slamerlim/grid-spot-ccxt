// Retain integer quanta until publication. Exact values outside MessagePack's
// signed machine range use canonical decimal text.
J pair_month_units(const Integer& value) {
    __int128 native = 0;
    if (value.native_value(native) && native >= std::numeric_limits<std::int64_t>::min() &&
        native <= std::numeric_limits<std::int64_t>::max())
        return static_cast<std::int64_t>(native);
    return value.str();
}

Integer read_pair_month_units(const J& value) {
    if (value.is_string()) return Integer(value.get<std::string>());
    require(value.is_number_integer(), "invalid pair-month quanta");
    if (value.is_number_unsigned())
        require(value.get<std::uint64_t>() <= static_cast<std::uint64_t>(std::numeric_limits<std::int64_t>::max()),
                "pair-month quanta exceed signed compact range");
    return Integer(value.get<std::int64_t>());
}

// Indices also define the positional decision columns emitted in the result.
enum class PairDecision : std::size_t {
    AllowedMilliseconds, Admitted, Cancelled, NoFeatures, OtherVenue, InvalidLadder,
    OutsideTop, CycleRefused, LimitRefused, Count
};
using PairDecisions = std::array<std::uint64_t, static_cast<std::size_t>(PairDecision::Count)>;

struct PairMonthRow {
    unsigned ordinal = 0;
    Integer profit, rp, pnl, fees, peak, spent, quantity, value;
    std::int64_t last_ms = -1;
    std::uint64_t buys = 0, sells = 0;
    PairDecisions decisions{};

    J report(bool overall, bool selected) const {
        return J::array({overall ? J(nullptr) : J(ordinal), pair_month_units(profit), pair_month_units(rp),
            pair_month_units(pnl), pair_month_units(fees), pair_month_units(peak), pair_month_units(spent),
            pair_month_units(quantity), pair_month_units(value), last_ms < 0 ? J(nullptr) : J(last_ms),
            buys, sells, selected ? J(decisions) : J(nullptr)});
    }

    static PairMonthRow restore(const J& row, bool selected) {
        require(row.is_array() && row.size() == 13 && (selected != row.at(12).is_null()),
                "invalid pair-month checkpoint record");
        PairMonthRow value;
        value.ordinal = row.at(0);
        const std::array<Integer*, 8> amounts{&value.profit, &value.rp, &value.pnl, &value.fees,
            &value.peak, &value.spent, &value.quantity, &value.value};
        for (std::size_t i = 0; i < amounts.size(); ++i)
            *amounts[i] = read_pair_month_units(row.at(i + 1));
        value.last_ms = row.at(9).is_null() ? -1 : row.at(9).get<std::int64_t>();
        value.buys = row.at(10);
        value.sells = row.at(11);
        if (selected) value.decisions = row.at(12).get<PairDecisions>();
        require(value.profit.sign() >= 0 && value.rp <= value.profit && value.fees.sign() >= 0 &&
                value.peak >= value.spent && value.spent.sign() >= 0 && value.quantity.sign() >= 0 &&
                value.value.sign() >= 0 && value.last_ms >= -1, "invalid pair-month checkpoint accounting");
        return value;
    }

    void add_period(const PairMonthRow& row) {
        profit += row.profit;
        rp += row.rp;
        peak = std::max(peak, row.peak);
        for (std::size_t i = 0; i < decisions.size(); ++i) decisions[i] += row.decisions[i];
    }
};

struct PairMonthState {
    Integer pnl_base, fee_base, profit, rp, spent_peak;
    std::uint64_t buy_base = 0, sell_base = 0;
    std::int64_t allowed_since = -1;
    PairDecisions decisions{};
    std::vector<PairMonthRow> months;

    void count(PairDecision reason) { ++decisions[static_cast<std::size_t>(reason)]; }

    void eligibility(bool allowed, bool cancel_order, std::int64_t timestamp) {
        require(allowed == (allowed_since < 0), "pair selection eligibility clock mismatch");
        if (allowed) {
            allowed_since = timestamp;
            count(PairDecision::Admitted);
        } else {
            accrue_allowed(timestamp);
            allowed_since = -1;
            if (cancel_order) count(PairDecision::Cancelled);
        }
    }

    PairMonthRow ending(const Pair& pair, unsigned ordinal, std::int64_t end) const {
        const auto& m = pair.metrics;
        auto durations = decisions;
        if (allowed_since >= 0) {
            require(end >= allowed_since, "pair-month eligibility goes beyond report boundary");
            durations[0] += static_cast<std::uint64_t>(end - allowed_since);
        }
        return {ordinal, profit, rp, m.pnl() - pnl_base, m.fees - fee_base, spent_peak, m.spent,
            (pair.residue() ? pair.source->quantity_scale.encode(
                pair.exact_quantity() + pair.units->remainder * pair.source->rules.amount_tick)
                : pair.quantity * pair.source->quantity_coefficient), m.value, pair.last_bits ? pair.last_ms : -1,
            m.buys - buy_base, m.sells - sell_base, durations};
    }

    static bool active(const PairMonthRow& row, std::int64_t start) {
        return row.last_ms >= start || row.peak.sign() > 0 || row.buys || row.sells ||
               std::any_of(row.decisions.begin(), row.decisions.end(), [](auto n) { return n != 0; });
    }

    void advance(const Pair& pair, unsigned ordinal, std::int64_t start, std::int64_t end) {
        auto row = ending(pair, ordinal, end);
        pnl_base += row.pnl; fee_base = pair.metrics.fees;
        buy_base = pair.metrics.buys; sell_base = pair.metrics.sells;
        if (active(row, start)) months.push_back(std::move(row));
        profit = Integer(); rp = Integer(); spent_peak = pair.metrics.spent;
        decisions.fill(0);
        if (allowed_since >= 0) allowed_since = end;
    }

    J report(const Pair& pair, std::size_t index, bool selected, unsigned ordinal, std::int64_t start,
             std::int64_t end) const {
        J rows = J::array();
        const auto last = ending(pair, ordinal, end);
        auto total = last;
        for (const auto& row : months) {
            total.add_period(row);
            rows.push_back(row.report(false, selected));
        }
        if (start < end && active(last, start)) rows.push_back(last.report(false, selected));
        const auto& m = pair.metrics;
        total.pnl = m.pnl(); total.fees = m.fees; total.buys = m.buys; total.sells = m.sells;
        return J::array({index, pair_month_units(pair.source->money_scale.denominator()),
            pair_month_units(pair.source->quantity_scale.denominator()), total.report(true, selected),
            std::move(rows)});
    }

    J save(bool selected) const {
        J completed = J::array();
        for (const auto& row : months) completed.push_back(row.report(false, selected));
        return J::array({pair_month_units(pnl_base), pair_month_units(fee_base), pair_month_units(profit),
            pair_month_units(rp), pair_month_units(spent_peak), buy_base, sell_base, allowed_since,
            decisions, std::move(completed)});
    }

    void restore(const J& row, const Pair& pair, bool selected, unsigned ordinal, std::int64_t start) {
        require(row.is_array() && row.size() == 10 && row.at(9).is_array() && row.at(9).size() <= ordinal,
                "invalid pair-month checkpoint state");
        pnl_base = read_pair_month_units(row.at(0));
        fee_base = read_pair_month_units(row.at(1));
        profit = read_pair_month_units(row.at(2));
        rp = read_pair_month_units(row.at(3));
        spent_peak = read_pair_month_units(row.at(4));
        buy_base = row.at(5);
        sell_base = row.at(6);
        allowed_since = row.at(7);
        decisions = row.at(8).get<PairDecisions>();
        require(fee_base.sign() >= 0 && fee_base <= pair.metrics.fees && profit.sign() >= 0 && rp <= profit &&
                spent_peak >= pair.metrics.spent && buy_base <= pair.metrics.buys && sell_base <= pair.metrics.sells &&
                allowed_since >= -1 && (allowed_since < 0 || (selected && allowed_since >= start)),
                "invalid active pair-month checkpoint accounting");
        months.clear();
        Integer pnl, fees;
        std::uint64_t buys = 0, sells = 0;
        for (const auto& entry : row.at(9)) {
            auto value = PairMonthRow::restore(entry, selected);
            require(value.ordinal < ordinal && (months.empty() || months.back().ordinal < value.ordinal) &&
                    value.last_ms < start, "invalid pair-month checkpoint calendar");
            pnl += value.pnl; fees += value.fees; buys += value.buys; sells += value.sells;
            months.push_back(std::move(value));
        }
        require(pnl == pnl_base && fees == fee_base && buys == buy_base && sells == sell_base,
                "pair-month checkpoint totals differ from saved bases");
    }

private:
    void accrue_allowed(std::int64_t timestamp) {
        require(timestamp >= allowed_since, "pair selection eligibility time moved backwards");
        decisions[0] += static_cast<std::uint64_t>(timestamp - allowed_since);
    }
};

struct ExposureShare {
    Integer numerator, denominator{1};

    bool complete() const { return numerator == denominator; }

    void observe(const Integer& amount, const Integer& total) {
        if (complete() || !total.sign()) return;
        require(amount.sign() > 0 && amount <= total, "invalid concentration measurement");
        if (amount * denominator > numerator * total) {
            numerator = amount;
            denominator = total;
        }
    }

    J save() const { return J::array({pair_month_units(numerator), pair_month_units(denominator)}); }

    void restore(const J& row) {
        require(row.is_array() && row.size() == 2, "invalid concentration checkpoint state");
        numerator = read_pair_month_units(row.at(0));
        denominator = read_pair_month_units(row.at(1));
        require(numerator.sign() >= 0 && denominator.sign() > 0 && numerator <= denominator,
                "invalid concentration checkpoint share");
    }

    std::string report() const { return numerator.fraction(denominator); }
};

struct WindowExposure {
    std::vector<Integer> assets;
    std::set<std::pair<Integer, std::size_t>> ranked;
    Integer spent_ms, observed_spent;
    std::int64_t observed_at = 0;
    std::size_t peak_positions = 0;
    ExposureShare asset_share;

    void change(std::size_t asset, const Integer& delta) {
        auto& cost = assets[asset];
        if (!cost.sign()) {
            require(delta.sign() > 0, "exposure decreased below zero");
            cost = delta;
            ranked.emplace(cost, asset);
            return;
        }
        auto node = ranked.extract({cost, asset});
        require(!node.empty(), "missing ranked exposure before a fill");
        cost += delta;
        require(cost.sign() >= 0, "exposure decreased below zero");
        if (cost.sign() > 0) {
            node.value().first = cost;
            ranked.insert(std::move(node));
        }
    }

    void observe(const Metrics& metrics, std::int64_t timestamp, std::size_t positions) {
        require(timestamp >= observed_at, "exposure clock moved backwards");
        spent_ms += observed_spent * Integer(timestamp - observed_at);
        observed_spent = metrics.spent;
        observed_at = timestamp;
        peak_positions = std::max(peak_positions, positions);
        if (!asset_share.complete()) {
            require((metrics.spent.sign() > 0) == !ranked.empty(), "ranked exposure does not match inventory");
            if (!ranked.empty()) asset_share.observe(ranked.rbegin()->first, metrics.spent);
            if (asset_share.complete()) ranked.clear();
        }
    }

    J save() const {
        return J::array({observed_at, pair_month_units(spent_ms), peak_positions, asset_share.save()});
    }

    void restore(const J& row, const Metrics& metrics, std::int64_t first, std::int64_t end) {
        require(row.is_array() && row.size() == 4, "invalid exposure checkpoint state");
        observed_at = row.at(0);
        spent_ms = read_pair_month_units(row.at(1));
        peak_positions = row.at(2);
        asset_share.restore(row.at(3));
        for (auto& cost : assets) cost = Integer();
        ranked.clear();
        observed_spent = metrics.spent;
        require(observed_at >= first && observed_at <= end && spent_ms.sign() >= 0,
                "invalid exposure checkpoint time or integral");
    }

    J report(const Metrics& metrics, std::int64_t end) const {
        require(end >= observed_at && observed_spent == metrics.spent, "incomplete final exposure observation");
        const auto integral = spent_ms + observed_spent * Integer(end - observed_at);
        return {{"inventory_cost_minutes", integral.fraction(metrics.scale->denominator() * Integer(minute_ms))},
            {"peak_asset_cost_share", asset_share.report()}, {"peak_open_positions", peak_positions},
            {"end_open_positions", 0}, {"end_oldest_open_ms", nullptr}, {"end_draining_spent", "0/1"},
            {"end_oldest_draining_ms", nullptr}};
    }
};
