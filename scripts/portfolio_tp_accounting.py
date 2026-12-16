"""Synchronize independent LIMIT books at the engine's common OHLC observation points."""

from __future__ import annotations

import heapq
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from fractions import Fraction as F
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from typing import Any

from scripts.research_accounting_output import require
from scripts.results_viewer_jobs import _raw_frames
from scripts.tp_adaptive_panel import VENUES

Row = dict[str, Any]


def phases(path: Path, cid: str) -> Iterator[Row]:
    # Native output is sorted per configuration within each block.
    for row in _raw_frames(path):
        if row.get("kind") == "portfolio_phase_v1" and row["config_id"] == cid:
            yield row


def synchronize(streams: Sequence[Iterable[Row]], edges: list[int], books: list[list[Row]]) -> Row:
    require(
        len(books) == len(streams) == 2 and len(edges) >= 2, "two books and UTC months required"
    )
    require(
        all(len(b) == len(edges) - 1 for b in books) and edges == sorted(set(edges)),
        "invalid calendar",
    )
    spent = [F(0), F(0)]
    last = [edges[0] - 1] * 2
    peaks: list[list[F]] = []
    global_peaks = [F(0), F(0)]
    peak_at = [edges[0], edges[0]]
    overlap: Counter[tuple[str, bool]] = Counter()
    overlap_double: Counter[tuple[str, bool]] = Counter()
    keys_seen = 0

    def tagged(index: int, rows: Iterable[Row]) -> Iterator[tuple[int, int, Row]]:
        for row in rows:
            at = row["at"]
            require(
                type(at) is int and edges[0] <= at < edges[-1] and at > last[index],
                "invalid phase timestamp",
            )
            last[index] = at
            yield at, index, row

    merged = heapq.merge(tagged(0, streams[0]), tagged(1, streams[1]), key=itemgetter(0))
    groups = groupby(merged, key=itemgetter(0))
    group = next(groups, None)
    for month, (start, end) in enumerate(zip(edges[:-1], edges[1:], strict=True)):
        inventory = [b[month] for b in books]
        require(
            all(F(m["opening"]) == s for m, s in zip(inventory, spent, strict=True)),
            "opening spent mismatch",
        )
        peak = [spent[0], spent[1], sum(spent, F(0)), spent[0] + 2 * spent[1]]
        area = [F(0), F(0)]
        fills: Counter[tuple[int, str, bool]] = Counter()
        masks: dict[tuple[int, str, bool], int] = {}
        prev = start
        while group is not None and group[0] < end:
            at, changes = group
            matched: list[Counter[tuple[str, bool, F]]] = [Counter(), Counter()]
            for i in range(2):
                area[i] += spent[i] * (at - prev)
            prev = at
            for _, i, row in changes:
                require(bool(row["fills"]), "empty portfolio phase")
                for ident, buy, price, change in row["fills"]:
                    venue = ident.split(":", 1)[0]
                    p, delta = F(price), F(change)
                    require(
                        venue in VENUES
                        and type(buy) is bool
                        and p > 0
                        and (delta > 0 if buy else delta < 0),
                        "invalid execution evidence",
                    )
                    matched[i][ident, buy, p] += 1
                    fills[i, venue, buy] += 1
                    masks[i, venue, buy] = masks.get((i, venue, buy), 0) | 1 << (
                        (at - start) // 86400000
                    )
                    spent[i] += delta
                require(spent[i] == F(row["spent"]) and spent[i] >= 0, "phase ledger mismatch")
            for key in matched[0].keys() & matched[1].keys():
                ident, buy, _ = key
                slot = (ident.split(":", 1)[0], buy)
                overlap[slot] += min(matched[0][key], matched[1][key])
                overlap_double[slot] += min(matched[0][key], 2 * matched[1][key])
                keys_seen += 1
            for j, value in enumerate((*spent, sum(spent, F(0)), spent[0] + 2 * spent[1])):
                peak[j] = max(peak[j], value)
                if j >= 2 and value > global_peaks[j - 2]:
                    global_peaks[j - 2], peak_at[j - 2] = value, at
            group = next(groups, None)
        for i, m in enumerate(inventory):
            area[i] += spent[i] * (end - prev)
            require(
                peak[i] == F(m["peak"])
                and spent[i] == sum(map(F, m["closing"]))
                and area[i] == sum(map(F, m["cost_ms"])),
                "native monthly peak, closing cost or holding area differs",
            )
            for j, v in enumerate(VENUES):
                require(
                    [fills[i, v, True], fills[i, v, False]] == [m["buys"][j], m["sells"][j]]
                    and [masks.get((i, v, True), 0), masks.get((i, v, False), 0)]
                    == list(m["trade_days"][j]),
                    "venue executions or trading-day masks differ",
                )
        peaks.append(peak[2:])
    require(group is None, "phase history extends past the calendar")
    return dict(
        peaks=[[str(x) for x in row] for row in peaks],
        peak_at=peak_at,
        coincident_phase_price_keys=keys_seen,
        matched_fills={
            str(w): {v: [c[v, True], c[v, False]] for v in VENUES}
            for w, c in ((1, overlap), (2, overlap_double))
        },
    )


def combine(a: list[Row], b: list[Row], peaks: list[list[str]], weight: int) -> list[Row]:
    require(weight in (1, 2), "unsupported copy count")
    rows = []
    for x, y, p in zip(a, b, peaks, strict=True):
        require(
            all(x[k] == y[k] for k in ("month", "records", "observed_days")),
            "different source coverage",
        )
        m = {k: x[k] for k in ("month", "records", "observed_days")}
        for k in ("rp", "opening"):
            m[k] = str(F(x[k]) + weight * F(y[k]))
        for k in ("cost_ms", "closing", "purchases", "venue_rp"):
            m[k] = [str(F(u) + weight * F(v)) for u, v in zip(x[k], y[k], strict=True)]
        for k in ("buys", "sells"):
            m[k] = [u + weight * v for u, v in zip(x[k], y[k], strict=True)]
        m["trade_days"] = [
            [u | v for u, v in zip(s, t, strict=True)]
            for s, t in zip(x["trade_days"], y["trade_days"], strict=True)
        ]
        m["peak"] = p[weight - 1]
        peak = F(m["peak"])
        require(
            max(F(m["opening"]), sum(map(F, m["closing"])), F(x["peak"]), weight * F(y["peak"]))
            <= peak
            <= F(x["peak"]) + weight * F(y["peak"]),
            "synchronized peak outside monthly bounds",
        )
        rows.append(m)
    return rows
