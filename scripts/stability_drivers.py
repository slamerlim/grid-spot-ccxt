"""Read-only attribution of R10 standalone portfolios and selected archived controls.

Each output row uses one native book. Financial extremes are exact, with all ties
represented by inclusive calendar-day ranges. Fills can explain ledger movements,
but cannot establish why an exchange price moved or whether liquidity was available.
"""

from __future__ import annotations

import argparse
import os
import struct
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from decimal import Decimal as D
from decimal import Inexact, localcontext
from fractions import Fraction as F
from functools import lru_cache
from itertools import groupby
from pathlib import Path
from typing import Any, NamedTuple

from scripts.research_accounting_output import require
from scripts.research_sweep import read_json, sha256, write_json
from scripts.research_sweep_binary import engine_results
from scripts.results_accounting import DAY, METRICS, verified
from scripts.results_viewer_jobs import DetailCatalog, _raw_frames
from scripts.run_global_tp_release import read_binary, save_binary
from scripts.stability_archive import (
    DAILY,
    DATES,
    RUNS,
    SCOPES,
    SELECTED,
    SOURCE_DAYS,
    TRACE_SOURCE,
    day,
    extremes,
    liquidity,
    money,
)
from scripts.stability_tp import _Exits
from scripts.top_cadence_report import atomic_text
from scripts.tp_minute_report import coverage

Row = dict[str, Any]
END = 1793491200000
ZERO = D(0)

HIST = {
    "s10": ("b6c400972ec911393e13ebb9bd1e8ffa", "d6935901834d9f885c11c003aaa3ebc9"),
    "s12": ("f825ff822fc531c0363a051bb770153b", "16cf5bf70e62a2aaaa554962c25a291f"),
    "k22": ("5030b0bffe748d82e0360d13eba47ae8", "890363d76fea00f6c6438ea2d49ac79d"),
    "15m": ("a1c2f7bb01789cdf4ef91f0713faaaf6", "2daa7c32efb229f13b449fcbe47dc48a"),
}
FIELDS = ("high", "low", "best", "worst", "widest")


class Fill(NamedTuple):
    at: int
    pair: str
    delta: D
    qty: D
    price: D
    rp: D
    kind: str
    trigger: int | None


def _account(bars: list[Any], meta: Row, act: Row, scale: int) -> Row:
    """Use the same observed day masks and money quantum as the independent daily archive."""
    first = meta["start_ms"] // DAY * DAY
    require([d for d, _ in bars] == list(range(first, meta["end_ms"], DAY)), "missing calendar day")
    days = act["day_indices"]
    require(bool(days) and 0 <= days[0] <= days[-1] < len(bars), "bad venue calendar")

    def units(value: str) -> int:
        x = money(value) * scale
        require(int(x) == x, "inexact money scale")
        return int(x)

    metrics = {}
    for j, name in enumerate(METRICS):
        seq = [tuple(units(v) for v in bars[i][1][j]) for i in days]
        offset = units(meta["capital"]) if j in (2, 3) else 0
        values = extremes(seq, days, scale, offset)
        metrics[name] = {k: values[k] for k in FIELDS}
    require(F(metrics["spent"]["high"][0]) == F(meta["spent_max"]), "source-day spent peak differs")
    require(F(bars[-1][1][1][3]) == F(meta["rp_total"]), "RP mismatch")
    result = {
        k: act[k]
        for k in (
            "buy",
            "sell",
            "active",
            "possible",
            "holding",
            "sell_days",
            "trades",
            "spent_end",
            "dd",
        )
    }
    result.update(first_ms=first, days=len(days), extremes=metrics, rp=meta["rp_total"])
    closed = act["trades"]
    for name, idx in (("buy_days", 4), ("trade_days", 5)):
        result[name] = (
            sum((m[4] | m[idx]).bit_count() for m in closed)
            if all(m[4] is not None and m[idx] is not None for m in closed)
            else None
        )
    return result


@lru_cache(maxsize=65536)
def _raw(path: str, n: int, minute: int) -> tuple[int, tuple[float, ...]]:
    """Last actual record as of the simulated instant, even if the file ended earlier."""
    lo, hi = 0, n
    with Path(path).open("rb", buffering=0) as handle:
        while lo < hi:
            j = (lo + hi) // 2
            handle.seek(j * 24)
            if struct.unpack("<q", handle.read(8))[0] <= minute:
                lo = j + 1
            else:
                hi = j
        require(lo > 0, "no price before position valuation")
        handle.seek((lo - 1) * 24)
        t, *prices = struct.unpack("<q4f", handle.read(24))
    return t, tuple(prices)


def _mark(source: Row, t: int, order: str) -> tuple[int, D]:
    minute = t - t % 60000
    stamp, prices = _raw(source["path"], source["records"], minute)
    field = order[(t - minute) // 1000] if stamp == minute else "C"
    return stamp, D(prices["OHLC".index(field)])


def _driver(fill: Fill, src: Row, order: str) -> Row:
    stamp, mark = _mark(src, fill.at, order)
    require(fill.at - stamp in (0, 1000, 2000, 3000), "no raw candle at execution")
    if fill.delta < 0:
        require(mark > fill.price, "SELL did not cross")
    return dict(
        pair=fill.pair,
        at=fill.at,
        cost=str(abs(fill.delta)),
        qty=str(abs(fill.qty)),
        price=str(fill.price),
        observed=str(mark),
        kind=fill.kind,
        rp=str(fill.rp),
        signal_ms=fill.trigger,
    )


class Journal:
    """Trace the TP owner of each SELL and preserve only the executions needed for attribution."""

    def __init__(self, frame: Row):
        self.exits = _Exits(
            frame["aggregate_cycles"]["tp_exit_episodes_v1"],
            restart=frame.get("global_minimum_restart_v1", False),
            independent=frame.get("independent_minute_tp_cycles_v1", False),
        )
        self.fills: dict[int, list[Fill]] = defaultdict(list)
        self.episode_rp: dict[int, D] = defaultdict(D)
        self.spent = ZERO
        self.support: dict[str, Counter[str]] = defaultdict(Counter)

    def feed(self, event: Row) -> None:
        t = event["at"]
        ex = self.exits
        ex.advance(t)
        inferred = "audit" not in event
        audits = []
        for i, (sym, buy, price, cost) in enumerate(event["fills"]):
            px, delta = money(price), money(cost)
            self.spent += delta
            rp = ZERO
            owner = None
            if buy:
                qty = delta / px
                kind = "buy"
            else:
                _, held = ex.position[sym]
                qty = -money(str(held))
                rp = (delta * 501 - qty * px * 499) / 500
                tags = ex.claims.get(sym)
                kind = "individual"
                if tags:
                    owner = ex.episodes[tags[-1]]["start_ms"]
                    kind = "global" if ex.episodes[tags[-1]]["scope"] == "total" else "venue"
                    self.episode_rp[tags[-1]] += rp
            if inferred:
                audits.append([kind])
            else:
                kind = event["audit"][i][0]
            day_ms = t - t % DAY
            self.fills[day_ms].append(Fill(t, sym, delta, qty, px, rp, kind, owner))
            self.support[sym.partition(":")[0]]["buy" if buy else "sell"] += 1
        require(self.spent == money(event["spent"]), "phase cost differs")
        ex.feed(dict(event, audit=audits) if inferred else event)

    def finish(self, native: Row, scopes: dict[str, Row]) -> Row:
        result = self.exits.finish()
        require(result["starts"] == native, "TP timestamps differ")
        for v in SCOPES[1:]:
            require(
                all(self.support[v][k] == scopes[v][k] for k in ("buy", "sell")),
                "trade count mismatch",
            )
        completed: dict[str, D] = defaultdict(D)
        for i, e in enumerate(self.exits.episodes):
            if e["original"] and not e["remaining"] and not self.exits.takeovers[i]:
                completed[e["scope"]] += self.episode_rp[i]
        for v, s in result["scopes"].items():
            for k in ("signals", "completed", "empty", "taken_over", "pending", "sells"):
                s.setdefault(k, 0)
            s["completed_rp"] = str(completed[v])
            scopes[v]["tp"] = s
        require(
            sum(F(s["tp"]["rp"]) for s in scopes.values()) + F(result["coin_rp"])
            == F(scopes["total"]["rp"]),
            "unattributed RP",
        )
        return {k: result[k] for k in ("coin_rp", "coin_sales", "monthly")}


def _effects(bars: dict[int, Any], t: int) -> Row:
    """Changes from this day's close, without shortening a censored follow-up."""
    return {
        f"d{n}": (
            {
                key: str(money(bars[t + n * DAY][i][3]) - money(bars[t][i][3]))
                for i, key in enumerate(METRICS)
            }
            if t + n * DAY in bars
            else None
        )
        for n in (1, 7)
    }


def _events(total: Row, bars: dict[int, Any]) -> dict[int, Row]:
    wanted: dict[int, Row] = {}
    for name, choices in total["extremes"].items():
        for key, (_, ties) in choices.items():
            for first, last in ties:
                for i in range(first, last + 1):
                    d = total["first_ms"] + i * DAY
                    if d not in wanted:
                        wanted[d] = dict(date=day(d), hits=[], **_effects(bars, d))
                    wanted[d]["hits"].append(f"{name}.{key}")
    for d, event in wanted.items():
        change = {}
        for i, key in enumerate(METRICS):
            prior = money(bars[d - DAY][i][3]) if d - DAY in bars else ZERO
            change[key] = str(money(bars[d][i][3]) - prior)
        event["delta"] = change
    return wanted


def _valuation(state: dict[str, tuple[D, D]], src: Row, order: str, at: int) -> dict[str, D]:
    values: dict[str, D] = defaultdict(D)
    for name, (cost, qty) in state.items():
        value = qty * _mark(src[name], at, order)[1] - cost * 501 / 500
        values[name] = value
    return values


def _drivers(row: Row, journal: Journal, bars: dict[int, Any], src: Row, order: str) -> None:
    """Reconstruct as-of inventory. Only claim verified ledger contributions."""
    state: dict[str, tuple[D, D]] = {}
    events = _events(row["scopes"]["total"], bars)
    rp = spent = ZERO
    peak = money(row["peak"])
    at_peak = None
    for d, bar in bars.items():
        trades = journal.fills[d]
        event = events.get(d, {})
        hits = event.get("hits", [])
        eq = any(x in hits for x in ("equity.best", "equity.worst"))
        previous = _valuation(state, src, order, d - 57000) if eq else {}
        widest = "equity.widest" in hits
        edge: D = ZERO
        focus: Fill | None = None
        if widest:
            for sale in trades:
                if sale.delta < 0:
                    gap = -sale.qty * (_mark(src[sale.pair], sale.at, order)[1] - sale.price)
                    if gap > edge:
                        edge, focus = gap, sale
        if focus:
            event["widest"] = _driver(focus, src[focus.pair], order)
            event["widest"]["edge"] = str(edge)
        elif widest:
            event["widest"] = None
        income: dict[str, D] = defaultdict(D)
        purchases: dict[str, D] = defaultdict(D)
        daily_peak = spent
        for t, phase in groupby(trades, key=lambda f: f.at):
            if focus and focus.at == t:
                pre = rp + sum(_valuation(state, src, order, t).values(), ZERO)
                event["widest"]["high_confirmed"] = pre == money(bar[0][1])
            for f in phase:
                cost, qty = state.get(f.pair, (ZERO, ZERO))
                spent += f.delta
                rp += f.rp
                purchases[f.pair] += f.delta
                if f.delta > 0:
                    state[f.pair] = cost + f.delta, qty + f.qty
                else:
                    require(cost == -f.delta and qty == -f.qty, "sale after incomplete BUY")
                    income[f.pair] += f.rp
                    del state[f.pair]
            daily_peak = max(daily_peak, spent)
            if spent == peak and at_peak is None:
                at_peak = t
                name = max(state, key=lambda s: state[s][0])
                event["peak"] = dict(
                    at=t, positions=len(state), pair=name, cost=str(state[name][0])
                )
        require(
            spent == money(bar[8][3]) and daily_peak == money(bar[8][1]) and rp == money(bar[1][3]),
            "daily phase mismatch",
        )
        if not event:
            continue
        if eq:
            actual = _valuation(state, src, order, d + DAY - 57000)
            require(rp + sum(actual.values(), ZERO) == money(bar[0][3]), "unbound valuation")
            values = {
                x: income[x] + actual[x] - previous[x]
                for x in set(income) | set(previous) | set(actual)
            }
            require(sum(values.values()) == money(event["delta"]["equity"]), "unexplained equity")
        else:
            values = {}
        if eq or "rp.best" in hits or "rp.worst" in hits:
            event["sales"] = {}
            for kind in ("global", "venue", "individual", "reduced"):
                closed = [f for f in trades if f.kind == kind and f.delta < 0]
                if not closed:
                    continue
                event["sales"][kind] = dict(
                    count=len(closed),
                    losing=sum(x.rp < 0 for x in closed),
                    rp=str(sum(x.rp for x in closed)),
                    released=str(-sum(x.delta for x in closed)),
                )
            require(
                sum(money(g["rp"]) for g in event["sales"].values()) == money(event["delta"]["rp"]),
                "unmatched daily exits",
            )
        for name, parts in (("equity", values), ("rp", income), ("spent", purchases)):
            for direction in ("worst", "best"):
                if f"{name}.{direction}" not in hits or not parts:
                    continue
                sign = 1 if direction == "best" else -1
                pair = max(sorted(parts), key=lambda x: parts[x] * sign)
                if parts[pair] * sign <= 0:
                    continue
                relevant = [f for f in trades if f.pair == pair]
                pick = max(
                    relevant,
                    key=lambda x: abs(x.rp) if name == "rp" else abs(x.delta),
                    default=None,
                )
                event[name] = dict(
                    pair=pair,
                    contribution=str(parts[pair]),
                    buys=sum(x.delta > 0 for x in relevant),
                    sells=sum(x.delta < 0 for x in relevant),
                    rp=str(income[pair]),
                    principal_change=str(purchases[pair]),
                    example=_driver(pick, src[pair], order) if pick else None,
                )
    require(at_peak is not None or peak == 0, "absent portfolio peak")
    row["events"] = [events[t] for t in sorted(events)]


def _terminal_gaps(book: Journal, sources: Row, starts: Row, end: int) -> Row:
    """First permanent loss of a required quote, using the actual final open inventory."""
    gaps: Row = {}
    for symbol, (spent, _) in book.exits.position.items():
        claims = book.exits.claims.get(symbol)
        if claims and book.exits.episodes[claims[-1]]["scope"] == "total":
            continue
        s = sources[symbol]
        last, _ = _raw(s["path"], s["records"], end - 60_000)
        since = last + 60_000
        if since >= end:
            continue
        # Pending venue sells still participate in the global TP. All other
        # positions in this loop require a current quote in both active books.
        for scope in ("total",) if claims else ("total", s["venue"]):
            require(not starts[scope] or starts[scope][-1] < since, "TP after last required quote")
            if scope not in gaps or since < gaps[scope]["since"]:
                gaps[scope] = dict(symbol=symbol, since=since, cost=str(spent), end=end)
    for scope, gap in gaps.items():
        counts: Counter[str] = Counter()
        for fills in book.fills.values():
            for fill in fills:
                if fill.at >= gap["since"] and (
                    scope == "total" or fill.pair.partition(":")[0] == scope
                ):
                    counts["buy" if fill.delta > 0 else "sell"] += 1
        gap.update(buy=counts["buy"], sell=counts["sell"])
    return gaps


def _row(
    label: str,
    arm: str | int,
    frame: Row,
    src: Row,
    order: str,
    daily: dict[str, list[Any]],
    starts: Row,
    book: Journal | None,
) -> Row:
    n = len(frame["performance"]["total"]["monthly"])
    activity = liquidity(frame, coverage(SOURCE_DAYS), n)
    scales = frame["performance"]["total"]["money_scale_denominator"]
    scopes = {
        v: _account(daily[v], bal, activity[v], int(scales))
        for v, bal in zip(
            SCOPES, [frame["balances"]["total"], *frame["balances"]["venues"]], strict=True
        )
    }
    total = scopes["total"]
    peak = total["extremes"]["spent"]["high"][0]
    local = sum(F(scopes[v]["extremes"]["spent"]["high"][0]) for v in SCOPES[1:])
    require(local >= F(peak) > 0, "incorrect local peak sum")
    row = dict(
        study=label,
        arm=arm,
        id=frame["id"],
        trade_hash=frame["trade_hash"],
        order=order.lower(),
        months=n,
        rp=total["rp"],
        peak=peak,
        peak_sum=str(local),
        rp_pct=str(100 * F(total["rp"]) / n / F(peak)),
        scopes=scopes,
    )
    bars = dict(daily["total"])
    if book is not None:
        row["attribution"] = book.finish(starts, scopes)
        if label in ("r12", "r13", "r14") or label.startswith("i"):
            row["terminal_gaps"] = _terminal_gaps(book, src, starts, END)
        _drivers(row, book, bars, src, order)
    else:
        for v in SCOPES:
            scopes[v]["tp"] = dict(
                signals=len(starts[v]), completed=None, sells=None, rp=None, completed_rp=None
            )
        row["events"] = sorted(_events(total, bars).values(), key=lambda e: e["date"])
        row["attribution"] = None
    # End-of-day changes reconcile across venues even when a missing candle forces
    # a carried mark. Do not attribute an intraday portfolio high to a venue close.
    changes: dict[str, dict[str, Row]] = defaultdict(dict)
    event_keys = {
        e["date"]: [
            key for key in METRICS if key + ".best" in e["hits"] or key + ".worst" in e["hits"]
        ]
        for e in row["events"]
    }
    for v in SCOPES[1:]:
        previous = None
        for date, b in daily[v]:
            key = day(date)
            changes[key][v] = {
                s: str(money(b[i][3]) - (money(previous[i][3]) if previous else ZERO))
                for i, s in enumerate(METRICS)
                if s in event_keys.get(key, [])
            }
            previous = b
    for e in row["events"]:
        parts = changes[e["date"]]
        for field in event_keys[e["date"]]:
            require(
                sum(money(x[field]) for x in parts.values()) == money(e["delta"][field]),
                "unreconciled venue changes",
            )
        if event_keys[e["date"]]:
            e["venue_changes"] = parts
    return row


def _roster(plan: Row) -> Row:
    src = {s["id"]: s for s in plan["sources"]}
    require(len(src) == len(plan["sources"]) == 5212, "wrong source roster")
    for s in src.values():
        st = os.stat(s["path"])
        require(
            [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns] == s["identity"],
            f"source changed {s['id']}",
        )
    return src


def _archive(path: Path, arm: str, uid: str) -> Row:
    with closing(DetailCatalog(path)) as catalog:
        (case,) = catalog.rows("case", uid)
        stamps = {v: next(catalog.rows("scope", uid + "/" + v))["signals"] for v in SCOPES}
    folder = DAILY / case["pack"]
    manifest = read_json(verified(folder / "manifest.json", case["pack"]))
    for k, h in manifest["files"].items():
        verified(folder / k, h)
    sel = read_json(verified(SELECTED / "next/selection.json", TRACE_SOURCE))["cases"][uid]
    proof = read_json(verified(RUNS / sel["archive"] / "verified.json", sel["receipt"]))
    ex = proof["execution"]
    plan = read_json(verified(Path(ex["command"][2]), ex["plan_sha256"]))
    src = _roster(plan)
    engine = Path(ex["result_dir"])
    (frame,) = [f for f in engine_results(engine, ex["summary"]) if f["id"] == case["cid"]]
    require(
        frame["trade_hash"] == case["trade_hash"] == sel["observed"]["trade_hash"],
        "archive trades differ",
    )
    with closing(DetailCatalog(folder)) as pack:
        daily = {
            v: [dayrow for chunk in pack.rows("days", uid + "/" + v) for dayrow in chunk["data"]]
            for v in SCOPES
        }
    descriptor = ex["summary"].get("portfolio_phases_v1")
    book = None
    if descriptor:
        book = Journal(frame)
        for e in _raw_frames(verified(engine / "series.bin", descriptor["sha256"])):
            if e["kind"] == "portfolio_phase_v1" and e["config_id"] == case["cid"]:
                book.feed(e)
    require((book is None) == (arm == "15m"), "unexpected archive execution availability")
    row = _row("legacy", arm, frame, src, case["price_order"].upper(), daily, stamps, book)
    row["uid"] = uid
    row["receipt"] = sel["receipt"]
    return row


def _packet(label: str, folder: Path, arms: list[int]) -> list[Row]:
    checksum = sha256(folder / "verified.json")
    rolling = label.startswith("i") and label[1:].isdigit()
    single = rolling or label in ("r10", "r11", "r12", "r13", "r14")
    if not single:
        root = folder.parent
        proof = read_json(
            verified(root / "verified/verified.json", read_json(root / "status.json")["receipt"])
        )
        require(checksum == proof["receipts"][folder.name], "wrong archive packet")
    proof = read_json(verified(folder / "verified.json", checksum))
    plan = read_json(verified(folder / "plan.json", proof["plan_sha256"]))
    src = _roster(plan)
    order = plan["intraminute_order_v1"]
    engine = folder / "engine"
    summary = proof["summary"]
    require(
        summary == read_json(engine / "summary.json")
        and summary["audit"]["source_sha256_verified"]
        and plan["end_ms"] == END
        and plan["start_ms"] == DATES[int(folder.name[:2])]
        and order.lower() == folder.name.split("-")[1],
        "invalid packet",
    )
    if single:
        from scripts import stability_leaders, stability_minute

        config = (
            stability_minute.configurations if label == "r11" else stability_leaders.configurations
        )
        if label == "r12":
            from scripts import stability_independent

            config = stability_independent.configurations
        if label == "r13":
            from scripts import stability_top_leaders

            config = stability_top_leaders.configurations
        if label == "r14":
            from scripts import stability_families

            config = stability_families.configurations
        if rolling:
            from scripts.stability_search import SearchPanel

            config = SearchPanel(folder.parent).configurations
        require(
            config(folder.name.split("-")[2]) == plan["configurations"],
            "unexpected strategy order",
        )
    frames = list(engine_results(engine, summary))
    require(
        [f["id"] for f in frames] == [c["id"] for c in plan["configurations"]], "unexpected books"
    )
    wanted = (
        {a: f for a, f in zip(arms, frames, strict=True)}
        if single
        else {i: frames[i - 1] for i in arms}
    )
    books = {f["id"]: Journal(f) for f in wanted.values()}
    daily: dict[str, dict[str, list[Any]]] = {k: {s: [] for s in SCOPES} for k in books}
    starts: dict[str, Row] = {k: {s: [] for s in SCOPES} for k in books}
    h = summary["portfolio_phases_v1"]["sha256"]
    require(h == summary["daily_balance_series_v1"]["sha256"], "different tape and balance files")
    for e in _raw_frames(verified(engine / "series.bin", h)):
        cid = e.get("config_id")
        if not isinstance(cid, str) or cid not in books:
            continue
        if e["kind"] == "portfolio_phase_v1":
            books[cid].feed(e)
        elif e["kind"] == "balance_day_v1":
            daily[cid][SCOPES[e["scope_index"]]].append([e["day_ms"], e["ohlc"]])
        elif e["kind"] == "balance_tp_start_v1":
            starts[cid][SCOPES[e["scope_index"]]].append(e["timestamp_ms"])
        else:
            require(e["kind"] == "rank_sell_v1", "unknown series")
    result = []
    for arm, f in wanted.items():
        key = f["id"]
        row = _row(label, arm, f, src, order, daily[key], starts[key], books.pop(key))
        row["receipt"] = checksum
        result.append(row)
    return result


Job = tuple[str, Path, list[int], str, str]


def _work(job: Job) -> list[Row]:
    mode, path, arms, arm, uid = job
    with localcontext() as ctx:
        ctx.prec = 220
        ctx.traps[Inexact] = True
        result = [_archive(path, arm, uid)] if mode == "legacy" else _packet(mode, path, arms)
        print(mode, path.name, uid, "verified", len(result), flush=True)
        return result


def _archive_jobs(archive: Path) -> list[Job]:
    proof = read_json(archive / "manifest.json")
    for k in ("details.bin", "details.sqlite"):
        verified(archive / k, proof["files"][k])
    jobs: list[Job] = [
        ("legacy", archive, [], arm, uid) for arm, ids in HIST.items() for uid in ids
    ]
    for n in (24, 12):
        for order in ("ohlc", "olhc"):
            for label, name, slots in (("r6", "cycles", [3, 7, 8]), ("r8", "width", [1])):
                packet = archive.parent / ("stability-" + label) / f"{n}-{order}-{name}"
                jobs.append((label, packet, slots, "", ""))
    return jobs


def _render(rows: list[Row]) -> str:
    def val(x: Any) -> str:
        return "—" if x is None else f"{float(F(x)):.3f}".replace(".", ",")

    def key(r: Row) -> str:
        arm = (
            f"{r['study'].upper()}Q{r['arm']:02d}"
            if r["study"].startswith("i")
            else f"Q{r['arm']:02d}"
            if r["study"] == "r14"
            else f"P{r['arm']:02d}"
            if r["study"] == "r13"
            else f"N{r['arm']:02d}"
            if r["study"] == "r12"
            else f"M{r['arm']:02d}"
            if r["study"] == "r11"
            else r["arm"]
        )
        return f"{r['study']} · {arm} · {r['months']} · {r['order'].upper()}"

    def cells(*parts: Any) -> str:
        return "| " + " | ".join("—" if x is None else str(x) for x in parts) + " |"

    out = [
        "# Торговля по биржам и причины изменений",
        "",
        "Все суммы в USDT после комиссий, кроме себестоимости покупок без комиссий. "
        "Режим указан как серия, номер или метка, число месяцев и порядок цен. "
        "Окончание обоих периодов 31 октября 2026 UTC. В начале позиций нет.",
        "",
        "В архиве legacy метки s10, s12, k22 обозначают двухлетних лидеров, "
        "15m — годового лидера. В R6 и R8 указаны номера отдельных книг, начиная с единицы.",
        "",
        "## Сигналы и продажи",
        "",
        "Учтены даты начала TP. Завершённый выход требует продажи всех исходных позиций. "
        "Пустые сигналы и переданные глобальному TP выходы биржи не входят в завершённые. "
        "RP продаж включает уже исполненные сделки в незавершённых выходах. "
        "Вклад каждой сделки учтён однократно. Без журнала исполнения точный вклад неизвестен.",
        "",
        cells(
            "Режим",
            "RP/мес., %",
            "RP монет",
            "TP бирж",
            "Завершено",
            "RP продаж бирж",
            "Глоб. TP",
            "Завершено",
            "RP глобальных продаж",
            "Срок, сут.",
        ),
        "|---|" + "---:|" * 9,
    ]
    for r in rows:
        scopes = r["scopes"]
        t = scopes["total"]["tp"]
        venue = [scopes[v]["tp"] for v in SCOPES[1:]]
        known = r["attribution"] is not None
        out.append(
            cells(
                key(r),
                val(r["rp_pct"]),
                val(r["attribution"]["coin_rp"] if known else None),
                sum(a["signals"] for a in venue),
                sum(a["completed"] for a in venue) if known else None,
                val(sum(F(a["rp"]) for a in venue) if known else None),
                t["signals"],
                t["completed"],
                val(t["rp"]),
                val(scopes["total"]["holding"]["days"]),
            )
        )
    out.extend(
        [
            "",
            "## Наибольшие изменения портфеля",
            "",
            "Изменение от предыдущего закрытия. Вклад пары учитывает все её операции и "
            "переоценку открытого остатка. Для пика spent показана крупнейшая открытая "
            "позиция при первом достижении. Для диапазона Equity проверяется крупнейшая "
            "разница между оценкой и выручкой по SELL. Она указана лишь при точном совпадении "
            "восстановленной оценки перед исполнениями с дневным максимумом.",
            "",
            "Столбцы +1 и +7 показывают изменение этой же метрики от закрытия дня события. "
            "Для размаха использована Equity. Это наблюдения после события. "
            "Причина биржевого движения и доступная ликвидность неизвестны. "
            "Прочерк означает отсутствие доказательств или недостаточную длину истории.",
            "",
            cells(
                "Режим", "Дата", "Событие", "Величина", "Пара", "Вклад", "BUY", "SELL", "+1", "+7"
            ),
            "|" + "---|" * 10,
        ]
    )
    labels = {
        "equity.best": "Рост Equity",
        "equity.worst": "Спад Equity",
        "rp.best": "Рост RP",
        "rp.worst": "Спад RP",
        "equity.widest": "Размах",
        "spent.high": "Пик spent",
    }
    for r in rows:
        for event in r["events"]:
            for hit in event["hits"]:
                if hit not in labels:
                    continue
                metric, kind = hit.split(".")
                item = event.get(metric, {})
                contribution = item.get("contribution")
                if kind == "widest":
                    item = event.get("widest") or {}
                    if not item.get("high_confirmed"):
                        item = {}
                    contribution = item.get("edge")
                if kind == "high":
                    if "peak" not in event and r["attribution"] is not None:
                        continue
                    item = event.get("peak", {})
                    contribution = item.get("cost")
                out.append(
                    cells(
                        key(r),
                        event["date"],
                        labels[hit],
                        val(r["scopes"]["total"]["extremes"][metric][kind][0]),
                        item.get("pair"),
                        val(contribution),
                        item.get("buys"),
                        item.get("sells"),
                        val((event["d1"] or {}).get(metric)),
                        val((event["d7"] or {}).get(metric)),
                    )
                )
    out.extend(
        [
            "",
            "## Покрытие реальных дат",
            "",
            "Дни и месяцы считаются при наличии хотя бы одной свечи на бирже. "
            "Срок взвешен суммой каждого BUY и включает открытые остатки до конца периода. "
            "RP биржевого TP учитывает только его продажи, без глобальных и индивидуальных.",
            "",
            cells(
                "Режим",
                "Биржа",
                "BUY",
                "SELL",
                "Месяцы сделок",
                "Дни сделок",
                "Дни SELL",
                "Дней с данными",
                "Срок, сут.",
                "Бирж. TP",
                "Завершено",
                "RP бирж. TP",
            ),
            "|" + "---|" * 12,
        ]
    )
    for r in rows:
        for v in SCOPES[1:]:
            x = r["scopes"][v]
            t = x["tp"]
            out.append(
                cells(
                    key(r),
                    v,
                    x["buy"],
                    x["sell"],
                    f"{x['active']}/{x['possible']}",
                    x["trade_days"],
                    x["sell_days"],
                    x["days"],
                    val(x["holding"]["days"]),
                    t["signals"],
                    t["completed"],
                    val(t["rp"]),
                )
            )
    out.extend(
        [
            "",
            "В drivers.bin для девяти метрик каждой области записаны все равенства "
            "на экстремумах. Интервалы включают обе границы, день 0 начинается с first_ms. "
            "Временные метки заданы в миллисекундах UTC. "
            "У максимальных изменений есть разбивка по биржам в venue_changes. "
            "Для резервов BUY и свободной части позиции нет полного журнала изменений заявок. "
            "Их конкретная причина на уровне пары не установлена.",
        ]
    )
    return "\n".join(out) + "\n"


def _run(jobs: list[Job], workers: int) -> list[Row]:
    require(1 <= workers <= 8, "invalid worker count")
    with ProcessPoolExecutor(workers) as pool:
        return [r for batch in pool.map(_work, jobs) for r in batch]


def _save(dest: Path, rows: list[Row], parent: str) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    data = dest / "drivers.bin"
    report = dest / "DRIVERS.md"
    save_binary(data, dict(schema="grid-stability-drivers-v1", rows=rows))
    digest = sha256(data)
    require(read_binary(data, digest)["rows"] == rows, "driver readback mismatch")
    atomic_text(report, _render(rows))
    write_json(
        dest / "drivers-receipt.json",
        dict(
            parent=parent,
            source=sha256(Path(__file__)),
            count=len(rows),
            files={data.name: digest, report.name: sha256(report)},
        ),
    )


def _check(rows: list[Row], fresh: bool) -> None:
    keys = {(r["study"], r["arm"], r["months"], r["order"]) for r in rows}
    expected: set[tuple[str, str | int, int, str]] = {
        ("legacy", key, 12 if key == "15m" else 24, order)
        for key in HIST
        for order in ("ohlc", "olhc")
    }
    for study, arms in [("r6", [3, 7, 8]), ("r8", [1])]:
        expected.update((study, i, n, o) for i in arms for n in (12, 24) for o in ("ohlc", "olhc"))
    if fresh:
        expected.update(
            ("r10", i, n, o) for i in range(1, 16) for n in (12, 24) for o in ("ohlc", "olhc")
        )
    require(keys == expected and len(keys) == len(rows), "wrong number or identity of driver rows")


def publish(study: Path, dest: Path, prior: Path, workers: int = 4) -> None:
    from scripts.stability_leaders import ARMS, GROUPS

    receipt = prior / "drivers-receipt.json"
    meta = read_json(receipt)
    archive = read_binary(prior / "drivers.bin", meta["files"]["drivers.bin"])["rows"]
    require(
        meta["parent"] == sha256(prior.parent / "archive/manifest.json")
        and meta["source"] == sha256(Path(__file__)),
        "stale driver controls",
    )
    _check(archive, False)
    jobs: list[Job] = [
        ("r10", study / f"{n}-{o}-{g}", [a.number for a in ARMS if a.group == g], "", "")
        for g in GROUPS
        for n in (24, 12)
        for o in ("ohlc", "olhc")
    ]
    rows = sorted(_run(jobs, workers), key=lambda r: (r["arm"], r["months"], r["order"])) + archive
    _check(rows, True)
    _save(dest, rows, sha256(receipt))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("study", type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--archive-only", action="store_true")
    args = parser.parse_args()
    if args.archive_only:
        panel = _run(_archive_jobs(args.archive), args.workers)
        _check(panel, False)
        _save(args.out, panel, sha256(args.archive / "manifest.json"))
    else:
        publish(args.study, args.out, args.archive, args.workers)
