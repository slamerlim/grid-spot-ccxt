"""Prepare read-only configuration cards from retained research publications."""

from __future__ import annotations

import argparse
import fcntl
import os
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import msgpack  # type: ignore[import-untyped]

from scripts import research_sweep as run
from scripts.research_accounting_output import financial_rows, require
from scripts.research_sweep_binary import engine_results
from scripts.research_sweep_matrix import check_balance_summary
from scripts.results_accounting import HOUR, METRICS, MONTH_FIELDS, RP_30D_FIELDS, verified
from scripts.results_gallery import (
    BUY_GRACE_INFO,
    BUY_GRACE_SCHEMA,
    BUY_GRACE_VIEW,
    Gallery,
    Writer,
    encode_curve,
    pct,
    validate,
)
from scripts.results_viewer_jobs import DetailCatalog

Row = dict[str, Any]
RUNS = Path("/opt/grid-runs")
STATS = (
    "minutes",
    "spent_max",
    *RP_30D_FIELDS,
    "rp",
    "profit_closed",
    "total_pnl",
    "max_drawdown",
    "fees",
    "buy_count",
    "sell_count",
    "open_positions",
    "sharpe",
    "sortino",
    "spent",
)
PARAMS = ("step_pct", "tp_pct", "exchange_tp_pct", "global_tp_pct", "buy_floor_pct")
RULE_FLAGS = (
    "reprice_sell_on_scope_tp_v1",
    "hourly_pending_sell_reprice_v1",
    "reprice_on_each_observation_v1",
    "reprice_sell_on_new_minute_v1",
    "grid_buy_policy_v2",
    "delay_buy_1m_v1",
    "observed_bars_v1",
    "review_pending_sell_once_after_day_v1",
    "keep_accepted_sell_on_scope_tp_v1",
    "review_pending_sell_once_after_hour_v1",
    "pending_sell_reprice_minutes_v1",
    "release_closed_pairs_on_venue_tp_v1",
    "release_closed_pairs_on_global_tp_v1",
    "selection_review_minutes",
    "execution_model",
    "intraminute_order_v1",
    "fill_crossing_v1",
    "entry_model",
)
GALLERY_HOME = RUNS / "results-viewer-ssh/catalog"


def date(ms: int) -> str:
    return datetime.fromtimestamp(ms // 1000, UTC).strftime("%Y-%m-%d")


def period_name(first: int, end: int) -> str:
    return date(first) + " — " + date(end - 1)


def hourly_balances(
    catalog: DetailCatalog, scope: str, row: Row, months: list[list[Any]]
) -> dict[int, dict[str, F]]:
    """Monthly closes and intra-hour free-base maxima from the original verified bars."""
    hours = (item for block in catalog.rows("hours", scope) for item in block["data"])
    result: dict[int, dict[str, F]] = {}
    capital = F(row["capital"])
    for month in months:
        start, end = month[:2]
        peak = F()
        for expected in range(start // HOUR * HOUR, end, HOUR):
            h = next(hours, None)
            if h is None or h[0] != expected:
                raise ValueError("missing or unordered balance hour")
            bars = dict(zip(METRICS, h[1], strict=True))
            high = F(bars["base_cost_free"][1])
            require(high >= 0, "negative free-base high")
            peak = max(peak, high)
        require(end > start, "empty hourly balance interval")
        last = {k: F(bars[k][3]) for k in METRICS if k not in ("rp", "equity")}
        last["quote_free"] += capital
        last["quote_total"] += capital
        require(
            last["quote_total"] == last["quote_used"] + last["quote_free"]
            and last["base_cost_total"] == last["base_cost_used"] + last["base_cost_free"]
            and 0 <= last["base_cost_free"] <= peak,
            "inconsistent hourly balance",
        )
        last["base_cost_free_max"] = peak
        result[end] = last
    require(next(hours, None) is None, "unbound balance hour")
    return result


def holding_stats(row: Row, exact_ms: F | None = None) -> Row:
    """Duration of each unit of purchase cost, including inventory still held at cutoff."""
    from scripts.stability_archive import held
    from scripts.venue_seats_report import principal_and_time

    if not row.get("buy_count") or not all(
        row.get(k) is not None for k in ("minutes", "spent_mean", "fees", "realized_gross", "spent")
    ):
        return {}
    principal, sampled = principal_and_time(row, row)
    result = held(principal, sampled * 60_000, exact_ms)
    return dict(holding_days=result["days"], holding_method=result["method"])


def event_times(venues: list[str], frame: Row) -> dict[str, F]:
    """Integrate the archived per-venue clocks, or use the original portfolio clock."""
    exact = {}
    if clocks := frame["aggregate_cycles"].get("monthly_holding_v1"):
        for i, v in enumerate(venues):
            exact[v] = sum((F(values[i][1]) for _, values in clocks), F())
        exact["total"] = sum(exact.values(), F())
    value = frame.get("portfolio_selection", {}).get("inventory_cost_minutes")
    if value is not None:
        ms = F(value) * 60_000
        require(exact.setdefault("total", ms) == ms, "different holding clocks")
    return exact


def scope_card(
    w: Writer,
    row: Row,
    values: list[list[Any]],
    reserve: dict[int, str],
    hourly: dict[int, dict[str, F]] | None = None,
    exact_ms: F | None = None,
) -> Row:
    cap, peak = F(row["capital"]), F(row["spent_max"])
    first_spent = F(0)
    closed = F(0)
    cash_change = F(0)
    pnl = F(0)
    buys = sells = 0
    end_time = None
    series = []
    nominal = []
    factor = 100 / peak if peak else None

    def view(q: F | None) -> float | None:
        return float(q * factor) if q is not None and factor is not None else None

    for v in values:
        m = dict(zip(MONTH_FIELDS, v, strict=True))
        first, end = m["start_ms"], m["end_ms"]
        require(first < end and (end_time is None or first >= end_time), "overlapping months")
        end_time = end
        spent, high = F(m["spent"]), F(m["peak_spent"])
        change = F(m["total_pnl"])
        pnl += change
        cash_change += F(m["realized_gross"]) - F(m["fees"])
        closed = cash_change + (spent - first_spent) / 500
        quotes = cap + cash_change - spent
        base = pnl - cash_change + spent
        used = F(reserve[end]) if end in reserve else None
        # No marked inventory implies no marked SELL reserve at that same close.
        base_used = None if base else F()
        # Strictly positive purchase prices and lot sizes: with zero peak cost,
        # zero closing inventory and no fills, no base could be free at any point.
        empty_month = (
            high == 0 and spent == 0 and base == 0 and m["buy_count"] == m["sell_count"] == 0
        )
        free_peak = F() if empty_month else None
        observed = hourly[end] if hourly is not None else None
        if observed is not None:
            require(
                observed["quote_total"] == quotes
                and observed["base_cost_total"] == base
                and observed["spent"] == spent,
                "monthly balance differs from original hours",
            )
            if used is not None:
                require(used == observed["quote_used"], "monthly quote reserve differs from hours")
            used = observed["quote_used"]
            base_used = observed["base_cost_used"]
            require(
                not empty_month or observed["base_cost_free_max"] == 0,
                "free base in an empty month",
            )
            free_peak = observed["base_cost_free_max"]
        if end == row["end_ms"]:
            final_used = F(row["quote_used"])
            require(used is None or used == final_used, "final reserve differs")
            used = final_used
            if row.get("base_cost_used") is not None:
                final_base_used = F(row["base_cost_used"])
                require(
                    base_used is None or base_used == final_base_used, "final SELL reserve differs"
                )
                base_used = final_base_used
            if base_used is not None and row.get("base_cost_free") is not None:
                require(base == base_used + F(row["base_cost_free"]), "final base balance differs")
            if row.get("quote_free") is not None:
                require(quotes == used + F(row["quote_free"]), "final quote balance differs")
        require(
            0 <= spent <= high <= peak
            and (used is None or 0 <= used <= quotes)
            and (base_used is None or 0 <= base_used <= base),
            "invalid balance",
        )
        buys += m["buy_count"]
        sells += m["sell_count"]
        balances = [
            closed,
            pnl,
            spent,
            high,
            quotes,
            quotes - used if used is not None else None,
            used,
            base,
        ]
        nominal.append((first, [change, *balances, base_used, free_peak]))
        points = [float(100 * change / high) if high else None, *(view(q) for q in balances)]
        points.extend([m["buy_count"], m["sell_count"], view(base_used), view(free_peak)])
        series.append((first, points))
    require(
        pnl == F(row["total_pnl"])
        and closed == F(row["rp"])
        and buys == row["buy_count"]
        and sells == row["sell_count"],
        "monthly accounting differs from verified totals",
    )
    if values:
        require(
            spent == F(row["spent"])
            and quotes == F(row["quote_total"])
            and pnl - cash_change + spent == F(row["base_cost_total"]),
            "final balance differs",
        )
    complete = bool(values) and all(v[2] for v in values)
    metrics = {k: row[k] for k in STATS if k in row}
    metrics.update(holding_stats(row, exact_ms))
    if complete:
        monthly = closed / len(values)
        metrics["monthly_rp_usdt"] = str(monthly)
        if peak:
            metrics["monthly_rp_pct"] = str(100 * monthly / peak)
    return dict(
        curve=w.blob(encode_curve(series)) if series else None,
        stats=metrics,
        money_curve=w.money_curve(nominal),
    )


def import_case(
    w: Writer,
    study: str,
    scenario: str,
    tables: Row,
    months: Row,
    binding: Row,
    params: Row,
    reserves: Row | None = None,
    signals: Row | None = None,
    native: str | None = None,
    wait: Row | None = None,
    hourly: Row | None = None,
    episodes: list[Row] | None = None,
    observations: Row | None = None,
    cost_ms: dict[str, F] | None = None,
    activity: Row | None = None,
) -> None:
    total = tables["total"]
    cid = total["config_id"]
    order = scenario.split("/")[-1]
    require(
        order in ("ohlc", "olhc")
        and cid == binding["config_id"]
        and total["trade_hash"] == binding["trade_hash"]
        and set(tables) == set(months),
        "unmatched portfolio or scenario",
    )
    # Eligibility is decided before encoding any series or allocating catalog space.
    if not months["total"]:
        return
    scopes = {
        v: scope_card(
            w,
            r,
            months[v],
            (reserves or {}).get(v, {}),
            hourly.get(v) if hourly else None,
            (cost_ms or {}).get(v),
        )
        for v, r in tables.items()
    }
    if wait is not None:
        require(set(wait["venues"]) == set(scopes) - {"total"}, "unmatched SELL wait scope")
        for venue, stats in {"total": wait["total"], **wait["venues"]}.items():
            scopes[venue]["sell_wait"] = stats
    if episodes is not None:
        for data in scopes.values():
            data["exit_episodes"] = []
        for exit_row in episodes:
            scopes[exit_row["scope"]]["exit_episodes"].append(exit_row)
    if observations:
        require(set(observations) == set(scopes), "unmatched observation scopes")
        for scope, data in observations.items():
            scopes[scope]["observations"] = data
    detail = dict(
        scopes=scopes,
        parameters=dict({k: total[k] for k in PARAMS}, **params),
        trade_hash=binding["trade_hash"],
        native=native,
    )
    if activity is not None:
        require(set(activity) == set(scopes) - {"total"}, "unmatched venue calendars")
        detail["activity"] = activity
    period = period_name(total["start_ms"], total["end_ms"])
    monthly = scopes["total"]["stats"].get("monthly_rp_pct")
    w.add(
        study,
        scenario,
        cid,
        period,
        order,
        params.get("eligible_pairs", binding["pairs"]["rows"]),
        detail,
        signals,
        float(F(monthly)) if monthly is not None else None,
        pct(total["total_pnl"], total["spent_max"]),
    )


def iter_table(c: DetailCatalog, venue: str) -> Iterator[Row]:
    for page in c.rows("table", venue):
        for r in page["rows"]:
            yield dict(zip(page["fields"], r, strict=True))


def read_shard(
    w: Writer, study: str, stage: str, folder: Path, sh: Row, params: Row, native: str | None = None
) -> int:
    for name, key in (("details.bin", "data_sha256"), ("details.sqlite", "index_sha256")):
        verified(folder / name, sh[key])
    with closing(DetailCatalog(folder)) as c:
        require(c.metadata("complete") is True, "uncommitted original shard")
        venues = [
            r[0]
            for r in c.connection.execute("select distinct scope from records where kind='table'")
        ]
        has_hours = "hours" in c.fields
        if has_hours:
            require(sh["end"] - sh["first"] == 1, "ambiguous hourly configuration")
        streams = [iter_table(c, v) for v in venues]
        risk = {x["id"]: x["selection"] for x in c.rows("risk", "total")}
        count = 0
        for rows in zip(
            c.rows("months", "total"), c.rows("binding", "total"), *streams, strict=True
        ):
            m, b, *stats = rows
            require(
                all(
                    t["config_id"] == b["config_id"] and t["trade_hash"] == b["trade_hash"]
                    for t in stats
                ),
                "original shard order or scope differs",
            )
            minutes = risk.pop(b["config_id"], {}).get("inventory_cost_minutes")
            import_case(
                w,
                study,
                stage,
                dict(zip(venues, stats, strict=True)),
                m["scopes"],
                b,
                params.get(b["config_id"], {}),
                cost_ms={"total": F(minutes) * 60_000} if minutes is not None else None,
                native=native,
                hourly={
                    venue: hourly_balances(c, venue, summary, m["scopes"][venue])
                    for venue, summary in zip(venues, stats, strict=True)
                }
                if has_hours
                else None,
            )
            count += 1
        require(not risk and count == sh["end"] - sh["first"], "incomplete original shard")
        return count


DAY_MS = 86_400_000


def saved_observations(frame: Row, venues: list[str]) -> Row:
    """Keep the engine's UTC extrema and day masks, never infer an execution time."""
    history = frame["performance"]
    series = {"total": history["total"], **{x["venue"]: x for x in history["venues"]}}
    totals = {"total": frame["total"], **{x["venue"]: x for x in frame["venues"]}}
    require(set(series) == set(totals) == {"total", *venues}, "wrong observation scopes")
    result: Row = {}
    for name, scope in series.items():
        peaks = []
        for month in scope["monthly"]:
            start, end = month["start_ms"], month["end_ms"]
            at = month.get("peak_spent_ms")
            if at:
                require(
                    start <= at < end and at % 60000 in (0, 1000, 2000, 3000), "wrong peak time"
                )
                peaks.append([start, at])
        result[name] = dict(peaks=peaks, drawdown_ms=totals[name].get("max_drawdown_ms") or None)

    masks = frame["aggregate_cycles"].get("monthly_trade_days_v1")
    if masks is not None:
        days = dict(masks)
        require(len(days) == len(masks), "duplicate trade calendar")
        # The file uses calendar-month offsets, even for venues that start mid-month.
        seen: set[tuple[int, int]] = set()
        require(all(len(v) == len(venues) for v in days.values()), "wrong trade calendar width")
        for i, venue in enumerate(venues):
            records = []
            for m in series[venue]["monthly"]:
                start, end = m["start_ms"], m["end_ms"]
                first_day = datetime.fromtimestamp(start // 1000, UTC).day - 1
                month = start - start % DAY_MS - first_day * DAY_MS
                seen.add((month, i))
                pair = [0, 0] if month not in days else days[month][i]
                valid = (1 << ((end - 1 - month) // DAY_MS + 1)) - (1 << first_day)
                for mask, side in zip(pair, ("buy_count", "sell_count"), strict=True):
                    require(
                        type(mask) is int
                        and mask & valid == mask
                        and bool(mask) == bool(m[side])
                        and mask.bit_count() <= m[side],
                        "trade days differ from monthly executions",
                    )
                if any(pair):
                    records.append([month, *pair])
            result[venue]["trade_days"] = records
        require(
            all(
                (month, i) in seen or pair == [0, 0]
                for month, row in masks
                for i, pair in enumerate(row)
            ),
            "trade outside venue history",
        )
    return result


def import_native(
    w: Writer,
    study: str,
    scenario: str,
    frame: Row,
    params: Row,
    venue_order: list[str],
    signals: Row | None,
    activity: Row | None = None,
) -> None:
    """Attach the same exact reservations and event clocks to monthly and daily cards."""
    check_balance_summary(frame)
    totals, months = financial_rows(frame)
    cycles = frame["aggregate_cycles"]
    reserves: Row = {}
    for ms, qs in cycles.get("month_end_reserves_v1", []):
        for v, q in zip(("total", *venue_order), qs, strict=True):
            reserves.setdefault(v, {})[ms] = q
    import_case(
        w,
        study,
        scenario,
        totals,
        months,
        dict(
            config_id=frame["id"],
            trade_hash=frame["trade_hash"],
            pairs=frame["pair_fingerprint"],
        ),
        params,
        reserves,
        signals,
        wait=cycles.get("tp_sell_wait_v1"),
        episodes=cycles.get("tp_exit_episodes_v1"),
        observations=saved_observations(frame, venue_order),
        cost_ms=event_times(venue_order, frame),
        activity=activity,
    )


def read_group(
    w: Writer,
    study: str,
    key: str,
    root: Path,
    receipt_sha: str,
    *,
    selected: dict[str, str] | None = None,
) -> int:
    paths = (root / "runs" / key / "verified.json", root / key / "verified.json")
    receipt_path = next(f for f in paths if f.is_file())
    receipt = run.read_json(verified(receipt_path, receipt_sha))
    ex = receipt["execution"]
    plan = run.read_json(verified(Path(ex["command"][-1]), ex["plan_sha256"]))
    eng = Path(ex["result_dir"])
    summary = run.read_json(verified(eng / "summary.json", ex["summary_sha256"]))
    require(
        summary["status"] in ("COMPLETE_DIAGNOSTIC", "COMPLETE", "COMPLETE_BATCH")
        and summary["audit"]["source_sha256_verified"]
        and not ex.get("cancelled")
        and ex.get("exit_code", 0) == 0,
        "unverified engine",
    )
    venue_order = summary["venue_order"]
    seen: set[str] = set()
    count = 0
    for cfg, frame in zip(plan["configurations"], engine_results(eng, summary), strict=True):
        require(cfg["id"] == frame["id"], "configuration binding differs")
        count += 1
        if selected is not None:
            from scripts.research_sweep_matrix import _digest

            if frame["id"] not in selected:
                continue
            require(
                frame["id"] not in seen and _digest(frame) == selected[frame["id"]],
                "selected native result differs",
            )
            seen.add(frame["id"])
        cyc = frame["aggregate_cycles"]
        signals = None
        if "monthly_tp_signals_v1" in cyc:
            starts = [m["start_ms"] for m in frame["performance"]["total"]["monthly"]]
            counts = dict(cyc["monthly_tp_signals_v1"])
            require(
                len(cyc["monthly_tp_signals_v1"]) == len(counts) and set(counts) <= set(starts),
                "unbound TP calendar",
            )
            width = len(venue_order) + 1
            reports = [counts.get(s, [0] * width) for s in starts]
            require(
                all(len(x) == width and all(type(v) is int and v >= 0 for v in x) for x in reports),
                "invalid signal counts",
            )
            signals = dict(
                months=starts,
                global_tp=[x[0] for x in reports],
                venues={v: [x[i] for x in reports] for i, v in enumerate(venue_order, 1)},
            )
        params = {**cfg, **{k: plan[k] for k in RULE_FLAGS if k in plan}}
        import_native(w, study, key, frame, params, venue_order, signals)
    require(count == summary["configuration_count"], "incomplete source frames")
    if selected is not None:
        require(seen == selected.keys(), "missing selected cases")
        return len(seen)
    return count


def verify_comparison(extra: Path, pub: Row) -> None:
    if "reused_controls" in pub:
        receipt = run.read_json(extra.parent / "report-receipt.json")
        require(
            receipt["status"] == "VERIFIED"
            and receipt["publication_sha256"] == run.sha256(extra)
            and receipt["trajectories"] == pub["total_cases"]
            and receipt["fresh"] == pub["cases"]
            and receipt["reused"] == len(pub["reused_controls"])
            and set(receipt["files"]) == {"RESULTS.md", "EXCHANGE_TRADES.md", "comparison.bin"},
            "unverified matrix comparison",
        )
        for name, sha in receipt["files"].items():
            verified(extra.parent / name, sha)


def from_publication(w: Writer, file: Path) -> int:
    pub = run.read_json(file)
    root = file.parent
    if pub.get("status") != "VERIFIED":
        return 0
    verify_comparison(file, pub)
    study = str(root.relative_to(RUNS))
    params: Row = {}
    n = 0

    def register() -> None:
        w.source(study, file)

    metadata: Row = {}
    if (root / "study.json").is_file() and pub.get("study_sha256"):
        metadata = run.read_json(verified(root / "study.json", pub["study_sha256"]))
    for k in ("configurations", "first", "extension"):
        roster = metadata.get(k)
        if isinstance(roster, list):
            params.update({c["id"]: c for c in roster if isinstance(c, dict) and "id" in c})
    for arm, meta in (
        metadata.get("arms", {}).items() if isinstance(metadata.get("arms"), dict) else []
    ):
        roster_path = root / "inputs" / (arm + ".bin")
        expected = (
            meta.get("roster_sha256") or meta.get("sha256") if isinstance(meta, dict) else None
        )
        if roster_path.is_file() and expected:
            raw = msgpack.unpackb(verified(roster_path, expected).read_bytes(), raw=False)
            params.update({c["id"]: c for c in raw})
    if pub.get("leader_parameters"):
        c = pub["leader_parameters"]
        params[c["id"]] = c
    for src, parts in (pub.get("scenarios") or pub.get("shards") or {}).items():
        if not isinstance(parts, list):
            continue
        for sh in parts:
            if (
                not isinstance(sh, dict)
                or not {"directory", "data_sha256", "index_sha256"} <= sh.keys()
            ):
                continue
            folder = root / sh["directory"]
            if not all((folder / k).is_file() for k in ("details.bin", "details.sqlite")):
                continue
            if n == 0:
                register()
            native = None
            if root.parent.name == "results-viewer-ssh" and pub.get("native_series"):
                native = "leader"
            if root.name == "hourly" and root.parent.name == "s08-t16-e08-g04":
                native = "s08"
            current_params = params
            receipt = folder / "verified.json"
            if receipt.is_file():
                ex = run.read_json(receipt).get("execution", {})
                if ex.get("command") and Path(ex["command"][-1]).is_file():
                    plan = run.read_json(verified(Path(ex["command"][-1]), ex["plan_sha256"]))
                    current_params = {
                        c["id"]: dict(c, **{k: plan[k] for k in RULE_FLAGS if k in plan})
                        for c in plan["configurations"]
                    }
            n += read_shard(w, study, src, folder, sh, current_params, native)
    if isinstance(pub.get("groups"), dict):
        for k, h in pub["groups"].items():
            if not isinstance(h, str) or len(h) != 64:
                continue
            if not any((d / k / "verified.json").is_file() for d in (root / "runs", root)):
                continue
            if n == 0:
                register()
            n += read_group(w, study, k, root, h)
    if pub.get("verified_cases_sha256"):
        cases = run.read_json(verified(root / "verified-cases.json", pub["verified_cases_sha256"]))
        parts = {
            x["directory"]: x
            for x in cases["cases"].values()
            if Path(x["directory"]).is_relative_to(root)
        }
        for path, x in sorted(parts.items()):
            if n == 0:
                register()
            ident = x["identity"]
            n += read_shard(
                w,
                study,
                ident["scenario"],
                Path(path),
                dict(x, **{k: ident[k] for k in ("first", "end")}),
                params,
            )
    if pub.get("schema") == "grid-s08-comparison-v1":
        for completed in sorted(root.glob("*/*/completed.json")):
            stage = completed.parent
            if stage.parent.name not in ("first", "extension"):
                continue
            fd = stage / "verified"
            ok = run.read_json(
                verified(fd / "verified.json", run.read_json(completed)["receipt_sha256"])
            )
            ident = ok["identity"]
            require(ident["study"] == pub["study_sha256"], "wrong S08 study")
            if n == 0:
                register()
            sh = dict(
                data_sha256=ok["files"]["details.bin"],
                index_sha256=ok["files"]["details.sqlite"],
                first=0,
                end=len(ident["ids"]),
            )
            n += read_shard(w, study, str(stage.relative_to(root)), fd, sh, params)
    if pub.get("schema") == BUY_GRACE_SCHEMA:
        from scripts.run_global_tp_release import read_binary

        view = read_binary(root / "comparison.bin", pub["results_sha256"])["view"]
        require(view["schema"] == BUY_GRACE_VIEW and n == pub["cases"], "unbound TP comparison")
        w.db.execute(
            "update sources set info=? where study=?", (BUY_GRACE_INFO + str(w.blob(view)), study)
        )
    return n


def publications() -> list[Path]:
    docs = [
        *RUNS.glob("*/publication.json"),
        *RUNS.glob("*/*/publication.json"),
        *RUNS.glob("results-viewer-ssh/s08-t16-e08-g04/*/publication.json"),
    ]
    return sorted(
        {
            p
            for p in docs
            if not any(
                s.startswith(".") or "fixture" in s or s.startswith("tp-sell-reprice-")
                for s in p.relative_to(RUNS).parts
            )
            and not (
                "s08-t16-e08-g04/monthly" in str(p)
                and (p.parent.parent / "hourly/publication.json").is_file()
            )
        }
    )


def prepare(stage: Path) -> None:
    w = Writer(stage, append=(stage / "index.sqlite").exists())
    for p in publications():
        existing = w.db.execute(
            "select sha from sources where study=?", (str(p.parent.relative_to(RUNS)),)
        ).fetchone()
        if existing:
            verified(p, existing[0])
            continue
        before = w.n
        from_publication(w, p)
        if before != w.n:
            w.flush()
            print(w.n, p.parent, flush=True)
    from scripts.results_gallery_archived import add_archives

    if not w.db.execute("select 1 from sources where info='archive-reports-complete'").fetchone():
        add_archives(w, RUNS)
        # Commit completed report imports as one unit; a failed attempt leaves no public rows.
        w.db.execute(
            "update sources set info='archive-reports-complete' where study="
            "(select study from sources where info='' order by rowid desc limit 1)"
        )
    w.close()


def finish(stage: Path, extra: Path | None, destination: Path) -> Path:
    w = Writer(stage, append=True)
    if extra:
        name = str(extra.parent.relative_to(RUNS))
        prior = w.db.execute("select sha from sources where study=?", (name,)).fetchone()
        if prior:
            verified(extra, prior[0])
        else:
            require(from_publication(w, extra) > 0, "empty verified new experiment")
        publication = run.read_json(extra)
        verify_comparison(extra, publication)
        added = w.db.execute("select count(*) from cases where study=?", (name,)).fetchone()[0]
        require(added > 0 and added == publication.get("cases", added), "incomplete extra study")
    w.finish()
    manifest = validate(stage, index_staging=True)
    require(
        manifest["rows"] > 0 and set(manifest["counts"]) == {"chart"},
        "no recoverable financial cards",
    )
    run.write_json(stage / "manifest.json", manifest)
    token = run.sha256(stage / "manifest.json")
    destination.mkdir(parents=True, exist_ok=True)
    for f in stage.iterdir():
        if f.stat().st_mode & 0o777 != 0o644:
            f.chmod(0o644)
    stage.chmod(0o755)
    edition = destination / token
    if edition.exists():
        require(validate(edition) == manifest, "existing edition differs")
    else:
        stage.rename(edition)
    run.write_json(destination / "current.json", {"edition": token})
    (destination / "current.json").chmod(0o644)
    return edition


def stage_extension(current: Gallery, stage: Path) -> None:
    """Copy the index only. Every prior chart pack stays immutable."""
    shutil.copyfile(current.directory / "index.sqlite", stage / "index.sqlite")
    for i, pack in enumerate(current.parts):
        if pack.stat().st_size:
            os.link(pack, stage / f"cards-{i:06d}.bin")
    (stage / "cards.bin").touch()


def extend(extra: Path, destination: Path) -> Path:
    """Append verified rows, sharing all previous binary chart packs by hard link."""
    with (destination / ".extend.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = Gallery(destination / "current.json")
        pub = run.read_json(extra)
        require(pub["status"] == "VERIFIED", "unverified additional study")
        verify_comparison(extra, pub)
        name = str(extra.parent.relative_to(RUNS))
        with closing(current.connect()) as db:
            existing = db.execute("select sha from sources where study=?", (name,)).fetchone()
            if existing:
                verified(extra, existing[0])
                require(
                    db.execute("select count(*) from cases where study=?", (name,)).fetchone()[0]
                    == pub["cases"],
                    "incomplete existing study",
                )
                return current.directory
        with tempfile.TemporaryDirectory(dir=destination, prefix=".extend-") as temp:
            stage = Path(temp)
            stage_extension(current, stage)
            return finish(stage, extra, destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("prepare", "finish", "extend"))
    parser.add_argument("stage", type=Path)
    parser.add_argument("--extra", type=Path)
    parser.add_argument("--destination", type=Path, default=GALLERY_HOME)
    args = parser.parse_args()
    if args.phase == "prepare":
        prepare(args.stage)
    elif args.phase == "extend":
        print(extend(args.stage, args.destination))
    else:
        print(finish(args.stage, args.extra, args.destination))
