#pragma once

#include "numeric.hpp"
#include "sweep_mr_ladder.hpp"
#include "sweep_listing_study.hpp"
#include "vendor/json.hpp"
#include <algorithm>
#include <array>
#include <string_view>

namespace grid::sweep {
// GRIDWIN1 bits, least significant first. Sigma 7 comes from the base table.
inline constexpr std::array<unsigned, 6> wick_horizons{7, 14, 30, 60, 90, 180};
inline constexpr std::array<unsigned, 3> sigma_horizons{7, 30, 90};

struct MrPolicy {
    ListingStudy study;
    bool enabled = false, listings = false, lower_entry = false, venue_mean = false, venue_half = false;
    bool carry_gaps = false;
    bool tp_close_only = false, open_close_only = false;
    bool buy_open_close_only = false, sell_open_close_only = false;
    bool trail_minimum = false, wick_rank = false, cap_reentry = false, lift_open_grid = false;
    unsigned confirm_minutes = 0, trail_minutes = 0, review_minutes = 0;
    unsigned wick_days = 0, sigma_days = 0, max_step_pct = 0, density_floor_pct = 0;
    std::size_t window_slot = 0;
    std::string score = "protected", local_tp = "fixed";
    std::string spacing = "fixed", wick_signal = "none", rank_guard;

    bool wide() const { return listings || spacing == "wide" || study.ceiling > 10; }
    bool adaptive() const { return listings || spacing != "fixed"; }
    bool fixed_reentry() const { return cap_reentry && local_tp == "fixed"; }
    bool venue_step_rank() const { return venue_half && max_step_pct; }
    bool uses_wick_step() const {
        return density_floor_pct || spacing == "wick" || spacing == "narrow_wick" || spacing == "medium_wick";
    }
    bool wick_detected(unsigned flags, unsigned windows = 0, bool dense = false) const {
        if (density_floor_pct) return dense;
        if (wick_days) return (windows & (1U << (window_slot % wick_horizons.size()))) != 0;
        return wick_signal == "either" ? flags != 0 : wick_signal == "down" && (flags & 1U);
    }
    unsigned broader_ceiling() const {
        if (spacing == "single15" || spacing == "ramp15") return 15;
        if (spacing == "single20" || spacing == "ramp20") return 20;
        if (spacing == "single25" || spacing == "ramp25") return 25;
        if (spacing == "single30" || spacing == "ramp30") return 30;
        return 0;
    }
    // Preserve the existing names of the 4% and 8% schedules.
    unsigned listing_ceiling() const {
        if (study) return study.ceiling;
        static constexpr std::array<std::string_view, 7> profiles{
            "narrow", "narrow5", "narrow6", "narrow7", "medium", "narrow9", "narrow10"};
        const auto it = std::find(profiles.begin(), profiles.end(), spacing);
        return it == profiles.end() ? broader_ceiling() : 4U + static_cast<unsigned>(it - profiles.begin());
    }
    // 0 denotes the original fixed-step configuration. A new cycle freezes
    // these inputs even if the observed topology or wick signal later changes.
    unsigned cycle_step(unsigned paths, bool wick, unsigned rank = 0, unsigned count = 0) const {
        if (study) throw Error("listing percentile requires a synchronized hourly distribution");
        if (!adaptive()) return 0;
        if (!paths) throw Error("adaptive grid requires positive topology");
        if (density_floor_pct && wick) return density_floor_pct;
        if (max_step_pct) {
            // One-based rank in the selected top or the venue's selected half.
            // Seven observed USDT venues and first place give 3%. Round once, half up.
            if (!rank || rank > count || count > 8192) throw Error("invalid MR step rank");
            const unsigned span = std::max(1U, count - 1);
            const unsigned risk = (7U - std::min(7U, paths)) * span + 6U * (rank - 1);
            return 3U + ((max_step_pct - 3U) * risk + 6U * span) / (12U * span);
        }
        if (wide()) return listing_step_pct(paths);
        if (spacing == "medium_wick" && wick) return 8U;
        const auto top = spacing == "medium_wick" ? 8U : listing_ceiling();
        if (top > 10) {
            if (paths == 1) return top;
            if (spacing.starts_with("single") || paths > top / 5) return 3;
            return top - 5 * (paths - 1);
        }
        if (top) return paths >= top - 2U ? 3U : top + 1U - paths;
        const bool single = spacing != "wick" && paths == 1;
        return single || (uses_wick_step() && wick) ? 4U : 3U;
    }

    nlohmann::json fields() const {
        nlohmann::json out = {{"listings", listings}, {"lower_entry", lower_entry}, {"venue_mean", venue_mean},
                {"venue_half", venue_half}, {"confirm_minutes", confirm_minutes}, {"trail_minutes", trail_minutes},
                {"score", score}, {"local_tp", local_tp}};
        // Preserve existing research identities and restart receipts.
        if (review_minutes) out["review_minutes"] = review_minutes;
        if (carry_gaps) out["carry_gaps"] = true;
        if (tp_close_only) out["tp_close_only"] = true;
        if (open_close_only) out["open_close_only"] = true;
        if (buy_open_close_only) out["buy_open_close_only"] = true;
        if (sell_open_close_only) out["sell_open_close_only"] = true;
        if (trail_minimum) out["trail_minimum"] = true;
        if (cap_reentry) out["cap_reentry"] = true;
        if (lift_open_grid) out["lift_open_grid"] = true;
        if (wick_rank || wick_days) out["wick_rank"] = wick_rank;
        if (!rank_guard.empty()) out["rank_guard"] = rank_guard;
        if (density_floor_pct) out["density_floor_pct"] = density_floor_pct;
        if (max_step_pct) out["max_step_pct"] = max_step_pct;
        if (spacing != "fixed") out["spacing"] = spacing;
        if (wick_signal != "none") out["wick_signal"] = wick_signal;
        if (wick_days) {
            out["wick_days"] = wick_days;
        }
        if (study) out["listing_study_v1"] = study.fields();
        if (sigma_days) out["sigma_days"] = sigma_days;
        return out;
    }

    void parse(const nlohmann::json& row) {
        const auto& policy = row.at("mr_v1");
        const auto defaults = fields();
        if (!policy.is_object()) throw Error("invalid mr_v1");
        for (const auto& [key, value] : policy.items()) {
            if (key == "listing_study_v1") { study.parse(value); continue; }
            if (key == "rank_guard" && (value == "upper" || value == "either" || value == "decline")) continue;
            if (key == "density_floor_pct" && value.is_number_unsigned() && (value == 15 || value == 20)) continue;
            if (key == "max_step_pct" && value.is_number_unsigned() && value >= 4 && value <= 50) continue;
            if ((key == "cap_reentry" || key == "lift_open_grid") && value == true) continue;
            if (key == "review_minutes" && value.is_number_unsigned() && (value == 60 || value == 1440)) continue;
            // Historical plans may carry this boolean. It no longer changes fills.
            if ((key == "wick_minimum" || key == "carry_gaps" || key == "tp_close_only" ||
                 key == "open_close_only" || key == "buy_open_close_only" ||
                 key == "sell_open_close_only" || key == "trail_minimum" || key == "wick_rank") &&
                value.is_boolean()) continue;
            if ((key == "spacing" || key == "wick_signal") && value.is_string()) continue;
            if ((key == "wick_days" || key == "sigma_days") && value.is_number_unsigned()) continue;
            if (!defaults.contains(key) || value.type() != defaults.at(key).type())
                throw Error("unknown or invalid mr_v1 field " + key);
        }
        if (policy.value("confirm_minutes", 0ULL) > 60 || policy.value("trail_minutes", 0ULL) > 60)
            throw Error("unsupported mr_v1 duration");
        enabled = true;
        carry_gaps = policy.value("carry_gaps", false);
        tp_close_only = policy.value("tp_close_only", false);
        open_close_only = policy.value("open_close_only", false);
        buy_open_close_only = policy.value("buy_open_close_only", false);
        sell_open_close_only = policy.value("sell_open_close_only", false);
        listings = policy.value("listings", false);
        lower_entry = policy.value("lower_entry", false);
        venue_mean = policy.value("venue_mean", false);
        venue_half = policy.value("venue_half", false);
        confirm_minutes = policy.value("confirm_minutes", 0U);
        trail_minutes = policy.value("trail_minutes", 0U);
        review_minutes = policy.value("review_minutes", 0U);
        score = policy.value("score", "protected");
        local_tp = policy.value("local_tp", "fixed");
        trail_minimum = policy.value("trail_minimum", false);
        cap_reentry = policy.value("cap_reentry", false);
        lift_open_grid = policy.value("lift_open_grid", false);
        if (lift_open_grid && !fixed_reentry())
            throw Error("open grid lift requires fixed SELL reentry");
        wick_rank = policy.value("wick_rank", false);
        spacing = policy.value("spacing", "fixed");
        wick_signal = policy.value("wick_signal", "none");
        max_step_pct = policy.value("max_step_pct", 0U);
        const auto& selection = row.at("portfolio_selection_v1");
        // Current P12. The window file supplies volatility only. A legacy
        // paired window remains a separate, explicitly named experiment.
        if (policy.contains("sigma_days") && !policy.contains("wick_days")) {
            nlohmann::json profile = {
                {"sigma_days",90}, {"local_tp","fixed"}, {"spacing",spacing}, {"lower_entry",true},
                {"trail_minutes",5}, {"confirm_minutes",15}, {"cap_reentry",true},
                {"lift_open_grid",true}, {"trail_minimum",true}, {"carry_gaps",true}};
            if (study) {
                if (spacing != "narrow9") throw Error("listing study needs the current P12 profile");
                profile["listing_study_v1"] = study.fields();
            }
            if (policy != profile || (spacing != "narrow" && spacing != "narrow9") ||
                !selection.value("one_per_venue", false) || selection.at("score") != "protected" ||
                selection.at("weight") != "fixed")
                throw Error("unsupported listing-only P12 profile");
            sigma_days = 90;
            static_assert(sigma_horizons.back() == 90);
            window_slot = (sigma_horizons.size() - 1) * wick_horizons.size();
            return;
        }
        if (study) throw Error("listing study requires unpenalized sigma90");
        const bool short_window = policy.value("sigma_days", 0ULL) == 7 && policy.value("wick_days", 0ULL) == 30;
        const bool long_window = policy.value("sigma_days", 0ULL) == 90 && policy.value("wick_days", 0ULL) == 60;
        rank_guard = policy.value("rank_guard", "");
        const bool listing_ladder = fixed_reentry() && spacing == "narrow9" && long_window &&
            lift_open_grid && !venue_half && wick_signal == "either";
        if (!rank_guard.empty() && !listing_ladder)
            throw Error("rank guard requires the 90/60 listing ladder with fixed SELL");
        density_floor_pct = policy.value("density_floor_pct", 0U);
        if (density_floor_pct && (!long_window || !fixed_reentry() || !lift_open_grid || venue_half ||
                                  wick_signal != "either" || spacing != "narrow" || max_step_pct))
            throw Error("wick density requires 90/60 narrow BUY and fixed SELL");
        // Admit the explicit fixed-SELL profiles without changing the historical
        // step-linked series or falling back silently when local_tp is missing.
        if (fixed_reentry() &&
            (!policy.contains("local_tp") || score != "protected" || !wick_rank ||
             !lower_entry || !trail_minimum || !carry_gaps || trail_minutes != 5 || confirm_minutes != 15 ||
             venue_mean || open_close_only || buy_open_close_only || sell_open_close_only ||
             (venue_half ? review_minutes != 60 : review_minutes || !selection.value("one_per_venue", false)) ||
             (spacing != "narrow" && !listing_ladder && !max_step_pct) ||
             !((short_window && wick_signal == "either") || (long_window && !venue_step_rank()))))
            throw Error("unsupported fixed SELL reentry comparison");
        if ((spacing == "ranked") != (max_step_pct != 0) ||
            (max_step_pct && (!cap_reentry || !wick_rank || !lower_entry || open_close_only ||
                              buy_open_close_only || sell_open_close_only ||
                              (!long_window && !fixed_reentry()))))
            throw Error("unsupported ranked spacing");
        const bool abn_reentry = (score == "abn10" || score == "abn_eqb") &&
            spacing == "narrow" && local_tp == "step" && cap_reentry && wick_rank;
        // Isolate the ranking penalty from the cycle step on the funded D08 grid.
        const bool wick_comparison = cap_reentry && score == "protected" && local_tp == "step" &&
            (spacing == "narrow" || spacing == "narrow_wick" || max_step_pct) && !venue_half && !review_minutes &&
            carry_gaps && trail_minutes == 5 && confirm_minutes == 15 &&
            selection.value("one_per_venue", false);
        const bool reentry_series = fixed_reentry() || wick_comparison || abn_reentry || ((spacing == "narrow" || spacing == "narrow5" || spacing == "narrow6") &&
            (local_tp == "step" || local_tp == "recover") && wick_rank && score == "protected");
        if (cap_reentry && (!reentry_series || !policy.contains("wick_days")))
            throw Error("unsupported MR reentry comparison");
        if (policy.contains("wick_days") || policy.contains("sigma_days")) {
            const auto index = [&](const char* key, const auto& allowed) {
                const auto it = std::find(allowed.begin(), allowed.end(), policy.value(key, 0ULL));
                if (it == allowed.end()) throw Error(std::string("missing or invalid mr_v1 ") + key);
                return static_cast<std::size_t>(it - allowed.begin());
            };
            const bool paired = spacing == "narrow" || spacing == "medium";
            const bool widened = spacing == "narrow_wick" || spacing == "medium_wick";
            const auto wick = index("wick_days", wick_horizons);
            const auto sigma = index("sigma_days", sigma_horizons);
            // ABN keeps its own measurement grid and 90-day horizon even
            // when the execution grid sets its local TP from the step.
            const bool abn_control = paired && wick_horizons[wick] == 30 && sigma_horizons[sigma] == 7 &&
                                     !venue_mean && (local_tp == "fixed" || abn_reentry);
            if (!policy.contains("wick_rank") || (wick_signal != "either" && !(max_step_pct && wick_signal == "up")) || !trail_minimum ||
                (score != "protected" && !abn_control) || (!widened && spacing != "wide" && !listing_ceiling() && !max_step_pct) ||
                (broader_ceiling() && (sigma_horizons[sigma] != 7 ||
                                       (wick_horizons[wick] != 7 && wick_horizons[wick] != 30))) ||
                (!wick_rank && !paired && !widened) ||
                ((venue_mean || local_tp != "fixed") && !reentry_series && (!paired || !wick_rank)) ||
                (venue_mean && local_tp != "fixed"))
                throw Error("unsupported MR window comparison");
            wick_days = wick_horizons[wick];
            sigma_days = sigma_horizons[sigma];
            window_slot = sigma * wick_horizons.size() + wick;
        }
        if ((!wick_days && spacing != "fixed" && spacing != "narrow" && spacing != "medium" && spacing != "wide" &&
             !uses_wick_step()) || (wick_signal != "none" && wick_signal != "down" && wick_signal != "either" && !max_step_pct) ||
            ((wick_signal != "none") != (wick_days || uses_wick_step() || wick_rank)) ||
            (wick_rank && !wick_days && score != "protected") || ((spacing != "fixed" || wick_rank) && !trail_minimum) ||
            (trail_minimum && (!trail_minutes || (venue_half && !review_minutes) || listings ||
                (!wick_days && (venue_mean || local_tp != "fixed")))))
            throw Error("unsupported MR spacing or wick signal");
        const int fill_modes = open_close_only + buy_open_close_only + sell_open_close_only;
        if (review_minutes && !fixed_reentry()) {
            // Explicit cadence is limited to the matched A-step-cap comparison.
            // The existing hourly top and legacy daily half retain their identities.
            const bool hourly_half = venue_half && review_minutes == 60 &&
                                     (score == "protected" || score == "abn10");
            const bool daily_abn = score == "abn10" && review_minutes == 1440 &&
                (venue_half || (selection.contains("one_per_venue") && selection.at("top_k") == 220));
            if ((!hourly_half && !daily_abn) || !cap_reentry || spacing != "narrow" || local_tp != "step" ||
                !wick_rank || (wick_days != 30 && !(hourly_half && wick_days == 60 && sigma_days == 90)) ||
                !carry_gaps || open_close_only ||
                trail_minutes != 5 || confirm_minutes != 15)
                throw Error("unsupported MR review comparison");
        }
        if (selection.at("score") != "protected" || selection.at("weight") != "fixed" ||
            (score != "protected" && score != "abn10" && score != "abn_eqb") ||
            (local_tp != "fixed" && local_tp != "half" && local_tp != "step" &&
             local_tp != "double" && local_tp != "recover") || (trail_minutes && !lower_entry) ||
            (tp_close_only && confirm_minutes) || fill_modes > 1 || (fill_modes && !lower_entry) ||
            (venue_half && selection.contains("one_per_venue")) || (fields() == defaults && !policy.contains("wick_minimum")))
            throw Error("unsupported mr_v1 policy");
    }
};
} // namespace grid::sweep
