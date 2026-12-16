    // The selection state belongs to each simulated configuration. The
    // feature table and geometric factors are immutable and shared.
    static constexpr std::int64_t selection_hour_ms = 3600000;
    std::int64_t selection_review_ms = selection_hour_ms, selection_offset_ms = 0;
    const peer::Book* peer_book = nullptr;
    bool peer_asset = false, peer_extend = false;
    bool peer_holds(std::size_t i, std::int64_t at) const {
        return peer::held(peer_asset ? peer_book->assets[allocations[i].asset] : peer_book->markets[i], at);
    }
    struct Allocation {
        std::size_t asset = 0, feature = 0;
        bool allowed = false, planned = false, first_buy_confirmed = false, peer_fallback = false;
        unsigned step = 0;
        Rational limit, cost, cycle_limit;
        std::int64_t enabled_ms = -1;
        std::uint32_t E = 0, P = 0;
    };
    const selection::FeatureReader* selection_features = nullptr;
    SelectionLadderCache* selection_ladder_cache = nullptr;
    const std::array<std::vector<Rational>, 10>* selection_factors = nullptr;
    std::vector<Allocation> allocations;
    std::vector<std::string> selection_assets;
    unsigned selection_k = 0, first_buy_confirm_reviews = 1;
    bool one_per_venue = false;
    bool selection_optimizations = true, selection_profile = false, selection_decision_trace = false;
    std::string selection_score, selection_weight;
    std::int64_t selection_epoch = -1, selection_observed = 0;
    std::uint64_t selection_updates = 0, selection_rotations = 0, selection_refusals = 0;
    std::size_t selection_peak_positions = 0;
    std::vector<std::uint64_t> selection_open_pairs;
    Integer observed_cost, observed_draining, peak_draining, cost_ms, draining_ms;
    Rational selection_peak_ladders, selection_peak_limits, peak_asset_share, peak_venue_share;
    double selection_update_seconds = 0, selection_ladder_seconds = 0, selection_exposure_seconds = 0;
    double selection_lock_seconds = 0;
    std::uint64_t selection_ladder_hits = 0, selection_ladder_misses = 0;

    Allocation& allocation(Pair& pair) {
        return allocations[static_cast<std::size_t>(&pair - pairs.data())];
    }
    const Allocation& allocation(const Pair& pair) const {
        return allocations[static_cast<std::size_t>(&pair - pairs.data())];
    }
    void mark_selection_position(const Pair& pair, bool opened) {
        if (!selection_k || !selection_optimizations) return;
        const auto i = static_cast<std::size_t>(&pair - pairs.data());
        const auto mask = std::uint64_t{1} << (i % 64);
        if (opened) selection_open_pairs[i / 64] |= mask;
        else selection_open_pairs[i / 64] &= ~mask;
    }
    template<class Visit> void visit_selection_positions(Visit&& visit) const {
        if (!selection_optimizations) {
            for (std::size_t i = 0; i < pairs.size(); ++i) if (pairs[i].quantity.sign()) visit(i);
            return;
        }
        for (std::size_t word = 0; word < selection_open_pairs.size(); ++word) {
            auto remaining = selection_open_pairs[word];
            while (remaining) {
                visit(word * 64 + static_cast<std::size_t>(std::countr_zero(remaining)));
                remaining &= remaining - 1;
            }
        }
    }
    unsigned selected_cycle_step(const Pair& pair) const {
        return selection_k ? allocation(pair).step : 0;
    }
    bool selection_buy_allowed(const Pair& pair) const {
        const auto& state = allocation(pair);
        return state.allowed && (first_buy_confirm_reviews == 1 || state.first_buy_confirmed || pair.quantity.sign());
    }
    bool purchase_permitted(const Pair& pair, std::int64_t timestamp) const {
        // Cooldown only prevents new placements. Deeper limits accepted
        // before a fill remain executable while the book is replenishing.
        if (strict_grid && !pair.posted_bits && (timestamp < pair.buy_not_before || pair.buy_bits)) return false;
        if (pair.deferred_buy_ms) return false;
        if (selection_k && !selection_buy_allowed(pair) && pair.rank_grace_until <= timestamp) return false;
        if (!selection_control || !pair.quantity.sign()) return true;
        if (!pair.coin_tp && pair.entry_ms / minute_ms - pair.source->first_ms / minute_ms < 30 * 1440)
            return false;
        return !pair.third_buy_ms || (third_buy_pause_days > 0 &&
            timestamp / minute_ms - pair.third_buy_ms / minute_ms >= third_buy_pause_days * 1440);
    }
    Integer buy_commitment(const Source& source, const Rational& price) const {
        const auto unit = source.money_scale.encode(price * source.rules.amount_tick);
        const auto cost = unit * source.rules.minimum(unit, source.minimum_cost_units);
        return cost + cost / Integer(500);
    }
    const std::vector<Rational>& selection_levels(unsigned candidate_step) const {
        return candidate_step ? selection_factors->at(candidate_step - 1) : *factors;
    }
    Rational full_ladder(const Source& source, const Rational& anchor, unsigned candidate_step, bool seed,
                         bool initial) const {
        auto preceding = anchor;
        const auto floor = anchor * floor_factor;
        const auto& levels = selection_levels(candidate_step);
        const auto step_index = candidate_step ? candidate_step * 2 - 1 : grid_index;
        const auto* prepared = selection_optimizations ? source.grid_products.at(step_index) : nullptr;
        Integer cost;
        if (seed) cost += buy_commitment(source, anchor);
        bool first = true;
        for (unsigned level = 1; level < levels.size(); ++level) {
            const auto price = prepared ? prepared->at(level)(anchor) : source.rules.round(anchor * levels[level]);
            if (price.sign() <= 0 || price < floor) break;
            if (price >= preceding) continue;
            auto amount = buy_commitment(source, price);
            if (first && selection_control && initial && level == 1) {
                const auto deep = source.rules.round(anchor * stale_first_factor);
                if (deep >= floor && deep < price) {
                    const auto revised = buy_commitment(source, deep);
                    if (revised > amount) amount = revised;
                }
            }
            cost += amount;
            preceding = price;
            first = false;
        }
        return source.money_scale.decode(cost);
    }
    Rational cached_ladder(std::size_t i, std::uint32_t bits, const Rational& anchor, unsigned candidate_step,
                           bool seed, bool round_up) {
        const auto& pair = pairs[i];
        const bool initial = pair.entry_ms == 0;
        const auto compute = [&] {
            const auto began = selection_profile ? Clock::now() : Clock::time_point{};
            // This anchor may come from a shared clock frame. Rational's
            // arithmetic may materialize a small operand, so use a local copy.
            auto cost = full_ladder(*pair.source, Rational(anchor), candidate_step, seed, initial);
            if (selection_profile) {
                ++selection_ladder_misses;
                selection_ladder_seconds += std::chrono::duration<double>(Clock::now() - began).count();
            }
            return cost;
        };
        if (!grid_cache_enabled || bits == 0) return compute();
        const auto step_index = candidate_step ? candidate_step * 2 - 1 : grid_index;
        const auto key = static_cast<std::uint64_t>(bits) << 32 |
            static_cast<std::uint64_t>(i) << 18 | static_cast<std::uint64_t>((grid_depth_pct - 30U) / 5U) << 15 |
            static_cast<std::uint64_t>(step_index) << 10 |
            static_cast<std::uint64_t>(initial ? stale_entry_depth_quarters : 0U) << 3 |
            (seed ? 4U : 0U) | (initial ? 2U : 0U) | (round_up ? 1U : 0U);
        auto& cache = *selection_ladder_cache;
        // Mix the high price bits with the low market and step bits.
        auto mixed = key ^ (key >> 33);
        mixed *= 0xff51afd7ed558ccdULL;
        mixed ^= mixed >> 33;
        const auto acquire = [&](std::mutex& lock) {
            const auto began = selection_profile ? Clock::now() : Clock::time_point{};
            std::unique_lock guard(lock);
            if (selection_profile) selection_lock_seconds += std::chrono::duration<double>(Clock::now() - began).count();
            return guard;
        };
        if (selection_optimizations) {
            const auto index = mixed % cache.entries.size();
            auto& slot = cache.entries[index];
            const auto guard = acquire(cache.locks[index / SelectionLadderCache::entries_per_stripe]);
            if (slot.key != key) slot = {key, compute()};
            else if (selection_profile) ++selection_ladder_hits;
            return slot.cost;
        }
        auto& slot = cache.entries[mixed % 16384];
        {
            const auto guard = acquire(cache.locks[0]);
            if (slot.key == key) {
                if (selection_profile) ++selection_ladder_hits;
                return slot.cost;
            }
        }
        auto cost = compute();
        {
            const auto guard = acquire(cache.locks[0]);
            slot = {key, cost};
        }
        return cost;
    }
    bool selection_level_fits(const Pair& pair, const Source& source, const Rational& price) const {
        if (!selection_k) return true;
        const auto& state = allocation(pair);
        const auto& spent = pair.metrics.spent;
        return state.planned && source.money_scale.decode(spent + spent / Integer(500) +
            buy_commitment(source, price)) <= state.cycle_limit;
    }
    void trace_selection_event(std::size_t index, std::int64_t timestamp, std::string_view action,
                               std::string_view reason) {
        if (!selection_decision_trace) return;
        const auto& state = allocations[index];
        require(pending_series.size() < 1000000, "selection decision trace block exceeds bound");
        pending_series.push_back(J{{"kind", "selection_decision_v1"}, {"timestamp_ms", timestamp},
            {"source_index", index}, {"source_id", pairs[index].source->id}, {"action", action}, {"reason", reason},
            {"allowed", state.allowed}, {"planned", state.planned}, {"step", state.step},
            {"limit", state.allowed ? J(number(state.limit)) : J(nullptr)},
            {"cost", state.allowed ? J(number(state.cost)) : J(nullptr)},
            {"cycle_limit", state.planned ? J(number(state.cycle_limit)) : J(nullptr)}});
    }
    bool plan_selection_cycle(Pair& pair, const Rational& anchor, bool seed, std::int64_t timestamp,
                              std::uint32_t bits = 0) {
        if (!selection_k) return true;
        auto& state = allocation(pair);
        state.planned = false; state.step = 0;
        if (!selection_buy_allowed(pair) || !state.limit.sign()) return false;
        if (peer_book && !state.peer_fallback && !pair.quantity.sign() &&
                peer_holds(static_cast<std::size_t>(&pair - pairs.data()), timestamp)) return false;
        const unsigned first_step = selection_weight == "fixed" ? 0 : 1;
        const unsigned last_step = selection_weight == "fixed" ? 0 : 10;
        const auto index = static_cast<std::size_t>(&pair - pairs.data());
        for (auto candidate = first_step; candidate <= last_step; ++candidate) {
            auto need = cached_ladder(index, selection_optimizations ? bits : 0, anchor, candidate, seed, seed);
            if (need.sign() > 0 && (selection_weight == "fixed" || need <= state.limit)) {
                state.planned = true; state.step = candidate;
                state.cycle_limit = selection_weight == "fixed" ? std::move(need) : state.limit;
                trace_selection_event(index, timestamp, "cycle", "planned");
                return true;
            }
        }
        ++selection_refusals;
        pair_decision(index, PairDecision::CycleRefused);
        trace_selection_event(index, timestamp, "cycle", "ladder_refused");
        return false;
    }
    void observe_selection(std::int64_t timestamp, bool refresh_concentration) {
        if (!selection_k) return;
        const auto began = selection_profile ? Clock::now() : Clock::time_point{};
        const auto delta = timestamp - selection_observed;
        require(delta >= 0, "selection clock went backwards");
        cost_ms += observed_cost * Integer(delta);
        draining_ms += observed_draining * Integer(delta);
        selection_observed = timestamp;
        observed_cost = total.spent;
        observed_draining = Integer();
        Integer largest_asset, largest_venue;
        selection_peak_positions = std::max(selection_peak_positions, open_positions);
        const bool measure_asset = refresh_concentration && total.spent.sign() > 0 &&
            (!selection_optimizations || peak_asset_share != Rational(1));
        const bool measure_venue = refresh_concentration && total.spent.sign() > 0 &&
            (!selection_optimizations || peak_venue_share != Rational(1));
        visit_selection_positions([&](std::size_t i) {
            const auto& pair = pairs[i];
            if (selection_optimizations && allocations[i].allowed && !measure_asset) return;
            const auto cost = pair.metrics.spent * pair.source->to_total;
            if (!allocations[i].allowed) observed_draining += cost;
            // At most one venue has exposure for any asset.
            if (measure_asset) {
                if (selection_optimizations) largest_asset = std::max(largest_asset, cost);
                else peak_asset_share = max(peak_asset_share, checkpoint_number(cost.fraction(total.spent)));
            }
        });
        if (measure_asset && selection_optimizations)
            peak_asset_share = max(peak_asset_share, checkpoint_number(largest_asset.fraction(total.spent)));
        if (measure_venue) {
            if (selection_optimizations) {
                for (std::size_t i = 0; i < venues.size(); ++i)
                    largest_venue = std::max(largest_venue, venues[i].spent * venue_to_portfolio[i]);
                peak_venue_share = max(peak_venue_share, checkpoint_number(largest_venue.fraction(total.spent)));
            } else for (const auto& scope : venues)
                peak_venue_share = max(peak_venue_share, scope.scale->decode(scope.spent) / total.scale->decode(total.spent));
        }
        if (observed_draining > peak_draining) peak_draining = observed_draining;
        if (selection_profile) selection_exposure_seconds += std::chrono::duration<double>(Clock::now() - began).count();
    }
    void update_selection(std::int64_t timestamp, const SelectionHour* shared) {
        const auto hour = peer::epoch(timestamp, selection_review_ms, selection_offset_ms);
        if (selection_offset_ms && hour < chart_origin) return;
        if (!selection_k || hour == selection_epoch) return;
        // A block may contain hourly and two-hourly books. Across an archive
        // gap the shared frame may be newer than this book's review epoch.
        if (shared && shared->timestamp != hour) shared = nullptr;
        const auto began = selection_profile ? Clock::now() : Clock::time_point{};
        const bool consecutive = selection_epoch >= 0 && hour - selection_epoch == selection_review_ms;
        selection_epoch = hour;
        ++selection_updates;
        const auto absent = pairs.size();
        std::vector<std::size_t> locked(selection_assets.size(), absent);
        std::vector<std::size_t> best(selection_assets.size(), absent);
        struct Candidate {
            std::size_t source;
            double score;
            Rational weight, minimum;
            std::uint32_t E, P;
            std::array<Rational, 10> costs;
        };
        static thread_local std::vector<Candidate> retained_candidates;
        std::vector<Candidate> local_candidates;
        auto& candidates = selection_optimizations ? retained_candidates : local_candidates;
        candidates.clear();
        candidates.reserve(pairs.size());
        std::vector<PairDecision> reasons(pairs.size(), PairDecision::OutsideTop);
        const auto basic = selection::anchor_valid | selection::sigma_valid;
        const auto flags = selection_score == "sigma" ? basic : basic | selection::trend_valid | selection::drawdown_valid;
        const bool fixed = selection_weight == "fixed", square_root = selection_weight == "sqrt";
        std::vector<bool> changed_limit(selection_decision_trace ? pairs.size() : 0);
        visit_selection_positions([&](std::size_t i) {
            auto& owner = locked[allocations[i].asset];
            require(owner == absent, "two venues own inventory for one selected asset");
            owner = i;
        });
        const auto less = [&](const Candidate& a, const Candidate& b) {
            if (a.score != b.score) return a.score > b.score;
            if (a.minimum != b.minimum) return a.minimum < b.minimum;
            return pairs[a.source].source->id < pairs[b.source].source->id;
        };
        // Lower scores cannot displace the K selected assets. Complete the
        // entire equal-score group for the exact cost and venue tie-break.
        const auto* ranked = pairs.size() > 256 && !peer_book && selection_optimizations && shared && !pair_monthly_enabled && !selection_decision_trace
            ? &shared->ranked[selection_score == "sigma" ? 0U : 1U] : nullptr;
        unsigned eligible_venues = 0, winning_venues = 0;
        std::array<unsigned, 32> venue_winners {};
        if (one_per_venue && ranked)
            for (const auto i : *ranked) eligible_venues |= 1U << pairs[i].source->venue_index;
        std::size_t accepted_assets = 0;
        double boundary_score = 0;
        for (std::size_t n = 0; n < (ranked ? ranked->size() : pairs.size()); ++n) {
            const auto i = ranked ? (*ranked)[n] : n;
            if (ranked && accepted_assets >= selection_k && (!one_per_venue || winning_venues == eligible_venues)) {
                const auto& o = shared->observations[i];
                if ((selection_score == "sigma" ? o.feature.sigma7 : o.protected_score) < boundary_score) break;
            }
            const auto& state = allocations[i];
            if (locked[state.asset] != absent && locked[state.asset] != i) {
                reasons[i] = PairDecision::OtherVenue;
                continue;
            }
            const auto* prepared = selection_optimizations && shared ? &shared->observations[i] : nullptr;
            const auto f = prepared ? prepared->feature : selection_features->lookup(state.feature, hour);
            if ((f.flags & flags) != flags || !f.E || !f.P) {
                reasons[i] = PairDecision::NoFeatures;
                continue;
            }
            const auto& pair = pairs[i];
            const auto& source = *pair.source;
            const auto score = selection_score == "sigma" ? f.sigma7 :
                prepared ? prepared->protected_score : selection_protected_score(f);
            auto& chosen = best[state.asset];
            if (chosen != absent && score < candidates[chosen].score) {
                reasons[i] = PairDecision::OtherVenue;
                continue;
            }
            Rational computed_anchor;
            if (!prepared) {
                auto raw = Float32Price{f.anchor_bits}.exact();
                computed_anchor = selection_control ? std::move(raw) : source.rules.round(raw);
            }
            const auto& anchor = prepared ? (selection_control ? prepared->raw_anchor : prepared->rounded_anchor) : computed_anchor;
            if (anchor.sign() <= 0) {
                reasons[i] = PairDecision::InvalidLadder;
                continue;
            }
            const auto weight = static_cast<std::int64_t>(f.E) * f.P;
            Rational denominator_weight;
            if (!fixed || !selection_optimizations)
                denominator_weight = square_root ? Rational(prepared ? prepared->sqrt_weight :
                    selection_sqrt_weight(weight)) / Rational(1000000) : Rational(weight);
            Candidate c{i, score, std::move(denominator_weight), Rational(), f.E, f.P, std::array<Rational, 10>()};
            if (fixed) {
                c.minimum = cached_ladder(i, f.anchor_bits, anchor, 0, !selection_control, false);
            } else for (unsigned s = 1; s <= 10; ++s) {
                auto& cost = c.costs[s - 1];
                cost = cached_ladder(i, f.anchor_bits, anchor, s, !selection_control, false);
                if (cost.sign() && (!c.minimum.sign() || cost < c.minimum)) c.minimum = cost;
            }
            if (!c.minimum.sign()) {
                reasons[i] = PairDecision::InvalidLadder;
                continue;
            }
            if (chosen == absent || less(c, candidates[chosen])) {
                if (one_per_venue && ranked) {
                    if (chosen != absent) {
                        const auto old = pairs[candidates[chosen].source].source->venue_index;
                        if (--venue_winners[old] == 0) winning_venues &= ~(1U << old);
                    }
                    ++venue_winners[source.venue_index];
                    winning_venues |= 1U << source.venue_index;
                }
                // Since at most one candidate per source is appended, the
                // sentinel pairs.size() cannot be a valid candidate index.
                if (chosen != absent) reasons[candidates[chosen].source] = PairDecision::OtherVenue;
                else { ++accepted_assets; boundary_score = score; }
                chosen = candidates.size();
                candidates.push_back(std::move(c));
            } else reasons[i] = PairDecision::OtherVenue;
        }
        best.erase(std::remove(best.begin(), best.end(), absent), best.end());
        std::sort(best.begin(), best.end(), [&](auto a, auto b) { return less(candidates[a], candidates[b]); });
        // Keep the pre-truncation ranking only when overflow replacements are requested.
        std::vector<std::size_t> alternates;
        if (peer_book && peer_extend) alternates = best;
        if (best.size() > selection_k) {
            if (one_per_venue) {
                // Each asset already has exactly one eligible venue. Reserve its venue's
                // best-ranked asset first, then fill the remaining places in global order.
                std::vector<bool> reserved(best.size());
                unsigned represented = 0, seats = 0;
                for (std::size_t n = 0; n < best.size() && seats < selection_k; ++n) {
                    const auto venue = pairs[candidates[best[n]].source].source->venue_index;
                    const auto bit = 1U << venue;
                    if (represented & bit) continue;
                    represented |= bit;
                    reserved[n] = true;
                    ++seats;
                }
                auto remaining = selection_k - seats;
                std::size_t out = 0;
                for (std::size_t n = 0; n < best.size(); ++n) {
                    if (!reserved[n]) {
                        if (!remaining) continue;
                        --remaining;
                    }
                    best[out++] = best[n];
                }
            }
            best.resize(selection_k);
        }
        if (peer_book) {
            std::vector<bool> used(pairs.size());
            for (auto index : best) used[candidates[index].source] = true;
            for (auto& state : allocations) state.peer_fallback = false;
            for (auto& index : best) {
                auto i = candidates[index].source;
                const auto& p = pairs[i];
                if (p.quantity.sign() || (p.started && !p.reseed && p.buy_bits) || !peer_holds(i, timestamp)) continue;
                if (!peer_extend) { index = absent; continue; }
                const auto venue = p.source->venue_index;
                const auto alternate = std::find_if(alternates.begin(), alternates.end(), [&](auto candidate) {
                    auto j = candidates[candidate].source;
                    return !used[j] && !pairs[j].quantity.sign() && pairs[j].source->venue_index == venue &&
                           !peer_holds(j, timestamp);
                });
                if (alternate == alternates.end()) allocations[i].peer_fallback = true;
                else {
                    index = *alternate;
                    used[candidates[index].source] = true;
                }
            }
            best.erase(std::remove(best.begin(), best.end(), absent), best.end());
        }
        Rational scale, limit_sum, ladder_sum;
        if (!fixed || !selection_optimizations) for (const auto index : best) {
            const auto& c = candidates[index];
            scale = max(scale, c.minimum / c.weight);
        }
        std::vector<bool> selected(pairs.size());
        for (const auto index : best) {
            const auto& c = candidates[index];
            auto& state = allocations[c.source];
            state.E = c.E; state.P = c.P;
            auto limit = fixed ? c.minimum : scale * c.weight;
            auto ladder = fixed ? c.minimum : Rational();
            if (!fixed) for (const auto& cost : c.costs) if (cost.sign() && cost <= limit) { ladder = cost; break; }
            if (selection_decision_trace) changed_limit[c.source] = state.limit != limit || state.cost != ladder;
            state.limit = std::move(limit);
            state.cost = std::move(ladder);
            limit_sum = limit_sum + state.limit; ladder_sum = ladder_sum + state.cost;
            selected[c.source] = true;
        }
        selection_peak_limits = max(selection_peak_limits, limit_sum);
        selection_peak_ladders = max(selection_peak_ladders, ladder_sum);
        for (std::size_t i = 0; i < pairs.size(); ++i) {
            auto& state = allocations[i];
            if (!selected[i]) pair_decision(i, reasons[i]);
            auto& held = pairs[i];
            if (held.rank_grace_until && !selected[i]) {
                // A late first quote can move the next UTC review inside an outstanding hour.
                const auto reason = rank_loss_reason(i, reasons[i], shared, hour, flags);
                if (reason != PairDecision::OutsideTop &&
                    !(reason == PairDecision::NoFeatures && rank_grace_policy == GracePolicy::MissingAlso)) {
                    end_rank_grace(held);
                    if (balance_enabled) balance_sync_order(held, *held.source, false);
                }
            }
            if (held.rank_target == RankTarget::AwaitingConfirmation)
                review_waiting_rank(held, i, selected[i], timestamp, reasons[i], shared, hour, flags);
            const bool changed = state.allowed != selected[i];
            // Membership is per exchange/pair. Only adjacent actual reviews count.
            const bool confirmed = first_buy_confirm_reviews == 2 && consecutive && state.allowed && selected[i];
            if (!changed && state.first_buy_confirmed == confirmed) {
                if (selection_decision_trace && changed_limit[i]) trace_selection_event(i, timestamp, "ranking", "allocation_changed");
                continue;
            }
            auto& pair = pairs[i];
            state.first_buy_confirmed = confirmed;
            if (changed) {
                ++selection_rotations;
                pair_selection_change(i, timestamp, selected[i]);
                if (rank_exit_enabled()) {
                    if (selected[i]) end_rank_grace(pair);
                    else rank_departure(i, timestamp, reasons[i], shared, hour, flags);
                }
                state.allowed = selected[i];
                state.enabled_ms = timestamp;
            }
            if (pair.additions_expired && !selection_buy_allowed(pair)) clear_pending_addition(pair);
            if (!pair.quantity.sign() && !selection_buy_allowed(pair)) {
                pair.reseed = true; pair.buy = Rational(); pair.buy_bits = 0;
                state.planned = false; state.step = 0; state.cycle_limit = Rational();
            }
            pair.balance_order_dirty = true;
            if (balance_enabled)
                balance_sync_order(pair, *pair.source, purchase_permitted(pair, timestamp));
            if (!changed) {
                trace_selection_event(i, timestamp, "entry_confirmation", confirmed ? "confirmed" : "reset");
                continue;
            }
            const auto reason = selected[i] ? "top" : reasons[i] == PairDecision::NoFeatures ? "no_features" :
                reasons[i] == PairDecision::OtherVenue ? "other_venue" :
                reasons[i] == PairDecision::InvalidLadder ? "invalid_ladder" : "outside_top";
            trace_selection_event(i, timestamp, "ranking", reason);
        }
        observe_selection(timestamp, false);
        if (selection_profile) selection_update_seconds += std::chrono::duration<double>(Clock::now() - began).count();
    }
    J selection_snapshot() const {
        J rows = J::array();
        for (const auto& state : allocations) {
            J row = J::array({state.allowed, state.planned, state.step, number(state.limit),
                number(state.cost), number(state.cycle_limit), state.enabled_ms, state.E, state.P});
            if (first_buy_confirm_reviews == 2) row.push_back(state.first_buy_confirmed);
            if (peer_book) row.push_back(state.peer_fallback);
            rows.push_back(std::move(row));
        }
        return {{"epoch", selection_epoch}, {"observed", selection_observed}, {"updates", selection_updates},
            {"rotations", selection_rotations}, {"refusals", selection_refusals}, {"rows", std::move(rows)},
            {"peak_positions", selection_peak_positions}, {"cost", observed_cost.str()},
            {"draining", observed_draining.str()}, {"peak_draining", peak_draining.str()},
            {"cost_ms", cost_ms.str()}, {"draining_ms", draining_ms.str()},
            {"peak_ladders", number(selection_peak_ladders)}, {"peak_limits", number(selection_peak_limits)},
            {"peak_asset_share", number(peak_asset_share)}, {"peak_venue_share", number(peak_venue_share)}};
    }
    void restore_selection(const J& j) {
        require(j.at("rows").size() == allocations.size(), "selection checkpoint roster mismatch");
        selection_epoch = j.at("epoch"); selection_observed = j.at("observed");
        selection_updates = j.at("updates"); selection_rotations = j.at("rotations");
        selection_refusals = j.at("refusals"); selection_peak_positions = j.at("peak_positions");
        const auto integer = [&](const char* key) { return Integer(j.at(key).get<std::string>()); };
        observed_cost = integer("cost"); observed_draining = integer("draining");
        cost_ms = integer("cost_ms"); draining_ms = integer("draining_ms"); peak_draining = integer("peak_draining");
        selection_peak_ladders = checkpoint_number(j.at("peak_ladders"));
        selection_peak_limits = checkpoint_number(j.at("peak_limits"));
        peak_asset_share = checkpoint_number(j.at("peak_asset_share"));
        peak_venue_share = checkpoint_number(j.at("peak_venue_share"));
        std::set<std::size_t> owned, enabled;
        Integer draining;
        std::fill(selection_open_pairs.begin(), selection_open_pairs.end(), 0);
        for (std::size_t i = 0; i < allocations.size(); ++i) {
            auto& s = allocations[i];
            const auto& row = j.at("rows").at(i);
            s.allowed = row.at(0); s.planned = row.at(1); s.step = row.at(2);
            s.limit = checkpoint_number(row.at(3)); s.cost = checkpoint_number(row.at(4));
            s.cycle_limit = checkpoint_number(row.at(5)); s.enabled_ms = row.at(6);
            s.E = row.at(7); s.P = row.at(8);
            if (peer_book) s.peer_fallback = row.at(first_buy_confirm_reviews == 2 ? 10U : 9U).get<bool>();
            require((!s.peer_fallback || (peer_extend && s.allowed)) &&
                    row.size() == (first_buy_confirm_reviews == 2 ? 10U : 9U) + (peer_book ? 1U : 0U),
                "selection confirmation checkpoint shape differs");
            if (first_buy_confirm_reviews == 2) {
                s.first_buy_confirmed = row.at(9).get<bool>();
                require(!s.first_buy_confirmed || (s.allowed && selection_updates >= 2),
                    "invalid first BUY confirmation in checkpoint");
            }
            const auto& pair = pairs[i];
            if (pair.quantity.sign()) mark_selection_position(pair, true);
            require(s.step <= 10 && (!s.allowed || enabled.insert(s.asset).second) &&
                (!pair.quantity.sign() || (s.planned && owned.insert(s.asset).second)) &&
                s.enabled_ms <= selection_observed && s.cost <= s.limit &&
                (!pair.buy.sign() || selection_level_fits(pair, *pair.source, pair.buy)),
                "invalid selection allocation checkpoint");
            if (!s.allowed) draining += pair.metrics.spent * pair.source->to_total;
        }
        require(observed_cost == total.spent && observed_draining == draining &&
            enabled.size() <= selection_k && selection_observed >= chart_origin &&
            selection_observed <= performance_window_end, "selection checkpoint accounting mismatch");
    }
    J selection_report(std::int64_t end) const {
        J chosen = J::array(), positions = J::array();
        for (std::size_t i = 0; i < pairs.size(); ++i) {
            const auto& state = allocations[i]; const auto& p = pairs[i];
            const auto& s = *p.source;
            if (state.allowed) chosen.push_back({{"source_id", s.id}, {"asset_id", selection_assets[state.asset]},
                {"E", state.E}, {"P", state.P}, {"cost", number(state.cost)}, {"weight_limit", number(state.limit)},
                {"cycle_step_pct", state.planned ? J(number(state.step ? Rational(state.step) : step * Rational(100))) : J(nullptr)},
                {"cycle_limit", state.planned ? J(number(state.cycle_limit)) : J(nullptr)}});
            if (p.quantity.sign()) positions.push_back({{"source_id", s.id}, {"asset_id", selection_assets[state.asset]},
                {"venue", s.venue}, {"cost", s.money_scale.render(p.metrics.spent)}, {"value", s.money_scale.render(p.metrics.value)},
                {"entry_ms", p.entry_ms}, {"last_mark_ms", p.last_ms}, {"buy_enabled", state.allowed}});
        }
        const auto cost_time = [&](const Integer& accrued, const Integer& current) {
            return number(total.scale->decode(accrued + current * Integer(end - selection_observed)) / Rational(minute_ms));
        };
        J report = {{"schema", "grid-portfolio-selection-v1"}, {"top_k", selection_k}, {"score", selection_score},
            {"weight", selection_weight}, {"updates", selection_updates}, {"rotations", selection_rotations},
            {"ladder_refusals", selection_refusals}, {"peak_planned_ladders", number(selection_peak_ladders)},
            {"peak_weight_limits", number(selection_peak_limits)}, {"peak_draining_cost", total.scale->render(peak_draining)},
            {"peak_asset_cost_share", number(peak_asset_share)}, {"peak_venue_cost_share", number(peak_venue_share)},
            {"inventory_cost_minutes", cost_time(cost_ms, observed_cost)},
            {"draining_cost_minutes", cost_time(draining_ms, observed_draining)},
            {"peak_open_positions", selection_peak_positions}, {"end_open_positions", positions.size()},
            {"end_positions", std::move(positions)}, {"end_selected", std::move(chosen)}};
        if (first_buy_confirm_reviews == 2) report["first_buy_confirm_reviews"] = first_buy_confirm_reviews;
        if (one_per_venue) report["one_per_venue"] = true;
        return report;
    }
