"""Audit the saved daily USDT spot replays without changing the original archives.

Use python -m scripts.stability_archive DIRECTORY. The lookup key in the resulting
DetailCatalog is the original UID, or UID/scope for individual scope frames.
Indices in these frames are zero-based calendar day offsets from first_ms.
"""

from __future__ import annotations

import argparse
import struct
import tempfile
from collections import Counter, defaultdict
from collections.abc import Iterator, Sequence
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal as D
from decimal import Inexact, localcontext
from fractions import Fraction as F
from functools import lru_cache
from pathlib import Path
from statistics import median
from typing import Any

from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.research_daily import checked_signals
from scripts.research_sweep_binary import engine_results
from scripts.results_accounting import DAY, METRICS, verified
from scripts.results_daily import SCHEMA, editions
from scripts.results_gallery import DEFAULT, Gallery, counterpart, uid
from scripts.results_viewer_jobs import DetailCatalog, _raw_frames
from scripts.tp_minute_report import coverage
from scripts.venue_seats_report import VENUES

Row = dict[str, Any]
RUNS = Path("/opt/grid-runs")
DAILY = DEFAULT.parents[1] / "daily"
SELECTED = RUNS / "grid-daily-selected-20261216-MQRegOgo"
PILOT = RUNS / "grid-daily32-20261216-mcQIyylY" / "work"
SOURCE_DAYS = {
    "path": str(RUNS / "tp-turnover-days-24m-20261211/source-days.bin"),
    "sha256": "b97ed3683d1e54660721bfb7d42bd31722f1660377336cabf39b2455dbd6a61b",
}
SCOPES = ["total", *VENUES]
DATES = {12: 1761955200000, 24: 1730419200000}


def day(ms: int) -> str:
    return datetime.fromtimestamp(ms // 1000, UTC).date().isoformat()


def runs(indices: list[int]) -> list[list[int]]:
    """All ties, inclusive. Do not collapse separated hits into a fake plateau."""
    intervals: list[list[int]] = []
    for i in indices:
        if intervals and intervals[-1][1] == i - 1:
            intervals[-1][1] = i
        else:
            intervals.append([i, i])
    return intervals


def turns(values: list[int], dates: list[int]) -> list[list[int]]:
    """Interior turning points of closes. No direction assumed across missing days."""
    out = []
    start = 0
    for i in range(1, len(values)):
        if dates[i] != dates[i - 1] + 1:
            start = i
        elif values[i] != values[start]:
            if start and dates[start - 1] + 1 == dates[start]:
                sign = 1 if values[start] > values[start - 1] else -1
                if (values[i] - values[start]) * sign < 0:
                    out.append([dates[start], dates[i - 1], sign])
            start = i
    return out


def underwater(closes: list[int], dates: list[int], scale: int) -> list[list[Any]]:
    """Peak date, first underwater close, first deepest close, recovery date, drawdown."""
    result: list[list[Any]] = []
    peak = worst = 0
    start = trough = peak_day = -1
    for i, x in zip(dates, closes, strict=True):
        if x >= peak:
            if worst:
                result.append([peak_day, start, trough, i, str(F(worst, scale))])
                worst = 0
            peak, peak_day = x, i
        elif peak - x > worst:
            if not worst:
                start = i
            worst, trough = peak - x, i
    if worst:
        result.append([peak_day, start, trough, None, str(F(worst, scale))])
    return result


def extremes(bars: Sequence[tuple[int, ...]], dates: list[int], scale: int, shift: int = 0) -> Row:
    """Level hits include intraday lows/highs. Changes use the prior close, not the open."""

    def hits(xs: list[int], value: int, offset: int = 0) -> list[Any]:
        return [
            str(F(value + offset, scale)),
            runs([dates[i] for i, x in enumerate(xs) if x == value]),
        ]

    highs = [x[1] for x in bars]
    lows = [x[2] for x in bars]
    closes = [x[3] for x in bars]
    widths = [x[1] - x[2] for x in bars]
    changes = [x - y for x, y in zip(closes, [0] + closes[:-1], strict=True)]
    absolute = sorted(map(abs, changes))
    q1, q3 = absolute[(len(absolute) - 1) // 4], absolute[(3 * len(absolute) - 1) // 4]
    threshold = q3 + 3 * (q3 - q1)
    return dict(
        low=hits(lows, min(lows), shift),
        high=hits(highs, max(highs), shift),
        widest=hits(widths, max(widths)),
        worst=hits(changes, min(changes)),
        best=hits(changes, max(changes)),
        turns=turns(closes, dates),
        outliers=runs([dates[i] for i, x in enumerate(changes) if abs(x) > threshold]),
        threshold=str(F(threshold, scale)),
        flat_iqr=q3 == q1,
    )


def held(principal: F, sampled: F, precise: F | None) -> Row:
    """A BUY's model timestamp is minute + 0..3 s, as is its SELL or the cutoff.

    Rounding both endpoints down to minutes changes any lot's duration by at
    most three seconds. The same bound holds for their cost-weighted mean.
    """
    require(principal >= 0 and sampled >= 0, "invalid holding")
    if precise is not None:
        require(
            precise >= 0 and abs(precise - sampled) <= 3000 * principal,
            "cost-time integral differs from minute sampler",
        )
    if not principal:
        require(not sampled, "exposure without purchases")
        return dict(days=None, method="no_purchases")
    value = precise if precise is not None else sampled
    return dict(
        days=str(value / principal / DAY),
        method="event" if precise is not None else "minute_bound_3s",
    )


def liquidity(frame: Row, cover: Row, n: int) -> dict[str, Row]:
    """Use observations of the actual venue, including partial months and open remainders."""
    cycles = frame["aggregate_cycles"]
    exact = cycles.get("monthly_holding_v1")
    days = cycles.get("monthly_trade_days_v1")
    masks = dict(days or [])
    rows: dict[str, Row] = {}
    perf = frame["performance"]
    months = perf["total"]["monthly"]
    require(len(months) == n and len(masks) == len(days or []), "ambiguous calendar")
    spent_time = F(frame["portfolio_selection"]["inventory_cost_minutes"]) * 60000
    integral = F()
    for j, venue in enumerate(SCOPES):
        v = j - 1
        raw = frame["total"] if not j else frame["venues"][v]
        bal = frame["balances"]["total"] if not j else frame["balances"]["venues"][v]
        stats = perf["total"] if not j else perf["venues"][v]
        require(all(x.get("venue", "total") == venue for x in (raw, bal, stats)), "venue order")
        paid = (500 * F(raw["fees"]) - F(raw["realized_gross"]) + F(raw["spent"])) / 2
        sampled = F(bal["spent_mean"]) * bal["minutes"] * 60000
        occupied = spent_time if not j else None
        if j and exact is not None:
            require(
                len(exact) == n and sum(F(m[v][0]) for _, m in exact) == paid, "holding purchases"
            )
            occupied = F(sum(F(m[v][1]) for _, m in exact))
            integral += occupied
        by_month = {day(m["start_ms"])[:7]: m for m in stats["monthly"]}
        trades = []
        observed: list[int] = []
        for i, m in enumerate(months):
            label = day(m["start_ms"])[:7]
            require(label == cover["months"][i - n], "calendar shift")
            mask = (
                cover["observed_day_masks"][i - n][v]
                if j
                else (1 << ((m["end_ms"] - m["start_ms"]) // DAY)) - 1
            )
            offset = (m["start_ms"] - bal["start_ms"] // DAY * DAY) // DAY
            observed.extend(offset + d for d in range(mask.bit_length()) if mask >> d & 1)
            vm = by_month.get(label, {})
            nb, ns = vm.get("buy_count", 0), vm.get("sell_count", 0)
            require(bool(mask) or nb + ns == 0, "trade outside coverage")
            bm = sm = None
            if j and days is not None:
                bm, sm = masks.get(m["start_ms"], [[0, 0]] * 7)[v]
                require(
                    not (bm | sm) & ~mask
                    and bool(nb) == bool(bm)
                    and bool(ns) == bool(sm)
                    and bm.bit_count() <= nb
                    and sm.bit_count() <= ns,
                    "trade mask mismatch",
                )
            trades.append([label, mask, nb, ns, bm, sm])
        require(
            sum(r[2] for r in trades) == raw["buy_count"]
            and sum(r[3] for r in trades) == raw["sell_count"],
            "monthly fills",
        )
        rows[venue] = dict(
            buy=raw["buy_count"],
            sell=raw["sell_count"],
            purchases=str(paid),
            active=sum(b + s > 0 for _, _, b, s, _, _ in trades),
            possible=sum(bool(a) for _, a, *_ in trades),
            sell_days=sum(t[5].bit_count() for t in trades) if j and days is not None else None,
            holding=held(paid, sampled, occupied),
            day_indices=observed,
            trades=trades,
            peak_ms=raw["peak_spent_ms"],
            dd_ms=raw["max_drawdown_ms"],
            dd=raw["max_drawdown"],
            spent_end=raw["spent"],
            longest_hold_ms=raw["longest_hold_ms"],
        )
    require(exact is None or integral == spent_time, "venue/portfolio time")
    for key in ["buy", "sell", "purchases", "spent_end"]:
        require(sum(F(rows[v][key]) for v in VENUES) == F(rows["total"][key]), "venue totals")
    return rows


def scope_bars(
    cat: DetailCatalog, key: str, summary: Row, scale: int
) -> list[list[tuple[int, ...]]]:
    """Decode a scope once in the engine's exact portfolio quanta."""

    @lru_cache(maxsize=8192)
    def units(x: str) -> int:
        a, b = x.split("/")
        q, r = divmod(scale, int(b))
        require(not r, "inexact conversion")
        return int(a) * q

    values: list[list[tuple[int, ...]]] = [[] for _ in METRICS]
    first = summary["start_ms"] // DAY
    for block in cat.rows("days", key):
        for stamp, bars in block["data"]:
            require(
                stamp == (first + len(values[0])) * DAY and len(bars) == len(values), "calendar"
            )
            for k, bar in enumerate(bars):
                o, h, low, c = map(units, bar)
                require(low <= o <= h and low <= c <= h, "invalid daily OHLC")
                values[k].append((o, h, low, c))
            for edge in (0, 3):
                equity, rp, cash, free, used, base, idle, reserved, spent = (
                    s[-1][edge] for s in values
                )
                require(
                    cash == free + used
                    and base == idle + reserved
                    and equity == cash + base
                    and 500 * (rp - cash) == 501 * spent,
                    "daily ledger disagreement",
                )
    require(
        len(values[0]) == (summary["end_ms"] + DAY - 1) // DAY - first
        and values[1][-1][3] == units(summary["rp"])
        and max(x[1] for x in values[8]) == units(summary["spent_max"]),
        "scope totals",
    )
    units.cache_clear()
    return values


def analyze(inputs: tuple[Path, Row, Row, Row, Row]) -> tuple[Row, dict[str, Row]]:
    folder, binding, info, frame, cover = inputs
    key = binding["uid"]
    bal = binding["scopes"]
    n = len(frame["performance"]["total"]["monthly"])
    require(n in DATES and DATES[n] == bal["total"]["start_ms"], "unrecognized period")
    scale = int(frame["performance"]["total"]["money_scale_denominator"])
    cycles = frame["aggregate_cycles"]
    original = cycles.get("tp_exit_episodes_v1")
    activity = liquidity(frame, cover, n)
    with closing(DetailCatalog(folder)) as cat:
        signals = next(cat.rows("tp", key), None)
        starts = signals["starts_utc"] if signals is not None else None
        if original is not None:
            stamps = [(x["start_ms"], x["scope"]) for x in original]
            edges = [m["start_ms"] for m in frame["performance"]["total"]["monthly"]]
            recovered = checked_signals(SCOPES, stamps, edges + [bal["total"]["end_ms"]], cycles)
            require(signals is None or signals == recovered, "TP timestamps differ")
            starts = recovered["starts_utc"]
        if starts is not None:
            require(
                not any(set(starts["total"]).intersection(starts[v]) for v in VENUES),
                "TP counted twice",
            )
        rows = {}
        residual: list[list[int]] = []
        for j, venue in enumerate(SCOPES):
            a = activity[venue]
            meta = bal[venue]
            bars = scope_bars(cat, key + "/" + venue, meta, scale)
            first = meta["start_ms"] // DAY * DAY
            dates = a.pop("day_indices")
            require(0 <= dates[0] <= dates[-1] < len(bars[0]), "bad market coverage")
            if not j:
                residual = [[b[3] for b in seq] for seq in bars]
            else:
                offset = (first - DATES[n]) // DAY
                for z, seq in enumerate(bars):
                    for i, b in enumerate(seq):
                        residual[z][offset + i] -= b[3]
            stats = frame["performance"]["total" if not j else "venues"]
            pnl = rp = F()
            for m in (stats if not j else stats[j - 1])["monthly"]:
                end = (m["end_ms"] - 1 - first) // DAY
                pnl += F(m["total_pnl"])
                rp += F(m["net_profit_closed"]) - F(m["net_loss_closed"])
                require(
                    bars[0][end][3] == pnl * scale
                    and bars[1][end][3] == rp * scale
                    and bars[8][end][3] == F(m["spent"]) * scale,
                    "monthly reconciliation",
                )
            shift = F(meta["capital"]) * scale
            require(shift.denominator == 1, "inexact capital")
            series = {}
            for z, name in enumerate(METRICS):
                series[name] = extremes(
                    [bars[z][i] for i in dates], dates, scale, int(shift) if z in (2, 3) else 0
                )
            episodes = underwater([bars[0][i][3] for i in dates], dates, scale)
            require(all(F(x[-1]) <= F(a["dd"]) for x in episodes), "closing DD above engine DD")
            rp_days = sorted((bars[1][i][3] - (bars[1][i - 1][3] if i else 0), i) for i in dates)
            best = sum(x for x, _ in rp_days[-5:])
            rows[venue] = dict(
                first_ms=first,
                covered_days=len(dates),
                calendar_days=len(bars[0]),
                activity=a,
                stats=meta,
                signals=starts[venue] if starts is not None else None,
                extremes=series,
                underwater=episodes,
                best5_rp=str(F(best, scale)),
            )
    require(not any(any(xs) for xs in residual), f"daily closing sums {key}")
    info.update(
        months=n,
        pack=folder.name,
        trade_hash=binding["trade_hash"],
        signal_source="journal"
        if signals is not None
        else "episodes"
        if original is not None
        else None,
    )
    return info, rows


def inputs(tokens: list[str]) -> Iterator[tuple[Path, Row, Row, Row, Row]]:
    """Join each daily pack to the exact original engine packet, including the two pilots."""
    folders = {
        run.sha256(p): p.parent
        for d in (PILOT, SELECTED / "raw", SELECTED / "next/raw")
        for p in d.glob("*/execution.json")
    }
    gallery = Gallery(DEFAULT)
    cover = coverage(SOURCE_DAYS)
    seen = set()
    with closing(gallery.connect()) as db:
        for token in tokens:
            folder = DAILY / token
            manifest = run.read_json(verified(folder / "manifest.json", token))
            ident = manifest["identity"]
            require(
                manifest["schema"] == SCHEMA and manifest["metrics"] == list(METRICS), "pack schema"
            )
            for name in ("details.bin", "details.sqlite"):
                verified(folder / name, manifest["files"][name])
            with closing(DetailCatalog(folder)) as cat:
                require(
                    cat.metadata("complete") and cat.metadata("identity") == ident,
                    "incomplete pack",
                )
                bindings = {x["trade_hash"]: x for x in cat.rows("binding")}
                require(
                    len(bindings)
                    == cat.connection.execute(
                        "SELECT count(*) FROM records WHERE kind='binding'"
                    ).fetchone()[0],
                    "duplicate pack trade hash",
                )
            packet = folders[ident["execution"]]
            execution = run.read_json(verified(packet / "execution.json", ident["execution"]))
            summary = run.read_json(
                verified(packet / "engine/summary.json", execution["summary_sha256"])
            )
            require(
                summary == execution["summary"]
                and summary["configuration_count"] == len(bindings)
                and summary["venue_order"] == list(VENUES)
                and summary["source_count"] == 5212
                and summary["audit"]["source_sha256_verified"]
                and summary["daily_balance_series_v1"]["sha256"] == ident["series"]
                and execution["binary_sha256"] == summary["build_sha256"] == ident["binary"]
                and summary["execution_model"] == "limit_orders_v1",
                "wrong native execution",
            )
            for f in engine_results(packet / "engine", summary):
                b = bindings.pop(f["trade_hash"])
                k = b["uid"]
                r = db.execute(
                    "SELECT cases.*,sha,doc FROM cases JOIN sources USING(study) WHERE uid=?", (k,)
                ).fetchone()
                require(
                    r is not None
                    and k not in seen
                    and k == uid(r["study"], r["scenario"], f["id"])
                    and r["price_order"] == summary["intraminute_order_v1"].lower()
                    and r["pairs"] == summary["source_count"]
                    and r["sha"] == b["source"]
                    and b["source"] in manifest["parents"],
                    "wrong scenario or duplicate UID",
                )
                verified(Path(r["doc"]), r["sha"])
                card = gallery.blob(db, r["card"])
                require(
                    card["trade_hash"] == b["trade_hash"] and set(b["scopes"]) == set(SCOPES),
                    "wrong daily binding",
                )
                n = len(f["performance"]["total"]["monthly"])
                require(
                    summary["processed_records"]
                    == sum(sum(v[0] for v in m[-n:]) for m in cover["venues"].values()),
                    "source count",
                )
                for v in SCOPES:
                    x = card["scopes"][v]["stats"]
                    require(
                        all(F(x[a]) == F(b["scopes"][v][a]) for a in ("spent_max", "rp")),
                        "gallery money differs",
                    )
                seen.add(k)
                info = {
                    field: r[field] for field in ("uid", "study", "scenario", "cid", "price_order")
                }
                info.update(other=counterpart(dict(r)), parameters=card["parameters"])
                yield folder, b, info, f, cover
            require(not bindings, "missing native configurations")


def summarize(info: Row, scopes: dict[str, Row]) -> Row:
    p = scopes["total"]
    peak = F(p["stats"]["spent_max"])
    n = info["months"]
    rp = F(p["stats"]["rp"])
    require(peak > 0, "zero portfolio spent")
    best = F(p["extremes"]["rp"]["best"][0])
    date_hits = {
        name: [
            day(p["first_ms"] + i * DAY)
            for a, b in p["extremes"][metric][edge][1]
            for i in range(a, b + 1)
        ]
        for name, metric, edge in [
            ("best_rp", "rp", "best"),
            ("worst_rp", "rp", "worst"),
            ("best_equity", "equity", "best"),
            ("worst_equity", "equity", "worst"),
            ("peak_spent", "spent", "high"),
        ]
    }
    return dict(
        key=info["uid"],
        trade_hash=info["trade_hash"],
        other=info["other"],
        cid=info["cid"],
        study=info["study"],
        order=info["price_order"],
        months=n,
        days=p["calendar_days"],
        source=info["signal_source"],
        rp_pct=str(100 * rp / n / peak),
        rp_no_best=str(100 * (rp - best) / n / peak),
        rp_no_five=str(100 * (rp - F(p["best5_rp"])) / n / peak),
        share=str(100 * best / rp) if rp > 0 else None,
        holding=p["activity"]["holding"]["days"],
        dd=str(F(p["activity"]["dd"]) * 100 / peak),
        active=sum(scopes[v]["activity"]["active"] for v in VENUES),
        possible=sum(scopes[v]["activity"]["possible"] for v in VENUES),
        worst_rp=str(F(p["extremes"]["rp"]["worst"][0]) * 100 / peak),
        best_rp=str(best * 100 / peak),
        dates=date_hits,
        venues={
            v: [
                scopes[v]["activity"][field]
                for field in ("buy", "sell", "active", "possible", "sell_days")
            ]
            + [scopes[v]["covered_days"]]
            for v in VENUES
        },
    )


def build(destination: Path, workers: int) -> None:
    require(
        1 <= workers <= 32 and not destination.exists(),
        "new output directory and 1–32 workers required",
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    tokens = editions(DAILY)
    identity = dict(
        gallery=Gallery(DEFAULT).directory.name,
        daily=tokens,
        coverage=SOURCE_DAYS,
        schema="grid-daily-extremes-v1",
        code_sha256=run.sha256(Path(__file__)),
    )
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".archive-") as temp:
        folder = Path(temp)
        count = 0
        with (
            ProcessPoolExecutor(max_workers=workers) as pool,
            closing(DetailCatalog(folder, create=True)) as cat,
        ):
            from itertools import batched

            for batch in batched(inputs(tokens), workers * 3):
                for info, scopes in pool.map(analyze, batch):
                    k = info["uid"]
                    cat.put("case", k, 0, info)
                    for v, row in scopes.items():
                        cat.put("scope", k + "/" + v, 0, row)
                    cat.put("summary", k, 0, summarize(info, scopes))
                    count += 1
                print("checked", count, flush=True)
            require(
                count == 846
                and editions(DAILY) == tokens
                and Gallery(DEFAULT).directory.name == identity["gallery"],
                "incomplete or changed archive",
            )
            cat.commit(identity, complete=True)
        with closing(DetailCatalog(folder)) as cat:
            cases = list(cat.rows("summary"))
            require(
                cat.metadata("complete")
                and cat.metadata("identity") == identity
                and len(cases) == len({x["uid"] for x in cat.rows("case")}) == count
                and sum(1 for _ in cat.rows("scope")) == 8 * count,
                "archive readback",
            )
        report(folder, cases)
        files = {p.name: run.sha256(p) for p in folder.iterdir() if p.is_file()}
        run.write_json(
            folder / "manifest.json",
            dict(
                identity=identity,
                files=files,
                status="VERIFIED",
                cases=count,
                scopes=count * len(SCOPES),
                portfolio_days=sum(x["days"] for x in cases),
            ),
        )
        folder.rename(destination)


def report(folder: Path, cases: list[Row]) -> None:
    lines = [
        "# Дневная устойчивость GRID",
        "",
        "Исследовательские исполнения LIMIT по минутным свечам на 5 212 парах. "
        "Единица сравнения — запись одного прогона и одного порядка цен. "
        "Повторения одного пути и оба порядка не являются независимыми испытаниями.",
        "RP включает обе комиссии. Средний месячный RP в процентах равен 100 × RP "
        "/ число месяцев / одновременный пик spent портфеля. Начальные позиции пусты.",
    ]
    index = {r["key"]: r for r in cases}
    for n in DATES:
        sample = [r for r in cases if r["months"] == n]
        paired = [r for r in sample if r["order"] == "ohlc" and r["other"] in index]
        both = [r for r in paired if min(F(r["rp_pct"]), F(index[r["other"]]["rp_pct"])) >= 10]
        passed = [r for r in sample if F(r["rp_pct"]) >= 10]
        active = [r for r in passed if r["active"] == r["possible"]]
        lines += [
            "",
            f"## {n} мес. начиная с {day(DATES[n])}",
            "",
            f"Проверено {len(sample)} траекторий, из них OHLC "
            f"{sum(x['order'] == 'ohlc' for x in sample)}, OLHC "
            f"{sum(x['order'] == 'olhc' for x in sample)}. "
            f"Различных хешей сделок {len({r['trade_hash'] for r in sample})}. "
            f"Полных пар с обоими порядками с дневными данными в одном прогоне {len(paired)}, "
            f"обе оценки от 10% у {len(both)}. "
            f"Сигналы TP известны для {sum(r['source'] is not None for r in sample)} траекторий.",
            "",
            f"Порог 10% прошли {len(passed)} из {len(sample)}, из них {len(active)} "
            "торговали каждый доступный месяц на каждой бирже. "
            "При вычитании лучшего дня остаётся "
            f"{sum(F(x['rp_no_best']) >= 10 for x in sample)}, при вычитании пяти "
            f"лучших дней — {sum(F(x['rp_no_five']) >= 10 for x in sample)}. "
            "Это проверка чувствительности с прежним пиком spent и числом месяцев. "
            "Сделки не пересчитывались.",
            "",
            "Медианная доля лучшего дня в RP периода "
            f"{float(median(F(x['share']) for x in sample if x['share'])):.2f}%. "
            "Диапазон дневных изменений RP, % от пика spent, "
            f"от {float(min(F(x['worst_rp']) for x in sample)):.2f} "
            f"до {float(max(F(x['best_rp']) for x in sample)):.2f}.",
            "",
            "| Экстремум | Самая частая дата UTC | Число траекторий |",
            "|---|---|---:|",
        ]
        for k, label in [
            ("best_rp", "Рост RP"),
            ("worst_rp", "Снижение RP"),
            ("best_equity", "Рост Equity"),
            ("worst_equity", "Снижение Equity"),
            ("peak_spent", "Пик spent"),
        ]:
            dates = Counter(d for x in sample for d in x["dates"][k])
            high = max(dates.values())
            lines.append(
                f"| {label} | {', '.join(d for d in sorted(dates) if dates[d] == high)} | {high} |"
            )
        lines += [
            "",
            "Одинаковые экстремумы учитываются на каждой дате совпадения. "
            "Рост и снижение измерены между соседними закрытиями UTC.",
            "",
            "| Биржа | Дней с данными | Доступно месяцев | BUY | SELL | "
            "Медиана активных месяцев | Торговали во все доступные месяцы |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
        for v, name in VENUES.items():
            vs = [x["venues"][v] for x in sample]
            require(len({(t[3], t[5]) for t in vs}) == 1, "unaligned observation masks")
            lines.append(
                f"| {name} | {vs[0][5]} | {vs[0][3]} | {sum(t[0] for t in vs)} | "
                f"{sum(t[1] for t in vs)} | {median(t[2] for t in vs):g} | "
                f"{sum(t[2] == t[3] for t in vs)}/{len(vs)} |"
            )
        lines += [
            "",
            "Суммы BUY и SELL по сценариям включают повторные исполнения в разных "
            "траекториях. День с данными содержит хотя бы одну исходную запись. "
            "Активный месяц содержит хотя бы один BUY или SELL.",
            "",
            "| UID | Порядок | RP за месяц, % | Без лучшего дня, % | "
            "Удержание, дней | Просадка, % | Активные месяцы бирж |",
            "|---|---|---:|---:|---:|---:|---:|",
        ]
        for r in sorted(active or passed, key=lambda x: (F(x["holding"]), -F(x["rp_pct"])))[:5]:
            lines.append(
                f"| {r['key']} | {r['order'].upper()} | {float(F(r['rp_pct'])):.2f} | "
                f"{float(F(r['rp_no_best'])):.2f} | {float(F(r['holding'])):.2f} | "
                f"{float(F(r['dd'])):.2f} | {r['active']}/{r['possible']} |"
            )
        lines += [
            "",
            "Пять кратчайших удержаний среди траекторий от 10% "
            + ("с полным месячным покрытием." if active else "без полного месячного покрытия."),
        ]
    lines += [
        "",
        "## Детализация",
        "",
        "В details.bin хранятся точные значения, details.sqlite содержит индекс. "
        "Чтение через scripts.results_viewer_jobs.DetailCatalog. Ключи case и summary — UID, "
        "scope — UID/биржа либо UID/total. Все индексы дней от first_ms, начиная с нуля.",
        "",
        "Для каждой из девяти метрик low и high — границы дневных наблюдений "
        "с интервалами всех совпавших дат. widest — наибольший внутридневной размах. "
        "best и worst — изменения закрытия относительно предыдущего, включая первый день "
        "от пустого старта. Для quote_total и quote_free учтена исходная сумма. "
        "turns содержит [начало, конец, знак] локального плато закрытий. "
        "Плюс означает вершину. На разрывах направление не выводится. "
        "outliers содержит серии дней с абсолютным изменением выше Q3 + 3 × IQR. "
        "При flat_iqr порог малоинформативен. Эти метки не служат фильтром.",
        "",
        "underwater описывает просадки закрытий Equity от пика до восстановления. "
        "Поля — индекс пика (−1 до старта), начало просадки, первое дно, "
        "восстановление либо null, денежная глубина. "
        "Движок независимо сохранил внутридневные max drawdown и peak spent с модельным временем. "
        "Порядок остальных дневных H и L неизвестен. "
        "signals у total относится только к глобальному TP, у биржи только к локальному. "
        "Отсутствующий журнал обозначен null. Сигнал не доказывает исполнение.",
        "",
        "activity.trades содержит месяц, маску наблюдаемых дней, BUY и SELL, "
        "затем маски дней BUY и SELL либо null. Первый день — младший бит. "
        "Дни без наблюдений не участвуют в сравнении экстремумов биржи. "
        "Открытые остатки входят в удержание до конца горизонта. По портфелю "
        "оно вычислено как интеграл spent по времени / стоимость всех BUY. "
        "Для бирж без интеграла проверена оценка по spent_mean с погрешностью "
        "до трёх модельных секунд на вложенную единицу. "
        "Если покупок не было, удержание не определено.",
        "",
        "Балансы на открытиях и закрытиях согласованы с формулами учёта. "
        "Закрытия портфеля сверены по всем дням с суммами бирж, "
        "каждый месяц проверен по исходным итогам. "
        "Повторное использование валидационной истории и отбор по результату "
        "ограничивают переносимость оценок на будущие данные.",
    ]
    (folder / "REPORT.md").write_text("\n".join(lines) + "\n")


TRACE_SOURCE = "8aef06fcdca19ee27942d01fb4399a6f05ebe807cc553ddc05d8fbcd12a2c445"
EXAMPLE = "0011094bf0d56312f5389c0cf50f9e83"
CONTROL = ("b6c400972ec911393e13ebb9bd1e8ffa", "d6935901834d9f885c11c003aaa3ebc9")
UNRECORDED = {"83fd6ffd98928253f926beafd91e7fe0", "bc9ac8ed3e6acd2202ff2a91271d7071"}


@lru_cache(maxsize=16384)
def money(value: str) -> D:
    numerator, _, denominator = value.partition("/")
    return D(numerator) / D(denominator or "1")


class Phases:
    """Only the current open book and a small summary of each day live in memory."""

    def __init__(self, info: Row) -> None:
        self.info = info
        self.book: dict[str, tuple[D, D]] = {}
        self.spent = D(0)
        self.last = -1
        self.days: dict[int, Row] = {}
        self.bursts: Counter[int] = Counter()
        self.fills: list[list[Any]] = []

    def feed(self, row: Row) -> None:
        t = row["at"]
        require(t > self.last and t % 60000 in (0, 1000, 2000, 3000), "unordered phase")
        self.last = t
        ms = t // DAY * DAY
        if ms not in self.days:
            self.days[ms] = dict(
                buy=0,
                sell=0,
                rp=D(0),
                peak=D(0),
                spent=self.spent,
                max_n=0,
                largest_cost=D(0),
                largest=None,
                top_sell=None,
            )
        stats = self.days[ms]
        batch: dict[str, tuple[int, D]] = {}
        for name, buy, px, c in row["fills"]:
            price, change = money(px), money(c)
            cost, qty = self.book.get(name, (D(0), D(0)))
            self.spent += change
            if buy:
                require(change > 0 and price > 0, "invalid BUY")
                self.book[name] = cost + change, qty + change / price
                stats["buy"] += 1
                n, amount = batch.get(name, (0, D(0)))
                batch[name] = n + 1, amount + change
                net = D(0)
            else:
                require(change == -cost and cost > 0 and price > 0, "unmatched SELL")
                del self.book[name]
                stats["sell"] += 1
                net = (qty * price * 499 - cost * 501) / 500
                stats["rp"] += net
                if stats["top_sell"] is None or abs(net) > abs(stats["top_sell"][2]):
                    stats["top_sell"] = [name, t, net]
            if self.info["uid"] == EXAMPLE and (
                (name == "bingx:PROVE/USDT" and ms == 1754352000000)
                or (name == "bingx:SYNTBSC/USDT" and ms == 1790035200000)
            ):
                self.fills.append([t, name, buy, px, c, str(net)])
            if (
                self.info["uid"] in CONTROL
                and not buy
                and (
                    (name == "gate:TON5L/USDT" and t == 1760522460000)
                    or (name == "gate:TRUMP5S/USDT" and t == 1762158660000)
                )
            ):
                self.fills.append([t, name, buy, px, c, str(net)])
        require(self.spent == money(row["spent"]), "phase book does not reconcile")
        stats["spent"] = self.spent
        stats["peak"] = max(stats["peak"], self.spent)
        for name, (n, amount) in batch.items():
            self.bursts[n] += 1
            stats["max_n"] = max(stats["max_n"], n)
            if amount > stats["largest_cost"]:
                stats["largest_cost"] = amount
                stats["largest"] = [name, t, n]

    def check(self) -> Row:
        rp = spent = D(0)
        result: list[Any] = []
        first = DATES[24]
        with closing(DetailCatalog(DAILY / self.info["pack"])) as cat:
            for block in cat.rows("days", self.info["uid"] + "/total"):
                for ms, bars in block["data"]:
                    require(ms == first + len(result) * DAY, "calendar disagreement")
                    r = self.days.get(ms)
                    if r is not None:
                        rp += r["rp"]
                        spent = r["spent"]
                    require(
                        rp == money(bars[1][-1]) and spent == money(bars[-1][-1]),
                        "execution/day disagreement",
                    )
                    if r is None:
                        result.append(None)
                        continue
                    largest = r["largest"]
                    top = r["top_sell"]
                    result.append(
                        [
                            r["buy"],
                            r["sell"],
                            r["max_n"],
                            [*largest, str(r["largest_cost"])] if largest else None,
                            [top[0], top[1], str(top[2])] if top else None,
                        ]
                    )
        require(
            len(result) == 730
            and sum(x[0] for x in result if x) == self.info["buy"]
            and sum(x[1] for x in result if x) == self.info["sell"],
            "missing fills",
        )
        return dict(
            uid=self.info["uid"],
            histogram={str(k): v for k, v in sorted(self.bursts.items())},
            days=result,
            fills=self.fills,
        )


def phase_packet(job: tuple[Path, str, dict[str, Row]]) -> list[Row]:
    folder, sha, cases = job
    execution = run.read_json(verified(folder / "verified.json", sha))["execution"]
    descriptor = execution["summary"]["portfolio_phases_v1"]
    path = verified(Path(execution["result_dir"]) / "series.bin", descriptor["sha256"])
    readers = {cid: Phases(case) for cid, case in cases.items()}
    with localcontext() as ctx:
        ctx.prec = 220
        ctx.traps[Inexact] = True
        for phase in _raw_frames(path):
            if phase.get("kind") == "portfolio_phase_v1" and phase["config_id"] in readers:
                readers[phase["config_id"]].feed(phase)
        return [v.check() for v in readers.values()]


def phase_jobs(folder: Path) -> list[tuple[Path, str, dict[str, Row]]]:
    choices = run.read_json(verified(SELECTED / "next/selection.json", TRACE_SOURCE))["cases"]
    jobs: dict[tuple[Path, str], dict[str, Row]] = defaultdict(dict)
    missing = set()
    with closing(DetailCatalog(folder)) as cat:
        for info in cat.rows("case"):
            k = info["uid"]
            if k not in choices:
                continue
            case = choices[k]
            archive = RUNS / case["archive"]
            rec = run.read_json(verified(archive / "verified.json", case["receipt"]))
            if "portfolio_phases_v1" not in rec["execution"]["summary"]:
                continue
            require(
                info["trade_hash"] == case["observed"]["trade_hash"]
                and info["cid"] == case["config"]["id"],
                "unbound phase identity",
            )
            a = next(cat.rows("scope", k + "/total"))["activity"]
            jobs[archive, case["receipt"]][info["cid"]] = dict(
                uid=k, pack=info["pack"], buy=a["buy"], sell=a["sell"]
            )
    for (p, h), configs in jobs.items():
        ex = run.read_json(verified(p / "verified.json", h))["execution"]
        plan = run.read_json(verified(Path(ex["command"][2]), ex["plan_sha256"]))
        registered = {
            r["id"]: r.get("record_portfolio_phases_v1", False) for r in plan["configurations"]
        }
        for cid in list(configs):
            if not registered[cid]:
                missing.add(configs.pop(cid)["uid"])
    require(missing == UNRECORDED, "unexpected unrecorded configurations")
    return [(p, h, g) for (p, h), g in jobs.items()]


def inspect_phases(folder: Path, workers: int) -> None:
    destination = folder / "phases"
    require(
        not destination.exists() and 1 <= workers <= 4,
        "new directory and up to four workers needed",
    )
    manifest = run.read_json(folder / "manifest.json")
    for file, expected in manifest["files"].items():
        verified(folder / file, expected)
    identity = dict(
        archive=run.sha256(folder / "manifest.json"),
        selection=TRACE_SOURCE,
        unrecorded_in_mixed_packets=sorted(UNRECORDED),
        source=run.sha256(Path(__file__)),
        schema="grid-archive-fill-attribution-v1",
    )
    jobs = phase_jobs(folder)
    count = 0
    with tempfile.TemporaryDirectory(dir=folder, prefix=".phase-") as temp:
        root = Path(temp)
        with (
            ProcessPoolExecutor(max_workers=workers) as pool,
            closing(DetailCatalog(root, create=True)) as cat,
        ):
            for i, group in enumerate(pool.map(phase_packet, jobs)):
                for row in group:
                    cat.put("phase", row["uid"], 0, row)
                    count += 1
                if i % 5 == 0:
                    print("phase packets", i + 1, "rows", count, flush=True)
            require(count == 288, "incomplete phase selection")
            cat.commit(identity, complete=True)
        proof = phase_report(root)
        run.write_json(
            root / "manifest.json",
            dict(
                identity=identity,
                files={p.name: run.sha256(p) for p in root.iterdir()},
                status="VERIFIED",
                example=proof,
                rows=count,
            ),
        )
        root.rename(destination)


def phase_report(root: Path) -> Row:
    hist: Counter[int] = Counter()
    probe: list[list[Any]] = []
    controls = {}
    chains: Counter[int] = Counter()
    focus = []
    with closing(DetailCatalog(root)) as cat:
        for r in cat.rows("phase"):
            if r["uid"] == EXAMPLE:
                probe = r["fills"]
            if r["uid"] in CONTROL:
                controls[r["uid"]] = r["fills"]
            hist.update({int(k): v for k, v in r["histogram"].items()})
            chains[max(map(int, r["histogram"]))] += 1
            focus.append(
                [r["days"][(t - DATES[24]) // DAY] for t in (1754352000000, 1790035200000)]
            )
    require(len(focus) == 288 and bool(probe), "phase readback")
    first = [x for x in probe if x[1] == "bingx:PROVE/USDT"]
    last = [x for x in probe if x[1] == "bingx:SYNTBSC/USDT" and not x[2]]
    cost = sum(F(x[4]) for x in first)
    quantity = sum(F(x[4]) / F(x[3]) for x in first)
    require(len(first) == 14 and all(x[2] for x in first) and quantity == 700, "bad PROVE example")
    stamp, n = Counter(x[0] for x in first).most_common(1)[0]
    probe_fills = [x for x in first if x[0] == stamp]
    meta = run.read_json(verified(SELECTED / "next/selection.json", TRACE_SOURCE))["cases"][EXAMPLE]
    rec = run.read_json(verified(RUNS / meta["archive"] / "verified.json", meta["receipt"]))[
        "execution"
    ]
    plan = run.read_json(verified(Path(rec["command"][2]), rec["plan_sha256"]))
    jumps = []
    for k in CONTROL:
        require(len(controls[k]) == 2, "missing control execution")
        for t, symbol, _, px, signed, net in controls[k]:
            source = next(s for s in plan["sources"] if s["id"] == symbol)
            with verified(Path(source["path"]), source["sha256"]).open("rb") as file:
                for row in struct.iter_unpack("<q4f", file.read()):
                    if row[0] == t:
                        break
                    before = row
                require(row[0] == t and before[0] < t, "missing opening quote")
            qty = (500 * F(net) - 501 * F(signed)) / (499 * F(px))
            jumps.append(
                dict(
                    uid=k,
                    source=symbol,
                    sha256=source["sha256"],
                    price=px,
                    qty=str(qty),
                    net=net,
                    gap=str(qty * (F(row[1]) - F(px))),
                    before=[before[0], *[str(F(y)) for y in before[1:]]],
                    ohlc=[row[0], *[str(F(y)) for y in row[1:]]],
                )
            )
    market = next(s for s in plan["sources"] if s["id"] == "bingx:PROVE/USDT")
    prices = {}
    minute = stamp // 60000 * 60000
    with verified(Path(market["path"]), market["sha256"]).open("rb") as h:
        for _ in range(1440):
            t, *ohlc = struct.unpack("<q4f", h.read(24))
            if t in (minute, minute - 60000, 1754352000000 + DAY - 60000):
                prices[str(t)] = [str(F(x)) for x in ohlc]
    require(
        len(prices) == 3 and len(set(prices[str(minute)] + prices[str(minute - 60000)])) == 1,
        "unexpected quotes in example",
    )
    close = F(prices[str(1754352000000 + DAY - 60000)][3])
    move = quantity * close - cost * F(501, 500)
    total = sum(k * n for k, n in hist.items())
    multi = total - hist[1]
    same = sum(bool(a and a[3] and a[3][0] == "bingx:PROVE/USDT") for a, b in focus)
    winners = sum(bool(b and b[4] and b[4][0] == "bingx:SYNTBSC/USDT") for a, b in focus)
    low = min(F(x[3]) for x in probe_fills)
    high = max(F(x[3]) for x in probe_fills)
    name = f"{meta['config']['id']} ({meta['scenario']})"
    report_lines = [
        "# Исполнения на экстремальных датах",
        "",
        f"Сохранён журнал для {len(focus)} из 846 траекторий. Во всех проверенных рядах "
        "суммы и число исполнений, дневные RP после обеих комиссий, стоимость каждой закрытой "
        "позиции и каждый промежуточный spent согласованы с архивом. Все даты в UTC.",
        "Для двух сценариев смешанного пакета журнал сделок был отключён. "
        "Они включены в основной дневной анализ. Отсутствие журнала не означает нулевые сделки.",
        "",
        f"В группе из нескольких BUY одной пары в одной фазе свечи прошло {multi:,} из "
        f"{total:,} покупок ({100 * multi / total:.2f}%). Максимум {max(chains)} покупок в одной "
        f"фазе. В {sum(n for k, n in chains.items() if k > 1)} траекториях были такие группы. "
        "Одновременное исполнение нескольких ранее выставленных LIMIT в модели допустимо. "
        "Свеча не доказывает исполнение, ликвидность или существование заявок до движения.",
        "",
        f"05.08.2025 крупнейшая по стоимости группа BUY на одной паре за фазу пришлась "
        f"на PROVE/USDT в {same} из {len(focus)} траекторий. "
        f"22.09.2026 наибольший по модулю RP отдельного закрытия пришёлся "
        f"на SYNTBSC/USDT в {winners} из {len(focus)} траекторий.",
        "",
        f"## Проверенный пример {EXAMPLE}",
        "",
        name,
        "",
        f"Биржа BingX, PROVE/USDT. 05.08.2025 куплено {int(quantity)} единиц за "
        f"{float(cost):.3f} в {len(first)} сделках. Из них {n} покупок в одной фазе "
        f"{datetime.fromtimestamp(stamp // 1000, UTC):%H:%M:%S} по ценам от {float(low):.4f} до "
        f"{float(high):.4f}, при одинаковых OHLC текущей и предыдущей минуты "
        f"{float(F(prices[str(minute)][0])):.4f}. На закрытии суток цена {float(close):.4f}, "
        f"вклад открытой позиции в изменение Equity с комиссией BUY {float(move):.2f}. "
        "Метки времени фаз синтетические. Причину выставления ордера нельзя определить из "
        "исполнений без истории заявок.",
        "",
        f"22.09.2026 на BingX зафиксировано {len(last)} закрытий SYNTBSC/USDT. "
        f"Чистый RP этих закрытий {float(sum(F(x[5]) for x in last)):.2f}. "
        "Это наблюдение за конкретной траекторией.",
        "",
        "## Размах Equity до исполнения SELL у двухлетнего контроля",
        "",
        "Модель переоценивает старое количество по новой цене открытия, а исполняет SELL "
        "по старой лимитной цене. Дневные экстремумы включают промежуточную переоценку, "
        "просадка движка фиксируется после торговой фазы. Резкие переходы масштаба цены "
        "не доказывают реальную прибыль и требуют проверки идентичности токена.",
        "",
        "| UID | Пара | Дата | Предыдущее закрытие | Открытие | SELL | Количество | "
        "Разница оценки и SELL до комиссии |",
        "|---|---|---|---:|---:|---:|---:|---:|",
        *[
            f"| {j['uid']} | {j['source']} | {day(j['ohlc'][0])} | "
            f"{float(F(j['before'][-1])):.7g} | {float(F(j['ohlc'][1])):.7g} | "
            f"{float(F(j['price'])):g} | {float(F(j['qty'])):.2f} | {float(F(j['gap'])):.2f} |"
            for j in jumps
        ],
        "",
        "В details.bin для каждого UID поле histogram содержит частоты размеров групп BUY "
        "одной пары в одной фазе. В days на каждый день с 01.11.2024 лежат число покупок, "
        "число закрытий, максимальный размер группы, крупнейшая по стоимости группа "
        "[пара, ms, количество, стоимость] и самое крупное по модулю закрытие "
        "[пара, ms, чистый RP]. Дни без сделок отмечены null. "
        "Для примера fills хранит [ms, пара, BUY, цена, изменение spent, RP]. "
        "Точные двоичные цены свечей записаны как дроби в manifest.json.",
    ]
    (root / "REPORT.md").write_text("\n".join(report_lines) + "\n")
    return dict(
        source_sha256=market["sha256"],
        path=market["path"],
        uid=EXAMPLE,
        price_ohlc=prices,
        control_jumps=jumps,
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory", type=Path)
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--phases", action="store_true", help="attribute saved execution phases")
    args = p.parse_args()
    if args.phases:
        inspect_phases(args.directory, args.workers)
    else:
        build(args.directory, args.workers)
