#include "sweep_mr_policy.hpp"
#include "sweep_order_policy.hpp"
#include "sweep_portfolio_policy.hpp"

namespace {
void split_buy_tests() {
    using grid::sweep::ListingScale;
    using grid::sweep::ListingStudy;
    using grid::sweep::units::Integer;
    using J = nlohmann::json;
    auto expect = [](bool ok, const char* msg) { if (!ok) throw grid::Error(msg); };
    auto row = J::parse(R"({
        "portfolio_selection_v1":{"score":"protected","weight":"fixed","one_per_venue":true,"top_k":220},
        "mr_v1":{"cap_reentry":true,"carry_gaps":true,"confirm_minutes":15,"local_tp":"fixed",
            "lower_entry":true,"spacing":"narrow9","sigma_days":90,"trail_minimum":true,
            "trail_minutes":5,"lift_open_grid":true,
            "listing_study_v1":{"ceiling":50,"source":"eqb","rating":"base","smooth":true,
                "split_v1":{"buy_increment":1,"av_tenths":-1,"venue_seats":1}}}
    })");
    auto& study = row["mr_v1"]["listing_study_v1"];
    ListingScale scale;
    for (unsigned n = 0; n < 5000; ++n) scale.add(1);
    for (unsigned p = 2; p <= 48; ++p) scale.add(p);
    scale.add(500);
    scale.finish();
    for (auto inc : {1U, 5U, 10U}) {
        for (int av : {-1, 0, 1, 2}) for (auto seats : {1U, 20U, 30U}) {
            study["split_v1"] = {{"buy_increment",inc},{"av_tenths",av},{"venue_seats",seats}};
            grid::sweep::MrPolicy policy;
            policy.parse(row);
            const auto& s = policy.study;
            expect(s.fields() == study && s.av_tenths == av && s.venue_seats == seats,
                   "split study identity changed");
            for (unsigned p = 1; p <= 48; ++p) {
                const auto& point = scale.at(p);
                const auto expected = 50U - std::min(50U - std::max(3U,inc), (p-1)*inc);
                expect(point.step(s) == expected && s.accepts_step(expected),
                       "wide BUY did not respect band per listing");
                expect(point.sell_step() == 3U + std::min(6U,p-1),
                       "inverse SELL depended on BUY band");
            }
            expect(!s.accepts_step(2) && !s.accepts_step(51) && s.accepts_step(49) == (inc == 1),
                   "invalid split BUY accepted");
            expect(scale.at(500).step(s) == std::max(3U,inc) && scale.at(500).sell_step() == 9,
                   "split listing count truncated");
        }
    }
    auto invalid = [&](const J& patch) {
        auto bad = study;
        bad.merge_patch(patch);
        try { ListingStudy{}.parse(bad); }
        catch (const grid::Error&) { return; }
        throw grid::Error("invalid split study accepted");
    };
    invalid({{"source","usdt"}});
    invalid({{"rating","eqb"}});
    invalid({{"ceiling",30U}});
    for (const auto& bad : J::parse(R"([{"buy_increment":2},{"av_tenths":-2},{"av_tenths":3},
            {"av_tenths":0.1},{"venue_seats":10},{"unknown":0},{"av_tenths":null},
            {"av_tenths":18446744073709551615}])"))
        invalid({{"split_v1",bad}});
    ListingStudy s;
    s.parse(study);
    expect(s.quote_target(Integer(10000),20,3) == Integer(10816), "incorrect av=0.2");
    s.av_tenths = 1;
    expect(s.quote_target(Integer(101),10,1) == Integer(101) &&
           s.quote_target(Integer(101),10,2) == Integer(103) &&
           s.quote_target(Integer(101),10,3) == Integer(104), "averaging reused rounded cost");
    grid::sweep::orders::Rules rules({{"price_mode","tick"},{"price_tick","0.01"},
        {"amount_tick","0.1"},{"min_amount","0.1"},{"min_cost","0"}});
    rules.stride = Integer(5);
    expect(rules.minimum(Integer(10),s.quote_target(Integer(101),10,3)) == Integer(15),
           "averaging ignored quantity increment");
    s.av_tenths = 0;
    expect(s.quote_target(Integer(101),3,30) == Integer(101), "flat quote changed");
    study.erase("split_v1");
    s.parse(study);
    expect(!s.split() && s.av_tenths == -1 && s.venue_seats == 1 && s.fields() == study,
           "legacy listing study still has split options");
    const auto venue = [](std::size_t i) { return i < 230 ? 0U : i < 255 ? 1U : 2U; };
    for (auto seats : {1U,20U,30U}) {
        std::vector<std::size_t> best(265);
        std::iota(best.rbegin(),best.rend(),std::size_t{0});
        grid::sweep::selection::rank_and_limit(best,220,true,std::less<>{},venue,seats);
        std::array<unsigned,3> counts{};
        for (auto i : best) ++counts[venue(i)];
        expect(best.size() == 220 && std::is_sorted(best.begin(),best.end()) &&
               counts[1] == std::min(25U,seats) && counts[2] == std::min(10U,seats),
               "venue reservations changed rank or lost unfilled seats");
    }
}
}
