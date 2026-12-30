#include "history.hpp"
#include "sweep_selection_features.hpp"

#include <algorithm>
#include <bit>
#include <cmath>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <openssl/sha.h>
#include <random>
#include <sstream>
#include <unistd.h>

namespace {
using J = nlohmann::json;
namespace fs = std::filesystem;
namespace selection = grid::sweep::selection;
constexpr std::int64_t day = 86'400'000, start = 19'000 * day;
struct Bar { std::int64_t t; std::array<unsigned, 4> ohlc; };

void check(bool ok, const char* error) { if (!ok) throw grid::Error(error); }
std::string hash(const std::string& data) {
    std::array<std::byte, SHA256_DIGEST_LENGTH> digest{};
    check(SHA256(reinterpret_cast<const unsigned char*>(data.data()), data.size(),
                 reinterpret_cast<unsigned char*>(digest.data())) != nullptr, "SHA256");
    return grid::hex(digest);
}
J source(const fs::path& root, const std::string& symbol, const std::vector<Bar>& bars,
         const std::string& venue = "okx", double scale = 1) {
    const auto path = root / (venue + symbol + ".bin");
    std::string raw;
    const auto append = [&](std::uint64_t bits, unsigned size) {
        for (unsigned i = 0; i < size; ++i) raw += static_cast<char>((bits >> (i * 8)) & 255U);
    };
    for (const auto& bar : bars) {
        append(static_cast<std::uint64_t>(start + bar.t), 8);
        for (unsigned p : bar.ohlc) append(std::bit_cast<std::uint32_t>(static_cast<float>(p / scale)), 4);
    }
    std::ofstream(path, std::ios::binary) << raw;
    return {{"base", symbol}, {"quote", "USDT"}, {"id", venue + ":" + symbol + "/USDT"},
            {"venue", venue}, {"trade", venue == "okx"}, {"topology", true},
            {"path", path.string()}, {"records", bars.size()}, {"sha256", hash(raw)}};
}

// Independent oracle. Traverse every point in each full window, maintaining
// the individual occupied levels and selling at most once per strict crossing.
double direct(const std::vector<Bar>& bars, std::int64_t t, unsigned step, unsigned tick) {
    std::vector<unsigned> levels;
    for (unsigned p = 1'000'000; (p = p * (100 - step) / 100 / tick * tick);) levels.push_back(p);
    std::vector<bool> open(levels.size());
    long double score = 0;
    bool initialized = false;
    for (const auto& bar : bars) {
        if (bar.t < t - 90 * day || bar.t >= t) continue;
        for (const auto price : bar.ohlc) {
            for (std::size_t i = 1; i < levels.size(); ++i) {
                if (!initialized) open[i] = levels[i] >= price;
                if (price < levels[i]) open[i] = true;
                if (open[i] && price > levels[i - 1]) {
                    open[i] = false;
                    score += static_cast<long double>(levels[i - 1] - levels[i]) / levels[i];
                }
            }
            initialized = true;
        }
    }
    return static_cast<double>(score * step / 2);
}

void run(const fs::path& root) {
    std::vector<Bar> varied;
    std::mt19937 random(5729);
    for (int d = 0; d < 214; ++d) {
        if (d % 11 == 3) continue; // unobserved days
        for (unsigned minute : {0U, 123U, 1439U}) {
            const auto price = [&] { return static_cast<unsigned>(random() % 300'000 + 500); };
            const auto o = price(), c = price();
            varied.push_back({d * day + minute * grid::minute_ms,
                              {o, std::max({o, c, price()}), std::min({o, c, price()}), c}});
        }
    }
    const auto flat = [](std::int64_t at, unsigned p) { return Bar{at, {p, p, p, p}}; };
    const auto cut = 100 * day + day / 2;
    const auto moves = std::vector<Bar>{flat(0, 2'000'000), flat(8 * day, 125'000),
        flat(96 * day, 250'000), flat(97 * day, 250'001), flat(98 * day, 2'000'000)};
    const auto change = std::vector<Bar>{flat(0, 120'000), flat(80 * day, 125'000), flat(95 * day, 120'000), flat(100 * day, 251'000),
        flat(cut, 1'000), flat(120 * day, 1'000), flat(184 * day, 1'000), flat(197 * day, 1'000)};
    auto relisted = source(root, "NEW", change), unit = source(root, "UNIT", change);
    // The audited MR08 BXN case. The decimal 0.0009313 is stored slightly
    // below the double level in the float32 archive. Retain this distinction.
    auto tiny = source(root, "TINY", {flat(0, 21'000), flat(87 * day, 21'000), flat(96 * day, 9313)},
                       "okx", 1e7);
    auto tail = source(root, "TAIL", {flat(96 * day + grid::minute_ms, 19'000)}, "okx", 1e7);
    const auto joined = start + 96 * day + grid::minute_ms;
    tiny["tail_v1"] = {{"path", tail.at("path")}, {"sha256", tail.at("sha256")},
                       {"records", 1U}, {"first_ms", joined}, {"last_ms", joined}};
    J inputs = J::array({source(root, "RAND", varied), source(root, "RAND", {flat(97 * day, 50)}, "gate"),
                         source(root, "TOUCH", moves), relisted, unit,
                         source(root, "SPARSE", {flat(grid::minute_ms, 100), flat(97 * day, 100)}), tiny});
    constexpr std::int64_t h = 3600000, t = 97 * day;
    inputs.push_back(source(root, "WICK", {
        {t, {100, 103, 97, 100}}, // touches
        {t + grid::minute_ms, {100, 103, 96, 97}},
        {t + h, {100, 104, 96, 103}},
        {t + 2*h, {100, 104, 100, 103}},
        {t + 3*h, {100, 100, 96, 96}},
        {t + 4*h, {100, 100, 96, 96}},
    }));
    const J feature_plan{{"schema", "grid-portfolio-selection-features-v2"}, {"bar_minutes", 15U},
        {"part_bytes", 1'200'000U}, {"observed_bars_v1", true}, {"output_file", (root / "cache").string()},
        {"start_ms", start + 96 * day}, {"end_ms", start + 280 * day}, {"sources", inputs},
        {"source_manifest_sha256", hash(inputs.dump())},
        {"ticker_resets_v1", J::array({{{"id", relisted.at("id")}, {"sha256", relisted.at("sha256")},
                                        {"at_ms", start + cut}}})},
        {"asset_identity_v1", J::array({{{"ticker", "NEW"}, {"venue", "okx"},
                                         {"asset_id", "NEW:after"}, {"at_ms", start + cut}}})},
        {"token_units_v1", J::array({{{"id", unit.at("id")}, {"sha256", unit.at("sha256")},
            {"at_ms", start + cut}, {"before_ms", start + 100 * day}, {"suspension_ms", start + cut},
            {"old_units", 1}, {"new_units", 100}, {"url", "https://example.invalid/action"}}})}};
    const auto plan_path = root / "features.json";
    std::ofstream(plan_path) << feature_plan.dump();
    std::ostringstream captured;
    auto* original = std::cout.rdbuf(captured.rdbuf());
    try { selection::prepare_features(plan_path.string()); }
    catch (...) { std::cout.rdbuf(original); throw; }
    std::cout.rdbuf(original);
    const auto parts = J::parse(captured.str()).at("parts");
    check(parts.size() > 1, "expected multipart features");
    J events = J::array();
    for (const auto& s : inputs) if (s.at("trade")) {
        J e{{"id", s.at("id")}, {"sha256", s.at("sha256")}, {"at_ms", start},
            {"rules", {{"price_mode", "tick"}, {"price_tick", "1"}, {"amount_tick", "1"},
                       {"min_amount", "1"}, {"min_cost", "1"}}}};
        if (s.at("base") == "TINY") e["rules"]["price_tick"] = "1e-7";
        events.push_back(e);
        if (s.at("base") == "RAND") {
            e["at_ms"] = start + 145 * day;
            e["rules"]["price_tick"] = "2";
            events.push_back(e);
        }
    }
    J plan{{"selection_features", {{"parts", parts}}}, {"market_rules_v1", {{"events", events}}}};
    const auto first = selection::prepare_abn(plan, (root / "abn.bin").string(), 1);
    const auto second = selection::prepare_abn(plan, (root / "again.bin").string(), 4);
    check(first.at("sha256") == second.at("sha256"), "nondeterministic workers");
    plan["abn_features_v1"] = {{"path", first.at("path")}, {"sha256", first.at("sha256")}};
    selection::FeatureReader reader(plan.at("selection_features"));
    const auto reject = [&](const J& bad) {
        try { reader.attach_abn(bad); } catch (const grid::Error&) { return; }
        throw grid::Error("unbound cache accepted");
    };
    auto bad = plan;
    bad["abn_features_v1"]["sha256"] = std::string(64, '0');
    reject(bad);
    bad = plan;
    bad["market_rules_v1"]["events"][0]["rules"]["price_tick"] = "3";
    reject(bad);
    reader.attach_abn(plan);
    auto at = [&](std::size_t i, std::int64_t at_ms) {
        const auto& s = inputs.at(i);
        return reader.lookup(reader.source_index(s.at("id"), s.at("sha256"), s.value("tail_v1", J(nullptr))),
                             start + at_ms);
    };
    const auto wf = selection::prepare_abn(plan, (root / "wicks.bin").string(), 2, true);
    plan["wick_features_v1"] = {{"path", wf.at("path")}, {"sha256", wf.at("sha256")}};
    selection::FeatureReader wick_reader(plan.at("selection_features"));
    auto wrong = plan;
    wrong["wick_features_v1"]["sha256"] = std::string(64, '0');
    bool rejected = false;
    try { wick_reader.attach_wicks(wrong); } catch (const grid::Error&) { rejected = true; }
    check(rejected, "damaged wick digest accepted");
    wick_reader.attach_wicks(plan);
    auto flags = [&](std::int64_t offset) {
        return wick_reader.lookup(wick_reader.source_index(inputs[7]["id"], inputs[7]["sha256"]),
                                  start + t + offset).wick_flags;
    };
    check(flags(0) == 0 && flags(h) == 0 && flags(2*h) == 1 && flags(3*h) == 3 &&
          flags(4*h) == 3 && flags(5*h) == 2 && flags(30*day + h) == 2 &&
          flags(30*day + 2*h) == 0,
          "wick maturity, equality, majority, expiry or closed-minute causality");
    const auto win = selection::prepare_abn(plan, (root / "windows.bin").string(), 3, false, true);
    const auto repeat = selection::prepare_abn(plan, (root / "windows2.bin").string(), 1, false, true);
    check(win.at("sha256") == repeat.at("sha256"), "non-deterministic rolling windows");
    selection::FeatureReader windows(plan.at("selection_features"));
    plan["windows_features_v1"] = {{"path", win.at("path")}, {"sha256", win.at("sha256")}};
    wrong = plan;
    wrong["windows_features_v1"]["sha256"] = std::string(64, '0');
    rejected = false;
    try { windows.attach_windows(wrong); } catch (const grid::Error&) { rejected = true; }
    check(rejected, "corrupt rolling window cache accepted");
    windows.attach_windows(plan);
    const auto sample = [&](std::int64_t offset) {
        return windows.lookup(windows.source_index(inputs[7]["id"], inputs[7]["sha256"]),
                              start + t + offset);
    };
    check(!sample(h).wick_windows && sample(2*h).wick_windows == 63 &&
          !sample(2*h).sigma30 && std::abs(sample(3*h).sigma30 - std::log(103.0/97) * std::sqrt(12.0)) < 1e-12 &&
          !sample(31*day).sigma30 && sample(31*day).sigma90 > 0 && !sample(91*day).sigma90,
          "window close timing, gap adjustment or independent sigma expiration");
    unsigned bit = 1;
    for (int len : {7, 14, 30, 60, 90, 180}) {
        check((sample(len*day + h).wick_windows & bit) && !(sample(len*day + 2*h).wick_windows & bit),
              "window expired early or late");
        bit <<= 1;
    }
    windows.verify_unchanged();
    auto upper_plan = plan;
    upper_plan["upper_wicks_v1"] = true;
    const auto upper = selection::prepare_abn(upper_plan, (root / "upper.bin").string(), 2, false, true);
    upper_plan["windows_features_v1"] = {{"path", upper.at("path")}, {"sha256", upper.at("sha256")}};
    selection::FeatureReader upper_reader(plan.at("selection_features"));
    rejected = false;
    try { upper_reader.attach_windows(upper_plan); } catch (const grid::Error&) { rejected = true; }
    check(rejected, "upper-only flags admitted for both directions");
    upper_plan["configurations"] = J::parse(R"([{"mr_v1":{"wick_signal":"up","wick_days":60}}])");
    upper_reader.attach_windows(upper_plan);
    const auto market = upper_reader.source_index(inputs[7]["id"], inputs[7]["sha256"]);
    check(!upper_reader.lookup(market, start + t + 2*h).wick_windows &&
          upper_reader.lookup(market, start + t + 3*h).wick_windows == 63,
          "upper-only detection must ignore the repeated lows until repeated highs");
    check(at(2, 96 * day).abn10 < 0, "first week not skipped");
    check(at(2, 97 * day).abn_eqb == 0 && at(2, 98 * day - grid::minute_ms).abn_eqb == 0,
          "touch, same-day leakage or zero handling");
    check(at(2, 98 * day).abn_eqb == 25, "strict sale of initial inventory");
    check(at(2, 99 * day).abn10 < 0 && at(2, 99 * day).abn_eqb < 0, "out of range");
    check(at(5, 98 * day).abn10 < 0, "sparse score");
    check(std::abs(at(6, 97 * day).abn_eqb - 25) < 1e-12, "promoted archive price or tail join");
    for (unsigned i : {3U, 4U}) {
        check(at(i, cut - grid::minute_ms).abn10 >= 0, "lost pre-reset score");
        check(at(i, cut).abn10 < 0 && at(i, 197 * day).abn10 < 0 && at(i, 198 * day).abn10 == 0,
              "reset failed to isolate histories");
    }
    for (int d = 97; d < 214; ++d) {
        const auto f = at(0, d * day);
        const auto step = d >= 98 && d <= 127 ? 45U : 50U;
        const auto tick = d >= 145 ? 2U : 1U;
        check(std::abs(f.abn10 - direct(varied, d * day, 10, tick)) < 1e-9, "fixed ABN diverged");
        check(std::abs(f.abn_eqb - direct(varied, d * day, step, tick)) < 1e-9, "variable ABN diverged");
    }
}
} // namespace

int main() {
    try {
        auto name = (fs::temp_directory_path() / "grid-abn-XXXXXX").string();
        check(::mkdtemp(name.data()) != nullptr, "cannot create fixture");
        struct Cleanup { fs::path path; ~Cleanup() { std::error_code e; fs::remove_all(path, e); } } cleanup{name};
        run(name);
        return 0;
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
