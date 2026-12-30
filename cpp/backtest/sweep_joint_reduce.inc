// The fill and ranking logic has already completed independently for both
// books. Their market marks are simultaneous. At the same quote process B's
// order acknowledgments before C's, and observe spent only at phase close.
void joint_slices(Configuration& b, const Configuration& c, const std::vector<std::string>& names) {
    for (std::size_t s = 0; s <= names.size(); ++s) {
        const auto& left = b.joint.marks.at(s);
        const auto& right = c.joint.marks.at(s);
        const auto& scale = *(s ? b.venues.at(s - 1) : b.total).scale;
        for (unsigned weight : {1U, 2U}) {
            BalanceScope bar;
            bar.interval_ms = BalanceScope::day_ms;
            std::int64_t first = -1, last = -1;
            Integer high, low, drawdown;
            const auto emit = [&] {
                if (first < 0) return;
                auto frame = bar.candle_row(s, scale, bar.bucket + bar.interval_ms);
                frame["kind"] = "joint_slice_v1";
                frame["scope"] = s ? names.at(s - 1) : "total";
                frame["b"] = b.id; frame["c"] = c.id; frame["weight"] = weight;
                frame["first_ms"] = first; frame["last_ms"] = last;
                frame["dd"] = scale.render(drawdown);
                frame["phase_low"] = scale.render(low);
                frame["phase_high"] = scale.render(high);
                b.pending_series.push_back(std::move(frame));
            };
            std::size_t i = 0, j = 0;
            while (i < left.size() && j < right.size()) {
                const auto a = i, z = j;
                while (!left.at(i).close) ++i;
                while (!right.at(j).close) ++j;
                const auto now = left[i].at;
                require(now == right[j].at && now > last, "unaligned portfolio phases");
                const bool fresh = first < 0 || now / bar.interval_ms != first / bar.interval_ms;
                if (fresh) emit();
                bool opening = fresh;
                const auto sample = [&](const JointTape::Point& x, const JointTape::Point& y, bool final) {
                    JointTape::Point point;
                    for (std::size_t field = 0; field < point.size(); ++field) {
                        point[field] = x[field] + y[field];
                        if (weight == 2) point[field] += y[field];
                    }
                    // Intermediate balances must never mix old and new spent.
                    // Carry the preceding phase for intermediate events.
                    if (!final) point[8] = left[a].value[8] + right[z].value[8] * Integer(weight);
                    if (opening) {
                        bar.new_candle(point, now);
                        opening = false;
                    } else for (std::size_t f = 0; f < point.size(); ++f) {
                        bar.set_close(f, point[f]);
                    }
                    if (final) {
                        if (fresh) { high = low = point[0]; drawdown = Integer(); first = now; }
                        else {
                            high = std::max(high, point[0]); low = std::min(low, point[0]);
                            drawdown = std::max(drawdown, high - point[0]);
                        }
                    }
                };
                for (auto p = a; p < i; ++p) sample(left[p].value, right[z].value, false);
                for (auto p = z; p < j; ++p) sample(left[i].value, right[p].value, false);
                sample(left[i].value, right[j].value, true);
                last = now; ++i; ++j;
            }
            require(i == left.size() && j == right.size(), "missing portfolio phases");
            emit();
        }
    }
}
