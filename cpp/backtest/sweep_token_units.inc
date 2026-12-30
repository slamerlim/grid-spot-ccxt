// Orders always use integer exchange lots. A corporate action can also create a
// fraction of a lot. It stays owned, marked and free, with its own cost basis.
// FIFO assigns the cost basis of residues below the orderable lot size.
struct UnitInventory {
    struct Layer { Rational lots, basis; };
    std::vector<Layer> basket;
    bool split_orders = false;
    static constexpr unsigned basis_places = 24;
    static bool forward_split(const TokenAction& action) {
        return action.new_units > action.old_units;
    }
    bool split_costs(const Source& s) const {
        if (split_orders) return true;
        for (std::size_t i = 0; i < next; ++i)
            if (forward_split(s.actions[i])) return true;
        return false;
    }
    // A forward conversion such as 1:958 can give a single token a
    // non-terminating unit cost. Allocate the sold FIFO portion down to
    // 10^-24 USDT and leave every remaining cost quantum with the tail.
    static Rational layer_cost(const Layer& layer, const Rational& take, bool split) {
        if (take == layer.lots) return layer.basis;
        if (!split) return layer.basis * take / layer.lots;
        const auto sold = layer.lots - take;
        static thread_local const auto quantum = Rational(1) / Rational(10).power(basis_places);
        const auto cost = (layer.basis * sold / layer.lots).rounded(quantum, false);
        require(cost.sign() > 0, "converted FIFO cost below allocation quantum");
        return layer.basis - cost;
    }
    Rational remainder;
    Integer numerator, denominator{1}, basis;
    // An amount-step change can leave whole internal quanta unoffered.
    // Unlike a fractional token conversion, these rejoin the next basket.
    Integer step_lots, step_basis;
    Integer tail_basis(const Source& s, const Integer& lots) const {
        Rational left = Scale().decode(lots), cost;
        for (auto i = basket.rbegin(); left.sign() && i != basket.rend(); ++i) {
            const auto take = min(left, i->lots);
            cost = cost + layer_cost(*i, take, split_costs(s));
            left = left - take;
        }
        require(!left.sign(), "missing quantity for SELL remainder");
        return s.money_scale.encode(cost);
    }
    void retain(const Source& s, const Integer& lots) {
        require(!step_lots.sign() && lots.sign() > 0, "invalid step remainder");
        step_lots = lots;
        step_basis = tail_basis(s, lots);
        basis += step_basis;
        set_remainder(remainder + Scale().decode(lots));
    }
    void rejoin(const Source& s, Integer& lots) {
        if (!step_lots.sign()) return;
        require(basket.empty() && !lots.sign(), "unexpected open basket with step remainder");
        const auto amount = Scale().decode(step_lots);
        basket.push_back({amount, s.money_scale.decode(step_basis)});
        lots += step_lots;
        basis -= step_basis;
        set_remainder(remainder - amount);
        step_lots = step_basis = Integer();
    }
    std::size_t next = 0;
    bool paused = false, stranded = false, reopen = false, restore_grid = false;
    J log = J::array();

    void set_remainder(const Rational& lots) {
        require(lots.sign() >= 0, "invalid token residue");
        remainder = lots;
        auto scale = Scale::for_value(lots);
        numerator = scale.encode(lots); denominator = scale.denominator();
    }
    Integer value(const Integer& mark) const {
        return numerator.sign() ? (mark / denominator) * numerator : Integer();
    }
    void check(const Source& source, const Integer& lots, const Integer& spent) const {
        Rational owned, principal;
        for (const auto& slice : basket) {
            require(slice.lots.sign() > 0 && slice.basis.sign() > 0, "invalid token inventory");
            owned = owned + slice.lots;
            principal = principal + slice.basis;
        }
        require(Integer::from_rational_integer(owned) == lots &&
                source.money_scale.encode(principal) + basis == spent &&
                (basis.sign() > 0) == (remainder.sign() > 0) &&
                (!stranded || (!lots.sign() && remainder.sign())), "token quantity or basis mismatch");
    }
    Integer convert(const Source& source, const Integer& lots, const Integer& spent) {
        check(source, lots, spent);
        const auto& action = source.actions.at(next);
        const Rational multiplier = Rational(action.new_units) / Rational(action.old_units);
        step_lots = step_basis = Integer();
        if (remainder.sign()) basket.push_back({remainder, source.money_scale.decode(basis)});
        Rational exact;
        for (auto& slice : basket) {
            slice.lots = slice.lots * multiplier;
            exact = exact + slice.lots;
        }
        const auto order_step = Scale().decode(source.rules.stride);
        const auto whole = exact.rounded(order_step, false);
        set_remainder(exact - whole);
        require(remainder < order_step, "invalid token residue");
        Rational left = remainder, cost;
        while (left.sign()) {
            auto& tail = basket.back();
            auto take = min(left, tail.lots);
            auto amount = layer_cost(tail, take, split_costs(source) || forward_split(action));
            cost = cost + amount;
            left = left - take;
            if (take == tail.lots) basket.pop_back();
            else { tail.basis = tail.basis - amount; tail.lots = tail.lots - take; }
        }
        basis = source.money_scale.encode(cost);
        const auto converted = Integer::from_rational_integer(whole);
        stranded = (stranded || lots.sign()) && !converted.sign();
        check(source, converted, spent);
        const auto tick = source.rules.amount_tick;
        if (exact.sign()) log.push_back({{"timestamp_ms", action.at}, {"before", number(exact / multiplier * tick)},
            {"after", number(exact * tick)}, {"orderable_quantity", number(whole * tick)},
            {"residue", number(remainder * tick)}, {"residue_spent", number(cost)},
            {"spent", source.money_scale.render(spent)}});
        ++next;
        paused = false; reopen = true;
        return converted;
    }
    J save() const {
        J layers = J::array();
        for (const auto& v : basket) layers.push_back({number(v.lots), number(v.basis)});
        J result {{"layers", std::move(layers)}, {"remainder", number(remainder)}, {"basis", basis.str()},
                {"next", next}, {"paused", paused}, {"restore_grid", restore_grid}, {"stranded", stranded}, {"log", log}};
        if (step_lots.sign()) {
            result["step_lots"] = step_lots.str();
            result["step_basis"] = step_basis.str();
        }
        return result;
    }
    void restore(const J& j, const Source& s, const Integer& lots, const Integer& spent) {
        require(!j.contains("order_filled"), "cannot resume partial SELL checkpoint");
        basket.clear();
        for (const auto& v : j.at("layers")) basket.push_back({checkpoint_number(v.at(0)), checkpoint_number(v.at(1))});
        set_remainder(checkpoint_number(j.at("remainder")));
        basis = Integer(j.at("basis").get<std::string>());
        next = j.at("next");
        step_lots = Integer(j.value("step_lots", std::string("0")));
        step_basis = Integer(j.value("step_basis", std::string("0")));
        const auto fractional = remainder - Scale().decode(step_lots);
        if (step_lots.sign() || step_basis.sign()) {
            const auto& changes = s.origin ? s.origin->changes : s.changes;
            require(step_lots.sign() > 0 && step_basis.sign() > 0 && step_basis <= basis &&
                (fractional.sign() > 0) == (basis > step_basis) && !lots.sign() &&
                (step_lots < s.rules.stride || step_lots < s.prior_lot_stride ||
                std::any_of(changes.begin(), changes.end(), [&](const auto& v) {
                    return step_lots < v.terms.stride;
                })), "invalid step residue");
        }
        require(next <= s.actions.size() && fractional.sign() >= 0 && fractional < (next ? Scale().decode(
                    s.at_time(s.actions[next-1].at).rules.stride) : Rational(1)), "invalid token residue");
        paused = j.at("paused"); restore_grid = j.at("restore_grid"); stranded = j.at("stranded"); log = j.at("log");
        reopen = false;
        require((!restore_grid || paused) && next <= s.actions.size() && (!paused || next < s.actions.size()) && log.is_array() &&
                log.size() <= next && basis.sign() >= 0, "invalid token action checkpoint");
        check(s, lots, spent);
    }
};
