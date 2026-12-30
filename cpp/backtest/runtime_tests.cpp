#include "native_runtime.hpp"
#include <bit>
#include <cerrno>
#include <fstream>
#include <iostream>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <unistd.h>

namespace {
// Test executable only: inject real syscall failures without production flags.
std::string failed_sync_suffix;
bool fail_published_directory = false;
unsigned failed_sync_calls = 0;
}
extern "C" int fsync(int fd) {
    if (!failed_sync_suffix.empty()) {
        std::array<char,4096> path{};
        const auto descriptor = "/proc/self/fd/"+std::to_string(fd);
        const auto count = ::readlink(descriptor.c_str(),path.data(),path.size()-1);
        if (count > 0) {
            const std::string name(path.data(),static_cast<std::size_t>(count));
            if (name.ends_with(failed_sync_suffix) &&
                (!fail_published_directory || std::filesystem::exists(std::filesystem::path(name)/"backup.bin"))) {
                ++failed_sync_calls; errno = EIO; return -1;
            }
        }
    }
    return static_cast<int>(::syscall(SYS_fsync,fd));
}

namespace {
using namespace grid;
using namespace grid::runtime;
unsigned checks=0;
void check(bool ok,const char* message){++checks;if(!ok)throw Error(message);}
template<class F> void refused(F action){bool stopped=false;try{action();}catch(const std::exception&){stopped=true;}check(stopped,"expected refusal");}
Json config(const Json& profile) {
    return {{"schema","grid-native-runtime-v1"},{"mode","paper"},{"live_enabled",false},{"profile",profile},
        {"venues",Json::array({Json{{"id","okx"},{"account","native-test-"+std::to_string(::getpid())},{"allocated_usdt","10000"}}})},
        {"max_markets",10000},{"max_active_allocations",100},{"max_pending_commands",10000},
        {"max_quote_per_symbol","10000"},{"max_spread","0.02"},{"book_age_ms",60000},
        {"rules_age_ms",86400000},{"max_replacements",1000},
        {"paper_buy_fee",{{"currency","QUOTE"},{"rate","0.002"},{"increment","0.00000001"},{"max_settlements",64}}},
        {"paper_sell_fee",{{"currency","QUOTE"},{"rate","0.002"},{"increment","0.00000001"},{"max_settlements",64}}}};
}
Json market(const Json& c) {
    return {{"id","okx:A/USDT"},{"venue","okx"},{"account",c.at("venues")[0].at("account")},
        {"symbol","A/USDT"},{"base","A"},{"asset","A"},{"quote","USDT"},{"spot",true},{"leveraged",false},
        {"eligible",true},{"observed_ms",10800000},
        {"rules",{{"price_mode","tick"},{"price_tick","0.01"},{"amount_tick","1"},{"min_amount","1"},{"min_cost","85"}}}};
}
Json reconcile(const Json& c,const Json& status) {
    return {{"type","reconcile"},{"source","synthetic_account"},{"complete",true},
        {"expected_sequence",status.at("sequence")},{"quote_balances",{{"okx:"+c.at("venues")[0].at("account").get<std::string>(),"10000"}}},
        {"base_balances",Json::object()},{"open_clients",Json::array()},
        {"unowned_orders",Json::array()}};
}
void storage(const std::filesystem::path& root) {
    const Json sample={{"cash","123456789012345678901234567890.000000000001"},{"id","001"},
        {"negative","-0.00001"},{"zero","0"},{"values",Json::array({true,false,nullptr,-17,1.25,"12.30"})}};
    check(decode(encode(sample))==sample,"binary codec exact round trip");
    auto encoded=encode(sample);encoded.push_back(0);refused([&]{(void)decode(encoded);});
    {
        Store store(root/"store");store.replay([](const auto&){});
        refused([&]{Store other(root/"store");});
        store.append({{"key","one"},{"data",sample}});
        store.append({{"key","two"},{"data","0.000000000000000000000000000001"}});
        check(store.lookup("one")->at("data")==sample,"durable indexed lookup");
        check(!store.lookup("missing"),"absent index remains absent");
        store.checkpoint(sample);store.backup(root/"backup");
        const auto verified=Store::verify(root/"backup",true);
        check(verified.at("sequence")==2&&verified.at("backup_verified")==true,"independent backup verify binds publication receipt");
        check(Store::verify(root/"store").at("backup_verified")==false,"live journal is not a published backup");
        refused([&]{(void)Store::verify(root/"store",true);});
        refused([&]{store.backup(root/"backup");});
        refused([&]{store.backup((root/"backup").string()+"/");});
        std::filesystem::create_directories(root/"preexisting-backup");
        refused([&]{store.backup(root/"preexisting-backup");});
        check(std::filesystem::is_empty(root/"preexisting-backup"),"backup refuses existing directory without writing");
        store.backup(root/"new-parent"/"nested"/"backup");
        check(Store::verify(root/"new-parent"/"nested"/"backup",true)==verified,"nested backup verifies independently");
        for (const std::string suffix : {"/backup/backup.bin", "/backup/transactions.bin", "/backup"}) {
            failed_sync_suffix = suffix; failed_sync_calls = 0;
            refused([&]{(void)Store::verify(root/"backup",true);});
            failed_sync_suffix.clear();
            check(failed_sync_calls==1,"backup verification refuses receipt, journal and directory sync failures");
        }
        failed_sync_suffix="/failed-publication";fail_published_directory=true;failed_sync_calls=0;
        refused([&]{store.backup(root/"failed-publication");});
        check(failed_sync_calls==1&&std::filesystem::exists(root/"failed-publication"/"backup.bin"),
              "failed post-rename directory sync retains the ambiguous publication");
        refused([&]{(void)Store::verify(root/"failed-publication",true);});
        check(Store::verify(root/"failed-publication").at("backup_verified")==false,
              "integrity-only verification does not certify an unsynced publication");
        failed_sync_suffix.clear();fail_published_directory=false;
        check(Store::verify(root/"failed-publication",true)==verified,
              "independent verification reestablishes durability after publication sync recovers");
    }
    const auto copy_backup=[&](const char* name) {
        const auto path=root/name;
        std::filesystem::copy(root/"backup",path,std::filesystem::copy_options::recursive);
        return path;
    };
    const auto first_frame=std::uint64_t(88)+encode(Json{{"key","one"},{"data",sample}}).size();
    for(const auto bytes:{std::uint64_t(0),first_frame}) {
        const auto copy=copy_backup(bytes?"prefix-backup":"empty-backup");
        std::filesystem::resize_file(copy/"transactions.bin",bytes);
        refused([&]{(void)Store::verify(copy,true);});
        refused([&]{Store restored(copy);restored.replay([](const auto&){});});
        check(std::filesystem::file_size(copy/"transactions.bin")==bytes&&std::filesystem::exists(copy/"backup.bin"),
              "truncated backup and original receipt remain available for inspection");
    }
    const auto unpublished=copy_backup("unpublished-backup");
    std::filesystem::rename(unpublished/"backup.bin",unpublished/"backup.bin.partial");
    check(Store::verify(unpublished).at("backup_verified")==false,"unfinished backup is only an unverified journal");
    refused([&]{(void)Store::verify(unpublished,true);});
    refused([&]{Store restored(unpublished);restored.replay([](const auto&){});});
    const auto partial_publication=copy_backup("partial-publication");
    {std::ofstream stream(partial_publication/"backup.bin.partial",std::ios::binary);stream<<"partial";}
    refused([&]{(void)Store::verify(partial_publication,true);});
    const auto missing_journal=copy_backup("missing-journal");
    std::filesystem::rename(missing_journal/"transactions.bin",missing_journal/"retained-journal.bin");
    refused([&]{Store restored(missing_journal);});
    check(!std::filesystem::exists(missing_journal/"transactions.bin"),"missing journal is not silently replaced with an empty history");
    const auto corrupt_receipt=copy_backup("corrupt-receipt");
    {std::ofstream stream(corrupt_receipt/"backup.bin",std::ios::binary|std::ios::trunc);stream<<"bad";}
    refused([&]{(void)Store::verify(corrupt_receipt,true);});
    refused([&]{Store restored(corrupt_receipt);restored.replay([](const auto&){});});
    const auto different=copy_backup("wrong-receipt");
    {
        auto forged=Store::verify(root/"backup",true);forged.erase("backup_verified");forged["chain"]=std::string(64,'0');
        const auto payload=encode(forged);std::ofstream stream(different/"backup.bin",std::ios::binary|std::ios::trunc);
        stream.write(reinterpret_cast<const char*>(payload.data()),static_cast<std::streamsize>(payload.size()));
    }
    refused([&]{(void)Store::verify(different,true);});
    const auto restored_path=copy_backup("restored-backup");
    {Store restored(restored_path);restored.replay([](const auto&){});restored.append({{"key","after-restore"},{"value",3}});}
    {Store restored(restored_path);restored.replay([](const auto&){});
        check(restored.sequence()==3&&restored.lookup("after-restore")->at("value")==3,"restored working journal retains validated backup prefix across later commits");}
    check(Store::verify(restored_path).at("backup_verified")==false,"restored journal extension is verified but is not the original published backup");
    refused([&]{(void)Store::verify(restored_path,true);});
    std::filesystem::create_directory_symlink(root/"new-parent",root/"linked-parent");
    refused([&]{Store linked(root/"linked-parent"/"state");});
    check(!std::filesystem::exists(root/"new-parent"/"state"),"symlink parent cannot redirect runtime writes");
    refused([&]{Store traversed(root/"linked-parent"/".."/"traversed-state");});
    check(!std::filesystem::exists(root/"traversed-state"),"parent traversal cannot mask a symlink or immutable-root boundary");
    {
        Store store(root/"store");unsigned seen=0;store.replay([&](const auto&){++seen;});
        check(seen==2&&store.lookup("one")->at("data")==sample,"restart replay and rebuilt lookup");
        store.fault_after_bytes_for_test(19);refused([&]{store.append({{"key","broken"}});});
        check(!store.healthy(),"failed writer cannot expose commands");
    }
    refused([&]{Store store(root/"store");store.replay([](const auto&){});});
    check(std::filesystem::file_size(root/"store"/"transactions.bin")>Store::verify(root/"backup").at("bytes").get<std::uint64_t>(),"torn bytes preserved");
    auto child=::fork();check(child>=0,"fork available");
    if(child==0){Store store(root/"crash");store.replay([](const auto&){});store.append({{"key","attempt"},{"attempted",true}});::_exit(0);}
    int result=0;(void)::waitpid(child,&result,0);check(WIFEXITED(result)&&WEXITSTATUS(result)==0,"crash worker completed commit");
    Store recovered(root/"crash");recovered.replay([](const auto&){});
    check(recovered.lookup("attempt")->at("attempted")==true,"attempt survives abrupt process exit");
    {
        Store indexed(root/"index");indexed.replay([](const auto&){});
        std::map<unsigned,std::string> keys;std::string first,second;
        for(unsigned n=0;n<2000&&second.empty();++n) {
            const auto key=std::to_string(n);const auto hash=digest(encode(Json(key)));
            const auto bucket=static_cast<unsigned>(hash[0])|(static_cast<unsigned>(hash[1])<<8);
            if(keys.contains(bucket)){first=keys.at(bucket);second=key;}else keys[bucket]=key;
        }
        check(!second.empty(),"collision fixture found");
        indexed.append({{"key",first},{"value",1}});indexed.append({{"key",second},{"value",2}});
        check(indexed.lookup(first)->at("value")==1&&indexed.lookup(second)->at("value")==2,"binary collision chain compares complete identities");
    }
    std::filesystem::create_directories(root/"hardlink");
    {std::ofstream immutable(root/"input.bin");immutable<<"preserve original";}
    std::filesystem::create_hard_link(root/"input.bin",root/"hardlink"/"lookup.bin");
    refused([&]{Store linked(root/"hardlink");});
    check(std::filesystem::file_size(root/"input.bin")==17,"derived index refuses to truncate another file");
}
void runtime_checks(const std::filesystem::path& root,const Json& profile) {
    const auto c=config(profile);const auto m=market(c);Json command;
    auto token=m;
    token["id"]="okx:BTC3L/USDT";token["symbol"]="BTC3L/USDT";
    token["asset"]="BTC3L";token["base"]="BTC3L";
    {
        Runtime runtime(root/"runtime",c);
        auto s=runtime.call({{"type","status"}});check(s.at("recovery_hold")==true,"startup requires proof");
        const auto denied=runtime.call({{"type","market"},{"market",token}});
        check(denied.at("accepted")==false&&!denied.at("reason").get<std::string>().empty(),
              "a false leverage flag does not bypass instrument policy");
        auto flagged=m;flagged["leveraged"]=true;
        check(runtime.call({{"type","market"},{"market",flagged}}).at("accepted")==false&&
              runtime.call({{"type","status"}}).at("market_count")==0,
              "positive leverage evidence excludes even an ordinary symbol without stopping collection");
        (void)runtime.call({{"type","market"},{"market",m}});
        (void)runtime.call({{"type","bars"},{"market",m.at("id")},{"observed_ms",10800000},
            {"bars",Json::array({Json::array({3600000,std::bit_cast<std::uint32_t>(100.F)}),Json::array({7200000,std::bit_cast<std::uint32_t>(102.F)}),Json::array({10800000,std::bit_cast<std::uint32_t>(100.F)})})}});
        (void)runtime.call({{"type","book"},{"market",m.at("id")},{"bid","100"},{"ask","100.01"},{"observed_ms",10800000}});
        s=runtime.call(reconcile(c,runtime.call({{"type","status"}})));
        s=runtime.call({{"type","resume"},{"actor","test"},{"reason","invented-account"},{"confirmed",true},{"expected_sequence",s.at("sequence")}});
        s=runtime.call({{"type","tick"},{"now_ms",10800000}});
        check(s.at("selected_count")==1,"same observed-bar ranking selects market");
        auto commands=runtime.call({{"type","commands"}});
        check(commands.size()==18,"whole minimum grid queued before first acknowledgement");
        command=runtime.call({{"type","attempt"},{"id",commands[0].at("id")}});
        check(command.at("order_type")=="limit"&&command.at("status")=="attempted","only committed LIMIT attempt escapes");
        (void)runtime.call({{"type","checkpoint"}});
    }
    {
        Runtime runtime(root/"runtime",c);auto s=runtime.call({{"type","status"}});
        check(s.at("running")==true&&s.at("recovery_hold")==true,"running intent persists but restart requires reconciliation");
        check(runtime.call({{"type","commands"}}).size()==17,"attempted order never requeued after crash");
        refused([&]{(void)runtime.call({{"type","attempt"},{"id",command.at("id")}});});
    }
    {
        Runtime runtime(root/"runtime",c);
        (void)runtime.call({{"type","observation"},{"market",m.at("id")},{"order_id",command.at("order_id")},
            {"client_id",command.at("client_id")},{"external_id","venue-1"},{"status","open"},{"filled","0"},{"complete",true},{"trades",Json::array()}});
        auto proof=reconcile(c,runtime.call({{"type","status"}}));proof["open_clients"].push_back(command.at("client_id"));
        auto s=runtime.call(proof);
        check(s.at("recovery_hold")==false&&s.at("running")==true,"automatic resume only after current order and balance proof");
        (void)runtime.call({{"type","pause"},{"actor","test"},{"reason","persistent pause"},{"expected_sequence",s.at("sequence")}});
    }
    {
        Runtime runtime(root/"runtime",c);check(runtime.call({{"type","status"}}).at("running")==false,"explicit pause survives restart");
    }
    {
        // Recreate a pre-policy paper allocation at its first tick, when all
        // eighteen BUYs were queued and reserved but none had been attempted.
        Store source(root/"runtime"),legacy(root/"pre-policy");
        legacy.replay([](const auto&){});
        source.replay([&](const Json& record) {
            if(!record.contains("input")||record.at("input").at("type")!="tick")return;
            auto saved=record;
            saved["feature_queries"]=Json::array({token.at("id")});
            auto& rows=saved.at("allocations");
            auto row=rows.at("okx:A/USDT");rows.clear();
            row["market"]=token;
            row["state"]["scope"]["symbol"]=token.at("symbol");
            row["state"]["scope"]["allocation"]=token.at("id");
            rows["okx:BTC3L/USDT"]=row;
            for(auto& change:saved.at("command_changes")) {
                change["market"]=token.at("id");change["symbol"]=token.at("symbol");
            }
            legacy.append(saved);
        });
    }
    {
        Runtime runtime(root/"pre-policy",c);
        auto s=runtime.call({{"type","status"}});
        check(s.at("recovery_hold")==true&&s.at("working_orders")==18&&s.at("selected_count")==0,
              "old selected token retains reservations under recovery hold");
        s=runtime.call(reconcile(c,s));
        check(s.at("working_orders")==0&&s.at("funds")==reconcile(c,s).at("quote_balances")&&
              runtime.call({{"type","commands"}}).empty(),
              "recovery withdraws unsent excluded BUYs and releases only their reservations");
    }
    Units huge(std::string_view("10000000000000000000000000000000000000000"));
    check((huge+1).str()=="10000000000000000000000000000000000000001","currency math exceeds int64 exactly");
    refused([&]{(void)static_cast<std::int64_t>(huge);});
}
}
int main(int argc,char** argv) {
    std::filesystem::path root;
    try {
        check(argc==2,"selected profile argument");std::ifstream stream(argv[1]);Json profile;stream>>profile;
        std::array<char,64> pattern{};const std::string prefix="/tmp/grid-native-tests-XXXXXX";std::copy(prefix.begin(),prefix.end(),pattern.begin());
        const auto* directory=::mkdtemp(pattern.data());check(directory!=nullptr,"temporary test directory");root=directory;
        storage(root);runtime_checks(root,profile);std::filesystem::remove_all(root);
        std::cout<<checks<<" native persistence/runtime checks passed\n";return 0;
    }catch(const std::exception& e){std::cerr<<e.what()<<"; retained "<<root<<'\n';return 1;}
}
