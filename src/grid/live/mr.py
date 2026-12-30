"""Closed-minute evidence for the opt-in MR paper profile. No execution authority."""

from __future__ import annotations

import math
import struct
from collections import Counter, deque
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from typing import Any

from grid.instruments import instrument_exclusion
from grid.live.config import MR_CEILINGS, money, number, ranked_ceiling
from grid.live.selection import ObservedStream
from grid.live.store import MINUTE_RECORD, MinuteBlock

MINUTE = 60_000
HOUR = 60 * MINUTE
QUARTER = 15 * MINUTE
MAX_LISTINGS_PER_VENUE = 10_000


def listing_counts(
    request: dict[str, Any], venues: Collection[str], *, usdt_only: bool = False
) -> dict[str, int]:
    """Count both sides of each in-scope spot market in a complete hourly snapshot.

    The caller supplies reviewed identities and the last completed minute end
    for each listing in its current epoch. This is ranking evidence only.
    """
    if not isinstance(request, dict) or set(request) != {"type", "as_of_ms", "rows"}:
        raise ValueError("invalid MR listing snapshot")
    at, rows = request["as_of_ms"], request["rows"]
    if (
        request["type"] != "mr_listings"
        or type(at) is not int
        or not 0 < at <= 253402300740000
        or at % HOUR
        or not isinstance(rows, list)
        or not 1 <= len(rows) <= MAX_LISTINGS_PER_VENUE * len(venues)
    ):
        raise ValueError("bounded MR listing snapshot at a closed UTC hour required")
    seen: set[tuple[str, str]] = set()
    identities: dict[tuple[str, str], str] = {}
    counts: dict[str, int] = {}
    catalogue_sizes: Counter[str] = Counter()
    for row in rows:
        if not isinstance(row, list) or len(row) != 5:
            raise ValueError("invalid MR listing row")
        venue, symbol, base_id, quote_id, end = row
        if (
            not isinstance(venue, str)
            or venue not in venues
            or not isinstance(symbol, str)
            or len(f"{venue}:{symbol}".encode()) > 256
            or symbol.count("/") != 1
            or ":" in symbol
        ):
            raise ValueError("invalid MR listing market")
        catalogue_sizes[venue] += 1
        if catalogue_sizes[venue] > MAX_LISTINGS_PER_VENUE:
            raise ValueError("MR listing catalogue exceeds the venue bound")
        if (venue, symbol) in seen:
            raise ValueError("duplicate MR listing market")
        seen.add((venue, symbol))
        base, quote = symbol.split("/")
        if base == quote or type(end) is not int or not 0 < end <= at or end % MINUTE:
            raise ValueError("invalid MR listing symbol or minute close")
        for ticker, asset in ((base, base_id), (quote, quote_id)):
            if (
                not ticker
                or not isinstance(asset, str)
                or not 0 < len(asset.encode()) <= 128
                or "/" in asset
                or not (ticker + asset).isprintable()
                or " " in ticker + asset
                or (ticker == "USDT") != (asset == "USDT")
            ):
                raise ValueError("invalid MR listing identity")
            if identities.setdefault((venue, ticker), asset) != asset:
                raise ValueError("conflicting MR listing identity")
        # Validate even excluded rows before projecting a mixed replay onto
        # the study's USDT-only source roster. The window is (at - 30 days, at].
        if (
            (usdt_only and quote != "USDT")
            or end <= at - 30 * 24 * HOUR
            or instrument_exclusion(venue, base)
            or instrument_exclusion(venue, quote)
        ):
            continue
        for asset in {base_id, quote_id}:
            counts[asset] = counts.get(asset, 0) + 1
    return counts


def wick_detected(settings: dict[str, Any], flags: int) -> bool:
    """Minutes.flags encodes the lower and upper 3% reversals separately."""
    signal = settings["wick_signal"]
    if signal not in ("up", "either") or type(flags) is not int or flags not in range(4):
        raise ValueError("invalid MR wick evidence")
    return bool(flags & 2) if signal == "up" else bool(flags)


def _eqb_raw_step(less: int, greater: int) -> int:
    others = less + greater
    # ListingPoint::raw for the admitted 5% ceiling.
    return 5 - (4 * less + others) // (2 * others) if others else 5


def eqb_cycle_points(asset_counts: Iterable[int]) -> dict[int, dict[str, int]]:
    """Match the smoothed C02 BUY steps, keeping tied assets in one bucket."""
    counts = Counter(asset_counts)
    total = sum(counts.values())
    if total > 8192 or any(not 1 <= paths <= 10_000 for paths in counts):
        raise ValueError("invalid EQB listing distribution")
    below = previous_paths = previous_step = 0
    points = {}
    for paths, tied in sorted(counts.items()):
        above = total - below - tied
        step = max(_eqb_raw_step(below, above), previous_step - (paths - previous_paths), 3)
        points[paths] = dict(paths=paths, less=below, greater=above, step=step)
        below += tied
        previous_paths, previous_step = paths, step
    return points


def validate_eqb_cycle(evidence: Any) -> None:
    if (
        not isinstance(evidence, dict)
        or evidence.keys() != {"paths", "less", "greater", "step"}
        or any(type(value) is not int for value in evidence.values())
        or not 1 <= evidence["paths"] <= 10_000
        or min(evidence["less"], evidence["greater"]) < 0
        or evidence["less"] + evidence["greater"] >= 8192
        or not _eqb_raw_step(evidence["less"], evidence["greater"]) <= evidence["step"] <= 5
    ):
        raise ValueError("invalid frozen EQB BUY step")


def cycle_inputs(
    settings: dict[str, Any], paths: int, flags: int, *, rank: int = 0, count: int = 0
) -> dict[str, int]:
    if (
        type(paths) is not int
        or not 1 <= paths <= 10_000
        or type(flags) is not int
        or flags not in range(4)
    ):
        raise ValueError("missing MR evidence")
    evidence = {"paths": paths}
    if settings.get("wick_rank"):
        evidence["wick_flags"] = flags
    if settings["spacing"] == "ranked":
        if type(rank) is not int or type(count) is not int or not 1 <= rank <= count <= 8192:
            raise ValueError("invalid MR step rank")
        # MrPolicy::cycle_step averages topology and relative portfolio rank,
        # then rounds exactly once, half up. One winner has zero rank risk.
        span = max(1, count - 1)
        risk = (7 - min(7, paths)) * span + 6 * (rank - 1)
        step = 3 + ((ranked_ceiling(settings) - 3) * risk + 6 * span) // (12 * span)
        evidence.update(rank=rank, count=count, step=step)
    else:
        if "max_step_pct" in settings or settings["spacing"] not in MR_CEILINGS:
            raise ValueError("invalid MR spacing")
        evidence["step"] = max(3, MR_CEILINGS[settings["spacing"]] + 1 - paths)
    return evidence


def validate_ranked_cycle(settings: dict[str, Any], evidence: Any, top_k: int) -> None:
    """Check the original rank and pool independently of today's selection."""
    if (
        not isinstance(evidence, dict)
        or set(evidence) != {"paths", "wick_flags", "rank", "count", "step"}
        or any(type(v) is not int for v in evidence.values())
        or evidence["count"] > top_k
        or evidence
        != cycle_inputs(
            settings,
            evidence["paths"],
            evidence["wick_flags"],
            rank=evidence["rank"],
            count=evidence["count"],
        )
    ):
        raise ValueError("invalid frozen MR rank or step")


@dataclass
class Minutes:
    """Rebuilt from the existing binary input journal, one complete hour at a time."""

    epoch: str
    days: int = 0  # Only historical profiles request reversal counts.
    sigma_days: int = field(default=7, kw_only=True)
    volatility: ObservedStream | None = field(default=None, init=False)
    end: int = 0
    last: tuple[Any, ...] = ()
    last_close: int = 0
    observed_end: int = 0
    closes: ObservedStream = field(default_factory=lambda: ObservedStream(QUARTER))
    _quarters: dict[int, int] = field(default_factory=dict)
    _counts: list[int] = field(default_factory=list, init=False)
    _totals: list[int] = field(default_factory=list, init=False)
    _hours: deque[tuple[int, list[int]]] | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        if self.days:
            self._counts = [0] * 4
            self._totals = [0] * 4
            self._hours = deque()
        if self.sigma_days != 7:
            self.volatility = ObservedStream(QUARTER, return_days=self.sigma_days)

    @property
    def flags(self) -> int:
        if not self.days:
            return 0
        down, up, low, high = self._totals
        return int(low >= 2 and low * 2 > down) | (int(high >= 2 and high * 2 > up) << 1)

    def append(self, rows: list[list[Any]], observed: int) -> None:
        if not isinstance(rows, list) or not 1 <= len(rows) <= 1000:
            raise ValueError("bounded MR minute page required")
        for row in rows:
            if not isinstance(row, list) or len(row) not in (1, 5):
                raise ValueError("expected confirmed empty minute or final OHLC")
            t = row[0]
            if type(t) is not int or t < 0 or t % MINUTE or t + MINUTE > observed:
                raise ValueError("invalid or unfinished MR minute")
            if self.last and t == self.end - MINUTE and tuple(row) == self.last:
                continue
            if self.last and t != self.end:
                raise ValueError("unconfirmed gap, revision or regressing MR history")
            if len(row) == 5:
                if not all(isinstance(x, str) for x in row[1:]):
                    raise ValueError("decimal OHLC required")
                o, h, low, c = map(number, row[1:])
                if not 0 < low <= min(o, c) <= max(o, c) <= h:
                    raise ValueError("invalid minute range")
                # Use the same binary32 inputs as the research ranking. Prices
                # used for orders and accounting never come from this stream.
                raw = struct.pack("<4f", float(o), float(h), float(low), float(c))
                self._observe(t, *struct.unpack("<4f", raw))
            self.last = tuple(row)
            self._advance(t)

    def append_block(self, data: MinuteBlock, begin: int, end: int, observed: int) -> None:
        """Only the window bounds record confirmed empty minutes. No synthetic OHLC."""
        if (
            type(data) is not MinuteBlock
            or type(begin) is not int
            or type(end) is not int
            or not 0 <= begin < end <= observed
            or begin % MINUTE
            or end % MINUTE
            or end - begin > 1000 * MINUTE
            or (self.last and self.end != begin)
            or len(data) % MINUTE_RECORD.size
        ):
            raise ValueError("invalid or noncontiguous MR window")
        cursor = begin
        for candle in MINUTE_RECORD.iter_unpack(data):
            t = candle[0]
            if not cursor <= t < end or t % MINUTE:
                raise ValueError("duplicate or out-of-range minute")
            while cursor < t:
                self._advance(cursor)
                cursor += MINUTE
            self._observe(*candle)
            self.last = candle
            self._advance(t)
            cursor = t + MINUTE
        while cursor < end:
            self.last = (cursor,)
            self._advance(cursor)
            cursor += MINUTE

    def _observe(self, t: int, opening: float, high: float, bottom: float, close: float) -> None:
        if not (0 < bottom <= opening <= high and bottom <= close <= high and math.isfinite(high)):
            raise ValueError("invalid binary32 OHLC")
        if self.days:
            if bottom * 100 < opening * 97:
                self._counts[0] += 1
                self._counts[2] += int(close * 100 >= opening * 97)
            if high * 100 > opening * 103:
                self._counts[1] += 1
                self._counts[3] += int(close * 100 <= opening * 103)
        self.observed_end = t + MINUTE
        self._quarters[(t // QUARTER + 1) * QUARTER] = struct.unpack(
            "<I", struct.pack("<f", close)
        )[0]

    def _advance(self, t: int) -> None:
        self.end = t + MINUTE
        if self.end % HOUR == 0:
            for end, close in self._quarters.items():
                self.closes.close(end, close)
                if self.volatility is not None:
                    self.volatility.close(end, close)
                self.last_close = end
            self._quarters.clear()
            if self._hours is None:
                return
            if any(self._counts):
                self._hours.append((self.end, self._counts))
                for i, n in enumerate(self._counts):
                    self._totals[i] += n
                self._counts = [0] * 4
            while self._hours and self._hours[0][0] <= self.end - self.days * 24 * HOUR:
                _, old = self._hours.popleft()
                for i, n in enumerate(old):
                    self._totals[i] -= n


def trail_anchor(state: dict[str, Any], bid: str, at: int, improved: bool) -> str | None:
    """Only fresh observations count. Equality of rounded prices ends a rise."""
    if not improved:
        state.pop("mr_rise", None)
        return None
    rise = state.setdefault("mr_rise", {"since": at, "low": bid})
    rise["low"] = money(min(number(bid), number(rise["low"])))
    if at - rise["since"] < 5 * MINUTE:
        return None
    state.pop("mr_rise")
    return str(rise["low"])
