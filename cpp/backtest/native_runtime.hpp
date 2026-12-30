#pragma once
#include "engine.hpp"
#include "runtime_store.hpp"
#include "sweep_portfolio_policy.hpp"
#include <mutex>
#include <set>

namespace grid::runtime {
class Runtime {
public:
    Runtime(const std::filesystem::path&, const Json& configuration);
    ~Runtime();
    Runtime(const Runtime&) = delete;
    Runtime& operator=(const Runtime&) = delete;
    [[nodiscard]] Json call(const Json& request);
private:
    struct Allocation {
        Json market;
        EngineContext context;
        EngineState state;
        std::unique_ptr<sweep::selection::ObservedStream> history;
        std::int64_t last_bar = 0;
        std::int64_t last_fill_ms = 0;
        std::uint32_t last_bits = 0;
        bool selected = false, global_exit = false, venue_exit = false;
        std::int64_t first_exit_ms = 0, last_exit_price_ms = 0;
        std::uint64_t exit_episode = 0;
        std::string wait = "history";
        std::string buy_exclusion;
        std::map<std::int64_t, Json> bindings;
    };
    struct Cycle {
        Rational peak;
        std::map<std::string, Rational> baseline;
        std::uint64_t signals = 0, completed = 0;
        std::uint64_t superseded = 0;
        std::map<std::uint64_t,std::set<std::string>> episodes;
    };
    Store store_;
    Json config_, profile_;
    std::string config_hash_, run_id_;
    std::map<std::string, std::unique_ptr<Allocation>> allocations_;
    std::map<std::string, Rational> funds_;
    std::map<std::string, Cycle> cycles_;
    std::map<std::string, Json> commands_;
    std::map<std::string, Json> committed_allocations_;
    std::vector<Rational> ranking_factors_;
    Rational venue_target_, global_target_;
    std::set<std::string> changed_commands_;
    std::set<std::string> active_allocations_;
    std::vector<int> account_locks_;
    std::int64_t now_ = 0, selection_epoch_ = -1, command_counter_ = 0;
    bool running_ = false, recovery_ = true;
    bool failed_ = false;
    std::set<std::pair<std::string,std::int64_t>> observed_;
    std::vector<std::string> feature_queries_;
    std::mutex mutex_;
    void restore(const Json&);
    void commit(const Json& input, const std::vector<std::string>& changed,
                const std::string& key = {});
    [[nodiscard]] Json snapshot(bool include_commands = true) const;
    [[nodiscard]] Json allocation(const Allocation&) const;
    void restore_allocation(const std::string&, const Json&);
    [[nodiscard]] EngineContext context(const Json&) const;
    void transition(const std::string&, Transition);
    void evaluate(const std::string&);
    [[nodiscard]] std::vector<std::string> working_keys() const;
    void cancel(const std::string&, std::int64_t);
    void withdraw_buys(const std::string&);
    void select(bool manage_orders = true);
    void portfolio();
    void exit(const std::string& scope);
    void exit_order(const std::string&);
    void observations(const Json&);
    [[nodiscard]] Json status() const;
    [[nodiscard]] Json dispatch(const Json&);
    [[nodiscard]] Json process(const Json&);
};
[[nodiscard]] Rational number(const Json&);
} // namespace grid::runtime

extern "C" {
const char* grid_runtime_instrument_policy_sha256();
void* grid_runtime_open(const char* directory, const char* configuration);
const char* grid_runtime_call(void* handle, const char* request);
const char* grid_runtime_error();
void grid_runtime_close(void* handle);
}
