#include "sweep.hpp"
#include "sweep_mr_policy.hpp"
#include "sweep_split_buy_tests.inc"
#include "history.hpp"
#include "vendor/json.hpp"
#include <algorithm>
#include <array>
#include <bit>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <openssl/sha.h>
#include <unistd.h>
#include <vector>

namespace {
void check(bool condition, const char* message) { if (!condition) throw grid::Error(message); }
void listing_study_scales() {
    using grid::sweep::ListingScale;
    using Policy = grid::sweep::ListingStudy;
    ListingScale scale;
    for (unsigned n = 0; n < 100; ++n) scale.add(1);
    for (unsigned n = 2; n <= 7; ++n) scale.add(n);
    scale.add(500);
    scale.finish();
    for (auto cap : {3U, 5U, 7U, 9U}) {
        Policy policy{cap, Policy::Base, true, true};
        for (unsigned p = 1; p <= 7; ++p)
            check(scale.at(p).step(policy) == cap - std::min(cap - 3U, p - 1U),
                  "smoothed ladder skipped a step in a highly tied distribution");
        check(scale.at(500).step(policy) == 3, "largest tradable topology missed BUY floor");
    }
    const Policy raw{9,Policy::RawQ,false,false};
    check(scale.at(2).step(raw) == 3 && scale.at(2).less == 100 && scale.at(2).greater == 6,
          "raw control includes ties or smoothing");
    ListingScale sparse;
    sparse.add(1); sparse.add(1); sparse.add(10); sparse.finish();
    check(sparse.at(10).step(Policy{9}) == 3, "smoothing counted buckets instead of paths");
    ListingScale tied;
    tied.add(2); tied.add(2); tied.finish();
    check(tied.at(2).step(raw) == 9, "entire universe tied");
    ListingScale spread;
    spread.add(1); spread.add(20); spread.add(500); spread.finish();
    for (const auto cap : {30U, 50U}) {
        const unsigned width = cap == 30 ? 5U : 10U;
        const Policy wide{cap, Policy::Base, false, true};
        for (unsigned p = 1; p <= 7; ++p)
            check(scale.at(p).step(wide) == cap - std::min(cap - width, (p - 1) * width),
                  "wide step narrowed by more than one band per additional listing");
        check(tied.at(2).step(wide) == cap && sparse.at(10).step(wide) == width &&
              spread.at(20).step(wide) == (cap == 30 ? 15U : 30U) && spread.at(500).step(wide) == width,
              "wide percentile rounding, ties or sparse EQB counts");
        for (unsigned s = 0; s <= 51; ++s)
            check(wide.accepts_step(s) == (s != 0 && s <= cap && s % width == 0),
                  "wide checkpoint accepted a step outside the configured ladder");
    }
    check(Policy::score(Policy::RawQ, 2, 2, 500) == 1000 &&
          Policy::score(Policy::SqrtU, 2, 4, 500) == 4, "capped or mixed listing sources");
}
void mr_spacing_paths() {
    grid::sweep::MrPolicy policy;
    check(policy.cycle_step(1, false) == 0, "ordinary grids still use configured factors");
    policy.spacing = "wide";
    check(policy.cycle_step(1, false) == 50 && policy.cycle_step(9, false) == 10, "wide endpoints");
    policy.spacing = "medium";
    for (unsigned p = 1; p <= 10; ++p)
        check(policy.cycle_step(p, false) == (p < 6 ? 9U-p : 3U), "medium listing step");
    policy.spacing = "narrow";
    check(policy.cycle_step(1, false) == 4 && policy.cycle_step(2, false) == 3, "narrow endpoints");
    policy.spacing = "wick";
    check(policy.cycle_step(1, false) == 3 && policy.cycle_step(8, true) == 4, "wick only");
    policy.spacing = "narrow_wick";
    check(policy.cycle_step(1, false) == 4 && policy.cycle_step(5, true) == 4, "narrow or wick");
    policy.spacing = "medium_wick";
    check(policy.cycle_step(5, false) == 4 && policy.cycle_step(5, true) == 8, "medium or wick");
    policy.wick_signal = "down";
    check(policy.wick_detected(3) && !policy.wick_detected(2), "directional wick");
    policy.wick_signal = "either";
    check(policy.wick_detected(1) && policy.wick_detected(2) && !policy.wick_detected(0), "either wick");
}
using J = nlohmann::json;
void mr_fixed_sell_paths() {
    const auto base = J::parse(R"({
      "portfolio_selection_v1":{"score":"protected","weight":"fixed","one_per_venue":true,"top_k":220},
      "mr_v1":{"cap_reentry":true,"carry_gaps":true,"confirm_minutes":15,"local_tp":"fixed",
        "lower_entry":true,"spacing":"narrow","sigma_days":7,"trail_minimum":true,"trail_minutes":5,
        "wick_days":30,"wick_minimum":true,"wick_rank":true,"wick_signal":"either"}})");
    const auto parse = [](J row) {
        grid::sweep::MrPolicy p, restored;
        p.parse(row);
        row["mr_v1"] = p.fields();
        restored.parse(row);
        check(p.fixed_reentry() && p.local_tp == "fixed" && restored.fields() == p.fields(),
              "fixed local SELL must survive the policy round trip");
        return p;
    };
    const auto reject = [](J row, const J& delta) {
        row.merge_patch(delta);
        try { grid::sweep::MrPolicy p; p.parse(row); } catch (const grid::Error&) { return; }
        throw grid::Error("accepted invalid fixed SELL comparison: " + delta.dump());
    };
    auto listing = base;
    listing["mr_v1"] = J::parse(R"({
        "cap_reentry":true,"carry_gaps":true,"confirm_minutes":15,"local_tp":"fixed",
        "lower_entry":true,"spacing":"narrow9","sigma_days":90,"trail_minimum":true,
        "trail_minutes":5,"lift_open_grid":true})");
    for (const auto cap : {30U, 50U}) for (const auto source : {"usdt", "eqb"})
        for (const auto rating : {"base", "sqrt_eqb", "eqb"}) {
            auto& study = listing["mr_v1"]["listing_study_v1"];
            study = {{"ceiling",cap},{"smooth",true},{"source",source},{"rating",rating}};
            grid::sweep::MrPolicy policy;
            policy.parse(listing);
            check(policy.adaptive() && policy.wide() && policy.listing_ceiling() == cap &&
                  policy.fixed_reentry() && policy.lift_open_grid && policy.study.fields() == study,
                  "wide listing BUY must retain fixed SELL with confirmed reentry");
        }
    reject(listing, {{"mr_v1", {{"local_tp", "step"}}}});
    reject(listing, {{"mr_v1", {{"listing_study_v1", {{"ceiling", 40U}}}}}});
    reject(listing, {{"mr_v1", {{"listing_study_v1", {{"smooth", false}}}}}});
    // The retired flag must not change the effective policy or its receipt.
    const auto legacy = parse(base).fields();
    auto compatible = base;
    compatible["mr_v1"]["wick_minimum"] = false;
    check(parse(compatible).fields() == legacy, "false wick flag changed fixed SELL");
    compatible["mr_v1"].erase("wick_minimum");
    check(parse(compatible).fields() == legacy && !legacy.contains("wick_minimum"),
          "retired wick flag in fixed SELL receipt");
    for (const bool half : {false, true}) {
        auto row = base;
        if (half) row.merge_patch(J::parse(R"({"portfolio_selection_v1":{"one_per_venue":null},
                                              "mr_v1":{"venue_half":true,"review_minutes":60}})"));
        for (const bool longer : {false, true}) {
            auto& arm = row.at("mr_v1");
            if (longer) arm.update({{"sigma_days", 90U}, {"wick_days", 60U}});
            const auto narrow = parse(row);
            check(!narrow.venue_step_rank() && narrow.cycle_step(1, false) == 4 &&
                  narrow.cycle_step(2, true) == 3, "listing control must ignore rank");
            auto ranked = row;
            auto& step = ranked["mr_v1"];
            step.update({{"spacing", "ranked"}, {"max_step_pct", 10U}});
            if (half && longer) {
                reject(ranked, J::object());
                continue;
            }
            if (!longer) {
                reject(ranked, {{"mr_v1", {{"wick_signal", "up"}}}});
                reject(ranked, {{"mr_v1", {{"local_tp", "step"}}}});
            }
            for (const auto ceiling : {4U, 5U, 7U, 10U, 20U, 30U, 50U}) {
                if (!longer && ceiling > 10) continue;
                step["max_step_pct"] = ceiling;
                const auto mr = parse(ranked);
                check(mr.venue_step_rank() == half && mr.cycle_step(7, true, 1, 1) == 3 &&
                      mr.cycle_step(1, false, 1, 1) == 3 + (ceiling - 2) / 2 &&
                      mr.cycle_step(1, false, 3, 3) == ceiling &&
                      mr.cycle_step(4, true, 2, 3) == 3 + (ceiling - 2) / 2,
                      "rank scope, singleton, rounding or ceiling changed");
            }
            if (longer) {
                step["wick_signal"] = "up";
                check(parse(ranked).wick_signal == "up", "upper-wick fixed SELL rejected");
            }
        }
    }
    for (const auto& invalid : J::parse(R"([
        {"local_tp":null}, {"wick_rank":false}, {"wick_minimum":1}, {"carry_gaps":false},
        {"wick_days":7}, {"sigma_days":90}, {"review_minutes":60}, {"confirm_minutes":0},
        {"buy_open_close_only":true}, {"sell_open_close_only":true}, {"venue_mean":true}
    ])")) reject(base, {{"mr_v1", invalid}});
    reject(base, J::parse(R"({"portfolio_selection_v1":{"one_per_venue":null}})"));
}
void mr_window_paths() {
    const J wide = {{"lower_entry", true}, {"trail_minimum", true}, {"trail_minutes", 5U},
                    {"wick_signal", "either"}, {"wick_rank", true}, {"spacing", "wide"}};
    const auto parse = [](const J& policy) {
        grid::sweep::MrPolicy parsed;
        parsed.parse({{"mr_v1", policy}, {"portfolio_selection_v1", {{"score", "protected"}, {"weight", "fixed"}}}});
        return parsed;
    };
    const auto legacy = parse(wide).fields();
    check(!legacy.contains("wick_days") && !legacy.contains("sigma_days"), "legacy MR receipt unchanged");
    for (bool rank : {false, true}) for (bool widen : {false, true}) {
        auto config = J::parse(R"({"portfolio_selection_v1":{"score":"protected","weight":"fixed","one_per_venue":true},
          "mr_v1":{"cap_reentry":true,"carry_gaps":true,"confirm_minutes":15,"local_tp":"step",
          "lower_entry":true,"sigma_days":90,"trail_minimum":true,"trail_minutes":5,"wick_days":60,
          "wick_minimum":true,"wick_signal":"either"}})");
        auto& arm = config["mr_v1"];
        arm["spacing"] = widen ? "narrow_wick" : "narrow";
        arm["wick_rank"] = rank;
        grid::sweep::MrPolicy p;
        p.parse(config);
        check(p.wick_rank == rank && p.uses_wick_step() == widen && p.cycle_step(1, false) == 4 &&
              p.cycle_step(2, false) == 3 && p.cycle_step(2, true) == (widen ? 4U : 3U) &&
              p.wick_detected(0, 8) && !p.wick_detected(3, 4), "independent W60 step and score");
        arm = p.fields();
        grid::sweep::MrPolicy restored;
        restored.parse(config);
        check(restored.fields() == arm, "W60 policy round trip");
        if (rank && !widen) {
            arm["spacing"] = "ranked";
            arm["wick_signal"] = "up";
            arm["max_step_pct"] = 50U;
            grid::sweep::MrPolicy ranked;
            ranked.parse(config);
            check(ranked.fields() == arm, "ranked policy round trip");
            std::array<bool, 51> seen{};
            for (unsigned paths = 1; paths <= 7; ++paths) for (unsigned r = 1; r <= 220; ++r) {
                const auto step = ranked.cycle_step(paths, false, r, 220);
                check(step >= 3 && step <= 50 && step >= ranked.cycle_step(paths + 1, false, r, 220) &&
                      (r == 1 || step >= ranked.cycle_step(paths, false, r - 1, 220)), "ranked monotonicity");
                seen.at(step) = true;
            }
            for (unsigned n = 3; n <= 50; ++n) {
                check(seen[n] && grid::sweep::grid_product_index(n, 5) == (n <= 10 ? n*2-1 : 9+n),
                      "integer step missing or cache overlap");
                if (n > 10) check(grid::sweep::wide_grid_factors(n).at(1) == grid::Rational(100-n)/grid::Rational(100),
                                  "wrong first buy");
            }
            for (const auto& invalid : J::parse("[null, 3, 10.5, 51, 4294967346]")) {
                arm["max_step_pct"] = invalid;
                bool failed = false;
                try { grid::sweep::MrPolicy bad; bad.parse(config); } catch (const grid::Error&) { failed = true; }
                check(failed, "invalid ranked cap admitted");
            }
        }
    }
    for (const auto* spacing : {"narrow", "narrow5", "narrow6"}) {
        for (const auto* local : {"step", "recover"}) {
            auto row = wide;
            row.update({{"spacing", spacing}, {"local_tp", local}, {"wick_days", 30U}, {"sigma_days", 7U}});
            check(!parse(row).fields().contains("cap_reentry"), "uncapped control changed");
            row["cap_reentry"] = true;
            const auto capped = parse(row);
            check(capped.cap_reentry && parse(capped.fields()).fields() == capped.fields(),
                  "missing aggregate reentry rule in receipt");
            for (const auto* score : {"abn10", "abn_eqb"}) {
                auto candidate = row;
                candidate["score"] = score;
                if (row.at("spacing") == "narrow" && row.at("local_tp") == "step") {
                    auto expected = capped.fields();
                    expected["score"] = score;
                    check(parse(candidate).fields() == expected && parse(expected).fields() == expected,
                          "ABN changed the capped step profile");
                    continue;
                }
                try { parse(candidate); } catch (const grid::Error&) { continue; }
                throw grid::Error("accepted ABN outside narrow step reentry");
            }
            for (const auto& delta : J::parse(R"([
                {"cap_reentry":1}, {"cap_reentry":false}, {"spacing":"wide"}, {"local_tp":"fixed"},
                {"score":"abn10","wick_days":7}, {"wick_rank":false}, {"wick_days":null,"sigma_days":null}
            ])")) {
                auto bad = row;
                bad.merge_patch(delta);
                try { parse(bad); } catch (const grid::Error&) { continue; }
                throw grid::Error("accepted invalid aggregate reentry comparison: " + delta.dump());
            }
        }
    }
    for (const auto top : {15U, 20U, 25U, 30U}) for (const bool single : {true, false}) {
        const std::string name = (single ? "single" : "ramp") + std::to_string(top);
        auto policy = wide;
        policy.update({{"spacing", name}, {"sigma_days", 7U}});
        for (const auto days : {7U, 30U}) {
            policy["wick_days"] = days;
            const auto mr = parse(policy);
            check(!mr.wide() && mr.broader_ceiling() == top && mr.wick_rank &&
                  parse(mr.fields()).fields() == mr.fields(), "broader profile receipt changed");
            for (auto p : {1U, 2U, 3U, 4U, 5U, 6U, 7U, 9U, 10000U}) {
                const auto expected = single ? (p == 1 ? top : 3U) : top - std::min(top - 3, 5 * (p - 1));
                const auto step = mr.cycle_step(p, false);
                check(step == expected && mr.cycle_step(p, true) == expected, "wrong broader listing step");
                const auto key = grid::sweep::grid_product_index(step, 5);
                check(key == (step <= 10 ? step * 2 - 1 : step + 9) &&
                      key < grid::sweep::grid_product_count, "incorrect broader ladder cache slot");
                if (step > 10) {
                    const auto levels = grid::sweep::wide_grid_factors(step);
                    check(levels.at(1) == grid::Rational(100 - step) / grid::Rational(100) &&
                          levels.back() < grid::Rational("0.4"), "incorrect wider grid depth or first BUY");
                }
            }
        }
        for (const auto& delta : J::parse(R"([
            {"wick_days":14}, {"wick_days":90}, {"sigma_days":30}, {"sigma_days":null,"wick_days":null},
            {"wick_rank":false}, {"wick_signal":"down"}, {"local_tp":"half"}, {"venue_mean":true},
            {"score":"abn10"}, {"spacing":"single10"}, {"spacing":"ramp35"}, {"spacing":"single015"}
        ])")) {
            auto bad = policy;
            bad.merge_patch(delta);
            try { parse(bad); } catch (const grid::Error&) { continue; }
            throw grid::Error("accepted unsupported single/ramp configuration: " + delta.dump());
        }
    }
    for (const auto& [spacing, top] : std::array<std::pair<const char*, unsigned>, 7>{
             {{"narrow", 4U}, {"narrow5", 5U}, {"narrow6", 6U}, {"narrow7", 7U},
              {"medium", 8U}, {"narrow9", 9U}, {"narrow10", 10U}}}) {
        auto policy = wide;
        policy["spacing"] = spacing;
        if (top != 4U && top != 8U) {
            bool refused = false;
            try { parse(policy); } catch (const grid::Error&) { refused = true; }
            check(refused, "new narrow profiles need explicit windows");
        }
        policy["sigma_days"] = 30U;
        policy["wick_days"] = 90U;
        const auto mr = parse(policy);
        check(mr.fields()["spacing"] == spacing, "missing narrow profile in receipt");
        for (auto p : {1U, 2U, 3U, 4U, 5U, 6U, 7U, 8U, 9U, 10000U}) {
            const auto expected = top - std::min(top - 3U, p - 1);
            check(mr.cycle_step(p, false) == expected && mr.cycle_step(p, true) == expected,
                  "narrow profile must depend on listing count only");
        }
    }
    std::size_t slot = 0;
    for (auto sigma : {7U, 30U, 90U}) for (auto wick : {7U, 14U, 30U, 60U, 90U, 180U}) {
        auto policy = wide;
        policy["sigma_days"] = sigma;
        policy["wick_days"] = wick;
        const auto mr = parse(policy);
        auto expected = legacy;
        expected["sigma_days"] = sigma;
        expected["wick_days"] = wick;
        check(mr.window_slot == slot++ && mr.fields() == expected, "unique MR window slot and receipt");
    }
    for (const auto& [name, top] : std::array<std::pair<std::string, unsigned>, 2>{
             {{"narrow", 4U}, {"medium", 8U}}}) {
        J base = wide;
        base.update({{"spacing", name}, {"wick_days", 30U}, {"sigma_days", 7U}});
        for (const bool rank : {false, true}) for (const bool expand : {false, true}) {
            auto policy = base;
            policy["wick_rank"] = rank;
            if (expand) policy["spacing"] = name + "_wick";
            const auto mr = parse(policy);
            check(mr.fields().at("wick_rank") == rank && mr.uses_wick_step() == expand,
                  "ranking and widening are independent");
            check(mr.wick_detected(0, 4) && !mr.wick_detected(3, 59), "use only 30-day GRIDWIN1 bit");
            check(mr.cycle_step(7, false) == 3 && mr.cycle_step(7, true) == (expand ? top : 3U),
                  "only a flagged widened grid reaches the ceiling");
            check(parse(mr.fields()).fields() == mr.fields(), "window comparison receipt round trip");
        }
        for (const auto* score : {"abn10", "abn_eqb"}) for (const bool rank : {false, true}) {
            auto policy = base;
            policy.update({{"score", score}, {"wick_rank", rank}});
            const auto mr = parse(policy);
            check(mr.score == score && mr.wick_rank == rank && mr.wick_days == 30 && mr.sigma_days == 7 &&
                  mr.cycle_step(1, true) == top && mr.cycle_step(8, true) == 3 &&
                  parse(mr.fields()).fields() == mr.fields(), "isolated ABN must retain its A/E trading grid");
            for (const auto& delta : J::parse(R"([
                {"wick_days":7}, {"sigma_days":90}, {"spacing":"narrow5"}, {"spacing":"medium_wick"},
                {"venue_mean":true}, {"local_tp":"half"}, {"wick_rank":null}, {"wick_signal":"down"}
            ])")) {
                auto bad = policy;
                bad.merge_patch(delta);
                try { parse(bad); } catch (const grid::Error&) { continue; }
                throw grid::Error("accepted unsupported window ABN: " + delta.dump());
            }
        }
        for (const auto& [formula, factor] : std::array<std::pair<const char*, grid::Rational>, 4>{
                 {{"half", grid::Rational("1.015")}, {"step", grid::Rational("1.03")},
                  {"double", grid::Rational("1.06")}, {"recover", grid::Rational(100) / grid::Rational(97)}}}) {
            auto policy = base;
            policy["local_tp"] = formula;
            const auto mr = parse(policy);
            check(grid::sweep::step_tp_factor(mr.local_tp, grid::Rational(mr.cycle_step(7, false))) == factor,
                  "step TP uses the frozen executable grid");
        }
        base["venue_mean"] = true;
        check(parse(base).venue_mean, "window venue TP mean enabled");
        for (const auto& delta : J::parse(R"([
            {"local_tp":"step"}, {"wick_rank":false}, {"wick_rank":null}, {"spacing":"narrow_wick"},
            {"spacing":"medium_wick"}, {"spacing":"wide"}, {"wick_days":null,"sigma_days":null}
        ])")) {
            auto bad = base;
            bad.merge_patch(delta);
            try { parse(bad); } catch (const grid::Error&) { continue; }
            throw grid::Error("accepted conflicting TP comparison: " + delta.dump());
        }
    }
    for (const auto& delta : J::parse(R"([
        {"wick_days":null}, {"sigma_days":null}, {"wick_days":30.0}, {"sigma_days":true},
        {"wick_days":4294967326}, {"wick_days":21}, {"sigma_days":14}, {"wick_signal":"down"},
        {"spacing":"narrow8"}, {"spacing":null}, {"trail_minimum":false}, {"wick_rank":false}, {"score":"abn10"}
    ])")) {
        auto bad = wide;
        bad["sigma_days"] = 7U;
        bad["wick_days"] = 30U;
        bad.merge_patch(delta);
        try { parse(bad); } catch (const grid::Error&) { continue; }
        throw grid::Error("accepted invalid MR window: " + delta.dump());
    }
}
namespace fs = std::filesystem;
std::string bytes(const fs::path& path) {
    std::ifstream input(path, std::ios::binary);
    check(bool(input), "fixture file missing");
    return {std::istreambuf_iterator<char>(input), std::istreambuf_iterator<char>()};
}
std::string hash(const std::string& value) {
    std::array<unsigned char, SHA256_DIGEST_LENGTH> digest{};
    check(SHA256(reinterpret_cast<const unsigned char*>(value.data()), value.size(), digest.data()) != nullptr, "fixture SHA failed");
    constexpr char digits[] = "0123456789abcdef";
    std::string result;
    for (const auto byte : digest) { result += digits[byte >> 4U]; result += digits[byte & 15U]; }
    return result;
}
J read(const fs::path& path) { return J::parse(bytes(path)); }
void write(const fs::path& path, const J& value) { std::ofstream output(path); output << value.dump(); check(bool(output), "fixture write failed"); }
void replay_paths() {
    std::array<char, 64> pattern{};
    const std::string name = "/tmp/grid-sweep-core-XXXXXX";
    std::copy(name.begin(), name.end(), pattern.begin());
    const auto* created = ::mkdtemp(pattern.data()); check(created != nullptr, "fixture directory creation failed");
    const fs::path root(created);
    struct Cleanup { fs::path path; ~Cleanup() { std::error_code ignored; fs::remove_all(path, ignored); } } cleanup{root};
    constexpr std::int64_t first = 1700000040000;
    const std::array<float, 8> prices {100, 99, 50, 120, 120, 80, 130, 90};
    std::string payload;
    for (std::size_t i = 0; i < prices.size(); ++i) {
        const auto timestamp = static_cast<std::uint64_t>(first + static_cast<std::int64_t>(i) * grid::minute_ms);
        for (unsigned byte = 0; byte < 8; ++byte) payload += static_cast<char>((timestamp >> (byte * 8U)) & 255U);
        const auto bits = std::bit_cast<std::uint32_t>(prices[i]);
        for (unsigned phase = 0; phase < 4; ++phase)
            for (unsigned byte = 0; byte < 4; ++byte) payload += static_cast<char>((bits >> (byte * 8U)) & 255U);
    }
    const auto source_path = root / "source.bin";
    { std::ofstream file(source_path, std::ios::binary); file.write(payload.data(), static_cast<std::streamsize>(payload.size())); }
    J source {{"id", "okx:A\"\\/USDT"}, {"venue", "okx"}, {"symbol", "A\"\\/USDT"}, {"path", source_path.string()},
              {"sha256", hash(payload)}, {"records", prices.size()}, {"first_ms", first},
              {"last_ms", first + static_cast<std::int64_t>(prices.size() - 1) * grid::minute_ms},
              {"rules", {{"price_mode", "tick"}, {"price_tick", "0.01"}, {"amount_tick", "0.1"},
                         {"min_amount", "0.15"}, {"min_cost", "20.0000000000000000001"}}}};
    J plan {{"schema", "grid-research-sweep-plan-v1"}, {"mode", "validation"}, {"sources", J::array({source})},
            {"configurations", J::array({{{"id", "first\"\\"}, {"step_pct", "1"}, {"tp_pct", "10"}},
                                         {{"id", "second"}, {"step_pct", "1.5"}, {"tp_pct", "2"}}})},
            {"threads", 2}, {"block_bytes", 4096}, {"max_timestamp_groups", 1}, {"audit_threads", 2},
            {"reader_buffer_records", 256}, {"trace", true},
            {"runtime_limits", {{"rss_bytes", 0}, {"min_available_bytes", 0}, {"min_free_disk_bytes", 0}, {"max_output_bytes", 0}}}};
    const auto invoke = [&](J member, const std::string& id) {
        const auto path = root / (id + ".json"); write(path, member); return grid::sweep::run(path.string());
    };
    plan["output_dir"] = (root / "eager").string();
    check(invoke(plan, "eager-plan") == 0, "eager replay failed");
    const auto eager = read(root / "eager/summary.json");
    check(eager["chart_mode"] == "eager" && eager["charts_available"] == true && fs::file_size(root / "eager/series.jsonl") > 0,
          "legacy plans must keep eager charts");
    check(eager["configurations"][0]["total"]["buy_count"].get<unsigned>() > 10, "fixture must exercise multiple BUY fills");
    for (const bool nested : {false, true}) {
        auto copy = plan;
        copy["output_dir"] = (root / "invalid-funding").string();
        auto& owner = nested ? copy["configurations"][1] : copy;
        owner["venue_funding_v1"] = {{"okx", "1000"}};
        bool refused = false;
        try { invoke(copy, "invalid-funding"); }
        catch (const grid::Error& error) {
            refused = std::string(error.what()).find("venue funding") != std::string::npos;
        }
        check(refused && !fs::exists(root / "invalid-funding"), "funding must never be ignored by unsupported sweeps");
    }
    for (const bool nested : {false, true}) {
        auto copy = plan;
        copy["output_dir"] = (root / "invalid-delay").string();
        auto& owner = nested ? copy["configurations"][1] : copy;
        for (const auto& value : J::array({true, 1, 0, "false", nullptr})) {
            owner["delay_buy_1m_v1"] = value;
            bool refused = false;
            try { invoke(copy, "invalid-delay"); }
            catch (const grid::Error& error) {
                refused = std::string(error.what()).find("delay_buy_1m_v1") != std::string::npos;
            }
            check(refused && !fs::exists(root / "invalid-delay"), "retired BUY delay must be rejected before replay");
        }
    }
    auto archived = plan;
    archived["output_dir"] = (root / "archived").string();
    archived["delay_buy_1m_v1"] = false;
    check(invoke(archived, "archived") == 0 &&
          read(root / "archived/summary.json")["configurations"] == eager["configurations"],
          "an archived false flag must match omission and stay out of published results");
    {
        std::ifstream trades(root / "eager/trades.jsonl"); std::string line; std::getline(trades, line);
        const auto first_trade = J::parse(line);
        check(first_trade["quantity"] == "3/10" && first_trade["cost"] == "30/1",
              "minimum notional finer than money scale must require the next whole lot");
    }
    plan["chart_mode"] = "on_demand"; plan["scheduler"] = "dynamic"; plan["threads"] = 32;
    plan["output_dir"] = (root / "on-demand").string();
    check(invoke(plan, "on-demand-plan") == 0, "on-demand replay failed");
    const auto demand = read(root / "on-demand/summary.json");
    check(!demand["charts_available"].get<bool>() && fs::file_size(root / "on-demand/series.jsonl") == 0, "on-demand must not collect series");
    check(eager["configurations"] == demand["configurations"] && bytes(root / "eager/pairs.jsonl") == bytes(root / "on-demand/pairs.jsonl"),
          "chart policy and scheduling must preserve all financial totals and pair results");
    check(bytes(root / "eager/trades.jsonl") == bytes(root / "on-demand/trades.jsonl"), "chart policy must preserve canonical trade payloads");
    check(demand["fingerprint"]["pairs_sha256"] == hash(bytes(root / "on-demand/pairs.jsonl")), "pair fingerprint must hash retained exact bytes");
    plan["output_dir"] = (root / "resume").string(); plan["stop_after_blocks"] = 1; plan["checkpoint_seconds"] = 0;
    check(invoke(plan, "stop-plan") == 3, "explicit block stop must checkpoint");
    plan["stop_after_blocks"] = 0; plan["resume"] = true;
    check(invoke(plan, "resume-plan") == 0, "on-demand resume failed");
    const auto resumed = read(root / "resume/summary.json");
    check(resumed["fingerprint"] == demand["fingerprint"] && resumed["checkpoint_count"].get<unsigned>() >= 2,
          "resume must preserve fingerprint and cumulative checkpoint count");
    plan.erase("resume"); plan.erase("stop_after_blocks"); plan.erase("checkpoint_seconds");
    plan["mode"] = "calibration"; plan["trace"] = false; plan["max_records"] = 1000;
    plan["runtime_limits"] = {{"rss_bytes", 2ULL * 1024 * 1024 * 1024}, {"min_available_bytes", 1},
                              {"min_free_disk_bytes", 1}, {"max_output_bytes", 64 * 1024 * 1024}};
    plan["output_dir"] = (root / "batch").string();
    plan["benchmark_variants"] = J::array({{{"id", "static"}, {"scheduler", "static"}, {"keep_results", true}},
                                          {{"id", "dynamic"}, {"scheduler", "dynamic"}, {"keep_results", false}}});
    check(invoke(plan, "batch-plan") == 0, "shared-audit benchmark batch failed");
    const auto batch = read(root / "batch/batch-summary.json");
    check(batch["source_audit_passes"] == 2 && batch["variants"].size() == 2 &&
          batch["variants"][0]["fingerprint"] == batch["variants"][1]["fingerprint"], "batch must audit twice and retain equal exact fingerprints");
    check(fs::exists(root / "batch/static/pairs.jsonl") && !fs::exists(root / "batch/dynamic/pairs.jsonl"), "compact batch must retain only requested details");
    check(read(root / "batch/dynamic/summary.json")["status"] == "COMPLETE_DIAGNOSTIC", "batch member completion requires final source verification");
    plan["output_dir"] = (root / "rejected-batch").string();
    plan["benchmark_variants"][1]["sources"] = J::array();
    bool refused = false;
    try { (void)invoke(plan, "rejected-batch-plan"); } catch (const grid::Error&) { refused = true; }
    check(refused && !fs::exists(root / "rejected-batch"), "batch variants cannot alter frozen sources");
}
void grid_depth_paths() {
    std::array<char, 64> pattern{};
    const std::string name = "/tmp/grid-sweep-depth-XXXXXX";
    std::copy(name.begin(), name.end(), pattern.begin());
    const auto* created = ::mkdtemp(pattern.data()); check(created != nullptr, "depth fixture directory creation failed");
    const fs::path root(created);
    struct Cleanup { fs::path path; ~Cleanup() { std::error_code ignored; fs::remove_all(path, ignored); } } cleanup{root};
    constexpr std::int64_t first = 1700000040000;
    const auto source = [&](const std::string& source_name, const std::vector<float>& prices, const std::string& tick) {
        std::string payload;
        for (std::size_t i = 0; i < prices.size(); ++i) {
            const auto timestamp = static_cast<std::uint64_t>(first + static_cast<std::int64_t>(i) * grid::minute_ms);
            for (unsigned byte = 0; byte < 8; ++byte) payload += static_cast<char>((timestamp >> (byte * 8U)) & 255U);
            const auto bits = std::bit_cast<std::uint32_t>(prices[i]);
            for (unsigned phase = 0; phase < 4; ++phase)
                for (unsigned byte = 0; byte < 4; ++byte) payload += static_cast<char>((bits >> (byte * 8U)) & 255U);
        }
        const auto path = root / (source_name + ".bin");
        { std::ofstream file(path, std::ios::binary); file.write(payload.data(), static_cast<std::streamsize>(payload.size())); }
        return J{{"id", "okx:A/USDT"}, {"venue", "okx"}, {"symbol", "A/USDT"}, {"path", path.string()},
            {"sha256", hash(payload)}, {"records", prices.size()}, {"first_ms", first},
            {"last_ms", first + static_cast<std::int64_t>(prices.size() - 1) * grid::minute_ms},
            {"rules", {{"price_mode", "tick"}, {"price_tick", tick}, {"amount_tick", "1"}, {"min_amount", "1"}, {"min_cost", "0"}}}};
    };
    J configs = J::array();
    for (unsigned depth = 30; depth <= 60; depth += 5)
        configs.push_back({{"id", "depth" + std::to_string(depth)}, {"step_pct", "10"}, {"tp_pct", "10"},
            {"grid_depth_pct", std::to_string(depth)}});
    J plan {{"schema", "grid-research-sweep-plan-v1"}, {"mode", "validation"}, {"matrix_kind", "aggregate_tp_v1"},
        {"statistics_mode", "monthly_v1"}, {"sources", J::array({source("fall", {100, 30, 200, 1}, "1")})},
        {"configurations", configs}, {"threads", 1}, {"block_bytes", 4096}, {"max_timestamp_groups", 1},
        {"audit_threads", 1}, {"trace", true}, {"chart_mode", "on_demand"},
        {"runtime_limits", {{"rss_bytes", 0}, {"min_available_bytes", 0}, {"min_free_disk_bytes", 0}, {"max_output_bytes", 0}}}};
    const auto invoke = [&](J member, const std::string& id) {
        const auto path = root / (id + "-plan.json"); member["output_dir"] = (root / id).string();
        write(path, member); return grid::sweep::run(path.string());
    };
    check(invoke(plan, "sequential") == 0, "all seven depth sequential replay failed");
    const auto baseline = read(root / "sequential/summary.json");
    plan["threads"] = 32; plan["scheduler"] = "dynamic"; plan["max_timestamp_groups"] = 3;
    check(invoke(plan, "parallel") == 0, "all seven depth parallel replay failed");
    check(read(root / "parallel/summary.json")["configurations"] == baseline["configurations"] &&
          bytes(root / "parallel/pairs.jsonl") == bytes(root / "sequential/pairs.jsonl"),
          "depth changes must preserve sequential/parallel exact results across block sizes");
    // Decimal levels at 10%, rounded down to tick 1: 100,90,81,72,65,59,53,47,43.
    constexpr std::array<unsigned, 7> buy_counts{4, 5, 5, 6, 7, 8, 9};
    constexpr std::array<unsigned, 7> spent{343, 408, 408, 467, 520, 567, 610};
    constexpr std::array<unsigned, 7> sell_prices{95, 90, 90, 86, 82, 78, 75};
    plan["max_timestamp_groups"] = 1; plan["stop_after_blocks"] = 2; plan["checkpoint_seconds"] = 0;
    check(invoke(plan, "resume") == 3, "depth checkpoint stop failed");
    const auto before_sell = read(root / "resume/checkpoint.latest.json");
    for (std::size_t i = 0; i < buy_counts.size(); ++i) {
        const auto& state = before_sell["configurations"][i];
        check(state["grid_depth_pct"] == std::to_string(30 + i * 5) + "/1" &&
              state["pairs"][0]["metrics"]["buy_count"] == buy_counts[i] &&
              state["pairs"][0]["metrics"]["spent"] == std::to_string(spent[i]) + "/1" &&
              state["pairs"][0]["buy"] == "0/1" &&
              state["pairs"][0]["sell"] == std::to_string(sell_prices[i]) + "/1",
              "each depth must stop at the correct rounded level and keep the open basket SELL");
    }
    plan["resume"] = true; plan["stop_after_blocks"] = 3;
    check(invoke(plan, "resume") == 3, "depth checkpoint after SELL failed");
    const auto after_sell = read(root / "resume/checkpoint.latest.json");
    for (std::size_t i = 0; i < sell_prices.size(); ++i)
        check(after_sell["configurations"][i]["pairs"][0]["anchor"] == std::to_string(sell_prices[i]) + "/1",
              "coin SELL must anchor the next depth boundary to its execution price, not observed 200");
    plan["stop_after_blocks"] = 0;
    check(invoke(plan, "resume") == 0, "all seven depths checkpoint resume failed");
    check(read(root / "resume/summary.json")["configurations"] == baseline["configurations"] &&
          bytes(root / "resume/trades.jsonl") == bytes(root / "sequential/trades.jsonl"),
          "depth checkpoint resume must preserve every trade and exact financial output");

    auto legacy = plan; legacy.erase("resume"); legacy.erase("stop_after_blocks"); legacy.erase("checkpoint_seconds");
    legacy["configurations"] = J::array({configs.back()}); legacy["configurations"][0].erase("grid_depth_pct");
    check(invoke(legacy, "legacy") == 0, "legacy default depth replay failed");
    legacy["configurations"][0]["grid_depth_pct"] = "60";
    check(invoke(legacy, "explicit60") == 0, "explicit sixty percent replay failed");
    auto explicit_results = read(root / "explicit60/summary.json")["configurations"];
    explicit_results[0].erase("grid_depth_pct");
    check(explicit_results == read(root / "legacy/summary.json")["configurations"] &&
          bytes(root / "legacy/trades.jsonl") == bytes(root / "explicit60/trades.jsonl") &&
          bytes(root / "legacy/pairs.jsonl") == bytes(root / "explicit60/pairs.jsonl"),
          "explicit 60 percent must preserve legacy exact outcomes and canonical trade bytes");

    auto boundary = legacy;
    boundary["sources"] = J::array({source("boundary", {100, 70, 69, 1}, "10")});
    boundary["configurations"][0]["step_pct"] = "1";
    boundary["configurations"][0]["grid_depth_pct"] = "30";
    check(invoke(boundary, "boundary") == 0, "rounded boundary replay failed");
    std::ifstream trades(root / "boundary/trades.jsonl"); std::string line; unsigned count = 0;
    while (std::getline(trades, line)) {
        const auto trade = J::parse(line); ++count;
        check(trade["side"] == "BUY", "boundary fixture unexpectedly sold");
        if (trade["price"] == "70/1") check(trade["timestamp_ms"] == first + 2 * grid::minute_ms,
            "BUY at exact floor must wait for a strict source crossing");
    }
    check(count == 4, "rounding duplicates must be skipped and no BUY below the floor created");

    auto exit = boundary;
    exit["sources"] = J::array({source("scoped", {100, 104, 104, 1}, "1")});
    exit["configurations"][0]["step_pct"] = "10"; exit["configurations"][0]["tp_pct"] = "15";
    exit["configurations"][0]["global_tp_pct"] = "2";
    exit["stop_after_blocks"] = 3; exit["checkpoint_seconds"] = 0;
    check(invoke(exit, "scoped") == 3, "aggregate exit depth fixture failed");
    const auto scoped = read(root / "scoped/checkpoint.latest.json")["configurations"][0];
    check(scoped["pairs"][0]["anchor"] == "104/1" && scoped["pairs"][0]["metrics"]["buy_count"] == 2,
          "aggregate exit must reseed on the next observed price and refresh its depth anchor");
    exit["stop_after_blocks"] = 0; exit["resume"] = true;
    check(invoke(exit, "scoped") == 0, "aggregate depth fixture continuation failed");
    check(read(root / "scoped/summary.json")["configurations"][0]["total"]["buy_count"] == 5,
          "new aggregate-cycle floor must use 104 times 0.7, admitting 93,84,75 only");

    auto invalid = legacy;
    for (const auto& value : J::array({"25", "31", "65", "-30", "30.1", 30, nullptr})) {
        invalid["configurations"][0]["grid_depth_pct"] = value;
        bool refused = false;
        try { (void)invoke(invalid, "invalid"); } catch (const std::exception&) { refused = true; }
        check(refused && !fs::exists(root / "invalid"), "invalid depth must be rejected before output creation");
    }
    legacy["stop_after_blocks"] = 1; legacy["checkpoint_seconds"] = 0;
    check(invoke(legacy, "changed-depth") == 3, "depth identity checkpoint failed");
    legacy["resume"] = true; legacy["stop_after_blocks"] = 0; legacy["configurations"][0]["grid_depth_pct"] = "30";
    bool refused = false;
    try { refused = invoke(legacy, "changed-depth") != 0; } catch (const std::exception&) { refused = true; }
    check(refused && !fs::exists(root / "changed-depth/summary.json"), "checkpoint cannot resume under changed grid depth");
}
void aggregate_tp_paths() {
    std::array<char, 64> pattern{};
    const std::string name = "/tmp/grid-sweep-aggregate-XXXXXX";
    std::copy(name.begin(), name.end(), pattern.begin());
    const auto* created = ::mkdtemp(pattern.data()); check(created != nullptr, "aggregate fixture directory creation failed");
    const fs::path root(created);
    struct Cleanup { fs::path path; ~Cleanup() { std::error_code ignored; fs::remove_all(path, ignored); } } cleanup{root};
    constexpr std::int64_t first = 1700000040000;
    const auto source = [&](const std::string& venue, const std::string& symbol, const std::vector<float>& prices) {
        std::string payload;
        for (std::size_t i = 0; i < prices.size(); ++i) {
            const auto timestamp = static_cast<std::uint64_t>(first + static_cast<std::int64_t>(i) * grid::minute_ms);
            for (unsigned byte = 0; byte < 8; ++byte) payload += static_cast<char>((timestamp >> (byte * 8U)) & 255U);
            const auto bits = std::bit_cast<std::uint32_t>(prices[i]);
            for (unsigned phase = 0; phase < 4; ++phase)
                for (unsigned byte = 0; byte < 4; ++byte) payload += static_cast<char>((bits >> (byte * 8U)) & 255U);
        }
        const auto path = root / (venue + "-" + symbol + ".bin");
        { std::ofstream file(path, std::ios::binary); file.write(payload.data(), static_cast<std::streamsize>(payload.size())); }
        return J{{"id", venue + ":" + symbol + "/USDT"}, {"venue", venue}, {"symbol", symbol + "/USDT"},
            {"path", path.string()}, {"sha256", hash(payload)}, {"records", prices.size()}, {"first_ms", first},
            {"last_ms", first + static_cast<std::int64_t>(prices.size() - 1) * grid::minute_ms},
            {"rules", {{"price_mode", "tick"}, {"price_tick", "0.01"}, {"amount_tick", "1"}, {"min_amount", "1"}, {"min_cost", "0"}}}};
    };
    J plan {{"schema", "grid-research-sweep-plan-v1"}, {"mode", "validation"}, {"matrix_kind", "aggregate_tp_v1"},
        {"statistics_mode", "monthly_v1"},
        {"sources", J::array({source("okx", "A", {499, 523, 523}), source("gate", "B", {499})})},
        {"configurations", J::array({{{"id", "both"}, {"step_pct", "1"}, {"tp_pct", "15"},
                                      {"exchange_tp_pct", "2"}, {"global_tp_pct", "2"}}})},
        {"threads", 32}, {"scheduler", "dynamic"}, {"block_bytes", 4096}, {"max_timestamp_groups", 1},
        {"audit_threads", 2}, {"reader_buffer_records", 256}, {"trace", true}, {"chart_mode", "on_demand"},
        {"runtime_limits", {{"rss_bytes", 0}, {"min_available_bytes", 0}, {"min_free_disk_bytes", 0}, {"max_output_bytes", 0}}}};
    const auto invoke = [&](J member, const std::string& id) {
        const auto path = root / (id + "-plan.json"); member["output_dir"] = (root / id).string();
        write(path, member); return grid::sweep::run(path.string());
    };
    check(invoke(plan, "global") == 0, "aggregate global replay failed");
    const auto summary = read(root / "global/summary.json");
    check(!summary.contains("statistics_calendar_scope") &&
          summary["configurations"][0]["performance"]["venues"][0]["overall"]["end_ms"] ==
              summary["configurations"][0]["performance"]["total"]["overall"]["end_ms"],
          "legacy stale-quote replay must retain its shared monthly calendar");
    const auto& result = summary.at("configurations").at(0);
    const auto& overall = result.at("performance").at("total").at("overall");
    check(overall["net_profit_closed"] == "5489/250" && overall["net_loss_closed"] == "499/250" &&
          !overall.contains("profit_factor") && !overall.contains("profit_factor_status") &&
          overall["sample_months"] == 0 && overall["sharpe_status"] == "insufficient_months" &&
          overall["spent"] == "523/1" && overall["peak_spent"] == "998/1",
          "monthly results must allocate both fees to closed positions and retain open exposure");
    check(result["total"]["realized_gross"] == "24/1" && result["total"]["fees"] == "2543/500" &&
          result["total"]["total_pnl"] == "9457/500" && result["total"]["peak_spent"] == "998/1",
          "global equality threshold must include exact buy and exit fees and pre-exit simultaneous peak");
    check(result["total"]["buy_count"] == 3 && result["total"]["sell_count"] == 2 &&
          result["aggregate_cycles"]["global"]["completed_count"] == 1,
          "global exit must own simultaneous venue signals without double fills");
    check(result["aggregate_cycles"]["global"]["baseline_realized_gross"] == "24/1" &&
          result["aggregate_cycles"]["global"]["baseline_fees"] == "101/25" &&
          result["aggregate_cycles"]["global"]["peak_spent"] == "523/1", "global cycle baselines must exclude its new seed fee");
    check(result["pair_fingerprint"]["sha256"] == summary["fingerprint"]["pairs_sha256"] &&
          result["pair_fingerprint"]["rows"] == 2 &&
          result["pair_fingerprint"]["bytes"] == fs::file_size(root / "global/pairs.jsonl"), "per-config fingerprint must bind exact pair details");
    {
        std::ifstream input(root / "global/trades.jsonl"); std::string line; unsigned stale_exits = 0, new_seeds = 0;
        while (std::getline(input, line)) {
            const auto trade = J::parse(line);
            if (trade.contains("exit_scope")) {
                check(trade["exit_scope"] == "global" && trade["timestamp_ms"] == first + grid::minute_ms,
                      "global priority and modeled execution timestamp");
                if (trade["source_id"] == "gate:B/USDT") {
                    check(trade["quote_timestamp_ms"] == first + 3000 && trade["price"] == "499/1", "EOF exit must retain stale quote timestamp and price");
                    ++stale_exits;
                }
            }
            if (trade["side"] == "BUY" && trade["timestamp_ms"].get<std::int64_t>() > first) {
                check(trade["timestamp_ms"] == first + grid::minute_ms + 1000 && trade["source_id"] == "okx:A/USDT" &&
                      trade["price"] == "523/1", "new seed must wait for next real point, including the next OHLC phase");
                ++new_seeds;
            }
        }
        check(stale_exits == 1 && new_seeds == 1, "stale position must close once and never rebuy without an observation");
    }
    plan["stop_after_blocks"] = 2; plan["checkpoint_seconds"] = 0;
    check(invoke(plan, "resume") == 3, "aggregate checkpoint stop failed");
    plan["stop_after_blocks"] = 0; plan["resume"] = true;
    check(invoke(plan, "resume") == 0, "aggregate checkpoint restore failed");
    check(read(root / "resume/summary.json")["fingerprint"] == summary["fingerprint"], "aggregate cycle and stale reseed restoration must be exact");
    plan.erase("resume"); plan.erase("stop_after_blocks"); plan.erase("checkpoint_seconds");
    plan["chart_mode"] = "eager"; plan["chart_pair_source_id"] = "gate:B/USDT";
    check(invoke(plan, "pair-chart") == 0, "aggregate pair graph replay failed");
    check(read(root / "pair-chart/summary.json")["fingerprint"] == summary["fingerprint"], "pair chart must not change financial results or fingerprints");
    {
        std::ifstream input(root / "pair-chart/series.jsonl"); std::string line; bool observed_exit = false;
        while (std::getline(input, line)) {
            const auto row = J::parse(line);
            if (row["scope"] == "pair:gate:B/USDT" && row["spent_min"] == "0/1" && row["pnl_min"] == "-499/250")
                observed_exit = true;
        }
        check(observed_exit, "pair chart must include externally triggered stale-price closure");
    }
    plan["chart_mode"] = "on_demand"; plan.erase("chart_pair_source_id");
    plan["configurations"][0]["global_tp_pct"] = nullptr;
    plan["sources"][0] = source("okx", "C", {499, 511, 511});
    check(invoke(plan, "venue") == 0, "venue aggregate replay failed");
    const auto venue = read(root / "venue/summary.json")["configurations"][0];
    check(venue["total"]["sell_count"] == 1 && venue["aggregate_cycles"]["global"]["completed_count"] == 0 &&
          venue["aggregate_cycles"]["global"]["baseline_realized_gross"] == "0/1" &&
          venue["aggregate_cycles"]["venues"][0]["completed_count"] == 0 &&
          venue["aggregate_cycles"]["venues"][1]["completed_count"] == 1,
          "venue exit must reset only its own cycle and retain global realized history");
    plan["trace"] = false; plan["keep_results"] = false;
    check(invoke(plan, "compact") == 0 && !fs::exists(root / "compact/pairs.jsonl"), "aggregate compact result must omit pair detail files");
    check(read(root / "compact/summary.json")["configurations"] == J::array({venue}), "compact results must preserve exact totals and per-config detail fingerprint");
    const auto compact = read(root / "compact/summary.json")["fingerprint"];
    auto binding = venue["pair_fingerprint"]; binding["config_id"] = venue["id"];
    check(compact["pairs_hash_scope"] == "per_configuration" && !compact.contains("pairs_sha256") &&
          compact["pairs_fingerprints_sha256"] == hash(J::array({binding}).dump()) &&
          compact["pairs_bytes"] == binding["bytes"], "compact manifest must bind exact ordered per-config fingerprints");
    plan["trade_render_cache"] = false;
    plan["grid_level_cache"] = false;
    check(invoke(plan, "uncached") == 0 && read(root / "uncached/summary.json")["configurations"] == J::array({venue}),
          "trade text cache must preserve every exact result and trade digest");
    plan.erase("trade_render_cache");
    plan.erase("grid_level_cache");
    {
        auto directional = plan;
        directional["sources"] = J::array({source("okx", "Extrema", {100, 105, 102, 105, 102, 105, 102})});
        directional["configurations"][0]["step_pct"] = "10";
        directional["configurations"][0]["exchange_tp_pct"] = nullptr;
        directional["configurations"][0]["global_tp_pct"] = nullptr;
        directional["chart_mode"] = "eager";
        check(invoke(directional, "directional") == 0, "price-only directional replay failed");
        const auto direction_result = read(root / "directional/summary.json")["configurations"][0];
        const auto& total = direction_result["total"];
        check(total["buy_count"] == 1 && total["sell_count"] == 0 && total["total_pnl"] == "9/5" &&
              total["max_drawdown"] == "3/1" && total["max_drawdown_ms"] == first + 2 * grid::minute_ms &&
              total["peak_spent_ms"] == first && total["longest_hold_ms"] == 6 * grid::minute_ms + 3000,
              "no-trade rises, falls and ties must preserve exact extrema and their first dates");
        directional["stop_after_blocks"] = 3; directional["checkpoint_seconds"] = 0;
        check(invoke(directional, "directional-resume") == 3, "directional checkpoint failed");
        directional["stop_after_blocks"] = 0; directional["resume"] = true;
        check(invoke(directional, "directional-resume") == 0 &&
              read(root / "directional-resume/summary.json")["configurations"][0] == direction_result,
              "restored directional extrema must keep the original first-occurrence dates");
    }
    {
        auto successive = plan;
        successive["sources"] = J::array({source("gate", "First", {100, 103, 103}), source("okx", "Second", {100, 100, 104})});
        successive["configurations"][0]["exchange_tp_pct"] = "2";
        successive["configurations"][0]["global_tp_pct"] = "2";
        successive["trace"] = true;
        check(invoke(successive, "successive") == 0, "venue then global replay failed");
        const auto successive_result = read(root / "successive/summary.json")["configurations"][0];
        const auto& total = successive_result["total"];
        check(total["buy_count"] == 5 && total["sell_count"] == 3 && total["realized_gross"] == "7/1" &&
              total["fees"] == "41/25" && total["total_pnl"] == "134/25" && total["peak_spent"] == "207/1" &&
              successive_result["aggregate_cycles"]["global"]["last_exit_ms"] == first + 2 * grid::minute_ms,
              "venue sale, reseed fees and a new peak must refresh the later global value boundary");
        std::ifstream trades(root / "successive/trades.jsonl"); std::string line;
        unsigned venue_sales = 0, global_sales = 0;
        while (std::getline(trades, line)) {
            const auto trade = J::parse(line);
            if (!trade.contains("exit_scope")) continue;
            if (trade["exit_scope"] == "venue") {
                ++venue_sales;
                check(trade["timestamp_ms"] == first + grid::minute_ms, "venue exit timing changed");
            } else {
                ++global_sales;
                check(trade["timestamp_ms"] == first + 2 * grid::minute_ms, "global exit must wait for its exact later threshold");
            }
        }
        check(venue_sales == 1 && global_sales == 2, "aggregate exits must retain scope ownership and trade counts");
        successive["stop_after_blocks"] = 2; successive["checkpoint_seconds"] = 0;
        check(invoke(successive, "successive-resume") == 3, "venue-cycle checkpoint failed");
        successive["stop_after_blocks"] = 0; successive["resume"] = true;
        check(invoke(successive, "successive-resume") == 0 &&
              read(root / "successive-resume/summary.json")["configurations"][0] == successive_result &&
              bytes(root / "successive-resume/trades.jsonl") == bytes(root / "successive/trades.jsonl"),
              "restore after venue exit must rebuild the exact global cutoff and preserve all trade bytes");
    }
    plan["configurations"][0]["exchange_tp_pct"] = "2.25";
    bool refused = false;
    try { (void)invoke(plan, "bad-step"); } catch (const grid::Error&) { refused = true; }
    check(refused && !fs::exists(root / "bad-step"), "aggregate TP must reject values outside the approved half-point matrix");
    plan["configurations"][0]["exchange_tp_pct"] = "2"; plan["mode"] = "matrix_batch";
    plan["runtime_limits"] = {{"rss_bytes", 2ULL * 1024 * 1024 * 1024}, {"min_available_bytes", 1},
                              {"min_free_disk_bytes", 1}, {"max_output_bytes", 64 * 1024 * 1024}};
    refused = false;
    try { (void)invoke(plan, "missing-venues"); } catch (const grid::Error&) { refused = true; }
    check(refused && !fs::exists(root / "missing-venues"), "matrix batch must require all seven venues");
    for (const auto* venue_id : {"bingx", "bitfinex", "htx", "kucoin", "xt"})
        plan["sources"].push_back(source(venue_id, "D", {499}));
    check(invoke(plan, "matrix-batch") == 0 && read(root / "matrix-batch/summary.json")["status"] == "COMPLETE_BATCH",
          "bounded seven-venue matrix batch must complete full source histories");
    plan["max_records"] = 1; refused = false;
    try { (void)invoke(plan, "truncated-batch"); } catch (const grid::Error&) { refused = true; }
    check(refused && !fs::exists(root / "truncated-batch"), "matrix batch must reject diagnostic history truncation");
}
void full_wick_grid_recovery(const fs::path& root) {
    // Two BUYs at 90 and 81. After the minimum changes to 1.5, only the
    // upper wick crosses the SELL at 98.33. Both units must sell at once.
    constexpr std::int64_t start = 1704067200000, minute = grid::minute_ms;
    const auto append = [](std::string& data, std::uint64_t value, unsigned size) {
        for (unsigned i = 0; i < size; ++i) data += static_cast<char>((value >> (8 * i)) & 255U);
    };
    std::string bars;
    constexpr std::array<float, 8> prices = {100, 79, 79, 97, 97, 60, 60, 111};
    for (std::size_t i = 0; i < prices.size(); ++i) {
        append(bars, start + i * minute, 8);
        for (unsigned phase = 0; phase < 4; ++phase)
            append(bars, std::bit_cast<std::uint32_t>(i == 3 && phase == 1 ? 99.F : prices[i]), 4);
    }
    std::ofstream(root / "wick.bin", std::ios::binary) << bars;
    const J rules{{"price_mode","tick"},{"price_tick","0.01"},{"amount_tick","1"},{"min_amount","1"},{"min_cost","0"}};
    const J market{{"id","gate:A/USDT"},{"venue","gate"},{"symbol","A/USDT"},{"rules",rules},
        {"path",(root / "wick.bin").string()},{"sha256",hash(bars)},{"records",prices.size()},
        {"first_ms",start},{"last_ms",start + 7 * minute}};
    J events = J::array({{{"id",market.at("id")},{"sha256",hash(bars)},{"at_ms",start},{"rules",rules},
        {"block_buy",false},{"cancel",false}}});
    auto change = events.front();
    change.update({{"at_ms",start + 2 * minute},{"cancel",true}});
    change["rules"].update({{"amount_tick","0.1"},{"min_amount","1.5"}});
    events.push_back(change);

    // One completed hourly selection observation in the v1 cache format.
    J item = market;
    item.update({{"base","A"},{"quote","USDT"},{"trade",true},{"topology",true}});
    const auto manifest = J::array({item});
    const auto feature_plan = hash("wick-grid");
    const auto metadata = J{{"schema","grid-portfolio-selection-cache-v1"},{"plan_sha256",feature_plan},
        {"source_manifest_sha256",hash(manifest.dump())},{"sources",manifest},{"start_ms",start},
        {"end_ms",start + 60 * minute},{"frame_count",1},{"trade_source_ids",J::array({market.at("id")})}}.dump();
    std::string cache = "GRSFTR01";
    append(cache, metadata.size(), 4); append(cache, 40, 4); append(cache, 1, 8);
    append(cache, 1, 4); append(cache, 0, 4); cache += metadata;
    for (auto v : {1U, 1U, std::bit_cast<std::uint32_t>(100.F), 15U}) append(cache, v, 4);
    for (auto v : {0.3, 0.1, 0.2}) append(cache, std::bit_cast<std::uint64_t>(v), 8);
    std::ofstream(root / "wick.features", std::ios::binary) << cache;
    auto plan = J::parse(R"({
        "schema":"grid-research-sweep-plan-v2","mode":"validation","threads":1,"block_bytes":4096,
        "max_timestamp_groups":1,"trace":true,"chart_mode":"on_demand","summary_stdout":false,
        "matrix_kind":"aggregate_tp_v1","statistics_mode":"monthly_v1","balance_statistics":"daily",
        "execution_model":"limit_orders_v1","result_output":"framed_msgpack_v1",
        "buy_age_tp_study_v1":true,"grid_buy_policy_v2":"skip","single_daily_v1":true,
        "release_closed_pairs_on_global_tp_v1":true,"release_closed_pairs_on_venue_tp_v1":true,
        "reprice_sell_on_scope_tp_v1":true,"reprice_sell_on_new_minute_v1":true,
        "record_exit_episodes_v1":true,"record_tp_sell_wait_v1":true,"record_tp_signals_v1":true,
        "runtime_limits":{"rss_bytes":0,"min_available_bytes":0,"min_free_disk_bytes":0,"max_output_bytes":0},
        "configurations":[{"id":"wick","step_pct":"10","tp_pct":"15","grid_depth_pct":"60",
          "exchange_tp_pct":"2","global_tp_pct":"2","record_portfolio_phases_v1":true,"equity_tp_v1":true,
          "portfolio_selection_v1":{"top_k":20,"weight":"fixed","score":"protected"},
          "prepost_full_grid_v1":true,"independent_minute_tp_cycles_v1":true,"tp_freshness_v1":"last_known_capped",
          "venue_funding_v1":{"gate":"2000"},"mr_v1":{"lower_entry":true,"trail_minutes":5,"confirm_minutes":15,
          "wick_minimum":true,"carry_gaps":true}}]})");
    plan["sources"] = J::array({market});
    plan["market_rules_v1"] = {{"policy","B1"},{"events",events},{"sha256",hash(events.dump())}};
    plan["selection_features"] = {{"path",(root / "wick.features").string()},
        {"sha256",hash(cache)},{"plan_sha256",feature_plan}};
    const auto invoke = [&](const char* name, unsigned stop, bool resume) {
        plan.update({{"output_dir",(root / name).string()},{"stop_after_blocks",stop},{"resume",resume}});
        write(root / "wick.json", plan);
        return grid::sweep::run((root / "wick.json").string());
    };
    check(invoke("full", 0, false) == 0 && invoke("pause", 4, false) == 3, "full wick SELL fixture failed");
    const auto latest = root / "pause/checkpoint.latest.json";
    const auto snapshot = bytes(latest);
    const auto pair = read(latest).at("configurations").front().at("pairs").front();
    check(pair.at("metrics").at("sell_count") == 1 && pair.at("quantity") == "0/1" &&
          pair.at("accepted_sell_lots") == "0" &&
          !pair.contains("released_since_post_v1"), "wick SELL left an unfilled remainder");
    // A valid checksum must not make an old partial-fill checkpoint resumable.
    auto payload = snapshot.substr(0, snapshot.rfind("],\"payload_sha256\":\""));
    payload.insert(payload.find("\"accepted_sell_lots\":"), R"("released_since_post_v1":"1",)");
    std::ofstream(latest) << payload << "],\"payload_sha256\":\"" << hash(payload) << "\"}\n";
    fs::remove(latest.parent_path() / "checkpoint.previous.json");
    std::string error;
    try { (void)invoke("pause", 0, true); } catch (const std::exception& e) { error = e.what(); }
    check(error.find("partial SELL checkpoint") != std::string::npos, "accepted partial SELL checkpoint");
    std::ofstream(latest) << snapshot;
    check(invoke("pause", 0, true) == 0, "full wick SELL checkpoint recovery failed");
    for (const auto* file : {"trades.jsonl", "series.bin", "configurations.bin"})
        check(bytes(root / "pause" / file) == bytes(root / "full" / file), "full wick SELL restart changed output");
}
void venue_calendar_paths() {
    std::array<char, 64> pattern{};
    const std::string name = "/tmp/grid-sweep-calendar-XXXXXX";
    std::copy(name.begin(), name.end(), pattern.begin());
    const auto* created = ::mkdtemp(pattern.data()); check(created != nullptr, "calendar fixture directory creation failed");
    const fs::path root(created);
    struct Cleanup { fs::path path; ~Cleanup() { std::error_code ignored; fs::remove_all(path, ignored); } } cleanup{root};
    full_wick_grid_recovery(root);
    constexpr std::int64_t jan15 = 1705276800000, feb1 = 1706745600000, feb15 = 1707955200000;
    constexpr std::int64_t mar1 = 1709251200000, mar15 = 1710460800000;
    constexpr std::int64_t apr1 = 1711929600000, apr15 = 1713139200000;
    const auto source = [&](const std::string& venue, const std::vector<std::int64_t>& timestamps,
                            const std::vector<float>& prices = {}, const std::string& symbol = "A") {
        std::string payload;
        check(prices.empty() || prices.size() == timestamps.size(), "calendar fixture price count mismatch");
        std::size_t index = 0;
        for (const auto value : timestamps) {
            const auto timestamp = static_cast<std::uint64_t>(value);
            const auto bits = std::bit_cast<std::uint32_t>(prices.empty() ? 100.0F : prices[index]);
            for (unsigned byte = 0; byte < 8; ++byte) payload += static_cast<char>((timestamp >> (byte * 8U)) & 255U);
            for (unsigned phase = 0; phase < 4; ++phase)
                for (unsigned byte = 0; byte < 4; ++byte) payload += static_cast<char>((bits >> (byte * 8U)) & 255U);
            ++index;
        }
        const auto path = root / (venue + "-" + symbol + ".bin");
        { std::ofstream file(path, std::ios::binary); file.write(payload.data(), static_cast<std::streamsize>(payload.size())); }
        return J{{"id", venue + ":" + symbol + "/USDT"}, {"venue", venue}, {"symbol", symbol + "/USDT"},
            {"path", path.string()}, {"sha256", hash(payload)}, {"records", timestamps.size()},
            {"first_ms", timestamps.front()}, {"last_ms", timestamps.back()},
            {"rules", {{"price_mode", "tick"}, {"price_tick", "0.01"}, {"amount_tick", "1"},
                       {"min_amount", "1"}, {"min_cost", "0"}}}};
    };
    std::vector<std::int64_t> full_february;
    for (auto timestamp = feb1; timestamp < mar1; timestamp += grid::minute_ms) full_february.push_back(timestamp);
    const J source_ids = J::array({"bingx:A/USDT", "gate:A/USDT", "htx:A/USDT", "kucoin:A/USDT", "okx:A/USDT"});
    J plan {{"schema", "grid-research-sweep-plan-v1"}, {"mode", "validation"},
        {"matrix_kind", "aggregate_tp_v1"}, {"statistics_mode", "monthly_v1"},
        {"source_selection", {{"history_policy", "gap_free_own_span"},
            {"manifest_sha256", std::string(64, '0')},
            {"expected_venues", J::array({"bingx", "gate", "htx", "kucoin", "okx"})},
            {"source_ids", source_ids}, {"selected_source_ids", source_ids}}},
        {"sources", J::array({source("htx", full_february),
                              source("bingx", {mar15}), source("gate", {feb15}),
                              source("okx", {jan15}), source("kucoin", {apr15})})},
        {"configurations", J::array({{{"id", "a"}, {"step_pct", "1"}, {"tp_pct", "8"}},
                                     {{"id", "b"}, {"step_pct", "2"}, {"tp_pct", "8"}}})},
        {"start_ms", feb1}, {"end_ms", apr1}, {"threads", 1}, {"block_bytes", 1024 * 1024},
        {"max_timestamp_groups", 256}, {"audit_threads", 2}, {"reader_buffer_records", 256},
        {"trace", false}, {"chart_mode", "on_demand"}, {"summary_stdout", false},
        {"runtime_limits", {{"rss_bytes", 0}, {"min_available_bytes", 0},
                             {"min_free_disk_bytes", 0}, {"max_output_bytes", 0}}}};
    const auto invoke = [&](J member, const std::string& id) {
        const auto path = root / (id + "-plan.json"); member["output_dir"] = (root / id).string();
        write(path, member); return grid::sweep::run(path.string());
    };
    {
        auto test = plan;
        test["start_ms"] = mar1 - 2 * grid::minute_ms;
        test["end_ms"] = mar1 + 4 * grid::minute_ms;
        test["max_timestamp_groups"] = 1;
        test["sources"].push_back(source("gate", {mar1 - grid::minute_ms, mar1,
            mar1 + grid::minute_ms, mar1 + 2 * grid::minute_ms}, {100, 90, 92, 120}, "MIN"));
        for (const auto key : {"source_ids", "selected_source_ids"}) {
            auto& ids = test["source_selection"][key];
            ids.push_back("gate:MIN/USDT");
            std::sort(ids.begin(), ids.end());
        }
        test["balance_statistics"] = "daily";
        test["execution_model"] = "limit_orders_v1";
        check(invoke(test, "daily") == 0, "daily LIMIT reference failed");
        test["minute_balances_v1"] = true;
        check(invoke(test, "minute") == 0, "minute LIMIT replay failed");
        const auto result = read(root / "minute/summary.json");
        const auto& info = result.at("minute_balances_v1");
        const auto raw = bytes(root / "minute/minutes.bin.zst");
        check(info.at("bytes") == raw.size() && info.at("sha256") == hash(raw) &&
              raw.substr(8, 4) == "GMR1" && info.at("frames") == 10 && info.at("rows") == 24,
              "minute digest, frame count or partial-day span");
        check(result["configurations"] == read(root / "daily/summary.json")["configurations"] &&
              bytes(root / "daily/series.bin") == bytes(root / "minute/series.bin"),
              "minute observer must preserve daily results byte for byte");
        test["stop_after_blocks"] = 4;
        check(invoke(test, "minutes-resume") == 3, "minute checkpoint failed");
        const auto resumed = root / "minutes-resume/minutes.bin.zst";
        check(fs::file_size(resumed) > 0, "minute checkpoint lacks committed prefix");
        const auto latest = root / "minutes-resume/checkpoint.latest.json";
        const auto snapshot = bytes(latest);
        const auto cutoff = snapshot.rfind("],\"payload_sha256\":\"");
        const auto payload = snapshot.substr(0, cutoff);
        const auto parsed = J::parse(snapshot);
        check(cutoff != std::string::npos && parsed.at("payload_sha256") == hash(payload) &&
              parsed.at("configurations").size() == 2, "checkpoint must still be signed, ordinary JSON");
        const auto sign = [](const std::string& data) {
            return data + "],\"payload_sha256\":\"" + hash(data) + "\"}\n";
        };
        // Recompute a valid digest for malformed rows. Recovery must also
        // enforce the configuration framing and the exact distribution itself.
        const auto invalid = [&](const std::string& id, const std::string& replacement) {
            fs::copy(latest.parent_path(), root / id, fs::copy_options::recursive);
            fs::remove(root / id / "checkpoint.previous.json");
            std::ofstream(root / id / "checkpoint.latest.json") << replacement;
            auto replay = test;
            replay["stop_after_blocks"] = 0;
            replay["resume"] = true;
            bool rejected = false;
            try { rejected = invoke(replay, id) != 0; } catch (const std::exception&) { rejected = true; }
            check(rejected && !fs::exists(root / id / "summary.json"), "accepted malformed checkpoint");
        };
        const auto between = payload.find("},\n{");
        const auto first_value = payload.find("[\n[\"");
        check(between != std::string::npos && first_value != std::string::npos,
              "fixture lacks configuration separator or nonempty streamed histogram");
        invalid("missing-comma", sign(std::string(payload).erase(between + 1, 1)));
        invalid("trailing-comma", sign(std::string(payload).insert(payload.size() - 1, ",")));
        invalid("zero-duration", sign(std::string(payload).insert(first_value + 2, "[\"0\",0],")));
        invalid("large-chunk", sign(std::string(payload).insert(first_value + 2, 81920, '0')));
        invalid("incorrect-hash", std::string(snapshot).replace(cutoff + 20, 64, 64, '0'));
        // Single-line v1 snapshots from earlier builds must retain their
        // original checksum and exact financial semantics on recovery.
        auto legacy = test;
        check(invoke(legacy, "minute-legacy") == 3, "legacy fixture pause failed");
        const auto legacy_path = root / "minute-legacy/checkpoint.latest.json";
        const auto legacy_input = bytes(legacy_path);
        const auto legacy_json = J::parse(legacy_input);
        auto legacy_data = legacy_input.substr(0, legacy_input.find('\n') + 1);
        for (const auto& config : legacy_json.at("configurations"))
            legacy_data += config.dump() + (&config == &legacy_json.at("configurations").back() ? "\n" : ",\n");
        std::ofstream(legacy_path) << sign(legacy_data);
        fs::remove(legacy_path.parent_path() / "checkpoint.previous.json");
        legacy["stop_after_blocks"] = 0;
        legacy["resume"] = true;
        check(invoke(legacy, "minute-legacy") == 0 && bytes(root / "minute-legacy/minutes.bin.zst") == raw &&
              read(root / "minute-legacy/summary.json")["configurations"] == result["configurations"],
              "single-line balance checkpoint compatibility");
        { std::ofstream suffix(resumed, std::ios::app); suffix << "uncommitted"; }
        test["stop_after_blocks"] = 0;
        test["resume"] = true;
        check(invoke(test, "minutes-resume") == 0 && bytes(resumed) == raw &&
              read(root / "minutes-resume/summary.json")["configurations"] == result["configurations"],
              "minute recovery must truncate suffix and resume unfinished UTC day");

        // Multiple UTC frames in one work block, a partial day at the cut
        // and a quiet tail. A restart must not depend on compression timing.
        test["resume"] = false;
        test["max_timestamp_groups"] = 4096;
        test["start_ms"] = mar1 - 4 * 1440 * grid::minute_ms;
        test["end_ms"] = mar1 + 2 * 1440 * grid::minute_ms;
        check(invoke(test, "minute-serial") == 0, "serial multi-day reference failed");
        test["threads"] = 4;
        test["stop_after_blocks"] = 1;
        check(invoke(test, "minute-parallel") == 3, "parallel minute checkpoint failed");
        test["stop_after_blocks"] = 0;
        test["resume"] = true;
        check(invoke(test, "minute-parallel") == 0 &&
              bytes(root / "minute-parallel/minutes.bin.zst") == bytes(root / "minute-serial/minutes.bin.zst") &&
              bytes(root / "minute-parallel/series.bin") == bytes(root / "minute-serial/series.bin"),
              "parallel compression changed frame order, minute bytes or daily results");
    }
    check(invoke(plan, "one") == 0, "single-worker venue calendar replay failed");
    const auto summary = read(root / "one/summary.json");
    check(summary["statistics_calendar_scope"] == "venue_own_observed_span_v1", "venue calendar policy marker missing");
    const auto& performance = summary["configurations"][0]["performance"];
    check(performance["total"]["overall"]["start_ms"] == feb1 &&
          performance["total"]["overall"]["end_ms"] == apr1 &&
          performance["total"]["overall"]["sample_months"] == 2,
          "portfolio calendar must retain the whole replay window");
    const auto& venues = performance["venues"];
    const auto& bingx = venues[0], gate = venues[1], htx = venues[2], kucoin = venues[3], okx = venues[4];
    check(bingx["venue"] == "bingx" && bingx["monthly"].size() == 1 &&
          bingx["monthly"][0]["start_ms"] == mar15 &&
          bingx["monthly"][0]["end_ms"] == mar15 + grid::minute_ms &&
          !bingx["monthly"][0]["complete_month"].get<bool>() &&
          bingx["overall"]["sample_months"] == 0 && bingx["overall"]["sharpe_status"] == "insufficient_months",
          "late venue must not gain zero months before its own first quote");
    check(gate["venue"] == "gate" && gate["monthly"].size() == 1 &&
          gate["monthly"][0]["start_ms"] == feb15 && gate["monthly"][0]["end_ms"] == feb15 + grid::minute_ms &&
          gate["overall"]["sample_months"] == 0,
          "early venue must stop after its last available minute");
    check(htx["venue"] == "htx" && htx["monthly"].size() == 1 &&
          htx["monthly"][0]["start_ms"] == feb1 && htx["monthly"][0]["end_ms"] == mar1 &&
          htx["monthly"][0]["complete_month"].get<bool>() &&
          htx["overall"]["sample_months"] == 1 && htx["overall"]["sharpe_status"] == "insufficient_months",
          "only full UTC months in a venue's observed span may enter Sharpe");
    check(kucoin["venue"] == "kucoin" && kucoin["monthly"].empty() &&
          kucoin["overall"]["start_ms"] == apr1 && kucoin["overall"]["end_ms"] == apr1 &&
          kucoin["overall"]["sample_months"] == 0 && kucoin["overall"]["buy_count"] == 0 &&
          okx["venue"] == "okx" && okx["monthly"].empty() &&
          okx["overall"]["start_ms"] == feb1 && okx["overall"]["end_ms"] == feb1 &&
          okx["overall"]["sample_months"] == 0 && okx["overall"]["buy_count"] == 0,
          "venues outside a diagnostic replay window must have no invented observations or trades");
    auto short_plan = plan;
    short_plan["configurations"] = J::array({plan["configurations"][0]});
    short_plan["max_records"] = 1;
    short_plan["detail_mode"] = "monthly_drawdown_v1";
    short_plan["chart_mode"] = "eager";
    check(invoke(short_plan, "early-stop") == 0, "early-stop detail calendar replay failed");
    const auto early = read(root / "early-stop/summary.json")["configurations"][0];
    constexpr auto early_end = feb1 + 3001;
    for (const auto venue : {0U, 1U, 3U}) {
        const auto& scoped = early["performance"]["venues"][venue];
        check(scoped["monthly"].empty() && scoped["overall"]["start_ms"] == early_end &&
              scoped["overall"]["end_ms"] == early_end && scoped["overall"]["sample_months"] == 0 &&
              early["detail"]["venues"][venue]["monthly"].empty(),
              "a capped replay before a venue's first quote must have an empty valid calendar and no detail rows");
    }
    plan["threads"] = 32;
    check(invoke(plan, "many") == 0, "parallel venue calendar replay failed");
    const auto parallel = read(root / "many/summary.json");
    check(parallel["configurations"] == summary["configurations"] &&
          parallel["fingerprint"] == summary["fingerprint"],
          "worker count must preserve exact financial and monthly results");
    plan["stop_after_blocks"] = 1; plan["checkpoint_seconds"] = 0;
    check(invoke(plan, "resume") == 3, "venue calendar checkpoint stop failed");
    plan["stop_after_blocks"] = 0; plan["resume"] = true;
    check(invoke(plan, "resume") == 0 &&
          read(root / "resume/summary.json")["configurations"] == summary["configurations"],
          "checkpoint restoration must preserve distinct venue calendars");
    auto capped = plan;
    capped.erase("stop_after_blocks"); capped.erase("checkpoint_seconds"); capped.erase("resume");
    capped["end_ms"] = apr15 + grid::minute_ms;
    capped["max_records"] = full_february.size() + 2;
    capped["trace"] = true;
    check(invoke(capped, "capped-uninterrupted") == 0,
          "uninterrupted capped venue calendar replay failed");
    const auto capped_baseline = read(root / "capped-uninterrupted/summary.json");
    check(capped_baseline["processed_records"] == full_february.size() + 2 &&
          capped_baseline["configurations"][0]["performance"]["venues"][0]["monthly"].size() == 1,
          "record cap must include the late venue's first observation and stop before the next venue");
    capped["stop_after_blocks"] = 1; capped["checkpoint_seconds"] = 0;
    check(invoke(capped, "capped-resume") == 3,
          "capped venue calendar checkpoint before late venue start failed");
    const auto checkpoint_progress = read(root / "capped-resume/progress.json");
    check(checkpoint_progress["last_ms"] < mar15 &&
          checkpoint_progress["processed_records"] < capped["max_records"],
          "checkpoint must precede the late venue's first observation");
    capped["stop_after_blocks"] = 0; capped["resume"] = true;
    check(invoke(capped, "capped-resume") == 0,
          "capped venue calendar resume across late venue start failed");
    const auto capped_restored = read(root / "capped-resume/summary.json");
    check(capped_restored["processed_records"] == capped_baseline["processed_records"] &&
          capped_restored["configurations"] == capped_baseline["configurations"] &&
          capped_restored["fingerprint"] == capped_baseline["fingerprint"] &&
          bytes(root / "capped-resume/trades.jsonl") == bytes(root / "capped-uninterrupted/trades.jsonl"),
          "capped checkpoint restore must preserve exact finances, monthly statistics, fingerprints and trade bytes");
    auto empty_span = plan;
    empty_span.erase("stop_after_blocks"); empty_span.erase("checkpoint_seconds"); empty_span.erase("resume");
    empty_span["sources"].push_back(source("okx", {apr15}, {}, "B"));
    empty_span["source_selection"]["source_ids"].push_back("okx:B/USDT");
    empty_span["source_selection"]["selected_source_ids"].push_back("okx:B/USDT");
    check(invoke(empty_span, "disjoint-empty") == 0, "disjoint venue coverage fixture failed");
    const auto absent = read(root / "disjoint-empty/summary.json")["configurations"][0]["performance"]["venues"][4];
    check(absent["monthly"].empty() && absent["overall"]["start_ms"] == feb1 &&
          absent["overall"]["end_ms"] == feb1 && absent["overall"]["sample_months"] == 0,
          "a diagnostic window between two disjoint source spans has no venue observations");
    auto stale = plan;
    stale.erase("stop_after_blocks"); stale.erase("checkpoint_seconds"); stale.erase("resume");
    stale["start_ms"] = feb15; stale["end_ms"] = feb15 + 2 * grid::minute_ms;
    stale["sources"] = J::array({source("bingx", {feb15, feb15 + grid::minute_ms}, {100, 110}),
                                  source("gate", {feb15}),
                                  source("htx", {feb15, feb15 + grid::minute_ms}, {100, 110}),
                                  source("kucoin", {feb15, feb15 + grid::minute_ms}, {100, 110}),
                                  source("okx", {feb15, feb15 + grid::minute_ms}, {100, 110})});
    stale["configurations"] = J::array({{{"id", "fresh-exit"}, {"step_pct", "1"},
                                          {"tp_pct", "15"}, {"global_tp_pct", "2"}}});
    check(invoke(stale, "fresh-quote") == 0, "fresh-quote exit fixture failed");
    const auto fresh = read(root / "fresh-quote/summary.json")["configurations"][0];
    check(fresh["total"]["sell_count"] == 0 && fresh["aggregate_cycles"]["global"]["completed_count"] == 0 &&
          fresh["performance"]["venues"][1]["overall"]["end_ms"] == feb15 + grid::minute_ms,
          "a stale Gate position must block a later global exit under gap-free policy");
    stale.erase("source_selection");
    check(invoke(stale, "legacy-stale-quote") == 0, "legacy stale-quote control fixture failed");
    const auto legacy = read(root / "legacy-stale-quote/summary.json");
    check(!legacy.contains("statistics_calendar_scope") &&
          legacy["configurations"][0]["aggregate_cycles"]["global"]["completed_count"] == 1 &&
          legacy["configurations"][0]["performance"]["venues"][1]["overall"]["end_ms"] ==
              legacy["configurations"][0]["performance"]["total"]["overall"]["end_ms"],
          "legacy stale exits must retain the preexisting shared reporting calendar");
}
}
int main() {
    try {
        constexpr std::uint32_t maximum = 0x7f7fffffU;
        for (const auto bits : std::array<std::uint32_t, 10>{1, 2, 0x007fffffU, 0x00800000U,
                0x3dcccccdU, 0x3f800000U, 0x42c80000U, 0x4b800000U, maximum - 1, maximum}) {
            const auto exact = grid::Float32Price{bits}.exact();
            check(grid::sweep::buy_cutoff(exact) == bits - 1, "strict BUY must exclude exact equality");
            check(grid::sweep::sell_cutoff(exact) == bits + 1, "strict SELL must exclude exact equality");
            if (bits < maximum) {
                const auto middle = (exact + grid::Float32Price{bits + 1}.exact()) / grid::Rational(2);
                check(grid::sweep::buy_cutoff(middle) == bits, "BUY cutoff must admit exact lower neighbour");
                check(grid::sweep::sell_cutoff(middle) == bits + 1, "SELL cutoff must admit exact upper neighbour");
            }
        }
        check(grid::sweep::buy_cutoff(grid::Rational()) == 0, "zero BUY must admit no positive source");
        check(grid::sweep::sell_cutoff(grid::Rational()) == 1, "zero SELL boundary must admit positive source");
        const auto above_maximum = grid::Float32Price{maximum}.exact() * grid::Rational(2);
        check(grid::sweep::buy_cutoff(above_maximum) == maximum, "above-range BUY cutoff");
        check(grid::sweep::sell_cutoff(above_maximum) == maximum + 1, "above-range SELL sentinel");
        const auto below_minimum = grid::Float32Price{1}.exact() / grid::Rational(2);
        check(grid::sweep::buy_cutoff(below_minimum) == 0, "below-range BUY sentinel");
        check(grid::sweep::sell_cutoff(below_minimum) == 1, "below-range SELL cutoff");
        listing_study_scales();
        split_buy_tests();
        mr_spacing_paths();
        mr_window_paths();
        mr_fixed_sell_paths();
        replay_paths();
        grid_depth_paths();
        aggregate_tp_paths();
        venue_calendar_paths();
        std::cout << "research sweep strict float32 cutoff tests passed\n";
        return 0;
    } catch (const std::exception& error) { std::cerr << error.what() << '\n'; return 1; }
}
