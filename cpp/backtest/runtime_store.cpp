#include "runtime_store.hpp"
#include <bit>
#include <cerrno>
#include <cmath>
#include <fcntl.h>
#include <openssl/evp.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <unistd.h>

namespace grid::runtime {
namespace {
constexpr std::size_t header_size = 88;
constexpr std::size_t index_size = 56, buckets = 65536;
constexpr std::array<unsigned char, 8> magic{'G','R','I','D','J','0','0','1'};
void require(bool ok, const char* reason) { if (!ok) throw Error(reason); }
void put(Bytes& out, std::uint64_t value, unsigned width) {
    for (unsigned n = 0; n < width; ++n) out.push_back(static_cast<unsigned char>(value >> (8*n)));
}
std::uint64_t get(std::span<const unsigned char> bytes, std::size_t& pos, unsigned width) {
    require(pos <= bytes.size() && width <= bytes.size()-pos, "incomplete binary value");
    std::uint64_t value = 0;
    for (unsigned n = 0; n < width; ++n) value |= static_cast<std::uint64_t>(bytes[pos++]) << (8*n);
    return value;
}
void string(Bytes& out, const std::string& value) {
    require(value.size() <= record_limit, "binary string bound");
    put(out, value.size(), 4); out.insert(out.end(), value.begin(), value.end());
}
std::string string(std::span<const unsigned char> bytes, std::size_t& pos) {
    const auto count = get(bytes, pos, 4);
    require(count <= bytes.size()-pos, "incomplete binary string");
    std::string value(reinterpret_cast<const char*>(bytes.data()+pos), static_cast<std::size_t>(count));
    pos += static_cast<std::size_t>(count); return value;
}
bool decimal(Bytes& out, const std::string& value) {
    if (value.empty() || value.size() > 4096) return false;
    auto digits = value; bool negative = digits.front() == '-';
    if (negative) digits.erase(0, 1);
    if (digits.empty()) return false;
    const auto dot = digits.find('.');
    const auto scale = dot == std::string::npos ? 0 : digits.size()-dot-1;
    if (scale > 4096 || (dot != std::string::npos && (dot == 0 || !scale))) return false;
    if (dot != std::string::npos) digits.erase(dot, 1);
    if (digits.find_first_not_of("0123456789") != std::string::npos) return false;
    // Preserve textual identity, including leading zeros and trailing decimals.
    if ((digits.size() > scale+1 && digits.front() == '0') ||
        (scale && digits.back() == '0') || (negative && digits.find_first_not_of('0') == std::string::npos)) return false;
    BIGNUM* raw = nullptr;
    require(BN_dec2bn(&raw, digits.c_str()) > 0, "decimal coefficient encoding failed");
    std::unique_ptr<BIGNUM, decltype(&BN_free)> number(raw, BN_free);
    const auto count = BN_num_bytes(number.get());
    out.push_back(9); out.push_back(negative ? 1 : 0); put(out, scale, 4);
    put(out, static_cast<std::uint64_t>(count), 4);
    const auto start = out.size(); out.resize(start + static_cast<std::size_t>(count));
    require(BN_bn2bin(number.get(), out.data()+start) == count, "decimal coefficient encoding failed");
    return true;
}
void value(Bytes& out, const Json& v, unsigned depth) {
    require(depth <= 32 && out.size() <= record_limit, "binary record/depth bound");
    if (v.is_null()) out.push_back(0);
    else if (v.is_boolean()) out.push_back(v.get<bool>() ? 2 : 1);
    else if (v.is_number_unsigned()) { out.push_back(4); put(out, v.get<std::uint64_t>(), 8); }
    else if (v.is_number_integer()) { out.push_back(3); put(out, std::bit_cast<std::uint64_t>(v.get<std::int64_t>()), 8); }
    else if (v.is_number_float()) {
        const auto x = v.get<double>(); require(std::isfinite(x), "nonfinite binary statistic");
        out.push_back(5); put(out, std::bit_cast<std::uint64_t>(x), 8);
    } else if (v.is_string()) {
        const auto& s = v.get_ref<const std::string&>();
        if (!decimal(out, s)) { out.push_back(6); string(out, s); }
    } else if (v.is_array()) {
        out.push_back(7); put(out, v.size(), 4);
        for (const auto& x : v) value(out, x, depth+1);
    } else if (v.is_object()) {
        out.push_back(8); put(out, v.size(), 4);
        for (const auto& [key, x] : v.items()) { string(out, key); value(out, x, depth+1); }
    } else throw Error("unsupported binary value");
    require(out.size() <= record_limit, "binary record bound");
}
Json value(std::span<const unsigned char> bytes, std::size_t& pos, unsigned depth) {
    require(depth <= 32, "binary depth bound");
    const auto tag = get(bytes, pos, 1);
    switch (tag) {
    case 0: return nullptr;
    case 1: return false;
    case 2: return true;
    case 3: return std::bit_cast<std::int64_t>(get(bytes, pos, 8));
    case 4: return get(bytes, pos, 8);
    case 5: {
        const auto x = std::bit_cast<double>(get(bytes, pos, 8));
        require(std::isfinite(x), "nonfinite binary statistic"); return x;
    }
    case 6: return string(bytes, pos);
    case 7: case 8: {
        const auto count = get(bytes, pos, 4);
        require(count <= bytes.size()-pos, "binary collection bound");
        auto result = tag == 7 ? Json::array() : Json::object();
        std::string previous;
        for (std::uint64_t n = 0; n < count; ++n) {
            if (tag == 7) result.push_back(value(bytes, pos, depth+1));
            else {
                auto key = string(bytes, pos);
                require(n == 0 || previous < key, "noncanonical binary keys");
                previous = key; result[key] = value(bytes, pos, depth+1);
            }
        }
        return result;
    }
    case 9: {
        const auto negative = get(bytes, pos, 1), scale = get(bytes, pos, 4), count = get(bytes, pos, 4);
        require(negative <= 1 && scale <= 4096 && count <= 2048 && count <= bytes.size()-pos,
                "invalid binary decimal");
        require(count == 0 || bytes[pos] != 0, "noncanonical binary coefficient");
        std::unique_ptr<BIGNUM, decltype(&BN_free)> number(
            BN_bin2bn(bytes.data()+pos, static_cast<int>(count), nullptr), BN_free);
        require(number != nullptr, "decimal coefficient decoding failed");
        pos += static_cast<std::size_t>(count);
        char* raw = BN_bn2dec(number.get()); require(raw != nullptr, "decimal rendering failed");
        std::string result(raw); OPENSSL_free(raw);
        if (scale) {
            if (result.size() <= scale) result.insert(0, static_cast<std::size_t>(scale)+1-result.size(), '0');
            result.insert(result.size()-static_cast<std::size_t>(scale), 1, '.');
        }
        if (negative) result.insert(0, 1, '-');
        return result;
    }
    default: throw Error("unknown binary value version/tag");
    }
}
void close_fd(int& fd) { if (fd >= 0) { (void)::close(fd); fd = -1; } }
void read_at(int fd, std::span<unsigned char> out, std::uint64_t offset) {
    while (!out.empty()) {
        const auto count = ::pread(fd, out.data(), out.size(), static_cast<off_t>(offset));
        if (count < 0 && errno == EINTR) continue;
        require(count > 0, "incomplete journal/checkpoint read");
        const auto n = static_cast<std::size_t>(count); out = out.subspan(n); offset += n;
    }
}
void write_all(int fd, std::span<const unsigned char> bytes) {
    while (!bytes.empty()) {
        const auto count = ::write(fd, bytes.data(), bytes.size());
        if (count < 0 && errno == EINTR) continue;
        require(count > 0, "binary storage write failed"); bytes = bytes.subspan(static_cast<std::size_t>(count));
    }
}
void write_at(int fd,std::span<const unsigned char> bytes,std::uint64_t at) {
    while(!bytes.empty()) {
        const auto count=::pwrite(fd,bytes.data(),bytes.size(),static_cast<off_t>(at));
        if(count<0&&errno==EINTR)continue;
        require(count>0,"binary index write failed");const auto n=static_cast<std::size_t>(count);
        bytes=bytes.subspan(n);at+=n;
    }
}
std::uint64_t bucket(const Digest& hash) {
    return (static_cast<std::uint64_t>(hash[0]) | (static_cast<std::uint64_t>(hash[1])<<8))*8;
}
void sync_directory(int fd) { require(::fsync(fd) == 0, "directory fsync failed"); }
int open_directory(const std::filesystem::path& path, bool create = false, bool exclusive = false) {
    require(path.is_absolute(), "absolute runtime directory required");
    for (const auto& component : path) require(component != "..", "parent traversal in runtime directory refused");
    auto normalized = path.lexically_normal();
    if (normalized.filename().empty() && normalized != normalized.root_path()) normalized = normalized.parent_path();
    int fd = ::open("/", O_RDONLY|O_DIRECTORY|O_CLOEXEC);
    require(fd >= 0, "cannot open runtime directory root");
    try {
        require(!exclusive || normalized != normalized.root_path(), "exclusive backup destination required");
        const auto relative = normalized.relative_path();
        for (auto it = relative.begin(); it != relative.end(); ++it) {
            if (it->empty() || *it == ".") continue;
            const auto name = it->string();
            if (create) {
                const bool created = ::mkdirat(fd, name.c_str(), 0700) == 0;
                require(created || (errno == EEXIST && !(exclusive && std::next(it) == relative.end())),
                        "exclusive runtime directory creation failed");
                // fsyncing the child alone does not persist its entry in the parent.
                if (created) sync_directory(fd);
            }
            const int child = ::openat(fd, name.c_str(), O_RDONLY|O_DIRECTORY|O_CLOEXEC|O_NOFOLLOW);
            require(child >= 0, "cannot open runtime directory or symlink directory refused");
            close_fd(fd); fd = child;
        }
        return fd;
    } catch (...) { close_fd(fd); throw; }
}
struct stat file_stat(int fd) {
    struct stat stat{}; require(::fstat(fd, &stat) == 0 && S_ISREG(stat.st_mode) && stat.st_nlink == 1 &&
        stat.st_size >= 0, "regular single-link runtime file required");
    return stat;
}
std::uint64_t size(int fd) { return static_cast<std::uint64_t>(file_stat(fd).st_size); }
bool exists_at(int directory, const char* name) {
    struct stat stat{};
    if (::fstatat(directory, name, &stat, AT_SYMLINK_NOFOLLOW) == 0) return true;
    require(errno == ENOENT, "cannot inspect runtime artifact"); return false;
}
bool unchanged(const struct stat& before, const struct stat& after) {
    return before.st_dev == after.st_dev && before.st_ino == after.st_ino && before.st_size == after.st_size &&
        before.st_mtim.tv_sec == after.st_mtim.tv_sec && before.st_mtim.tv_nsec == after.st_mtim.tv_nsec &&
        before.st_ctim.tv_sec == after.st_ctim.tv_sec && before.st_ctim.tv_nsec == after.st_ctim.tv_nsec;
}
void require_same_file(int directory, const char* name, const struct stat& expected) {
    struct stat current{};
    require(::fstatat(directory, name, &current, AT_SYMLINK_NOFOLLOW) == 0 &&
            S_ISREG(current.st_mode) && current.st_nlink == 1 && unchanged(expected, current),
            "verified runtime file was replaced or changed");
}
void atomic_file(int directory, const std::string& name, const Bytes& bytes) {
    const auto partial = name+".partial";
    int fd = ::openat(directory, partial.c_str(), O_WRONLY|O_CREAT|O_EXCL|O_CLOEXEC|O_NOFOLLOW, 0600);
    require(fd >= 0, "checkpoint partial exists or cannot be created");
    try { write_all(fd, bytes); require(::fsync(fd) == 0, "checkpoint fsync failed"); close_fd(fd); }
    catch (...) { close_fd(fd); throw; }
    require(::renameat(directory, partial.c_str(), directory, name.c_str()) == 0, "checkpoint rename failed");
    sync_directory(directory);
}
Json receipt(std::uint64_t sequence, const Digest& chain, std::uint64_t bytes) {
    return {{"version",1},{"sequence",sequence},{"chain",hex(chain)},{"bytes",bytes},{"activated",false}};
}
std::optional<Json> backup_receipt(int directory, bool required, int* retained_fd = nullptr,
                                  struct stat* retained_stat = nullptr) {
    int fd = ::openat(directory, "backup.bin", O_RDONLY|O_CLOEXEC|O_NOFOLLOW);
    if (fd < 0) {
        require(errno == ENOENT && !required, "missing or unreadable backup publication receipt");
        return std::nullopt;
    }
    try {
        const auto before = file_stat(fd);
        require(before.st_size > 0 && before.st_size <= 4096, "invalid backup receipt size");
        Bytes bytes(static_cast<std::size_t>(before.st_size)); read_at(fd, bytes, 0);
        require(unchanged(before, file_stat(fd)), "backup receipt changed during verification");
        auto result = decode(bytes);
        require(result.is_object() && result.size() == 5 && result.value("version",0) == 1 &&
                result.contains("sequence") && result.at("sequence").is_number_unsigned() &&
                result.contains("bytes") && result.at("bytes").is_number_unsigned() &&
                result.contains("chain") && result.at("chain").is_string() &&
                result.at("chain").get_ref<const std::string&>().size() == 64 &&
                result.contains("activated") && result.at("activated") == false,
                "invalid backup publication receipt");
        if (retained_stat) *retained_stat = before;
        if (retained_fd) { *retained_fd = fd; fd = -1; }
        close_fd(fd);
        return std::optional<Json>(std::move(result));
    } catch (...) { close_fd(fd); throw; }
}
Json read_frame(int fd, std::uint64_t offset, std::uint64_t expected, const Digest& previous,
                std::uint64_t& next, Digest& hash) {
    Bytes header(header_size); read_at(fd, header, offset);
    require(std::equal(magic.begin(), magic.end(), header.begin()), "journal magic/version mismatch");
    std::size_t p = 8;
    const auto count = get(header, p, 8), sequence = get(header, p, 8);
    require(count <= record_limit && sequence == expected, "journal length/sequence mismatch");
    require(std::equal(previous.begin(), previous.end(), header.begin()+24), "journal chain mismatch");
    Bytes payload(static_cast<std::size_t>(count)); read_at(fd, payload, offset+header_size);
    const auto payload_hash = digest(payload);
    require(std::equal(payload_hash.begin(), payload_hash.end(), header.begin()+56), "journal checksum mismatch");
    header.insert(header.end(), payload.begin(), payload.end()); hash = digest(header);
    next = offset+header_size+count; return decode(payload);
}
} // namespace
Bytes encode(const Json& input) { Bytes bytes; value(bytes, input, 0); return bytes; }
Json decode(std::span<const unsigned char> bytes) {
    require(bytes.size() <= record_limit, "binary record bound"); std::size_t pos = 0;
    auto result = value(bytes, pos, 0); require(pos == bytes.size(), "binary trailing bytes"); return result;
}
Digest digest(std::span<const unsigned char> bytes) {
    Digest out{}; unsigned length = 0;
    require(EVP_Digest(bytes.data(), bytes.size(), out.data(), &length, EVP_sha256(), nullptr) == 1 && length == out.size(),
            "runtime SHA256 failed"); return out;
}
std::string hex(const Digest& bytes) {
    static constexpr char alphabet[] = "0123456789abcdef"; std::string out;
    for (auto b : bytes) { out += alphabet[b >> 4]; out += alphabet[b & 15]; } return out;
}
std::string identity(const Json& input) { return hex(digest(encode(input))); }
Store::Store(const std::filesystem::path& directory) : directory_(directory) {
    require(directory_.is_absolute(), "absolute runtime directory required");
    const auto destination=std::filesystem::weakly_canonical(directory_).string();
    for(const std::string root:{"/opt/datasets","/opt/module1_n","/opt/module_1_multi"})
        require(destination!=root&&!destination.starts_with(root+"/"),"runtime cannot write an immutable input tree");
    try {
        directory_fd_ = open_directory(directory_, true);
        if (!exists_at(directory_fd_, "transactions.bin")) {
            for (const auto* name : {"owner.lock", "lookup.bin", "lookup_heads.bin", "checkpoint.bin",
                                     "checkpoint.bin.partial", "backup.bin", "backup.bin.partial"})
                require(!exists_at(directory_fd_, name), "missing journal in an existing runtime directory");
        }
        lock_ = ::openat(directory_fd_, "owner.lock", O_RDWR|O_CREAT|O_CLOEXEC|O_NOFOLLOW, 0600);
        if (lock_ >= 0) (void)size(lock_);
        require(lock_ >= 0 && ::flock(lock_, LOCK_EX|LOCK_NB) == 0, "runtime already owned or lock unavailable");
        journal_ = ::openat(directory_fd_, "transactions.bin", O_RDWR|O_CREAT|O_APPEND|O_CLOEXEC|O_NOFOLLOW, 0600);
        require(journal_ >= 0, "cannot open binary journal"); (void)size(journal_);
        index_ = ::openat(directory_fd_, "lookup.bin", O_RDWR|O_CREAT|O_CLOEXEC|O_NOFOLLOW, 0600);
        heads_ = ::openat(directory_fd_, "lookup_heads.bin", O_RDWR|O_CREAT|O_CLOEXEC|O_NOFOLLOW, 0600);
        require(index_ >= 0 && heads_ >= 0, "cannot rebuild binary lookup");
        (void)size(index_);(void)size(heads_); // Validate single-link files before truncation.
        require(::ftruncate(index_,0)==0&&::ftruncate(heads_,0)==0&&::ftruncate(heads_,buckets*8)==0,"cannot reset binary lookup");
        sync_directory(directory_fd_);
    } catch (...) { close_fd(heads_); close_fd(index_); close_fd(journal_); close_fd(lock_); close_fd(directory_fd_); throw; }
}
Store::~Store() { close_fd(heads_); close_fd(index_); close_fd(journal_); close_fd(lock_); close_fd(directory_fd_); }
void Store::index(const Json& record,std::uint64_t offset,std::uint64_t sequence) {
    if(!record.contains("key"))return;
    const auto key=digest(encode(record.at("key")));const auto head_at=bucket(key);
    std::array<unsigned char,8> previous{};read_at(heads_,previous,head_at);
    Bytes entry(key.begin(),key.end());put(entry,offset,8);put(entry,sequence,8);
    entry.insert(entry.end(),previous.begin(),previous.end());
    const auto end=size(index_);require(end%index_size==0,"invalid derived index size");
    write_all(index_,entry);Bytes head;put(head,end+1,8);write_at(heads_,head,head_at);
}
void Store::replay(const std::function<void(const Json&)>& apply) {
    require(!replayed_, "journal replay already performed");
    try {
        require(!exists_at(directory_fd_, "backup.bin.partial"), "incomplete backup publication cannot be restored");
        const auto length = size(journal_);
        const auto published = backup_receipt(directory_fd_, false);
        const auto anchor = published ? published->at("bytes").get<std::uint64_t>() : 0;
        bool anchor_verified = !published;
        require(!published || anchor <= length, "restored journal is shorter than published backup");
        if (published && anchor == 0) {
            require(*published == receipt(0, Digest{}, 0), "restored backup anchor mismatch");
            anchor_verified = true;
        }
        while (end_ < length) {
            std::uint64_t next = 0; Digest hash{};
            const auto record = read_frame(journal_, end_, sequence_+1, previous_, next, hash);
            apply(record);
            index(record,end_,sequence_+1);
            ++sequence_; end_ = next; previous_ = hash;
            if (published && end_ == anchor) {
                require(*published == receipt(sequence_, previous_, end_), "restored backup anchor mismatch");
                anchor_verified = true;
            }
        }
        require(end_ == length && anchor_verified, "journal trailing bytes or missing backup anchor"); replayed_ = true;
    } catch (...) { healthy_ = false; throw; }
}
void Store::append(const Json& record) {
    require(healthy_ && replayed_, "storage requires healthy replay");
    const auto payload = encode(record); Bytes frame(magic.begin(), magic.end());
    put(frame, payload.size(), 8); put(frame, sequence_+1, 8);
    frame.insert(frame.end(), previous_.begin(), previous_.end());
    const auto checksum = digest(payload); frame.insert(frame.end(), checksum.begin(), checksum.end());
    frame.insert(frame.end(), payload.begin(), payload.end());
    try {
        if (fault_after_) {
            write_all(journal_, std::span(frame).first(std::min(*fault_after_, frame.size())));
            throw Error("injected binary write failure");
        }
        write_all(journal_, frame); require(::fsync(journal_) == 0, "journal fsync failed");
        index(record,end_,sequence_+1);
        previous_ = digest(frame); ++sequence_; end_ += frame.size();
    } catch (...) { healthy_ = false; throw; }
}
std::optional<Json> Store::lookup(const std::string& key) const {
    require(healthy_, "unhealthy binary store");
    const auto hash = digest(encode(Json(key)));
    const auto length = size(index_); require(length % index_size == 0, "invalid derived index");
    std::array<unsigned char,8> head{};read_at(heads_,head,bucket(hash));std::size_t pos=0;
    auto next=get(head,pos,8);std::array<unsigned char,index_size> entry{};
    while (next) {
        const auto offset=next-1;require(offset<length&&offset%index_size==0,"invalid index chain");
        read_at(index_, entry, offset);
        std::size_t p = 32; const auto at = get(entry, p, 8), seq = get(entry, p, 8);next=get(entry,p,8);
        require(!next||next-1<offset,"cyclic derived index");
        if (!std::equal(hash.begin(), hash.end(), entry.begin())) continue;
        Bytes header(header_size); read_at(journal_, header, at); Digest prev{};
        std::copy_n(header.begin()+24, 32, prev.begin()); std::uint64_t frame_end = 0; Digest found{};
        auto record = read_frame(journal_, at, seq, prev, frame_end, found);
        if (record.at("key") == key) return std::optional<Json>(std::move(record)); // A hash match alone grants nothing.
    }
    return std::nullopt;
}
void Store::checkpoint(const Json& state) {
    require(healthy_ && replayed_, "storage requires healthy replay");
    Json checkpoint{{"version",1},{"sequence",sequence_},{"chain",hex(previous_)},{"state",state}};
    auto payload = encode(checkpoint); const auto hash = digest(payload);
    payload.insert(payload.end(), hash.begin(), hash.end()); atomic_file(directory_fd_, "checkpoint.bin", payload);
}
void Store::backup(const std::filesystem::path& destination) {
    require(healthy_ && replayed_ && destination.is_absolute(), "healthy replay and exclusive backup destination required");
    const auto canonical=std::filesystem::weakly_canonical(destination).string();
    for(const std::string root:{"/opt/datasets","/opt/module1_n","/opt/module_1_multi"})
        require(canonical!=root&&!canonical.starts_with(root+"/"),"backup cannot write an immutable input tree");
    int directory = open_directory(destination, true, true);
    int fd = -1;
    try {
        require(::fsync(journal_) == 0, "backup journal fsync failed");
        fd = ::openat(directory, "transactions.bin", O_WRONLY|O_CREAT|O_EXCL|O_CLOEXEC|O_NOFOLLOW, 0600);
        require(fd >= 0, "cannot create backup");
        Bytes block(65536);
        for (std::uint64_t offset = 0; offset < end_;) {
            const auto n = static_cast<std::size_t>(std::min<std::uint64_t>(block.size(),end_-offset));
            read_at(journal_, std::span(block).first(n), offset); write_all(fd, std::span(block).first(n)); offset += n;
        }
        require(::fsync(fd) == 0, "backup fsync failed"); close_fd(fd); sync_directory(directory);
        auto verified = verify(destination);
        require(!verified.at("backup_verified").get<bool>() && verified.at("sequence") == sequence_ &&
                verified.at("chain") == hex(previous_), "backup verification mismatch");
        verified.erase("backup_verified");
        atomic_file(directory, "backup.bin", encode(verified)); close_fd(directory);
    } catch (...) { close_fd(fd); close_fd(directory); throw; }
}
Json Store::verify(const std::filesystem::path& directory, bool require_backup_receipt) {
    int dir = open_directory(directory), fd = -1, receipt_fd = -1;
    try {
        require(!require_backup_receipt || !exists_at(dir, "backup.bin.partial"), "incomplete backup publication");
        struct stat receipt_before{};
        const auto published = backup_receipt(dir, require_backup_receipt, &receipt_fd, &receipt_before);
        fd = ::openat(dir, "transactions.bin", O_RDONLY|O_CLOEXEC|O_NOFOLLOW);
        require(fd >= 0, "cannot inspect journal");
        const auto before = file_stat(fd);
        const auto length = static_cast<std::uint64_t>(before.st_size);
        std::uint64_t at = 0, seq = 0; Digest prev{};
        const auto anchor = published ? published->at("bytes").get<std::uint64_t>() : 0;
        bool anchor_verified = !published || (anchor == 0 && *published == receipt(0, prev, 0));
        require(!published || anchor <= length, "journal is shorter than published backup");
        while (at < length) {
            std::uint64_t next = 0; Digest hash{};
            (void)read_frame(fd, at, ++seq, prev, next, hash); at = next; prev = hash;
            if (published && at == anchor) anchor_verified = *published == receipt(seq, prev, at);
        }
        require(at == length && unchanged(before, file_stat(fd)), "incomplete or changed verified journal");
        auto verified = receipt(seq, prev, length);
        require(anchor_verified && (!require_backup_receipt || *published == verified),
                "backup publication receipt does not match journal");
        if (require_backup_receipt) {
            // Verification establishes durability now; a visible receipt alone
            // cannot prove that its original rename's directory fsync succeeded.
            require(::fsync(receipt_fd) == 0 && ::fsync(fd) == 0, "verified backup file fsync failed");
            sync_directory(dir);
        }
        require(unchanged(before, file_stat(fd)), "journal changed during verification");
        require_same_file(dir, "transactions.bin", before);
        if (published) {
            require(unchanged(receipt_before, file_stat(receipt_fd)), "receipt changed during verification");
            require_same_file(dir, "backup.bin", receipt_before);
        }
        require(!require_backup_receipt || !exists_at(dir, "backup.bin.partial"), "incomplete backup publication");
        verified["backup_verified"] = require_backup_receipt;
        close_fd(receipt_fd); close_fd(fd); close_fd(dir); return verified;
    } catch (...) { close_fd(receipt_fd); close_fd(fd); close_fd(dir); throw; }
}
} // namespace grid::runtime
