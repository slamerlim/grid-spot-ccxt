#include "native_runtime.hpp"
#include "history.hpp"
#include "instrument_policy.hpp"
#include <bit>
#include <cmath>
#include <fcntl.h>
#include <fstream>
#include <limits>
#include <openssl/rand.h>
#include <set>
#include <sys/file.h>
#include <unistd.h>

namespace grid::runtime {
namespace {
void require(bool condition, const char* reason) { if (!condition) throw Error(reason); }
std::string text(const Json& j, const char* key) { return j.at(key).get<std::string>(); }
std::int64_t timestamp(const Json& value) {
    require(value.is_number_integer(),"integer UTC timestamp required");
    if(value.is_number_unsigned())
        require(value.get<std::uint64_t>()<=static_cast<std::uint64_t>(max_timestamp_ms),"UTC timestamp outside supported range");
    else require(value.get<std::int64_t>()>=0&&value.get<std::int64_t>()<=max_timestamp_ms,
        "UTC timestamp outside supported range");
    return value.get<std::int64_t>();
}
std::uint32_t price_bits(const Json& value) {
    require(value.is_number_unsigned()&&value.get<std::uint64_t>()<=std::numeric_limits<std::uint32_t>::max(),
        "unsigned float32 price bits required");
    return value.get<std::uint32_t>();
}
std::string id(const Json& j, const char* key) {
    const auto result = text(j, key);
    require(!result.empty() && result.size() <= 256 && result.find_first_of("\r\n\t") == std::string::npos,
            "invalid runtime identity"); return result;
}
Json money(const Rational& value) { return value.str(); }
Rational coefficient(const Units& value, const Rational& quantum) {
    return value==0?Rational():value.rational()*quantum;
}
Fee fee(const Json& j) {
    Fee f{text(j,"currency"),number(j.at("rate")),number(j.at("increment")),std::nullopt,j.at("max_settlements")};
    if (j.contains("quote_per_token") && !j.at("quote_per_token").is_null()) f.quote_per_token = number(j.at("quote_per_token"));
    f.validate(); return f;
}
Scope scope(const Json& j) {
    return {text(j,"venue"),text(j,"account"),text(j,"symbol"),text(j,"allocation"),text(j,"strategy"),text(j,"cycle")};
}
FillEvent fill_event(const Json& j) {
    FillEvent f{scope(j.at("scope")),text(j,"trade_id"),j.at("order_id"),number(j.at("amount")),number(j.at("price")),std::nullopt};
    if (!j.at("fees").is_null()) {
        f.fees.emplace();
        for (const auto& row : j.at("fees")) {
            ActualFee actual{text(row,"currency"),number(row.at("amount")),std::nullopt};
            if (!row.at("quote_value").is_null()) actual.quote_value = number(row.at("quote_value"));
            f.fees->push_back(std::move(actual));
        }
    }
    return f;
}
EngineState state(const Json& j, const EngineContext& c) {
    EngineState s; s.scope = scope(j.at("scope"));
    s.quote_cash = Units::exact(number(j.at("quote_cash")),c.quote_quantum);
    s.position_cost = Units::exact(number(j.at("position_cost")),c.quote_quantum);
    s.position_principal = Units::exact(number(j.at("position_principal")),c.quote_quantum);
    s.realized_pnl = Units::exact(number(j.at("realized_pnl")),c.quote_quantum);
    for (const auto& row : j.at("fee_balances"))
        s.fee_balances[text(row,"currency")] = Units::exact(number(row.at("amount")),c.token_quantum);
    s.config_revision=j.at("config_revision"); s.generation=j.at("market_generation");
    s.phase=text(j,"phase"); s.mode=text(j,"mode"); s.control_revision=j.at("control_revision");
    s.round_id=j.at("round_id"); s.next_id=j.at("next_id"); s.next_level=j.at("next_level");
    s.ladder_credits=j.at("ladder_credits"); s.reconcile_revision=j.at("reconcile_revision");
    s.sell_dirty=j.at("sell_dirty"); s.replacements=j.at("replacements");
    s.full_grid_placed=j.at("sweep_full_grid_placed");
    s.sweep_reseed=j.value("sweep_reseed",false);
    if (!j.at("anchor").is_null()) s.anchor=number(j.at("anchor"));
    if (!j.at("seed_id").is_null()) s.seed_id=j.at("seed_id").get<std::int64_t>();
    if (!j.at("reconcile_reason").is_null()) s.reconcile_reason=text(j,"reconcile_reason");
    if (!j.at("entry_reference").is_null()) s.entry_reference=number(j.at("entry_reference"));
    if (!j.at("last_executed_sell_price").is_null()) s.last_executed_sell_price=number(j.at("last_executed_sell_price"));
    for (const auto& row : j.at("orders")) {
        EngineOrder o; o.id=row.at("id"); o.round_id=row.at("round_id"); o.buy=row.at("side")=="buy";
        o.role=text(row,"role"); o.price=number(row.at("price"));
        o.amount=Units::exact(number(row.at("amount")),c.base_quantum);
        o.filled=Units::exact(number(row.at("filled")),c.base_quantum);
        o.gross_cost=Units::exact(number(row.at("gross_cost")),c.quote_quantum);
        o.acquisition_fee=Units::exact(number(row.at("acquisition_fee")),c.quote_quantum);
        o.config_revision=row.at("config_revision"); o.generation=row.at("market_generation");
        for (const auto& reserve : row.at("reserves")) {
            const auto currency=text(reserve,"currency"); o.reserves[currency]=Units::exact(number(reserve.at("amount")),c.quantum(currency));
        }
        o.fee_rule=fee(row.at("fee_rule"));
        if (!row.at("level").is_null()) o.level=row.at("level").get<unsigned>();
        o.acknowledged=row.at("acknowledged"); o.unknown=row.at("unknown"); o.cancel_requested=row.at("cancel_requested");
        if (!row.at("terminal_amount").is_null()) o.terminal_amount=Units::exact(number(row.at("terminal_amount")),c.base_quantum);
        o.terminal_proven=row.at("terminal_proven"); s.orders.push_back(std::move(o));
    }
    for (const auto& row : j.at("fills")) s.fills.push_back(fill_event(row));
    for (const auto& row : j.at("lots")) s.lots.push_back({row.at("order_id"),Units::exact(number(row.at("quantity")),c.base_quantum),number(row.at("execution_price"))});
    return s;
}
const EngineOrder& order(const EngineState& s, std::int64_t oid) {
    for (const auto& o:s.orders) if (o.id==oid) return o;
    throw Error("order not owned by this allocation");
}
std::string pool(const Json& market) { return text(market,"venue")+":"+text(market,"account"); }
std::string buy_exclusion(const Json& market) {
    return grid::instrument_exclusion(text(market,"venue"),text(market,"base"),
                                      market.at("leveraged").get<bool>());
}
bool exposure(const EngineState& s) {
    return s.owned_base()>0 || std::any_of(s.orders.begin(),s.orders.end(),[](const auto& o){return !o.terminal();});
}
std::string trade_key(const Json& market, const std::string& trade) {
    return identity(Json::array({"fill",market.at("venue"),market.at("account"),market.at("symbol"),trade}));
}
} // namespace

Rational number(const Json& j) {
    require(j.is_string(), "exact numeric string required"); const auto v=j.get<std::string>();
    require(!v.empty() && v.size()<=8192, "runtime number bound");
    const auto slash=v.find('/');
    if(slash!=std::string::npos)
        return sweep::units::Scale().decode(sweep::units::Integer(v.substr(0,slash))) /
               sweep::units::Scale().decode(sweep::units::Integer(v.substr(slash+1)));
    if(v.find_first_of("eE")!=std::string::npos) return Rational(v);
    auto digits=v; const auto dot=digits.find('.');
    if(dot==std::string::npos) return sweep::units::Scale().decode(sweep::units::Integer(digits));
    const auto places=digits.size()-dot-1; require(places<=4096, "runtime decimal bound"); digits.erase(dot,1);
    return sweep::units::Scale(static_cast<unsigned>(places),static_cast<unsigned>(places)).decode(sweep::units::Integer(digits));
}

EngineContext Runtime::context(const Json& market) const {
    if (!market.value("eligible",false) || !market.contains("rules") || market.at("rules").is_null()) {EngineContext empty;return empty;}
    const auto& rules=market.at("rules");
    auto sr=sweep::orders::Rules(rules);
    EngineContext c;
    const auto amount=sr.amount_tick * sweep::units::Scale().decode(sr.stride);
    c.market={sr.price_tick,amount,{sr.price_tick,std::nullopt},
        {sr.min_amount,sr.max_amount.sign()?std::optional(sr.max_amount):std::nullopt},
        {sr.min_cost,sr.max_cost.sign()?std::optional(sr.max_cost):std::nullopt},
        {sr.min_amount,sr.max_amount.sign()?std::optional(sr.max_amount):std::nullopt},
        {sr.min_cost,sr.max_cost.sign()?std::optional(sr.max_cost):std::nullopt}};
    c.market.validate(); c.sweep_orders=SweepOrderContext{sweep::orders::PairPolicy(profile_.at("configuration")),std::move(sr)};
    c.base_quantum=c.token_quantum=Rational("1e-96"); c.quote_quantum=c.base_quantum.power(2);
    c.buy_fee=fee(config_.at("paper_buy_fee")); c.sell_fee=fee(config_.at("paper_sell_fee"));
    c.policy.spacing=c.sweep_orders->policy.step; c.policy.net_target=Rational(".01");
    c.policy.max_quote_committed=number(config_.at("max_quote_per_symbol"));
    c.policy.lower_price=c.market.price_tick; c.policy.upper_price=Rational("1e96");
    c.policy.cost_quantum=c.quote_quantum; c.policy.max_spread=number(config_.at("max_spread"));
    c.policy.max_source_age_ms=config_.at("book_age_ms");
    c.policy.max_lots=184; c.policy.max_open_orders=185;
    c.policy.max_order_records=20000; c.policy.max_fill_records=100000;
    c.policy.max_replacements=config_.at("max_replacements");
    c.rules_observed_ms=timestamp(market.at("observed_ms")); c.fees_observed_ms=c.rules_observed_ms;
    return c;
}
Runtime::Runtime(const std::filesystem::path& directory,const Json& configuration)
    :store_(directory),config_(configuration),profile_(config_.at("profile")),config_hash_(identity(config_)) {
    require(config_.at("schema")=="grid-native-runtime-v1" && config_.at("mode")=="paper" &&
            config_.at("live_enabled")==false, "only explicit native paper configuration is admitted");
    const auto& row=profile_.at("configuration"); const auto& options=profile_.at("strategy_plan_options");
    const std::set<std::string> fields{"id","step_pct","tp_pct","grid_depth_pct","exchange_tp_pct","global_tp_pct",
        "prepost_full_grid_v1","independent_minute_tp_cycles_v1","portfolio_selection_v1","tp_freshness_v1","record_portfolio_phases_v1"};
    const std::set<std::string> plan_fields{"execution_model","matrix_kind","grid_buy_policy_v2","observed_bars_v1",
        "release_closed_pairs_on_global_tp_v1","release_closed_pairs_on_venue_tp_v1","reprice_sell_on_new_minute_v1",
        "reprice_sell_on_scope_tp_v1","selection_review_minutes"};
    for(const auto& [key,value]:row.items()){(void)value;require(fields.contains(key),"unsupported strategy field");}
    for(const auto& [key,value]:options.items()){(void)value;require(plan_fields.contains(key),"unsupported strategy plan field");}
    const std::set<std::string> selection_fields{"score","weight","top_k","one_per_venue"};
    for(const auto& [key,value]:row.at("portfolio_selection_v1").items()){
        (void)value;require(selection_fields.contains(key),"unsupported selection field");
    }
    const sweep::orders::PairPolicy pair_policy(row);
    sweep::orders::validate_aggregate_pair(pair_policy);
    ranking_factors_=sweep::orders::factors(pair_policy.ratio);
    venue_target_=Rational(sweep::orders::aggregate_tp_half_percent(row,"exchange_tp_pct",true))/Rational(200);
    global_target_=Rational(sweep::orders::aggregate_tp_half_percent(row,"global_tp_pct",true))/Rational(200);
    require(options.at("selection_review_minutes").is_number_unsigned()&&
        sweep::selection::valid_review_minutes(options.at("selection_review_minutes").get<std::uint64_t>()),
        "invalid portfolio review interval");
    require(!row.contains("record_portfolio_phases_v1")||row.at("record_portfolio_phases_v1").is_boolean(),
        "invalid research phase reporting option");
    require(row.at("prepost_full_grid_v1")==true && row.at("independent_minute_tp_cycles_v1")==true &&
        row.at("tp_freshness_v1")=="portfolio" && row.at("portfolio_selection_v1").at("weight")=="fixed" &&
        options.at("execution_model")=="limit_orders_v1" && options.at("matrix_kind")=="aggregate_tp_v1" &&
        options.at("grid_buy_policy_v2")=="skip" && options.at("observed_bars_v1")==true &&
        options.at("release_closed_pairs_on_global_tp_v1")==true && options.at("release_closed_pairs_on_venue_tp_v1")==true &&
        options.at("reprice_sell_on_new_minute_v1")==true && options.at("reprice_sell_on_scope_tp_v1")==true,
        "unsupported native profile option");
    const auto& selection=row.at("portfolio_selection_v1");
    require(selection.at("top_k").is_number_unsigned()&&
        (!selection.contains("one_per_venue")||selection.at("one_per_venue")==true),
        "invalid portfolio selection policy");
    const auto top=selection.at("top_k").get<std::uint64_t>();
    require(sweep::selection::valid_selection_count(top) && config_.at("max_markets").get<std::size_t>()>=top &&
        config_.at("max_markets").get<std::size_t>()<=100000 && config_.at("max_active_allocations").get<std::size_t>()>=top &&
        config_.at("book_age_ms").get<std::int64_t>()>0 && config_.at("max_replacements").get<unsigned>()>0 &&
        number(config_.at("max_quote_per_symbol")).sign()>0, "invalid runtime limits");
    const auto ranking=text(row.at("portfolio_selection_v1"),"score");
    require(ranking=="protected" || ranking=="sigma", "unsupported native ranking");
    require(!config_.at("venues").empty() && config_.at("venues").size()<=10000, "empty or excessive venue roster");
    try {
        for(const auto& venue:config_.at("venues")) {
            const auto name=id(venue,"id"), account=id(venue,"account"), key=name+":"+account;
            require(name!="*"&&name.find(':')==std::string::npos&&account.find(':')==std::string::npos,
                "global scope and account/venue separators are reserved");
            require(!funds_.contains(key)&&!cycles_.contains(name), "one allocated account per venue required");
            const auto cash=number(venue.at("allocated_usdt")); require(cash.sign()>=0,"negative allocated funding"); funds_[key]=cash;
            // Locks are shared across journal directories; copies cannot create a
            // second financial owner for the same explicitly named paper account.
            const auto lock=std::filesystem::path("/tmp")/("grid-paper-account-"+identity(Json::array({::getuid(),name,account}))+".lock");
            int fd=::open(lock.c_str(),O_RDWR|O_CREAT|O_CLOEXEC|O_NOFOLLOW,0600);
            if(fd<0 || ::flock(fd,LOCK_EX|LOCK_NB)!=0) {if(fd>=0)(void)::close(fd); throw Error("allocated account already owned");}
            account_locks_.push_back(fd); cycles_.try_emplace(name);
        }
        cycles_.try_emplace("*");
        store_.replay([this](const Json& record){restore(record);});
        // A saved selection is not authority to open fresh risk under today's
        // universe. Keep the allocation and its rules for reconciliation and TP.
        for(auto& [key,a]:allocations_) {
            (void)key;
            a->buy_exclusion=buy_exclusion(a->market);
            if(!a->buy_exclusion.empty()) {
                a->selected=false;
                a->context.allow_new_exposure=false;
                a->wait=a->buy_exclusion;
            }
        }
        if(!store_.sequence()) {
            std::array<unsigned char,32> random{}; require(RAND_bytes(random.data(),static_cast<int>(random.size()))==1,"runtime identity generation failed");
            run_id_=hex(random); commit({{"type","initialize"}},{});
        }
        recovery_=true; // Recovery hold is transient and cannot be cleared by a saved flag.
    } catch(...) {for(int fd:account_locks_)(void)::close(fd); throw;}
}
Runtime::~Runtime(){for(int fd:account_locks_)(void)::close(fd);}

Json Runtime::allocation(const Allocation& a) const {
    Json encoded=engine_state_value(a.state,a.context);
    if (!a.context.sweep_orders) {
        encoded["position_principal"]="0"; encoded["sweep_full_grid_placed"]=false;
    }
    encoded["entry_reference"]=a.state.entry_reference?money(*a.state.entry_reference):Json(nullptr);
    encoded["last_executed_sell_price"]=a.state.last_executed_sell_price?money(*a.state.last_executed_sell_price):Json(nullptr);
    Json bindings=Json::array(); for(const auto& [oid,b]:a.bindings)bindings.push_back({oid,b});
    Json book=nullptr;
    if(a.context.book)book={{"bid",money(a.context.book->bid)},{"ask",money(a.context.book->ask)},
        {"observed_ms",a.context.book->observed_ms},{"generation",a.context.book->generation}};
    return {{"market",a.market},{"state",encoded},{"bindings",bindings},{"book",book},
        {"selected",a.selected},{"global_exit",a.global_exit},{"venue_exit",a.venue_exit},
        {"first_exit_ms",a.first_exit_ms},{"last_exit_price_ms",a.last_exit_price_ms},{"exit_episode",a.exit_episode},
        {"last_fill_ms",a.last_fill_ms},{"wait",a.wait}};
}
void Runtime::restore_allocation(const std::string& key,const Json& j) {
    auto& ptr=allocations_[key];
    if(!ptr){ptr=std::make_unique<Allocation>(); ptr->history=std::make_unique<sweep::selection::ObservedStream>();}
    auto& a=*ptr; a.market=j.at("market"); a.context=context(a.market); a.state=state(j.at("state"),a.context);
    if(exposure(a.state))active_allocations_.insert(key);else active_allocations_.erase(key);
    a.selected=j.at("selected"); a.global_exit=j.at("global_exit"); a.venue_exit=j.at("venue_exit");
    a.first_exit_ms=j.at("first_exit_ms"); a.last_exit_price_ms=j.at("last_exit_price_ms"); a.wait=text(j,"wait");
    a.exit_episode=j.at("exit_episode");
    a.last_fill_ms=j.at("last_fill_ms");
    a.bindings.clear(); for(const auto& b:j.at("bindings"))a.bindings.emplace(b[0].get<std::int64_t>(),b[1]);
    if(!j.at("book").is_null()) {const auto& b=j.at("book"); a.context.book=Book{number(b.at("bid")),number(b.at("ask")),timestamp(b.at("observed_ms")),b.at("generation")};}
    committed_allocations_[key]=j;
}
Json Runtime::snapshot(bool include_commands) const {
    Json pools=Json::object(),cycles=Json::object(),commands=Json::object();
    for(const auto& [key,value]:funds_)pools[key]=money(value);
    for(const auto& [key,c]:cycles_) {
        Json baselines=Json::object(); for(const auto& [symbol,b]:c.baseline)baselines[symbol]=money(b);
        Json episodes=Json::array();for(const auto& [episode,members]:c.episodes)episodes.push_back({episode,members});
        cycles[key]={{"peak",money(c.peak)},{"baseline",baselines},{"signals",c.signals},{"completed",c.completed},
            {"superseded",c.superseded},{"episodes",episodes}};
    }
    if(include_commands)for(const auto& [key,c]:commands_)commands[key]=c;
    return {{"config_hash",config_hash_},{"run_id",run_id_},{"now_ms",now_},{"selection_epoch",selection_epoch_},
        {"counter",command_counter_},{"running",running_},{"funds",pools},{"cycles",cycles},{"commands",commands}};
}
void Runtime::commit(const Json& input,const std::vector<std::string>& changed,const std::string& key) {
    Json rows=Json::object(); for(const auto& symbol:changed) {
        if(rows.contains(symbol))continue;
        auto current=allocation(*allocations_.at(symbol));
        const auto saved=committed_allocations_.find(symbol);
        if(saved==committed_allocations_.end()||saved->second!=current)rows[symbol]=std::move(current);
    }
    auto globals=snapshot(false);globals.erase("commands");
    Json commands=Json::object();for(const auto& command:changed_commands_)
        commands[command]=commands_.contains(command)?commands_.at(command):Json(nullptr);
    Json record{{"version",2},{"input",input},{"runtime",globals},{"allocations",rows},{"command_changes",commands}};
    record["feature_queries"]=feature_queries_;
    if(!key.empty())record["key"]=key;
    store_.append(record);
    // This cache only elides byte-identical durable snapshots. Reducer/account
    // validation always runs against the current state; advance it after fsync.
    for(const auto& [symbol,current]:rows.items())committed_allocations_[symbol]=current;
    changed_commands_.clear();
    feature_queries_.clear();
}
void Runtime::restore(const Json& record) {
    require(record.at("version")==1||record.at("version")==2,"unsupported native transaction");
    if(record.contains("refusal")){require(record.at("config_hash")==config_hash_,"audit configuration identity mismatch");return;}
    const auto& s=record.at("runtime");
    require(s.at("config_hash")==config_hash_,"native configuration identity mismatch");
    run_id_=text(s,"run_id"); now_=timestamp(s.at("now_ms")); selection_epoch_=s.at("selection_epoch");
    command_counter_=s.at("counter"); running_=s.at("running");
    funds_.clear(); for(const auto& [k,v]:s.at("funds").items())funds_[k]=number(v);
    cycles_.clear(); for(const auto& [k,v]:s.at("cycles").items()) {
        auto& c=cycles_[k]; c.peak=number(v.at("peak")); c.signals=v.at("signals"); c.completed=v.at("completed");
        c.superseded=v.at("superseded");for(const auto& row:v.at("episodes"))c.episodes[row[0].get<std::uint64_t>()]=row[1].get<std::set<std::string>>();
        for(const auto& [symbol,b]:v.at("baseline").items())c.baseline[symbol]=number(b);
    }
    if(record.at("version")==1){commands_.clear();for(const auto& [k,v]:s.at("commands").items())commands_[k]=v;}
    else for(const auto& [k,v]:record.at("command_changes").items()) {
        if(v.is_null())commands_.erase(k);else commands_[k]=v;
    }
    for(const auto& [k,v]:record.at("allocations").items())restore_allocation(k,v);
    const auto& input=record.at("input");
    if(input.at("type")=="bars") {
        auto& a=*allocations_.at(text(input,"market"));
        for(const auto& bar:input.at("bars")) {
            const auto at=timestamp(bar.at(0)); const auto bits=price_bits(bar.at(1));
            if(at>a.last_bar){a.history->close(at,bits);a.last_bar=at;a.last_bits=bits;}
        }
    }
    // Reproduce accumulator trimming at exactly the same decision instants.
    // Only replaying candles can otherwise alter floating statistical grouping
    // across idle periods, even though all financial coefficients remain exact.
    for(const auto& key:record.at("feature_queries"))
        (void)allocations_.at(key.get<std::string>())->history->at(now_);
}

void Runtime::transition(const std::string& key,Transition t) {
    auto& a=*allocations_.at(key); const auto& c=a.context;
    a.state=std::move(t.state); a.wait=t.notices.empty()?"":t.notices.front();
    if(exposure(a.state))active_allocations_.insert(key);else active_allocations_.erase(key);
    // Return every unreserved quote unit to its shared venue pool. Inventory
    // principal and unknown orders remain owned; neither is spendable cash.
    const auto retained=reserved(a.state,c,"QUOTE");
    const auto release=checked_sub(a.state.quote_cash,retained);
    require(release>=0,"shared pool reservation shortfall");
    funds_.at(pool(a.market))=funds_.at(pool(a.market))+coefficient(release,c.quote_quantum);
    a.state.quote_cash=retained;
    for(const auto& command:t.commands) {
        if(command.type=="Reconcile"){a.wait=command.reason;continue;}
        const auto oid=command.order?command.order->id:command.order_id;
        const auto& o=order(a.state,oid);
        const auto command_id=std::to_string(++command_counter_);
        auto& binding=a.bindings[oid];
        if(binding.is_null()) {
            const auto internal=identity(Json::array({run_id_,key,oid}));
            binding={{"internal_id",internal},{"client_id","g"+internal.substr(0,26)},
                {"external_id",nullptr},{"attempted",false},{"cancel_attempted",false}};
        }
        commands_[command_id]={{"id",command_id},{"market",key},{"venue",a.market.at("venue")},
            {"account",a.market.at("account")},{"symbol",a.market.at("symbol")},
            {"kind",command.type},{"order_id",oid},{"order_type","limit"},{"side",o.buy?"buy":"sell"},
            {"price",money(o.price)},{"amount",money(coefficient(o.amount,c.base_quantum))},
            {"client_id",binding.at("client_id")},{"external_id",binding.at("external_id")},
            {"status","queued"},{"generation",o.generation}};
        changed_commands_.insert(command_id);
    }
    require(commands_.size()<=config_.at("max_pending_commands").get<std::size_t>(),"command queue full");
}
void Runtime::evaluate(const std::string& key) {
    auto& a=*allocations_.at(key); auto& c=a.context; c.now_ms=now_;
    if (!c.sweep_orders) {a.wait="market_rules_unknown";return;}
    if(a.state.sell_dirty) {
        std::vector<std::int64_t> unsent;
        for(const auto& o:a.state.orders)if(!o.buy&&!o.terminal()&&!a.bindings.at(o.id).at("attempted").get<bool>())unsent.push_back(o.id);
        for(auto oid:unsent)cancel(key,oid);
    }
    if (!exposure(a.state)) {
        if (active_allocations_.size()>=config_.at("max_active_allocations").get<std::size_t>()) {a.wait="allocation_capacity";return;}
    }
    // Paper fees are declared configuration, never account-fee evidence.
    c.fees_observed_ms=now_;
    c.rules_observed_ms=a.market.at("observed_ms");
    if(c.rules_observed_ms<=now_&&now_-c.rules_observed_ms<=config_.at("rules_age_ms").get<std::int64_t>())c.rules_observed_ms=now_;
    c.allow_new_exposure=running_ && !recovery_ && a.selected && a.buy_exclusion.empty() && !a.global_exit && !a.venue_exit;
    auto& cash=funds_.at(pool(a.market)); a.state.quote_cash=checked_add(a.state.quote_cash,Units::exact(cash,c.quote_quantum)); cash=Rational();
    // ReconciledEvent schedules the existing reducer without inventing a fill.
    if(!a.state.reconcile_reason)
        transition(key,reduce(a.state,ReconciledEvent{a.state.scope,c.config_revision,c.generation,std::nullopt,a.state.reconcile_revision},c));
    else transition(key,{a.state,{}, {},true});
}

std::vector<std::string> Runtime::working_keys() const {
    std::vector<std::string> keys;
    for(const auto& [key,a]:allocations_)
        if(a->selected||active_allocations_.contains(key)||a->global_exit||a->venue_exit||
           a->state.reconcile_reason||a->state.phase=="draining")keys.push_back(key);
    return keys;
}

void Runtime::cancel(const std::string& key,std::int64_t oid) {
    auto& a=*allocations_.at(key);
    if(!a.bindings.at(oid).at("attempted").get<bool>()) {
        auto safe=a.context;safe.book.reset();safe.allow_new_exposure=false;
        transition(key,reduce(a.state,ReportEvent{a.state.scope,oid,"rejected",Rational(),true},safe));
        for(auto it=commands_.begin();it!=commands_.end();) {
            if(it->second.at("market")==key&&it->second.at("order_id")==oid){changed_commands_.insert(it->first);it=commands_.erase(it);}else ++it;
        }
    } else transition(key,request_cancel(a.state,oid));
}

void Runtime::withdraw_buys(const std::string& key) {
    const auto& a=*allocations_.at(key);
    std::vector<std::int64_t> ids;
    for(const auto& o:a.state.orders)if(o.buy&&!o.terminal()&&!o.cancel_requested) {
        // An unconfirmed attempt retains its original reconciliation hold.
        if(a.state.reconcile_reason&&(o.unknown||!o.acknowledged)&&a.bindings.at(o.id).at("attempted")==true)continue;
        ids.push_back(o.id);
    }
    for(auto oid:ids)cancel(key,oid);
}

void Runtime::select(bool manage_orders) {
    struct Candidate{std::string key,asset;std::size_t venue;double score;Rational minimum;};
    std::vector<Candidate> candidates;
    std::map<std::string,std::string> locked;
    std::map<std::string,std::size_t> venues;
    std::map<std::string,std::set<std::string>> topology;
    for(const auto& [key,ptr]:allocations_) {
        const auto& a=*ptr; const auto asset=text(a.market,"asset"),venue=text(a.market,"venue");
        if(exposure(a.state))require(locked.emplace(asset,key).second,"two allocations own the same asset");
        if(!a.buy_exclusion.empty())continue;
        if(!venues.contains(venue))venues[venue]=venues.size();
        if(a.last_bar>now_-30LL*86400000)topology[asset].insert(venue);
    }
    std::map<std::string,std::size_t> best;
    const auto& policy=profile_.at("configuration").at("portfolio_selection_v1");
    const auto less=[&](std::size_t lhs,std::size_t rhs){const auto& a=candidates[lhs];const auto& b=candidates[rhs];
        return sweep::selection::better(a.score,a.minimum,a.key,b.score,b.minimum,b.key);};
    for(auto& [key,ptr]:allocations_) {
        auto& a=*ptr; a.selected=false;
        if(!a.buy_exclusion.empty()){a.wait=a.buy_exclusion;continue;}
        if(!a.market.at("eligible").get<bool>()){a.wait="ineligible";continue;}
        const auto rules_at=timestamp(a.market.at("observed_ms"));
        if(rules_at>now_){a.wait="market_rules_future";continue;}
        if(now_-rules_at>config_.at("rules_age_ms").get<std::int64_t>()){a.wait="market_rules_stale";continue;}
        const auto asset=text(a.market,"asset");
        if(locked.contains(asset)&&locked.at(asset)!=key){a.wait="owned_on_other_venue";continue;}
        auto f=a.history->at(now_);feature_queries_.push_back(key);
        const auto flags=sweep::selection::anchor_valid|sweep::selection::sigma_valid|
            (policy.at("score")=="protected"?sweep::selection::trend_valid|sweep::selection::drawdown_valid:0U);
        if((f.flags&flags)!=flags || topology[asset].empty()){a.wait="history";continue;}
        const auto& selected=*a.context.sweep_orders;
        const auto anchor=selected.rules.round(Float32Price{f.anchor_bits}.exact());
        if(anchor.sign()<=0){a.wait="invalid_grid";continue;}
        const auto cost=sweep::orders::ranking_cost(selected.policy,selected.rules,anchor,&ranking_factors_);
        if(cost.sign()<=0){a.wait="invalid_grid";continue;}
        const auto score=policy.at("score")=="sigma"?f.sigma7:sweep::selection::protected_score(f);
        candidates.push_back({key,asset,venues.at(text(a.market,"venue")),score,cost}); const auto index=candidates.size()-1;
        if(!best.contains(asset)||less(index,best.at(asset)))best[asset]=index;
        a.wait="outside_top";
    }
    std::vector<std::size_t> chosen;for(const auto& [asset,index]:best){(void)asset;chosen.push_back(index);}
    sweep::selection::rank_and_limit(chosen,policy.at("top_k"),policy.value("one_per_venue",false),less,[&](auto index){return candidates[index].venue;});
    for(auto index:chosen){auto& a=*allocations_.at(candidates[index].key);a.selected=true;a.wait="selected";}
    if(!manage_orders)return;
    // At a shared decision instant the research engine admits selected markets
    // in source-ID order. Ranking chooses membership, not funding priority.
    for(auto& [key,ptr]:allocations_)if(!ptr->selected)withdraw_buys(key);
    std::vector<std::string> selected_keys;
    for(auto index:chosen)selected_keys.push_back(candidates[index].key);
    std::sort(selected_keys.begin(),selected_keys.end());
    for(const auto& key:selected_keys)evaluate(key);
}

void Runtime::exit(const std::string& selected_scope) {
    ++cycles_.at(selected_scope).signals;
    for(auto& [key,ptr]:allocations_) {
        auto& a=*ptr; const auto venue=text(a.market,"venue");
        if((selected_scope!="*"&&selected_scope!=venue)||a.global_exit||(selected_scope!="*"&&a.venue_exit))continue;
        if(exposure(a.state)) {
            if(!a.first_exit_ms)a.first_exit_ms=now_;
            if(a.venue_exit) {
                auto& old=cycles_.at(venue);auto& members=old.episodes.at(a.exit_episode);members.erase(key);
                if(members.empty()){old.episodes.erase(a.exit_episode);++old.superseded;}
            }
            a.exit_episode=cycles_.at(selected_scope).signals;
            cycles_.at(selected_scope).episodes[a.exit_episode].insert(key);
            if(selected_scope=="*"){a.global_exit=true;a.venue_exit=false;}else if(!a.global_exit)a.venue_exit=true;
            std::vector<std::int64_t> local;
            for(const auto& o:a.state.orders)if(!o.terminal()&&!a.bindings.at(o.id).at("attempted").get<bool>())local.push_back(o.id);
            for(auto oid:local)cancel(key,oid);
            transition(key,reduce(a.state,ControlEvent{a.state.scope,checked_add(a.state.control_revision,1),"portfolio_exit"},a.context));
            std::vector<std::int64_t> sells;for(const auto& o:a.state.orders)if(!o.buy&&!o.terminal())sells.push_back(o.id);
            for(auto oid:sells)cancel(key,oid);
        }
    }
    for(auto& [scope_name,c]:cycles_)if(scope_name==selected_scope || selected_scope=="*") {
        c.peak=Rational();
        for(const auto& [key,ptr]:allocations_)if(scope_name=="*"||scope_name==text(ptr->market,"venue"))
            if(ptr->state.realized_pnl!=0||c.baseline.contains(key))
                c.baseline[key]=coefficient(ptr->state.realized_pnl,ptr->context.quote_quantum);
    }
}
void Runtime::exit_order(const std::string& key) {
    auto& a=*allocations_.at(key); if(!a.global_exit&&!a.venue_exit)return;
    auto& c=a.context; c.now_ms=now_;
    if(a.state.reconcile_reason)return;
    if(!exposure(a.state)) {
        const auto realized=coefficient(a.state.realized_pnl,c.quote_quantum);
        cycles_.at(text(a.market,"venue")).baseline[key]=realized;
        if(a.global_exit)cycles_.at("*").baseline[key]=realized;
        auto& cycle=cycles_.at(a.global_exit?"*":text(a.market,"venue"));
        auto& members=cycle.episodes.at(a.exit_episode);members.erase(key);
        if(members.empty()){cycle.episodes.erase(a.exit_episode);++cycle.completed;}
        a.exit_episode=0;
        a.global_exit=false;a.venue_exit=false;a.first_exit_ms=0;
        // Research release_closed_pairs preserves selection and starts the next
        // cycle from a fresh seed. A confirmed empty scope alone can arm this;
        // a later decision must still validate book/rules and the full budget.
        a.state.sweep_reseed=true;a.state.full_grid_placed=false;
        auto safe=c;safe.allow_new_exposure=false;
        transition(key,reduce(a.state,ControlEvent{a.state.scope,checked_add(a.state.control_revision,1),"active"},safe));return;
    }
    if(!c.book||!c.fresh(c.book->observed_ms)){a.wait="exit_waiting_for_fresh_book";return;}
    const auto& rules=c.sweep_orders->rules;
    const auto owned=coefficient(a.state.owned_base(),c.base_quantum);
    if(owned.sign()<=0)return;
    const auto amount=fee_adjusted_sell_amount(owned,c.market.amount_tick,c.sell_fee);
    if(amount.sign()<=0){a.wait="owned_dust";return;}
    const auto price=rules.round(max(c.book->bid,rules.min_cost/amount),true);
    if(!sweep::orders::fits(rules,price,amount)){a.wait="owned_dust";return;}
    bool working=false;
    std::vector<std::int64_t> cancel_ids;
    for(const auto& o:a.state.orders)if(!o.terminal()) {
        working=true;
        if(!o.buy&&now_/60000>a.last_exit_price_ms/60000&&(o.price!=price || coefficient(o.remaining(),c.base_quantum)!=amount))
            cancel_ids.push_back(o.id);
    }
    for(auto oid:cancel_ids)cancel(key,oid);
    if(working)return;
    if(a.state.replacements>=c.policy.max_replacements){a.wait="exit_replacement_bound";return;}
    transition(key,place_exit(a.state,c,price,amount));++a.state.replacements;a.last_exit_price_ms=now_;
}
void Runtime::portfolio() {
    struct Totals {
        Rational spent,cash,value,fees;
        bool complete=true,certain=true;
        std::size_t positions=0;
    };
    std::map<std::string,Totals> totals;
    for(const auto& [name,cycle]:cycles_){(void)cycle;totals.try_emplace(name);}
    // Observe each allocation once. Its exact valuation contributes to the
    // global cycle and (unless already exiting there) its own venue cycle.
    for(const auto& [key,ptr]:allocations_) {
        const auto& a=*ptr;const auto& c=a.context;const auto& s=a.state;
        if(a.global_exit)continue;
        bool certain=!s.reconcile_reason;
        for(const auto& o:s.orders)if(!o.terminal()&&
            (o.unknown||(a.bindings.at(o.id).at("attempted").get<bool>()&&!o.acknowledged)))certain=false;
        Rational cash_change,principal,value,fees;
        if(s.realized_pnl!=0)cash_change=coefficient(s.realized_pnl,c.quote_quantum);
        if(s.position_cost!=0)cash_change=cash_change-coefficient(s.position_cost,c.quote_quantum);
        if(s.position_principal!=0)principal=coefficient(s.position_principal,c.quote_quantum);
        const auto owned_units=s.owned_base();const bool position=owned_units>0;
        const bool marked=position&&c.book&&c.book->observed_ms<=now_&&
            now_-c.book->observed_ms<=c.policy.max_source_age_ms&&c.book->observed_ms/60000==now_/60000;
        if(marked) {
            const auto owned=coefficient(owned_units,c.base_quantum);
            const auto amount=fee_adjusted_sell_amount(owned,c.market.amount_tick,c.sell_fee);
            value=amount*c.book->bid;
            const auto estimated=c.sell_fee.estimate(c.book->bid,amount);
            if(c.sell_fee.currency!="BASE")fees=c.sell_fee.quote_cost(estimated,c.book->bid);
        }
        const auto add=[&](const std::string& name) {
            auto& total=totals.at(name);const auto& cycle=cycles_.at(name);
            total.certain=total.certain&&certain;
            const auto baseline=cycle.baseline.find(key);
            if(cash_change.sign())total.cash=total.cash+cash_change;
            if(baseline!=cycle.baseline.end()&&baseline->second.sign())total.cash=total.cash-baseline->second;
            if(principal.sign())total.spent=total.spent+principal;
            if(position){++total.positions;if(!marked)total.complete=false;}
            if(marked){total.value=total.value+value;total.fees=total.fees+fees;}
        };
        add("*");
        if(!a.venue_exit)add(text(a.market,"venue"));
    }
    bool global=false;std::vector<std::string> reached;
    for(auto& [scope_name,cycle]:cycles_) {
        const auto& total=totals.at(scope_name);
        cycle.peak=max(cycle.peak,total.spent);
        const auto& target=scope_name=="*"?global_target_:venue_target_;
        if(total.certain&&total.positions&&target.sign()>0&&cycle.peak.sign()>0&&(total.complete||scope_name=="*")&&
            sweep::selection::net_target_reached(total.cash,total.value,total.fees,cycle.peak*target)) {
            if(scope_name=="*")global=true;else reached.push_back(scope_name);
        }
    }
    if(global)exit("*");else for(const auto& name:reached)exit(name);
    for(const auto& [key,ptr]:allocations_){(void)ptr;exit_order(key);}
}

Json Runtime::dispatch(const Json& input) {
    require(running_&&!recovery_,"dispatch requires running reconciled runtime");
    const auto command_id=id(input,"id"); auto& cmd=commands_.at(command_id);
    require(cmd.at("status")=="queued","attempt already recorded; reconcile instead of resending");
    auto& a=*allocations_.at(text(cmd,"market")); const auto oid=cmd.at("order_id").get<std::int64_t>();
    const auto& o=order(a.state,oid);auto& b=a.bindings.at(oid);
    require(!o.terminal()&&!o.unknown&&o.generation==cmd.at("generation"),"stale or uncertain order command");
    if(cmd.at("kind")=="PlaceLimit") {
        require(!b.at("attempted").get<bool>()&&!a.state.reconcile_reason,"placement is already attempted or held");
        const auto rules_at=a.market.at("observed_ms").get<std::int64_t>();
        require(a.market.at("eligible")==true&&rules_at<=now_&&
            now_-rules_at<=config_.at("rules_age_ms").get<std::int64_t>(),"fresh market rules required before send");
        require(!o.buy||(a.selected&&a.buy_exclusion.empty()&&!a.global_exit&&!a.venue_exit),"BUY selection was revoked");
        a.context.now_ms=now_;a.context.validate_limit(o.price,coefficient(o.amount,a.context.base_quantum),o.buy);
        require(a.context.book&&a.context.fresh(a.context.book->observed_ms),"fresh book required before send");
        b["attempted"]=true;
    } else {
        require(!b.at("external_id").is_null()&&!b.at("cancel_attempted").get<bool>(),"cancellation identity missing or already attempted");
        b["cancel_attempted"]=true;cmd["external_id"]=b.at("external_id");
    }
    cmd["status"]="attempted";
    changed_commands_.insert(command_id);
    commit(input,{text(cmd,"market")}); return cmd;
}

void Runtime::observations(const Json& input) {
    const auto key=id(input,"market");auto& a=*allocations_.at(key);auto& c=a.context;c.now_ms=now_;
    const auto oid=input.at("order_id").get<std::int64_t>();const auto& owned=order(a.state,oid);
    auto& binding=a.bindings.at(oid);
    require(binding.at("attempted")==true,"observation cannot adopt an unattempted order");
    if(input.contains("client_id")&&!input.at("client_id").is_null())
        require(input.at("client_id")==binding.at("client_id"),"unknown supplied client identity");
    else require(!binding.at("external_id").is_null(),"first binding requires exact returned client identity");
    const auto external=id(input,"external_id");
    require(binding.at("external_id").is_null()||binding.at("external_id")==external,"external order identity conflict");
    for(const auto& [other_key,ptr]:allocations_)if(pool(ptr->market)==pool(a.market))
        for(const auto& [other_oid,b]:ptr->bindings)
            require((other_key==key&&other_oid==oid)||b.at("external_id")!=external,"duplicate external order claim");
    const Json terms{{"symbol",a.market.at("symbol")},{"side",owned.buy?"buy":"sell"},{"order_type","limit"}};
    for(const auto& [field,expected]:terms.items())
        if(input.contains(field)&&!input.at(field).is_null())require(input.at(field)==expected,"observed immutable order terms conflict");
    if(input.contains("amount"))require(number(input.at("amount"))==coefficient(owned.amount,c.base_quantum),"observed amount conflicts");
    if(input.contains("price"))require(number(input.at("price"))==owned.price,"observed price conflicts");
    const auto cumulative=number(input.at("filled"));
    require(cumulative>=coefficient(owned.filled,c.base_quantum)&&cumulative<=coefficient(owned.amount,c.base_quantum),"invalid or regressing cumulative quantity");
    const auto status=text(input,"status");
    require(status=="open"||status=="closed"||status=="canceled"||status=="expired"||status=="rejected","unknown order status");
    if(owned.terminal())require(status!="open"&&cumulative==coefficient(owned.filled,c.base_quantum),"current snapshot contradicts terminal order");
    require(input.at("trades").is_array()&&input.at("trades").size()<=1000,"bounded trade observation required");
    std::vector<std::pair<Json,FillEvent>> fresh;std::set<std::string> ids;std::set<std::int64_t> positions;
    Rational added;const auto watermark=std::max(a.last_fill_ms,binding.value("position",std::int64_t{0}));
    for(const auto& trade:input.at("trades")) {
        const auto trade_id=id(trade,"id");require(ids.insert(trade_id).second,"duplicate trade in observation");
        require(trade.at("order")==external&&trade.at("symbol")==a.market.at("symbol"),"unowned trade observation");
        auto canonical=trade; canonical.erase("received_ms");
        const auto saved=store_.lookup(trade_key(a.market,trade_id));
        if(saved) {require(saved->at("input").at("trade")==canonical,"conflicting durable trade");continue;}
        const auto at=timestamp(trade.at("timestamp"));
        require(at>watermark&&at<=now_&&positions.insert(at).second,"missing, tied or regressing fill ordering");
        FillEvent f{a.state.scope,trade_id,oid,number(trade.at("amount")),number(trade.at("price")),std::nullopt};
        if(trade.contains("cost"))require(number(trade.at("cost"))==f.amount*f.price,"trade cost conflicts");
        require(trade.at("fees").is_array()&&!trade.at("fees").empty()&&trade.at("fees").size()<=16,"actual fee settlement required");
        f.fees.emplace();
        for(const auto& raw:trade.at("fees")) {
            auto currency=id(raw,"currency");if(currency==text(a.market,"base"))currency="BASE";else if(currency=="USDT")currency="QUOTE";
            ActualFee actual{currency,number(raw.at("cost")),std::nullopt};
            if(raw.contains("quote_value"))actual.quote_value=number(raw.at("quote_value"));
            f.fees->push_back(actual);
        }
        added=added+f.amount;fresh.emplace_back(canonical,std::move(f));
    }
    require(coefficient(owned.filled,c.base_quantum)+added==cumulative,"identified trades do not explain cumulative fill");
    std::sort(fresh.begin(),fresh.end(),[](const auto& lhs,const auto& rhs){return lhs.first.at("timestamp")<rhs.first.at("timestamp");});
    if(!owned.buy&&!owned.terminal()&&cumulative==coefficient(owned.amount,c.base_quantum)) {
        std::vector<std::int64_t> unsent;
        for(const auto& o:a.state.orders)if(o.buy&&!o.terminal()&&!a.bindings.at(o.id).at("attempted").get<bool>())unsent.push_back(o.id);
        for(auto unsent_id:unsent)cancel(key,unsent_id);
    }
    // Validate the entire batch on a copy before binding or posting anything.
    // Actual fees may exceed the reservation. Only this venue's uncommitted
    // cash can cover them; the reducer retains its durable fee-overrun hold.
    auto& pool_cash=funds_.at(pool(a.market));
    a.state.quote_cash=checked_add(a.state.quote_cash,Units::exact(pool_cash,c.quote_quantum));pool_cash=Rational();
    auto candidate=a.state;auto safe=c;safe.allow_new_exposure=false;safe.book.reset();
    for(const auto& [raw,f]:fresh){(void)raw;auto result=reduce(candidate,f,safe);require(result.accepted,"fill validation refused");candidate=std::move(result.state);}
    const auto normalized=status=="closed"?"filled":(status=="expired"?"canceled":status);
    const ReportEvent report{a.state.scope,oid,normalized,cumulative,input.at("complete")};
    require(reduce(candidate,report,safe).accepted,"order report validation refused");
    binding["external_id"]=external;
    for(const auto& [raw,f]:fresh) {
        a.state.quote_cash=checked_add(a.state.quote_cash,Units::exact(pool_cash,c.quote_quantum));pool_cash=Rational();
        transition(key,reduce(a.state,f,safe));binding["position"]=raw.at("timestamp");
        a.last_fill_ms=raw.at("timestamp");
        commit({{"type","fill"},{"market",key},{"trade",raw}}, {key},trade_key(a.market,f.trade_id));
    }
    transition(key,reduce(a.state,report,safe));
    for(auto it=commands_.begin();it!=commands_.end();) {
        const auto& cmd=it->second;
        if(cmd.at("market")==key&&cmd.at("order_id")==oid&&cmd.at("status")=="attempted"&&
            (cmd.at("kind")=="PlaceLimit"||order(a.state,oid).terminal())){changed_commands_.insert(it->first);it=commands_.erase(it);}else++it;
    }
    if(order(a.state,oid).terminal())binding["cancel_attempted"]=false;
    commit(input,{key});
    observed_.emplace(key,oid);
    if(!recovery_){auto changed=working_keys();changed.push_back(key);evaluate(key);portfolio();commit({{"type","advance_after_observation"}}, changed);}
}

Json Runtime::status() const {
    Json rows=Json::array();std::size_t selected=0,working=0,waiting=0;
    for(const auto& [key,ptr]:allocations_) {
        const auto& a=*ptr;selected+=a.selected?1U:0U;waiting+=a.wait=="history"?1U:0U;
        working+=static_cast<std::size_t>(std::count_if(a.state.orders.begin(),a.state.orders.end(),[](const auto& o){return !o.terminal();}));
        rows.push_back({{"market",key},{"selected",a.selected},{"waiting",a.wait},{"owned",money(coefficient(a.state.owned_base(),a.context.base_quantum))},
            {"cost",money(coefficient(a.state.position_cost,a.context.quote_quantum))},{"realized",money(coefficient(a.state.realized_pnl,a.context.quote_quantum))},
            {"global_exit",a.global_exit},{"venue_exit",a.venue_exit},{"reconcile_reason",a.state.reconcile_reason?Json(*a.state.reconcile_reason):Json(nullptr)}});
    }
    auto report=snapshot();report["mode"]="paper";report["live_enabled"]=false;report["recovery_hold"]=recovery_;
    report["sequence"]=store_.sequence();report["markets"]=rows;report["market_count"]=allocations_.size();
    report["selected_count"]=selected;report["history_waiting"]=waiting;report["working_orders"]=working;
    return report;
}

Json Runtime::call(const Json& input) {
    std::lock_guard guard(mutex_);require(store_.healthy()&&!failed_,"runtime requires reopen and reconciliation after failure");
    try {return process(input);}catch(const std::exception& error){
        failed_=true;
        // Audit never serializes the tentative financial state of a failed call.
        // Recovery replays only committed effects; the rejected input stays evidence.
        if(store_.healthy())try {store_.append({{"version",1},{"config_hash",config_hash_},
            {"refusal",{{"request",input},{"error",error.what()}}}});}catch(...){}
        throw;
    }
}
Json Runtime::process(const Json& input) {
    const auto type=id(input,"type");
    if(type=="status")return status();
    if(type=="audit") {require(encode(input).size()<=65536,"audit record bound");commit(input,{});return {{"sequence",store_.sequence()}};}
    if(type=="commands") {Json rows=Json::array();for(const auto& [key,c]:commands_){(void)key;if(c.at("status")=="queued")rows.push_back(c);}return rows;}
    if(type=="attempt")return dispatch(input);
    if(type=="observation"){observations(input);return status();}
    if(type=="verify_backup")return Store::verify(text(input,"directory"),true);
    if(type=="backup"){store_.backup(text(input,"directory"));commit(input,{});return Store::verify(text(input,"directory"),true);}
    if(type=="checkpoint") {
        auto s=snapshot();s["allocations"]=Json::object();for(const auto& [k,a]:allocations_)s["allocations"][k]=allocation(*a);
        store_.checkpoint(s);return {{"sequence",store_.sequence()}};
    }
    if(type=="pause"||type=="resume") {
        (void)id(input,"actor");(void)id(input,"reason");require(input.at("expected_sequence")==store_.sequence(),"stale operator revision");
        if(type=="resume")require(input.at("confirmed")==true&&!recovery_,"resume requires confirmation and complete reconciliation");
        running_=type=="resume";commit(input,{});return status();
    }
    if(type=="market") {
        const auto market=input.at("market"); const auto key=id(market,"id");
        (void)timestamp(market.at("observed_ms"));
        require(market.at("spot")==true&&market.at("quote")=="USDT"&&market.at("leveraged").is_boolean(),"spot USDT market and leverage flag required");
        require(market.at("eligible").is_boolean()&&(!market.at("eligible").get<bool>()||
            (market.contains("rules")&&market.at("rules").is_object())),"eligible market requires executable rules");
        require(key==id(market,"venue")+":"+id(market,"symbol")&&text(market,"symbol")==id(market,"base")+"/USDT"&&
            id(market,"asset")==text(market,"base"),"market identity mismatch");
        require(std::any_of(config_.at("venues").begin(),config_.at("venues").end(),[&](const auto& v){return v.at("id")==market.at("venue")&&v.at("account")==market.at("account");}),"market account is not allocated");
        const auto exclusion=buy_exclusion(market);
        if(allocations_.contains(key)) {
            auto& a=*allocations_.at(key);
            auto old=a.market, refreshed=market;old.erase("observed_ms");refreshed.erase("observed_ms");
            require(market.at("observed_ms")>=a.market.at("observed_ms"),"market observation regressed");
            if(!exclusion.empty()||!a.buy_exclusion.empty()) {
                // New leverage evidence is sticky. A later false flag cannot
                // rearm this allocation or replace the rules of owned orders.
                old.erase("leveraged");refreshed.erase("leveraged");
                if(old==refreshed)a.market["observed_ms"]=market.at("observed_ms");
                if(market.at("leveraged")==true)a.market["leveraged"]=true;
                a.buy_exclusion=buy_exclusion(a.market);
                a.selected=false;
                a.context.allow_new_exposure=false;
                if(!recovery_)withdraw_buys(key);
                a.wait=a.buy_exclusion;
                commit(input,{key});return {{"accepted",false},{"reason",a.buy_exclusion}};
            }
            require(old==refreshed,"market rule/identity changes require explicit retirement/reconciliation");
            a.market=market;a.context.rules_observed_ms=market.at("observed_ms");
            commit(input,{key});return {{"accepted",true}};
        }
        if(!exclusion.empty()) {
            commit(input,{});return {{"accepted",false},{"reason",exclusion}};
        }
        require(allocations_.size()<config_.at("max_markets").get<std::size_t>(),"market roster capacity reached");
        auto a=std::make_unique<Allocation>();a->market=market;a->context=context(market);
        a->state.scope={text(market,"venue"),text(market,"account"),text(market,"symbol"),key,text(profile_.at("configuration"),"id"),run_id_};
        a->history=std::make_unique<sweep::selection::ObservedStream>();allocations_[key]=std::move(a);commit(input,{key});return {{"accepted",true}};
    }
    if(type=="import_history") {
        const auto key=id(input,"market");const auto& a=*allocations_.at(key);
        const auto path=text(input,"path"),sha=text(input,"sha256");
        require(std::filesystem::path(path).is_absolute()&&sha.size()==64&&sha.find_first_not_of("0123456789abcdef")==std::string::npos,"explicit immutable binary source required");
        const auto begin=timestamp(input.at("begin_ms")),end=timestamp(input.at("end_ms"));
        require(end>begin&&end-begin<=31LL*86400000&&end<=timestamp(input.at("observed_ms")),"history window bound");
        RawReader reader(path,sha);require(reader.total_records()<=20000000,"history source record bound");
        Json bars=Json::array();Bar bar{};std::int64_t hour=-1;std::uint32_t close=0;
        const auto flush=[&] {if(hour>a.last_bar&&hour>=begin&&hour<=end)bars.push_back(Json::array({hour,close}));};
        while(reader.next(bar)) {
            const auto available=(bar.timestamp/3600000+1)*3600000;
            if(available<begin||available>end)continue;
            if(hour!=available){flush();hour=available;}
            close=bar.prices[3].bits;
        }
        flush();require(reader.stats().complete&&reader.stats().rejected==0,"binary history rejected records");
        // The entire original file is hashed and identity-checked before any
        // closed observation becomes visible or durable. Gaps remain gaps.
        return process({{"type","bars"},{"market",key},{"bars",bars},{"observed_ms",input.at("observed_ms")},
            {"source",{{"path",path},{"sha256",sha},{"bytes",reader.stats().bytes},{"rejected",reader.stats().rejected}}}});
    }
    if(type=="ohlcv") {
        const auto key=id(input,"market");const auto& a=*allocations_.at(key);
        const auto observed=timestamp(input.at("observed_ms"));
        require(input.at("rows").is_array()&&input.at("rows").size()<=1000,"OHLCV page bound");
        Json bars=Json::array();std::int64_t previous=-1;
        for(const auto& row:input.at("rows")) {
            require(row.is_array()&&row.size()>=5,"invalid unified OHLCV row");
            const auto start=timestamp(row[0]);
            require(start>=0&&start%3600000==0&&start>previous,"OHLCV timestamp ordering");previous=start;
            const auto end=start+3600000;if(end>observed)continue;
            const auto price=number(row[4]);require(price.sign()>0,"invalid OHLCV close");
            const auto value=std::stof(price.str());require(std::isfinite(value)&&value>0,"OHLCV float32 range");
            const auto bits=std::bit_cast<std::uint32_t>(value);
            if(end==a.last_bar)require(bits==a.last_bits,"changed last closed observation");
            if(end>a.last_bar)bars.push_back(Json::array({end,bits}));
        }
        return process({{"type","bars"},{"market",key},{"bars",bars},{"observed_ms",observed}});
    }
    if(type=="bars") {
        const auto key=id(input,"market");auto& a=*allocations_.at(key);
        require(input.at("bars").is_array()&&input.at("bars").size()<=1000,"bounded closed bars required");
        auto previous=a.last_bar;const auto observed=timestamp(input.at("observed_ms"));
        for(const auto& bar:input.at("bars")) {
            const auto at=timestamp(bar.at(0));const auto bits=price_bits(bar.at(1));const auto price=std::bit_cast<float>(bits);
            require(at>previous&&at%3600000==0&&at<=observed&&std::isfinite(price)&&price>0,"invalid closed bar or lookahead");previous=at;
        }
        commit(input,{});
        for(const auto& bar:input.at("bars")){a.last_bar=bar[0];a.last_bits=bar[1];a.history->close(a.last_bar,a.last_bits);}
        return {{"accepted",true},{"last_bar",a.last_bar}};
    }
    if(type=="book") {
        const auto key=id(input,"market");auto& a=*allocations_.at(key);
        const auto bid=number(input.at("bid")),ask=number(input.at("ask"));const auto at=timestamp(input.at("observed_ms"));
        require(bid.sign()>0&&ask>=bid&&(!a.context.book||at>=a.context.book->observed_ms),"invalid or regressing book");
        a.context.book=Book{bid,ask,at,a.context.generation};commit(input,{key});return {{"accepted",true}};
    }
    if(type=="unknown") {
        const auto key=id(input,"market");auto& a=*allocations_.at(key);const auto oid=input.at("order_id").get<std::int64_t>();
        require(a.bindings.at(oid).at("attempted")==true,"unattempted order cannot become unknown");
        transition(key,reduce(a.state,UnknownEvent{a.state.scope,oid},a.context));commit(input,{key});return status();
    }
    if(type=="reconcile") {
        // Finite fake-account proof only. No public observation can clear this hold.
        require(input.at("source")=="synthetic_account"&&input.at("complete")==true,"complete synthetic account proof required");
        require(input.at("expected_sequence")==store_.sequence(),"stale reconciliation proof");
        Json expected=Json::object(),base=Json::object();std::set<std::string> open;
        for(const auto& [k,v]:funds_)expected[k]=money(v);
        std::vector<std::string> changed;
        for(auto& [key,ptr]:allocations_) {
            auto& a=*ptr;auto& c=a.context;
            for(const auto& o:a.state.orders)if(!o.terminal()) {
                const auto& b=a.bindings.at(o.id);
                require(!b.at("attempted").get<bool>() || (observed_.contains({key,o.id})&&o.acknowledged&&!o.unknown&&(!o.terminal_amount||o.terminal())),"unresolved attempted order");
                require(!b.at("cancel_attempted").get<bool>(),"unresolved cancellation");
                if(b.at("attempted").get<bool>())open.insert(text(b,"client_id"));
            }
            expected[pool(a.market)]=money(number(expected.at(pool(a.market)))+coefficient(a.state.quote_cash,c.quote_quantum));
            if(a.state.owned_base()>0) {
                const auto name=pool(a.market)+":"+text(a.market,"base");
                base[name]=money((base.contains(name)?number(base.at(name)):Rational())+coefficient(a.state.owned_base(),c.base_quantum));
            }
            if(a.state.reconcile_reason) {
                require(*a.state.reconcile_reason=="submission outcome unknown"||*a.state.reconcile_reason=="cancel_requires_order_reconciliation"||
                        *a.state.reconcile_reason=="terminal report requires reconciled trades","explicit unresolved accounting hold");
                auto safe=c;safe.book.reset();safe.allow_new_exposure=false;
                transition(key,reduce(a.state,ReconciledEvent{a.state.scope,c.config_revision,c.generation,a.state.reconcile_reason,a.state.reconcile_revision},safe));
            }
            changed.push_back(key);
        }
        require(input.at("quote_balances")==expected,"allocated account balance mismatch");
        require(input.at("base_balances")==base,"allocated inventory balance mismatch");
        require(input.at("open_clients").get<std::set<std::string>>()==open&&input.at("open_clients").size()==open.size(),"account open-order coverage mismatch");
        require(input.at("unowned_orders").empty(),"unowned orders block reconciliation");
        for(const auto& [key,a]:allocations_)if(!a->buy_exclusion.empty())withdraw_buys(key);
        recovery_=false;commit(input,changed);return status();
    }
    if(type=="rank") {
        require(!running_&&std::none_of(allocations_.begin(),allocations_.end(),[](const auto& row){return exposure(row.second->state);}),"read-only ranking requires paused empty allocations");
        const auto at=timestamp(input.at("now_ms"));require(at>=now_,"runtime clock regression");now_=at;
        select(false);std::vector<std::string> changed;for(const auto& [key,a]:allocations_){(void)a;changed.push_back(key);}
        commit(input,changed);return status();
    }
    if(type=="tick") {
        const auto at=timestamp(input.at("now_ms"));require(at>=now_,"runtime clock regression");now_=at;
        auto changed=working_keys();for(auto& [key,a]:allocations_){(void)key;a->context.now_ms=now_;}
        if(running_&&!recovery_) {
            const auto width=profile_.at("strategy_plan_options").at("selection_review_minutes").get<std::int64_t>()*60000;
            require(width>0,"invalid selection interval");
            if(now_/width!=selection_epoch_){selection_epoch_=now_/width;select();changed.clear();for(const auto& [key,a]:allocations_){(void)a;changed.push_back(key);}}
            else for(const auto& key:changed)evaluate(key);
            portfolio();
        }
        commit(input,changed);return status();
    }
    throw Error("unknown native runtime operation");
}
} // namespace grid::runtime

namespace {
thread_local std::string runtime_error;
struct Handle {std::unique_ptr<grid::runtime::Runtime> runtime;std::string reply;};
}
extern "C" const char* grid_runtime_instrument_policy_sha256() {
    return grid::instrument_policy_sha256().data();
}
extern "C" void* grid_runtime_open(const char* directory,const char* config) {
    try {if(!directory||!config)throw grid::Error("missing runtime arguments");
        auto handle=std::make_unique<Handle>();handle->runtime=std::make_unique<grid::runtime::Runtime>(directory,nlohmann::json::parse(config));
        runtime_error.clear();return handle.release();
    }catch(const std::exception& e){runtime_error=e.what();return nullptr;}
}
extern "C" const char* grid_runtime_call(void* pointer,const char* input) {
    try {if(!pointer||!input)throw grid::Error("missing runtime call");auto& h=*static_cast<Handle*>(pointer);
        h.reply=h.runtime->call(nlohmann::json::parse(input)).dump();runtime_error.clear();return h.reply.c_str();
    }catch(const std::exception& e){runtime_error=e.what();return nullptr;}
}
extern "C" const char* grid_runtime_error(){return runtime_error.c_str();}
extern "C" void grid_runtime_close(void* handle){delete static_cast<Handle*>(handle);}
