"""Independent integer validation of accepted LIMIT terms and denomination coverage."""

from __future__ import annotations

import json
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Any

from scripts import delist_audit
from scripts.research_accounting_output import require
from scripts.research_sweep_binary import engine_results
from scripts.results_accounting import verified

Row = dict[str, Any]
Layer = tuple[int, int]  # quantity and acquisition cost at the verifier's integer scale


@dataclass(frozen=True, slots=True)
class _OrderTerms:
    venue: str
    unit: int
    minimum: int
    notional: int
    max_amount: int | None
    max_cost: int | None
    buy_counts: tuple[str, ...]
    sell_counts: tuple[str, ...]


class Terms:
    def __init__(
        self, calendar: Row, vp: Any, wick_sells: dict[str, set[tuple[int, str]]] | None = None
    ):
        self.vp = vp
        self.wick_sells = wick_sells or {}
        self.policy = calendar["policy"]
        self.versions: dict[str, list[Row]] = defaultdict(list)
        self.times: dict[str, list[int]] = defaultdict(list)
        require(self.policy in ("B1", "B2"), "invalid trading-rule policy")
        for e in calendar["events"]:
            key = e["id"]
            times = self.times[key]
            require(not times or e["at_ms"] > times[-1], "non-increasing rules")
            self.versions[key].append(e)
            times.append(e["at_ms"])
        self.changing_steps = {
            key
            for key, rows in self.versions.items()
            if len({vp.amount(row["rules"]["amount_tick"]) for row in rows}) > 1
        }

        # The verified calendar is immutable for this packet. Convert only versions
        # actually used by orders. Conversion-only rows need just the quantity tick.
        self.limits: dict[tuple[str, int], _OrderTerms] = {}

    def order_terms(self, key: str, i: int, epoch: Row) -> _OrderTerms:
        r = epoch["rules"]
        amount, scale = self.vp.amount, self.vp.S
        assumed = ("assumed",) if epoch["assumed"] else ()
        buys = ("fills", "buys", *assumed)
        if epoch["block_buy"]:
            buys += ("unverified_old_buy",)
        if not {"amount_tick", "min_amount", "min_cost"}.intersection(epoch["assumed"]):
            buys += ("observed_minimum_buy",)
        limits = _OrderTerms(
            key.partition(":")[0],
            amount(r["amount_tick"]),
            amount(r["min_amount"]),
            scale * amount(r["min_cost"]),
            amount(r["max_amount"]) if "max_amount" in r else None,
            scale * amount(r["max_cost"]) if "max_cost" in r else None,
            buys,
            ("fills", "sells", *assumed),
        )
        self.limits[key, i] = limits
        return limits

    def index(self, key: str, when: int) -> int:
        i = bisect_right(self.times[key], when) - 1
        require(i >= 0, f"missing trading terms for {key}")
        return i

    def ledger(self, meta: Any, cid: str = "", *, split: Row | None = None) -> RuleLedger:
        # Each fill ledger owns its own mutable dictionary of placement steps.
        meta.tick = meta.tick.copy()
        require(set(meta.tick) == self.times.keys(), "rules and price rosters differ")
        # The frozen verifier maintains FIFO layers for markets in this map.
        # An empty list opts into the accounting without inventing a trading halt.
        meta.halts = dict(getattr(meta, "halts", {}))
        caps = self.wick_sells.get(cid)
        for key in self.changing_steps if caps is None and split is None else meta.tick:
            meta.halts.setdefault(key, [])
        return RuleLedger(self, caps, split)


class RuleLedger:
    def __init__(
        self, terms: Terms, caps: set[tuple[int, str]] | None = None, split: Row | None = None
    ):
        self.terms = terms
        self.caps = caps
        self.split = split
        self.top_curve: str | None = None
        self.top_limit = 0
        if split is not None:
            require(
                caps is None
                and set(split) == {"buy_increment", "av_tenths", "venue_seats"}
                and all(type(v) is int for v in split.values())
                and split["buy_increment"] in (1, 5, 10)
                and split["av_tenths"] in (-1, 0, 1, 2)
                and split["venue_seats"] in (1, 20, 30),
                "invalid split grid policy",
            )
        self.buy_levels: dict[str, tuple[int, int, int, int, list[int] | None]] = {}
        # Accepted time, price, original size and remaining units for partially filled SELLs.
        self.resting: dict[str, tuple[int, int, int, int]] = {}
        self.retained: dict[str, list[Layer]] = {}
        self.forward: set[str] = set()
        self.counts: Counter[str] = Counter()
        self.by_venue: dict[str, Counter[str]] = defaultdict(Counter)
        self.partial_sells: Counter[str] = Counter()
        self.step_dust: dict[str, Layer] = {}

    def convert(self, meta: Any, cursor: int, when: int, book: Any = None) -> None:
        for i in range(cursor, len(meta.sequence)):
            at, key, event = meta.sequence[i]
            if at != when:
                break
            if event is not None:
                row = self.terms.versions[key][self.terms.index(key, when)]
                meta.tick[key] = self.terms.vp.amount(row["rules"]["amount_tick"])
                # The conversion consumes the complete old residue in the FIFO ledger.
                self.step_dust.pop(key, None)
                self.resting.pop(key, None)
                if event["new_units"] > event["old_units"]:
                    self.forward.add(key)
                elif self.split is not None and book.qty[key]:
                    self._split_conversion(book, key, event, meta.tick[key])

    def _split_conversion(self, book: Any, key: str, event: Row, unit: int) -> None:
        """Split the FIFO layer at the orderable boundary before a consolidation.

        The frozen ledger prorates consolidations exactly. A prior ladder sale
        can leave a pooled basis requiring a 24-place allocation instead.
        Both resulting layers still go through the frozen quantity and basis checks.
        """
        n, d = event["new_units"], event["old_units"]
        whole = book.qty[key] * n // (d * unit) * unit
        left, error = divmod(whole * d, n)
        require(not error, "unrepresentable consolidation boundary")
        layers = book.layers[key]
        if key in book.dust:
            layers.append(book.dust.pop(key))
        for i, (qty, cost) in enumerate(layers):
            if 0 < left < qty:
                sold = self.released_basis(key, cost, left, qty)
                layers[i : i + 1] = [(left, sold), (qty - left, cost - sold)]
                break
            left -= qty
            if not left:
                break

    def released_basis(self, key: str, cost: int, take: int, qty: int) -> int:
        """A split ladder or a forward conversion uses a 24-place cost floor."""
        if take == qty:
            return cost
        if not take:
            return 0
        if self.split is not None or key in self.forward:
            quantum: int = self.terms.vp.S // 10**24
            released = cost * take // (qty * quantum) * quantum
            require(released > 0, "released basis below allocation quantum")
            return released
        value, error = divmod(cost * take, qty)
        require(not error, "unrepresentable FIFO residue basis")
        return value

    def _order_quantity(
        self,
        book: Any,
        key: str,
        at: int,
        placed: int,
        price: int,
        sold: int,
        unit: int,
        minimum: int,
        notional: int,
        local: bool,
    ) -> int:
        """Check a wick fill at the accepted LIMIT. Only an existing tail may be subminimum."""
        if self.caps is None:
            raise ValueError("missing wick proof")
        dust, dust_basis = book.dust.get(key, (0, 0))
        tradable: int = book.qty[key] - dust
        remaining = tradable - tradable % unit
        original = remaining
        previous = self.resting.pop(key, None)
        if previous and placed == previous[0]:
            require((price, remaining) == (previous[1], previous[3]), "changed partial SELL")
            original = previous[2]
        elif local:
            # The complete accepted basket must satisfy TP after both fees.
            # A single FIFO slice may have a higher cost than the basket mean.
            tail = tradable - remaining
            basis = book.basis[key] - dust_basis
            if tail:
                for qty, cost in reversed(book.layers[key]):
                    take = min(tail, qty)
                    basis -= cost - self.released_basis(key, cost, qty - take, qty)
                    tail -= take
                    if not tail:
                        break
            require(
                not tail and original * price * 499 > basis * self.terms.vp.S * 501,
                "unprofitable local SELL basket",
            )
        expected = remaining
        if (at, key) in self.caps:
            self.caps.remove((at, key))
            minimum_lots = max(1, -(-minimum // unit), -(-notional // (price * unit)))
            expected = min(remaining, minimum_lots * unit)
            self.counts["wick_sells"] += 1
        require(sold == expected, "wrong wick or full SELL quantity")
        if sold < remaining:
            self.resting[key] = placed, price, original, remaining - sold
            self.counts["wick_partial_sells"] += 1
        return original

    def inventory(self, book: Any, phase: Row) -> dict[str, Layer]:
        """Prepare the old ledger's full-SELL check against the orderable FIFO quantity."""
        parked: dict[str, Layer] = {}
        for (key, buy, _, _), obs in zip(phase["fills"], phase["audit"], strict=True):
            if self.split is None and self.caps is None and key not in self.terms.changing_steps:
                continue
            prior_qty, prior_cost = book.dust.get(key, (0, 0))
            if buy:
                if key in self.step_dust:
                    qty, cost = self.step_dust.pop(key)
                    require(
                        not book.layers[key]
                        and book.qty[key] == prior_qty >= qty
                        and book.basis[key] == prior_cost >= cost,
                        "inconsistent BUY after step residue",
                    )
                    book.layers[key].append((qty, cost))
                    if prior_qty == qty:
                        require(prior_cost == cost, "step residue basis mismatch")
                        book.dust.pop(key)
                    else:
                        book.dust[key] = (prior_qty - qty, prior_cost - cost)
                    self.counts["step_residue_rebuys"] += 1
                    self.by_venue[key.split(":", 1)[0]]["step_residue_rebuys"] += 1
                continue

            unit = book.meta.tick[key]  # selected using the order's placement time
            tradable = book.qty[key] - prior_qty
            sold = int(obs[3]) * unit
            partial = key in self.resting
            if self.split is not None and obs[0] == "individual" and tradable - sold >= unit:
                # One filled order can release part of a basket. Allocate
                # against its current mean, excluding old conversion dust.
                basis = book.basis[key] - prior_cost
                require(
                    sum(q for q, _ in book.layers[key]) == tradable
                    and sum(c for _, c in book.layers[key]) == basis > 0,
                    "inconsistent split inventory",
                )
                book.layers[key] = [(tradable, basis)]
                partial = True
                self.counts["split_exits"] += 1
            require(
                sold > 0 and (0 <= tradable - sold < unit or partial),
                "wrong SELL quantity at placement",
            )
            left = sold
            remainder = basis = 0
            retained_layers = []
            for qty, cost in book.layers[key]:
                take = min(left, qty)
                left -= take
                retained = cost - self.released_basis(key, cost, take, qty)
                remainder += qty - take
                basis += retained
                if partial and qty > take:
                    retained_layers.append((qty - take, retained))
            require(
                left == 0
                and remainder == tradable - sold
                and bool(basis) == bool(remainder)
                and sum(c for _, c in book.layers[key]) == book.basis[key] - prior_cost,
                "inconsistent SELL inventory",
            )
            if partial:
                # Present just the sold FIFO prefix to the frozen full-SELL verifier.
                # Restore both live layers and any pre-existing conversion dust afterwards.
                self.retained[key] = retained_layers
                parked[key] = prior_qty, prior_cost
                book.qty[key] -= prior_qty + remainder
                book.basis[key] -= prior_cost + basis
                book.dust.pop(key, None)
                continue
            if remainder:
                self.step_dust[key] = (remainder, basis)
                self.partial_sells[key] += 1
                self.counts["partial_sells"] += 1
                self.by_venue[key.split(":", 1)[0]]["partial_sells"] += 1
            if prior_qty + remainder:
                # Old conversion dust is outside the SELL basket. If the two residues
                # together exceed a step, isolate the old lot for this fill only.
                if prior_qty + remainder >= unit:
                    parked[key] = (prior_qty, prior_cost)
                    book.qty[key] -= prior_qty
                    book.basis[key] -= prior_cost
                    prior_qty = prior_cost = 0
                book.dust[key] = (prior_qty + remainder, prior_cost + basis)
        return parked

    def split_fills(self, book: Any, phase: Row) -> Iterator[list[Any]]:
        """Let the original phase ledger settle each complete LIMIT separately.

        Several successive SELLs can cross on one tick. Restore the remaining
        basket before the next execution while preserving one phase spent check.
        """
        require(self.split is not None and phase["fills"], "missing split executions")
        last: dict[str, int] = {}
        for fill, obs in zip(phase["fills"], phase["audit"], strict=True):
            key, buy, px, _ = fill
            if not buy:
                price = self.terms.vp.amount(px)
                require(price > last.get(key, 0), "non-increasing SELL levels")
                last[key] = price
            parked = self.inventory(book, {"fills": [fill], "audit": [obs]})
            yield fill
            if parked:
                self.restore_dust(book, parked)

    def restore_dust(self, book: Any, parked: dict[str, Layer]) -> None:
        for key, (qty, cost) in parked.items():
            book.qty[key] += qty
            book.basis[key] += cost
            if qty:
                book.dust[key] = (book.qty[key], book.basis[key])
            if key in self.retained:
                layers = self.retained.pop(key)
                book.layers[key] = layers
                book.qty[key] += sum(q for q, _ in layers)
                book.basis[key] += sum(c for _, c in layers)

    def on_tick(self, price: int, rules: Row) -> bool:
        amount = self.terms.vp.amount
        step = amount(rules["price_tick"])
        if rules["price_mode"] == "significant":
            exponent = len(str(price)) - rules["price_digits"]
            step = max(step, 10 ** max(0, exponent))
        return price > 0 and price % step == 0

    def _buy_size(
        self, key: str, obs: list[Any], qty: int, price: int, limits: _OrderTerms
    ) -> None:
        assert self.split is not None
        step, nominal, level = obs[11:14]
        increment = self.split["buy_increment"]
        require(
            type(step) is int
            and max(3, increment) <= step <= 50
            and step % increment == 0
            and type(level) is int
            and 1 <= level <= 30
            and isinstance(nominal, str)
            and obs[0] == "grid",
            "invalid split BUY level",
        )
        basis = None
        if self.top_curve is not None:
            from scripts.mr_path_design import top_step

            basis = obs[14]
            require(isinstance(basis, list) and len(basis) == 5, "missing BUY top basis")
            q, lo, hi, below, above = basis
            require(
                step == top_step(self.top_curve, q, lo, hi, below, above)
                and below + above < self.top_limit,
                "incorrect BUY top step or basis",
            )
        first = self.terms.vp.amount(nominal) * self.terms.vp.S
        require(first > 0, "missing first BUY cost")
        unit = limits.unit
        minimum = max(1, -(-limits.minimum // unit), -(-limits.notional // (price * unit)))
        if level == 1:
            require(first == price * minimum * unit, "first BUY must be minimum size")
        posted = obs[10]
        previous = self.buy_levels.get(key)
        if previous and previous[0] == posted:
            require(
                previous[1:3] == (step, first) and previous[3] < level and previous[4] == basis,
                "inconsistent BUY ladder",
            )
        self.buy_levels[key] = (posted, step, first, level, basis)
        av = self.split["av_tenths"]
        if av >= 0:
            numerator = first * (1000 + av * step) ** (level - 1)
            denominator = price * unit * 1000 ** (level - 1)
            minimum = max(minimum, -(-numerator // denominator))
        require(qty == unit * minimum, "incorrect split BUY size")

    def check(self, meta: Any, phase: Row, book: Any = None) -> None:
        terms = self.terms
        amount, scale = terms.vp.amount, terms.vp.S
        at = phase["at"]
        for (key, buy, px, _), obs in zip(phase["fills"], phase["audit"], strict=True):
            size = 11
            if self.split is not None and buy:
                size = 15 if self.top_curve is not None else 14
            require(len(obs) == size and type(obs[10]) is int, "missing order acceptance time")
            kind, mark, tick, lots, _, _, posted, previous, reserve, count, placed = obs[:11]
            require(meta.start <= placed <= at, "placement outside replay")
            i, j = terms.index(key, placed), terms.index(key, at)
            history = terms.versions[key]
            epoch = history[i]
            r = epoch["rules"]
            limits = terms.limits.get((key, i))
            if limits is None:
                limits = terms.order_terms(key, i, epoch)
            price, unit = amount(px), limits.unit
            qty = int(lots) * unit
            gross = price * qty
            require(unit == amount(tick) and qty > 0 and self.on_tick(price, r), "order step")
            for n in range(i + 1, j + 1):
                change = history[n]
                require(
                    not change["cancel"]
                    and (not change.get("cancel_off_tick") or self.on_tick(price, change["rules"])),
                    "fill after mandatory cancellation",
                )
                if buy:
                    require(not (terms.policy == "B2" and change["block_buy"]), "blocked order")
            minimum, notional = limits.minimum, limits.notional
            if self.caps is not None:
                if buy:
                    self.resting.pop(key, None)
                else:
                    qty = self._order_quantity(
                        book,
                        key,
                        at,
                        placed,
                        price,
                        qty,
                        unit,
                        minimum,
                        notional,
                        kind == "individual",
                    )
                    gross = price * qty
            require(qty >= minimum and gross >= notional, "below exchange minimum")
            if limits.max_amount is not None:
                require(qty <= limits.max_amount, "above max_amount")
            if limits.max_cost is not None:
                require(gross <= limits.max_cost, "above max_cost")
            quote = amount(mark) * scale
            order = price * unit
            if buy:
                if self.split is not None:
                    self._buy_size(key, obs, qty, price, limits)
                else:
                    require(
                        qty == unit or qty - unit < minimum or price * (qty - unit) < notional,
                        "not the smallest BUY",
                    )
                require(not (terms.policy == "B2" and epoch["block_buy"]), "old-unit BUY")
                if kind == "seed":
                    require(placed == at and posted == -1 and quote <= order, "invalid seed")
                else:
                    require(
                        kind == "grid"
                        and placed == posted < at
                        and quote < order
                        and amount(previous) * scale > order
                        and count >= 1
                        and amount(reserve) * scale >= gross,
                        "unfunded or uncrossed grid",
                    )
            else:
                require(
                    kind in {"venue", "global", "reduced", "individual", "delisting"}
                    and placed < at
                    and quote > order,
                    "invalid SELL",
                )
            meta.tick[key] = unit
            stats = self.by_venue[limits.venue]
            for key_name in limits.buy_counts if buy else limits.sell_counts:
                self.counts[key_name] += 1
                stats[key_name] += 1
            if j != i:
                self.counts["changed_before_fill"] += 1
                stats["changed_before_fill"] += 1

    def finish(self, row: Row) -> Row:
        require(not self.caps and not self.retained, "unmatched wick SELL evidence")
        require(
            self.counts["buys"] == row["buy_count"] and self.counts["sells"] == row["sell_count"],
            "market-rules fill counts",
        )
        return dict(
            self.counts,
            policy=self.terms.policy,
            venues=dict(self.by_venue),
            partial_sells=self.counts["partial_sells"],
            partial_sells_by_pair=dict(self.partial_sells),
            step_residue_rebuys=self.counts["step_residue_rebuys"],
        )


def verify(
    folder: Path,
    *,
    wick_sells: dict[str, set[tuple[int, str]]] | None = None,
) -> list[Row]:
    return delist_audit.verify(folder, terms=verified_terms(folder, wick_sells))


def verified_terms(
    folder: Path, wick_sells: dict[str, set[tuple[int, str]]] | None, *, frame: Row | None = None
) -> Terms:
    plan = json.loads((folder / "plan.json").read_bytes())
    summary = json.loads((folder / "engine/summary.json").read_bytes())
    scenario = plan["market_rules_v1"]
    calendar = json.loads(
        verified(folder.parent.parent / "calendar.json", scenario["sha256"]).read_bytes()
    )
    require(
        plan["schema"] == "grid-research-sweep-plan-v2"
        and calendar["events"] == scenario["events"]
        and summary["market_rules_v1"]
        == dict(
            sha256=scenario["sha256"], policy=scenario["policy"], count=len(scenario["events"])
        ),
        "market calendar differs from pilot",
    )
    # Old plan templates may request the removed cap. Only old engine results
    # actually report it. A parallel worker owns one already verified frame.
    requested = {
        c["id"] for c in plan["configurations"] if c.get("mr_v1", {}).get("wick_minimum") is True
    }
    capped: set[str] = set()
    if requested:
        frames = (frame,) if frame is not None else engine_results(folder / "engine", summary)
        capped = {r["id"] for r in frames if r.get("mr_v1", {}).get("wick_minimum") is True}
    require(set(wick_sells or {}) == capped <= requested, "missing or unexpected wick audit")
    return Terms(scenario, import_module("verify_packets"), wick_sells)
