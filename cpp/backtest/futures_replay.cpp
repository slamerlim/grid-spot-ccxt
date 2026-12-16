#include "futures_replay.hpp"

#include "futures_dataset.hpp"
#include "futures_engine.hpp"

#include <algorithm>
#include <array>
#include <chrono>
#include <filesystem>
#include <fstream>
#include <optional>
#include <ostream>
#include <set>
#include <span>
#include <string_view>
#include <utility>
#include <vector>
#include <openssl/sha.h>

namespace grid::futures {
namespace {
using Json = nlohmann::json;
constexpr auto day_ms = 24 * 60 * minute_ms;

void require(bool condition, const char* message) {
    if (!condition) throw Error(message);
}

Rational decimal(const Json& object, const char* key) {
    return Rational(object.at(key).get<std::string>());
}

Rules read_rules(const Json& row) {
    Rules rules;
    rules.price_tick = decimal(row, "tick");
    rules.quantity_step = decimal(row, "lot");
    rules.min_quantity = decimal(row, "min_lots");
    rules.min_notional = decimal(row, "min_notional");
    rules.contract_size = decimal(row, "multiplier");
    rules.entry_fee_rate = rules.exit_fee_rate = decimal(row, "taker_fee");
    rules.liquidation_fee_rate = decimal(row, "liquidation_fee");
    rules.fee_quantum = Rational(row.value("fee_quantum", std::string("0.00000001")));
    const auto basis = row.at("tier_unit").get<std::string>();
    require(basis == "quote" || basis == "contracts", "unsupported margin tier unit");
    rules.tier_basis = basis == "quote" ? TierBasis::Quote : TierBasis::Contracts;
    const auto& tiers = row.at("tiers");
    require(tiers.is_array() && !tiers.empty() && tiers.size() <= 256, "invalid futures tier count");
    for (const auto& item : tiers) {
        const auto& leverage = item.at("max_leverage");
        const auto limit = Rational(leverage.is_string() ? leverage.get<std::string>() : leverage.dump())
            .rounded(Rational(1), false).exact_units(Rational(1));
        require(limit > 0 && limit <= 1000, "invalid futures tier leverage");
        rules.tiers.push_back({decimal(item, "cap"), decimal(item, "initial_rate"),
            decimal(item, "maintenance_rate"), Rational(item.value("initial_deduction", std::string("0"))),
            decimal(item, "maintenance_deduction"), static_cast<unsigned>(limit)});
    }
    rules.validate();
    return rules;
}

enum class Profile { Basic, Full };
enum class Exposure { FixedNotional, FixedCollateral };
enum class Precedence { RiskFirst, TradeFirst };

struct DiscoveryConfig {
    std::string id;
    unsigned tp_pct, max_entries, age_days, aged_tp_pct, leverage, stop_additions_age_days;
    Profile profile;
    Rational depth_factor;
    std::vector<Rational> factors;
};

struct DiscoverySwitch {
    std::int64_t start_ms;
    std::optional<std::size_t> config_index;
};

struct DiscoveryPlan {
    std::string sha256;
    std::vector<DiscoveryConfig> configs;
    bool include_legacy_baseline = false;
    Rational initial_collateral{100};
    std::vector<DiscoverySwitch> schedule;
    unsigned scheduled_leverage = 1;
};

unsigned integral(const Json& object, const char* key, unsigned minimum, unsigned maximum) {
    const auto& value = object.at(key);
    require(value.is_number_integer() && value >= minimum && value <= maximum,
            "futures discovery parameter must be an integer within its declared range");
    return value.get<unsigned>();
}

DiscoveryPlan read_discovery_plan(const std::string& path) {
    require(std::filesystem::is_regular_file(path) && !std::filesystem::is_symlink(path),
            "regular futures discovery plan required");
    const auto size = std::filesystem::file_size(path);
    require(size > 0 && size <= 256 * 1024, "invalid futures discovery plan size");
    std::string bytes(static_cast<std::size_t>(size), '\0');
    std::ifstream input(path, std::ios::binary);
    require(bool(input), "cannot open futures discovery plan");
    input.read(bytes.data(), static_cast<std::streamsize>(size));
    require(bool(input) && input.peek() == std::char_traits<char>::eof(),
            "futures discovery plan changed while reading");
    std::array<std::byte, SHA256_DIGEST_LENGTH> hash {};
    SHA256(reinterpret_cast<const unsigned char*>(bytes.data()), bytes.size(),
           reinterpret_cast<unsigned char*>(hash.data()));
    const auto json = Json::parse(bytes);
    require(json.is_object() &&
            json.size() == 2U + json.contains("include_legacy_baseline") +
                json.contains("initial_collateral") + json.contains("schedule") &&
            json.at("schema") == "grid-futures-discovery-plan-v1", "unsupported futures discovery plan");
    DiscoveryPlan plan;
    plan.sha256 = hex(hash);
    if (json.contains("include_legacy_baseline")) {
        require(json.at("include_legacy_baseline").is_boolean(), "invalid futures discovery baseline flag");
        plan.include_legacy_baseline = json.at("include_legacy_baseline").get<bool>();
    }
    if (json.contains("initial_collateral")) {
        const auto& amount = json.at("initial_collateral").get_ref<const std::string&>();
        const auto slash = amount.find('/');
        if (slash == std::string::npos) {
            plan.initial_collateral = Rational(amount);
        } else {
            require(amount.find_first_not_of("0123456789/") == std::string::npos,
                    "futures collateral ratio must contain two positive integers");
            const auto denominator = Rational(std::string_view(amount).substr(slash + 1));
            require(denominator.sign() > 0, "positive futures collateral denominator required");
            plan.initial_collateral = Rational(std::string_view(amount).substr(0, slash)) / denominator;
        }
        require(plan.initial_collateral.sign() > 0, "positive futures collateral required");
    }
    const auto& configs = json.at("configurations");
    require(configs.is_array() && configs.size() <= 128 &&
            (plan.include_legacy_baseline || !configs.empty() || json.contains("schedule")),
            "invalid futures discovery configuration count");
    std::set<std::string> ids {"legacy-basic-1x", "legacy-full-1x"};
    if (json.contains("schedule")) ids.insert("cash");
    for (const auto& row : configs) {
        require(row.is_object() && row.size() == 9U + row.contains("stop_additions_age_days"),
                "invalid futures discovery configuration fields");
        const auto id = row.at("id").get<std::string>();
        require(!id.empty() && id.size() <= 64 &&
                id.find_first_not_of("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.") == std::string::npos &&
                ids.insert(id).second, "invalid or duplicate futures discovery configuration id");
        const auto profile = row.at("profile").get<std::string>();
        require(profile == "basic" || profile == "full", "invalid futures discovery profile");
        const auto leverage = integral(row, "leverage", 1, 5);
        require(leverage != 4, "unsupported futures discovery leverage");
        const auto tp_pct = integral(row, "tp_pct", 1, 10);
        const auto step = Rational(100 - integral(row, "step_pct", 1, 20)) / Rational(100);
        const auto depth = Rational(100 - integral(row, "depth_pct", 10, 60)) / Rational(100);
        DiscoveryConfig config{id, tp_pct, integral(row, "max_entries", 1, 10),
            integral(row, "age_days", 0, 60), integral(row, "aged_tp_pct", 1, tp_pct), leverage,
            row.contains("stop_additions_age_days") ? integral(row, "stop_additions_age_days", 0, 60) : 0,
            profile == "basic" ? Profile::Basic : Profile::Full, depth, {}};
        for (auto factor = step; factor >= depth; factor = factor * step) config.factors.push_back(factor);
        plan.configs.push_back(std::move(config));
    }
    if (json.contains("schedule")) {
        const auto& schedule = json.at("schedule");
        require(!plan.include_legacy_baseline && schedule.is_array() && !schedule.empty() &&
                    schedule.size() <= 512, "invalid futures discovery schedule");
        std::optional<unsigned> leverage;
        for (const auto& row : schedule) {
            require(row.is_object() && row.size() == 2 && row.at("start_ms").is_number_integer() &&
                        row.at("start_ms") > 0 && row.at("start_ms") <= max_timestamp_ms,
                    "invalid futures discovery schedule timestamp");
            const auto start = row.at("start_ms").get<std::int64_t>();
            require(start % minute_ms == 0 && (plan.schedule.empty() || start > plan.schedule.back().start_ms),
                    "futures discovery schedule must advance by aligned UTC minutes");
            const auto id = row.at("config_id").get<std::string>();
            if (id == "cash") {
                plan.schedule.push_back({start, std::nullopt});
                continue;
            }
            const auto config = std::find_if(plan.configs.begin(), plan.configs.end(),
                [&id](const DiscoveryConfig& candidate) { return candidate.id == id; });
            require(config != plan.configs.end(), "futures discovery schedule references an unknown configuration");
            require(!leverage || config->leverage == *leverage,
                    "futures discovery schedule must keep one leverage");
            leverage = config->leverage;
            plan.schedule.push_back({start, static_cast<std::size_t>(config - plan.configs.begin())});
        }
        plan.scheduled_leverage = leverage.value_or(1);
    }
    return plan;
}

struct ReportingMonth {
    std::int64_t start_ms, end_ms;
    bool complete;
};

ReportingMonth reporting_month(std::int64_t at, std::int64_t end) {
    using namespace std::chrono;
    const year_month_day date{floor<days>(sys_time<milliseconds>{milliseconds(at)})};
    const auto calendar_start = duration_cast<milliseconds>(sys_days{date.year() / date.month() / 1}
        .time_since_epoch()).count();
    const auto calendar_end = duration_cast<milliseconds>(sys_days{(date.year() / date.month() + months(1)) / 1}
        .time_since_epoch()).count();
    return {at, std::min(calendar_end, end), at == calendar_start && calendar_end <= end};
}

struct Scenario {
    Side side;
    unsigned leverage;
    Profile profile;
    Exposure exposure;
    bool low_first;
    Precedence precedence;
    std::string_view config_id {};
    const DiscoveryConfig* discovery = nullptr;
    bool scheduled = false;
};

class GridReplay {
public:
    GridReplay(const Rules& rules, Scenario scenario, std::int64_t listed, const Rational& initial_collateral)
        : scenario_(scenario),
          engine_(rules, {initial_collateral, scenario.leverage, scenario.side,
                        scenario.exposure == Exposure::FixedNotional ? std::optional(initial_collateral) : std::nullopt}),
          listed_(listed), equity_peak_(initial_collateral) {}

    void select_policy(const DiscoveryConfig* config, std::int64_t start) {
        const auto& state = engine_.state();
        if (state.liquidated) return;
        if (scenario_.discovery == config) {
            pending_policy_.reset();
            return;
        }
        pending_policy_ = PendingPolicy{config, start};
        if (state.lots) return;
        if (state.entry_order) engine_.cancel(state.entry_order->id);
        activate_pending_policy(start);
        // An old resting entry must not cross the boundary. The new policy
        // anchors to the new minute's completed observation.
        anchored_ = false;
    }

    void bar(const std::array<Float32Price, 4>& trade, const std::array<Rational, 4>& marks,
             std::int64_t time, std::span<const FundingEvent> events) {
        if (engine_.state().liquidated) return;
        stop_aged_additions(time);
        for (unsigned phase = 0; phase < 4; ++phase) {
            const unsigned index = scenario_.low_first && (phase == 1 || phase == 2) ? 3 - phase : phase;
            const auto& mark = marks[index];
            const auto& price = trade[index];
            const bool risk_first = scenario_.precedence == Precedence::RiskFirst;
            if (risk_first || !engine_.state().last_mark) update_mark(mark, time);
            if (risk_first && phase == 0) settle_funding(events, marks[0], time);
            if (!engine_.state().liquidated && active_policy()) cross(price, time);
            if (!risk_first && !engine_.state().liquidated) {
                update_mark(mark, time);
                if (phase == 0) settle_funding(events, marks[0], time);
            }
        }
        if (!anchored_ && !engine_.state().liquidated && active_policy()) {
            anchor(trade[3].exact(), time + minute_ms);
            seed_pending_ = scenario_.profile == Profile::Basic;
            place_next_entry();
        }
        if (engine_.state().lots && month_) {
            held_ms_ += minute_ms;
            month_->held_ms += minute_ms;
        }
        if (scenario_.discovery && engine_.state().lots) {
            const auto days = scenario_.discovery->age_days;
            const bool age_due = !aged_ && days &&
                time + minute_ms - first_fill_ms_ >= static_cast<std::int64_t>(days) * day_ms;
            if (age_due) aged_ = true;
            if (age_due || refresh_tp_) replace_tp(true, age_due && !refresh_tp_);
        }
        refresh_tp_ = false;
    }

    void begin_month(ReportingMonth month) {
        if (month_) months_.push_back(report_month());
        month_ = MonthState{month, engine_.equity(), entry_fills_, tp_fills_,
            engine_.state().liquidations, 0};
    }

    [[nodiscard]] Json summary(std::int64_t end_ms) const {
        const auto& s = engine_.state();
        const auto& collateral = engine_.settings().initial_collateral;
        Json result {{"side", long_side() ? "long" : "short"}, {"leverage", scenario_.leverage},
            {"profile", scenario_.profile == Profile::Full ? "full" : "basic"},
            {"exposure", scenario_.exposure == Exposure::FixedNotional ? "fixed_notional" : "fixed_collateral"},
            {"trade_path", scenario_.low_first ? "OLHC" : "OHLC"},
            {"precedence", scenario_.precedence == Precedence::RiskFirst ? "mark_funding_before_trade" : "trade_before_mark_funding"},
            {"initial_collateral", collateral.str()}, {"ending_equity", engine_.equity().ratio()},
            {"net_pnl", (engine_.equity() - collateral).ratio()},
            {"realized_pnl", s.realized_pnl.ratio()}, {"unrealized_pnl", engine_.unrealized_pnl().ratio()},
            {"fees", s.fees.ratio()}, {"liquidation_fees", s.liquidation_fees.ratio()},
            {"funding_cashflow", s.funding_cashflow.ratio()}, {"position_lots", s.lots},
            {"ending_mark", s.last_mark ? Json(s.last_mark->ratio()) : Json(nullptr)}, {"maximum_notional", peak_notional_.ratio()},
            {"maximum_initial_margin", peak_initial_margin_.ratio()}, {"maximum_working_reserve", peak_reserve_.ratio()},
            {"min_maintenance_surplus", min_surplus_ ? Json(min_surplus_->ratio()) : Json(nullptr)},
            {"max_drawdown", drawdown_.ratio()}, {"max_drawdown_fraction", drawdown_fraction_.ratio()},
            {"entry_fills", entry_fills_}, {"tp_fills", tp_fills_}, {"funding_events_with_position", funding_postings_},
            {"rejected_levels", rejected_levels_}, {"rejections", rejections_}, {"completed_cycles", s.completed_cycles},
            {"liquidations", s.liquidations}, {"liquidation_minute_ms", liquidation_ms_ ? Json(*liquidation_ms_) : Json(nullptr)},
            {"bankruptcy_deficit", engine_.bankruptcy_deficit().ratio()}};
        if (!scenario_.config_id.empty()) {
            result["config_id"] = scenario_.config_id;
            result["monthly"] = months_;
            if (month_) result["monthly"].push_back(report_month());
            result["held_ms"] = held_ms_;
            result["closed_episodes"] = closed_episodes_;
            result["closed_hold_ms_sum"] = closed_hold_ms_sum_;
            result["closed_hold_ms_max"] = closed_episodes_ ? Json(closed_hold_ms_max_) : Json(nullptr);
            result["open_hold_ms"] = s.lots ? Json(end_ms - first_fill_ms_) : Json(nullptr);
            result["aged_tp_reprices"] = aged_tp_reprices_;
        }
        if (scenario_.scheduled) {
            result["policy_transitions"] = policy_transitions_;
            result["last_active_config_id"] = selection_id(scenario_.discovery);
            result["pending_config_id"] = pending_policy_ ? Json(selection_id(pending_policy_->config)) : Json(nullptr);
        }
        if (scenario_.scheduled || (scenario_.discovery && scenario_.discovery->stop_additions_age_days))
            result["aged_entry_cancellations"] = aged_entry_cancellations_;
        return result;
    }

private:
    struct MonthState {
        ReportingMonth month;
        Rational opening_equity;
        std::uint64_t initial_entry_fills, initial_tp_fills, initial_liquidations;
        std::int64_t held_ms;
    };

    struct PendingPolicy {
        const DiscoveryConfig* config;
        std::int64_t effective_from_ms;
    };

    Scenario scenario_;
    Engine engine_;
    std::int64_t listed_;
    bool anchored_ = false, seed_pending_ = false, first_coin_closed_ = false;
    bool deep_repriced_ = false, deep_entry_accepted_ = false, first_tp_raised_ = false;
    bool aged_ = false, refresh_tp_ = false, additions_stopped_ = false;
    Rational anchor_price_, previous_entry_;
    unsigned next_level_ = 1, position_entries_ = 0;
    std::int64_t anchor_ms_ = 0, first_fill_ms_ = 0, pause_until_ms_ = 0;
    std::uint64_t order_ = 0, execution_ = 0, funding_id_ = 0;
    std::uint64_t entry_fills_ = 0, tp_fills_ = 0, rejected_levels_ = 0, funding_postings_ = 0;
    Json rejections_ = Json::object();
    Rational equity_peak_, drawdown_, drawdown_fraction_, peak_notional_, peak_initial_margin_, peak_reserve_;
    std::optional<Rational> min_surplus_;
    std::optional<std::int64_t> liquidation_ms_;
    Rational entry_fee_base_, funding_base_;
    std::optional<MonthState> month_;
    Json months_ = Json::array();
    std::int64_t held_ms_ = 0, closed_hold_ms_sum_ = 0, closed_hold_ms_max_ = 0;
    std::uint64_t closed_episodes_ = 0, aged_tp_reprices_ = 0, aged_entry_cancellations_ = 0;
    std::optional<PendingPolicy> pending_policy_;
    Json policy_transitions_ = Json::array();

    bool long_side() const { return scenario_.side == Side::Long; }
    bool active_policy() const { return !scenario_.scheduled || scenario_.discovery; }

    static std::string_view selection_id(const DiscoveryConfig* config) {
        return config ? std::string_view(config->id) : std::string_view("cash");
    }

    void activate_pending_policy(std::int64_t time) {
        if (!pending_policy_) return;
        const auto& pending = *pending_policy_;
        policy_transitions_.push_back({{"effective_from_ms", pending.effective_from_ms}, {"applied_ms", time},
            {"previous_configuration_id", selection_id(scenario_.discovery)},
            {"configuration_id", selection_id(pending.config)}});
        scenario_.discovery = pending.config;
        if (pending.config) scenario_.profile = pending.config->profile;
        pending_policy_.reset();
    }

    void stop_aged_additions(std::int64_t time) {
        if (additions_stopped_ || !engine_.state().lots || !scenario_.discovery) return;
        const auto days = scenario_.discovery->stop_additions_age_days;
        if (!days || time - first_fill_ms_ < static_cast<std::int64_t>(days) * day_ms) return;
        additions_stopped_ = true;
        if (const auto& entry = engine_.state().entry_order; entry) {
            engine_.cancel(entry->id);
            ++aged_entry_cancellations_;
        }
    }

    [[nodiscard]] Json report_month() const {
        const auto& s = *month_;
        return {{"start_ms", s.month.start_ms}, {"end_ms", s.month.end_ms},
            {"complete", s.month.complete},
            {"opening_equity", s.opening_equity.ratio()}, {"ending_equity", engine_.equity().ratio()},
            {"entry_fills", entry_fills_ - s.initial_entry_fills}, {"tp_fills", tp_fills_ - s.initial_tp_fills},
            {"liquidations", engine_.state().liquidations - s.initial_liquidations}, {"held_ms", s.held_ms}};
    }

    void close_holding(std::int64_t time) {
        if (!month_) return;
        const auto hold = time - time % minute_ms - first_fill_ms_;
        require(hold >= 0, "negative futures hold duration");
        ++closed_episodes_;
        closed_hold_ms_sum_ += hold;
        closed_hold_ms_max_ = std::max(closed_hold_ms_max_, hold);
    }

    void observe_equity() {
        const auto equity = engine_.equity();
        equity_peak_ = max(equity_peak_, equity);
        const auto difference = equity_peak_ - equity;
        drawdown_ = max(drawdown_, difference);
        drawdown_fraction_ = max(drawdown_fraction_, difference / equity_peak_);
        const auto& s = engine_.state();
        if (!s.lots || !s.last_mark) return;
        peak_notional_ = max(peak_notional_, engine_.notional(*s.last_mark));
        peak_initial_margin_ = max(peak_initial_margin_, engine_.initial_margin());
        const auto surplus = equity - engine_.maintenance_margin() - engine_.liquidation_fee_buffer();
        if (!min_surplus_ || surplus < *min_surplus_) min_surplus_ = surplus;
    }

    void check_liquidation(const Rational& mark, std::int64_t time) {
        observe_equity();
        if (!engine_.maintenance_breached()) return;
        // Research closeout uses the observed mark rounded against the position.
        // The exchange's actual liquidation execution price is unavailable.
        const auto tick = engine_.rules().price_tick;
        const auto closeout = max(tick, mark.rounded(tick, !long_side()));
        const auto result = engine_.liquidate(++execution_, closeout);
        require(result.decision.accepted && result.closed, "futures liquidation failed after a maintenance breach");
        close_holding(time);
        liquidation_ms_ = time;
        observe_equity();
    }

    void update_mark(const Rational& mark, std::int64_t time) {
        const auto& s = engine_.state();
        if (s.liquidated || (s.last_mark && *s.last_mark == mark)) return;
        const bool breached = engine_.mark(mark);
        if (breached) check_liquidation(mark, time);
        else if (s.lots) observe_equity();
    }

    void settle_funding(std::span<const FundingEvent> events, const Rational& mark, std::int64_t time) {
        for (const auto& event : events) {
            if (engine_.state().liquidated) break;
            if (engine_.state().lots) ++funding_postings_;
            const auto flow = engine_.funding(++funding_id_, event.rate, mark);
            if (scenario_.discovery && flow.sign() != 0) refresh_tp_ = true;
            check_liquidation(*engine_.state().last_mark, std::max(time, event.time_ms));
        }
    }

    void anchor(const Rational& price, std::int64_t time) {
        anchored_ = true;
        anchor_price_ = previous_entry_ = price;
        anchor_ms_ = time;
        next_level_ = 1;
        position_entries_ = 0;
        pause_until_ms_ = 0;
        first_tp_raised_ = false;
        aged_ = false;
        refresh_tp_ = false;
        additions_stopped_ = false;
    }

    void reject(const std::string& reason) {
        ++rejected_levels_;
        if (rejections_.contains(reason)) rejections_[reason] = rejections_[reason].get<std::uint64_t>() + 1;
        else rejections_[reason] = 1;
    }

    Rational entry_price(const Rational& factor) const {
        const auto raw = long_side() ? anchor_price_ * factor : anchor_price_ / factor;
        return raw.rounded(engine_.rules().price_tick, !long_side());
    }

    bool within_depth(const Rational& price) const {
        if (!scenario_.discovery)
            return long_side() ? price >= anchor_price_ / Rational(2) : price <= anchor_price_ * Rational(2);
        const auto& factor = scenario_.discovery->depth_factor;
        return long_side() ? price >= anchor_price_ * factor : price <= anchor_price_ / factor;
    }

    bool one_x_fits(const Rational& price, std::int64_t lots, bool filling) const {
        if (scenario_.exposure != Exposure::FixedNotional) return true;
        const auto& rules = engine_.rules();
        const auto& state = engine_.state();
        const auto quantity = Rational(lots) * rules.quantity_step * rules.contract_size;
        const auto cost = price * quantity;
        auto fee = cost * rules.entry_fee_rate;
        if (rules.fee_quantum.sign() > 0) fee = fee.rounded(rules.fee_quantum, true);
        auto equity = engine_.equity();
        if (filling) equity = equity + (long_side() ? quantity : Rational() - quantity) * (*state.last_mark - price);
        return state.entry_notional + cost + fee <= min(state.wallet, equity);
    }

    Decision place_entry(const Rational& price) {
        const auto lots = engine_.minimum_lots(price);
        if (!one_x_fits(price, lots, false)) return {false, "one_x_entry_budget"};
        auto result = engine_.place_entry(++order_, price, lots);
        if (result.accepted) peak_reserve_ = max(peak_reserve_, engine_.state().entry_reserve);
        return result;
    }

    void place_next_entry() {
        if (scenario_.discovery && position_entries_ >= scenario_.discovery->max_entries) return;
        if (seed_pending_) {
            seed_pending_ = false;
            const auto price = entry_price(Rational(1));
            if (price.sign() > 0) {
                const auto placed = place_entry(price);
                if (placed.accepted) { previous_entry_ = price; return; }
                reject(placed.reason);
            }
        }
        static const std::array<Rational, 7> factors {
            Rational(".9"), Rational(".81"), Rational(".729"), Rational(".6561"),
            Rational(".59049"), Rational(".531441"), Rational(".4782969")};
        const std::span<const Rational> levels = scenario_.discovery ?
            std::span<const Rational>(scenario_.discovery->factors) : std::span<const Rational>(factors);
        while (next_level_ <= levels.size()) {
            const auto price = entry_price(levels[next_level_ - 1]);
            ++next_level_;
            if (price.sign() <= 0 || !within_depth(price)) return;
            if ((long_side() && price >= previous_entry_) || (!long_side() && price <= previous_entry_)) continue;
            previous_entry_ = price;
            const auto placed = place_entry(price);
            if (placed.accepted) return;
            reject(placed.reason);
        }
    }

    Rational rounded_exit_fee(const Rational& price) const {
        const auto& rules = engine_.rules();
        const auto fee = engine_.notional(price) * rules.exit_fee_rate;
        return rules.fee_quantum.sign() > 0 ? fee.rounded(rules.fee_quantum, true) : fee;
    }

    bool episode_tp_profitable(const Rational& price) const {
        const auto& s = engine_.state();
        const auto exit_value = engine_.notional(price);
        const auto gross = long_side() ? exit_value - s.entry_notional : s.entry_notional - exit_value;
        const auto net = gross - (s.fees - entry_fee_base_) + (s.funding_cashflow - funding_base_) -
            rounded_exit_fee(price);
        return net.sign() > 0;
    }

    Rational find_tp_price() const {
        const auto& s = engine_.state();
        auto tp = first_tp_raised_ ? Rational(".04") : Rational(".025");
        if (scenario_.discovery) {
            const auto default_tp = std::max(scenario_.discovery->tp_pct, first_tp_raised_ ? 4U : 0U);
            tp = Rational(aged_ ? scenario_.discovery->aged_tp_pct : default_tp) / Rational(100);
        }
        const auto& rules = engine_.rules();
        const auto& tick = rules.price_tick;
        auto price = (engine_.average_entry() * (long_side() ? Rational(1) + tp : Rational(1) - tp))
            .rounded(tick, long_side());
        if (!scenario_.discovery || price.sign() <= 0 || episode_tp_profitable(price)) return price;

        // This bound pays fees already incurred, includes signed funding and
        // reserves one settlement quantum for the final fee rounding.
        const auto cost = s.fees - entry_fee_base_ - (s.funding_cashflow - funding_base_) + rules.fee_quantum;
        const auto magnitude = Rational(s.lots) * rules.quantity_step * rules.contract_size;
        const auto break_even_price = long_side() ?
            (s.entry_notional + cost) / (magnitude * (Rational(1) - rules.exit_fee_rate)) :
            (s.entry_notional - cost) / (magnitude * (Rational(1) + rules.exit_fee_rate));
        if (break_even_price.sign() <= 0) return long_side() ? price : Rational();
        const auto profitable_bound = break_even_price.rounded(tick, long_side());
        price = long_side() ? max(price, profitable_bound) : min(price, profitable_bound);
        if (price.sign() > 0 && !episode_tp_profitable(price))
            price = long_side() ? price + tick : price - tick;
        return price;
    }

    void replace_tp(bool keep_existing = false, bool age_only = false) {
        const auto& s = engine_.state();
        if (!keep_existing && s.take_profit_order) engine_.cancel(s.take_profit_order->id);
        const auto price = find_tp_price();
        if (price.sign() <= 0) { reject("tp_has_no_positive_tick"); return; }
        if (s.lots < engine_.minimum_lots(price)) { reject("tp_below_minimum"); return; }
        bool nearer = false;
        if (s.take_profit_order) {
            const auto& existing = *s.take_profit_order;
            nearer = long_side() ? price < existing.price : price > existing.price;
            if ((age_only && !nearer) || existing.price == price) return;
            engine_.cancel(existing.id);
        }
        const auto placed = engine_.place_take_profit(++order_, price, s.lots);
        if (!placed.accepted) reject(placed.reason);
        else if (aged_ && nearer) ++aged_tp_reprices_;
    }

    bool hold_additions(std::int64_t time) const {
        return additions_stopped_ || (scenario_.profile == Profile::Full && engine_.state().lots &&
            ((!first_coin_closed_ && first_fill_ms_ - listed_ < 30 * day_ms) || time < pause_until_ms_));
    }

    void cross(const Float32Price& price, std::int64_t time) {
        const auto& s = engine_.state();
        if (s.take_profit_order) {
            const auto& tp = *s.take_profit_order;
            const bool crossed = long_side() ? price.sell_crossed(tp.price, true) : price.buy_crossed(tp.price, true);
            if (crossed && (!scenario_.discovery || episode_tp_profitable(tp.price))) {
                const auto tp_price = tp.price;
                const auto result = engine_.fill(tp.id, tp_price, tp.remaining(), ++execution_);
                if (result.decision.accepted) {
                    ++tp_fills_;
                    require(result.closed, "aggregate futures TP did not close its position");
                    close_holding(time);
                    if (s.entry_order) engine_.cancel(s.entry_order->id);
                    first_coin_closed_ = true;
                    activate_pending_policy(time);
                    if (active_policy()) {
                        anchor(tp_price, time);
                        place_next_entry();
                    } else {
                        anchored_ = false;
                    }
                    observe_equity();
                } else {
                    reject(result.decision.reason);
                }
                return;
            }
        }
        if (!s.entry_order) {
            if (anchored_ && !hold_additions(time)) place_next_entry();
            return;
        }
        const auto& entry = *s.entry_order;
        if (!(long_side() ? price.buy_crossed(entry.price, true) : price.sell_crossed(entry.price, true))) return;
        if (scenario_.profile == Profile::Full && !entry_fills_ && !deep_repriced_ && next_level_ == 2 &&
            time - anchor_ms_ >= 70 * day_ms) {
            deep_repriced_ = true;
            const auto deeper = entry_price(Rational(".8425"));
            if (within_depth(deeper) && (long_side() ? deeper < entry.price : deeper > entry.price)) {
                engine_.cancel(entry.id);
                previous_entry_ = deeper;
                const auto placed = place_entry(deeper);
                if (!placed.accepted) reject(placed.reason);
                else deep_entry_accepted_ = true;
                return;
            }
        }
        const auto entry_limit = entry.price;
        if (!one_x_fits(entry_limit, entry.remaining(), true)) {
            engine_.cancel(entry.id);
            reject("one_x_fill_budget");
            return;
        }
        const bool starts_episode = scenario_.discovery && !s.lots;
        const auto old_fees = starts_episode ? s.fees : Rational();
        const auto old_funding = starts_episode ? s.funding_cashflow : Rational();
        const auto result = engine_.fill(entry.id, entry_limit, entry.remaining(), ++execution_);
        if (!result.decision.accepted) {
            reject(result.decision.reason);
            if (s.entry_order) engine_.cancel(s.entry_order->id);
            return;
        }
        if (starts_episode) {
            entry_fee_base_ = old_fees;
            funding_base_ = old_funding;
        }
        if (!entry_fills_ && (scenario_.discovery ? deep_entry_accepted_ : deep_repriced_)) first_tp_raised_ = true;
        ++entry_fills_;
        if (++position_entries_ == 1) first_fill_ms_ = time;
        if (scenario_.profile == Profile::Full && position_entries_ == 3 && time - first_fill_ms_ >= 6 * day_ms)
            pause_until_ms_ = time + 21 * day_ms;
        check_liquidation(*s.last_mark, time);
        if (s.liquidated) return;
        replace_tp();
        if (!hold_additions(time)) place_next_entry();
    }
};
void run(const std::string& manifest_path, const DiscoveryPlan* plan, std::ostream& output) {
    const auto data = read_dataset(manifest_path);
    const auto rules = read_rules(data.manifest.at("rules"));
    const Rational initial_collateral = plan ? plan->initial_collateral : Rational(100);
    const bool scheduled = plan && !plan->schedule.empty();
    require(!scheduled || (plan->schedule.front().start_ms == data.start_ms &&
                plan->schedule.back().start_ms < data.end_ms),
            "futures discovery schedule must begin at dataset start and end inside coverage");
    std::vector<GridReplay> scenarios;
    scenarios.reserve(scheduled ? 8 : plan ? (plan->configs.size() + (plan->include_legacy_baseline ? 2 : 0)) * 8 : 128);
    if (plan) {
        for (const auto side : {Side::Long, Side::Short}) {
            const auto add_discovery = [&](unsigned leverage, Profile profile, std::string_view id,
                                           const DiscoveryConfig* config) {
                for (const bool low_first : {false, true})
                    for (const auto precedence : {Precedence::RiskFirst, Precedence::TradeFirst})
                        scenarios.emplace_back(rules, Scenario{side, leverage, profile, Exposure::FixedCollateral,
                            low_first, precedence, id, config, scheduled}, data.instrument_from_ms, initial_collateral);
            };
            if (scheduled) {
                const auto index = plan->schedule.front().config_index;
                const auto* config = index ? &plan->configs[*index] : nullptr;
                add_discovery(plan->scheduled_leverage, config ? config->profile : Profile::Basic, "scheduled", config);
                continue;
            }
            if (plan->include_legacy_baseline) {
                add_discovery(1, Profile::Basic, "legacy-basic-1x", nullptr);
                add_discovery(1, Profile::Full, "legacy-full-1x", nullptr);
            }
            for (const auto& config : plan->configs)
                add_discovery(config.leverage, config.profile, config.id, &config);
        }
    } else {
        for (const auto side : {Side::Long, Side::Short})
            for (const auto profile : {Profile::Basic, Profile::Full})
                for (const auto leverage : {1U, 2U, 3U, 5U})
                    for (const auto exposure : {Exposure::FixedNotional, Exposure::FixedCollateral})
                        for (const bool low_first : {false, true})
                            for (const auto precedence : {Precedence::RiskFirst, Precedence::TradeFirst})
                                scenarios.emplace_back(rules, Scenario{side, leverage, profile, exposure, low_first,
                                    precedence}, data.instrument_from_ms, initial_collateral);
    }
    RawReader trades(data.trades.path, data.trades.sha256), marks(data.marks.path, data.marks.sha256);
    Bar trade {}, mark {};
    std::size_t funding_position = 0;
    auto expected = data.start_ms;
    auto month_end = data.start_ms;
    std::size_t next_switch = 1;
    while (trades.next(trade)) {
        require(marks.next(mark) && trade.timestamp == mark.timestamp, "futures trade and mark timestamps differ");
        require(trade.timestamp == expected && expected < data.end_ms, "futures minute coverage gap or extra record");
        if (plan && expected == month_end) {
            const auto month = reporting_month(expected, data.end_ms);
            month_end = month.end_ms;
            for (auto& scenario : scenarios) scenario.begin_month(month);
        }
        if (scheduled && next_switch < plan->schedule.size() && plan->schedule[next_switch].start_ms == expected) {
            const auto& selection = plan->schedule[next_switch++];
            const auto* config = selection.config_index ? &plan->configs[*selection.config_index] : nullptr;
            for (auto& scenario : scenarios)
                scenario.select_policy(config, selection.start_ms);
        }
        const auto start_funding = funding_position;
        while (funding_position < data.funding.size() && data.funding[funding_position].time_ms < expected + minute_ms)
            ++funding_position;
        const auto settlements = std::span(data.funding).subspan(start_funding, funding_position - start_funding);
        const std::array<Rational, 4> prices {
            mark.prices[0].exact(), mark.prices[1].exact(), mark.prices[2].exact(), mark.prices[3].exact()};
        for (auto& scenario : scenarios) scenario.bar(trade.prices, prices, expected, settlements);
        expected += minute_ms;
    }
    require(!marks.next(mark) && expected == data.end_ms && funding_position == data.funding.size() &&
            trades.stats().complete && marks.stats().complete && !trades.stats().rejected && !marks.stats().rejected,
            "incomplete futures input coverage");
    Json results = Json::array();
    for (const auto& scenario : scenarios) results.push_back(scenario.summary(data.end_ms));
    Json report {{"schema", plan ? "grid-futures-discovery-v1" : "grid-futures-replay-v1"},
        {"manifest_sha256", data.manifest_sha256},
        {"venue", data.manifest.at("venue")}, {"symbol", data.manifest.at("symbol")},
        {"base", data.manifest.at("base")}, {"settlement", data.manifest.at("settlement")},
        {"rule_basis", data.manifest.at("rule_basis")}, {"start_ms", data.start_ms}, {"end_ms", data.end_ms},
        {"records", trades.stats().accepted}, {"source_funding_events", data.funding.size()},
        {"assumption_based", true},
        {"order_model", "strict_limit_crossing_no_same_point_fill"},
        {"liquidation_model", "isolated_position_mark_closeout_with_fees"},
        {"funding_mark_model", "minute_open"}, {"scenarios", std::move(results)}};
    if (plan) report["plan_sha256"] = plan->sha256;
    if (scheduled) {
        report["schedule"] = Json::array();
        for (const auto& selection : plan->schedule)
            report["schedule"].push_back({{"start_ms", selection.start_ms},
                {"config_id", selection.config_index ? plan->configs[*selection.config_index].id : "cash"}});
    }
    output << report.dump() << '\n';
    require(bool(output), "futures report output failed");
}
} // namespace

void replay(const std::string& manifest_path, std::ostream& output) {
    run(manifest_path, nullptr, output);
}

void replay(const std::string& manifest_path, const std::string& plan_path, std::ostream& output) {
    const auto plan = read_discovery_plan(plan_path);
    run(manifest_path, &plan, output);
}
}
