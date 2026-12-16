"""Check interleaved C++ daily frames and publish a bounded, indexed gallery supplement."""

from __future__ import annotations

import tempfile
from bisect import bisect_right
from collections.abc import Callable, Iterable
from contextlib import closing
from dataclasses import dataclass, field
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from typing import Any

from scripts import research_sweep as runner
from scripts.research_accounting_output import financial_rows, require
from scripts.results_accounting import DAY, METRICS
from scripts.results_daily import BLOCK_DAYS, SCHEMA, editions
from scripts.results_viewer_jobs import DetailCatalog, _raw_frames

Row = dict[str, Any]


def checked_signals(
    scopes: list[str], starts: list[tuple[int, str]], edges: list[int], cycles: Row
) -> Row:
    """Count accepted LIMIT exits once, at the signal. Fills and resets are independent."""
    require(scopes[0] == "total" and len(edges) > 1 and edges == sorted(set(edges)), "TP window")
    timestamps: dict[str, list[int]] = {s: [] for s in scopes}
    columns = {v: i for i, v in enumerate(scopes)}
    matrix = [[0] * len(scopes) for _ in edges[:-1]]
    last = -1
    for ms, scope in starts:
        require(
            scope in timestamps
            and type(ms) is int
            and edges[0] <= ms < edges[-1]
            and ms % 60000 in (0, 1000, 2000, 3000)
            and ms >= last,
            "unbound or unordered TP signal",
        )
        times = timestamps[scope]
        require(
            (not times or ms > times[-1])
            and (ms != last or (scope != "total" and timestamps["total"][-1:] != [ms])),
            "duplicate or simultaneous global and venue TP",
        )
        last = ms
        times.append(ms)
        matrix[bisect_right(edges, ms) - 1][columns[scope]] += 1
    global_cycle = cycles["global"]
    if "independent_minute_tp_cycles_v1" in cycles:
        episodes = cycles.get("tp_exit_episodes_v1")
        require(
            cycles["independent_minute_tp_cycles_v1"] is True
            and not global_cycle["exiting"]
            and isinstance(episodes, list)
            and global_cycle["completed_count"]
            == sum(
                e["scope"] == "total" and e["original"] > 0 and e["remaining"] == 0
                for e in episodes
            ),
            "inconsistent independent global TP completions",
        )
    else:
        require(
            len(timestamps["total"])
            == global_cycle["completed_count"] + int(global_cycle["exiting"]),
            "incomplete global TP observations",
        )
    if "tp_exit_episodes_v1" in cycles:
        require(
            starts == [(e["start_ms"], e["scope"]) for e in cycles["tp_exit_episodes_v1"]],
            "TP signals differ from recorded exits",
        )
    if "monthly_tp_signals_v1" in cycles:
        recorded = cycles["monthly_tp_signals_v1"]
        by_month = dict(recorded)
        require(
            len(recorded) == len(by_month)
            and set(by_month) <= set(edges[:-1])
            and matrix == [by_month.get(t, [0] * len(scopes)) for t in edges[:-1]],
            "daily TP counts differ from monthly counts",
        )
    return dict(
        months=edges[:-1],
        global_tp=[r[0] for r in matrix],
        venues={v: [r[columns[v]] for r in matrix] for v in scopes[1:]},
        starts_utc=timestamps,
    )


@dataclass
class _Series:
    summary: Row
    months: list[Row]
    key: str
    next_day: int = field(init=False)
    month: int = 0
    pnl: Fraction = Fraction()
    rp: Fraction = Fraction()
    peak: Fraction = Fraction()
    pending: list[Any] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.next_day = self.summary["start_ms"] // DAY

    def flush(self, cat: DetailCatalog) -> None:
        if self.pending:
            cat.put(
                "days", self.key, self.pending[0][0] // (BLOCK_DAYS * DAY), {"data": self.pending}
            )
            self.pending.clear()

    def push(
        self, cat: DetailCatalog, t: int, bars: list[list[str]], number: Callable[[str], Fraction]
    ) -> None:
        require(
            t == self.next_day * DAY
            and self.month < len(self.months)
            and t < self.summary["end_ms"],
            "daily gap, duplicate or out of bounds",
        )
        require(len(bars) == len(METRICS), "wrong daily metric count")
        values = [tuple(map(number, edges)) for edges in bars]
        for o, h, low, c in values:
            require(low <= o <= h and low <= c <= h, "invalid daily extrema")
        equity, rp, quote, free, used, base, available, reserved, spent = values
        for edge in (0, 3):
            require(
                quote[edge] == free[edge] + used[edge]
                and base[edge] == available[edge] + reserved[edge]
                and equity[edge] == quote[edge] + base[edge],
                "daily opening or closing balances do not reconcile",
            )
        self.peak = max(self.peak, spent[1])
        month = self.months[self.month]
        if t + DAY >= month["end_ms"]:
            self.pnl += number(month["total_pnl"])
            self.rp += number(month["net_profit_closed"]) - number(month["net_loss_closed"])
            require(
                (equity[3], rp[3], spent[3]) == (self.pnl, self.rp, number(month["spent"])),
                "daily closes differ from monthly results",
            )
            self.month += 1
        self.pending.append([t, bars])
        self.next_day += 1
        if self.next_day % BLOCK_DAYS == 0:
            self.flush(cat)
        if t + DAY >= self.summary["end_ms"]:
            for key, column in zip(METRICS, values, strict=True):
                shift = (
                    number(self.summary["capital"]) if key in ("quote_total", "quote_free") else 0
                )
                require(column[3] + shift == number(self.summary[key]), f"wrong final {key}")
            self.flush(cat)

    def check(self) -> int:
        count = self.next_day - int(self.summary["start_ms"]) // DAY
        if not self.summary["minutes"]:
            require(count == 0, "daily series without coverage")
            return 0
        require(
            self.next_day == (self.summary["end_ms"] + DAY - 1) // DAY
            and self.month == len(self.months)
            and self.peak == Fraction(self.summary["spent_max"]),
            "incomplete daily series or different spent peak",
        )
        return count


def write_days(
    cat: DetailCatalog,
    frames: Iterable[Row],
    series: Path,
    bindings: dict[str, Row],
    pulse: Callable[[], None],
    *,
    tp_starts: bool = False,
) -> int:
    """One pass over interleaved frames, bounded by scopes × 56 calendar days."""
    states: dict[tuple[str, str], _Series] = {}
    seen: set[str] = set()
    signals: dict[str, list[tuple[int, str]]] = {}
    expected: dict[str, tuple[list[str], list[int], Row]] = {}
    for frame in frames:
        cid = frame["id"]
        binding = bindings[cid]
        require(
            cid not in seen and frame["trade_hash"] == binding["trade_hash"],
            "unknown or duplicate daily configuration",
        )
        seen.add(cid)
        summary, _ = financial_rows(frame)
        perf = frame["performance"]
        calendars = {"total": perf["total"], **{v["venue"]: v for v in perf["venues"]}}
        if tp_starts:
            signals[cid] = []
            calendar = perf["total"]
            edges = [m["start_ms"] for m in calendar["monthly"]] + [summary["total"]["end_ms"]]
            expected[cid] = list(calendars), edges, frame["aggregate_cycles"]
        scopes = {}
        for name, row in summary.items():
            states[cid, name] = _Series(
                row, calendars[name]["monthly"], binding["uid"] + "/" + name
            )
            scopes[name] = {
                k: row[k] for k in ("start_ms", "end_ms", "minutes", "capital", "spent_max", "rp")
            }
        cat.put("binding", binding["uid"], 0, dict(binding, scopes=scopes))
    require(seen == bindings.keys() and 0 < len(seen) <= 144, "daily roster differs from plan")
    number = lru_cache(maxsize=32768)(Fraction)
    for i, row in enumerate(_raw_frames(series)):
        if i % 1024 == 0:
            pulse()
        if row.get("kind") == "balance_tp_start_v1" and tp_starts:
            cid = row["config_id"]
            idx = row["scope_index"]
            require(
                cid in expected and type(idx) is int and 0 <= idx < len(expected[cid][0]),
                "unbound daily TP signal",
            )
            name = expected[cid][0][idx]
            require(row["scope"] == ("all" if not idx else "venue:" + name), "wrong TP scope")
            signals[cid].append((row["timestamp_ms"], name))
            continue
        if row.get("kind") != "balance_day_v1":
            continue
        label = row["scope"]
        require(label == "all" or label.startswith("venue:"), "invalid daily scope")
        key = (row["config_id"], "total" if label == "all" else label.removeprefix("venue:"))
        require(key in states, "unbound daily candle")
        states[key].push(cat, row["day_ms"], row["ohlc"], number)
    for cid, starts in signals.items():
        names, edges, cycles = expected[cid]
        cat.put("tp", bindings[cid]["uid"], 0, checked_signals(names, starts, edges, cycles))
    return sum(state.check() for state in states.values())


def publish(
    root: Path,
    identity: Row,
    frames: Iterable[Row],
    series: Path,
    bindings: dict[str, Row],
    pulse: Callable[[], None],
) -> Path:
    """Single-writer publication. A partial directory is never selected by the reader."""
    root.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".daily-", dir=root))
    pulse()
    with closing(DetailCatalog(stage, create=True)) as cat:
        count = write_days(
            cat, frames, series, bindings, pulse, tp_starts=identity.get("tp_starts", False)
        )
        cat.commit(identity, complete=True)
    with closing(DetailCatalog(stage)) as check:
        require(
            check.connection.execute("pragma quick_check").fetchone() == ("ok",),
            "invalid daily index",
        )
        require(
            check.metadata("committed_bytes") == (stage / "details.bin").stat().st_size,
            "uncommitted tail in daily binary",
        )
        require(sum(1 for _ in check.rows("binding")) == len(bindings), "missing bindings")
        if identity.get("tp_starts"):
            require(sum(1 for _ in check.rows("tp")) == len(bindings), "missing TP series")
        verified_days = 0
        for index, block in enumerate(check.rows("days")):
            if index % 128 == 0:
                pulse()
            verified_days += len(block["data"])
        require(verified_days == count, "missing day frames")
    pulse()
    files = {name: runner.sha256(stage / name) for name in ("details.bin", "details.sqlite")}
    doc = dict(
        schema=SCHEMA,
        identity=identity,
        metrics=METRICS,
        records=count,
        parents=sorted({v["source"] for v in bindings.values()}),
        files=files,
    )
    runner.write_json(stage / "manifest.json", doc)
    token = runner.sha256(stage / "manifest.json")
    for name in (*files, "manifest.json"):
        (stage / name).chmod(0o644)
    stage.chmod(0o755)
    dest = root / token
    stage.rename(dest)
    runner.write_json(root / "current.json", dict(schema=SCHEMA, packs=[token, *editions(root)]))
    return dest
