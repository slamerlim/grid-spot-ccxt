#pragma once

#include "numeric.hpp"
#include "sweep_units.hpp"
#include "vendor/json.hpp"

#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <numeric>
#include <vector>

namespace grid::sweep {

// Independent of the legacy E*P budget multipliers. Both counts are known
// before the hourly review. Only R and its derivatives enter the ranking.
struct ListingStudy {
    enum Weight { Base, SqrtU, SqrtQ, RawU, RawQ };
    unsigned ceiling = 0;
    Weight rating = Base;
    bool usdt = false, smooth = true;
    unsigned buy_increment = 0;
    int av_tenths = -1;
    unsigned venue_seats = 1;
    unsigned path_max = 0, path_power = 0;
    // Compare only members of the selected top, after venue seats and before funding.
    enum Curve { Universe, LogCount, RelativeRank, Rank2, Rank3, Rank4, Rank5,
                 Clip3, Scale3, Scale4, Scale34, Density4 };
    static constexpr std::array<const char*,12> curves{
        "", "log", "rank", "rank2", "rank3", "rank4", "rank5",
        "rank3clip4", "rank3min4", "rank4min4", "rank34min4", "density4"};
    Curve top = Universe;
    unsigned top_minimum() const { return top >= Clip3 ? 4U : 3U; }
    using TopBasis = std::array<unsigned,4>; // min Q, max Q, strictly below, strictly above
    unsigned top_step(unsigned q, const TopBasis& bounds) const {
        const auto [lo, hi, below, above] = bounds;
        if (!top || !lo || q < lo || q > hi || hi > 10000 ||
            below >= 10000 || above >= 10000 || below + above >= 10000 ||
            (q > lo) != (below > 0) || (q < hi) != (above > 0))
            throw Error("invalid top listing distribution");
        if (!below) return 50; // Includes ties across the entire top.
        if (!above) return top_minimum();
        if (top == Density4) {
            // Interpolate order density (1 / spacing), round the reciprocal once.
            const unsigned den = 50U * below + top_minimum() * above;
            const unsigned num = 50U * top_minimum() * (below + above);
            return (2U * num + den) / (2U * den);
        }
        if (top >= RelativeRank) {
            // Clip3 only replaces 3% steps. The other 4% curves rescale
            // the full span. Scale34 averages x^3 and x^4 before rounding.
            const unsigned power = top == Scale4 ? 4U : top >= Clip3 ? 3U :
                1U + static_cast<unsigned>(top - RelativeRank);
            const unsigned base = top >= Scale3 ? 4U : 3U;
            unsigned __int128 numerator = above, denominator = below + above;
            for (unsigned i = 1; i < power; ++i) {
                numerator *= above;
                denominator *= below + above;
            }
            if (top == Scale34) {
                numerator *= below + 2 * above;
                denominator *= 2 * (below + above);
            }
            const auto scaled = (2 * (50 - base) * numerator + denominator) / (2 * denominator);
            return std::max(top_minimum(), base + static_cast<unsigned>(scaled));
        }
        const long double x = std::log(static_cast<long double>(q) / lo) /
                              std::log(static_cast<long double>(hi) / lo);
        return static_cast<unsigned>(std::floor(50.5L - 47 * x + 1e-15L));
    }
    bool split() const { return buy_increment != 0; }

    // Absolute Q, independent of the distribution of other assets. A
    // denominator above twice the numerator already rounds to zero.
    unsigned path_step(unsigned q) const {
        if (!path_max || !q || q > 10000) throw Error("missing path count or schedule");
        const unsigned span = path_max - 3;
        unsigned den = 1;
        for (unsigned i = 0; i < path_power; ++i) {
            den *= q;
            if (den > 2 * span) return 3;
        }
        return 3 + (2 * span + den) / (2 * den);
    }

    static constexpr std::array<const char*, 5> names{"base","sqrt_usdt","sqrt_eqb","usdt","eqb"};
    static constexpr std::array<unsigned, 5> ceilings{5, 7, 9, 30, 50};
    static constexpr unsigned increment(unsigned cap) { return cap == 50 ? 10U : cap == 30 ? 5U : 1U; }
    static constexpr unsigned floor(unsigned cap) { return std::max(3U, increment(cap)); }
    unsigned width() const { return split() ? buy_increment : increment(ceiling); }
    bool accepts_step(std::size_t pct) const {
        return pct >= std::max(top_minimum(), width()) && pct <= (path_max ? path_max : ceiling) && pct % width() == 0;
    }
    explicit operator bool() const { return ceiling != 0; }
    nlohmann::json fields() const {
        nlohmann::json out = {{"ceiling",ceiling},{"source",usdt ? "usdt" : "eqb"},{"rating",names[rating]},{"smooth",smooth}};
        if (split()) out["split_v1"] = {{"buy_increment",buy_increment},{"av_tenths",av_tenths},{"venue_seats",venue_seats}};
        if (path_power) out["path_power_v1"] = {{"max_pct",path_max},{"exponent",path_power}};
        if (top) out["top_rank_v1"] = {{"curve",curves[top]}};
        return out;
    }
    void parse(const nlohmann::json& j) {
        if (!j.is_object() || j.size() != 4U + j.contains("split_v1") +
                (j.contains("path_power_v1") || j.contains("top_rank_v1")) ||
            !j.at("ceiling").is_number_unsigned() ||
            (j.at("ceiling") != 3 && std::find(ceilings.begin(), ceilings.end(), j.at("ceiling")) == ceilings.end()) ||
            (j.at("source")!="usdt" && j.at("source")!="eqb") || !j.at("smooth").is_boolean())
            throw Error("invalid listing study");
        ceiling = j.at("ceiling");
        usdt = j.at("source") == "usdt";
        smooth = j.at("smooth");
        auto it = std::find(names.begin(),names.end(),j.at("rating"));
        if (it == names.end()) throw Error("invalid listing rating");
        rating = static_cast<Weight>(it-names.begin());
        if ((ceiling == 3 && (!usdt || rating != Base)) ||
            (!smooth && (ceiling != 9 || rating != RawQ || usdt)))
            throw Error("invalid listing study control");
        buy_increment = 0; av_tenths = -1; venue_seats = 1;
        if (j.contains("split_v1")) {
            const auto& s = j.at("split_v1");
            if (ceiling != 50 || rating != Base || usdt || !smooth || !s.is_object() || s.size() != 3 ||
                !s.contains("buy_increment") || !s.contains("av_tenths") || !s.contains("venue_seats"))
                throw Error("invalid split SELL listing study");
            const auto& width = s.at("buy_increment");
            const auto& av = s.at("av_tenths");
            const auto& seats = s.at("venue_seats");
            if (!width.is_number_unsigned() || (width != 1 && width != 5 && width != 10) ||
                !av.is_number_integer() || (av.is_number_unsigned() ? av.get<std::uint64_t>() > 2 :
                    (av.get<std::int64_t>() < -1 || av.get<std::int64_t>() > 2)) ||
                !seats.is_number_unsigned() || (seats != 1 && seats != 20 && seats != 30))
                throw Error("unsupported split SELL listing study values");
            buy_increment = width; av_tenths = av; venue_seats = seats;
        }
        path_max = path_power = 0;
        top = Universe;
        if (j.contains("path_power_v1")) {
            const auto& p = j.at("path_power_v1");
            if (buy_increment != 1 || av_tenths != -1 || !p.is_object() || p.size() != 2 ||
                !p.contains("max_pct") || !p.at("max_pct").is_number_unsigned() ||
                p.at("max_pct") < 9 || p.at("max_pct") > 50 ||
                !p.contains("exponent") || !p.at("exponent").is_number_unsigned() ||
                p.at("exponent") < 1 || p.at("exponent") > 6)
                throw Error("invalid absolute EQB scale");
            path_max = p.at("max_pct"); path_power = p.at("exponent");
        }
        if (j.contains("top_rank_v1")) {
            const auto& p = j.at("top_rank_v1");
            if (buy_increment != 1 || av_tenths != -1 || !p.is_object() || p.size() != 1 ||
                !p.contains("curve") || !p.at("curve").is_string())
                throw Error("invalid relative listing schedule");
            const auto it_curve = std::find(curves.begin()+1, curves.end(), p.at("curve"));
            if (it_curve == curves.end()) throw Error("invalid top curve");
            top = static_cast<Curve>(it_curve - curves.begin());
        }
    }
    static double score(Weight mode, double r, unsigned u, unsigned q) {
        if (mode == Base) return r;
        const double paths = (mode == RawU || mode == SqrtU) ? u : q;
        return r * ((mode == SqrtU || mode == SqrtQ) ? std::sqrt(paths) : paths);
    }

    // Exact geometric quote target. Round only the final target up to the
    // order's monetary quantum, never feed a rounded lot into the next level.
    units::Integer quote_target(const units::Integer& first, unsigned step, unsigned level) const {
        using units::Integer;
        if (av_tenths <= 0 || level <= 1) return first;
        const unsigned rise = static_cast<unsigned>(av_tenths) * step;
        if (rise > 100 || level > 30) throw Error("invalid averaging level");
        // With 60% depth and 3% minimum spacing, at most 30 levels fit.
        using Power = std::pair<Integer, Integer>;
        static thread_local std::array<std::vector<Power>,101> powers;
        auto& factors = powers[rise];
        if (factors.size() < level) {
            const auto divisor = std::gcd(rise, 1000U);
            const Integer num((1000U + rise) / divisor), den(1000U / divisor);
            if (factors.empty()) factors.emplace_back(Integer(1), Integer(1));
            while (factors.size() < level)
                factors.emplace_back(factors.back().first * num, factors.back().second * den);
        }
        const auto& [num, den] = factors[level-1];
        return Integer::ceil_div_positive(first * num, den);
    }
};

// One record per distinct path count, before ownership, ladder pricing,
// venue seats and funding. Ties share a percentile and never split a step.
struct ListingPoint {
    unsigned less = 0, greater = 0;
    // The last two schedules share a ceiling with the original 10–50 study.
    static constexpr std::array<unsigned,7> caps{5,7,9,30,50,50,50};
    static constexpr std::array<unsigned,7> widths{1,1,1,5,10,5,1};
    std::array<unsigned,caps.size()> gradual{};
    unsigned raw(unsigned cap, unsigned width) const {
        const auto n = less + greater;
        // Round the percentile in units of one ladder band, not whole points.
        const unsigned bands = (cap - std::max(3U, width)) / width;
        return n ? cap - width * ((2U*bands*less+n)/(2U*n)) : cap;
    }
    unsigned raw(unsigned cap) const { return raw(cap, ListingStudy::increment(cap)); }
    unsigned sell_step() const { return 12U - gradual[2]; }
    unsigned step(const ListingStudy& policy) const {
        if (policy.ceiling == 3) return 3;
        if (!policy.smooth) return raw(policy.ceiling);
        for (std::size_t i = 0; i < caps.size(); ++i)
            if (caps[i] == policy.ceiling && widths[i] == policy.width()) return gradual[i];
        throw Error("invalid listing schedule");
    }
};

class ListingScale {
    std::vector<unsigned> counts;
    std::vector<ListingPoint> points;
    unsigned total = 0;
public:
    void add(unsigned p) {
        if (p > 10000 || total >= 8192) throw Error("invalid listing distribution");
        if (p >= counts.size()) counts.resize(p+1);
        ++counts[p]; ++total;
    }
    void finish() {
        points.resize(counts.size());
        unsigned below = 0, previous = 0;
        for (unsigned p = 0; p < counts.size(); ++p) {
            if (!counts[p]) continue;
            auto& x = points[p];
            x.less = below;
            x.greater = total - below - counts[p];
            for (unsigned i = 0; i < x.gradual.size(); ++i) {
                const auto prior = points[previous].gradual[i];
                const unsigned cap = ListingPoint::caps[i], width = ListingPoint::widths[i];
                const unsigned delta = (p-previous) * width;
                x.gradual[i] = std::max(x.raw(cap, width), below && prior > delta ? prior-delta : 0U);
            }
            below += counts[p];
            previous = p;
        }
    }
    const ListingPoint& at(unsigned p) const {
        if (p >= counts.size() || !counts[p]) throw Error("missing listing bucket");
        return points.at(p);
    }
};
} // namespace grid::sweep
