// Per-venue integral of actual open purchase cost. Time is half-open in UTC.
// An execution at a month boundary belongs to the new month.
struct HoldingClock {
    std::int64_t last = 0;
    Integer spent, purchases, cost_ms;
    void advance(std::int64_t t) {
        require(t >= last, "monthly holding clock regressed");
        if (t != last && spent.sign()) cost_ms += spent * Integer(t - last);
        last = t;
    }
};
std::vector<HoldingClock> holding_clocks;
J holding_months = J::array();
bool record_trade_days = false;
using TradeDayMasks = std::vector<std::array<std::uint32_t, 2>>;
std::map<std::int64_t, TradeDayMasks> trade_days;

J trade_days_report() const {
    J result = J::array();
    for (const auto& [month, masks] : trade_days)
        result.push_back(J::array({month, masks}));
    return result;
}

void restore_trade_days(const J& rows) {
    require(rows.is_array(), "invalid trade day checkpoint");
    trade_days.clear();
    for (const auto& row : rows) {
        require(row.size() == 2 && row[1].is_array() && row[1].size() == venues.size(),
                "invalid trade day scopes");
        const auto month = row[0].get<std::int64_t>();
        require(month == month_boundary(month, false) && month >= month_boundary(chart_origin, false) &&
                month < performance_window_end && (trade_days.empty() || trade_days.rbegin()->first < month),
                "invalid trade day month");
        const auto days = (month_boundary(month, true) - month) / (1440 * minute_ms);
        auto& masks = trade_days[month];
        for (const auto& pair : row[1]) {
            require(pair.is_array() && pair.size() == 2, "invalid trade day sides");
            for (const auto& value : pair)
                require(value.is_number_unsigned() && value.get<std::uint64_t>() < (std::uint64_t{1} << days),
                        "invalid UTC day mask");
            masks.push_back(pair.get<std::array<std::uint32_t, 2>>());
        }
    }
}

void holding_fill(std::size_t venue, std::int64_t t, const Integer& change, bool buy) {
    if (record_trade_days) {
        const auto month = month_boundary(t, false);
        const auto day = (t - month) / (1440 * minute_ms);
        auto& masks = trade_days.try_emplace(month, venues.size()).first->second;
        masks[venue][buy ? 0 : 1] |= std::uint32_t{1} << day;
    }
    auto& clock = holding_clocks[venue];
    clock.advance(t);
    clock.spent += change;
    if (buy) clock.purchases += change;
    require(clock.spent.sign() >= 0, "negative open holding principal");
}
void close_holding_month(std::int64_t edge) {
    J scopes = J::array();
    for (std::size_t i = 0; i < holding_clocks.size(); ++i) {
        auto& c = holding_clocks[i];
        c.advance(edge);
        require(c.spent == venues[i].spent, "monthly holding disagrees with open cost");
        const auto& scale = *venues[i].scale;
        scopes.push_back(J::array({scale.render(c.purchases), scale.render(c.cost_ms), scale.render(c.spent)}));
        c.purchases = Integer(); c.cost_ms = Integer();
    }
    holding_months.push_back(J::array({edge, std::move(scopes)}));
}
J holding_checkpoint() const {
    J clocks = J::array();
    for (const auto& c : holding_clocks)
        clocks.push_back(J::array({c.last, c.spent.str(), c.purchases.str(), c.cost_ms.str()}));
    return {{"months", holding_months}, {"clocks", std::move(clocks)}};
}
void restore_holding(const J& state) {
    holding_months = state.at("months");
    const auto& clocks = state.at("clocks");
    require(clocks.size() == holding_clocks.size() && holding_months.is_array(), "monthly holding checkpoint shape");
    auto edge = chart_origin;
    for (const auto& m : holding_months) {
        require(m.size() == 2 && m[0] == month_boundary(edge, true) && m[1].size() == clocks.size(),
                "monthly holding checkpoint calendar");
        edge = m[0].get<std::int64_t>();
    }
    for (std::size_t i = 0; i < clocks.size(); ++i) {
        const auto& a = clocks[i]; auto& c = holding_clocks[i];
        require(a.size() == 4, "monthly holding checkpoint clock");
        c.last = a[0]; c.spent = Integer(a[1].get<std::string>()); c.purchases = Integer(a[2].get<std::string>());
        c.cost_ms = Integer(a[3].get<std::string>());
        require(c.last >= edge && c.last <= performance_window_end && c.spent.sign() >= 0 &&
                c.purchases.sign() >= 0 && c.cost_ms.sign() >= 0, "invalid monthly holding checkpoint values");
    }
}
