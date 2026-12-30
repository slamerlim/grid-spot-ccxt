"""Cost-weighted holding tails from verified MR fills, without extracting archives."""

from __future__ import annotations

import json
from collections import defaultdict, deque
from concurrent.futures import ProcessPoolExecutor
from fractions import Fraction
from multiprocessing import get_context
from pathlib import Path
from typing import Any

from scripts import delist_storage as storage
from scripts import research_sweep as run
from scripts.asset_identity_metrics import _frames, _series
from scripts.portfolio_funding_tapes import UNIT, units
from scripts.research_accounting_output import require
from scripts.results_accounting import DAY, verified

Row = dict[str, Any]
Result = dict[tuple[str, str], dict[str, float]]
Amount = int | Fraction


class _Holding:
    """Age each USDT of spent until its FIFO release on that market or the window end."""

    def __init__(self, start: int) -> None:
        self.lots: dict[str, deque[tuple[int, Amount]]] = defaultdict(deque)
        self.durations: dict[int, Amount] = defaultdict(int)
        self.invested: Amount = 0
        self.buys = self.sells = 0
        self.last = start

    def add(self, phase: Row, end: int) -> None:
        at = phase["at"]
        require(self.last <= at < end, "out-of-order or out-of-window MR fill")
        self.last = at
        for market, buy, _, movement in phase["fills"]:
            lots = self.lots[market]
            amount = units(movement)
            if buy is True:
                require(amount > 0, "invalid MR buy")
                lots.append((at, amount))
                self.invested += amount
                self.buys += 1
                continue
            require(buy is False and amount < 0, "invalid MR sell")
            self.sells += 1
            while amount < 0:
                require(bool(lots), "MR sell exceeds market basis")
                opened, basis = lots[0]
                released = min(-amount, basis)
                self.durations[at - opened] += released
                amount += released
                if released == basis:
                    lots.popleft()
                else:
                    lots[0] = opened, basis - released

    def finish(self, row: Row, end: int) -> dict[str, float]:
        spent: Amount = 0
        old: Amount = 0
        for lots in self.lots.values():
            for opened, basis in lots:
                spent += basis
                self.durations[end - opened] += basis
                if end - opened > 30 * DAY:
                    old += basis
        require(
            self.buys == row["buy_count"]
            and self.sells == row["sell_count"]
            and spent == units(row["spent"])
            and sum(self.durations.values()) == self.invested,
            "MR holding totals disagree with recorded fills",
        )
        require(self.invested > 0, "undefined holding percentile without buys")
        area = sum(duration * value for duration, value in self.durations.items())
        require(
            Fraction(area, self.invested * DAY) == Fraction(row["holding_days"]),
            "MR mean holding disagrees with recorded fills",
        )
        cumulative: Amount = 0
        for duration, basis in sorted(self.durations.items()):
            cumulative += basis
            if 100 * cumulative >= 95 * self.invested:
                return {"p95_days": duration / DAY, "old_usdt": float(old / UNIT)}
        raise ValueError("missing MR holding percentile")


def _packet(job: tuple[Path, list[Row]]) -> Result:
    folder, rows = job
    with storage._locked(folder):
        receipt = run.read_json(folder / "verified.json")
        plan = run.read_json(verified(folder / "plan.json", receipt["plan_sha256"]))
        summary = run.read_json(verified(folder / "engine/summary.json", receipt["summary_sha256"]))
        tape = summary["portfolio_phases_v1"]
        start, end = plan["start_ms"], plan["end_ms"]
        books = {r["config_id"]: _Holding(start) for r in rows}
        require(
            books.keys() <= {c["id"] for c in plan["configurations"]}
            and all(
                r["series_sha256"] == tape["sha256"] and r["days"] * DAY == end - start
                for r in rows
            ),
            "wrong MR holding packet",
        )
        with _series(folder, summary) as stream:
            for phase in _frames(stream, tape, (b"portfolio_phase_v1",)):
                if phase["kind"] == "portfolio_phase_v1" and phase["config_id"] in books:
                    books[phase["config_id"]].add(phase, end)
    return {(r["config_id"], r["period"]): books[r["config_id"]].finish(r, end) for r in rows}


def measure(root: Path, rows: list[Row]) -> Result:
    """Read each requested packet once. Open holdings are censored at the exclusive end."""
    status = run.read_json(root / "status.json")
    require(status["status"] == "COMPLETE", "unfinished MR study")
    saved = json.loads(verified(root / "results.json", status["results_sha256"]).read_bytes())
    by_key = {(r["config_id"], r["period"]): r for r in saved}
    require(len(by_key) == len(saved), "duplicate MR study rows")
    packets: dict[Path, list[Row]] = defaultdict(list)
    for row in rows:
        source = by_key.pop((row["config_id"], row["period"]), None)
        require(source is not None, "unknown or duplicate MR case")
        name = source["packet"]
        require(
            row.get("packet", name) == name
            and row.get("series_sha256", source["series_sha256"]) == source["series_sha256"]
            and Path(name).name == name
            and name.startswith(source["period"] + "-")
            and status["packet_hashes"][name]["series.bin"] == source["series_sha256"],
            "unverified MR holding packet",
        )
        packets[root / "runs" / name].append(source)
    if len(packets) <= 1:
        return _packet(next(iter(packets.items()))) if packets else {}
    jobs = sorted(packets.items(), key=lambda p: -sum(r["buy_count"] for r in p[1]))
    with ProcessPoolExecutor(
        max_workers=min(8, len(jobs)), mp_context=get_context("spawn")
    ) as pool:
        return {key: value for result in pool.map(_packet, jobs) for key, value in result.items()}
