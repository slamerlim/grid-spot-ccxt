// Optional offline study of positions whose market loses its hourly selection.
unsigned rank_tp_points = 0;
enum class RankTrigger : unsigned { AnyDeparture, ConfirmedAtDeparture, FirstConfirmedOutside };
RankTrigger rank_trigger = RankTrigger::AnyDeparture;
bool rank_audit = false;
enum class GracePolicy : unsigned { Cancel, Ranked, MissingAlso };
GracePolicy rank_grace_policy = GracePolicy::Cancel;
Rational rank_tp_factor;
std::set<std::pair<std::int64_t, std::size_t>> rank_deadlines;
std::uint64_t rank_offers = 0, missing_offers = 0, rank_buy_fills = 0, reduced_closures = 0;

bool rank_exit_enabled() const { return rank_tp_points || rank_grace_policy != GracePolicy::Cancel; }

J rank_terms() const {
    const char* buy = rank_grace_policy == GracePolicy::Ranked ? "ranked" :
        rank_grace_policy == GracePolicy::MissingAlso ? "ranked_or_missing" : "cancel";
    J terms = {{"lower_tp_points", rank_tp_points}, {"resting_buy", buy}};
    if (rank_audit) terms["trigger"] = rank_trigger == RankTrigger::AnyDeparture ? "any_departure" :
        rank_trigger == RankTrigger::ConfirmedAtDeparture ? "confirmed_at_departure" : "first_confirmed_outside";
    return terms;
}
J rank_counts() const {
    return {{"offers", rank_offers}, {"missing_offers", missing_offers},
        {"retained_buy_fills", rank_buy_fills}, {"reduced_tp_closures", reduced_closures}};
}
void configure_rank_exit(const J& row, bool study) {
    if (!row.contains("rank_exit_v1")) return;
    const auto& r = row.at("rank_exit_v1");
    require(study && row.contains("portfolio_selection_v1") &&
        row.at("portfolio_selection_v1").value("weight", std::string()) == "fixed" &&
        (r.size() == 2 || (r.size() == 3 && r.contains("trigger"))) && r.contains("lower_tp_points") && r.at("lower_tp_points").is_number_unsigned() &&
        r.at("lower_tp_points") <= 2 && r.contains("resting_buy"), "invalid rank exit policy");
    rank_tp_points = r.at("lower_tp_points").get<unsigned>();
    if (r.contains("trigger")) {
        rank_audit = true;
        require(rank_tp_points > 0, "rank trigger requires a reduced TP");
        if (r.at("trigger") == "confirmed_at_departure") rank_trigger = RankTrigger::ConfirmedAtDeparture;
        else if (r.at("trigger") == "first_confirmed_outside") rank_trigger = RankTrigger::FirstConfirmedOutside;
        else require(r.at("trigger") == "any_departure", "unknown rank SELL trigger");
    }
    if (r.at("resting_buy") == "ranked") rank_grace_policy = GracePolicy::Ranked;
    else if (r.at("resting_buy") == "ranked_or_missing") rank_grace_policy = GracePolicy::MissingAlso;
    else require(r.at("resting_buy") == "cancel", "invalid rank BUY grace policy");
    require(rank_exit_enabled() && tp - Rational(rank_tp_points) / Rational(100) >= Rational(".01"),
        "invalid reduced rank TP");
    rank_tp_factor = Rational(1) + tp - Rational(rank_tp_points) / Rational(100);
}

void end_rank_grace(Pair& p) {
    if (!p.rank_grace_until) return;
    rank_deadlines.erase({p.rank_grace_until, static_cast<std::size_t>(&p - pairs.data())});
    p.rank_grace_until = 0;
    p.balance_order_dirty = true;
}

// The fast ranking can stop before visiting a candidate. Check a departing
// holder directly so unavailable risk data never masquerades as a rank loss.
PairDecision rank_loss_reason(std::size_t i, PairDecision reason, const SelectionHour* shared,
                             std::int64_t hour, unsigned flags) {
    if (reason != PairDecision::OutsideTop) return reason;
    const auto& state = allocations[i];
    const auto f = shared ? shared->observations[i].feature : selection_features->lookup(state.feature, hour);
    if ((f.flags & flags) != flags || !f.E || !f.P) return PairDecision::NoFeatures;
    const auto& source = *pairs[i].source;
    const auto raw = Float32Price{f.anchor_bits}.exact();
    const auto anchor = selection_control ? raw : source.rules.round(raw);
    if (anchor.sign() <= 0 || !cached_ladder(i, f.anchor_bits, anchor, 0, !selection_control, false).sign())
        return PairDecision::InvalidLadder;
    return PairDecision::OutsideTop;
}
void rank_event(const Pair& p, std::int64_t now, const char* action, J detail = nullptr) {
    require(pending_series.size() < 1000000, "rank event block exceeds bound");
    pending_series.push_back({{"kind", "rank_sell_v1"}, {"config_id", id}, {"source_id", p.source->id},
        {"entry_ms", p.entry_ms}, {"timestamp_ms", now}, {"event", action}, {"detail", std::move(detail)}});
}

void review_waiting_rank(Pair& p, std::size_t i, bool selected, std::int64_t now,
                         PairDecision reason, const SelectionHour* shared, std::int64_t hour, unsigned flags) {
    if (selected) {
        p.rank_target = RankTarget::Ordinary;
        rank_event(p, now, "returned");
    } else if (rank_loss_reason(i, reason, shared, hour, flags) == PairDecision::OutsideTop) {
        p.rank_target = RankTarget::Pending;
        rank_event(p, now, "confirmed");
    }
}

void rank_departure(std::size_t i, std::int64_t now, PairDecision reason,
                    const SelectionHour* shared, std::int64_t hour, unsigned flags) {
    auto& p = pairs[i];
    if (!p.quantity.sign() || pair_exit_blocks_buy(p, p.source->venue_index)) return;
    if (rank_audit) reason = rank_loss_reason(i, reason, shared, hour, flags);
    if (rank_tp_points && p.rank_target == RankTarget::Ordinary) {
        if (rank_audit) {
            p.rank_observed = true;
            rank_event(p, now, "departure", static_cast<unsigned>(reason));
        }
        if (rank_trigger == RankTrigger::AnyDeparture || reason == PairDecision::OutsideTop) {
            p.rank_target = RankTarget::Pending;
            if (rank_audit) rank_event(p, now, "armed", static_cast<unsigned>(reason));
        } else if (rank_trigger == RankTrigger::FirstConfirmedOutside && reason == PairDecision::NoFeatures) {
            p.rank_target = RankTarget::AwaitingConfirmation;
        }
    }
    if (rank_grace_policy == GracePolicy::Cancel || p.additions_expired || !p.buy_bits ||
        !purchase_permitted(p, now) || !selection_level_fits(p, *p.source, p.buy)) return;
    // Only an accepted order can survive the review.
    if (balance_enabled && !pair_reserves[i].sign()) return;
    if (!rank_audit) reason = rank_loss_reason(i, reason, shared, hour, flags);
    if (reason != PairDecision::OutsideTop &&
        !(reason == PairDecision::NoFeatures && rank_grace_policy == GracePolicy::MissingAlso)) return;
    require(now <= std::numeric_limits<std::int64_t>::max() - 60 * minute_ms, "rank grace time overflow");
    p.rank_grace_until = now + 60 * minute_ms;
    rank_deadlines.emplace(p.rank_grace_until, i);
    ++rank_offers;
    if (reason == PairDecision::NoFeatures) ++missing_offers;
}
Rational rank_sell_price(Pair& p, const Source& source, const Rational& ordinary) const {
    const auto target = source.rules.round(source.money_scale.decode(p.metrics.spent) /
        p.exact_quantity() * rank_tp_factor, true);
    const auto unit_cost = source.money_scale.encode(target * source.rules.amount_tick);
    p.rank_reduced_sell = target < ordinary && p.quantity >= source.rules.minimum_lots &&
        unit_cost * p.quantity >= source.minimum_cost_units;
    return p.rank_reduced_sell ? target : ordinary;
}
void apply_pending_rank_sell(Pair& p, const Source& source, const Integer& mark, std::int64_t now) {
    // The resting SELL already saw this actual quote. Its replacement starts
    // at the next observation, even if the current quote crossed the new limit.
    p.rank_target = RankTarget::Active;
    const auto revised = rank_sell_price(p, source, p.sell);
    if (!p.rank_reduced_sell) return;
    p.sell = revised;
    p.sell_bits = source.order_cutoff(p.sell, false);
    accept_individual_sell(p, source, mark, now);
    if (rank_audit && p.accepted_sell_lots.sign()) rank_event(p, now, "replacement", number(p.sell));
}
