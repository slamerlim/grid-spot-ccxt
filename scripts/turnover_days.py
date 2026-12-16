"""UTC market availability, executed trading days and turnover for the two-year LIMIT study."""

from __future__ import annotations

from datetime import UTC, datetime
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import numpy as np

from scripts.research_accounting_output import require
from scripts.run_global_tp_release import ORDERS
from scripts.tp_adaptive_panel import DAY_MS, VENUES
from scripts.tp_adaptive_report import pair_score

Row = dict[str, Any]


def source_days(sources: list[Row], start: int, end: int) -> Row:
    """Count real rows between UTC midnights using the audited sorted timestamps."""
    require(start % DAY_MS == end % DAY_MS == 0 and end > start, "unaligned daily window")
    edges = np.arange(start, end + 1, DAY_MS, dtype=np.int64)
    counts = {v: np.zeros(len(edges) - 1, dtype=np.int64) for v in VENUES}
    dtype = np.dtype([("ts", "<i8"), ("ohlc", "<f4", (4,))])
    for s in sources:
        path = Path(s["path"])
        before = path.stat()
        require(before.st_size == dtype.itemsize * s["records"], "daily source size differs")
        if s["last_ms"] < start or s["first_ms"] >= end:
            continue
        rows = np.memmap(path, mode="r", dtype=dtype)
        try:
            ts = rows["ts"]
            require(ts[0] == s["first_ms"] and ts[-1] == s["last_ms"], "daily source span differs")
            counts[s["venue"]] += np.diff(np.searchsorted(ts, edges))
        finally:
            del rows
        after = path.stat()
        require(
            (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
            == (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns),
            "daily source changed while reading",
        )
    labels = [datetime.fromtimestamp(int(t) // 1000, UTC).strftime("%Y-%m") for t in edges[:-1]]
    months = list(dict.fromkeys(labels))
    month_labels = np.asarray(labels)
    by_venue = {v: [a[month_labels == m].tolist() for m in months] for v, a in counts.items()}
    return dict(months=months, records=by_venue)


def score(paths: Row, start: int, end: int) -> Row:
    result = pair_score(paths, start, end, holding_only=True)
    floors = []
    for order in ORDERS:
        window = paths[order][start:end]
        row = result["orders"][order]
        activity = {}
        for j, venue in enumerate(VENUES):
            available = sum(m["observed_days"][j].bit_count() for m in window)
            masks = [m["trade_days"][j] for m in window]
            active = sum((b | s).bit_count() for b, s in masks)
            activity[venue] = dict(
                available=available,
                active=active,
                buy_days=sum(b.bit_count() for b, _ in masks),
                sell_days=sum(s.bit_count() for _, s in masks),
            )
        floor = min(
            (F(v["active"], v["available"]) for v in activity.values() if v["available"]),
            default=None,
        )
        closed = F(row["invested"]) - sum(map(F, window[-1]["closing"]))
        require(closed >= 0, "negative closed purchase principal")
        peak, rp = F(row["peak"]), F(row["rp"])
        margin = 100 * rp / closed if closed else None
        turnover = closed / len(window) / peak if peak else None
        if margin is not None and turnover is not None:
            require(margin * turnover == F(row["pct"]), "turnover decomposition differs from RP")
        row.update(
            venue_days=activity,
            min_day_share=str(floor) if floor is not None else None,
            closed_principal=str(closed),
            margin_pct=str(margin) if margin is not None else None,
            monthly_turnover=str(turnover) if turnover is not None else None,
        )
        if floor is not None:
            floors.append(floor)
    result["day_share"] = str(min(floors)) if len(floors) == 2 else None
    return result


def frontier(scores: Row) -> list[str]:
    points = {
        k: (F(v["rp"]), -F(v["days"]), F(v["day_share"]))
        for k, v in scores.items()
        if v["active"] == v["possible"]
        and all(v[x] is not None for x in ("rp", "days", "day_share"))
    }
    return sorted(
        k
        for k, p in points.items()
        if not any(
            p != q and all(a >= b for a, b in zip(q, p, strict=True)) for q in points.values()
        )
    )


def ranking(scores: Row) -> list[str]:
    def key(cid: str) -> tuple[Any, ...]:
        row = scores[cid]
        if row["goal"]:
            return (0, F(row["days"]), -F(row["day_share"]), -F(row["rp"]), cid)
        return (
            1,
            row["possible"] - row["active"],
            row["rp"] is None,
            -F(row["rp"] or 0),
            -F(row["day_share"] or 0),
            F(row["days"] or 0),
            cid,
        )

    return sorted(scores, key=key)


def open_inventory(positions: list[Row], end: int) -> Row:
    result = {}
    for venue in ("total", *VENUES):
        selected = [p for p in positions if venue == "total" or p["venue"] == venue]
        rows = [(F(p["cost"]), end - p["entry_ms"]) for p in selected]
        require(all(cost > 0 and age >= 0 for cost, age in rows), "invalid open position")
        cost = sum((v for v, _ in rows), F())
        result[venue] = dict(
            count=len(rows),
            cost=str(cost),
            oldest_days=str(F(max(age for _, age in rows), DAY_MS)) if rows else None,
            position_age_days=str(sum(v * age for v, age in rows) / cost / DAY_MS)
            if rows
            else None,
        )
    return result
