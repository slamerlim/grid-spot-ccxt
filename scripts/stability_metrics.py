"""Reconcile LIMIT engine observations and joint daily balances on common UTC windows."""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction as F
from functools import lru_cache
from pathlib import Path
from types import ModuleType
from typing import Any

import numpy as np

from scripts import research_sweep as run
from scripts.portfolio_funding_design import month_edges, venue_spent
from scripts.portfolio_funding_tapes import BookTape, load_scopes, reference_peak
from scripts.portfolio_weight_neighbors import double_scope
from scripts.research_accounting_output import financial_rows, require
from scripts.research_daily import checked_signals
from scripts.research_sweep_binary import engine_results
from scripts.research_sweep_matrix import _digest
from scripts.results_accounting import DAY, METRICS, verified
from scripts.results_viewer_jobs import _raw_frames
from scripts.run_global_tp_release import EXPECTED, ORDERS, WINDOWS, summarize
from scripts.run_stability import ADD_POLICIES, B_WIDTHS, ladder_design
from scripts.shared_source_coverage import read_coverage
from scripts.stability_archive import SCOPES, SOURCE_DAYS
from scripts.tp_adaptive_panel import VENUES, monthly
from scripts.tp_minute_report import coverage

Row = dict[str, Any]
Daily = dict[str, list[list[Any]]]


@lru_cache(maxsize=65536)
def _f(raw: str) -> F:
    return F(raw)


def _cover(n: int) -> Row:
    full = read_coverage()
    if full is None:
        full = coverage(SOURCE_DAYS)
    return dict(
        months=full["months"][-n:],
        venues={k: v[-n:] for k, v in full["venues"].items()},
        observed_day_masks=full["observed_day_masks"][-n:],
    )


def _scientific_hash(plan: Row) -> str:
    # Match scientific_hash in sweep.cpp. Execution controls and paths are relocatable.
    ignored = {
        "output_dir",
        "threads",
        "block_bytes",
        "checkpoint_seconds",
        "resume",
        "stop_after_blocks",
        "runtime_limits",
        "duration_seconds",
        "scheduler",
        "max_timestamp_groups",
        "reader_buffer_records",
        "audit_threads",
        "progress_interval_ms",
        "keep_results",
        "summary_stdout",
        "trade_render_cache",
        "grid_level_cache",
        "selection_optimizations",
        "selection_profile",
        "tmpfs_frame_staging_v1",
    }
    body = {k: v for k, v in plan.items() if k not in ignored}
    for key in (
        "selection_features",
        "abn_features_v1",
        "wick_features_v1",
        "windows_features_v1",
        "wick_density_v1",
        "shadow_flags_v1",
        "usdt_counts_v1",
    ):
        if key in body:
            body[key] = {k: v for k, v in body[key].items() if k != "path"}
    feature = body.get("selection_features", {})
    if "parts" in feature:
        feature["parts"] = [{k: v for k, v in p.items() if k != "path"} for p in feature["parts"]]
    return _digest(body)


def _ohlc(bars: list[list[str]]) -> None:
    require(len(bars) == len(METRICS), "invalid balance width")
    for a, b, c, d in bars:
        require(_f(c) <= _f(a) <= _f(b) and _f(c) <= _f(d) <= _f(b), "invalid balance range")
    for i in (0, 3):
        eq, _, cash, free, used, base, idle, reserved, spent = [_f(x[i]) for x in bars]
        require(
            eq == cash + base
            and cash == free + used
            and base == idle + reserved
            and min(used, idle, reserved, spent) >= 0,
            "unbalanced snapshot",
        )


@dataclass
class _Slices:
    """Keep first open, last close and true extrema. Drawdown uses ordered phase marks."""

    daily: Daily = field(default_factory=lambda: {v: [] for v in SCOPES})
    last: dict[str, int] = field(default_factory=dict)
    peak: F = F()
    dd: F = F()

    def add(self, r: Row) -> None:
        scope, day, first, last = r["scope"], r["day_ms"], r["first_ms"], r["last_ms"]
        require(
            scope in SCOPES
            and day % DAY == 0
            and day <= first <= last < day + DAY
            and self.last.get(scope, -1) < first,
            "misordered joint slice",
        )
        self.last[scope] = last
        bar = r["ohlc"]
        _ohlc(bar)
        if scope == "total":
            low, high, dd = map(_f, (r["phase_low"], r["phase_high"], r["dd"]))
            require(low <= high and 0 <= dd <= high - low, "invalid phase drawdown")
            self.dd = max(self.dd, dd, self.peak - low)
            self.peak = max(self.peak, high)
        series = self.daily[scope]
        if series and series[-1][0] == day:
            for x, y in zip(series[-1][1], bar, strict=True):
                x[1] = max(x[1], y[1], key=_f)
                x[2] = min(x[2], y[2], key=_f)
                x[3] = y[3]
        else:
            series.append([day, bar])


def _book(f: Row, cover: Row, edges: list[int], window: str) -> Row:
    totals, periods = financial_rows(f)
    n = len(edges) - 1
    binding = dict(config_id=f["id"], trade_hash=f["trade_hash"], pairs=f["pair_fingerprint"])
    checked = summarize(totals["total"], periods["total"], binding, window)
    m = monthly(f, cover, n)
    require(
        len(m) == n
        and all(
            x["rp"] == y[1] and x["peak"] == y[2]
            for x, y in zip(m, checked["monthly"], strict=True)
        ),
        "monthly balance mismatch",
    )
    for j, venue in enumerate(VENUES):
        for field_name in ("buy", "sell"):
            require(
                sum(x[field_name + "s"][j] for x in m) == totals[venue][field_name + "_count"],
                "trade count mismatch",
            )
    fund = venue_spent(f, edges)
    return dict(
        frame=f,
        totals=totals,
        months=m,
        tape=BookTape(edges, m, fund),
        signals=[],
        daily={v: [] for v in SCOPES},
    )


def _daily_check(b: Row, edges: list[int]) -> None:
    cycles = b["frame"]["aggregate_cycles"]
    require("monthly_tp_signals_v1" in cycles, "missing monthly TP")
    b["tp"] = checked_signals(SCOPES, b["signals"], edges, cycles)["starts_utc"]
    for v in SCOPES:
        daily = b["daily"][v]
        s = b["totals"][v]
        expected = range(s["start_ms"] // DAY * DAY, s["end_ms"], DAY)
        require([t for t, _ in daily] == list(expected), "missing or duplicate single day")
        peak = max(_f(bar[8][1]) for _, bar in daily)
        require(peak == F(s["spent_max"]), "daily peak differs from final spent peak")
        for name, edges4 in zip(METRICS, daily[-1][1], strict=True):
            shift = F(s["capital"]) if name in ("quote_total", "quote_free") else F()
            require(_f(edges4[3]) + shift == F(s[name]), "wrong final balance")
        perf = b["frame"]["performance"]
        metrics = perf["total"] if v == "total" else perf["venues"][VENUES.index(v)]
        pnl = rp = F()
        for m in metrics["monthly"]:
            pnl += F(m["total_pnl"])
            rp += F(m["net_profit_closed"]) - F(m["net_loss_closed"])
            bars = daily[(m["end_ms"] - 1 - daily[0][0]) // DAY][1]
            require(
                (_f(bars[0][3]), _f(bars[1][3]), _f(bars[8][3])) == (pnl, rp, F(m["spent"])),
                "daily end disagrees with monthly accounts",
            )


def _activity(books: list[Row], weights: list[int]) -> Row:
    periods = list(zip(*(b["months"] for b in books), strict=True))
    venues: dict[str, Row] = {}
    active = [0] * len(periods)
    possible = [0] * len(periods)
    for j, v in enumerate(VENUES):
        buy: list[int] = []
        sell: list[int] = []
        days = sold = seen = eligible = 0
        for i, period in enumerate(periods):
            mask = period[0]["observed_days"][j]
            sale = 0
            for m in period:
                require(mask == m["observed_days"][j], "different observed calendars")
                sale |= m["trade_days"][j][1]
            require(sale & ~mask == 0, "SELL outside source history")
            days += mask.bit_count()
            sold += sale.bit_count()
            for series, field_name in ((buy, "buys"), (sell, "sells")):
                series.append(
                    sum(w * m[field_name][j] for m, w in zip(period, weights, strict=True))
                )
            traded = bool(buy[-1] + sell[-1])
            require(not traded or bool(mask), "trade without coverage")
            active[i] += traded
            possible[i] += bool(mask)
            seen += traded
            eligible += bool(mask)
        venues[v] = dict(
            buy=sum(buy),
            sell=sum(sell),
            days=days,
            sell_days=sold,
            active=seen,
            available=eligible,
            buy_months=buy,
            sell_months=sell,
        )
    rate = min(F(v["sell_days"], v["days"]) for v in venues.values() if v["days"])
    return dict(
        venues=venues,
        active=sum(active),
        available=sum(possible),
        monthly_active=active,
        monthly_available=possible,
        sell_pct=float(100 * rate),
    )


def _joint_peaks(books: list[Row], weight: int, edges: list[int]) -> dict[str, list[F]]:
    """Simultaneous phase peaks are independent of the daily bar generator."""
    ticks = np.asarray([(t - edges[0]) // 1000 for t in edges], dtype=np.uint32)
    out = {}
    for name, a, b in zip((*VENUES, "total"), books[0]["scopes"], books[1]["scopes"], strict=True):
        out[name] = reference_peak(a, b if weight == 1 else double_scope(b), ticks)
    return out


def _joint_check(books: list[Row], weight: int, daily: Daily, edges: list[int]) -> None:
    peaks = _joint_peaks(books, weight, edges)
    for v in SCOPES:
        # No trading before the first local observation. The joint observer may include
        # these all-zero days if it follows the portfolio clock rather than the venue.
        one, two = [{t: bars for t, bars in b["daily"][v]} for b in books]
        require(
            one.keys() == two.keys() and one.keys() <= {t for t, _ in daily[v]},
            "missing joint scope or day",
        )
        start = daily[v][0][0]
        require(
            [t for t, _ in daily[v]] == list(range(start, daily[v][-1][0] + DAY, DAY))
            and start >= edges[0]
            and daily[v][-1][0] < edges[-1],
            "invalid joint day calendar",
        )
        spent = F()
        high = [F() for _ in edges[:-1]]
        i = 0
        for t, bars in daily[v]:
            if t >= edges[i + 1]:
                while t >= edges[i + 1]:
                    i += 1
                high[i] = spent
            if t in one:
                require(
                    all(
                        _f(x[j]) == _f(a[j]) + weight * _f(b[j])
                        for x, a, b in zip(bars, one[t], two[t], strict=True)
                        for j in (0, 3)
                    ),
                    "joint open or close differs",
                )
            else:
                require(
                    t < min(one) and all(not _f(x) for col in bars for x in col),
                    "unmatched joint observation",
                )
            high[i] = max(high[i], _f(bars[8][1]))
            spent = _f(bars[8][3])
        require(high == peaks[v], "joint monthly spent differs from execution phases")


def _row(
    books: list[Row],
    weights: list[int],
    daily: Daily,
    drawdown: F,
    series: Path,
    family: str,
    seats: bool,
    delay: bool,
    n: int,
    order: str,
    edges: list[int],
) -> Row:
    """Combine independent books. A TP decision is counted once, including cloned C."""
    months = list(zip(*(b["months"] for b in books), strict=True))
    rp = [
        sum((F(m["rp"]) * w for m, w in zip(records, weights, strict=True)), F())
        for records in months
    ]
    peaks = []
    total = daily["total"]
    require(
        [t for t, _ in total] == list(range(edges[0], edges[-1], DAY)),
        "wrong total calendar",
    )
    for first, end in zip(edges[:-1], edges[1:], strict=True):
        i, j = (first - edges[0]) // DAY, (end - edges[0]) // DAY
        opening = _f(total[i - 1][1][8][3]) if i else F()
        peaks.append(max([opening] + [_f(bars[8][1]) for _, bars in total[i:j]]))
        require(
            _f(total[j - 1][1][1][3]) == sum(rp[: len(peaks)]),
            "monthly joint RP mismatch",
        )
    if len(books) == 1:
        require(
            peaks == [F(m["peak"]) for m in books[0]["months"]],
            "wrong single monthly peak",
        )
    peak = max(peaks)
    local = sum(max(_f(bar[8][1]) for _, bar in daily[v]) for v in VENUES)
    require(0 < peak <= local, "wrong portfolio peak")
    occupied = invested = F()
    for b, w in zip(books, weights, strict=True):
        occupied += w * sum(F(x) for m in b["months"] for x in m["cost_ms"])
        invested += w * sum(F(x) for m in b["months"] for x in m["purchases"])
    require(invested > 0, "missing BUY costs")
    holding = occupied / invested / DAY
    shock = max(_f(col[1]) - _f(col[2]) for _, bars in total for col in bars)
    closes = [F()] + [_f(bars[1][3]) for _, bars in total]
    best = max(y - x for x, y in zip(closes[:-1], closes[1:], strict=True))
    ids = [b["frame"]["id"] for b in books]
    capital = {
        v: str(sum(F(b["totals"][v]["capital"]) * w for b, w in zip(books, weights, strict=True)))
        for v in SCOPES
    }
    require(
        F(capital["total"]) == sum(F(capital[v]) for v in VENUES),
        "inconsistent capital",
    )
    return dict(
        id=f"{family}-{'seats' if seats else 'global'}-{'delay' if delay else 'normal'}",
        family=family,
        seats=seats,
        delay=delay,
        months=n,
        order=order,
        rp=str(sum(rp)),
        peak=str(peak),
        peak_sum=str(local),
        monthly_rp=list(map(str, rp)),
        monthly_peak=list(map(str, peaks)),
        hold_days=float(holding),
        exact_holding=str(holding),
        dd_pct=float(100 * drawdown / peak),
        shock_pct=float(100 * shock / peak),
        best_day_pct=float(100 * best / peak),
        best_day_rp=str(best),
        drawdown=str(drawdown),
        phases=[str(series.resolve())] * len(books),
        cids=ids,
        weights=weights,
        trade_hash=books[0]["frame"]["trade_hash"] if len(books) == 1 else "",
        daily=daily,
        quote_basis="raw_relative_to_zero",
        capital=capital,
        tp={v: sorted(t for b in books for t in b["tp"][v]) for v in SCOPES},
        **_activity(books, weights),
    )


def collect(folder: Path, months: int, order: str, policy: str | None = None) -> list[Row]:
    """Reconcile each native book and its declared simultaneous portfolios."""
    require(months in (12, 24) and order in ORDERS, "invalid stability window")
    window = "annual" if months == 12 else "continuous"
    engine = folder / "engine"
    cycles = folder.name.endswith("-cycles")
    adds = folder.name.endswith("-adds")
    ladder = folder.name.endswith("-ladder")
    width = folder.name.endswith("-width") or ladder
    shared = adds or width
    split = folder.name.endswith("-scopes") or cycles or shared
    count = len(B_WIDTHS) + 1 if width else 5 if adds else 12 if cycles else 8 if split else 6
    plan = run.read_json(folder / "plan.json")
    summary = run.read_json(engine / "summary.json")
    # The retired flag is evidence only. The plan hash and each native frame
    # must agree before we interpret a legacy fill tape.
    delay = plan.get("delay_buy_1m_v1", False)
    require(type(delay) is bool, "invalid archived BUY policy")
    single = plan.get("single_daily_v1") is True
    minute = plan.get("reprice_sell_on_new_minute_v1") is True
    require(not minute or single, "minute experiment requires independent books")
    independent = any("independent_minute_tp_cycles_v1" in cfg for cfg in plan["configurations"])
    require(not independent or minute, "independent TP requires minute study")
    if single:
        from scripts import stability_leaders as leaders
        from scripts import stability_minute as current

        group = folder.name.rsplit("-", 1)[-1]
        if minute:
            panel: ModuleType = current
            if independent:
                from scripts.stability_independent import resolve_panel

                panel = resolve_panel(plan, group, folder.parent)
                require(
                    summary["selection_bar_minutes"] == (30 if group == "standard" else 15)
                    and summary["selection_review_minutes"] == plan["selection_review_minutes"],
                    "different independent TP cadence",
                )
            else:
                panel.validate_plan(plan, group)
            expected = panel.configurations(group)
            require(
                all(
                    summary.get(k, False) is plan[k]
                    for k in (
                        "reprice_sell_on_new_minute_v1",
                        "reprice_sell_on_scope_tp_v1",
                        "release_closed_pairs_on_global_tp_v1",
                        "release_closed_pairs_on_venue_tp_v1",
                        "record_tp_sell_wait_v1",
                        "record_exit_episodes_v1",
                    )
                ),
                "wrong minute execution mode",
            )
        else:
            expected = leaders.configurations(group)
            require(
                plan["selection_review_minutes"] == (60 if group == "standard" else 15)
                and plan.get("observed_bars_v1", False) is (group != "complete")
                and plan["release_closed_pairs_on_global_tp_v1"] is True
                and all(
                    plan.get(k, False) is (group == "standard")
                    for k in (
                        "release_closed_pairs_on_venue_tp_v1",
                        "reprice_sell_on_scope_tp_v1",
                        "review_pending_sell_once_after_hour_v1",
                    )
                ),
                "wrong R10 exit settings",
            )
        arms = panel.BY_ID if minute else leaders.BY_ID
        count = len(expected)
        require(
            not split
            and policy == "skip"
            and summary.get("single_daily_v1") is True
            and "joint_daily_v1" not in plan
            and "shared_joint_right_v1" not in plan
            and plan["configurations"] == expected,
            "wrong single study settings",
        )
    require(
        summary["status"] == "COMPLETE_DIAGNOSTIC"
        and not summary["duration_stopped"]
        and summary["source_count"] == len(plan["sources"]) == 5212
        and summary["configuration_count"] == len(plan["configurations"]) == count
        and summary["plan_sha256"] == _scientific_hash(plan)
        and summary["processed_records"] == EXPECTED[window]
        and summary["audit"]["source_sha256_verified"]
        and tuple(summary["venue_order"]) == VENUES
        and (plan["start_ms"], plan["end_ms"]) == WINDOWS[window]
        and plan.get("intraminute_order_v1", "OHLC")
        == summary["intraminute_order_v1"]
        == order.upper()
        and plan["execution_model"] == summary["execution_model"] == "limit_orders_v1"
        and plan.get("stale_zero_tp_v1", False) is folder.name.endswith("-zero")
        and summary.get("stale_zero_tp_v1") == plan.get("stale_zero_tp_v1")
        and plan.get("grid_buy_policy_v2") == policy
        and policy in (None, "wait", "skip")
        and plan.get("shared_joint_right_v1", False) is shared
        and plan.get("joint_daily_v1", [])
        == (
            []
            if single
            else [[i, count - 1] for i in range(count - 1)]
            if shared
            else [[i, i + 1] for i in range(0, count, 2)]
            if split
            else [[1, 2], [4, 5]]
        )
        and (not split or (policy == "skip" and "stale_zero_tp_v1" not in plan))
        and summary["daily_balance_series_v1"]["tp_starts"],
        "incomplete or mismatched stability replay",
    )
    for name in ("portfolio_phases_v1", "daily_balance_series_v1"):
        desc = summary[name]
        series = verified(engine / "series.bin", desc["sha256"])
        require(
            desc["file"] == series.name and series.stat().st_size == desc["bytes"],
            "unbound series",
        )
    design = (
        ladder_design(plan["configurations"][3]["portfolio_selection_v1"]["top_k"])
        if ladder
        else [(k, 1) for k in B_WIDTHS]
    )
    design.append((14, 1))
    cov = _cover(months)
    edges = month_edges([{"month": m} for m in cov["months"]], plan["end_ms"])
    ids = []
    books = {}
    for i, (cfg, f) in enumerate(
        zip(plan["configurations"], engine_results(engine, summary), strict=True)
    ):
        cid = f["id"]
        mode = ("fresh", "venue", "portfolio", "zero")[i // 2] if split and not cycles else None
        seats = split or i < 3
        if single:
            arm = arms[cfg["id"]]
            seats = cfg["portfolio_selection_v1"].get("one_per_venue", False)
            mode = cfg.get("tp_freshness_v1")
            require(
                f.get("single_daily_v1") is True
                and f.get("selection_review_minutes", plan["selection_review_minutes"])
                == arm.review
                and all(
                    F(f[k]) == F(cfg[k])
                    for k in (
                        "step_pct",
                        "tp_pct",
                        "grid_depth_pct",
                        "exchange_tp_pct",
                        "global_tp_pct",
                    )
                )
                and all(
                    f.get(k) == cfg.get(k)
                    for k in (
                        "rank_exit_v1",
                        "addition_age_v1",
                        "global_minimum_restart_v1",
                        "independent_minute_tp_cycles_v1",
                        "resting_grid_buys_v1",
                        "young_five_buys_v1",
                    )
                )
                and f["portfolio_selection"]["score"] == "protected"
                and f["portfolio_selection"]["weight"] == "fixed",
                "unbound single strategy terms",
            )
        if shared:
            mode = "portfolio"
            top = 14 if i == count - 1 else design[i][0] if width else 18
            depth = design[i][1] if ladder else 1
            require(
                cfg.get("resting_grid_buys_v1", 1) == f.get("resting_grid_buys_v1", 1) == depth
                and ("resting_grid_buys_v1" in cfg) == (depth > 1)
                and (depth == 1 or cid.endswith(f"-q{depth}")),
                "unbound resting orders",
            )
            variant = ADD_POLICIES[i] if adds and i < 4 else "control"
            age = 1 if variant in ("day1", "both") else 30
            young = variant in ("young5", "both")
            require(
                F(cfg["exchange_tp_pct"]) == F(cfg["global_tp_pct"]) == 2
                and cfg.get("global_minimum_restart_v1") is True
                and f.get("global_minimum_restart_v1") is True
                and cfg.get("addition_age_v1")
                == f.get("addition_age_v1")
                == dict(days=age, resting_buy="cancel")
                and cfg.get("young_five_buys_v1", False) is young
                and f.get("young_five_buys_v1", False) is young
                and "max_additions_v1" not in cfg
                and cfg["portfolio_selection_v1"]["top_k"] == top
                and (not width or f"-k{top}-" in cid),
                "unbound addition rule",
            )
        if cycles:
            mode = "portfolio"
            level, venue, total = (("base", 3, 2), ("venue2", 2, 2), ("global3", 3, 3))[i // 4]
            restart = (i % 4) >= 2
            require(
                cid.endswith("-portfolio-" + level + ("-restart" if restart else "-wait"))
                and F(cfg["exchange_tp_pct"]) == venue
                and F(cfg["global_tp_pct"]) == total
                and cfg.get("global_minimum_restart_v1", False) is restart
                and f.get("global_minimum_restart_v1", False) is restart,
                "unbound global restart configuration",
            )
        # Older independent builds emitted neither a plan override nor a frame
        # policy. New builds explicitly bind the implicit global-only default.
        implicit_portfolio = (
            single
            and cfg.get("independent_minute_tp_cycles_v1") is True
            and "tp_freshness_v1" not in cfg
            and f.get("tp_freshness_v1") == "portfolio"
        )
        require(
            cfg["id"] == cid
            and cid not in books
            and cfg["portfolio_selection_v1"].get("one_per_venue", False) is seats
            and f["portfolio_selection"]["top_k"] == cfg["portfolio_selection_v1"]["top_k"]
            and f["portfolio_selection"].get("one_per_venue", False) is seats
            and f.get("max_additions_v1") == cfg.get("max_additions_v1")
            and f.get("first_buy_only_v1") is cfg.get("first_buy_only_v1")
            and f.get("delay_buy_1m_v1", False) is delay
            and (
                implicit_portfolio or f.get("tp_freshness_v1") == cfg.get("tp_freshness_v1") == mode
            )
            and f.get("stale_zero_tp_v1") == plan.get("stale_zero_tp_v1")
            and f.get("grid_buy_policy_v2") == policy,
            "unbound stability book",
        )
        ids.append(cid)
        books[cid] = _book(f, cov, edges, window)
    joint = {
        (ids[i], ids[j], w): _Slices() for i, j in plan.get("joint_daily_v1", []) for w in (1, 2)
    }
    sources = {src["id"] for src in plan["sources"]}
    require(len(sources) == 5212, "duplicate source")
    for r in _raw_frames(series):
        kind = r["kind"]
        if kind == "joint_slice_v1":
            joint[r["b"], r["c"], r["weight"]].add(r)
            continue
        b = books[r["config_id"]]
        if kind == "rank_sell_v1":
            require(
                "trigger" in b["frame"]["rank_exit_v1"]
                and r["source_id"] in sources
                and edges[0] <= r["entry_ms"] <= r["timestamp_ms"] < edges[-1]
                and "rank_sell_series_v1" in summary
                and summary["rank_sell_series_v1"]["sha256"] == desc["sha256"],
                "unbound rank SELL event",
            )
            continue
        if kind == "portfolio_phase_v1":
            b["tape"].feed(r)
            continue
        index = r["scope_index"]
        require(type(index) is int and 0 <= index < len(SCOPES), "unknown native scope")
        v = SCOPES[index]
        require(r["scope"] == ("all" if not index else "venue:" + v), "unbound daily scope")
        if kind == "balance_day_v1":
            _ohlc(r["ohlc"])
            b["daily"][v].append([r["day_ms"], r["ohlc"]])
        else:
            require(kind == "balance_tp_start_v1", "unknown daily observation")
            b["signals"].append((r["timestamp_ms"], v))
    result = []
    for i, cid in enumerate(ids):
        b = books[cid]
        b["scopes"] = load_scopes(b.pop("tape").finish())
        _daily_check(b, edges)
        result.append(
            _row(
                [b],
                [1],
                b["daily"],
                F(b["frame"]["total"]["max_drawdown"]),
                series,
                (panel.BY_ID[cid].family if minute else f"S{arms[cid].number:02d}")
                if single
                else ("C" if i == count - 1 else "B")
                if shared
                else "BC"[i % 2]
                if split
                else "ABC"[i % 3],
                books[cid]["frame"]["portfolio_selection"].get("one_per_venue", False),
                delay,
                months,
                order,
                edges,
            )
        )
    for (left, right, w), slices in joint.items():
        pair = [books[left], books[right]]
        _joint_check(pair, w, slices.daily, edges)
        if cycles and w == 1:
            continue
        result.append(
            _row(
                pair,
                [1, w],
                slices.daily,
                slices.dd,
                series,
                "BC1" + str(w),
                split or left == ids[1],
                delay,
                months,
                order,
                edges,
            )
        )
    if policy:
        for row in result:
            row["buy_policy"] = policy
            row["id"] = row["id"].rsplit("-", 1)[0] + "-" + policy
            if single:
                cid = row["cids"][0]
                row.update(id=cid, number=arms[cid].number)
                if minute:
                    if "tp_freshness_v1" in books[cid]["frame"]:
                        row["freshness"] = books[cid]["frame"]["tp_freshness_v1"]
                    row.update(
                        parent=panel.BY_ID[cid].parent,
                        venue_release=plan["release_closed_pairs_on_venue_tp_v1"],
                    )
                elif arms[cid].number in (14, 15):
                    episodes = books[cid]["frame"]["aggregate_cycles"]["tp_exit_episodes_v1"]
                    row.update(
                        freshness="portfolio",
                        exit_cycle="restart",
                        tp_level="venue2" if arms[cid].number == 14 else "base",
                        detached={
                            cid: sorted(
                                [p for e in episodes for p in e.get("detached", [])],
                                key=lambda p: (p[1], p[0]),
                            )
                        },
                    )
            if split:
                modes = {books[cid]["frame"]["tp_freshness_v1"] for cid in row["cids"]}
                require(len(modes) == 1, "mixed TP modes in portfolio")
                row["freshness"] = modes.pop()
                row["id"] += "-" + row["freshness"]
                if cycles or shared:
                    if shared:
                        idx = ids.index(row["cids"][0])
                        if width:
                            row["b_top_k"] = design[idx][0] if idx < count - 1 else 0
                            tag = f"k{row['b_top_k']}" if row["b_top_k"] else "control"
                            if ladder:
                                row["resting_buys"] = design[idx][1]
                                if row["b_top_k"]:
                                    tag += f"x{design[idx][1]}"
                        else:
                            tag = ADD_POLICIES[idx] if idx < 4 else "control"
                            row["add_policy"] = tag
                        row["tp_level"], row["exit_cycle"] = "venue2", "restart"
                        row["id"] += f"-venue2-{tag}-restart"
                    else:
                        tags = {tuple(k.rsplit("-", 2)[1:]) for k in row["cids"]}
                        require(len(tags) == 1, "mixed restart settings")
                        row["tp_level"], row["exit_cycle"] = tags.pop()
                        row["id"] += "-" + row["tp_level"] + "-" + row["exit_cycle"]
                    groups = {
                        cid: sorted(
                            [
                                pair
                                for e in books[cid]["frame"]["aggregate_cycles"][
                                    "tp_exit_episodes_v1"
                                ]
                                for pair in e.get("detached", [])
                            ],
                            key=lambda p: (p[1], p[0]),
                        )
                        for cid in row["cids"]
                    }
                    if row["exit_cycle"] == "restart":
                        row["detached"] = groups
                    else:
                        require(not any(groups.values()), "detached positions in control")
    return result
