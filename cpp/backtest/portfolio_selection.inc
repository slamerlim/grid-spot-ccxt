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
        bool counted = false, cycle_wick = false;
        unsigned step = 0, funding_rank = 0, cycle_rank = 0, cycle_count = 0;
        Digest tie_break{};
        Rational limit, cost, cycle_limit;
        std::int64_t enabled_ms = -1;
        std::uint32_t E = 0, P = 0, cycle_P = 0;
        // USDT paths, assets below and above, chosen BUY percent. Q stays in P.
        std::array<unsigned,4> next_listing{}, frozen_listing{};
        ListingStudy::TopBasis next_top{}, frozen_top{};
        unsigned next_sell_pct = 0, frozen_sell_pct = 0;
    };
    const selection::FeatureReader* selection_features = nullptr;
    SelectionLadderCache* selection_ladder_cache = nullptr;
    const SelectionFactors* selection_factors = nullptr;
    std::vector<Allocation> allocations;
    std::vector<std::string> selection_assets;
    unsigned selection_k = 0, first_buy_confirm_reviews = 1, ranking_pool = 0;
    // The queue has one slot per global funding rank. Only the BUY step of
    // a ranked venue half uses a local rank. Keep pre-funding roster holes
    // (invalid final ladder, later delisting) across checkpoint recovery.
    std::vector<std::size_t> venue_step_roster;
    std::vector<unsigned> venue_step_ranks, venue_step_counts;
    void reset_venue_steps() {
        venue_step_roster.clear();
        venue_step_ranks.clear();
        venue_step_counts.assign(venues.size(), 0);
    }
    void append_venue_step(std::size_t source) {
        venue_step_roster.push_back(source);
        venue_step_ranks.push_back(++venue_step_counts[pairs[source].source->venue_index]);
    }
    std::pair<unsigned, unsigned> step_rank(std::size_t i) const {
        const unsigned rank = allocations[i].funding_rank;
        if (!mr.venue_step_rank()) return {rank, ranking_pool};
        return {venue_step_ranks.at(rank - 1), venue_step_counts[pairs[i].source->venue_index]};
    }
    bool one_per_venue = false;
    bool selection_optimizations = true, selection_profile = false, selection_decision_trace = false;
    std::string selection_score, selection_weight;
    Ranking ranking = Protected;
    std::int64_t selection_epoch = -1, selection_observed = 0;
    std::uint64_t selection_updates = 0, selection_rotations = 0, selection_refusals = 0;
    // Count complete, funded admissions once. Trailing or reposting is not
    // another cycle. Array indexes are whole percentages for the new study.
    std::vector<std::uint64_t> selected_by_step, planned_by_step;
    std::array<std::uint64_t, 51> cycle_step_counts{}, cycle_level_counts{};
    std::size_t selection_peak_positions = 0;
    std::vector<std::uint64_t> selection_open_pairs;
    std::vector<Integer> combined_asset_cost;
    std::vector<std::size_t> measured_assets;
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
            for (std::size_t i = 0; i < pairs.size(); ++i) if (pairs[i].position()) visit(i);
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
    unsigned cycle_step_half_pct(const Pair& pair) const {
        const auto selected = selected_cycle_step(pair);
        return selected ? selected * 2 : grid_index + 1;
    }
    Rational cycle_step_pct(const Pair& pair) const {
        const auto selected = selected_cycle_step(pair);
        return selected ? Rational(selected) : step * Rational(100);
    }
    bool selection_buy_allowed(const Pair& pair) const {
        const auto& state = allocation(pair);
        return pair.buy_listed() && state.allowed &&
            (first_buy_confirm_reviews == 1 || state.first_buy_confirmed || pair.quantity.sign());
    }
    bool purchase_permitted(const Pair& pair, std::int64_t timestamp) const {
        if (!pair.buy_listed()) return false;
        if (pair.units && (pair.units->paused || pair.units->stranded)) return false;
        if (first_buy_only && pair.quantity.sign()) return false;
        if (strict_grid && pair.buy_bits && !pair.posted_bits) return false;
        if (selection_k && !selection_buy_allowed(pair) && pair.rank_grace_until <= timestamp) return false;
        if (!selection_control || !pair.quantity.sign()) return true;
        if (!pair.coin_tp && pair.entry_ms / minute_ms - pair.source->first_ms / minute_ms < 30 * 1440)
            return false;
        return !pair.third_buy_ms || (third_buy_pause_days > 0 &&
            timestamp / minute_ms - pair.third_buy_ms / minute_ms >= third_buy_pause_days * 1440);
    }
    Integer buy_commitment(const Source& source, const Rational& price) const {
        return buy_with_fees(source.buy_principal(price, false));
    }
    Integer first_grid_principal(const Rational& anchor, const Source& source, unsigned pct) const {
        // Keep the level-one target even if the venue excludes that order.
        // A skipped or already filled level never renumbers the ladder.
        const auto* products = selection_optimizations ? source.grid_products.at(grid_product_index(pct, grid_index)) : nullptr;
        const auto price = products ? products->at(1)(anchor) : source.rules.round(anchor * selection_levels(pct).at(1));
        return price.sign() > 0 ? source.buy_principal(price, false) : Integer();
    }
    Integer order_first_principal(const Pair& p, const Source& source) const {
        return first_grid_principal(p.anchor, source, selected_cycle_step(p));
    }
    Integer grid_buy_lots(const Source& source, const Integer& unit, const Integer& first,
                          unsigned pct, unsigned level) const {
        const auto target = mr.study.quote_target(first, pct, level);
        return source.rules.minimum(unit, std::max(target, source.minimum_cost_units));
    }
    Integer order_buy_lots(const Pair& p, const Source& source, const Rational& price, unsigned level) const {
        const auto unit = source.lot_cost(price);
        if (mr.study.av_tenths < 0 || level <= 1) return source.rules.minimum(unit, source.minimum_cost_units);
        return grid_buy_lots(source, unit, order_first_principal(p, source), selected_cycle_step(p), level);
    }
    Integer order_buy_principal(const Pair& p, const Source& source, const Rational& price,
                                unsigned level, bool enforce_limits) const {
        if (mr.study.av_tenths < 0) return source.buy_principal(price, enforce_limits);
        const auto lots = order_buy_lots(p, source, price, level);
        if (enforce_limits && source.maximum_lots && lots > *source.maximum_lots) return Integer();
        const auto amount = source.lot_cost(price) * lots;
        if (enforce_limits && !source.fits_maximum(amount)) return Integer();
        return amount;
    }
    const std::vector<Rational>& selection_levels(unsigned candidate_step) const {
        return candidate_step ? selection_factors->at(candidate_step - 1) : *factors;
    }
    bool first_level_on_floor(unsigned candidate_step, unsigned level) const {
        // A single-step grid at the depth boundary can have an off-tick
        // theoretical price. Stay on/above the floor, still below the anchor.
        return level == 1 && candidate_step == grid_depth_pct && mr.wide();
    }
    Rational full_ladder(const Source& source, const Rational& anchor, unsigned candidate_step, bool seed,
                         bool initial, bool executable_only = false, const Pair* remaining = nullptr,
                         unsigned first_level = 1) const {
        if (!candidate_step && seed && !selection_control && !executable_only) {
            if (!selection_optimizations)
                return orders::ranking_cost(pair_policy, source.rules, anchor, factors);
            // The source's exact money scale already includes each lot and its
            // 1/500 fee. Accumulate in those units and decode only the final sum.
            const auto* products = grid_index < 20 ? source.grid_products[grid_index] : nullptr;
            return source.money_scale.decode(orders::ranking_principal(pair_policy, anchor, factors->size(),
                [&](const Rational& p) { return buy_commitment(source, p); },
                [&](std::size_t n) {
                    if (products) return (*products)[n](anchor);
                    const auto& f = (*factors)[n];
                    return source.rules.significant ? source.rules.round(anchor * f)
                        : units::rounded_product(anchor, f, source.rules.price_tick);
                }));
        }
        auto preceding = anchor;
        const auto floor = anchor * floor_factor;
        const auto& levels = selection_levels(candidate_step);
        const auto step_index = grid_product_index(candidate_step, grid_index);
        const auto* prepared = selection_optimizations ? source.grid_products.at(step_index) : nullptr;
        Integer cost;
        const auto first_cost = mr.study.av_tenths >= 0 ?
            first_grid_principal(anchor, source, candidate_step) : Integer();
        if (mr.study.av_tenths >= 0 && !first_cost.sign()) return Rational();
        // The ranking anchor is a budget estimate. Only actual orders at
        // their own tick-rounded prices face the exchange notional check.
        if (seed) cost += buy_commitment(source, anchor);
        bool first = true;
        std::size_t matched = 0;
        for (unsigned level = remaining ? remaining->level : first_level; level < levels.size(); ++level) {
            const auto price = first_level_on_floor(candidate_step, level) ? source.rules.round(floor, true) :
                prepared ? prepared->at(level)(anchor) : source.rules.round(anchor * levels[level]);
            if (price.sign() <= 0 || price < floor) break;
            if (price >= preceding) continue;
            Integer amount;
            if (mr.study.av_tenths >= 0) {
                const auto unit = source.lot_cost(price);
                const auto lots = grid_buy_lots(source, unit, first_cost, candidate_step, level);
                const auto principal = unit * lots;
                if (executable_only && ((source.maximum_lots && lots > *source.maximum_lots) ||
                    !source.fits_maximum(principal))) continue;
                amount = buy_with_fees(principal);
            } else {
                if (executable_only && !source.buy_fits(price)) continue;
                amount = buy_commitment(source, price);
            }
            // A lift may reprice resting levels, never restore a filled BUY
            // or silently drop a level lost to rounding or new venue limits.
            if (remaining) {
                if (matched > remaining->lower.size() ||
                    level != (matched ? remaining->lower[matched - 1].level : remaining->level))
                    return Rational();
                ++matched;
            }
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
        if (remaining && matched != remaining->lower.size() + 1) return Rational();
        return source.money_scale.decode(cost);
    }
    Rational cached_ladder(std::size_t i, std::uint32_t bits, const Rational& anchor, unsigned candidate_step,
                           bool seed, bool round_up) {
        const auto& pair = pairs[i];
        // Only the stale-entry control changes prices for a first entry.
        const bool initial = selection_control && pair.entry_ms == 0;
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
        if (!grid_cache_enabled || bits == 0 || i >= 8192) return compute();
        const auto step_index = grid_product_index(candidate_step, grid_index);
        // Bits 3..9 formerly encoded stale-entry depths 60, 63 or 64.
        // Seat counts only affect admission, never the cost of a given grid.
        const auto sizing = initial ? stale_entry_depth_quarters :
            mr.study.av_tenths < 0 ? 0U : 65U + static_cast<unsigned>(mr.study.av_tenths);
        const auto key = static_cast<std::uint64_t>(bits) << 32 |
            static_cast<std::uint64_t>(i) << 19 | static_cast<std::uint64_t>((grid_depth_pct - 30U) / 5U) << 16 |
            static_cast<std::uint64_t>(step_index) << 10 |
            static_cast<std::uint64_t>(sizing) << 3 |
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
            if (slot.key != key || slot.terms != pair.source) slot = {key, compute(), pair.source};
            else if (selection_profile) ++selection_ladder_hits;
            return slot.cost;
        }
        auto& slot = cache.entries[mixed % 16384];
        {
            const auto guard = acquire(cache.locks[0]);
            if (slot.key == key && slot.terms == pair.source) {
                if (selection_profile) ++selection_ladder_hits;
                return slot.cost;
            }
        }
        auto cost = compute();
        {
            const auto guard = acquire(cache.locks[0]);
            slot = {key, cost, pair.source};
        }
        return cost;
    }
    bool selection_cost_fits(const Pair& pair, const Source& source, const Integer& cost) const {
        const auto& state = allocation(pair);
        return state.planned && source.money_scale.at_most(buy_with_fees(pair.metrics.spent) + cost, state.cycle_limit);
    }
    bool selection_level_fits(const Pair& pair, const Source& source, const Rational& price) const {
        if (!selection_k) return true;
        const auto amount = order_buy_principal(pair, source, price, pair.level, mr.study.av_tenths >= 0);
        return amount.sign() && selection_cost_fits(pair, source, buy_with_fees(amount));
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
        state.planned = false; state.step = state.cycle_P = state.cycle_rank = state.cycle_count = 0;
        state.frozen_listing = {};
        state.frozen_top = {};
        state.frozen_sell_pct = 0;
        state.counted = state.cycle_wick = false;
        if (!selection_buy_allowed(pair) || !state.limit.sign()) return false;
        if (peer_book && !state.peer_fallback && !pair.quantity.sign() &&
                peer_holds(static_cast<std::size_t>(&pair - pairs.data()), timestamp)) return false;
        bool wick = false;
        if (mr.uses_wick_step()) {
            const auto f = selection_features->lookup(state.feature, selection_epoch);
            wick = mr.wick_detected(f.wick_flags, f.wick_windows, f.dense_wicks);
        }
        const auto index = static_cast<std::size_t>(&pair - pairs.data());
        const auto [rank, count] = step_rank(index);
        const unsigned first_step = mr.study ? state.next_listing[3] :
            selection_weight == "fixed" ? mr.cycle_step(state.P, wick, rank, count) : 1;
        if (mr.study) require(mr.study.accepts_step(first_step), "invalid hourly BUY step");
        const unsigned last_step = selection_weight == "fixed" ? first_step : 10;
        for (auto candidate = first_step; candidate <= last_step; ++candidate) {
            auto need = cached_ladder(index, selection_optimizations ? bits : 0, anchor, candidate, seed, seed);
            if (need.sign() > 0 && (selection_weight == "fixed" || need <= state.limit)) {
                // Admit the complete seed and descending orders together.
                // Ranking may have counted levels above a notional ceiling.
                if (seed && (measure_venue_funding || !wallets.empty())) {
                    const auto& source = *pair.source;
                    const auto& scale = *venues[source.venue_index].scale;
                    const auto executable = source.maximum_cost_units || source.maximum_lots
                        ? full_ladder(source, anchor, candidate, true, !pair.entry_ms, true) : need;
                    if (!admit_grid(pair, source, scale.encode(executable))) return false;
                }
                state.planned = true; state.step = candidate;
                if (mr.study) {
                    state.frozen_listing = state.next_listing;
                    state.frozen_top = state.next_top;
                    state.frozen_sell_pct = state.next_sell_pct;
                    ++planned_by_step.at(candidate);
                }
                if (mr.adaptive()) {
                    if (mr.max_step_pct) {
                        state.cycle_rank = rank;
                        state.cycle_count = count;
                    }
                    state.cycle_P = state.P;
                    state.cycle_wick = wick;
                }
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
        if (mr.venue_half && measure_asset) combined_asset_cost.resize(selection_assets.size());
        const bool measure_venue = refresh_concentration && total.spent.sign() > 0 &&
            (!selection_optimizations || peak_venue_share != Rational(1));
        visit_selection_positions([&](std::size_t i) {
            const auto& pair = pairs[i];
            if (selection_optimizations && allocations[i].allowed && !measure_asset) return;
            auto cost = pair.metrics.spent * pair.source->to_total;
            if (!allocations[i].allowed) observed_draining += cost;
            if (measure_asset) {
                // Independent venue rankings may hold the same asset on more
                // than one venue. Combine only the exposure statistic.
                if (mr.venue_half) {
                    const auto asset = allocations[i].asset;
                    auto& sum = combined_asset_cost[asset];
                    if (!sum.sign()) measured_assets.push_back(asset);
                    sum += cost;
                    return;
                }
                if (selection_optimizations) largest_asset = std::max(largest_asset, cost);
                else peak_asset_share = max(peak_asset_share, checkpoint_number(cost.fraction(total.spent)));
            }
        });
        // Reuse the workspace and clear only observed assets between fills.
        for (auto asset : measured_assets) {
            auto& sum = combined_asset_cost[asset];
            if (selection_optimizations) largest_asset = std::max(largest_asset, sum);
            else peak_asset_share = max(peak_asset_share, checkpoint_number(sum.fraction(total.spent)));
            sum = Integer();
        }
        measured_assets.clear();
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
    bool before_first_review(std::int64_t epoch) const {
        return (selection_offset_ms || selection_review_ms == 1440 * minute_ms) && epoch < chart_origin;
    }
    // Rank the entire observed universe once per hour, independently of
    // each wallet, current holdings, top-K membership and funding order.
    ListingBook listing_distribution(std::int64_t hour, const SelectionHour* frame) const {
        ListingBook book;
        std::unordered_map<std::string_view, std::pair<unsigned,unsigned>> seen;
        seen.reserve(pairs.size());
        for (std::size_t i = 0; i < pairs.size(); ++i) {
            const auto feature = allocations[i].feature;
            if (!pairs[i].source->exclusion_reason.empty()) continue;
            const auto f = frame ? frame->observations[i].feature : selection_features->lookup(feature, hour);
            if (!ranking_eligible(ListBase, f)) continue;
            const auto& asset = selection_features->asset_id(feature, hour);
            const auto paths = std::pair<unsigned, unsigned>{f.usdt_paths, f.P};
            const auto [it, added] = seen.emplace(asset, paths);
            require(it->second == paths, "conflicting listing counts for one asset");
            if (!added) continue;
            book[0].add(paths.first);
            book[1].add(paths.second);
        }
        for (auto& scale : book) scale.finish();
        return book;
    }

    void update_selection(std::int64_t timestamp, const SelectionHour* shared) {
        const auto hour = peer::epoch(timestamp, selection_review_ms, selection_offset_ms);
        if (before_first_review(hour)) return;
        if (!selection_k || hour == selection_epoch) return;
        // A new review refreshes candidate prices and eligibility. Between
        // reviews a refused grid waits for a SELL or cancelled reservation.
        for (auto& w : wallets) w.waiting.clear();
        // A block may contain hourly and two-hourly books. Across an archive
        // gap the shared frame may be newer than this book's review epoch.
        if (shared && shared->timestamp != hour) shared = nullptr;
        ListingBook local_book;
        if (mr.study && !shared) local_book = listing_distribution(hour, nullptr);
        const auto& scale_book = (shared ? shared->listing_book : local_book)[mr.study.usdt ? 0 : 1];
        const auto began = selection_profile ? Clock::now() : Clock::time_point{};
        const bool consecutive = selection_epoch >= 0 && hour - selection_epoch == selection_review_ms;
        selection_epoch = hour;
        ++selection_updates;
        const auto absent = pairs.size();
        const auto slots = mr.venue_half ? pairs.size() : selection_assets.size();
        const auto slot = [&](std::size_t i) { return mr.venue_half ? i : allocations[i].asset; };
        std::vector<std::size_t> locked(slots, absent);
        std::vector<std::size_t> best(slots, absent);
        struct Candidate {
            std::size_t source;
            double score;
            Rational weight, minimum;
            std::uint32_t E, P;
            unsigned reference_step;
            std::array<Rational, 10> costs;
        };
        static thread_local std::vector<Candidate> retained_candidates;
        std::vector<Candidate> local_candidates;
        auto& candidates = selection_optimizations ? retained_candidates : local_candidates;
        candidates.clear();
        candidates.reserve(pairs.size());
        std::vector<PairDecision> reasons(pairs.size(), PairDecision::OutsideTop);
        const auto flags = ranking_flags(ranking);
        const bool fixed = selection_weight == "fixed", square_root = selection_weight == "sqrt";
        std::vector<bool> changed_limit(selection_decision_trace ? pairs.size() : 0);
        visit_selection_positions([&](std::size_t i) {
            auto& owner = locked[slot(i)];
            require(owner == absent, "two venues own inventory for one selected asset");
            owner = i;
        });
        // Lower scores cannot displace the K selected assets. Complete the
        // entire equal-score group for the exact cost and venue tie-break.
        const auto* ranked = pairs.size() > 256 && !peer_book && selection_optimizations && shared && !pair_monthly_enabled && !selection_decision_trace
            ? &shared->ranked[ranking] : nullptr;
        // Once at least one level is certain, full pricing is only needed to
        // break score ties or size the winners. A scarce venue seat can
        // otherwise force a ladder calculation for every asset.
        const bool seed = !selection_control && !mr.lower_entry;
        const bool defer_ladder = ranked && (seed || mr.lower_entry);
        // GRIDWIN1 uses the executable listing step even for admission and
        // equal-score tie breaks. Preserve the 3% reference of older trials.
        // A rank-dependent ladder cannot determine its own rank. Compare
        // ties at the common 3% floor, then price the actual funded ladder.
        const bool listing_reference = mr.listings || (mr.sigma_days && !mr.max_step_pct);
        const auto price_ladders = [&](Candidate& c, std::uint32_t bits, const Rational& anchor) {
            if (fixed) {
                c.minimum = cached_ladder(c.source, bits, anchor, c.reference_step, seed, false);
                return;
            }
            for (unsigned s = 1; s <= c.costs.size(); ++s) {
                auto& cost = c.costs[s - 1];
                cost = cached_ladder(c.source, bits, anchor, s, seed, false);
                if (cost.sign() && (!c.minimum.sign() || cost < c.minimum)) c.minimum = cost;
            }
        };
        const auto minimum = [&](Candidate& c) -> const Rational& {
            if (defer_ladder && !c.minimum.sign()) {
                const auto& row = shared->observations[c.source];
                price_ladders(c, row.feature.anchor_bits, seed ? row.rounded_anchor : row.raw_anchor);
                require(c.minimum.sign() > 0, "invalid deferred ranking budget");
            }
            return c.minimum;
        };
        const auto less = [&](Candidate& a, Candidate& b) {
            if (a.score != b.score) return a.score > b.score;
            if (mr.enabled) {
                const auto& x = minimum(a);
                const auto& y = minimum(b);
                if (x != y) return x < y;
                return allocations[a.source].tie_break < allocations[b.source].tie_break;
            }
            return selection::better(a.score, minimum(a), pairs[a.source].source->id,
                                     b.score, minimum(b), pairs[b.source].source->id);
        };
        unsigned eligible_venues = 0, winning_venues = 0;
        std::array<unsigned, 32> venue_winners {};
        if (one_per_venue && ranked)
            for (const auto i : *ranked) if (pairs[i].buy_listed())
                eligible_venues |= 1U << pairs[i].source->venue_index;
        std::size_t accepted_assets = 0;
        double boundary_score = 0;
        for (std::size_t n = 0; n < (ranked ? ranked->size() : pairs.size()); ++n) {
            const auto i = ranked ? (*ranked)[n] : n;
            if (!pairs[i].buy_listed()) continue;
            if (ranked && accepted_assets >= selection_k && (!one_per_venue || winning_venues == eligible_venues)) {
                const auto& o = shared->observations[i];
                if (ranking_score(ranking, o.feature, &o) < boundary_score) break;
            }
            const auto& state = allocations[i];
            if (locked[slot(i)] != absent && locked[slot(i)] != i) {
                reasons[i] = PairDecision::OtherVenue;
                continue;
            }
            const auto* prepared = selection_optimizations && shared ? &shared->observations[i] : nullptr;
            const auto f = prepared ? prepared->feature : selection_features->lookup(state.feature, hour);
            if (!ranking_eligible(ranking, f)) {
                reasons[i] = PairDecision::NoFeatures;
                continue;
            }
            const auto& pair = pairs[i];
            const auto& source = *pair.source;
            const auto score = ranking_score(ranking, f, prepared);
            auto& chosen = best[slot(i)];
            if (chosen != absent && score < candidates[chosen].score) {
                reasons[i] = PairDecision::OtherVenue;
                continue;
            }
            Rational computed_anchor;
            if (!prepared) {
                auto raw = Float32Price{f.anchor_bits}.exact();
                computed_anchor = seed ? source.rules.round(raw) : std::move(raw);
            }
            const auto& anchor = prepared ? (seed ? prepared->rounded_anchor : prepared->raw_anchor) : computed_anchor;
            if (anchor.sign() <= 0) {
                reasons[i] = PairDecision::InvalidLadder;
                continue;
            }
            const auto weight = static_cast<std::int64_t>(f.E) * f.P;
            Rational denominator_weight;
            if (!fixed || !selection_optimizations)
                denominator_weight = square_root ? Rational(prepared ? prepared->sqrt_weight :
                    selection_sqrt_weight(weight)) / Rational(1000000) : Rational(weight);
            const unsigned reference = mr.study.top ? 3U :
                mr.study.path_max ? mr.study.path_step(f.P) :
                mr.study ? scale_book.at(mr.study.usdt ? f.usdt_paths : f.P).step(mr.study) :
                listing_reference
                ? mr.cycle_step(f.P, mr.uses_wick_step() && mr.wick_detected(f.wick_flags, f.wick_windows, f.dense_wicks))
                : mr.trail_minimum ? 3U : 0U;
            Candidate c{i, score, std::move(denominator_weight), Rational(), f.E, f.P, reference,
                        std::array<Rational, 10>()};
            // A lower-entry fixed-tick grid with >=20 ticks in its anchor
            // has >=1 tick between the first level and the floor (5pp
            // spacing). At equal depth the first level rounds up instead.
            // Fall back to exact pricing for every other unseeded case.
            const bool defer = defer_ladder && (seed || (!source.rules.significant &&
                (!listing_reference || reference <= grid_depth_pct) &&
                Rational(anchor) >= source.rules.price_tick * Rational(20)));
            if (!defer) {
                price_ladders(c, f.anchor_bits, anchor);
                if (!c.minimum.sign()) {
                    reasons[i] = PairDecision::InvalidLadder;
                    continue;
                }
            }
            if (chosen == absent || less(c, candidates[chosen])) {
                if (one_per_venue && ranked) {
                    if (chosen != absent) {
                        const auto old = pairs[candidates[chosen].source].source->venue_index;
                        if (--venue_winners[old] < mr.study.venue_seats) winning_venues &= ~(1U << old);
                    }
                    if (++venue_winners[source.venue_index] >= mr.study.venue_seats)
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
        // rank_and_limit sorts best. Only peer overflow needs an uncut copy.
        std::vector<std::size_t> alternates;
        if (peer_book && peer_extend) {
            alternates = best;
            std::sort(alternates.begin(), alternates.end(), [&](auto a, auto b) { return less(candidates[a], candidates[b]); });
        }
        const auto venue_of = [&](auto index) { return pairs[candidates[index].source].source->venue_index; };
        if (mr.venue_half) {
            std::vector<std::size_t> remaining(venues.size());
            for (auto index : best) ++remaining[venue_of(index)];
            for (auto& count : remaining) count = (count + 1) / 2;
            std::sort(best.begin(), best.end(), [&](auto a, auto b) {
                return less(candidates[a], candidates[b]);
            });
            if (mr.venue_step_rank()) reset_venue_steps();
            std::size_t retained = 0;
            for (auto index : best) {
                auto& count = remaining[venue_of(index)];
                if (!count) continue;
                --count;
                best[retained++] = index;
                if (mr.venue_step_rank()) append_venue_step(candidates[index].source);
            }
            best.resize(retained);
        } else selection::rank_and_limit(best, selection_k, one_per_venue,
            [&](auto a, auto b) { return less(candidates[a], candidates[b]); }, venue_of, mr.study.venue_seats);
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
        // The reference cost only breaks ties and tests basic eligibility.
        // Build the BUY distribution from the actual deduplicated winners,
        // including reserved seats, before cash can bias their ranks.
        struct TopPoint { unsigned count = 0, step = 0; ListingStudy::TopBasis basis{}; };
        std::map<unsigned, TopPoint> top;
        if (mr.study.top) {
            for (const auto i : best) ++top[candidates[i].P].count;
            unsigned below = 0;
            for (auto& item : top) {
                auto& point = item.second;
                point.basis = {top.begin()->first, top.rbegin()->first, below,
                               static_cast<unsigned>(best.size()) - below - point.count};
                below += point.count;
                point.step = mr.study.top_step(item.first, point.basis);
            }
        }
        Rational scale, limit_sum, ladder_sum;
        if (!fixed || !selection_optimizations) for (const auto index : best) {
            auto& c = candidates[index];
            scale = max(scale, minimum(c) / c.weight);
        }
        std::vector<bool> selected(pairs.size());
        if (mr.max_step_pct) ranking_pool = static_cast<unsigned>(best.size());
        unsigned priority = 0;
        for (const auto index : best) {
            auto& c = candidates[index];
            auto& state = allocations[c.source];
            if (mr.study.top) {
                const auto& point = top.at(c.P);
                c.reference_step = point.step;
                const auto* prepared = selection_optimizations && shared ? &shared->observations[c.source] : nullptr;
                const auto f = prepared ? prepared->feature : selection_features->lookup(state.feature, hour);
                if (c.reference_step != 3 || !c.minimum.sign())
                    price_ladders(c, f.anchor_bits, prepared ? prepared->raw_anchor :
                        Float32Price{f.anchor_bits}.exact());
                if (!c.minimum.sign()) {
                    reasons[c.source] = PairDecision::InvalidLadder;
                    continue;
                }
                state.next_top = point.basis;
            }
            state.E = c.E; state.P = c.P;
            if (mr.study) {
                const auto u = shared ? shared->observations[c.source].feature.usdt_paths :
                    selection_features->lookup(state.feature, hour).usdt_paths;
                const auto& bucket = scale_book.at(mr.study.usdt ? u : c.P);
                state.next_listing = {u, bucket.less, bucket.greater, c.reference_step};
                if (mr.study.split()) state.next_sell_pct = bucket.sell_step();
                ++selected_by_step.at(c.reference_step);
            }
            // Even unchanged members may swap places. One ordered list
            // preserves the relative order within every independent wallet.
            if (ranked_funding()) state.funding_rank = ++priority;
            Rational limit;
            if (mr.trail_minimum && !listing_reference) {
                const auto* prepared = selection_optimizations && shared ? &shared->observations[c.source] : nullptr;
                const auto f = prepared ? prepared->feature : selection_features->lookup(state.feature, hour);
                const auto [rank, count] = step_rank(c.source);
                const auto actual = mr.cycle_step(c.P, !mr.max_step_pct && mr.wick_detected(f.wick_flags, f.wick_windows, f.dense_wicks),
                                                  rank, count);
                // Do not price a deferred reference ladder when only the
                // executable winner's cost is needed.
                if (grid_product_index(actual, grid_index) == grid_product_index(3, 0))
                    limit = minimum(c);
                else
                    limit = cached_ladder(c.source, f.anchor_bits,
                        prepared ? prepared->raw_anchor : Float32Price{f.anchor_bits}.exact(), actual, false, false);
            } else limit = fixed ? minimum(c) : scale * c.weight;
            if (mr.max_step_pct && !limit.sign()) {
                reasons[c.source] = PairDecision::InvalidLadder;
                continue;
            }
            auto ladder = fixed ? limit : Rational();
            if (!fixed) for (const auto& cost : c.costs) if (cost.sign() && cost <= limit) { ladder = cost; break; }
            if (selection_decision_trace) changed_limit[c.source] = state.limit != limit || state.cost != ladder;
            state.limit = std::move(limit);
            state.cost = std::move(ladder);
            limit_sum = limit_sum + state.limit;
            if (!fixed) ladder_sum = ladder_sum + state.cost;
            selected[c.source] = true;
        }
        selection_peak_limits = max(selection_peak_limits, limit_sum);
        selection_peak_ladders = max(selection_peak_ladders, fixed ? limit_sum : ladder_sum);
        for (std::size_t i = 0; i < pairs.size(); ++i) {
            auto& state = allocations[i];
            if (!selected[i]) {
                state.funding_rank = 0;
                pair_decision(i, reasons[i]);
            }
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
            if (!held.stopped() && held.rank_target == RankTarget::AwaitingConfirmation)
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
                    else if (!pair.stopped()) rank_departure(i, timestamp, reasons[i], shared, hour, flags);
                }
                state.allowed = selected[i];
                state.enabled_ms = timestamp;
            }
            if (pair.additions_expired && !selection_buy_allowed(pair)) clear_pending_addition(pair);
            if (!pair.position() && !selection_buy_allowed(pair)) {
                pair.reseed = true; pair.buy = Rational(); pair.buy_bits = 0;
                state.frozen_listing = {};
                state.frozen_top = {};
                state.frozen_sell_pct = 0;
                state.planned = false; state.step = state.cycle_P = state.cycle_rank = state.cycle_count = 0; state.cycle_limit = Rational();
                state.counted = state.cycle_wick = false;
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
            if (mr.trail_minimum) {
                row.push_back(state.counted);
                row.push_back(state.cycle_wick);
            }
            if (ranked_funding()) row.push_back(state.funding_rank);
            if (mr.max_step_pct) row.push_back({state.cycle_rank, state.cycle_count});
            if (mr.study) {
                row.push_back({state.next_listing, state.frozen_listing});
                if (mr.study.split()) row.back().push_back({state.next_sell_pct, state.frozen_sell_pct});
                if (mr.study.top) row.back().push_back({state.next_top, state.frozen_top});
            }
            if (mr.adaptive()) row.push_back(state.cycle_P);
            rows.push_back(std::move(row));
        }
        J result = {{"epoch", selection_epoch}, {"observed", selection_observed}, {"updates", selection_updates},
            {"rotations", selection_rotations}, {"refusals", selection_refusals}, {"rows", std::move(rows)},
            {"peak_positions", selection_peak_positions}, {"cost", observed_cost.str()},
            {"draining", observed_draining.str()}, {"peak_draining", peak_draining.str()},
            {"cost_ms", cost_ms.str()}, {"draining_ms", draining_ms.str()},
            {"peak_ladders", number(selection_peak_ladders)}, {"peak_limits", number(selection_peak_limits)},
            {"peak_asset_share", number(peak_asset_share)}, {"peak_venue_share", number(peak_venue_share)}};
        if (mr.study) {
            result["selected_by_step"] = selected_by_step;
            result["planned_by_step"] = planned_by_step;
        }
        if (mr.max_step_pct) result["ranking_pool"] = ranking_pool;
        if (mr.venue_step_rank()) result["venue_step_roster_v1"] = venue_step_roster;
        if (!wallets.empty()) result["venue_funding_v1"] = funding_checkpoint();
        if (mr.trail_minimum) {
            result["cycle_step_counts"] = cycle_step_counts;
            result["cycle_level_counts"] = cycle_level_counts;
        }
        return result;
    }
    // An accepted level can survive a lot-size change, then lose its
    // reservation on rank departure or scope exit. Its saved price is now
    // only an intention. Reconstruct its original budget from the calendar.
    // post_grid still checks current terms and cash before any new placement.
    bool withdrawn_level_matches(std::size_t i) const {
        const auto& p = pairs[i];
        const auto& state = allocations[i];
        if (!strict_grid || !prepost_full_grid() || selection_weight != "fixed" || selection_control ||
            !p.source->origin || !p.position() || !state.planned || !p.level || !p.buy_bits ||
            p.posted_bits || p.posted_ms != -1 || !p.lower.empty() || p.refill || pair_reserves.at(i).sign())
            return false;
        const auto& levels = selection_levels(state.step);
        if (p.level >= levels.size()) return false;
        const auto& changes = p.source->origin->changes;
        auto epoch = std::find_if(changes.begin(), changes.end(),
            [&](const auto& change) { return change.view.get() == p.source; });
        if (epoch == changes.end()) return false;
        while (epoch != changes.begin() && epoch->at > std::max(chart_origin, p.source->first_ms)) {
            if (p.lift_budget && epoch->at <= p.lift_budget->at) return false;
            if (epoch->cancel || epoch->block || (epoch->off_tick && epoch->view->rules.round(p.buy) != p.buy))
                return false;
            const auto& old = *(--epoch)->view;
            if (epoch->at > p.last_ms || old.block_buy || !old.buy_fits(p.buy) ||
                old.rules.round(p.anchor * levels[p.level], first_level_on_floor(state.step, p.level)) != p.buy ||
                !selection_level_fits(p, old, p.buy)) continue;
            // The lift budget was reconstructed at its own terms on restore.
            // A later BUY changes today's spent, never the original commitment.
            if (p.lift_budget) return p.level >= p.lift_budget->first;
            if (full_ladder(old, p.anchor, state.step, false, false) == state.cycle_limit ||
                (!mr.lower_entry && full_ladder(old, p.anchor, state.step, true, false) == state.cycle_limit))
                return true;
        }
        return false;
    }
    void restore_selection(const J& j) {
        restore_wallets(j);
        require(j.at("rows").size() == allocations.size(), "selection checkpoint roster mismatch");
        selection_epoch = j.at("epoch"); selection_observed = j.at("observed");
        selection_updates = j.at("updates"); selection_rotations = j.at("rotations");
        if (mr.review_minutes)
            require(selection_updates ? selection_epoch >= 0 && selection_epoch <= selection_observed &&
                        selection_epoch % selection_review_ms == 0 && !before_first_review(selection_epoch)
                        : selection_epoch == -1, "invalid MR review epoch");
        selection_refusals = j.at("refusals"); selection_peak_positions = j.at("peak_positions");
        const auto integer = [&](const char* key) { return Integer(j.at(key).get<std::string>()); };
        observed_cost = integer("cost"); observed_draining = integer("draining");
        cost_ms = integer("cost_ms"); draining_ms = integer("draining_ms"); peak_draining = integer("peak_draining");
        selection_peak_ladders = checkpoint_number(j.at("peak_ladders"));
        selection_peak_limits = checkpoint_number(j.at("peak_limits"));
        if (mr.trail_minimum) {
            const auto& cycles = j.at("cycle_step_counts");
            const auto& levels = j.at("cycle_level_counts");
            require(cycles.is_array() && levels.is_array() && cycles.size() == cycle_step_counts.size() &&
                    levels.size() == cycles.size(), "invalid funded cycle count shape");
            for (std::size_t i = 0; i < cycles.size(); ++i) {
                require(cycles[i].is_number_unsigned() && levels[i].is_number_unsigned() &&
                        levels[i] >= cycles[i] && (cycles[i] != 0 || levels[i] == 0) && (i || cycles[i] == 0) &&
                        (!mr.study || cycles[i] == 0 || mr.study.accepts_step(i)),
                        "invalid funded cycle counts");
                cycle_step_counts[i] = cycles[i];
                cycle_level_counts[i] = levels[i];
            }
        }
        if (mr.study) {
            const auto restore_counts = [&](const J& values, auto& counters) {
                require(values.is_array() && values.size() == counters.size(), "invalid listing counters");
                for (std::size_t i = 0; i < values.size(); ++i) {
                    require(values[i].is_number_unsigned() &&
                            (mr.study.accepts_step(i) || values[i] == 0), "invalid listing step count");
                    counters[i] = values[i];
                }
            };
            restore_counts(j.at("selected_by_step"), selected_by_step);
            restore_counts(j.at("planned_by_step"), planned_by_step);
        }
        peak_asset_share = checkpoint_number(j.at("peak_asset_share"));
        peak_venue_share = checkpoint_number(j.at("peak_venue_share"));
        std::set<std::size_t> owned, enabled, priorities;
        Integer draining;
        std::fill(selection_open_pairs.begin(), selection_open_pairs.end(), 0);
        if (mr.max_step_pct) {
            const auto& pool = j.at("ranking_pool");
            require(pool.is_number_unsigned() && pool <= selection_k, "invalid ranked pool");
            ranking_pool = pool.get<unsigned>();
        }
        require(j.contains("venue_step_roster_v1") == mr.venue_step_rank(), "venue step scope differs");
        std::vector<unsigned> venue_capacity;
        if (mr.venue_step_rank()) {
            const auto& roster = j.at("venue_step_roster_v1");
            require(roster.is_array() && roster.size() == ranking_pool, "invalid venue step roster");
            venue_capacity.resize(venues.size());
            for (const auto& p : pairs) ++venue_capacity[p.source->venue_index];
            for (auto& capacity : venue_capacity) capacity = (capacity + 1) / 2;
            std::vector<bool> seen(pairs.size());
            reset_venue_steps();
            for (const auto& source_index : roster) {
                require(source_index.is_number_unsigned() && source_index < pairs.size(), "invalid venue step source");
                const auto i = source_index.get<std::size_t>();
                require(!seen[i], "duplicate venue step source");
                seen[i] = true;
                append_venue_step(i);
                const auto v = pairs[i].source->venue_index;
                require(venue_step_counts[v] <= venue_capacity[v], "venue step roster exceeds half");
            }
        }
        for (std::size_t i = 0; i < allocations.size(); ++i) {
            auto& s = allocations[i];
            const auto& row = j.at("rows").at(i);
            s.allowed = row.at(0); s.planned = row.at(1); s.step = row.at(2);
            s.limit = checkpoint_number(row.at(3)); s.cost = checkpoint_number(row.at(4));
            s.cycle_limit = checkpoint_number(row.at(5)); s.enabled_ms = row.at(6);
            s.E = row.at(7); s.P = row.at(8);
            const auto peer_index = first_buy_confirm_reviews == 2 ? 10U : 9U;
            const auto cycle_index = peer_index + (peer_book ? 1U : 0U);
            if (peer_book) s.peer_fallback = row.at(peer_index).get<bool>();
            require((!s.peer_fallback || (peer_extend && s.allowed)) &&
                    row.size() == cycle_index + mr.adaptive() + static_cast<bool>(mr.study) + ranked_funding() + (mr.max_step_pct != 0) + (mr.trail_minimum ? 2U : 0U),
                "selection confirmation checkpoint shape differs");
            if (first_buy_confirm_reviews == 2) {
                s.first_buy_confirmed = row.at(9).get<bool>();
                require(!s.first_buy_confirmed || (s.allowed && selection_updates >= 2),
                    "invalid first BUY confirmation in checkpoint");
            }
            const auto& pair = pairs[i];
            if (pair.position()) mark_selection_position(pair, true);
            if (mr.trail_minimum) {
                s.counted = row.at(cycle_index).get<bool>();
                s.cycle_wick = row.at(cycle_index + 1).get<bool>();
                require((!s.counted || s.planned) && (!s.cycle_wick || (s.planned && mr.uses_wick_step())),
                        "inconsistent MR cycle flags");
            }
            if (ranked_funding()) {
                const auto& rank = row.at(cycle_index + 2);
                require(rank.is_number_unsigned() && rank <= pairs.size(), "invalid funding rank");
                s.funding_rank = rank.get<unsigned>();
                require(s.allowed ? s.funding_rank && priorities.insert(s.funding_rank).second : !s.funding_rank,
                        "duplicate or missing funding rank");
            }
            if (mr.adaptive()) {
                require(row.back().is_number_unsigned() && row.back() <= 10000 && row.at(2).is_number_unsigned() &&
                        row.at(2) <= 50 && row.at(8).is_number_unsigned() && row.at(8) <= 10000,
                        "invalid listing step checkpoint");
                if (mr.max_step_pct) {
                    const auto& rc = row.at(cycle_index + 3);
                    require(rc.is_array() && rc.size() == 2 && rc[0].is_number_unsigned() && rc[1].is_number_unsigned() &&
                            rc[0] <= rc[1] && rc[1] <= selection_k && s.funding_rank <= ranking_pool &&
                            (s.planned ? rc[0] > 0 : rc[1] == 0), "invalid frozen MR rank");
                    if (mr.venue_step_rank())
                        require((!s.allowed || venue_step_roster[s.funding_rank - 1] == i) &&
                                rc[1] <= venue_capacity[pair.source->venue_index], "venue step rank mismatch");
                    s.cycle_rank = rc[0]; s.cycle_count = rc[1];
                }
                s.cycle_P = row.back();
                if (mr.study) {
                    const auto& data = row.at(row.size() - 2);
                    require(data.is_array() && data.size() == 2U + mr.study.split() + !!mr.study.top, "missing listing basis");
                    if (mr.study.split()) require(data[2].is_array() && data[2].size() == 2, "missing SELL steps");
                    if (mr.study.top) require(data[3].is_array() && data[3].size() == 2, "missing relative ranks");
                    const auto restore_basis = [&](unsigned index, unsigned q, auto& dest, unsigned& sell_pct) {
                        const auto& basis = data[index];
                        require(basis.is_array() && basis.size() == dest.size(), "invalid listing basis");
                        for (std::size_t k = 0; k < dest.size(); ++k) {
                            require(basis[k].is_number_unsigned() && basis[k] <= 10000, "invalid listing input");
                            dest[k] = basis[k];
                        }
                        const auto [u, below, above, pct] = dest;
                        const auto point = ListingPoint{below, above};
                        const auto raw = point.raw(mr.study.ceiling, mr.study.width());
                        if (mr.study.top) {
                            const auto& counts = data[3][index];
                            auto& cohort = index ? s.frozen_top : s.next_top;
                            require(counts.is_array() && counts.size() == cohort.size(), "invalid top rank");
                            for (std::size_t k = 0; k < cohort.size(); ++k) {
                                require(counts[k].is_number_unsigned() && counts[k] <= 10000, "invalid top count");
                                cohort[k] = counts[k];
                            }
                            require(cohort[2] + cohort[3] < selection_k &&
                                (q ? (cohort[2] <= below && cohort[3] <= above &&
                                    pct == mr.study.top_step(q, cohort)) : cohort == ListingStudy::TopBasis{}),
                                "inconsistent top BUY step");
                        }
                        require(!q ? !(u || below || above || pct) :
                                u && u <= q && below + above < pairs.size() && mr.study.accepts_step(pct) &&
                                (mr.study.top ? true : mr.study.path_max ? pct == mr.study.path_step(q) :
                                 mr.study.smooth ? pct >= raw : pct == raw), "inconsistent listing basis");
                        if (mr.study.split()) {
                            const auto& value = data[2][index];
                            require(value.is_number_unsigned() && (!q ? value == 0 :
                                value >= 3 && value <= 12U - point.raw(9) && value <= q + 2U),
                                "invalid counter-directional SELL step");
                            sell_pct = value;
                        }
                    };
                    restore_basis(0, s.P, s.next_listing, s.next_sell_pct);
                    restore_basis(1, s.cycle_P, s.frozen_listing, s.frozen_sell_pct);
                }
                require((!s.allowed || s.P) && (s.planned ? s.step == (mr.study ? s.frozen_listing[3] :
                        mr.cycle_step(s.cycle_P, s.cycle_wick, s.cycle_rank, s.cycle_count)) :
                        (!s.step && !s.cycle_P)), "checkpoint step differs from frozen listing count");
            } else require(s.step <= 10 && (selection_weight != "fixed" || !s.step), "invalid grid step checkpoint");
            if (pair.lift_budget) {
                const auto& b = *pair.lift_budget;
                const auto& terms = pair.source->at_time(b.at);
                const auto tail = full_ladder(terms, pair.anchor, s.step, false, false, true, nullptr, b.first);
                require(s.planned && tail.sign() > 0 && b.at >= pair.entry_ms && b.at <= pair.last_ms &&
                        tail + terms.money_scale.decode(buy_with_fees(b.spent)) == s.cycle_limit,
                        "invalid lifted grid commitment");
            }
            const auto key = mr.venue_half ? i : s.asset;
            require((!s.allowed || enabled.insert(key).second) &&
                (!pair.quantity.sign() || (s.planned && owned.insert(key).second)) &&
                s.enabled_ms <= selection_observed && s.cost <= s.limit &&
                (!pair.buy.sign() || selection_level_fits(pair, pair.source->at_time(pair.posted_ms), pair.buy) ||
                 withdrawn_level_matches(i)),
                "invalid selection allocation checkpoint");
            // Match visit_selection_positions. Unsellable dust still contributes
            // to total.spent, but is not an active position outside the ranking.
            if (!s.allowed && pair.position()) draining += pair.metrics.spent * pair.source->to_total;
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
                {"cycle_step_pct", state.planned ? J(number(cycle_step_pct(p))) : J(nullptr)},
                {"cycle_limit", state.planned ? J(number(state.cycle_limit)) : J(nullptr)}});
            if (state.allowed && mr.adaptive()) chosen.back()["cycle_P"] = state.planned ? J(state.cycle_P) : J(nullptr);
            if (state.allowed && mr.study.split()) chosen.back()["cycle_sell_pct"] = state.planned ? J(state.frozen_sell_pct) : J(nullptr);
            if (state.allowed && mr.fixed_reentry() && mr.max_step_pct) {
                const auto [rank, count] = step_rank(i);
                auto& row = chosen.back();
                row["funding_rank"] = state.funding_rank;
                row["step_rank"] = rank;
                row["step_count"] = count;
                row["cycle_rank"] = state.planned ? J(state.cycle_rank) : J(nullptr);
                row["cycle_count"] = state.planned ? J(state.cycle_count) : J(nullptr);
            }
            if (state.allowed && mr.uses_wick_step())
                chosen.back()["cycle_wick"] = state.planned ? J(state.cycle_wick) : J(nullptr);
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
        if (mr.study) {
            report["selected_by_step"] = selected_by_step;
            report["planned_by_step"] = planned_by_step;
        }
        if (ranked_funding()) report["funding_order"] = "score_cost_sha256";
        if (one_per_venue) report["one_per_venue"] = true;
        if (mr.trail_minimum) {
            J counts = J::object(), levels = J::object();
            for (std::size_t i = 1; i < cycle_step_counts.size(); ++i) if (cycle_step_counts[i]) {
                counts[std::to_string(i)] = cycle_step_counts[i];
                levels[std::to_string(i)] = cycle_level_counts[i];
            }
            report["cycle_step_counts"] = std::move(counts);
            report["cycle_level_counts"] = std::move(levels);
        }
        if (mr.venue_half) {
            report["top_k"] = nullptr;
            report["venue_half"] = true;
        }
        return report;
    }
