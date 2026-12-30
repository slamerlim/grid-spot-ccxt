"""Audit matched spot settings using native phases, OHLC and archived controls."""

from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from copy import copy
from dataclasses import dataclass, field
from datetime import UTC, datetime
from fractions import Fraction as F
from functools import lru_cache
from heapq import heappop, heappush
from pathlib import Path
from typing import Any

import numpy as np

from scripts import research_sweep as run
from scripts.portfolio_funding_tapes import UNIT, units
from scripts.research_accounting_output import require
from scripts.research_sweep_reference import (
    Position,
    price_phases,
    price_round,
    rounded,
)
from scripts.results_accounting import DAY, METRICS
from scripts.results_viewer_jobs import _raw_frames
from scripts.run_global_tp_release import ORDERS, read_binary, save_binary
from scripts.run_stability import ADD_POLICIES, B_WIDTHS, ladder_design
from scripts.stability_archive import DATES, SOURCE_DAYS, extremes, underwater
from scripts.stability_archive import day as _date
from scripts.stability_minute_audit import MinuteAudit
from scripts.top_cadence_report import atomic_text
from scripts.tp_adaptive_panel import VENUES

Row = dict[str, Any]
SCOPES = ("total", *VENUES)
TP_POLICIES = ("fresh", "venue", "portfolio", "zero")
TP_LEVELS = {"base": (F(3), F(2)), "venue2": (F(2), F(2)), "global3": (F(3), F(3))}
EXIT_CYCLES = ("wait", "restart")
ROOT = Path("/opt/grid-runs")
A = "s10-t14-e10-g04+ps-k16-protected-fixed-venue-seats-d50-a30-cancel-ranktp0-ranked-r120"
BC = "cross-a05ba6afe91bee4de2ed47f3"
A_SHA = "3925c180a82349a23681a4ebc343ae896cf99f7313adae964175f27e3f35c00d"
BC_SHA = "ac07926c5b09556c078cbbbd5689068c8184030fb36fbfdec44cf1040e0d084d"


def _controls(rows: list[Row], a: Row, bc: Row) -> None:
    seen = set()
    for r in rows:
        family, o = r["family"], r["order"]
        if family not in ("A", "BC12") or not r["seats"] or r["delay"] or r["months"] != 24:
            continue
        if family == "A":
            s = a["scores"][A]["orders"][o]
            monthly = a["monthly"][A][o]
            require(
                r["cids"] == [A]
                and r["weights"] == [1]
                and r["trade_hash"] == a["evidence"][A][o]["trade_hash"]
                and list(map(F, r["monthly_rp"])) == [F(m["rp"]) for m in monthly],
                "A fill hash or monthly RP changed",
            )
            for i, v in enumerate(VENUES):
                t = r["venues"][v]
                require(
                    t["buy_months"] == [m["buys"][i] for m in monthly]
                    and t["sell_months"] == [m["sells"][i] for m in monthly]
                    and t["sell_days"] == s["venue_days"][v]["sell_days"],
                    "A venue execution changed",
                )
            peaks = [m["peak"] for m in monthly]
            peak, holding = s["peak"], s["holding"]
        else:
            old = bc["orders"][o]
            s = old["summary"]
            require(
                r["weights"] == [1, 2]
                and [r["cids"][0], "2*" + r["cids"][1]] == bc["books"]
                and F(r["peak_sum"]) == F(s["venue_funding"]),
                "B+2C composition or funding changed",
            )
            for v, prev in s["venues"].items():
                t = r["venues"][v]
                require(
                    (t["buy"], t["sell"], t["active"], t["days"], t["sell_days"])
                    == (
                        prev["buys"],
                        prev["sells"],
                        prev["active_months"],
                        prev["observed_days"],
                        prev["sell_days"],
                    ),
                    "B+2C venue execution changed",
                )
            peaks = old["peaks"][-1]
            peak, holding = s["pooled_peak"], s["holding_days"]
        require(
            (family, o) not in seen
            and F(r["rp"]) == F(s["rp"])
            and F(r["peak"]) == F(peak)
            and list(map(F, r["monthly_peak"])) == list(map(F, peaks))
            and F(r["exact_holding"]) == F(holding)
            and (r["active"], r["available"]) == (s["active"], s["possible"]),
            f"control differs from archive for {family} {o}",
        )
        seen.add((family, o))
    require(seen == {(k, o) for k in ("A", "BC12") for o in ORDERS}, "missing control")


@lru_cache(maxsize=48)
def _minutes(path: str, n: int) -> np.memmap[Any, Any]:
    """Bound the working set even if the ranking rotates across thousands of pairs."""
    return np.memmap(path, mode="r", shape=n, dtype=[("ms", "<i8"), ("p", "<f4", 4)])


@lru_cache(maxsize=32768)
def _lookup(path: str, n: int, minute: int) -> tuple[int, tuple[float, ...]]:
    bars = _minutes(path, n)
    i = int(bars["ms"].searchsorted(minute))
    require(i < n, f"missing minute {path} {minute}")
    return int(bars["ms"][i]), tuple(map(float, bars["p"][i]))


def _bar(path: str, n: int, minute: int) -> tuple[float, ...]:
    stamp, bar = _lookup(path, n, minute)
    require(stamp == minute, f"fill in missing minute {path} {minute}")
    return bar


def _first_crossing(
    source: Row,
    phases: tuple[int, ...],
    posted: int,
    at: int,
    limit: F,
    *,
    sell: bool = False,
) -> bool:
    """Check only real observations strictly between acceptance and execution."""
    path, n = source["path"], source["records"]
    first, last = posted - posted % 60000, at - at % 60000
    lo, hi = posted % 60000 // 1000 + 1, at % 60000 // 1000
    if first == last:
        prices = _bar(path, n, first)
        return all(F(prices[p]) <= limit if sell else F(prices[p]) >= limit for p in phases[lo:hi])
    opening, closing = _bar(path, n, first), _bar(path, n, last)
    partial = [opening[p] for p in phases[lo:]] + [closing[p] for p in phases[:hi]]
    if partial and (F(max(partial)) > limit if sell else F(min(partial)) < limit):
        return False
    if first + 60000 < last:
        bars = _minutes(path, n)
        a, b = bars["ms"].searchsorted([first + 60000, last])
        if b > a and (
            F(float(bars["p"][a:b, 1].max())) > limit
            if sell
            else F(float(bars["p"][a:b, 2].min())) < limit
        ):
            return False
    return True


def _earlier_skip(
    source: Row, phases: tuple[int, ...], start: int, end: int, limit: F, skipped: F
) -> bool:
    """A cancelled placement may have advanced the grid before the last admission."""
    if start >= end:
        return False
    bars = _minutes(source["path"], source["records"])
    lo, hi = bars["ms"].searchsorted([start - start % 60000, end])
    # Window ends at a rank review (whole minute). A quote must be strictly
    # above the retained level and at or below the last level passed over.
    for bar in bars[lo:hi]:
        stamp = int(bar["ms"])
        if stamp >= end:
            break
        for j, phase in enumerate(phases):
            if start <= stamp + j * 1000 < end and limit < F(float(bar["p"][phase])) <= skipped:
                return True
    return False


def _scope_limit(
    source: Row,
    phases: tuple[int, ...],
    signal: int,
    at: int,
    qty: F,
    *,
    stale_zero: bool = False,
    review_hourly_once: bool = True,
) -> F:
    """Old order has priority at the first observation on or after the one-hour review."""
    path, n = source["path"], source["records"]
    minute = signal - signal % 60000
    stamp, bar = _lookup(path, n, minute)
    require(stamp == minute or stale_zero, "scope SELL signalled in missing minute")
    # A missing candle cancels any inherited SELL. O of the next *observed*
    # minute posts a new order. The one-hour review starts with that order.
    posted = signal if stamp == minute else stamp
    require(posted < at, "scope SELL cannot fill at its first fresh quote")
    minute, phase = stamp, (posted - stamp) // 1000
    mark = bar[phases[phase]]
    if review_hourly_once and at > posted + 3600000:
        stamp, bar = _lookup(path, n, minute + 3600000)
        review = stamp + (phase * 1000 if stamp == minute + 3600000 else 0)
        if review < at:
            mark = bar[phases[(review - stamp) // 1000]]
    rules = source["rules"]
    return price_round(max(F(mark), F(rules["min_cost"]) / qty), rules, True)


def _minimum_review(
    source: Row, phases: tuple[int, ...], signal: int, end: int, qty: F
) -> tuple[int, int] | None:
    """Return (review, posting) only when the lot minimum raises the reviewed SELL."""
    rules = source["rules"]
    floor = F(rules["min_cost"]) / qty
    if not floor or signal + 3600000 >= end:
        return None
    bars = _minutes(source["path"], source["records"])

    def first(due: int) -> int:
        minute = due - due % 60000
        i = int(bars["ms"].searchsorted(minute))
        return max(due, int(bars["ms"][i])) if i < len(bars) else end

    posted = first(signal)
    review = first(posted + 3600000)
    if review >= end:
        return None
    minute = review - review % 60000
    bar = _bar(source["path"], source["records"], minute)
    mark = F(bar[phases[(review - minute) // 1000]])
    if price_round(max(mark, floor), rules, True) <= price_round(mark, rules, True):
        return None
    return review, posted


def _minimum_buy(rules: Row, price: F) -> F:
    step = F(rules["amount_tick"])
    return rounded(max(step, F(rules["min_amount"]), F(rules["min_cost"]) / price), step, True)


def _next_buy(ladder: Position, previous: F) -> None:
    ladder.next_buy(previous)
    if "max_cost" in ladder.rules:
        cap = F(ladder.rules["max_cost"])
        while ladder.buy and ladder.buy * _minimum_buy(ladder.rules, ladder.buy) > cap:
            # A lower price can fit even when the rounded lot on this level cannot.
            ladder.next_buy(ladder.buy)


def _observe(
    source: Row,
    at: int,
    phases: tuple[int, ...],
    buy: bool,
    added: bool,
    price: F,
    qty: F,
) -> F:
    minute = at - at % 60000
    mark = F(_bar(source["path"], source["records"], minute)[phases[(at - minute) // 1000]])
    rules = source["rules"]
    require(
        price == price_round(price, rules) and mark > 0,
        "off-tick execution or invalid quote",
    )
    if "max_cost" in rules:
        require(
            qty * price <= F(rules["max_cost"]),
            f"{'BUY' if buy else 'SELL'} exceeds max_cost",
        )
    if buy:
        require(qty == _minimum_buy(rules, price), "BUY differs from minimum lot")
        require(
            price > mark or (not added and price == price_round(mark, rules, True)),
            "BUY without strict crossing or a legal seed",
        )
    else:
        require(price < mark, "SELL without strict crossing")
    return mark


@dataclass(slots=True)
class _Day:
    buys: int = 0
    sells: int = 0
    purchased: F = F()
    released: F = F()
    rp: F = F()
    multi: int = 0
    signals: int = 0
    shared_sells: int = 0


@dataclass(slots=True)
class _Cycle:
    """RP restarts on the last original exit. Inventory bought meanwhile carries over."""

    spent: F = F()
    peak: F = F()
    rp: F = F()
    pending: set[str] = field(default_factory=set)
    rearmed: int = -1

    def rearm(self, at: int) -> None:
        self.peak = self.spent
        self.rp = F()
        self.rearmed = at


class _Book:
    """Reconstruct open and closed principal-time using exchange lots, including remnants."""

    def __init__(
        self,
        end: int,
        inspect: set[int],
        delay: bool = False,
        buy_policy: str | None = None,
        freshness: str | None = None,
        tp_level: str | None = None,
        exit_cycle: str | None = None,
        *,
        prepost: bool = False,
    ) -> None:
        require(
            (buy_policy == "skip" and not delay)
            if prepost
            else buy_policy in (None, "wait", "skip"),
            "invalid BUY placement policy",
        )
        self.prepost = prepost
        self.end = end
        self.inspect = inspect
        self.delay = delay
        self.buy_policy = buy_policy
        require(freshness is None or freshness in TP_POLICIES, "invalid TP freshness policy")
        self.freshness = freshness
        self.tp_level = tp_level
        self.exit_cycle = exit_cycle
        self.reviews: list[tuple[int, str, int, int]] = []
        self.detached: dict[str, int] = {}
        self.detachments: list[list[Any]] = []
        self.reported: list[list[Any]] | None = None
        self.deferred = 0
        self.wait_until: dict[str, int] = {}
        self.free_high: dict[int, F] = defaultdict(F)
        self.free_close: dict[int, F] = defaultdict(F)
        self.placements = 0
        self.earlier_skips = 0
        self.last_fill: dict[str, int] = {}
        self.followers: dict[str, tuple[int, int]] = {}
        self.last_buy: dict[str, int] = {}
        self.position_buys: dict[str, int] = {}
        self.last = -1
        self.spent = F()
        self.days: dict[tuple[str, int], _Day] = defaultdict(_Day)
        self.open: dict[str, tuple[F, F, F, int]] = {}
        self.closed_ms: dict[str, F] = defaultdict(F)
        self.signals: dict[str, int] = {}
        self.checks: dict[int, Row] = {}
        self.sell_by_type: dict[str, int] = defaultdict(int)
        self.strategy: Row = {}
        self.keep_venue_limit = False
        self.minute: MinuteAudit | None = None
        self.independent = False
        self.original_limits: dict[str, int] = {}
        self.ladders: dict[str, Position] = {}
        self.confirmed = 0
        self.reentries = 0
        self.cycles = {v: _Cycle() for v in SCOPES}

    def _zero_at_tp(self, global_tp: bool) -> bool:
        return self.freshness in ("zero", "portfolio" if global_tp else "venue")

    def _deferred_mark(self, symbol: str, src: Row, qty: F, t: int) -> F:
        """Audit the actual free balance while its proceeds are zero for the TP alone."""
        bars = _minutes(src["path"], src["records"])
        minute = t - t % 60000
        i = int(bars["ms"].searchsorted(minute))
        if i < len(bars) and bars["ms"][i] == minute:
            return F()
        require(i > 0, "position without a prior observation")
        carried = qty * F(float(bars["p"][i - 1, 3]))
        require(carried > 0, "invalid carried mark")
        deadline = min(int(bars["ms"][i]), self.end) if i < len(bars) else self.end
        # A global takeover during the same gap cannot free the same coins twice.
        if self.wait_until.get(symbol, -1) <= t:
            self.deferred += 1
            self.wait_until[symbol] = deadline
            for day in range(t - t % DAY, deadline - deadline % DAY, DAY):
                self.free_close[day] += carried
        return carried

    def _verify_signal(self, v: str, t: int, sources: Row, phases: tuple[int, ...]) -> None:
        scope = self.cycles[v]
        global_tp = v == "total"
        target = F(self.strategy["global_tp_pct" if global_tp else "exchange_tp_pct"])
        require(
            (self.independent or not scope.pending) and scope.peak > 0,
            "repeat TP or unfunded cycle",
        )
        require(not self.exit_cycle or t > scope.rearmed, "TP before exit cycle reset")
        if self.prepost and self.independent and self.freshness == "portfolio":
            require(
                scope.spent > 0 or self.strategy.get("empty_reset_control_v1") is True,
                "TP without an eligible position",
            )
        value = carried = F()
        for symbol, (_, qty, _, _) in self.open.items():
            if symbol in self.detached or (self.independent and symbol in scope.pending):
                continue
            venue = symbol.partition(":")[0]
            if global_tp or v == venue:
                src = sources[symbol]
                stale = (
                    self._deferred_mark(symbol, src, qty, t) if self._zero_at_tp(global_tp) else F()
                )
                if stale:
                    carried += stale
                else:
                    bar = _bar(src["path"], src["records"], t - t % 60000)
                    value += qty * F(bar[phases[t % 60000 // 1000]])
                scope.pending.add(symbol)
                if self.minute is not None:
                    self.minute.start(symbol, t, global_tp)
                if self.keep_venue_limit:
                    # The original 15-minute study keeps the existing venue
                    # limit on global takeover. Ownership still transfers.
                    self.original_limits.setdefault(symbol, t)
                if global_tp:
                    self.cycles[venue].pending.add(symbol)
                    if self.exit_cycle == "restart":
                        review = _minimum_review(src, phases, t, self.end, qty)
                        if review:
                            heappush(self.reviews, (review[0], symbol, t, review[1]))
        liquidation = scope.rp + (499 * value - 501 * scope.spent) / 500
        require(100 * liquidation >= target * scope.peak, f"premature {v} TP at {t}")
        if carried:
            day = t - t % DAY
            self.free_high[day] = max(self.free_high[day], carried)
        for s in SCOPES if global_tp else (v,):
            if self.independent:
                # The old orders keep their coins and original cost in the actual book.
                # Only fills belonging to the fresh cycle can fund the next signal.
                self.cycles[s].spent = F()
                self.cycles[s].rearm(t)
            elif not self.cycles[s].pending:
                self.cycles[s].rearm(t)

    def _settle_reviews(self, until: int, sources: Row, phases: tuple[int, ...]) -> None:
        """A review can fall between two fills. Retire only an unsold global original."""
        total = self.cycles["total"]
        while self.reviews and self.reviews[0][0] <= until:
            at, symbol, signal, posted = heappop(self.reviews)
            if self.signals.get("total") != signal or symbol not in total.pending:
                continue
            src = sources[symbol]
            basis, qty, _, _ = self.open[symbol]
            limit = _scope_limit(src, phases, signal, at, qty, stale_zero=True)
            require(
                _first_crossing(src, phases, posted, at, limit, sell=True),
                "missed global SELL crossing before detachment",
            )
            self.detached[symbol] = signal
            self.detachments.append([symbol, at])
            venue = self.cycles[symbol.partition(":")[0]]
            for cycle in (total, venue):
                require(
                    symbol in cycle.pending and cycle.spent >= basis,
                    "unowned detachment",
                )
                cycle.pending.remove(symbol)
                cycle.spent -= basis
                if not cycle.pending:
                    cycle.rearm(at)

    def finish(self, sources: Row, phases: tuple[int, ...]) -> None:
        if self.independent:
            venue_pending = set().union(*(self.cycles[v].pending for v in VENUES))
            require(
                self.minute is not None
                and venue_pending == set(self.minute.signals)
                and self.cycles["total"].pending <= venue_pending <= self.open.keys(),
                "inconsistent old TP ownership",
            )
            for name, cycle in self.cycles.items():
                active = sum(
                    (
                        lot[0]
                        for sym, lot in self.open.items()
                        if (name == "total" or sym.partition(":")[0] == name)
                        and sym not in cycle.pending
                    ),
                    F(),
                )
                require(active == cycle.spent, "old TP included in active cycle cost")
        if self.minute is not None:
            for symbol in list(self.minute.signals):
                src = sources[symbol]
                cost, qty, _, _ = self.open[symbol]
                self.minute.check(
                    symbol,
                    _minutes(src["path"], src["records"]),
                    src["rules"],
                    phases,
                    qty,
                    cost,
                    self.end,
                    None,
                )
        if self.exit_cycle == "restart":
            self._settle_reviews(self.end - 1, sources, phases)
            require(self.detachments == self.reported, "global detachment ledger mismatch")
            held = sum((self.open[symbol][0] for symbol in self.detached), F())
            require(
                self.cycles["total"].spent + held == self.spent,
                "detached purchase cost missing from portfolio",
            )
            for venue in VENUES:
                active = sum(
                    (
                        lot[0]
                        for sym, lot in self.open.items()
                        if sym.partition(":")[0] == venue and sym not in self.detached
                    ),
                    F(),
                )
                require(active == self.cycles[venue].spent, "wrong active venue cost")
        self.ladders.clear()
        self.last_buy.clear()
        self.last_fill.clear()
        self.followers.clear()

    def _verify_placement(
        self,
        symbol: str,
        source: Row,
        phases: tuple[int, ...],
        audit: list[Any],
        t: int,
        price: F,
        ladder: Position,
    ) -> None:
        posted, observed = audit[6:8]
        previous = self.last_fill.get(symbol, -1)
        earliest = (
            previous
            if not self.delay
            else max(previous, (self.last_buy.get(symbol, -1) // 60000 + 1) * 60000)
        )
        depth = 184 if self.prepost else self.strategy.get("resting_grid_buys_v1", 1)
        prior, live = self.followers.get(symbol, (-1, 0))
        follower = depth > 1 and type(posted) is int and posted < earliest
        require(
            type(posted) is int
            and posted % 60000 in (0, 1000, 2000, 3000)
            and previous >= 0
            and posted < t
            and (earliest <= posted or (follower and live > 0 and prior <= posted < previous)),
            f"invalid grid placement time {symbol} {t}",
        )
        enabled, grace = audit[4:6]
        # The membership stamp is the departure time for a surviving
        # accepted order, otherwise the most recent admission time.
        require(
            (posted < enabled <= t < grace) if grace else (0 <= enabled <= posted),
            f"grid placement outside rank permission {symbol} {t}",
        )
        bar = _bar(source["path"], source["records"], posted - posted % 60000)
        mark = F(bar[phases[posted % 60000 // 1000]])
        require(
            mark > price and F(observed) == mark * F(source["rules"]["amount_tick"]),
            f"grid placement not above limit or mark mismatch {symbol} {posted}",
        )
        require(
            _first_crossing(source, phases, posted, t, price),
            f"missed earlier grid crossing {symbol} {posted} {t}",
        )
        if self.buy_policy == "skip" and ladder.buy > price:
            while ladder.buy > price:
                skipped = ladder.buy
                _next_buy(ladder, skipped)
            if skipped < mark:
                require(
                    _earlier_skip(source, phases, earliest, min(enabled, posted), price, skipped),
                    f"no observed price for skipped grid level {symbol} {posted}",
                )
                self.earlier_skips += 1
        if depth > 1:
            amount, count = audit[8:10]
            require(
                type(count) is int and 1 <= count <= depth and isinstance(amount, str),
                "missing funded BUYs",
            )
            if follower and self.prepost:
                require(posted == prior and live == count, "unfunded replacement in full grid")
            elif follower and (previous == t or (self.delay and previous // 60000 == t // 60000)):
                require(live == count, "unexpected BUY replenishment")
            # Reconstruct every funded order, including followers that never fill.
            cursor = copy(ladder)
            rules = source["rules"]
            reserve = F()
            for j in range(count):
                if j:
                    _next_buy(cursor, cursor.buy)
                level = cursor.buy
                require(level > 0, "resting order below floor")
                reserve += level * _minimum_buy(rules, level)
            if self.prepost and "max_cost" in rules:
                _next_buy(cursor, cursor.buy)
                require(not cursor.buy, "missing funded BUY below a skipped level")
            require(F(amount) == reserve, "incorrect resting quote reserve")
            self.followers[symbol] = (posted, count - 1)
        self.placements += 1

    def _verify_limit(
        self,
        symbol: str,
        source: Row,
        phases: tuple[int, ...],
        audit: list[Any],
        t: int,
        price: F,
        qty: F,
        basis: F,
        start: int,
        signal: int,
    ) -> None:
        """Derive the intended price independently of the native grid and SELL caches."""
        kind = audit[0]
        rules, cfg = source["rules"], self.strategy
        p = self.ladders.get(symbol)
        if p is None:
            p = Position(
                rules,
                F(cfg["step_pct"]) / 100,
                F(cfg["tp_pct"]) / 100,
                F(cfg["grid_depth_pct"]) / 100,
            )
            self.ladders[symbol] = p
        if kind in ("seed", "grid"):
            if kind == "grid":
                if self.buy_policy:
                    self._verify_placement(symbol, source, phases, audit, t, price, p)
                require(price == p.buy > 0, f"wrong grid level {symbol} {t}")
                if "addition_age_v1" in cfg:
                    require(t - start < cfg["addition_age_v1"]["days"] * DAY, "expired addition")
                require(
                    not basis or audit[4] < t or audit[5] > t,
                    "addition on rank admission",
                )
            else:
                self.followers.pop(symbol, None)
                p.raw, p.floor = price, price * p.floor_ratio
            _next_buy(p, price)
        elif kind in ("venue", "global"):
            if self.minute is not None:
                self.minute.check(
                    symbol,
                    _minutes(source["path"], source["records"]),
                    rules,
                    phases,
                    qty,
                    basis,
                    t,
                    price,
                )
            else:
                if self.keep_venue_limit:
                    signal = self.original_limits.pop(symbol)
                require(
                    price
                    == _scope_limit(
                        source,
                        phases,
                        signal,
                        t,
                        qty,
                        stale_zero=self._zero_at_tp(kind == "global"),
                        review_hourly_once=not self.keep_venue_limit,
                    ),
                    f"wrong scope SELL {symbol} {t}",
                )
            p.buy = F()
        else:
            reduction = cfg["rank_exit_v1"]["lower_tp_points"] if kind == "reduced" else 0
            target = price_round(basis / qty * (1 + p.tp - F(reduction, 100)), rules, True)
            require(price == target, f"wrong individual TP {symbol} {t}")
            p.raw, p.floor = price, price * p.floor_ratio
            _next_buy(p, price)
        self.confirmed += 1

    def feed(self, event: Row, sources: Row, phases: tuple[int, ...]) -> None:
        if event["kind"] == "balance_tp_start_v1":
            t = event["timestamp_ms"]
            if self.reviews:
                self._settle_reviews(t, sources, phases)
            v = SCOPES[event["scope_index"]]
            require(
                t > self.signals.get(v, -1)
                and self.signals.get("total") != t
                and (v != "total" or t not in self.signals.values()),
                "TP signal collision",
            )
            if self.strategy:
                self._verify_signal(v, t, sources, phases)
            self.signals[v] = t
            self.days[v, t - t % DAY].signals += 1
            return
        if event["kind"] != "portfolio_phase_v1":
            return
        t = event["at"]
        if self.reviews:
            self._settle_reviews(t - 1, sources, phases)
        require(
            self.last < t < self.end and t % 60000 in (0, 1000, 2000, 3000),
            "unordered fill phase",
        )
        self.last = t
        day = t - t % DAY
        batch: set[str] = set()
        touched = {"total"}
        rearm: set[str] = set()
        if self.minute is not None and self.minute.signals:
            selling = {symbol for symbol, buy, *_ in event["fills"] if not buy}
            for symbol, buy, *_ in event["fills"]:
                if buy:
                    venue = symbol.partition(":")[0]
                    self.minute.observe_buy(
                        symbol, self.cycles[venue].pending - selling, self.cycles["total"].pending
                    )
        if self.minute is not None and not self.minute.release_venue:
            # A global takeover releases the other pairs even in the venue-hold controls.
            for symbol, buy, *_ in event["fills"]:
                if buy:
                    venue = symbol.partition(":")[0]
                    require(
                        not self.cycles[venue].pending
                        or self.signals.get(venue, -1) < self.signals.get("total", -1),
                        "BUY before venue exit completed",
                    )
        for i, (symbol, buy, raw, amount) in enumerate(event["fills"]):
            v = symbol.partition(":")[0]
            d = self.days[v, day]
            price, delta = F(raw), F(amount)
            opened = self.open.get(symbol)
            repeat = symbol in batch
            basis, qty, time, start = opened or (F(), F(), F(), t)
            original = self.detached.get(symbol)
            exit_signal = (
                original
                if original is not None
                else max(self.signals.get("total", -1), self.signals.get(v, -1))
            )
            if self.independent:
                assert self.minute is not None
                exit_signal = self.minute.signals.get(symbol, [-1])[-1]
            global_owner = symbol in self.cycles["total"].pending
            if buy:
                require(original is None, "BUY on detached position")
                require(
                    not (opened and self.strategy.get("first_buy_only_v1")),
                    "extra grid BUY before SELL in first-only trajectory",
                )
                require(delta > 0 and price > 0, "nonpositive purchase")
                young = self.strategy.get("young_five_buys_v1", False)
                if young or "max_additions_v1" in self.strategy:
                    previous = self.position_buys.get(symbol, 0)
                    require(bool(previous) == bool(opened), "missing position BUY history")
                    if young:
                        require(
                            start >= sources[symbol]["first_ms"] + 30 * DAY or previous < 5,
                            "sixth BUY for position opened in first 30 days",
                        )
                    else:
                        require(
                            previous <= self.strategy["max_additions_v1"],
                            "BUY beyond the per-position cap",
                        )
                    self.position_buys[symbol] = previous + 1
                if (
                    self.delay
                    and (self.buy_policy or opened)
                    and "resting_grid_buys_v1" not in self.strategy
                ):
                    require(
                        self.last_buy.get(symbol, -1) // 60000 < t // 60000,
                        "same-minute delayed BUY",
                    )
                if not opened and self.last_buy.get(symbol, -1) // 60000 == t // 60000:
                    self.reentries += 1
                lot = delta / price
                d.purchased += delta
                d.buys += 1
                self.open[symbol] = basis + delta, qty + lot, time + t * delta, start
                if repeat:
                    d.multi += 1
                batch.add(symbol)
            else:
                require(
                    basis > 0 and delta == -basis and price > 0,
                    "SELL differs from owned basket",
                )
                lot = qty
                profit = (qty * price * 499 - basis * 501) / 500
                require(
                    profit > 0 or start <= exit_signal < t,
                    "loss without a prior scope TP",
                )
                d.shared_sells += int(start <= exit_signal < t)
                d.released += basis
                d.rp += profit
                d.sells += 1
                self.closed_ms[v] += t * basis - time
                del self.open[symbol]
                self.followers.pop(symbol, None)
                self.position_buys.pop(symbol, None)
                self.detached.pop(symbol, None)
            self.spent += delta
            if self.strategy and original is None:
                touched.add(v)
                for name in ("total", v):
                    cycle = self.cycles[name]
                    if self.independent and symbol in cycle.pending:
                        require(not buy, "BUY during pending exit")
                        cycle.pending.remove(symbol)
                        continue
                    cycle.spent += delta
                    if not buy:
                        cycle.rp += profit
                    if symbol in cycle.pending:
                        require(not buy, "BUY during pending exit")
                        cycle.pending.remove(symbol)
                        if not cycle.pending:
                            rearm.add(name)
            audit = event["audit"][i] if "audit" in event else None
            if self.buy_policy:
                require(
                    isinstance(audit, list)
                    and len(audit)
                    == (10 if self.prepost or "resting_grid_buys_v1" in self.strategy else 8)
                    and (len(audit) == 8 or audit[0] == "grid" or audit[8:] == ["0", 0])
                    and isinstance(audit[7], str)
                    and (audit[0] == "grid" or (audit[6] == -1 and F(audit[7]) == 0)),
                    "missing or malformed BUY placement evidence",
                )
            if audit:
                kind = audit[0]
                if buy:
                    require(
                        kind in ("seed", "grid") and (not opened or kind == "grid"),
                        "unexpected entry type",
                    )
                else:
                    expected = (
                        "global"
                        if original is not None or self.signals.get("total", -1) == exit_signal
                        else "venue"
                    )
                    if self.independent:
                        expected = "global" if global_owner else "venue"
                    require(
                        kind == expected
                        if start <= exit_signal < t
                        else kind in ("individual", "reduced"),
                        "SELL does not match its TP",
                    )
                    self.sell_by_type[kind] += 1
            if (
                day in self.inspect
                or self.strategy
                or "max_cost" in sources.get(symbol, {}).get("rules", {})
            ):
                mark = _observe(sources[symbol], t, phases, buy, bool(opened), price, lot)
                if audit:
                    require(
                        F(audit[2]) == F(sources[symbol]["rules"]["amount_tick"])
                        and F(audit[1]) == mark * F(audit[2])
                        and F(audit[2]) * int(audit[3]) == lot,
                        "native audit differs from candle or quantity",
                    )
                    if kind == "seed":
                        require(
                            price == price_round(mark, sources[symbol]["rules"], True),
                            "seed differs from current tick",
                        )
                    if kind == "grid":
                        require(price > mark, "grid BUY without crossing")
                    if self.strategy:
                        self._verify_limit(
                            symbol,
                            sources[symbol],
                            phases,
                            audit,
                            t,
                            price,
                            lot,
                            basis,
                            start,
                            exit_signal,
                        )
            if buy:
                self.last_buy[symbol] = t
            if self.buy_policy:
                self.last_fill[symbol] = t
            if day in self.inspect:
                checks = self.checks.setdefault(day, dict(checked=0, largest={}, gap_by_type={}))
                checks["checked"] += 1
                key = "addition" if buy and opened else "entry" if buy else "sell"
                gap = abs(price - mark) * lot
                category = "same_phase_buy" if buy and repeat else (audit[0] if audit else key)
                gaps = checks["gap_by_type"]
                gaps[category] = str(F(gaps.get(category, 0)) + gap)
                if not buy and abs(profit) > abs(F(checks.get("largest_rp", {}).get("rp", 0))):
                    checks["largest_rp"] = dict(at=t, symbol=symbol, rp=str(profit), kind=category)
                prev = checks["largest"].get(key)
                if not prev or gap > F(prev["gap"]):
                    checks["largest"][key] = dict(
                        at=t,
                        symbol=symbol,
                        kind=category,
                        price=str(price),
                        mark=str(mark),
                        quantity=str(lot),
                        gap=str(gap),
                    )
        require(self.spent == F(event["spent"]), "spent does not match phase")
        if self.reviews:
            self._settle_reviews(t, sources, phases)
        for name in touched:
            cycle = self.cycles[name]
            cycle.peak = max(cycle.peak, cycle.spent)
            if name in rearm:
                cycle.rearm(t)


def _fixed(x: Any) -> int:
    val = units(x) if isinstance(x, str) else F(x) * UNIT
    require(val == int(val), "daily value not representable at exact scale")
    return int(val)


def _extrema(row: Row, observed: dict[str, set[int]]) -> Row:
    result = {}
    for scope in SCOPES:
        start = DATES[row["months"]]
        bars = row["daily"][scope]
        active = observed[scope] if scope != "total" else set.union(*observed.values())
        stamps = [t for t, _ in bars if t in active]
        require(stamps == sorted(t for t in active if t >= start), "missing observed days")
        dates = [(t - start) // DAY for t in stamps]
        series = {}
        for i, key in enumerate(METRICS):
            values = [tuple(_fixed(x) for x in b[i]) for t, b in bars if t in active]
            require(
                all(
                    len(v) == 4 and v[2] <= min(v[0], v[3]) <= max(v[0], v[3]) <= v[1]
                    for v in values
                ),
                "invalid daily OHLC",
            )
            shift = _fixed(row["capital"][scope]) if i in (2, 3) else 0
            series[key] = extremes(values, dates, UNIT, shift)
            if key == "equity":
                drawdowns = underwater([v[3] for v in values], dates, UNIT)
        result[scope] = dict(
            first_ms=start, observed=len(dates), extremes=series, underwater=drawdowns
        )
    return result


def _inputs(row: Row) -> list[tuple[Path, str, int]]:
    return [
        (Path(p), cid, w)
        for p, cid, w in zip(row["phases"], row["cids"], row["weights"], strict=True)
    ]


def _audit_packet(item: tuple[Path, dict[str, _Book]]) -> tuple[Path, dict[str, _Book]]:
    path, books = item
    plan_path = path.parent / "plan.json"
    plan = run.read_json(plan_path if plan_path.is_file() else path.parent.parent / "plan.json")
    sources = {s["id"]: s for s in plan["sources"]}
    require(
        plan["execution_model"] == "limit_orders_v1" and len(sources) == 5212,
        "unrecognized execution model or roster",
    )
    phases = price_phases(plan)
    require(
        set(books) == {cfg["id"] for cfg in plan["configurations"]},
        "different audit configurations",
    )
    scoped = any("tp_freshness_v1" in cfg for cfg in plan["configurations"])
    single = plan.get("single_daily_v1") is True
    group = path.parent.parent.name.rsplit("-", 1)[-1]
    minute_review = plan.get("reprice_sell_on_new_minute_v1") is True
    if minute_review:
        if any("independent_minute_tp_cycles_v1" in cfg for cfg in plan["configurations"]):
            from scripts.stability_independent import resolve_panel

            resolve_panel(plan, group, path.parent.parent.parent)
        else:
            from scripts.stability_minute import validate_plan

            validate_plan(plan, group)
        require(plan.get("record_tp_sell_wait_v1") is True, "missing minute wait ledger")
    elif single:
        from scripts.stability_leaders import configurations

        require(
            "joint_daily_v1" not in plan
            and plan["configurations"] == configurations(group)
            and plan.get("review_pending_sell_once_after_hour_v1", False) is (group == "standard")
            and plan.get("reprice_sell_on_scope_tp_v1", False) is (group == "standard"),
            "unexpected standalone TP policy",
        )
    elif plan.get("shared_joint_right_v1"):
        ladder = path.parent.parent.name.endswith("-ladder")
        width = path.parent.parent.name.endswith("-width") or ladder
        levels: tuple[int, ...] = (*B_WIDTHS, 14) if width else (18, 18, 18, 18, 14)
        if ladder:
            design = ladder_design(plan["configurations"][3]["portfolio_selection_v1"]["top_k"]) + [
                (14, 1)
            ]
            levels = tuple(k for k, _ in design)
        policies = ("control",) * len(levels) if width else (*ADD_POLICIES, "control")
        right = len(levels) - 1
        require(
            scoped
            and "stale_zero_tp_v1" not in plan
            and len(books) == len(plan["configurations"]) == len(levels)
            and plan["joint_daily_v1"] == [[i, right] for i in range(right)]
            and all(b.tp_level == "venue2" and b.exit_cycle == "restart" for b in books.values()),
            "invalid shared addition packet",
        )
        for index, (cfg, policy, top) in enumerate(
            zip(plan["configurations"], policies, levels, strict=True)
        ):
            require(
                cfg.get("resting_grid_buys_v1", 1) == (design[index][1] if ladder else 1),
                "wrong ladder depth",
            )
            require(cfg["portfolio_selection_v1"]["top_k"] == top, "incorrect top K")
            require(
                cfg.get("young_five_buys_v1", False) is (policy in ("young5", "both"))
                and "max_additions_v1" not in cfg
                and cfg.get("addition_age_v1")
                == dict(days=1 if policy in ("day1", "both") else 30, resting_buy="cancel"),
                "incorrect age or young cap policy",
            )
    elif any(b.exit_cycle is not None for b in books.values()):
        require(
            scoped
            and "stale_zero_tp_v1" not in plan
            and len(books) == len(plan["configurations"]) == 12
            and all(
                sum(b.tp_level == level and b.exit_cycle == policy for b in books.values()) == 2
                for level in TP_LEVELS
                for policy in EXIT_CYCLES
            ),
            "invalid cycle packet",
        )
    elif scoped:
        require(
            "stale_zero_tp_v1" not in plan
            and [cfg.get("tp_freshness_v1") for cfg in plan["configurations"]]
            == [mode for mode in TP_POLICIES for _ in range(2)],
            "mixed or misordered scope TP policies",
        )
    for cfg in plan["configurations"]:
        book = books[cfg["id"]]
        require(
            plan.get("grid_buy_policy_v2") == book.buy_policy
            and plan.get("delay_buy_1m_v1", False) is book.delay,
            "different BUY placement policy",
        )
        if single:
            book.independent = cfg.get("independent_minute_tp_cycles_v1") is True
            require(
                cfg.get("tp_freshness_v1") == book.freshness
                or (
                    book.independent
                    and "tp_freshness_v1" not in cfg
                    and book.freshness == "portfolio"
                ),
                "wrong single TP freshness",
            )
            if minute_review:
                book.minute = MinuteAudit(
                    plan["release_closed_pairs_on_venue_tp_v1"],
                    allow_missing_global=book.independent and book.freshness == "portfolio",
                )
            else:
                book.keep_venue_limit = group != "standard"
        elif scoped:
            require(cfg["tp_freshness_v1"] == book.freshness, "different scope TP policy")
        else:
            require(
                plan.get("stale_zero_tp_v1") is True
                if book.freshness == "zero"
                else book.freshness in (None, "fresh") and "stale_zero_tp_v1" not in plan,
                "different TP freshness policy",
            )
        if book.exit_cycle == "restart":
            require(
                cfg.get("global_minimum_restart_v1") is True,
                "missing global restart policy",
            )
        else:
            require(
                "global_minimum_restart_v1" not in cfg,
                "unexpected global restart policy",
            )
        if book.tp_level is not None:
            require(
                (F(cfg["exchange_tp_pct"]), F(cfg["global_tp_pct"])) == TP_LEVELS[book.tp_level]
                and book.freshness == "portfolio"
                and plan["review_pending_sell_once_after_hour_v1"] is True
                and plan["reprice_sell_on_scope_tp_v1"] is True,
                "different cycle TP settings",
            )
        book.strategy = cfg
    for ev in _raw_frames(path):
        key = ev.get("config_id")
        if key in books:
            if ev["kind"] == "portfolio_phase_v1":
                require(0 < len(ev["fills"]) == len(ev["audit"]), "missing phase audit")
            books[key].feed(ev, sources, phases)
    for b in books.values():
        b.finish(sources, phases)
    if minute_review:
        from scripts.research_sweep_binary import engine_results

        remaining = set(books)
        for frame in engine_results(path.parent, run.read_json(path.parent / "summary.json")):
            cid = frame["id"]
            require(cid in remaining, "duplicate or unknown wait ledger")
            remaining.remove(cid)
            tracker = books[cid].minute
            if tracker is None:
                raise ValueError("missing minute SELL verification")
            tracker.reconcile(frame["aggregate_cycles"]["tp_sell_wait_v1"])
        require(not remaining, "missing TP waits")
    return path, books


def _books(rows: list[Row], stats: list[Row]) -> dict[tuple[Path, str], _Book]:
    # Each native packet is decoded once. Books are reused by both weight combinations.
    batches: dict[Path, dict[str, _Book]] = defaultdict(dict)
    for r, s in zip(rows, stats, strict=True):
        total = s["total"]["extremes"]
        days = {
            DATES[r["months"]] + x[1][0][0] * DAY
            for x in (
                total["equity"]["widest"],
                total["equity"]["worst"],
                total["rp"]["best"],
                total["rp"]["worst"],
                total["spent"]["high"],
                total["spent"]["best"],
                total["spent"]["worst"],
            )
        }
        s["total"]["price_days"] = sorted(days)
        for path, cid, _ in _inputs(r):
            book = batches[path].setdefault(
                cid,
                _Book(
                    DATES[r["months"]] + r["months"] // 12 * 365 * DAY,
                    set(),
                    r["delay"],
                    r.get("buy_policy"),
                    r.get("freshness"),
                    r.get("tp_level"),
                    r.get("exit_cycle"),
                ),
            )
            require(
                book.buy_policy == r.get("buy_policy") and book.delay == r["delay"],
                "shared book has different BUY policies",
            )
            require(
                book.freshness == r.get("freshness"),
                "shared book has different TP policy",
            )
            require(
                book.tp_level == r.get("tp_level") and book.exit_cycle == r.get("exit_cycle"),
                "shared book has different exit cycle or TP level",
            )
            if book.exit_cycle == "restart":
                require(
                    isinstance(r.get("detached"), dict)
                    and set(r["detached"]) == set(r["cids"])
                    and isinstance(r["detached"][cid], list),
                    "incomplete global detachment evidence",
                )
                reported = r["detached"][cid]
                require(
                    book.reported is None or reported == book.reported,
                    "shared book has different detachments",
                )
                book.reported = reported
            else:
                require("detached" not in r, "unexpected detachment ledger")
            book.inspect.update(days)
    with ProcessPoolExecutor(max_workers=min(8, len(batches))) as pool:
        batches.update(pool.map(_audit_packet, batches.items()))
    return {(p, k): b for p, items in batches.items() for k, b in items.items()}


def _days(area: F, principal: F) -> str | None:
    return str(area / principal / DAY) if principal else None


def _reconcile(r: Row, stats: Row, inputs: list[tuple[_Book, int]]) -> None:
    """Check day-by-day RP, cost, observed trade days and monthly venue fills."""
    if "freshness" in r:
        # A stale scope exit frees its reserved base until the first fresh mark.
        # These strategies otherwise keep all owned lots on an accepted SELL.
        for stamp, bars in r["daily"]["total"]:
            free = sum(b.free_close.get(stamp, F()) * w for b, w in inputs)
            require(
                F(bars[6][3]) == free and F(bars[5][3]) == free + F(bars[7][3]),
                "stale exit changed closing valuation or reservation",
            )
            # Portfolio highs of different books need not be simultaneous.
            require(
                all(F(bars[6][1]) >= b.free_high.get(stamp, F()) * w for b, w in inputs),
                "stale exit missing from free base at signal",
            )
    invested, occupied = F(), F()
    for v in VENUES:
        m = r["venues"][v]
        by_month: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        reports = []
        principal, spent, rp = F(), F(), F()
        sell_days = 0
        for stamp, bars in r["daily"][v]:
            counts = _Day()
            for book, w in inputs:
                d = book.days.get((v, stamp))
                if d:
                    for field in _Day.__slots__:
                        # Multiple copies produce multiple fills but share a single decision.
                        copies = 1 if field == "signals" else w
                        setattr(
                            counts,
                            field,
                            getattr(counts, field) + getattr(d, field) * copies,
                        )
            principal += counts.purchased
            spent += counts.purchased - counts.released
            rp += counts.rp
            require(
                F(bars[1][3]) == rp and F(bars[8][3]) == spent,
                "daily trade ledger mismatch",
            )
            require(
                F(bars[2][3]) == rp - spent * 501 / 500
                and F(bars[0][3]) == F(bars[2][3]) + F(bars[5][3]),
                "cash or equity mismatch",
            )
            if not (counts.buys or counts.sells or counts.signals):
                continue
            buys_sells = by_month[_date(stamp)[:7]]
            buys_sells[0] += counts.buys
            buys_sells[1] += counts.sells
            sell_days += int(counts.sells > 0)
            reports.append(
                [
                    stamp,
                    counts.buys,
                    counts.sells,
                    str(counts.purchased),
                    str(counts.released),
                    str(counts.rp),
                    counts.multi,
                    counts.signals,
                    counts.shared_sells,
                ]
            )
        months = sorted({_date(t)[:7] for t, _ in r["daily"]["total"]})
        totals = [by_month[k] for k in months]
        require(
            totals == [list(x) for x in zip(m["buy_months"], m["sell_months"], strict=True)]
            and [sum(a) for a in zip(*totals, strict=True)] == [m["buy"], m["sell"]]
            and m["active"] == sum(bool(x + y) for x, y in totals)
            and m["days"] == stats[v]["observed"]
            and m["sell_days"] == sell_days,
            "venue coverage or fill count changed",
        )
        open_ms, open_cost = F(), F()
        closed_ms = sum((b.closed_ms[v] * w for b, w in inputs), F())
        for book, w in inputs:
            for symbol, (cost, _, time, _) in book.open.items():
                if symbol.partition(":")[0] == v:
                    open_ms += w * (cost * book.end - time)
                    open_cost += w * cost
        require(open_cost == spent, "ending position mismatch")
        invested += principal
        occupied += open_ms + closed_ms
        stats[v].update(
            executions=reports,
            venue=m,
            holding=_days(open_ms + closed_ms, principal),
            open_days=_days(open_ms, spent),
            closed_days=_days(closed_ms, principal - spent),
        )
    exact = occupied / invested / DAY
    require(exact == F(r["exact_holding"]), "capital-weighted holding changed")
    stats["total"].update(
        holding=str(exact),
        checks=[
            dict(
                weight=w,
                sell_by_type=dict(b.sell_by_type),
                confirmed=b.confirmed,
                same_minute_new_cycle=b.reentries,
                **(dict(deferred_exits=b.deferred) if b.freshness else {}),
                **(
                    dict(detached=b.detachments, detached_open=sorted(b.detached))
                    if b.exit_cycle
                    else {}
                ),
                **(
                    dict(grid_placements=b.placements, earlier_skips=b.earlier_skips)
                    if b.buy_policy
                    else {}
                ),
                prices={
                    _date(k): s for k, s in b.checks.items() if k in stats["total"]["price_days"]
                },
                signals=[
                    (t, d.signals) for (v, t), d in b.days.items() if v == "total" and d.signals
                ],
            )
            for b, w in inputs
        ],
    )


def _impact(r: Row, stats: Row) -> list[Any]:
    total = stats["total"]
    candles = r["daily"]["total"]
    out = []

    def close(i: int, metric: int) -> F:
        return F(candles[i][1][metric][3]) if i >= 0 else F()

    labels = (
        ("equity", "widest"),
        ("equity", "worst"),
        ("rp", "best"),
        ("rp", "worst"),
        ("spent", "high"),
        ("spent", "best"),
        ("spent", "worst"),
    )
    flows: dict[int, list[int]] = defaultdict(lambda: [0, 0, 0, 0, 0])
    for v in VENUES:
        for t, b, s, _, _, _, extra, signals, common in stats[v]["executions"]:
            flows[t] = [
                x + y for x, y in zip(flows[t], (b, s, extra, signals, common), strict=True)
            ]
    for m, kind in labels:
        peak, intervals = total["extremes"][m][kind]
        i = intervals[0][0]
        t = candles[i][0]
        equity, realized, inventory = [close(i, k) - close(i - 1, k) for k in (0, 1, 8)]
        outcomes = [
            str(close(i + j, 0) - close(i, 0)) if i + j < len(candles) else None for j in (1, 7)
        ]
        out.append(
            dict(
                metric=m,
                kind=kind,
                value=peak,
                first_ms=t,
                delta_rp=str(realized),
                delta_open=str(equity - realized),
                delta_spent=str(inventory),
                equity_after=outcomes,
                activity=flows[t],
            )
        )
    return out


def _summary(rows: list[Row], stats: list[Row]) -> str:
    corrected = "buy_policy" in rows[0]
    origin = (
        "Исполнение BUY изменено. Архивные A и B+2C относятся к прежним правилам."
        if corrected
        else "Совпадение двухлетних контролей A и B+2C с архивом проверено в обоих порядках цен."
    )
    if "freshness" in rows[0]:
        origin = (
            "В fresh для сигнала TP нужны текущие котировки всех открытых позиций. "
            "В zero отсутствующая цена даёт нулевую выручку только при проверке порога. "
            "В балансе остаётся последняя оценка. Первый доступный курс задаёт LIMIT SELL, "
            "исполнение возможно со следующей фазы. Час до пересмотра отсчитывается от постановки."
        )
        if any(r["freshness"] == "venue" for r in rows):
            origin += (
                " В venue нулевая выручка при пропуске разрешена только для биржевого TP, "
                "в portfolio только для глобального. Другой TP требует свежих цен всех позиций."
            )
    if "exit_cycle" in rows[0]:
        origin = (
            "У всех вариантов биржевой TP требует свежих цен, глобальный TP считает "
            "выручку по отсутствующей котировке нулевой только для сигнала. Биржевой и "
            "глобальный TP в процентах составляют 3 и 2 для base, 2 и 2 для venue2, "
            "3 и 3 для global3. В wait цикл ждёт всех исходных SELL. В restart при первом "
            "пересмотре через час от постановки глобального SELL отдельно учитывается "
            "остаток, если минимальная стоимость подняла цену заявки выше текущей с учётом "
            "шага цены. Он сохраняет свой SELL и входит в фактические балансы, RP и удержание. "
            "Из следующих циклов TP он исключён. Биржевой выход сам по себе не отделяет позиции."
        )
    if "b_top_k" in rows[0]:
        origin = (
            "У B меняется только число мест в рейтинге. C остаётся общей для всех портфелей. "
            "Биржевой и глобальный TP по 2%, докупки доступны в течение 30 суток."
        )
    if "resting_buys" in rows[0]:
        origin = (
            "В B x1, x2 и x3 задают число заранее выставленных BUY минимального лота. "
            "Исполнение нескольких заявок в одной точке возможно только для уже "
            "зарезервированных уровней. "
            "Все портфели используют одну C с единственным BUY."
        )
    if "add_policy" in rows[0]:
        origin = (
            "Везде действуют биржевой и глобальный TP по 2% и перезапуск цикла "
            "после отделения старых SELL, ограниченных минимальной суммой. "
            "В B при young5 позиция, открытая в первые 30 суток данных пары, допускает "
            "пять BUY с учётом входа. При day1 докупки прекращаются ровно через 24 часа "
            "после входа. В both действуют оба правила. В control и во всех копиях C "
            "докупки разрешены 30 суток без ограничения их числа."
        )
    lines = [
        "# Дневные экстремумы и исполнения GRID",
        "",
        "Ноябрь 2025 — октябрь 2026 и ноябрь 2024 — октябрь 2026 UTC. У каждого периода "
        "пустой старт. Покрытие учитывает дни с наблюдениями хотя бы у одной пары биржи. "
        "Сделка — модельное исполнение BUY или SELL. Удержание взвешено стоимостью покупок, "
        "остатки учтены до конца периода. Копии увеличивают число сделок, но не число дней.",
        "",
        "Средний RP в месяц равен сумме закрытий после обеих комиссий, делённой на число месяцев "
        "и общий одновременный пик spent. Отдельно показана нормировка на сумму пиков семи бирж. "
        + origin,
        "",
        "## Главные события каждого расчёта",
        "",
        "Для дня наибольшего диапазона Equity показаны изменения к прошлому закрытию в процентах "
        "общего пика spent. Изменение Equity складывается из RP и изменения результата открытых "
        "позиций. В столбце +7 указано изменение Equity за семь последующих дней. "
        "Суточный диапазон не показывает порядок достижения минимума и максимума. "
        "Переоценка открытой позиции на скачке исходной цены учитывается до исполнения "
        "лимитного SELL в той же точке. Этот всплеск Equity может отсутствовать в RP.",
        "",
        "| Вариант | Мес. | Цены | RP, % | RP / сумму, % | Сутки удержания | Активность | День | "
        "Диапазон, % | ΔRP | Δоткрытых | Δspent | +7 | BUY/SELL | Из них SELL общего TP |",
        "|---|---:|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r, s in zip(rows, stats, strict=True):
        e = s["total"]["events"][0]
        n = r["months"]
        factor = F(100) / F(r["peak"])
        b, sell, _, _, common = e["activity"]
        after = e["equity_after"][1]
        detail = [
            f"{float(F(x) * factor):.2f}" if x is not None else "—"
            for x in [
                e["value"],
                e["delta_rp"],
                e["delta_open"],
                e["delta_spent"],
                after,
            ]
        ]
        lines.append(
            f"| {r['id']} | {n} | {r['order'].upper()} | {float(F(r['rp']) * factor / n):.3f} | "
            f"{float(F(r['rp']) * 100 / F(r['peak_sum']) / n):.3f} | {r['hold_days']:.3f} | "
            f"{r['active']}/{r['available']} | {_date(e['first_ms'])} | "
            + " | ".join(detail)
            + f" | {b}/{sell} | {common} |"
        )
    lines.extend(
        [
            "",
            "## Проверка цен и объёмов",
            "",
            "Проверены все исполнения каждой стратегии, одинаковая копия C проверена один раз. "
            "Сверены цена исходной точки OHLC либо OLHC, шаг цены, минимальный лот, "
            "геометрические уровни BUY, TP позиции, цены общих SELL и их часовая перестановка. "
            "На каждом сигнале проверены свежесть цен и достижение порога с учётом двух комиссий. "
            "Размеры разрывов показаны для первых дней экстремумов Equity, RP и spent. "
            "Для первого BUY модель разрешает вход по цене "
            "наблюдения с округлением вверх до шага. Для сетки нужно строгое пересечение. "
            "Разница между лимитом и текущей ценой не является оценкой реального проскальзывания. "
            "В минутных записях нет книги заявок, объёмов и реального порядка цен.",
            "",
            (
                "Для каждого исполненного BUY сетки "
                "проверено, что на момент постановки цена строго выше уровня. Исполнение "
                "происходит при первом последующем наблюдении строго ниже уровня. "
                "В wait неподходящий уровень ждёт, в skip пропускается. Для пропусков при "
                "прошлой постановке проверено наличие подходящей цены до смены допуска. "
                "Время каждой снятой заявки не сохраняется."
                if corrected
                else "Число повторных BUY и новых входов в минуту предыдущего BUY включает копии. "
                "Один вход после SELL образует новый цикл. В этой серии задержка касается докупок."
            ),
            "",
            "| Вариант | Мес. | Цены | Проверено сделок | "
            + ("Исполнено BUY сетки | Из них с ранним пропуском | " if corrected else "")
            + "Повторных BUY в одну точку | "
            "Новых циклов в минуту BUY | "
            "Макс. превышение цены докупки над текущей по сумме, USDT | Пара | День |",
            "|---|---:|---|---:|" + ("---:|---:|" if corrected else "") + "---:|---:|---:|---|---|",
        ]
    )
    for r, s in zip(rows, stats, strict=True):
        checks = [x for obs in s["total"]["checks"] for x in obs["prices"].values()]
        adds = [d["largest"]["addition"] for d in checks if "addition" in d["largest"]]
        biggest = max(adds, key=lambda d: F(d["gap"]), default=None)
        note = (
            f"{float(F(biggest['gap'])):.4f} | {biggest['symbol']} | {_date(biggest['at'])}"
            if biggest
            else "— | — | —"
        )
        extras = sum(x[6] for v in VENUES for x in s[v]["executions"])
        confirmed = sum(b["confirmed"] for b in s["total"]["checks"])
        reentries = sum(b["same_minute_new_cycle"] * b["weight"] for b in s["total"]["checks"])
        placements = ""
        if corrected:
            count = sum(b["grid_placements"] for b in s["total"]["checks"])
            prior = sum(b["earlier_skips"] for b in s["total"]["checks"])
            placements = f"{count} | {prior} | "
        lines.append(
            f"| {r['id']} | {r['months']} | {r['order'].upper()} | "
            f"{confirmed} | {placements}{extras} | {reentries} | {note} |"
        )
    lines.extend(
        [
            "",
            "## Исполнения по биржам",
            "",
            "Количество продаж после общего TP учитывает закрытия позиций, открытых в момент "
            "биржевого или глобального сигнала. Это число исполнений, один сигнал может закрыть "
            "несколько позиций. Срок открытых позиций измерен до конца наблюдения.",
            "",
            "| Вариант | Мес. | Цены | Биржа | BUY | SELL | Активные месяцы | Дни с SELL | "
            "Удержание, сут. | Открытые, сут. |",
            "|---|---:|---|---|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for r, s in zip(rows, stats, strict=True):
        for v in VENUES:
            info = s[v]
            t = info["venue"]
            days = " | ".join(
                f"{float(F(info[key])):.3f}" if info[key] is not None else "—"
                for key in ("holding", "open_days")
            )
            lines.append(
                f"| {r['id']} | {r['months']} | {r['order'].upper()} | {v} | "
                f"{t['buy']} | {t['sell']} | {t['active']}/{t['available']} | "
                f"{t['sell_days']}/{t['days']} | {days} |"
            )
    lines.extend(
        [
            "",
            "В stability.bin сохранены точные границы и даты экстремумов всех девяти "
            "дневных показателей по портфелю и биржам. В quote_total и quote_free учтена "
            "расчётная база средств. Даты считаются от первого дня периода с нуля. "
            "Дни без наблюдений исключены из поиска экстремумов биржи. "
            "Причины движения внутри дня различимы только до уровня имеющихся данных.",
            "",
        ]
    )
    return "\n".join(lines)


def _validate_panel(rows: list[Row]) -> None:
    if any("buy_policy" in r for r in rows):
        require(
            all(type(r.get("delay")) is bool and r["delay"] is rows[0]["delay"] for r in rows),
            "mixed BUY execution models",
        )
    if any("resting_buys" in r for r in rows):
        levels = {r.get("b_top_k", -1) for r in rows} - {0, 18}
        require(len(levels) == 1, "wrong ladder design")
        pairs = ladder_design(next(iter(levels)))
        for r in rows:
            top, depth = r.get("b_top_k"), r.get("resting_buys")
            require(
                type(top) is int
                and type(depth) is int
                and ((top, depth) in pairs if r["family"] != "C" else (top, depth) == (0, 1)),
                "wrong ladder group",
            )
            if top:
                require(
                    r["cids"]
                    and r["cids"][0].endswith("-restart" if depth == 1 else f"-restart-q{depth}"),
                    "wrong ladder CID",
                )
        # Share the matched panel checks below using one unique tag per K/depth.
    width = any("b_top_k" in r for r in rows)
    multi = any("resting_buys" in r for r in rows)
    if width or any("add_policy" in r for r in rows):
        key = "b_top_k" if width else "add_policy"
        policies: tuple[int | str, ...] = B_WIDTHS if width else ADD_POLICIES
        c_policy = 0 if width else "control"

        if multi:
            policies = tuple(f"k{k}x{d}" for k, d in pairs)
            key = "ladder"
            rows = [
                dict(
                    r,
                    ladder=f"k{r['b_top_k']}x{r['resting_buys']}" if r["b_top_k"] else 0,
                )
                for r in rows
            ]

        def tag(r: Row) -> str:
            if multi:
                return str(r[key] or "control")
            return (f"k{r[key]}" if r[key] else "control") if width else str(r[key])

        weights = {"B": [1], "C": [1], "BC11": [1, 1], "BC12": [1, 2]}
        require(
            len(rows) == 4 * (3 * len(policies) + 1)
            and all(
                r.get("seats") is True
                and r.get("buy_policy") == "skip"
                and r.get("freshness") == "portfolio"
                and r.get("tp_level") == "venue2"
                and r.get("exit_cycle") == "restart"
                and key in r
                and ("add_policy" not in r if width else "b_top_k" not in r)
                and r["id"] == f"{r['family']}-seats-skip-portfolio-venue2-{tag(r)}-restart"
                and r["weights"] == weights.get(r["family"])
                for r in rows
            )
            and {(r["family"], r[key], r["months"], r["order"]) for r in rows}
            == {
                (family, policy, n, order)
                for family in weights
                for policy in ((c_policy,) if family == "C" else policies)
                for n in (12, 24)
                for order in ORDERS
            },
            "incomplete or invalid addition comparison",
        )
        for n in (12, 24):
            for order in ORDERS:
                panel = {
                    (r["family"], r[key]): r["cids"]
                    for r in rows
                    if r["months"] == n and r["order"] == order
                }
                c = panel["C", c_policy]
                bs = [panel["B", p] for p in policies]
                if width:
                    require(
                        all(
                            f"-k{k}-" in ids[0]
                            for k, ids in zip(
                                ([p[0] for p in pairs] if multi else B_WIDTHS),
                                bs,
                                strict=True,
                            )
                            if ids
                        ),
                        "mismatched B top K",
                    )
                require(
                    all(len(ids) == 1 for ids in [*bs, c])
                    and len({ids[0] for ids in [*bs, c]}) == len(bs) + 1
                    and all(
                        panel[f, p] == panel["B", p] + c for f in ("BC11", "BC12") for p in policies
                    ),
                    "inconsistent shared C book",
                )
        return
    if any("exit_cycle" in r or "tp_level" in r for r in rows):
        require(
            len(rows) == 72
            and all(
                r.get("seats") is True
                and r.get("buy_policy") == "skip"
                and r.get("freshness") == "portfolio"
                and r.get("tp_level") in TP_LEVELS
                and r.get("exit_cycle") in EXIT_CYCLES
                and r["id"]
                == f"{r['family']}-seats-skip-portfolio-{r['tp_level']}-{r['exit_cycle']}"
                and r["weights"] == ([1, 2] if r["family"] == "BC12" else [1])
                for r in rows
            )
            and {
                (r["family"], r["tp_level"], r["exit_cycle"], r["months"], r["order"]) for r in rows
            }
            == {
                (family, level, policy, n, order)
                for family in ("B", "C", "BC12")
                for level in TP_LEVELS
                for policy in EXIT_CYCLES
                for n in (12, 24)
                for order in ORDERS
            },
            "incomplete or invalid exit cycle comparison",
        )
        return
    scoped = any(r.get("freshness") in ("venue", "portfolio") for r in rows)
    required = 64 if scoped else 80
    require(
        len(rows) == required
        and len({(r["id"], r["months"], r["order"]) for r in rows}) == required,
        "incomplete or duplicate stability rows",
    )
    if scoped:
        require(
            all(r["seats"] and r.get("freshness") in TP_POLICIES for r in rows)
            and {(r["family"], r["freshness"], r["months"], r["order"]) for r in rows}
            == {
                (family, mode, n, order)
                for family in ("B", "C", "BC11", "BC12")
                for mode in TP_POLICIES
                for n in (12, 24)
                for order in ORDERS
            }
            and all(r["id"] == f"{r['family']}-seats-skip-{r['freshness']}" for r in rows),
            "invalid scope TP comparison",
        )
    corrected = any("buy_policy" in r for r in rows)
    if corrected:
        require(
            all(r.get("buy_policy") in ("wait", "skip") for r in rows),
            "mixed BUY placement policies",
        )
    if any("freshness" in r for r in rows):
        modes = TP_POLICIES if scoped else ("fresh", "zero")
        require(
            all(
                r.get("buy_policy") == "skip"
                and r.get("freshness") in modes
                and r["id"].endswith("-skip-" + r["freshness"])
                for r in rows
            )
            and {r["freshness"] for r in rows} == set(modes),
            "invalid TP freshness comparison",
        )


def report(rows: list[Row], output: Path) -> None:
    """Publish only after all four paths of each matched setting have been checked."""
    rows = sorted((dict(r) for r in rows), key=lambda r: (r["id"], r["months"], r["order"]))
    _validate_panel(rows)
    corrected = "buy_policy" in rows[0]
    coverage = read_binary(Path(SOURCE_DAYS["path"]), SOURCE_DAYS["sha256"])
    observed = {
        v: {
            int(datetime.fromisoformat(m + "-01").replace(tzinfo=UTC).timestamp()) * 1000 + i * DAY
            for m, counts in zip(coverage["months"], coverage["records"][v], strict=True)
            for i, n in enumerate(counts)
            if n
        }
        for v in VENUES
    }
    stats = [_extrema(r, observed) for r in rows]
    books = _books(rows, stats)
    for r, s in zip(rows, stats, strict=True):
        _reconcile(r, s, [(books[p, k], w) for p, k, w in _inputs(r)])
        s["total"]["events"] = _impact(r, s)
        if corrected:
            s["buy_policy"] = r["buy_policy"]
        if "freshness" in r:
            s["freshness"] = r["freshness"]
        if "exit_cycle" in r:
            s.update(tp_level=r["tp_level"], exit_cycle=r["exit_cycle"])
        if "resting_buys" in r:
            s.update(resting_buys=r["resting_buys"])
        if "b_top_k" in r:
            s.update(b_top_k=r["b_top_k"])
        if "add_policy" in r:
            s.update(add_policy=r["add_policy"])
        s.update(
            {
                k: r[k]
                for k in (
                    "id",
                    "months",
                    "order",
                    "rp",
                    "peak",
                    "peak_sum",
                    "capital",
                    "trade_hash",
                    "cids",
                    "weights",
                )
            }
        )
    if not corrected:
        _controls(
            rows,
            read_binary(ROOT / "grid-portfolio-tp-24m-ytUgfo7Z/comparison.bin", A_SHA),
            read_binary(ROOT / "grid-cross-leaders-24m-20261216/archive/pairs-1152.bin", BC_SHA)[
                BC
            ],
        )
    save_binary(
        output / "stability.bin",
        dict(
            schema="grid-stability-details-v2" if corrected else "grid-stability-details-v1",
            metrics=METRICS,
            controls={} if corrected else {"A": A_SHA, "BC12": BC_SHA},
            coverage=SOURCE_DAYS,
            execution_columns=[
                "ms",
                "buy",
                "sell",
                "bought",
                "released",
                "rp",
                "additional_same_phase_buy",
                "venue_tp",
                "scope_sell",
            ],
            activity_columns=[
                "buy",
                "sell",
                "additional_same_phase_buy",
                "venue_tp",
                "scope_sell",
            ],
            rows=stats,
        ),
    )
    atomic_text(output / "STABILITY.md", _summary(rows, stats))
