// Two independent books observe the same market clock. Join observations
// before reducing them to OHLC. Block-local slices make checkpoints stateless.
struct JointTape {
    using Point = BalanceScope::Point;
    struct Mark {
        std::int64_t at;
        Point value;
        bool close;
    };
    std::vector<std::vector<Mark>> marks;
    void reset() {
        for (auto& v : marks) v.clear();
    }
    void sample(std::size_t scope, std::int64_t at, const Point& p, bool close) {
        auto& v = marks[scope];
        if (!close && !v.empty() && !v.back().close && v.back().at == at && v.back().value == p) return;
        v.push_back({at, p, close});
    }
};
