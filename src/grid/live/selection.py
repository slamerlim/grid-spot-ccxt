"""Observed-bar ranking, following the C++ sweep's rolling window contract.

Only dimensionless statistics use floating point. All candidate costs are exact.
Two aggregate stacks let old observations expire without rescanning each window.
"""

from __future__ import annotations

import math
import multiprocessing
import os
import struct
import threading
from array import array
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from fractions import Fraction
from multiprocessing.pool import Pool
from typing import Any, TypeVar

from grid.live.config import PairPolicy, Rules, ranking_cost

feature_hour_ms = 3_600_000
anchor_valid = 1
sigma_valid = 2
trend_valid = 4
drawdown_valid = 8
P12_HOURS = 30 * 24
_MONTH = P12_HOURS * feature_hour_ms

type CostInput = tuple[PairPolicy, Rules, Fraction]

# A full review can warm the pool for later, smaller opening and ranking batches.
_MARKET_WORKERS = 32
_WARM_BATCH = 200


class HourlyWindow:
    """Retain binary32 closes for one supervised P12 lookback and pending review."""

    def __init__(self) -> None:
        self.start = self.revision = 0
        self._prices = array("I")  # Zero denotes an unobserved hour, never a price.
        self._frame = -1
        self._coverage = (0, 0, 0)

    def new(self, at: int, bits: int) -> bool:
        """Validate overlapping pages before the owner journals any changes."""
        index = (at - self.start) // feature_hour_ms - 1
        if index < 0:
            return False
        if index >= len(self._prices) or not self._prices[index]:
            return True
        if self._prices[index] != bits:
            raise ValueError("changed closed observation")
        return False

    def add(self, bars: list[list[int]], width: int) -> None:
        hour = feature_hour_ms
        end = max(self.start + len(self._prices) * hour, bars[-1][0])
        start = max(0, end // width * width - _MONTH)
        if start > self.start:
            del self._prices[: (start - self.start) // hour]
            self.start = start
        self._prices.extend(array("I", [0]) * ((end - start) // hour - len(self._prices)))
        for at, bits in bars:
            if at > start:
                self._prices[(at - start) // hour - 1] = bits
        self._frame = -1
        self.revision += 1

    def rows(self) -> list[list[int]]:
        return [
            [self.start + i * feature_hour_ms, bits]
            for i, bits in enumerate(self._prices, 1)
            if bits
        ]

    def coverage(self, frame: int) -> tuple[int, int, int]:
        """Observed hours, required hours and first missing hour's start time."""
        if self._frame != frame:
            start = max(0, frame - _MONTH)
            hour = feature_hour_ms
            required = (frame - start) // hour
            first = max(0, (start - self.start) // hour)
            stop = max(0, (frame - self.start) // hour)
            prices = self._prices[first:stop]
            holes = prices.count(0)
            length = prices.index(0) if holes else len(prices)
            since = start if self.start > start else start + length * hour
            self._coverage = (len(prices) - holes, required, since)
            self._frame = frame
        return self._coverage


def cost_key(policy: PairPolicy, rules: Rules, anchor: Fraction) -> tuple[object, ...]:
    # Keep this in step with the quantities read by ranking_cost and its rules.
    return (
        policy.lower_entry,
        policy.ratio,
        policy.floor_factor,
        rules.significant,
        rules.digits,
        rules.max_decimals,
        rules.price_tick,
        rules.amount_tick,
        rules.minimum_lots,
        rules.min_cost,
        rules.min_price,
        rules.max_price,
        rules.stride,
        anchor,
    )


class MarketCalculations:
    """Reuse a bounded pool for exact ranking costs and large valuation batches."""

    def __init__(self) -> None:
        self._pool: Pool | None = None
        # A paper snapshot can use the warm pool while the owner handles controls.
        self._pool_lock = threading.RLock()

    @property
    def warm(self) -> bool:
        return self._pool is not None

    def parallel[T](self, operation: Callable[..., T], jobs: Sequence[tuple[Any, ...]]) -> list[T]:
        with self._pool_lock:
            assert self._pool is not None
            # The old 16 chunks left half a 32-CPU pool idle. Keep the
            # small batches used by valuation and snapshot encoding coarse.
            chunksize = (
                len(jobs) // _MARKET_WORKERS
                if len(jobs) >= _WARM_BATCH
                else max(1, (len(jobs) + 15) // 16)
            )
            try:
                return self._pool.starmap_async(operation, jobs, chunksize).get(timeout=30)
            except BaseException:
                self.close()
                raise

    def encode_batch[T](
        self, operation: Callable[..., T], jobs: Sequence[tuple[Any, ...]]
    ) -> list[T]:
        """Bounded spawned encoding for detached, independent paper-account data."""
        workers = min(_MARKET_WORKERS, len(os.sched_getaffinity(0)))
        if len(jobs) < 2 or workers < 2:
            return [operation(*job) for job in jobs]
        with self._pool_lock:
            if self._pool is None:
                # The snapshot is prepared off the writer thread. Warm the full
                # shared pool here, so later ranking neither inherits the size
                # of the venue roster nor has to rebuild the pool on the writer.
                self._pool = multiprocessing.get_context("spawn").Pool(workers)
            return self.parallel(operation, jobs)

    def calculate(
        self, jobs: dict[tuple[object, ...], CostInput]
    ) -> dict[tuple[object, ...], Fraction]:
        # Respect the CPUs available to this process on a shared research host.
        workers = min(_MARKET_WORKERS, len(os.sched_getaffinity(0)))
        if workers < 2 or len(jobs) < (_WARM_BATCH if self.warm else 256):
            return {key: ranking_cost(*job) for key, job in jobs.items()}
        with self._pool_lock:
            if self._pool is None:
                self._pool = multiprocessing.get_context("spawn").Pool(workers)
            return dict(zip(jobs, self.parallel(ranking_cost, list(jobs.values())), strict=True))

    def close(self) -> None:
        with self._pool_lock:
            if self._pool is not None:
                self._pool.terminate()
                self._pool.join()
                self._pool = None


@dataclass(frozen=True)
class Feature:
    available_ms: int = 0
    E: int = 0
    P: int = 0
    anchor_bits: int = 0
    flags: int = 0
    sigma7: float = 0.0
    T7: float = 0.0
    DD30: float = 0.0


def float32_price(bits: int) -> float:
    if type(bits) is not int or not 0 < bits < 0x7F800000:
        raise ValueError("positive finite float32 bits required")
    return float(struct.unpack("<f", struct.pack("<I", bits))[0])


def exact_price(bits: int) -> Fraction:
    return Fraction.from_float(float32_price(bits))


# Numeric tuples keep aggregates immutable without constructing a field-bearing
# object for every merge. Their arithmetic and aggregation order remain fixed.
type _Span = tuple[float, float, float]


def _join(a: _Span, b: _Span) -> _Span:
    a_high, a_low, a_ratio = a
    b_high, b_low, b_ratio = b
    if not a_high:
        return b
    if not b_high:
        return a
    cross = b_low / a_high
    # Prefixes often retain the same extrema/drawdown. Reuse the immutable
    # aggregate when these exact max/min operations would leave it unchanged.
    if a_high >= b_high and a_low <= b_low and a_ratio <= b_ratio and a_ratio <= cross:
        return a
    if b_high >= a_high and b_low <= a_low and b_ratio <= a_ratio and b_ratio <= cross:
        return b
    return (max(a_high, b_high), min(a_low, b_low), min(a_ratio, b_ratio, cross))


type _Stats = tuple[int, float, float, float, float]


_EMPTY_SPAN: _Span = (0.0, 0.0, 1.0)
_EMPTY_STATS: _Stats = (0, 0.0, 0.0, 0.0, 0.0)


def _combine(a: _Stats, b: _Stats) -> _Stats:
    a_n, a_mean, a_m2, a_sum, a_abs = a
    b_n, b_mean, b_m2, b_sum, b_abs = b
    if not a_n:
        return b
    if not b_n:
        return a
    n, delta = a_n + b_n, b_mean - a_mean
    return (
        n,
        a_mean + delta * b_n / n,
        a_m2 + b_m2 + delta * delta * a_n * b_n / n,
        a_sum + b_sum,
        a_abs + b_abs,
    )


_BACK = struct.Struct("<Qd")
_FRONT = struct.Struct("<Qddd")
_NEW = struct.Struct("<Qdd")
_OLD = struct.Struct("<QQdddd")
_STAMP = struct.Struct("<Q")


class ObservedStream:
    """Closed nonempty bars only; queries cannot precede the newest observation.

    Python uses binary64 statistics, whereas the C++ accumulator uses platform
    long double before publishing binary64. Differential tests bound that small
    numerical difference; money and price quantization never pass through it.
    """

    def __init__(self, width: int = feature_hour_ms, *, return_days: int = 7) -> None:
        if type(width) is not int or width <= 0 or width % 60000:
            raise ValueError("invalid streaming feature interval")
        if type(return_days) is not int or return_days not in (7, 30, 90):
            raise ValueError("invalid streaming return horizon")
        self.width = width
        self._horizon = return_days * 24 * feature_hour_ms
        self.last = 0
        self._last_bits = 0
        self._previous_price = 0.0
        # Append stacks keep original observations; expiry stacks keep suffix
        # aggregates. Only four aggregate heads are needed between transfers.
        self._back, self._front = bytearray(), bytearray()
        self._new, self._old = bytearray(), bytearray()
        self._back_top = self._front_top = _EMPTY_SPAN
        self._new_top = self._old_top = _EMPTY_STATS
        # Absolute timestamps retain the existing arbitrary-int input domain.
        # A nonempty stack spans at most its retained window.
        self._back_epoch = self._front_epoch = 0
        self._new_epoch = self._old_epoch = 0
        self._front_ms = self._old_ms = 0
        # Append-side prefixes are only consumed by queries. A full reverse
        # transfer discards them, so build only prefixes that are actually read.
        self._back_aggregated = self._new_aggregated = 0
        # A close immediately after a query can update the heads directly,
        # avoiding a pack/unpack round trip for one new observation.
        self._eager_next = False
        self._old_dirty = self._front_dirty = False

    def _trim(self, at: int) -> None:
        while True:
            if not self._old:
                self._old_epoch = self._new_epoch
                for offset in range(len(self._new) - _NEW.size, -1, -_NEW.size):
                    start, normalized, raw = _NEW.unpack_from(self._new, offset)
                    single = (1, normalized, 0.0, raw, abs(raw))
                    aggregate = _combine(single, self._old_top)
                    self._old.extend(
                        _OLD.pack(
                            start,
                            aggregate[0],
                            aggregate[1],
                            aggregate[2],
                            aggregate[3],
                            aggregate[4],
                        )
                    )
                    self._old_top, self._old_ms = aggregate, self._old_epoch + start
                self._new.clear()
                self._new_top, self._new_epoch = _EMPTY_STATS, 0
                self._new_aggregated = 0
            if not self._old or self._old_ms >= at - self._horizon:
                break
            del self._old[-_OLD.size :]
            if self._old:
                if self._eager_next:
                    start, n, mean, m2, total, absolute = _OLD.unpack_from(
                        self._old, len(self._old) - _OLD.size
                    )
                    self._old_top = (n, mean, m2, total, absolute)
                    self._old_dirty = False
                else:
                    start = _STAMP.unpack_from(self._old, len(self._old) - _OLD.size)[0]
                    self._old_dirty = True
                self._old_ms = self._old_epoch + start
            else:
                self._old_ms, self._old_top, self._old_epoch = 0, _EMPTY_STATS, 0
                self._old_dirty = False
        while True:
            if not self._front:
                self._front_epoch = self._back_epoch
                for offset in range(len(self._back) - _BACK.size, -1, -_BACK.size):
                    ms, price = _BACK.unpack_from(self._back, offset)
                    span = _join((price, price, 1.0), self._front_top)
                    self._front.extend(_FRONT.pack(ms, span[0], span[1], span[2]))
                    self._front_top, self._front_ms = span, self._front_epoch + ms
                self._back.clear()
                self._back_top, self._back_epoch = _EMPTY_SPAN, 0
                self._back_aggregated = 0
            if not self._front or self._front_ms > at - _MONTH:
                break
            del self._front[-_FRONT.size :]
            if self._front:
                if self._eager_next:
                    ms, high, low, ratio = _FRONT.unpack_from(
                        self._front, len(self._front) - _FRONT.size
                    )
                    self._front_top = (high, low, ratio)
                    self._front_dirty = False
                else:
                    ms = _STAMP.unpack_from(self._front, len(self._front) - _FRONT.size)[0]
                    self._front_dirty = True
                self._front_ms = self._front_epoch + ms
            else:
                self._front_ms, self._front_top, self._front_epoch = 0, _EMPTY_SPAN, 0
                self._front_dirty = False

    def close(self, end_ms: int, close_bits: int, scale: float = 1.0) -> None:
        if type(end_ms) is not int or end_ms <= self.last or end_ms % self.width:
            raise ValueError("unordered streaming feature bar")
        price = float32_price(close_bits) * scale
        if not math.isfinite(price) or price <= 0:
            raise ValueError("token price scale out of range")
        self._trim(end_ms)
        eager = self._eager_next
        if self.last and self.last >= end_ms - self._horizon:
            bars = (end_ms - self.last) // self.width
            raw = math.log(price / self._previous_price)
            normalized = raw / math.sqrt(bars)
            if eager:
                self._new_top = _combine(self._new_top, (1, normalized, 0.0, raw, abs(raw)))
            if not self._new:
                self._new_epoch = self.last
            self._new.extend(_NEW.pack(self.last - self._new_epoch, normalized, raw))
            if eager:
                self._new_aggregated = len(self._new)
        if eager:
            self._back_top = _join(self._back_top, (price, price, 1.0))
        if not self._back:
            self._back_epoch = end_ms
        self._back.extend(_BACK.pack(end_ms - self._back_epoch, price))
        if eager:
            self._back_aggregated = len(self._back)
        self.last, self._last_bits, self._previous_price = end_ms, close_bits, price
        self._eager_next = False

    add = close

    def _refresh(self) -> None:
        for offset in range(self._new_aggregated, len(self._new), _NEW.size):
            _, normalized, raw = _NEW.unpack_from(self._new, offset)
            self._new_top = _combine(self._new_top, (1, normalized, 0.0, raw, abs(raw)))
        self._new_aggregated = len(self._new)
        for offset in range(self._back_aggregated, len(self._back), _BACK.size):
            _, price = _BACK.unpack_from(self._back, offset)
            self._back_top = _join(self._back_top, (price, price, 1.0))
        self._back_aggregated = len(self._back)

    def at(self, decision_ms: int) -> Feature:
        if type(decision_ms) is not int or decision_ms < self.last:
            raise ValueError("streaming feature lookahead")
        self._trim(decision_ms)
        if not self._front and not self._back:
            self._eager_next = True
            return Feature(available_ms=decision_ms)
        if self._new_aggregated != len(self._new) or self._back_aggregated != len(self._back):
            self._refresh()
        if self._old_dirty:
            _, n, mean, m2, total, absolute = _OLD.unpack_from(
                self._old, len(self._old) - _OLD.size
            )
            self._old_top = (n, mean, m2, total, absolute)
            self._old_dirty = False
        if self._front_dirty:
            _, high, low, ratio = _FRONT.unpack_from(self._front, len(self._front) - _FRONT.size)
            self._front_top = (high, low, ratio)
            self._front_dirty = False
        self._eager_next = True
        flags = anchor_valid
        span = _join(self._front_top, self._back_top)
        dd = sigma = trend = 0.0
        if len(self._front) // _FRONT.size + len(self._back) // _BACK.size >= 2:
            dd = max(0.0, min(1.0, 1 - span[2]))
            flags |= drawdown_valid
        count, _, m2, raw_sum, raw_abs = _combine(self._old_top, self._new_top)
        if count >= 2:
            sigma = math.sqrt(m2 / (count - 1) * (24 * feature_hour_ms / self.width))
            trend = max(0.0, min(1.0, abs(raw_sum) / raw_abs)) if raw_abs > 0 else 0.0
            flags |= sigma_valid | trend_valid
        return Feature(
            decision_ms, anchor_bits=self._last_bits, flags=flags, sigma7=sigma, T7=trend, DD30=dd
        )

    query = at

    def release_before(self, cutoff: int) -> None:
        """Expire observations outside the C++ windows at this decision instant."""
        self.at(cutoff)


def protected_score(feature: Feature, *, sigma: float | None = None) -> float:
    # The longer MR windows replace only volatility, exactly as in C++ window_score.
    if sigma is None:
        sigma = feature.sigma7
    return sigma * (1 - feature.T7) / (1 + feature.DD30 / max(sigma, 1e-8))


def better(
    a_score: float, a_cost: Fraction, a_id: str, b_score: float, b_cost: Fraction, b_id: str
) -> bool:
    return (-a_score, a_cost, a_id) < (-b_score, b_cost, b_id)


T = TypeVar("T")


def rank_and_limit[T](
    candidates: Iterable[T],
    count: int,
    venue_seats: bool,
    key: Callable[[T], tuple[float, Fraction, str]],
    venue: Callable[[T], str],
) -> list[T]:
    """Candidates already contain one best eligible market per asset.

    key returns (-score, exact minimum cost, tie-breaker). Venue seats preserve
    ranking order and never enlarge top-K, matching sweep_portfolio_policy.hpp.
    """
    if type(count) is not int or not 1 <= count <= 220 or type(venue_seats) is not bool:
        raise ValueError("invalid portfolio selection policy")
    best = sorted(candidates, key=key)
    if len(best) <= count:
        return best
    if not venue_seats:
        return best[:count]
    represented: set[str] = set()
    reserved: set[int] = set()
    for index, item in enumerate(best):
        name = venue(item)
        if name not in represented:
            represented.add(name)
            reserved.add(index)
            if len(reserved) == count:
                break
    remaining = count - len(reserved)
    chosen: list[T] = []
    for index, item in enumerate(best):
        if index not in reserved:
            if not remaining:
                continue
            remaining -= 1
        chosen.append(item)
    return chosen
