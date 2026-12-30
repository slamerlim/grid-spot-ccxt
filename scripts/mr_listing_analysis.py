"""Offline paired listing study. Each wave is frozen before the next observations arrive."""

from __future__ import annotations

import argparse
import itertools
import json
import math
import multiprocessing
import os
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, datetime
from fractions import Fraction as F
from pathlib import Path
from statistics import NormalDist
from typing import Any

import numpy as np
from numpy.typing import NDArray

from scripts import asset_minutes as assets
from scripts import minute_series as minute
from scripts import research_sweep as run
from scripts.mr_listing_study import settings
from scripts.research_accounting_output import require
from scripts.results_accounting import DAY, verified
from scripts.top_cadence_report import atomic_text

Row = dict[str, Any]
Array = NDArray[np.float64]
PERIODS = ("12-ohlc", "12-olhc", "24-ohlc", "24-olhc")
FIELDS = ("equity", "pnl", "hold_days", "dd", "venue_hhi", "markets", "rp")
OBJECTIVES = FIELDS[:6] + ("equity_sd", "pnl_sd")
SIGN = np.array([-1.0, -1.0, 1.0, 1.0, 1.0, -1.0, 1.0, 1.0])
NORMAL = NormalDist()


LABEL = {"base": "R", "usdt": "U", "eqb": "Q", "sqrt_eqb": "sqrtQ", "sqrt_usdt": "sqrtU"}
SCHEDULE = tuple(settings(i) for i in (1, 2, 3))
WAVES = tuple(sorted(cid.split("-")[1] for cid in items) for items in SCHEDULE)
DESIGN = {
    cid.split("-")[1]: dict(
        cap=d["ceiling"],
        buy=LABEL[d["source"]],
        rank=LABEL[d["rating"]],
        smooth=d["smooth"] and d["ceiling"] > 3,
    )
    for items in SCHEDULE
    for cid, d in items.items()
}


def _dd(levels: Array) -> float:
    return float(100 * (1 - levels / np.maximum.accumulate(levels)).max())


def _hhi(weights: Array) -> float:
    return float(np.dot(weights, weights) / weights.sum() ** 2) if weights.sum() else 0.0


def _portfolio(source: assets.Source, start: int, end: int, r: Row) -> tuple[Array, Array, Array]:
    """Minutes are integer deltas from this frame's baseline. The old rp column is signed."""
    equity = np.empty((end - start) // minute.MINUTE + 1)
    equity[0] = 10000
    realized = np.zeros(1 + (end - start) // DAY)
    profits = np.zeros_like(realized)
    cursor = 1
    cumulative = F()
    fills = [0, 0]
    for at, den, cols in minute._chart_frames(*source, "total", start, end, F(10000)):
        n = len(cols[0])
        # Keep high precision sums through decoding, convert only statistical observations.
        closes = itertools.accumulate(map(int.__add__, cols[0], cols[3]))
        equity[cursor : cursor + n] = np.fromiter((10000 + x / den for x in closes), float, count=n)
        cursor += n
        day = (at - start) // DAY + 1
        realized[day] = (sum(cols[4]) + sum(cols[7])) / den
        cumulative += F(sum(cols[-3]), den)
        profits[day] = float(cumulative)
        for i in range(2):
            fills[i] += sum(cols[-2 + i])
    require(
        cursor == len(equity)
        and bool(np.isfinite(equity).all())
        and bool((equity > 0).all())
        and math.isclose(equity[-1], float(F(r["ending_equity"])), abs_tol=1e-8)
        and math.isclose(realized[-1], float(F(r["realized_pnl"])), abs_tol=1e-8)
        and cumulative == F(r["realized_profit"])
        and fills == [r["buy_count"], r["sell_count"]],
        "minute economics disagree with receipt",
    )
    return equity, realized, profits


def _activity(source: assets.Source, r: Row, edges: list[int]) -> tuple[Row, Array]:
    """Reconstruct cost-time by venue, including halted positions and rename transfers."""
    item = assets._lookup(source)
    if item is None:
        raise ValueError("missing verified asset tape")
    tape, doc = item
    require(
        doc["series"] == r["series_sha256"]
        and tape.parent.name == r["packet"]
        and [doc["start"], doc["end"]] == [edges[0], edges[-1]],
        "wrong trade tape",
    )
    venues = sorted(r["venues"])
    m = len(edges) - 1
    event_sum = np.zeros((m, len(venues)))
    cost_time = np.zeros_like(event_sum)
    volume = np.zeros(m)
    markets = np.zeros(m)
    per_venue: Row = {
        v: dict(
            **r["venues"][v],
            pnl=0.0,
            rp=0.0,
            buyers=0,
            sellers=0,
            markets=0,
            funding=float(F(r["funding"][v])),
        )
        for v in venues
    }
    cid = source[2]
    for symbol in doc["refs"][cid]:
        venue = symbol.partition(":")[0]
        ix = venues.index(venue)
        v = per_venue[venue]
        last = -1
        j = 0
        for at, buy, price, tick, lots, move in assets._records(tape, doc, cid, symbol):
            while j < m and at >= edges[j + 1]:
                j += 1
            require(j < m and at >= edges[j], "market event outside study")
            if buy is None or buy == "halt":
                continue
            cost = F(move)
            if buy in ("out", "in"):
                if buy == "out":
                    cost = -cost
            elif buy is True:
                v["buyers"] += 1
                volume[j] += float(cost)
                if j != last:
                    markets[j] += 1
                    v["markets"] += int(last < 0)
                    last = j
            else:
                require(buy is False and cost < 0, "unexpected asset event")
                # The same two quote fees as in asset_minutes._position.
                net = float((499 * F(price) * F(tick) * int(lots) + 501 * cost) / 500)
                v["sellers"] += 1
                v["pnl"] += net
                v["rp"] += max(0, net)
            event_sum[j, ix] += float(cost)
            cost_time[j, ix] += float(cost) * ((edges[j + 1] - at) / DAY)
    carry = np.cumsum(event_sum, axis=0) - event_sum
    cost_time += carry * (np.diff(edges) / DAY)[:, None]
    time = cost_time.sum(axis=0)
    require(
        bool(np.all(cost_time >= -1e-6) and volume.sum() > 0 and time.sum() > 0)
        and math.isclose(time.sum() / volume.sum(), float(F(r["holding_days"])), abs_tol=1e-6)
        and all(
            math.isclose(sum(v[key] for v in per_venue.values()), float(F(r[ref])), abs_tol=1e-6)
            for key, ref in (("rp", "realized_profit"), ("pnl", "realized_pnl"))
        ),
        "asset totals disagree with receipt",
    )
    for i, v in enumerate(per_venue.values()):
        require(
            v.pop("buyers") == v["buy_count"] and v.pop("sellers") == v["sell_count"],
            "venue activity mismatch",
        )
        v["cost_time_pct"] = float(100 * time[i] / time.sum())
    basis = carry.sum(axis=1) + volume
    hold = np.divide(cost_time.sum(axis=1), basis, out=np.zeros(m), where=basis > 0)
    return per_venue, np.column_stack([hold, [_hhi(x) for x in cost_time], markets])


def _case(root: Path, digest: str, r: Row) -> Row:
    source = (root, digest, r["config_id"], r["period"])
    m = int(r["period"][:2])
    start = int(datetime(2026 - m // 12, 11, 1, tzinfo=UTC).timestamp() * 1000)
    edges = [start]
    for i in range(1, m + 1):
        year, month = divmod(10 + i, 12)
        edges.append(
            int(datetime(2026 - m // 12 + year, month + 1, 1, tzinfo=UTC).timestamp() * 1000)
        )
    equity, pnl, rp = _portfolio(source, start, edges[-1], r)
    venues, exp = _activity(source, r, edges)
    days = (np.array(edges) - start) // DAY
    months = []
    for j, (lo, hi) in enumerate(itertools.pairwise(days)):
        levels = equity[lo * 1440 : hi * 1440 + 1]
        months.append(
            [
                (levels[-1] - levels[0]) / 100,
                (pnl[hi] - pnl[lo]) / 100,
                exp[j, 0],
                _dd(levels),
                exp[j, 1],
                exp[j, 2],
                (rp[hi] - rp[lo]) / 100,
            ]
        )
    dt = np.array(months)
    peak = np.maximum.accumulate(equity)
    trough = int(np.argmax(1 - equity / peak))
    recovered = np.flatnonzero(equity[trough:] >= peak[trough])
    w = r["wicks"]
    share = np.array([v["cost_time_pct"] for v in venues.values()])
    daily = np.diff(equity[::1440])
    return dict(
        case=r["config_id"].split("-")[1],
        config=r["config_id"],
        period=r["period"],
        equity=float(F(r["monthly_equity_pct"])),
        pnl=float(F(r["realized_pnl"])) / 100 / m,
        rp=float(F(r["realized_profit"])) / 100 / m,
        dd=_dd(equity),
        recovery_hours=float(recovered[0] / 60) if len(recovered) else None,
        equity_sd=float(dt[:, 0].std(ddof=1)),
        pnl_sd=float(dt[:, 1].std(ddof=1)),
        hold_days=float(F(r["holding_days"])),
        venue_hhi=_hhi(share),
        markets=sum(v["markets"] for v in venues.values()),
        venues=venues,
        months=months,
        active=sum(v["active_months"] for v in venues.values()),
        available=sum(v["available_months"] for v in venues.values()),
        steps=r["cycle_step_counts"],
        selected_by_step=r["selected_by_step"],
        planned_by_step=r["planned_by_step"],
        fees=float(F(r["fees"])),
        negative_pnl_days=r["negative_realized_pnl_days"],
        negative_equity_days=int((daily < 0).sum()),
        worst_day=float(daily.min() / 100),
        no_best_days={
            str(n): float((daily.sum() - np.sort(daily)[-n:].sum()) / 100 / m) for n in (1, 5)
        },
        realized_loss=float(F(r["realized_loss"])),
        unrealized=float(F(r["unrealized_pnl"])),
        peak_spent=float(F(r["spent_peak"])),
        stuck_spent=float(F(r["stuck_spent"])),
        fund_refusals=r["funding_refusals"],
        global_tp=r["global_tp_signals"],
        venue_tp=r["venue_tp_signals"],
        wicks=w,
        wick_buy_pct=100 * w["wick_buys"] / r["buy_count"],
        wick_rp_pct=100 * float(F(w["wick_profit"]) / F(r["realized_profit"]))
        if F(r["realized_profit"])
        else None,
        delist_sales=w["delisting_sells"],
        delist_pnl=float(F(w["delisting_pnl"])),
    )


def _posterior(delta: Array, unit: float) -> Row:
    """Crossed quarter and policy random intercepts, as in the depth comparison."""
    d = delta / unit
    n, t = d.shape
    z = d.mean()
    a = d.mean(1, keepdims=True) - z
    b = d.mean(0, keepdims=True) - z
    variance = np.square([0.02, 0.05, 0.1, 0.25, 0.5, 1, 2, 4, 8, 16, 32])
    p: Array
    q: Array
    e: Array
    if n == 1:
        p, q, e = np.zeros(1), np.zeros(1), variance
    else:
        p, q, e = np.meshgrid(variance, variance, variance)
    v = e + t * p + n * q
    prior = 20**2
    ll = np.zeros_like(v)
    for s, k, ss in (
        (v + n * t * prior, 1, n * t * z * z),
        (e + t * p, n - 1, t * (a * a).sum()),
        (e + n * q, t - 1, n * (b * b).sum()),
        (e, (n - 1) * (t - 1), ((d - a - b - z) ** 2).sum()),
    ):
        ll -= 0.5 * (k * np.log(s) + ss / s)
    w = np.exp(ll - ll.max())
    w /= w.sum()
    var = 1 / (1 / prior + n * t / v)
    mu = var * n * t * z / v
    sd = np.sqrt(var)

    def cdf(x: float) -> float:
        # Standard normal tail approximation, max absolute error < 1e-7.
        u = (x - mu) / sd
        f = 1 / (1 + 0.2316419 * np.abs(u))
        tail = (
            0.3989422804014327
            * np.exp(-u * u / 2)
            * f
            * (
                0.319381530
                + f * (-0.356563782 + f * (1.781477937 + f * (-1.821255978 + f * 1.330274429)))
            )
        )
        return float((w * np.where(u < 0, tail, 1 - tail)).sum())

    def quantile(prob: float) -> float:
        lo = float((mu - 9 * sd).min())
        hi = float((mu + 9 * sd).max())
        for _ in range(42):
            mid = (lo + hi) / 2
            if cdf(mid) < prob:
                lo = mid
            else:
                hi = mid
        return unit * (lo + hi) / 2

    return dict(
        effect=float(unit * (mu * w).sum()),
        low=quantile(0.025),
        high=quantile(0.975),
        positive=1 - cdf(0),
        pairs=n,
        positive_quarters=int((d.mean(0) > 0).sum()),
    )


def _contrasts(names: list[str], a: Array) -> Row:
    # Non-overlapping quarterly blocks. Candle orders share a price history.
    panel = a.mean(axis=1).reshape(len(names), 8, 3, -1).mean(2)
    pairs: dict[str, list[tuple[str, str]]] = {}
    lookup = {
        (s["cap"], s["buy"], s["rank"]): k for k, s in DESIGN.items() if k in names and s["smooth"]
    }
    for (cap, buy, rank), cid in lookup.items():

        def add(label: str, ref: tuple[int, str, str], case: str = cid) -> None:
            if ref in lookup:
                pairs.setdefault(label, []).append((case, lookup[ref]))

        if buy == "Q":
            add("BUY Q − U", (cap, "U", rank))
        if rank in ("sqrtQ", "Q"):
            add(f"R×{rank} − R×{rank[:-1]}U", (cap, buy, rank[:-1] + "U"))
        if rank != "R":
            add(f"R×{rank} − R", (cap, buy, "R"))
        if rank in ("Q", "U"):
            add(f"R×{rank} − R×√{rank}", (cap, buy, "sqrt" + rank))
        if cap > 5:
            add(f"{cap}% − 5%", (5, buy, rank))
        if cap == 9:
            add("9% − 7%", (7, buy, rank))
        if buy == "U" and rank == "R":
            pairs[f"U {cap}% − C00"] = [(cid, "C00")]
    if "C19" in names:
        pairs["C19 − C18"] = [("C19", "C18")]
    out: Row = {}
    for label, arms in pairs.items():
        d = np.array([panel[names.index(case)] - panel[names.index(ref)] for case, ref in arms])
        out[label] = dict(
            pairs=arms,
            metrics={
                key: _posterior(d[:, :, j], scale)
                for j, (key, scale) in enumerate(
                    zip(FIELDS, (1, 1, 1, 1, 0.1, 100, 1), strict=True)
                )
            },
        )
    return out


def _loss(values: Array) -> Array:
    span = np.ptp(values, axis=0)
    return np.asarray(((values - values.min(0)) / np.where(span > 1e-12, span, np.inf)).max(1))


def _robust(names: list[str], scenarios: list[Row]) -> list[Row]:
    result = []
    for cid in names:
        paths = [x for x in scenarios if x["case"] == cid]
        worst = {
            key: (min if key in ("equity", "pnl", "rp", "markets") else max)(x[key] for x in paths)
            for key in (*OBJECTIVES, "rp")
        }
        missing = max(x["available"] - x["active"] for x in paths)
        result.append(
            dict(
                case=cid,
                **worst,
                miss=missing,
                eligible=missing == 0 and worst["equity"] >= 10,
                pareto=False,
                regret=None,
            )
        )
    admitted = [r for r in result if r["eligible"]]
    if admitted:
        c = np.array([[r[key] for key in OBJECTIVES] for r in admitted]) * SIGN
        for row, z, loss in zip(admitted, c, _loss(c), strict=True):
            row.update(regret=float(loss), pareto=not np.any(np.all(c <= z, 1) & np.any(c < z, 1)))
    return sorted(
        result,
        key=lambda r: (
            not r["eligible"],
            not r["pareto"],
            r["regret"] if r["eligible"] else -r["equity"],
            r["dd"],
            r["hold_days"],
        ),
    )


def _cost(a: Array) -> Array:
    """Contiguous monthly metrics, worst scenario per objective, DD local to each month."""
    z = a[..., :6].mean(2)
    z[:, :, 3] = a[..., 3].max(2)
    return np.asarray((np.concatenate((z, a[..., :2].std(2, ddof=1)), 2) * SIGN).max(1))


def _validation(names: list[str], a: Array) -> Row:
    n = len(names)

    def ranks(train: Array, test: Array) -> Iterator[Row]:
        for label in ("equity", "balanced"):
            u, v = (_cost(s) for s in (train, test))
            x, y = (_loss(c) if label == "balanced" else c[:, 0] for c in (u, v))
            win = np.flatnonzero(x == x.min())
            for i in win:
                rank = 1 + int((y < y[i]).sum()) + (int((y == y[i]).sum()) - 1) / 2
                yield dict(
                    criterion=label,
                    case=names[i],
                    rank=rank,
                    weight=1 / len(win),
                    equity=float(-v[i, 0]),
                )

    pbo = {k: dict(below=0.0, ties=0.0) for k in ("equity", "balanced")}
    for blocks in itertools.combinations(range(8), 4):
        mask = np.isin(np.arange(24) // 3, blocks)
        for r in ranks(a[:, :, mask], a[:, :, ~mask]):
            p = pbo[r["criterion"]]
            p["below"] += r["weight"] * (r["rank"] > (n + 1) / 2)
            p["ties"] += r["weight"] * (r["rank"] == (n + 1) / 2)
    for p in pbo.values():
        p["pct"] = p["below"] * 100 / 70
        p["midhalf_pct"] = (p["below"] + 0.5 * p["ties"]) * 100 / 70
    walk = [
        dict(train_months=j, **r)
        for j in (12, 15, 18, 21)
        for r in ranks(a[:, :, :j], a[:, :, j : j + 3])
    ]
    eq = a[..., 0]
    nav = 100 + eq.cumsum(-1)
    require(bool((nav > 0).all()), "nonpositive Equity in DSR")
    gross = nav / (nav - eq)
    dsr = []
    for k in (1, 3):
        series = gross.reshape(n, 2, -1, k).prod(-1) - 1
        for j, order in enumerate(("OHLC", "OLHC")):
            x = series[:, j]
            valid = x.std(1) > 1e-12
            if valid.sum() < 2:
                continue
            sr = x[valid].mean(1) / x[valid].std(1, ddof=1)
            t = (x[valid] - x[valid].mean(1, keepdims=True)) / x[valid].std(1, keepdims=True)
            variance = (1 - (t**3).mean(1) * sr + ((t**4).mean(1) - 1) * sr**2 / 4) / (
                x.shape[1] - 1
            )
            for trials in (32, 128):
                g = 0.5772156649
                b = float(sr.std(ddof=1)) * (
                    (1 - g) * NORMAL.inv_cdf(1 - 1 / trials)
                    + g * NORMAL.inv_cdf(1 - 1 / (math.e * trials))
                )
                for i, s, v in zip(np.flatnonzero(valid), sr, variance, strict=True):
                    dsr.append(
                        dict(
                            case=names[i],
                            order=order,
                            months=k,
                            trials=trials,
                            sr=float(s),
                            benchmark=b,
                            pct=100 * NORMAL.cdf((s - b) / math.sqrt(v)) if v > 1e-12 else None,
                        )
                    )
    return dict(pbo=pbo, walk=walk, dsr=dsr)


def _forecast(names: list[str], a: Array) -> Row:
    """Predict the ten unused centre cells using only the two symmetric endpoints."""
    train = [i for i, k in enumerate(names) if DESIGN[k]["smooth"]]
    target = WAVES[2]
    require(len(train) == 20 and set(names).isdisjoint(target), "GP cannot see third wave")
    cells = [DESIGN[names[i]] for i in train] + [DESIGN[k] for k in target]
    x = np.array(
        [
            [
                (c["cap"] - 7) / 2,
                c["buy"] == "Q",
                c["rank"].endswith("Q"),
                c["rank"].endswith("U"),
                0.5 if "sqrt" in c["rank"] else float(c["rank"] != "R"),
            ]
            for c in cells
        ]
    )
    d = np.linalg.norm(x[:, None] - x[None], axis=-1) * math.sqrt(3)
    kernel = (1 + d) * np.exp(-d)
    quarters = np.stack([_cost(a[train, :, j : j + 3]) * SIGN for j in range(0, 24, 3)], axis=1)
    n = len(train)
    rows: Row = {}
    for f, key in enumerate(OBJECTIVES):
        y = quarters[:, :, f]
        avg = y.mean(1)
        scale = max(float(avg.var(ddof=1)), 1e-10)
        noise = np.cov(y - y.mean(0)) / 8 + np.eye(n) * scale * 1e-6
        K = scale * kernel
        V = np.linalg.solve(K[:n, :n] + noise, K[:n, n:])
        pred = avg.mean() + V.T @ (avg - avg.mean())
        sd = np.sqrt(np.maximum(0, np.diag(K[n:, n:] - K[n:, :n] @ V)))
        for i, cid in enumerate(target):
            simple = float(
                np.mean(
                    [
                        avg[j]
                        for j, c in enumerate(cells[:n])
                        if all(c[k] == DESIGN[cid][k] for k in ("buy", "rank"))
                    ]
                )
            )
            rows.setdefault(cid, {})[key] = dict(gp=float(pred[i]), sd=float(sd[i]), linear=simple)
    return rows


def _validate_forecast(names: list[str], a: Array, forecast: Row) -> Row:
    ix = [names.index(cid) for cid in WAVES[2]]
    y = np.mean([_cost(a[ix, :, j : j + 3]) * SIGN for j in range(0, 24, 3)], axis=0)
    return {
        key: {
            model: float(
                np.mean(
                    [abs(forecast[cid][key][model] - y[i, f]) for i, cid in enumerate(WAVES[2])]
                )
            )
            for model in ("gp", "linear")
        }
        for f, key in enumerate(OBJECTIVES)
    }


def _source(root: Path, wave: int) -> tuple[Row, list[Row]]:
    status = run.read_json(root / "status.json")
    study = run.read_json(verified(root / "study.json", status["study_sha256"]))
    digest = status["results_sha256"]
    rows: list[Row] = json.loads(verified(root / "results.json", digest).read_bytes())
    configs = SCHEDULE[wave - 1]
    require(
        status["status"] == "COMPLETE"
        and status["completed"] == status["total"] == len(rows)
        and study["adaptive"]["wave"] == wave
        and len(rows) == len(configs) * 4
        and {(r["config_id"], r["period"]) for r in rows}
        == set(itertools.product(configs, PERIODS)),
        "incomplete listing wave",
    )
    for r in rows:
        require(
            r["mr_v1"]["listing_study_v1"] == configs[r["config_id"]]
            and r["mr_v1"]["local_tp"] == "fixed"
            and not r["mr_v1"].get("wick_rank")
            and F(r["initial_capital"]) == 10000
            and len(r["venues"]) == 7
            and r["series_sha256"] == status["packet_hashes"][r["packet"]]["series.bin"],
            "listing policy or series mismatch",
        )
    published = minute._folder(root, digest)
    mins = run.read_json(root / "minutes-verified.json")
    verified(published / "catalog.msgpack.zst", mins["index_sha256"])
    markets = run.read_json(root / "assets-verified.json")
    require(
        markets == minute._index(published / "assets" / assets.INDEX, assets.FORMAT)
        and mins["results_sha256"] == markets["source"] == digest
        and mins["cases"] == len(rows),
        "wrong minute publication",
    )
    return dict(
        queue=study["adaptive"]["queue_sha256"],
        results=digest,
        study=status["study_sha256"],
        minutes=mins["index_sha256"],
        assets=run.sha256(root / "assets-verified.json"),
    ), rows


def _panel(scenarios: list[Row], wave: int) -> tuple[list[str], Array]:
    names = sorted(itertools.chain.from_iterable(WAVES[:wave]))
    lookup = {(r["case"], r["period"]): r for r in scenarios}
    require(
        len(lookup) == len(scenarios) and set(lookup) == set(itertools.product(names, PERIODS)),
        "missing or repeated scenario",
    )
    for p in PERIODS:
        control = lookup["C00", p]["venues"]
        for cid in names:
            r = lookup[cid, p]
            same = all(
                r["venues"][venue][field] == v[field]
                for venue, v in control.items()
                for field in ("funding", "available_months")
            )
            x = np.asarray(r["months"])
            require(
                same
                and x.shape == (int(p[:2]), len(FIELDS))
                and bool(np.isfinite(x).all())
                and bool((x[:, -1] >= 0).all())
                and bool((x[:, -1] + 1e-8 >= x[:, 1]).all())
                and all(
                    math.isclose(x[:, i].mean(), r[key], abs_tol=1e-8)
                    for i, key in [(0, "equity"), (1, "pnl"), (6, "rp")]
                ),
                "calendar, funding or monthly reconciliation mismatch",
            )
    return names, np.asarray([[lookup[cid, p]["months"] for p in PERIODS[2:]] for cid in names])


def _report(doc: Row) -> str:
    rows = doc["robust"]
    selected = [r["case"] for r in rows if r["eligible"]]
    lines = [
        f"# GRID · листинги · этап {doc['wave']}/3",
        "",
        f"Проверено {len(rows)} конфигураций и {len(doc['scenarios'])} сценариев.",
        "Моделирование по минутным свечам. Исторические правила B1 содержат допущения.",
        "Доходность равна результату за период, делённому на число месяцев и стартовые "
        "10 000 USDT. Для Equity, реализованного PnL и положительных закрытий RP приведён "
        "минимум среди четырёх сценариев. DD по закрытиям минут. Удержание взвешено "
        "по капиталу с учётом открытых позиций. HHI отражает концентрацию занятого капитала "
        "по биржам с учётом времени. Меньшее значение означает более равномерное распределение.",
        "",
        "Порог 10% роста Equity в месяц и торговлю во всех доступных бирже-месяцах "
        f"обеспечили {len(selected)} из {len(rows)}.",
        "",
        "| ID | BUY | R × | Equity % | PnL % | RP % | DD % | Суток | HHI | Рынков | "
        "σ Equity | σ PnL | Пропусков | Minimax |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in rows:
        c = DESIGN[r["case"]]
        s = "3%" if c["cap"] == 3 else f"{c['buy']} 3–{c['cap']}%"
        rank = c["rank"].replace("sqrt", "√").replace("R", "1")
        regret = "—" if r["regret"] is None else f"{r['regret']:.3f}"
        lines.append(
            f"| {r['case']} | {s} | {rank} | {r['equity']:.3f} | {r['pnl']:.3f} | "
            f"{r['rp']:.3f} | {r['dd']:.3f} | {r['hold_days']:.2f} | "
            f"{r['venue_hhi']:.3f} | {r['markets']} | {r['equity_sd']:.2f} | "
            f"{r['pnl_sd']:.2f} | {r['miss']} | {regret} |"
        )
    lines.extend(
        [
            "",
            "U учитывает пути USDT, Q все доступные котировки. R — protected без "
            "штрафа за тени. C19 проверяет исходный процентиль без сглаживания. "
            "Локальный SELL 8%. Для прошедших порог приведено максимальное нормированное "
            "отставание по восьми критериям. Фронт Парето имеет приоритет.",
            "",
            "## Парные сравнения",
            "",
            "Эффект в п. п. среднемесячного прироста Equity по 8 кварталам. "
            "Иерархическая модель учитывает различия пар и общий шок квартала. "
            "Порядки цен усреднены. Год с отдельного старта не дублируется в обучении.",
            "",
            "| Изменение | Пар | Эффект | 95% интервал | P(Δ > 0) |",
            "|---|---:|---:|---:|---:|",
        ]
    )
    for key, group in doc["contrasts"].items():
        effect = group["metrics"]["equity"]
        lines.append(
            f"| {key} | {effect['pairs']} | {effect['effect']:+.3f} | "
            f"{effect['low']:+.3f}…{effect['high']:+.3f} | "
            f"{100 * effect['positive']:.1f}% |"
        )
    val = doc["validation"]
    lines.extend(
        [
            "",
            "## Проверки устойчивости",
            "",
            "PBO рассчитан по 70 зависимым разбиениям 8 кварталов. В статистике "
            "отбора используется максимум месячной DD и среднее месячных охватов, "
            "удержания и концентрации. В итоговой таблице приведены метрики всего периода.",
            "",
        ]
    )
    for key, d in val["pbo"].items():
        lines.append(
            f"- {key} — PBO {d['pct']:.2f}%, с половиной пограничных случаев "
            f"{d['midhalf_pct']:.2f}%."
        )
    lines.extend(
        [
            "",
            "| Отбор | Мес. обучения | ID | Место в следующем квартале | Equity % |",
            "|---|---:|---|---:|---:|",
        ]
    )
    for r in val["walk"]:
        lines.append(
            f"| {r['criterion']} | {r['train_months']} | {r['case']} | "
            f"{r['rank']:g} | {r['equity']:.3f} |"
        )
    lines.extend(
        [
            "",
            "DSR использует доходность относительно Equity начала месяца, "
            "нулевую ставку, поправку на асимметрию и эксцесс. Показан минимум "
            "двух порядков. Промежуточный разброс Sharpe зависит от готовых вариантов. "
            "Оценки условны и не гарантируют будущую доходность.",
            "",
            "| ID | 32 испытания, месяцы | 128 испытаний, месяцы |"
            " 32 испытания, кварталы | 128 испытаний, кварталы |",
            "|---|---:|---:|---:|---:|",
        ]
    )
    for row in rows:
        cells = []
        for size, n in itertools.product((1, 3), (32, 128)):
            scores = [
                x["pct"]
                for x in val["dsr"]
                if x["case"] == row["case"]
                and x["months"] == size
                and x["trials"] == n
                and x["pct"] is not None
            ]
            cells.append(f"{min(scores):.2f}%" if len(scores) == 2 else "—")
        lines.append(f"| {row['case']} | " + " | ".join(cells) + " |")
    if doc.get("forecast"):
        lines.extend(
            [
                "",
                "## Проверка диапазона 3–7%",
                "",
                "Прогноз GP с ядром Матерна 3/2 и линейное среднее соседних "
                "диапазонов зафиксированы на втором этапе. Проверяется перенос "
                "между настройками на тех же рыночных датах.",
                "",
                "| ID | GP Equity % | σ модели | Линейный прогноз % |",
                "|---|---:|---:|---:|",
            ]
        )
        for cid, raw in doc["forecast"].items():
            f = raw["equity"]
            lines.append(f"| {cid} | {f['gp']:.3f} | {f['sd']:.3f} | {f['linear']:.3f} |")
    if doc.get("forecast_mae"):
        mae = doc["forecast_mae"]["equity"]
        lines.extend(
            [
                "",
                f"MAE по Equity для GP {mae['gp']:.3f} п. п., "
                f"для линейной оценки {mae['linear']:.3f} п. п.",
            ]
        )
    lines.extend(
        [
            "",
            "## Фактический охват и вклад сделок на тенях",
            "",
            "Доля RP на тенях учитывает локальные прибыльные SELL. "
            "Сценарии без 1 и 5 лучших суток исключают вклад этих дней в "
            "итоговую Equity с исходным знаменателем. Это оценка чувствительности.",
            "",
            "| ID | Период | Equity % | PnL % | RP % | Без 1 | Без 5 | DD % | "
            "Удержание, дни | Бирже-месяцы | BUY на тени % | RP на тени % | "
            "Продаж по делистингу | Их PnL, USDT |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for r in doc["scenarios"]:
        w = r["wick_rp_pct"]
        share = "—" if w is None else f"{w:.2f}"
        lines.append(
            f"| {r['case']} | {r['period']} | {r['equity']:.3f} | {r['pnl']:.3f} | "
            f"{r['rp']:.3f} | {r['no_best_days']['1']:.3f} | {r['no_best_days']['5']:.3f} "
            f"| {r['dd']:.2f} | {r['hold_days']:.2f} | {r['active']}/{r['available']} | "
            f"{r['wick_buy_pct']:.2f} | {share} | {r['delist_sales']} | {r['delist_pnl']:.2f} |"
        )
    lines.extend(
        [
            "",
            "## Распределение шага BUY",
            "",
            "В каждой ячейке три счётчика. Слева направо идут попадания в топ, "
            "попытки планирования и начатые циклы. Для каждого шага приведены отдельные суммы.",
            "",
            "| ID | Период | 3% | 4% | 5% | 6% | 7% | 8% | 9% |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for r in doc["scenarios"]:
        cells = [
            " / ".join(
                str(r[k].get(str(i), 0)) for k in ("selected_by_step", "planned_by_step", "steps")
            )
            for i in range(3, 10)
        ]
        lines.append(f"| {r['case']} | {r['period']} | " + " | ".join(cells) + " |")
    lines.extend(
        [
            "",
            "## Биржи",
            "",
            "| ID | Период | Биржа | BUY | SELL | PnL, USDT | RP, USDT | Доля капитала % |"
            " Активных месяцев |",
            "|---|---|---|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for r in doc["scenarios"]:
        for venue, v in r["venues"].items():
            lines.append(
                f"| {r['case']} | {r['period']} | {venue} | {v['buy_count']} | "
                f"{v['sell_count']} | {v['pnl']:.2f} | {v['rp']:.2f} | "
                f"{v['cost_time_pct']:.2f} | {v['active_months']}/{v['available_months']} |"
            )
    return "\n".join(lines) + "\n"


def analyze(roots: list[Path], out: Path) -> Row:
    require(1 <= len(roots) <= 3, "expected 1, 2 or 3 sequential waves")
    wave = len(roots)
    sources = []
    previous: Row = {}
    for j, root in enumerate(roots, 1):
        stamp, rows = _source(root, j)
        sources.append(stamp)
        require(stamp["queue"] == sources[0]["queue"], "different listing queues")
        if j < wave:
            earlier = out / f"wave-{j}.json"
            digest = earlier.with_suffix(".sha256").read_text().strip()
            previous = run.read_json(verified(earlier, digest))
            require(
                previous["sources"] == sources and previous["wave"] == j,
                "stale earlier wave report",
            )
    assert roots
    out.mkdir(parents=True, exist_ok=True)
    target = out / f"wave-{wave}.json"
    if target.exists():
        doc = run.read_json(target)
        require(doc["sources"] == sources and doc["wave"] == wave, "different wave inputs")
    else:
        scenarios = previous.get("scenarios", []).copy()
        count = min(len(rows), 32, len(os.sched_getaffinity(0)))
        with ProcessPoolExecutor(
            max_workers=count, mp_context=multiprocessing.get_context("spawn")
        ) as pool:
            futures = [pool.submit(_case, roots[-1], sources[-1]["results"], r) for r in rows]
            scenarios.extend(f.result() for f in futures)
        scenarios.sort(key=lambda r: (r["case"], r["period"]))
        names, panel = _panel(scenarios, wave)
        doc = dict(
            schema="grid-listing-analysis-v1",
            wave=wave,
            sources=sources,
            design={cid: DESIGN[cid] for cid in names},
            scenarios=scenarios,
            month_fields=FIELDS,
            robust=_robust(names, scenarios),
            contrasts=_contrasts(names, panel),
            validation=_validation(names, panel),
        )
        if wave == 2:
            doc["forecast"] = _forecast(names, panel)
        if wave == 3:
            doc.update(
                forecast=previous["forecast"],
                forecast_sha256=run.sha256(out / "wave-2.json"),
                forecast_mae=_validate_forecast(names, panel, previous["forecast"]),
            )
        atomic_text(
            target, json.dumps(doc, ensure_ascii=False, allow_nan=False, sort_keys=True) + "\n"
        )
        doc = run.read_json(target)
    atomic_text(target.with_suffix(".sha256"), run.sha256(target) + "\n")
    atomic_text(target.with_suffix(".md"), _report(doc))
    return doc


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("roots", type=Path, nargs="+")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    analyze(args.roots, args.out)
