"""Verify native observations and publish bounded positional binary frames."""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterable
from contextlib import closing
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from typing import Any

from scripts import research_sweep as runner
from scripts.results_accounting import HOUR, METRICS, MONTH_FIELDS, profit_metrics
from scripts.results_viewer_jobs import DetailCatalog, _raw_frames

ALIASES = {
    "rp_total": "rp",
    "rp_30d_over_peak_pct": "rp_30d_pct_max",
    "rp_30d_over_median_pct": "rp_30d_pct_median",
    "rp_30d_over_mean_pct": "rp_30d_pct_mean",
}


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _residue_only(
    frame: dict[str, Any], scope: str, b: dict[str, Any], metrics: dict[str, Any]
) -> bool:
    """A flat trading scope may still own a verified, entirely free sub-lot."""
    residue = frame.get("audited_ending_residues", {})
    costs = []
    for pair, item in residue.items():
        if scope == "total" or pair.split(":", 1)[0] == scope:
            cost = Fraction(item["spent"])
            require(cost > 0 and Fraction(item["quantity"]) > 0, "invalid ending residue")
            costs.append(cost)
    if not costs:
        return False
    value = Fraction(b["base_cost_total"])
    return (
        value > 0
        and value == Fraction(b["base_cost_free"]) == Fraction(metrics["open_value"])
        and Fraction(b["base_cost_used"]) == 0
        and Fraction(b["spent"]) == Fraction(metrics["spent"]) == sum(costs)
        and Fraction(metrics["unrealized_gross"]) == value - sum(costs)
    )


def financial_rows(frame: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    balances = frame["balances"]
    require(balances["schema"] == "grid-balance-statistics-v1", "unrecognized balance schema")
    venues = {m["venue"]: m for m in frame["venues"]}
    performance = {m["venue"]: m for m in frame["performance"]["venues"]}
    amounts = {m["venue"]: m for m in balances["venues"]}
    require(set(venues) == set(performance) == set(amounts), "missing balance scope")
    venues["total"], performance["total"], amounts["total"] = (
        frame["total"],
        frame["performance"]["total"],
        balances["total"],
    )
    summaries, months = {}, {}
    cycles = frame.get("aggregate_cycles", {})
    exit_states = {}
    if "open_positions" in cycles.get("global", {}):
        exit_states = {v["venue"]: v for v in cycles["venues"]}
        exit_states["total"] = cycles["global"]
        require(set(exit_states) == set(amounts), "incomplete pending-exit scopes")
        require(
            cycles["global"]["open_positions"]
            == sum(v["open_positions"] for v in cycles["venues"]),
            "open position count differs across scopes",
        )
    for scope, b in amounts.items():
        metrics, p = venues[scope], performance[scope]
        obs = {ALIASES.get(k, k): v for k, v in b.items() if k != "venue"}
        overall = p["overall"]
        require(
            (b["start_ms"], b["end_ms"]) == (overall["start_ms"], overall["end_ms"]),
            "wrong balance scope calendar",
        )
        # execute() already ran the independent verifier against the primary accounting.
        profit = Fraction(overall["net_profit_closed"])
        loss = Fraction(overall["net_loss_closed"])
        require(
            loss >= 0 and Fraction(b["rp_total"]) == profit - loss,
            "RP differs from signed net closures",
        )
        row = {
            "config_id": frame["id"],
            "trade_hash": frame["trade_hash"],
            **{k: frame[k] for k in ("step_pct", "tp_pct", "exchange_tp_pct", "global_tp_pct")},
            "buy_floor_pct": frame.get("grid_depth_pct", "60"),
            **obs,
            **profit_metrics(profit, b),
            **{
                k: metrics[k]
                for k in (
                    "total_pnl",
                    "return_pct",
                    "fees",
                    "max_drawdown",
                    "realized_gross",
                    "unrealized_gross",
                    "buy_count",
                    "sell_count",
                )
            },
            **{k: overall[k] for k in ("sharpe", "sortino", "sharpe_status", "sortino_status")},
        }
        summaries[scope] = row
        if exit_states:
            state = exit_states[scope]
            count = state["open_positions"]
            require(
                type(count) is int
                and count >= 0
                and type(state["exiting"]) is bool
                and (
                    (count > 0 and Fraction(b["base_cost_total"]) > 0)
                    or (count == 0 and Fraction(b["base_cost_total"]) == 0)
                    or (
                        count == 0
                        and not state["exiting"]
                        and _residue_only(frame, scope, b, metrics)
                    )
                ),
                "invalid ending inventory",
            )
            row.update(open_positions=count, exit_pending=state["exiting"])
        months[scope] = [[m[k] for k in MONTH_FIELDS] for m in p["monthly"]]
    return summaries, months


def archive_match(new: dict[str, Any], old: dict[str, Any]) -> None:
    """Compare all legacy fields, allowing only the deliberately retired ratio and schema."""

    def strip(row: dict[str, Any]) -> dict[str, Any]:
        def scope(s: dict[str, Any]) -> dict[str, Any]:
            def period(p: dict[str, Any]) -> dict[str, Any]:
                return {
                    k: v for k, v in p.items() if k not in ("profit_factor", "profit_factor_status")
                }

            return {
                **s,
                "overall": period(s["overall"]),
                "monthly": [period(p) for p in s["monthly"]],
            }

        perf = row["performance"]
        return {
            **{k: v for k, v in row.items() if k not in ("balances", "performance", "detail")},
            "performance": {
                **{k: v for k, v in perf.items() if k not in ("schema", "total", "venues")},
                "total": scope(perf["total"]),
                "venues": [scope(s) for s in perf["venues"]],
            },
        }

    a, b = strip(new), strip(old)
    require(a.keys() == b.keys(), f"{new['id']}: top-level archived result fields differ")
    for key, value in a.items():
        require(value == b[key], f"{new['id']}: mismatch in archived {key}")
    if "detail" in old:
        require(new.get("detail") == old["detail"], "monthly drawdown differs from archive")


def write_hours(
    catalog: DetailCatalog,
    path: Path,
    summaries: dict[str, Any],
    cid: str,
    check_resources: Callable[[], None] | None = None,
) -> None:
    # Each tick's open/close are often identical to an adjacent edge or previous close.
    # Keep a small cache of immutable, exact number conversions for this scan only.
    number = lru_cache(maxsize=4096)(Fraction)
    pending: dict[str, list[Any]] = {s: [] for s in summaries}
    last: dict[str, int] = {}
    peak: dict[str, Fraction] = {}

    def flush(s: str) -> None:
        block = pending[s]
        catalog.put("hours", s, block[0][0] // (168 * HOUR), {"data": block})
        block.clear()

    for index, row in enumerate(_raw_frames(path)):
        if check_resources is not None and index % 128 == 0:
            check_resources()
        if row.get("kind") != "balance_hour_v1":
            continue
        label = row["scope"]
        require(label == "all" or label.startswith("venue:"), "unknown candle scope")
        s = "total" if label == "all" else label.removeprefix("venue:")
        summary = summaries[s]
        t, bars = row["hour_ms"], row["ohlc"]
        require(
            ("config_id" not in row or row["config_id"] == cid) and len(bars) == len(METRICS),
            "unexpected series config/metrics",
        )
        require(
            t % HOUR == 0
            and (last[s] + HOUR == t if s in last else t == summary["start_ms"] // HOUR * HOUR),
            "hourly candles missing, unordered or duplicate",
        )
        if pending[s] and last[s] // (168 * HOUR) != t // (168 * HOUR):
            flush(s)
        for edges in bars:
            require(len(edges) == 4, "invalid candle width")
            opening, high, low, closing = map(number, edges)
            require(low <= opening <= high and low <= closing <= high, "invalid candle extrema")
        for side in ("base_cost", "quote"):
            total, free, used = (
                bars[METRICS.index(f"{side}_{part}")] for part in ("total", "free", "used")
            )
            require(
                all(number(total[i]) == number(free[i]) + number(used[i]) for i in (0, 3)),
                f"{side} hourly opening/closing balances do not reconcile",
            )
        maximum = number(bars[-1][1])
        peak[s] = max(peak.get(s, maximum), maximum)
        last[s] = t
        pending[s].append([t, bars])
    for s, summary in summaries.items():
        if not summary["minutes"]:
            require(s not in last, "unexpected candles without coverage")
            continue
        require(
            last.get(s) == (summary["end_ms"] - 1) // HOUR * HOUR
            and peak[s] == Fraction(summary["spent_max"]),
            "hourly coverage or spent peak mismatch",
        )
        for metric, bar in zip(METRICS, pending[s][-1][1], strict=True):
            shift = (
                Fraction(summary["capital"])
                if metric in ("quote_free", "quote_total")
                else Fraction(0)
            )
            require(
                Fraction(bar[-1]) + shift == Fraction(summary[metric]),
                "last candle differs from totals: " + metric,
            )
        flush(s)


def write_shard(
    directory: Path,
    frames: Iterable[dict[str, Any]],
    first: int,
    identity: dict[str, Any],
    series: Path | None,
    compare: Callable[[dict[str, Any]], None] | None = None,
    resource_root: Path | None = None,
    extra: Callable[[DetailCatalog, int, dict[str, Any], dict[str, Any], dict[str, Any]], None]
    | None = None,
) -> int:
    last_check = 0.0

    def budget(*, force: bool = False) -> None:
        nonlocal last_check
        now = time.monotonic()
        if resource_root is not None and (force or now - last_check >= 1.0):
            runner.check_resources(
                runner.resource_observation(resource_root, os.getpid()), runner.LIMITS
            )
            last_check = now

    budget(force=True)
    directory.mkdir(parents=True, exist_ok=False)
    tables: dict[str, list[dict[str, Any]]] = {}

    def flush(cat: DetailCatalog, start: int) -> None:
        for scope, values in tables.items():
            fields = list(values[0])
            cat.put(
                "table",
                scope,
                start,
                {"fields": fields, "rows": [[r[k] for k in fields] for r in values]},
            )
        tables.clear()

    with closing(DetailCatalog(directory, create=True)) as cat:
        count, start = 0, first
        for ordinal, frame in enumerate(frames, first):
            if compare:
                compare(frame)
            summary, months = financial_rows(frame)
            if count % 32 == 0:
                budget()
            for scope, row in summary.items():
                tables.setdefault(scope, []).append(row)
            cat.put("months", "total", ordinal, {"scopes": months})
            cat.put(
                "binding",
                "total",
                ordinal,
                {
                    "config_id": frame["id"],
                    "trade_hash": frame["trade_hash"],
                    "pairs": frame["pair_fingerprint"],
                },
            )
            if extra is not None:
                extra(cat, ordinal, frame, summary, months)
            if series is not None:
                require(count == 0, "hourly detail requires exactly one configuration")
                write_hours(cat, series, summary, frame["id"], budget)
            count += 1
            if count % 128 == 0:
                flush(cat, start)
                start = ordinal + 1
        if tables:
            flush(cat, start)
        require(count > 0, "no accounting results")
        budget(force=True)
        cat.commit(identity, complete=True)
    budget(force=True)
    return count
