"""Independent check of pending aggregate LIMIT sales from raw minute observations."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from fractions import Fraction as F
from typing import Any

import numpy as np

from scripts.research_accounting_output import require
from scripts.research_sweep_reference import price_round
from scripts.tp_adaptive_panel import VENUES

Row = dict[str, Any]
MINUTE = 60_000


@dataclass(slots=True)
class Wait:
    symbol: str
    first: int
    end: int
    cost: F
    filled: bool
    takeover: bool
    replacements: int = 0
    missing: int = 0
    minimum: int = 0
    maximum: int = 0
    no_cross: int = 0
    minimum_bound: bool = False
    maximum_bound: bool = False
    last_limit: F = F()
    last_observation: int = 0

    @property
    def pending_reason(self) -> str:
        if self.end - self.last_observation > MINUTE:
            return "missing"
        if self.maximum_bound:
            return "maximum"
        return "minimum" if self.minimum_bound else "no_cross"

    def verify(
        self,
        bars: np.memmap[Any, Any],
        rules: Row,
        phases: tuple[int, ...],
        qty: F,
        start: int,
        stop: int,
        price: F | None,
        *,
        defer_start: bool = False,
        allow_missing_takeover: bool = False,
    ) -> None:
        """Verify a single owner's leg, including the old order at takeover."""
        terminal = not self.filled and stop == self.end
        first, last = start // MINUTE * MINUTE, stop // MINUTE * MINUTE
        require(
            start < stop
            and qty > 0
            and qty >= F(rules["min_amount"])
            and start % MINUTE in (0, 1000, 2000, 3000)
            and stop % MINUTE in ((0,) if terminal else (0, 1000, 2000, 3000)),
            "invalid TP sale interval or lot",
        )
        floor = F(rules["min_cost"]) / qty
        minimum = price_round(floor, rules, True) if floor else F()
        maximum = F(rules["max_cost"]) / qty if "max_cost" in rules else None
        if maximum is not None and price is not None:
            require(price <= maximum, "SELL exceeds max_cost")
        lo, hi = bars["ms"].searchsorted([first, last])
        if lo == len(bars) or bars["ms"][lo] != first:
            require(defer_start and lo > 0, "missing TP minute")
            # The global signal cancels any earlier SELL. Only a fresh open can
            # post its successor. Include the absent signal minute exactly once.
            posted = int(bars["ms"][lo]) if lo < len(bars) else self.end
            self.missing += (min(posted, last) - first) // MINUTE
            if posted >= stop:
                require(terminal, "global SELL before or at first fresh quote")
                self.last_limit = F()
                self.minimum_bound = False
                self.maximum_bound = False
                self.last_observation = int(bars["ms"][lo - 1])
                return
            first = start = posted
        opening = bars["p"][lo]
        phase = (start - first) // 1000

        def post(mark: F, at: int, review: bool) -> None:
            rounded = price_round(mark, rules, True)
            limit = max(rounded, minimum)
            self.maximum_bound = maximum is not None and limit > maximum
            self.minimum_bound = not self.maximum_bound and rounded < minimum
            if self.maximum_bound:
                self.last_limit = F()
            else:
                if review and self.last_limit and limit != self.last_limit:
                    self.replacements += 1
                self.last_limit = limit
            self.last_observation = at

        post(F(float(opening[phases[phase]])), first, False)

        def point(mark: F, at: int) -> None:
            if price is not None and at == stop:
                require(
                    mark > self.last_limit == price > 0,
                    f"incorrect minute SELL price or crossing {self.symbol} {at}",
                )
                return
            require(
                not self.last_limit or mark <= self.last_limit,
                f"missed minute SELL {self.symbol} {at}",
            )
            if at % MINUTE == 0:
                post(mark, at, True)

        # A quote cannot execute the order it just created.
        for j in range(phase + 1, 4):
            at = first + j * 1000
            if at <= stop:
                point(F(float(opening[phases[j]])), at)
        if first == last:
            return

        # Count complete minutes strictly between the signal and sale, takeover or EOF.
        self.missing += (last - first) // MINUTE - 1 - int(hi - lo - 1)
        for offset in range(lo + 1, hi, 4096):
            block = bars[offset : min(offset + 4096, hi)]
            # No order exists until a whole, tick-rounded sale fits the maximum.
            if (
                not self.last_limit
                and maximum is not None
                and (minimum > maximum or F(float(block["p"][:, 0].min())) > maximum)
            ):
                self.maximum += len(block)
                self.last_observation = int(block["ms"][-1])
                continue
            # A notional floor can bind for months. Prove the whole block using exact
            # extrema, avoiding a Fraction conversion per quote during long waits.
            if (
                minimum
                and F(float(block["p"][:, 1].max())) <= minimum
                and price_round(F(float(block["p"][:, 0].max())), rules, True) < minimum
            ):
                self.replacements += int(bool(self.last_limit) and self.last_limit != minimum)
                self.last_limit = minimum
                self.maximum_bound = False
                self.minimum_bound = True
                self.minimum += len(block)
                self.last_observation = int(block["ms"][-1])
                continue
            for bar in block:
                at = int(bar["ms"])
                point(F(float(bar["p"][0])), at)
                # After the opening review, the same SELL applies to H, L and C.
                require(
                    not self.last_limit or F(float(bar["p"][1])) <= self.last_limit,
                    f"missed SELL in {self.symbol} {at}",
                )
                self.minimum += int(self.minimum_bound)
                self.maximum += int(self.maximum_bound)
                self.no_cross += int(not self.minimum_bound and not self.maximum_bound)
        if not terminal:
            if allow_missing_takeover and (hi == len(bars) or bars["ms"][hi] != last):
                # The venue leg has been checked through the last actual price.
                # A global takeover can cancel it inside a gap without a fill.
                require(price is None and stop < self.end, "SELL during a quote gap")
                return
            require(hi < len(bars) and bars["ms"][hi] == last, "missing SELL or takeover minute")
            for j in range((stop - last) // 1000 + 1):
                point(F(float(bars["p"][hi, phases[j]])), last + j * 1000)


def _stats(waits: list[Wait]) -> Row:
    costs = {
        closed: sum((w.cost for w in waits if w.filled == closed), F()) for closed in (True, False)
    }
    times = {
        closed: sum((w.cost * (w.end - w.first) for w in waits if w.filled == closed), F())
        for closed in (True, False)
    }
    elapsed = sorted(w.end - w.first for w in waits if w.filled)
    pending = [
        dict(
            symbol=w.symbol,
            first_ms=w.first,
            wait_ms=w.end - w.first,
            cost=str(w.cost),
            last_limit=str(w.last_limit) if w.last_limit else None,
            last_observed_minute=w.last_observation,
            minimum_bound=w.minimum_bound,
            reason=w.pending_reason,
            **(
                dict(maximum_minutes=w.maximum, maximum_bound=w.maximum_bound)
                if w.maximum or w.maximum_bound
                else {}
            ),
            minimum_minutes=w.minimum,
            missing_minutes=w.missing,
            no_cross_minutes=w.no_cross,
        )
        for w in waits
        if not w.filled
    ]
    result = dict(
        filled_positions=len(elapsed),
        open_positions=len(pending),
        filled_cost=str(costs[True]),
        open_cost=str(costs[False]),
        filled_cost_ms=str(times[True]),
        open_cost_ms=str(times[False]),
        periodic_replacements=sum(w.replacements for w in waits),
        takeovers=sum(w.takeover for w in waits),
        minimum_minutes=sum(w.minimum for w in waits),
        missing_minutes=sum(w.missing for w in waits),
        no_cross_minutes=sum(w.no_cross for w in waits),
        mean_minutes=str(sum(times.values()) / sum(costs.values()) / MINUTE) if waits else None,
        closed_mean_minutes=str(times[True] / costs[True] / MINUTE) if elapsed else None,
        pending=pending,
    )
    if any(w.maximum or w.maximum_bound for w in waits):
        result["maximum_minutes"] = sum(w.maximum for w in waits)
    for name, quantile in (("p50", 50), ("p95", 95), ("max", 100)):
        result[name + "_minutes"] = (
            str(F(elapsed[(len(elapsed) * quantile - 1) // 100], MINUTE)) if elapsed else None
        )
    for label, duration in (("1m", 1), ("1h", 60), ("24h", 1440)):
        filled = sum(ms <= duration * MINUTE for ms in elapsed)
        result[f"within_{label}_pct"] = str(F(100 * filled, len(waits))) if waits else None
    return result


class MinuteAudit:
    """Each position belongs to one venue, regardless of global takeover."""

    def __init__(self, release_venue: bool, *, allow_missing_global: bool = False) -> None:
        self.release_venue = release_venue
        self.allow_missing_global = allow_missing_global
        self.signals: dict[str, list[int]] = {}
        self.global_signals: set[str] = set()
        self.by_venue: dict[str, list[Wait]] = defaultdict(list)
        self.other_buys = {v: [0, 0] for v in VENUES}

    def observe_buy(self, symbol: str, pending: set[str], global_pending: set[str]) -> None:
        """A pending exit survives this entire phase on the same venue."""
        require(symbol not in self.signals, "BUY on a pair awaiting TP SELL")
        if pending:
            global_tp = not pending.isdisjoint(global_pending)
            require(self.release_venue or global_tp, "BUY before venue exit completed")
            self.other_buys[symbol.partition(":")[0]][int(global_tp)] += 1

    def start(self, symbol: str, at: int, global_tp: bool) -> None:
        seq = self.signals.setdefault(symbol, [])
        require(
            not seq or (global_tp and symbol not in self.global_signals and seq[0] < at),
            "duplicate exit",
        )
        if global_tp:
            self.global_signals.add(symbol)
        seq.append(at)

    def check(
        self,
        symbol: str,
        bars: np.memmap[Any, Any],
        rules: Row,
        phases: tuple[int, ...],
        qty: F,
        basis: F,
        at: int,
        price: F | None,
    ) -> None:
        seq = self.signals.pop(symbol)
        defer = self.allow_missing_global and symbol in self.global_signals
        self.global_signals.discard(symbol)
        wait = Wait(symbol, seq[0], at, basis, price is not None, len(seq) > 1)
        if wait.takeover:
            wait.verify(
                bars, rules, phases, qty, seq[0], seq[1], None, allow_missing_takeover=defer
            )
        wait.verify(bars, rules, phases, qty, seq[-1], at, price, defer_start=defer)
        self.by_venue[symbol.partition(":")[0]].append(wait)

    def summary(self) -> Row:
        require(not self.signals, "unchecked pending SELL")
        result = {v: _stats(self.by_venue[v]) for v in VENUES}
        result["total"] = _stats([w for rows in self.by_venue.values() for w in rows])
        for i, name in enumerate(("buys_during_venue_exit", "buys_during_global_exit")):
            for v in VENUES:
                result[v][name] = self.other_buys[v][i]
            result["total"][name] = sum(result[v][name] for v in VENUES)
        return result

    def reconcile(self, reported: Row) -> None:
        require(set(reported["venues"]) == set(VENUES), "wrong wait venues")
        for venue, data in self.summary().items():
            reference = reported["total"] if venue == "total" else reported["venues"][venue]
            for key in (
                "filled_cost",
                "open_cost",
                "filled_cost_ms",
                "open_cost_ms",
                "filled_positions",
                "open_positions",
                "periodic_replacements",
            ):
                require(F(data[key]) == F(reference[key]), f"TP wait mismatch on {venue} {key}")
