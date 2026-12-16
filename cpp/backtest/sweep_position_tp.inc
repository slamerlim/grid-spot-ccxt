// Research-only individual TP cap. A basket owns one SELL throughout its life.
enum class PositionTp { Ordinary, Always, SecondBuy, Age, Either, Both };
PositionTp position_tp = PositionTp::Ordinary;
std::string position_tp_name;
Rational position_tp_factor;
static constexpr std::int64_t position_tp_age = 14 * 1440 * minute_ms;
bool portfolio_phases = false;
J phase_fills;

void configure_position_tp(const J& row, bool admitted) {
    if (!row.contains("position_tp_v1")) return;
    require(admitted && row.contains("rank_exit_v1") && row.at("position_tp_v1").is_string(),
            "position TP requires the observed LIMIT selection study");
    position_tp_name = row.at("position_tp_v1").get<std::string>();
    if (position_tp_name == "always") position_tp = PositionTp::Always;
    else if (position_tp_name == "second_buy") position_tp = PositionTp::SecondBuy;
    else if (position_tp_name == "age14") position_tp = PositionTp::Age;
    else if (position_tp_name == "either") position_tp = PositionTp::Either;
    else if (position_tp_name == "both") position_tp = PositionTp::Both;
    else throw Error("unknown position TP condition");
    position_tp_factor = tp_factor - Rational(".01");
    require(position_tp_factor >= Rational("1.01"), "invalid reduced position TP");
}
bool position_tp_uses_age() const {
    return position_tp == PositionTp::Age || position_tp == PositionTp::Either || position_tp == PositionTp::Both;
}
bool lower_position_tp(const Pair& p, std::int64_t now) const {
    const bool aged = now - p.entry_ms >= position_tp_age;
    switch (position_tp) {
    case PositionTp::Ordinary: return false;
    case PositionTp::Always: return true;
    case PositionTp::SecondBuy: return p.tp_has_addition;
    case PositionTp::Age: return aged;
    case PositionTp::Either: return aged || p.tp_has_addition;
    case PositionTp::Both: return aged && p.tp_has_addition;
    }
    throw Error("invalid position TP mode");
}
void cap_position_sell(Pair& p, const Source& source) {
    const auto cap = source.rules.round(source.money_scale.decode(p.metrics.spent) /
                                        p.exact_quantity() * position_tp_factor, true);
    if (cap < p.sell && p.quantity >= source.rules.minimum_lots &&
        source.money_scale.encode(cap * source.rules.amount_tick) * p.quantity >= source.minimum_cost_units)
        p.sell = cap;
}
void review_position_age(Pair& p, const Source& source, const Integer& mark,
                         std::int64_t previous, std::int64_t now) {
    if (!p.quantity.sign() || previous - p.entry_ms >= position_tp_age ||
        now - p.entry_ms < position_tp_age || !lower_position_tp(p, now)) return;
    const auto prior = p.sell;
    cap_position_sell(p, source);
    if (p.sell < prior) {
        p.sell_bits = source.order_cutoff(p.sell, false);
        accept_individual_sell(p, source, mark, now);
    }
}
