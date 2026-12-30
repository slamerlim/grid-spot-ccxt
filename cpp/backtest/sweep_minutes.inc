// Private to sweep.cpp. Keep a single unfinished UTC day per account. The
// daily observer remains independent and checks every outgoing minute block.
namespace minutes {
using Point = std::array<Integer, 9>;
using Candle = std::array<Point, 4>;
constexpr std::size_t max_raw = 16U * 1024U * 1024U;
constexpr std::int64_t day_ms = 1440 * minute_ms;

void put(std::string& bytes, std::uint64_t value, unsigned width) {
    for (unsigned k = 0; k != width; ++k, value >>= 8U) bytes.push_back(static_cast<char>(value & 255U));
    require(!value, "minute header overflow");
}

std::string compress(std::string_view source) {
    using Context = std::unique_ptr<ZSTD_CCtx, decltype(&ZSTD_freeCCtx)>;
    static thread_local Context context(ZSTD_createCCtx(), ZSTD_freeCCtx);
    require(context && !ZSTD_isError(ZSTD_CCtx_setParameter(context.get(), ZSTD_c_compressionLevel, 22)) &&
            !ZSTD_isError(ZSTD_CCtx_setParameter(context.get(), ZSTD_c_checksumFlag, 1)),
            "zstd ultra compression unavailable");
    std::string output(ZSTD_compressBound(source.size()), 0);
    const auto n = ZSTD_compress2(context.get(), output.data(), output.size(), source.data(), source.size());
    require(!ZSTD_isError(n), "minute compression failed");
    output.resize(n);
    return output;
}

// A compression worker owns only immutable frame bytes. Publication, hashing
// and checkpoint cuts stay on the replay owner, in the original stream order.
std::string frame(std::string header, std::string input) {
    const auto encoded = compress(input);
    Digest digest {};
    require(SHA256(reinterpret_cast<const unsigned char*>(encoded.data()), encoded.size(),
                   digest.data()) != nullptr, "minute digest failed");
    header.reserve(76 + encoded.size());
    put(header, encoded.size(), 4);
    header.append(reinterpret_cast<const char*>(digest.data()), digest.size());
    header += encoded;
    return header;
}

struct Pending {
    std::future<std::string> result;
    std::string immediate;
    std::size_t charge = 0;
};

class Compressor {
    using Task = std::packaged_task<std::string()>;
    static constexpr std::size_t budget = 64U << 20;
    std::mutex mutex_;
    std::condition_variable_any ready_;
    std::queue<Task> jobs_;
    std::deque<Pending> ordered_;
    std::size_t charged_ = 0;
    // Updated only by the replay owner at output boundaries.
    std::uint64_t queued_ = 0, synchronous_ = 0;
    double wait_seconds_ = 0;
    std::vector<std::jthread> workers_; // stop and join before destroying the queue

    void work(std::stop_token stop) {
        for (;;) {
            Task job;
            {
                std::unique_lock lock(mutex_);
                if (!ready_.wait(lock, stop, [&] { return !jobs_.empty(); }) || stop.stop_requested()) return;
                job = std::move(jobs_.front());
                jobs_.pop();
            }
            job(); // exceptions are rethrown by result.get() on the owner
        }
    }
public:
    explicit Compressor(unsigned jobs) { grow(jobs); }

    // Called by the replay owner between blocks, never during submit().
    void grow(unsigned jobs) {
        while (workers_.size() < jobs)
            workers_.emplace_back([this](std::stop_token stop) { work(stop); });
    }

    J timings() const {
        return {{"counting_scope", "current_process"}, {"workers", workers_.size()},
                {"queued_frames", queued_}, {"synchronous_frames", synchronous_},
                {"owner_wait_seconds", wait_seconds_}};
    }

    void submit(Pending& out, std::string header, std::string input) {
        // Saturation cannot block a replay worker waiting for its own owner.
        // Large exceptional frames stay on the original synchronous path and
        // do not increase the background zstd contexts' retained workspaces.
        if (!workers_.empty() && input.size() >= 4096 && input.size() <= (2U << 20)) {
            const auto charge = input.capacity() + 4096;
            std::unique_lock lock(mutex_);
            if (charged_ + charge <= budget) {
                Task task([h = std::move(header), in = std::move(input)]() mutable {
                    // The future may outlive this call while earlier frames finish.
                    // Release the uncompressed buffer as soon as this job returns.
                    return frame(std::move(h), std::move(in));
                });
                out.charge = charge;
                charged_ += charge;
                out.result = task.get_future();
                jobs_.push(std::move(task));
                lock.unlock();
                ready_.notify_one();
                return;
            }
        }
        out.immediate = frame(std::move(header), std::move(input));
    }

    // Called only between replay blocks, after every submitter has returned.
    void collect(std::vector<Pending>& items) {
        for (auto& item : items) {
            if (item.result.valid()) ++queued_;
            else {
                ++synchronous_;
                // Include synchronous fallback bytes waiting behind an earlier
                // asynchronous frame in the same inter-block memory bound.
                item.charge = item.immediate.capacity();
                charged_ += item.charge;
            }
            ordered_.push_back(std::move(item));
        }
        items.clear();
    }
    template <class Consume>
    void drain(bool sync, Consume&& consume) {
        while (!ordered_.empty()) {
            auto& next = ordered_.front();
            if (next.result.valid()) {
                if (!sync && charged_ <= budget / 2 && ordered_.size() <= 128 &&
                    next.result.wait_for(std::chrono::seconds(0)) != std::future_status::ready) break;
                const auto began = Clock::now();
                auto encoded = next.result.get();
                wait_seconds_ += std::chrono::duration<double>(Clock::now() - began).count();
                consume(encoded);
            } else consume(next.immediate);
            charged_ -= next.charge;
            ordered_.pop_front();
        }
    }
};

// A sparse column pays only for its widest signed integer. Unwritten suffixes
// are zero, so an inactive market needs no value buffer for most columns.
struct Column {
    unsigned width = 0;
    std::string data;
    void set(unsigned index, const Integer& value) {
        if (!value.sign()) return;
        const auto needed = 1U + value.bit_width() / 8U;
        require(needed <= 256 && index < 1440, "minute value exceeds output bound");
        if (needed > width) {
            if (width && !data.empty()) {
                std::string wider;
                wider.reserve(needed * 1440U);
                for (std::size_t pos = 0; pos < data.size(); pos += width) {
                    wider.append(data, pos, width);
                    const auto sign = static_cast<unsigned char>(data[pos + width - 1]) >> 7U;
                    wider.append(needed - width, sign ? static_cast<char>(-1) : char(0));
                }
                data.swap(wider);
            }
            width = needed;
        }
        data.resize((index + 1) * width, 0);
        value.write_signed_le(data.data() + index * width, width);
    }
};

struct Stream {
    std::size_t config = 0;
    std::int64_t start = 0;
    unsigned count = 0;
    bool active = false;
    Candle candle, day;
    std::array<Integer, 3> trades, totals; // positive closed profit, BUYs, SELLs
    std::array<Column, 39> columns;
    Compressor* compressor = nullptr;
    std::vector<Pending> pending;
    std::uint64_t frames = 0, rows = 0;

    std::int64_t next() const { return start + count * minute_ms; }
    void close() {
        require(count < 1440, "minute boundary missed");
        for (std::size_t field = 0; field < 9; ++field) {
            const auto& o = candle[0][field]; const auto& c = candle[3][field];
            const auto& h = candle[1][field]; const auto& l = candle[2][field];
            auto* col = columns.data() + field * 4;
            if (!count) col[0].set(count, o);
            else if (o != day[3][field]) col[0].set(count, o - day[3][field]);
            if (h != o && h != c) col[1].set(count, h - std::max(o, c));
            if (l != o && l != c) col[2].set(count, std::min(o, c) - l);
            if (c != o) col[3].set(count, c - o);
            if (!count) day[0][field] = o;
            if (!count || h > day[1][field]) day[1][field] = h;
            if (!count || l < day[2][field]) day[2][field] = l;
            if (!count || day[3][field] != c) day[3][field] = c;
        }
        for (std::size_t k = 0; k < trades.size(); ++k) if (trades[k].sign()) {
            columns[36 + k].set(count, trades[k]);
            totals[k] += trades[k]; trades[k] = Integer();
        }
        ++count;
        active = false;
    }
    // Carry the balance through quiet minutes, never an order or a trade.
    void advance(std::int64_t t, const Point& initial) {
        require(t >= next() && t <= start + day_ms, "invalid minute ordering");
        if (t == next()) return;
        if (active) close();
        if (next() < t) {
            candle.fill(count ? day[3] : initial);
            // Only the first cell carries an absolute opening balance. Each
            // further unchanged minute has 39 zero deltas, already implicit.
            if (!count) close();
            count = static_cast<unsigned>((t - start) / minute_ms);
        }
    }
    void observe(const Point& value, std::int64_t t, const Point& initial) {
        advance(t - t % minute_ms, initial);
        if (!active) {
            for (auto& point : candle) for (std::size_t k = 0; k < value.size(); ++k)
                if (value[k] != point[k]) point[k] = value[k];
            active = true;
            return;
        }
        for (std::size_t k = 0; k < value.size(); ++k) {
            if (value[k] == candle[3][k]) continue;
            if (value[k] > candle[1][k]) candle[1][k] = value[k];
            if (value[k] < candle[2][k]) candle[2][k] = value[k];
            candle[3][k] = value[k];
        }
    }
    void fill(std::int64_t stamp, bool buy, const Integer& profit) {
        require(active && next() == stamp - stamp % minute_ms, "fill outside observed minute");
        if (profit.sign() > 0) trades[0] += profit;
        trades[buy ? 1U : 2U] += Integer(1);
    }
    std::string raw() const {
        std::string out;
        std::size_t size = 2 * columns.size();
        for (const auto& col : columns) size += col.width * count;
        require(size <= max_raw, "minute output block too large");
        out.reserve(size);
        for (const auto& col : columns) {
            put(out, col.width, 2);
            out += col.data;
            require(col.data.size() <= col.width * count, "minute column overflow");
            out.append(col.width * count - col.data.size(), 0);
        }
        return out;
    }
    void finish_day(std::size_t scope, const Scale& scale, const Candle& expected, std::int64_t end) {
        advance(end, expected[0]);
        require(!active && count && day == expected && next() == end, "minute and daily OHLC disagree");
        auto input = raw();
        std::string header;
        // Zstd skippable header lets ordinary zstd -t validate the entire file.
        put(header, 0x184d2a50, 4); put(header, 68, 4); header += "GMR1";
        put(header, config, 4); put(header, scope, 4);
        put(header, static_cast<std::uint64_t>(start), 8); put(header, count, 4);
        put(header, scale.twos(), 2); put(header, scale.fives(), 2);
        put(header, input.size(), 4);
        require(compressor != nullptr, "minute output not bound");
        compressor->submit(pending.emplace_back(), std::move(header), std::move(input));
        ++frames; rows += count; start = end; count = 0;
        for (auto& col : columns) { col.data.clear(); col.width = 0; }
    }
    // A checkpoint does not introduce extra frame boundaries. Its partial day
    // is independently compressed so a restart can continue at the same byte.
    J save() const {
        require(pending.empty(), "minute output not flushed before checkpoint");
        J values = J::array();
        for (const auto* a : {&candle, &day}) for (const auto& point : *a)
            for (const auto& v : point) values.push_back(v.str());
        for (const auto* a : {&trades, &totals}) for (const auto& v : *a) values.push_back(v.str());
        const auto data = raw(), packed = compress(data);
        return J::array({start, count, active, frames, rows, std::move(values), data.size(),
            hex(reinterpret_cast<const unsigned char*>(packed.data()), packed.size())});
    }
    void restore(const J& record, std::int64_t begin, std::int64_t end) {
        require(record.is_array() && record.size() == 8, "invalid minute state");
        start = record[0]; count = record[1]; active = record[2]; frames = record[3]; rows = record[4];
        require(count < 1440 && start >= begin && start <= end && (start == begin || start % day_ms == 0) &&
                next() <= end && (!active || next() < end) &&
                rows == static_cast<std::uint64_t>((start - begin) / minute_ms), "invalid minute cursor");
        const auto& values = record[5];
        std::size_t n = 0;
        for (auto* a : {&candle, &day}) for (auto& point : *a)
            for (auto& v : point) v = Integer(values.at(n++).get<std::string>());
        for (auto* a : {&trades, &totals}) for (auto& v : *a)
            v = Integer(values.at(n++).get<std::string>());
        const auto bytes = record[6].get<std::size_t>();
        const auto& encoded = record[7].get_ref<const std::string&>();
        require(values.size() == n && bytes <= max_raw && encoded.size() % 2 == 0 &&
                encoded.size() <= 2 * ZSTD_compressBound(bytes), "invalid minute checkpoint size");
        const auto digit = [](char c) -> unsigned {
            if (c >= '0' && c <= '9') return static_cast<unsigned>(c - '0');
            if (c >= 'a' && c <= 'f') return static_cast<unsigned>(c - 'a' + 10);
            throw Error("invalid minute checkpoint bytes");
        };
        std::string packed(encoded.size() / 2, 0), data(bytes, 0);
        for (std::size_t i = 0; i < packed.size(); ++i)
            packed[i] = static_cast<char>(digit(encoded[2*i]) * 16U + digit(encoded[2*i+1]));
        require(ZSTD_decompress(data.data(), data.size(), packed.data(), packed.size()) == bytes,
                "invalid minute checkpoint compression");
        std::size_t pos = 0;
        for (auto& col : columns) {
            require(pos + 2 <= bytes, "truncated minute checkpoint");
            col.width = static_cast<unsigned char>(data[pos]) + 256U * static_cast<unsigned char>(data[pos+1]);
            pos += 2;
            require(col.width <= 256 && pos + col.width * count <= bytes, "invalid minute checkpoint column");
            col.data.assign(data, pos, col.width * count); pos += col.width * count;
        }
        require(pos == bytes, "minute checkpoint trailing bytes");
    }
};
} // namespace minutes
