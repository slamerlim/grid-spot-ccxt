"""Read verified GRID publications and compare listing ladders without re-running the engine."""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import math
from collections import defaultdict
from contextlib import closing
from datetime import UTC, datetime
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import numpy as np

from scripts import asset_minutes as assets
from scripts import market_overview, minute_series
from scripts import mr_listing_analysis as base
from scripts import research_sweep as run
from scripts.mr_inputs import canonical
from scripts.mr_listing_analysis import PERIODS, Array
from scripts.mr_listing_study import FAST_CURVES, FLOOR_CURVES, PATH_DESIGN, TOP_CURVES
from scripts.research_accounting_output import require
from scripts.results_accounting import DAY, METRICS, verified
from scripts.results_daily import SCHEMA, checked_profit
from scripts.results_viewer_jobs import DetailCatalog
from scripts.top_cadence_report import atomic_text

Row = dict[str, Any]
FIELDS = ("equity", "pnl", "rp", "peak_spent")
MAXIMIZE = (
    "rp_peak",
    "equity",
    "pnl",
    "coverage",
    "markets",
    "effective_venues",
    "effective_markets",
)
MINIMIZE = (
    "dd",
    "equity_sd",
    "pnl_sd",
    "hold_days",
    "top_market_rp_pct",
)
OBJECTIVES = MAXIMIZE + MINIMIZE


def _months(cat: DetailCatalog, binding: Row, row: Row, window: list[int]) -> list[list[float]]:
    """Signed close-to-close changes, positive closures and contemporaneous spent highs."""
    lo, hi = window
    sid = binding["uid"] + "/total"
    (record,) = cat.rows("profit", sid)
    gains = checked_profit(
        record, binding["source"], row["trade_hash"], lo // DAY, hi // DAY, row["realized_profit"]
    )
    days = (entry for block in cat.rows("days", sid) for entry in block["data"])
    eq = pnl = peak = profit = F()
    months: list[list[float]] = []
    for i, ((stamp, data), gain) in enumerate(zip(days, gains, strict=True)):
        require(stamp == lo + i * DAY, "wrong UTC daily clock")
        peak = max(peak, F(data[METRICS.index("spent")][1]))
        profit += gain
        if datetime.fromtimestamp((stamp + DAY) // 1000, UTC).day == 1:
            end_eq, end_pnl = (F(data[METRICS.index(k)][3]) for k in ("equity", "rp"))
            months.append(
                [
                    float((end_eq - eq) / 100),
                    float((end_pnl - pnl) / 100),
                    float(profit / 100),
                    float(peak),
                ]
            )
            eq, pnl, profit, peak = end_eq, end_pnl, F(), F()
    require(
        len(months) == row["months"]
        and eq == F(row["total_pnl"])
        and pnl == F(row["realized_pnl"])
        and max(x[3] for x in months) == float(F(row["spent_peak"])),
        "inconsistent monthly cash flows or capital peak",
    )
    return months


def _tape(doc: Row, row: Row) -> str:
    """The native trade hash includes config_id. Compare all per-market event blocks instead."""
    require(doc["series"] == row["series_sha256"], "different market tape")
    refs = doc["refs"][row["config_id"]]
    h = hashlib.sha256()
    for market, entries in sorted(refs.items()):
        h.update(canonical([market, len(entries)]))
        for _, _, _, digest in entries:
            h.update(digest)
    return h.hexdigest()


def _effective(counts: list[float]) -> float:
    v = np.asarray(counts, dtype=float)
    return 1 / base._hhi(v) if v.sum() else 0.0


def _scenario(
    root: Path, digest: str, r: Row, risk: Row, months: list[list[float]], cfg: Row
) -> Row:
    cid, p = r["config_id"], r["period"]
    design = dict(cfg["mr_v1"]["listing_study_v1"])
    split = design.get("split_v1")
    require(
        cfg["mr_v1"] == r["mr_v1"]
        and cfg["mr_v1"]["local_tp"] == "fixed"
        and F(cfg["tp_pct"]) == 8
        and F(r["initial_capital"]) == 10000
        and r["months"] == int(p[:2])
        and r["order"].lower() == p[3:]
        and len(r["venues"]) == 7
        and risk["trade_hash"] == r["trade_hash"],
        "incompatible scenarios",
    )
    sell = "inverse3-9" if split else "fixed8"
    design.update(sell=sell, top=cfg["portfolio_selection_v1"]["top_k"])
    source = (root, digest, cid, p)
    markets = market_overview.overview(source)
    if not markets:
        raise ValueError("missing verified market overview")
    buys = [v["buy_count"] for v in markets.values()]
    profit = [F(v["realized_profit"]) for v in markets.values()]
    rp = F(r["realized_profit"])
    peak = F(r["spent_peak"])
    require(
        sum(buys) == r["buy_count"] > 0
        and sum(profit) == rp > 0
        and peak > 0
        and 100 * rp / r["months"] / peak == F(r["monthly_realized_profit_pct_of_peak_spent"]),
        "market totals or RP basis mismatch",
    )
    venues = r["venues"]
    active = sum(x["active_months"] for x in venues.values())
    available = sum(x["available_months"] for x in venues.values())
    path = minute_series._folder(root, digest) / "assets"
    journal = assets._catalog(path, digest, r["packet"])
    return dict(
        config=cid,
        period=p,
        design=design,
        months=months,
        root=root.name,
        events=_tape(journal, r),
        venues=venues,
        funding=r["funding"],
        rp_peak=float(100 * rp / r["months"] / peak),
        passes=100 * rp >= 10 * r["months"] * peak,
        equity=float(F(r["total_pnl"]) / r["months"] / 100),
        pnl=float(F(r["realized_pnl"]) / r["months"] / 100),
        rp=float(rp / r["months"] / 100),
        equity_sd=float(np.std(np.array(months)[:, 0], ddof=1)),
        pnl_sd=float(np.std(np.array(months)[:, 1], ddof=1)),
        peak_spent=float(peak),
        dd=float(F(risk["minute"]["dd_pct"])),
        dd_initial=float(F(r["max_drawdown"]) / 100),
        hold_days=float(F(r["holding_days"])),
        stuck_pct=float(100 * F(r["stuck_spent"]) / peak),
        active=active,
        available=available,
        coverage=100 * active / available,
        markets=sum(x > 0 for x in buys),
        effective_markets=_effective(buys),
        effective_venues=_effective([v["buy_count"] for v in venues.values()]),
        effective_rp_markets=_effective(list(map(float, profit))),
        top_market_rp_pct=float(100 * max(profit) / rp),
        steps=r["cycle_step_counts"],
    )


def _read(root: Path) -> tuple[Row, list[Row]]:
    handoff = run.read_json(root / "handoff.json")
    status = run.read_json(verified(root / "status.json", handoff["status_sha256"]))
    study = run.read_json(verified(root / "study.json", status["study_sha256"]))
    digest = status["results_sha256"]
    rows = json.loads(verified(root / "results.json", digest).read_bytes())
    report = run.read_json(verified(root / "density-report.json", handoff["report_sha256"]))
    risks = {(r["config_id"], r["period"]): r for r in report["cases"]}
    configs = {c["id"]: c for c in study["catalogue"]}
    source = {(r["config_id"], r["packet"]): r for r in rows}
    folder = minute_series._folder(root, digest)
    mins = run.read_json(root / "minutes-verified.json")
    verified(folder / "catalog.msgpack.zst", mins["index_sha256"])
    require(
        status["status"] == "COMPLETE"
        and run.read_json(root / "publication/status.json")["status"] == "PUBLISHED"
        and study["policy"] == "B1"
        and study["delisting_exit_v1"] is True
        and study["adaptive"]["schema"] == "grid-mr-listing-study-v1"
        and mins["results_sha256"] == report["results_sha256"] == digest
        and mins["study_sha256"] == status["study_sha256"]
        and status["completed"]
        == status["total"]
        == len(source)
        == len(rows)
        == len(risks)
        == mins["cases"]
        and set(risks) == set(itertools.product(configs, PERIODS))
        and run.read_json(root / "assets-verified.json")
        == minute_series._index(folder / "assets" / assets.INDEX, assets.FORMAT),
        "incomplete listing study",
    )
    cases: list[Row] = []
    for manifest in sorted((root / "publication/packs" / digest).glob("*/*/manifest.json")):
        pack = manifest.parent
        packet = pack.parent.name
        spec = run.read_json(verified(manifest, pack.name))
        require(
            spec["identity"]["study"] == digest
            and spec["identity"]["packet"] == packet
            and spec["schema"] == SCHEMA
            and spec["metrics"] == list(METRICS),
            "wrong publication",
        )
        for name in ("details.sqlite", "details.bin"):
            verified(pack / name, spec["files"][name])
        with closing(DetailCatalog(pack)) as cat:
            for (uid,) in cat.connection.execute("SELECT scope FROM records WHERE kind='binding'"):
                (binding,) = cat.rows("binding", uid)
                cid = binding["scenario"].split(" · ")[0]
                r = source.pop((cid, packet))
                p = r["period"]
                require(
                    binding["source"] == digest
                    and binding["uid"] == uid
                    and binding["trade_hash"] == r["trade_hash"]
                    and r["series_sha256"] == status["packet_hashes"][packet]["series.bin"],
                    "invalid daily binding",
                )
                window = study["windows"]["annual" if p.startswith("12") else "continuous"]
                cases.append(
                    _scenario(
                        root,
                        digest,
                        r,
                        risks[cid, p],
                        _months(cat, binding, r, window),
                        configs[cid],
                    )
                )
    require(not source, "missing daily histories")
    receipt = dict(
        root=str(root),
        results=digest,
        study=status["study_sha256"],
        inputs=run.sha256(root / "input-set.json"),
        build=study["binary_sha256"],
        windows=study["windows"],
        report=handoff["report_sha256"],
    )
    return receipt, cases


def _merge(rows: list[Row]) -> tuple[list[Row], dict[str, list[str]], list[Row]]:
    unique: dict[tuple[str, str], Row] = {}
    repeats = []
    for r in rows:
        key = r["config"], r["period"]
        if key in unique:
            prev = unique[key]
            require(
                dict(r, root=None, dd_initial=None) == dict(prev, root=None, dd_initial=None),
                "reused ID differs",
            )
            repeats.append(
                dict(
                    config=key[0],
                    period=key[1],
                    roots=[prev["root"], r["root"]],
                    dd_initial=[prev["dd_initial"], r["dd_initial"]],
                )
            )
            if prev["dd_initial"] >= r["dd_initial"]:
                continue
        unique[key] = r
    names = sorted({k[0] for k in unique})
    require(set(unique) == set(itertools.product(names, PERIODS)), "missing scenario")
    groups: dict[tuple[str, ...], list[str]] = defaultdict(list)
    for cid in names:
        group = []
        for p in PERIODS:
            r = unique[cid, p]
            ref = unique[names[0], p]
            require(
                r["funding"] == ref["funding"]
                and r["available"] == ref["available"]
                and r["design"] == unique[cid, PERIODS[0]]["design"],
                "unmatched scenarios",
            )
            group.append(r["events"])
        matches = groups[tuple(group)]
        if matches:
            for p in PERIODS:
                a, b = unique[cid, p], unique[matches[0], p]
                require(
                    all(a[k] == b[k] for k in (*OBJECTIVES, "months", "venues", "passes")),
                    "same event digest but distinct economics",
                )
        matches.append(cid)
    aliases = {ids[0]: ids[1:] for ids in groups.values() if len(ids) > 1}
    return [unique[k] for k in sorted(unique)], aliases, repeats


def sample(roots: list[Path]) -> Row:
    require(bool(roots), "no inputs")
    receipts = []
    raw = []
    for root in roots:
        stamp, rows = _read(root)
        print(root.name, len(rows), flush=True)
        receipts.append(stamp)
        require(
            all(stamp[k] == receipts[0][k] for k in ("windows", "inputs")),
            "incompatible source histories",
        )
        raw.extend(rows)
    scenarios, aliases, repeats = _merge(raw)
    return dict(
        sources=receipts,
        monthly_fields=FIELDS,
        periods=PERIODS,
        scenarios=scenarios,
        aliases=aliases,
        repeats=repeats,
    )


def _family(d: Row) -> str:
    if "top_rank_v1" in d:
        return "top"
    if "path_power_v1" in d:
        return "power"
    if "split_v1" in d:
        return "inverse"
    return "wide" if d["ceiling"] >= 30 else "narrow"


def _score(a: Array) -> dict[str, Array]:
    """Both scores use only the supplied months, even in disjoint CSCV folds."""
    return {
        "rp_peak": (a[..., 2].mean(2) * 10000 / a[..., 3].max(2)).min(1),
        "equity": a[..., 0].mean(2).min(1),
    }


def _dsr(names: list[str], a: Array) -> list[Row]:
    """Deflate NAV Sharpe using the observed cross-sectional spread and trial count."""
    n = len(names)
    nav = 100 + a[..., 0].cumsum(-1)
    require(bool((nav > 0).all()), "nonpositive Equity in DSR")
    gross = nav / (nav - a[..., 0])
    out = []
    for k in (1, 3):
        series = gross.reshape(n, 2, -1, k).prod(-1) - 1
        for j, order in enumerate(("OHLC", "OLHC")):
            x = series[:, j]
            valid = x.std(1) > 1e-12
            if valid.sum() < 2:
                continue
            s = x[valid].mean(1) / x[valid].std(1, ddof=1)
            z = (x[valid] - x[valid].mean(1, keepdims=True)) / x[valid].std(1, keepdims=True)
            variance = (1 - (z**3).mean(1) * s + ((z**4).mean(1) - 1) * s**2 / 4) / (x.shape[1] - 1)
            for trials in (n, 4 * n):
                gamma = 0.5772156649
                b = float(s.std(ddof=1)) * (
                    (1 - gamma) * base.NORMAL.inv_cdf(1 - 1 / trials)
                    + gamma * base.NORMAL.inv_cdf(1 - 1 / (math.e * trials))
                )
                for i, sr, v in zip(np.flatnonzero(valid), s, variance, strict=True):
                    out.append(
                        dict(
                            config=names[i],
                            order=order,
                            months=k,
                            trials=trials,
                            sr=float(sr),
                            benchmark=b,
                            pct=100 * base.NORMAL.cdf((sr - b) / math.sqrt(v))
                            if v > 1e-12
                            else None,
                        )
                    )
    return out


def _validation(names: list[str], a: Array) -> Row:
    require(a.shape == (len(names), 2, 24, 4) and bool((a[..., 3] > 0).all()), "bad panel")
    n = len(names)

    def rank(train: Array, test: Array) -> list[Row]:
        scores = _score(test)
        rows = []
        for label, x in _score(train).items():
            winners = np.flatnonzero(x == x.max())
            y = scores[label]
            for i in winners:
                r = 1 + int((y > y[i]).sum()) + (int((y == y[i]).sum()) - 1) / 2
                rows.append(
                    dict(
                        criterion=label,
                        config=names[i],
                        rank=r,
                        weight=1 / len(winners),
                        train=float(x[i]),
                        **{k: float(v[i]) for k, v in scores.items()},
                    )
                )
        return rows

    pbo: Row = {}
    if n > 1:
        for blocks in itertools.combinations(range(8), 4):
            mask = np.isin(np.arange(24) // 3, blocks)
            for r in rank(a[:, :, mask], a[:, :, ~mask]):
                p = pbo.setdefault(r["criterion"], dict(below=0.0, ties=0.0))
                p["below"] += r["weight"] * (r["rank"] > (n + 1) / 2)
                p["ties"] += r["weight"] * (r["rank"] == (n + 1) / 2)
        for p in pbo.values():
            p["pct"] = p["below"] * 100 / 70
            p["midhalf_pct"] = (p["below"] + 0.5 * p["ties"]) * 100 / 70
    walk = [
        dict(train_months=j, **r)
        for j in (12, 15, 18, 21)
        for r in rank(a[:, :, :j], a[:, :, j : j + 3])
    ]
    return dict(n=n, pbo=pbo, walk=walk, dsr=_dsr(names, a))


def _robust(paths: list[list[Row]]) -> list[Row]:
    rows = []
    for cases in paths:
        r = cases[0]
        low = (*MAXIMIZE, "rp", "effective_rp_markets")
        high = (*MINIMIZE, "dd_initial", "stuck_pct", "peak_spent")
        rows.append(
            dict(
                config=r["config"],
                family=_family(r["design"]),
                design=r["design"],
                passes=all(x["passes"] for x in cases),
                buys_per_month=min(
                    sum(v["buy_count"] for v in x["venues"].values()) / len(x["months"])
                    for x in cases
                ),
                sells_per_month=min(
                    sum(v["sell_count"] for v in x["venues"].values()) / len(x["months"])
                    for x in cases
                ),
                missing=max(x["available"] - x["active"] for x in cases),
                **{k: min(x[k] for x in cases) for k in low},
                **{k: max(x[k] for x in cases) for k in high},
            )
        )
    # Distinct fronts so a failure of the RP floor can never outrank a feasible policy.
    for passed in (True, False):
        group = [r for r in rows if r["passes"] == passed]
        if not group:
            continue
        c = np.array([[r[k] * (-1 if k in MAXIMIZE else 1) for k in OBJECTIVES] for r in group])
        for r, z, loss in zip(group, c, base._loss(c), strict=True):
            r.update(regret=float(loss), pareto=not np.any(np.all(c <= z, 1) & np.any(c < z, 1)))
    return sorted(
        rows, key=lambda r: (not r["passes"], not r["pareto"], r["regret"], -r["rp_peak"])
    )


def _pairs(names: list[str], designs: list[Row]) -> dict[str, list[tuple[int, int]]]:
    """Match whole policies, never a prefix shared by unrelated variants."""
    index = {canonical(d): i for i, d in enumerate(designs)}
    require(len(index) == len(names), "same design produced distinct paths")
    pairs: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for i, d in enumerate(designs):

        def add(label: str, control: Row, case: int = i) -> None:
            ref = index.get(canonical(control))
            if ref is not None:
                pairs[label].append((case, ref))

        if "top_rank_v1" in d:
            plain = d.copy()
            curve = plain.pop("top_rank_v1")["curve"]
            if curve == "density4":
                for tag, other in (("T11", "rank34min4"), ("T08", "rank3clip4"), ("T07", "rank3")):
                    if tag == "T07" and not any("T07" in n.split("-") for n in names):
                        continue
                    add(f"T12 vs {tag}", dict(plain, top_rank_v1=dict(curve=other)))
                continue
            if curve in FLOOR_CURVES:
                code = f"T{FLOOR_CURVES.index(curve) + 8:02d}"
                control = dict(plain, top_rank_v1=dict(curve="rank3"))
                ref = index.get(canonical(control))
                if ref is not None:
                    label = "T07" if "T07" in names[ref].split("-") else "T04"
                    add(f"{code} vs {label}", control)
                    add(f"T08-T11 vs {label}", control)
                if code == "T09":
                    add("T09 vs T08", dict(plain, top_rank_v1=dict(curve="rank3clip4")))
                if code in ("T10", "T11"):
                    add(f"{code} vs T09", dict(plain, top_rank_v1=dict(curve="rank3min4")))
                continue
            code = f"T{(*TOP_CURVES, *FAST_CURVES).index(curve) + 1:02d}"
            if curve == "rank3" and "T07" in names[i].split("-"):
                code = "T07"
            if curve in FAST_CURVES:
                add(f"{code} vs T02", dict(plain, top_rank_v1=dict(curve="rank")))
                add("T03-T06 vs T02", dict(plain, top_rank_v1=dict(curve="rank")))
            add(f"{code} vs V29", plain)
            add(f"{code} vs L02", dict(plain, path_power_v1=dict(max_pct=50, exponent=2)))
            if code == "T02":
                add("T02 vs T01", dict(plain, top_rank_v1=dict(curve="log")))
        elif "path_power_v1" in d:
            plain = d.copy()
            power = plain.pop("path_power_v1")
            cap, exp = power["max_pct"], power["exponent"]
            if (cap, exp) == PATH_DESIGN[1]:
                for j, (m, e) in enumerate(PATH_DESIGN[:7], 1):
                    if j != 2:
                        add(f"L02 vs L{j:02d}", dict(d, path_power_v1=dict(max_pct=m, exponent=e)))
                add("L02 vs V29", plain)
            else:
                add(f"Q^{exp} M{cap} vs inverse", plain)
            if exp != 1:
                add(f"Q^{exp} vs Q^1", dict(d, path_power_v1=dict(power, exponent=1)))
        elif "split_v1" in d:
            v = d["split_v1"]
            for field, values in (
                ("venue_seats", (1, 20, 30)),
                ("buy_increment", (10, 5, 1)),
                ("av_tenths", (-1, 0, 1, 2)),
            ):
                for target in values[: values.index(v[field])]:
                    if field == "av_tenths" and target != -1:
                        continue
                    add(
                        f"{field} {v[field]} vs {target}",
                        dict(d, split_v1=dict(v, **{field: target})),
                    )
            if v == dict(buy_increment=10, venue_seats=1, av_tenths=-1):
                fixed = dict(d, sell="fixed8")
                del fixed["split_v1"]
                add("split + inverse vs fixed8", fixed)
        else:
            if d["source"] == "eqb":
                add("EQB vs USDT", dict(d, source="usdt"))
            if d["rating"] != "base":
                add(f"rating {d['rating']} vs base", dict(d, rating="base"))
            if d["ceiling"] in {7, 9, 30, 50}:
                ref_cap = {7: 5, 9: 7, 30: 9, 50: 30}[d["ceiling"]]
                add(f"cap {d['ceiling']} vs {ref_cap}", dict(d, ceiling=ref_cap))
    return pairs


def _contrasts(names: list[str], designs: list[Row], a: Array) -> Row:
    out: Row = {}
    for label, arms in _pairs(names, designs).items():
        result: Row = dict(pairs=[(names[i], names[j]) for i, j in arms])
        for block, length in (("monthly", 1), ("quarterly", 3)):
            m = a.reshape(len(names), 2, -1, length, 4)
            # The two orders are alternative paths of one observed market, not replicates.
            metrics = m.mean(3)
            metrics[..., 3] = metrics[..., 2] * 10000 / m[..., 3].max(3)
            panel = metrics.mean(1)
            delta = np.array([panel[i] - panel[j] for i, j in arms])
            effects = {}
            for k, key in enumerate(("equity", "pnl", "rp", "rp_peak")):
                model = base._posterior(delta[:, :, k], 10 if k == 3 else 1)
                model["positive_blocks"] = model.pop("positive_quarters")
                effects[key] = model
            result[block] = effects
        out[label] = result
    return out


def analyze(data: Row) -> Row:
    aliases = set(itertools.chain.from_iterable(data["aliases"].values()))
    rows = {(r["config"], r["period"]): r for r in data["scenarios"]}
    names = sorted({cid for cid, _ in rows} - aliases)
    paths = [[rows[cid, p] for p in PERIODS] for cid in names]
    designs = [cases[0]["design"] for cases in paths]
    months = np.array([[s["months"] for s in cases[2:]] for cases in paths], dtype=float)
    robust = _robust(paths)
    groups: Row = {}
    for family in ["all", *sorted({_family(d) for d in designs})]:
        ids = [i for i, d in enumerate(designs) if family == "all" or family == _family(d)]
        members = [r for r in robust if family == "all" or r["family"] == family]
        span = {
            k: [min(r[k] for r in members), max(r[k] for r in members)]
            for k in (
                *OBJECTIVES,
                "effective_rp_markets",
                "dd_initial",
                "stuck_pct",
                "missing",
                "buys_per_month",
                "sells_per_month",
            )
        }
        groups[family] = dict(
            ranges=span,
            passes=sum(r["passes"] for r in members),
            **_validation([names[i] for i in ids], months[ids]),
        )
    return dict(
        objectives=dict(maximize=MAXIMIZE, minimize=MINIMIZE),
        groups=groups,
        robust=robust,
        contrasts=_contrasts(names, designs, months),
    )


def _report(doc: Row) -> str:
    lines = [
        "# GRID. Листинги, активность и экономика сетки",
        "",
        "Во всех четырёх сценариях цель равна 10% в месяц. RP — сумма прибыльных "
        "закрытий после комиссий. Делитель — число месяцев и максимальный одновременный "
        "spent за весь сценарий. RP не учитывает убыточные закрытия. Изменение Equity "
        "и реализованный PnL приведены в среднем за месяц к начальным 10 000 USDT.",
        "",
        "Ниже у каждой метрики показано худшее из двух стартов × двух порядков цен. "
        "Для прошедших и не прошедших цель построены отдельные Парето-фронты. "
        "Внутри них порядок задан наибольшим нормированным отставанием от лучшего "
        f"по {len(OBJECTIVES)} показателям из validation.json. Приоритет у прошедших порог. "
        "Эффективное число рынков и бирж — обратный индекс концентрации долей BUY. "
        "Факт активности за месяц фиксирует хотя бы один BUY или SELL. "
        "Удержание оценивается по интегралу spent к сумме вложений.",
        "",
        "DD — от предыдущего максимума Equity по минутным закрытиям. "
        "DD₀ — max_drawdown по всем точкам к стартовому капиталу. "
        "У старых C метод DD₀ менялся, поэтому он показан отдельно, в отборе участвует DD. "
        "При совпадающих исполнениях и разном DD₀ сохранено большее значение. "
        "Повторы контрольных запусков и полностью совпадающие траектории удалены "
        "из отбора и статистики, соответствия записаны в sample.json.",
        "",
        "| Конфигурация | RP/пик, % | Equity, % | PnL, % | DD, % | DD₀, % | Дни | Бирже-месяцы, % "
        "| Рынки | Эфф. рынки | Эфф. биржи | BUY/мес. | SELL/мес. | Парето |",
        "|---|" + "---:|" * 13,
    ]
    for r in doc["robust"]:
        lines.append(
            f"| {r['config']} | {r['rp_peak']:.3f} | {r['equity']:.3f} | {r['pnl']:.3f} "
            f"| {r['dd']:.2f} | {r['dd_initial']:.2f} | {r['hold_days']:.2f} | {r['coverage']:.2f} "
            f"| {r['markets']} | {r['effective_markets']:.1f} | {r['effective_venues']:.2f} "
            f"| {r['buys_per_month']:.1f} | {r['sells_per_month']:.1f} "
            f"| {'да' if r['pareto'] else 'нет'} |"
        )
    lines.extend(
        [
            "",
            "## Проверка во времени",
            "",
            "Узкие и широкие сетки с фиксированным SELL 8% обозначены narrow и wide. "
            "В серии inverse применяется SELL 3–9% и отдельный шаг BUY. "
            "Серия power меняет BUY по степенной функции числа путей. "
            "В серии top границы логарифма T01 и место по листингам T02–T12 задаёт текущий топ. "
            "T07 повторяет правила T04, у T08–T12 нижняя граница BUY равна 4%. "
            "В T12 плотность заявок (1 / шаг BUY) линейно растёт с долей активов, "
            "имеющих меньше листингов. Активы с тем же числом листингов в долю не входят. "
            "Все расчёты ниже используют только непрерывный 24-месячный старт. "
            "Последние 12 месяцев каждой истории уже учтены один раз. "
            "Каждый раз отбор делается по худшему из двух порядков цен.",
            "",
            "В Walk-Forward после первых 12 месяцев окно обучения расширяется на три месяца. "
            "Критерий RP вычислен со своим пиком spent для каждого учёбного и тестового окна. "
            "Расчёт использует непрерывные позиции. При смене победителя доходности разных "
            "траекторий нельзя складывать. Выбор семейства на тех же данных ретроспективен.",
            "",
            "PBO — доля 70 разбиений 4 из 8 кварталов, где выбранный лидер оказался ниже "
            "медианы оставшихся кварталов. Точное попадание на медиану учитывается с весом ½. "
            "При равенстве победителей вес делится поровну. DSR рассчитан по доходностям "
            "Equity к началу месяца или квартала с нулевой безрисковой ставкой. "
            "Для лучшего по RP ниже дан худший месячный DSR из двух порядков цен. "
            "Число испытаний равно числу разных траекторий группы, в JSON есть стресс с 4×. "
            "Истории короткие и зависимые. Низкий PBO не гарантирует достижения цели.",
            "",
            "| Группа | Достигли цели | PBO RP, % | PBO Equity, % | Лидер RP | DSR, % |",
            "|---|---:|---:|---:|---|---:|",
        ]
    )
    for family, g in doc["groups"].items():
        if not g["pbo"]:
            continue
        leader = max(
            (r for r in doc["robust"] if family in ("all", r["family"])), key=lambda r: r["rp_peak"]
        )
        dsr = [
            x["pct"]
            for x in g["dsr"]
            if x["config"] == leader["config"]
            and x["months"] == 1
            and x["trials"] == g["n"]
            and x["pct"] is not None
        ]
        d = f"{min(dsr):.2f}" if len(dsr) == 2 else "—"
        lines.append(
            f"| {family} | {g['passes']}/{g['n']} | {g['pbo']['rp_peak']['midhalf_pct']:.2f} "
            f"| {g['pbo']['equity']['midhalf_pct']:.2f} | {leader['config']} | {d} |"
        )
    lines.extend(
        [
            "",
            "| Группа | Отбор | Месяцев до теста | Выбран | RP/пик, % | Equity, % | Место |",
            "|---|---|---:|---|---:|---:|---:|",
        ]
    )
    for family, g in doc["groups"].items():
        for w in g["walk"]:
            lines.append(
                f"| {family} | {w['criterion']} | {w['train_months']} | {w['config']} "
                f"| {w['rp_peak']:.2f} | {w['equity']:.2f} | {w['rank']:g} |"
            )
    lines.extend(
        [
            "",
            "## Парные сравнения",
            "",
            "Оценки в процентных пунктах за месяц, в скобках 95% байесовский интервал. "
            "Использованы случайные эффекты пары и месяца с интегрированием по сетке дисперсий "
            "и усреднением двух порядков цен до расчёта. При одной паре доступна только "
            "вариация во времени. Проверка на восьми кварталах включена в validation.json. "
            "В столбце RP использован пик соответствующего месяца. Это отдельная локальная "
            "оценка эффекта, для цели применён только пик всего периода. Совместная смена "
            "нескольких правил и различия сборок не позволяют разделить их влияние.",
            "",
            "| Изменение | Пар | RP/пик месяца | Equity | Реализованный PnL |",
            "|---|---:|---:|---:|---:|",
        ]
    )
    for label, result in doc["contrasts"].items():
        cells = [result["monthly"][k] for k in ("rp_peak", "equity", "pnl")]
        lines.append(
            f"| {label} | {len(result['pairs'])} | "
            + " | ".join(f"{x['effect']:+.2f} ({x['low']:+.2f}…{x['high']:+.2f})" for x in cells)
            + " |"
        )
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("studies", nargs="+", type=Path)
    args = parser.parse_args()
    data = sample(args.studies)
    result = analyze(data)
    args.out.mkdir(parents=True, exist_ok=True)
    for name, doc in (("sample", data), ("validation", result)):
        atomic_text(
            args.out / (name + ".json"),
            json.dumps(doc, allow_nan=False, ensure_ascii=False, sort_keys=True) + "\n",
        )
    atomic_text(args.out / "validation.md", _report(result))


if __name__ == "__main__":
    main()
