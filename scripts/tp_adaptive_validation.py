"""CSCV, deflated Sharpe and archive reconciliation on exact monthly closed profits."""

from __future__ import annotations

import hashlib
import itertools
import math
from bisect import bisect_right
from contextlib import closing
from fractions import Fraction as F
from pathlib import Path
from statistics import NormalDist
from typing import Any

import numpy as np

from scripts import research_sweep as run
from scripts.build_results_gallery import iter_table
from scripts.research_accounting_output import financial_rows, require
from scripts.research_sweep_binary import engine_results
from scripts.results_accounting import verified
from scripts.results_gallery import DEFAULT, Gallery
from scripts.results_viewer_jobs import DetailCatalog
from scripts.run_global_tp_release import ORDERS, summarize
from scripts.run_tp_adaptive import PARENT, PARENT_SHA
from scripts.tp_adaptive_panel import VENUES
from scripts.tp_fast_archive import TWO_YEARS
from scripts.tp_minute_report import coverage

Row = dict[str, Any]
NORM = NormalDist()


def archive_paths() -> tuple[Row, Row]:
    receipt = run.read_json(PARENT / "streamlit-publication.json")
    require(receipt["publication_sha256"] == PARENT_SHA, "wrong historical archive")
    gallery = Gallery(DEFAULT, edition=receipt["edition"])
    parent = run.read_json(verified(PARENT / "publication.json", PARENT_SHA))
    old = run.read_json(verified(PARENT / "study.json", parent["study_sha256"]))
    ref = old["references"]["D/ohlc"]
    common_sources = run.read_json(verified(Path(ref["path"]), ref["sha256"]))["sources"]
    paths: Row = {}
    liquidity: Row = {}
    covered = coverage()
    with closing(gallery.connect()) as db:
        all_count = db.execute("select count(*),count(distinct study) from cases").fetchone()
        cohorts = list(
            db.execute("select period,pairs,count(*) n from cases group by period,pairs")
        )
        refs = list(
            db.execute(
                "select distinct s.study,s.doc,s.sha from sources s join cases c using(study) "
                "where c.period=? and c.pairs=5212",
                (TWO_YEARS,),
            )
        )
        wanted = {
            (r[0], r[1], r[2]): r[3]
            for r in db.execute(
                "select study,scenario,cid,card from cases where period=? and pairs=5212",
                (TWO_YEARS,),
            )
        }

        def ingest(study: str, key: str, tot: Row, scoped_months: Row, bind: Row) -> None:
            k = (study, key, bind["config_id"])
            if k not in wanted:
                return
            months = scoped_months["total"]
            value = summarize(tot, months, bind, "continuous")
            card = gallery.blob(db, wanted.pop(k))
            require(
                card["trade_hash"] == value["trade_hash"]
                and F(card["scopes"]["total"]["stats"]["monthly_rp_pct"]) == F(value["pct"]),
                "archived financial result differs from gallery binding",
            )
            base, order = key.rsplit("/", 1)
            ident = "|".join((study, base, bind["config_id"]))
            paths.setdefault(ident, {})[order] = [[m[1], m[2]] for m in value["monthly"]]
            starts = [m[0] for m in months]
            trades = {}
            active = 0
            for venue in VENUES:
                fills = [[0, 0] for _ in starts]
                for m in scoped_months[venue]:
                    i = bisect_right(starts, m[0]) - 1
                    require(
                        0 <= i < len(starts) and m[1] <= months[i][1],
                        "historical venue calendar mismatch",
                    )
                    fills[i] = [m[12], m[13]]
                require(
                    all(
                        covered["venues"][venue][i][0] or not (b + s)
                        for i, (b, s) in enumerate(fills)
                    ),
                    "historical fills outside data coverage",
                )
                require(
                    sum(b for b, _ in fills) == card["scopes"][venue]["stats"]["buy_count"]
                    and sum(s for _, s in fills) == card["scopes"][venue]["stats"]["sell_count"],
                    "historical monthly counts differ from venue totals",
                )
                trades[venue] = fills
                active += sum(bool(b + s) for b, s in fills)
            require(
                all(
                    sum(trades[v][i][j] for v in VENUES) == m[12 + j]
                    for i, m in enumerate(months)
                    for j in range(2)
                ),
                "archive portfolio trades differ",
            )
            liquidity.setdefault(ident, {})[order] = dict(
                active=active, monthly=trades, pct=value["pct"]
            )

        for study, file, sha in refs:
            root = Path(file).parent
            p = run.read_json(verified(Path(file), sha))
            if p.get("shards") or p.get("verified_cases_sha256"):
                metadata = run.read_json(verified(root / "study.json", p["study_sha256"]))
                # Earlier sharded runs deleted intermediate engine plans. Their signed
                # study binds the original template, including every pair, rule and hash.
                template_sha = metadata["template_sha256"]
                template = Path(
                    "/opt/grid-runs/annual-matrix-10h-20261202.mhshkOKM/matrix-template.json"
                )
                require(
                    run.read_json(verified(template, template_sha))["sources"] == common_sources,
                    "historical archive used different market inputs",
                )
            scopes = {s for a, s, b in wanted if a == study}
            shards = [
                (stage, root / part["directory"], part)
                for stage, parts in (p.get("scenarios") or p.get("shards") or {}).items()
                if stage in scopes
                for part in parts
            ]
            if p.get("verified_cases_sha256"):
                cases = run.read_json(
                    verified(root / "verified-cases.json", p["verified_cases_sha256"])
                )
                unique = {
                    r["directory"]: r
                    for r in cases["cases"].values()
                    if Path(r["directory"]).is_relative_to(root)
                }
                shards += [
                    (v["identity"]["scenario"], Path(path), v)
                    for path, v in unique.items()
                    if v["identity"]["scenario"] in scopes
                ]
            for stage, folder, part in shards:
                verified(folder / "details.bin", part["data_sha256"])
                verified(folder / "details.sqlite", part["index_sha256"])
                with closing(DetailCatalog(folder)) as c:
                    require(c.metadata("complete") is True, "uncommitted archive")
                    for m, b, t in zip(
                        c.rows("months", "total"),
                        c.rows("binding", "total"),
                        iter_table(c, "total"),
                        strict=True,
                    ):
                        ingest(study, stage, t, m["scopes"], b)
            for key, h in p.get("groups", {}).items():
                if key not in scopes:
                    continue
                stamp = next(
                    x
                    for x in (root / "runs" / key / "verified.json", root / key / "verified.json")
                    if x.exists()
                )
                ex = run.read_json(verified(stamp, h))["execution"]
                plan = run.read_json(verified(Path(ex["command"][-1]), ex["plan_sha256"]))
                require(
                    plan["sources"] == common_sources
                    and plan["execution_model"] == "limit_orders_v1"
                    and plan["intraminute_order_v1"].lower() == key.rsplit("/", 1)[1],
                    "unmatched archive source rules or price order",
                )
                d = Path(ex["result_dir"])
                sm = run.read_json(verified(d / "summary.json", ex["summary_sha256"]))
                require(
                    sm["processed_records"] == 2849453500 and sm["audit"]["source_sha256_verified"],
                    "unmatched historical source",
                )
                for f in engine_results(d, sm):
                    t, m = financial_rows(f)
                    b = dict(
                        config_id=f["id"], trade_hash=f["trade_hash"], pairs=f["pair_fingerprint"]
                    )
                    ingest(study, key, t["total"], m, b)
        require(
            not wanted
            and len(paths) == 3946
            and all(set(x) == set(ORDERS) for x in paths.values()),
            "incomplete paired historical archive",
        )
    return paths, dict(
        edition=receipt["edition"],
        trajectory_count=all_count[0],
        studies=all_count[1],
        paired=len(paths),
        archive_trades=liquidity,
        other_cohorts=[list(r) for r in cohorts],
    )


def panel_array(paths: Row) -> tuple[list[str], np.ndarray, Row]:
    canonical: dict[bytes, str] = {}
    aliases: Row = {}
    vals = []
    labels = []
    for name, orders in sorted(paths.items()):
        data = [[[str(F(a)), str(F(b))] for a, b in orders[o]] for o in ORDERS]
        require(all(len(p) == 24 for p in data), "incompatible trial length")
        # These diagnostics use only monthly closed RP and window peaks. Financially
        # identical paired series count once, independently of rerun ID or display name.
        signature = hashlib.sha256(repr(data).encode("ascii")).digest()
        if signature in canonical:
            aliases[name] = canonical[signature]
            continue
        canonical[signature] = name
        aliases[name] = name
        labels.append(name)
        vals.append([[[float(F(a)), float(F(b))] for a, b in p] for p in data])
    return labels, np.array(vals), aliases


def cscv(values: np.ndarray, labels: list[str], exact: Row | None = None) -> Row:
    require(values.shape == (len(labels), 2, 24, 2) and len(labels) >= 2, "incompatible CSCV panel")
    combos = list(itertools.combinations(range(8), 4))
    halves: dict[tuple[int, ...], list[F]] = {part: [] for part in combos}
    used = []
    for i, label in enumerate(labels):
        observations = []
        for j, order in enumerate(ORDERS):
            raw = exact[label][order] if exact is not None else values[i, j].tolist()
            rp = [F(m[0]) for m in raw]
            peaks = [F(m[1]) for m in raw]
            # A common exact unit per trajectory makes quarter sums cheap and preserves ties.
            unit = math.lcm(*(v.denominator for v in (*rp, *peaks)))
            gains = [q.numerator * (unit // q.denominator) for q in rp]
            costs = [q.numerator * (unit // q.denominator) for q in peaks]
            observations.append(
                (
                    [sum(gains[k : k + 3]) for k in range(0, 24, 3)],
                    [max(costs[k : k + 3]) for k in range(0, 24, 3)],
                )
            )
        # Four zero-peak quarters can form an undefined half; comparisons have a common roster.
        if any(sum(n == 0 for n in cost) >= 4 for _, cost in observations):
            continue
        used.append(label)
        for part in combos:
            a, b, c, d = part
            ratios = [
                (r[a] + r[b] + r[c] + r[d], max(p[a], p[b], p[c], p[d])) for r, p in observations
            ]
            (x, y), (z, w) = ratios
            halves[part].append(F(x, y) if x * w <= z * y else F(z, w))
    require(len(used) >= 2, "insufficient CSCV trials with defined denominators")
    folds = []
    mass = F()
    for train, inside in halves.items():
        test = tuple(i for i in range(8) if i not in train)
        outside = halves[test]
        best = max(inside)
        winners = [i for i, v in enumerate(inside) if v == best]
        ranks = {}
        for v in {outside[i] for i in winners}:
            ranks[v] = F(2 * sum(x < v for x in outside) + outside.count(v), 2 * len(used))
        winner_ranks = [ranks[outside[i]] for i in winners]
        bad = F(
            sum(2 if q < F(1, 2) else int(q == F(1, 2)) for q in winner_ranks), 2 * len(winners)
        )
        mass += bad
        folds.append(
            dict(
                train=list(train),
                test=list(test),
                winners=[used[i] for i in winners],
                oos_midrank=list(map(float, winner_ranks)),
                overfit=float(bad),
            )
        )
    return dict(
        pbo=float(mass / len(folds)),
        pbo_exact=str(mass / len(folds)),
        splits=len(folds),
        usable=len(used),
        excluded=len(labels) - len(used),
        folds=folds,
    )


def dsr(series: np.ndarray, labels: list[str], raw_trials: int) -> Row:
    # Monthly RP divided by the same observed capital for all months in a trajectory.
    # All coefficients below are in monthly units. Pearson kurtosis is non-excess.
    require(series.shape == (len(labels), 24) and raw_trials >= len(labels), "invalid DSR panel")
    mean = series.mean(axis=1)
    d = series - mean[:, None]
    sd = series.std(axis=1, ddof=1)
    use = np.flatnonzero(sd > 0)
    m = len(use)
    if not m:
        return dict(defined=0, raw_trials=raw_trials, rows={}, unavailable=labels)
    s = sd[use]
    dev = d[use]
    trial = mean[use] / s
    units = dev / (s[:, None] * math.sqrt(23))
    rho = float((np.sum(units.sum(axis=0) ** 2) - m) / (m * (m - 1))) if m > 1 else 1.0
    rho = min(1.0, max(-1.0, rho))
    effective = min(float(m), max(1.0, rho + (1 - rho) * m))
    dispersion = float(trial.std(ddof=1)) if m > 1 else 0.0

    def benchmark(n: float) -> float:
        if n <= 1 or dispersion == 0:
            return 0.0
        # Continuous effective N between one and two has no stable extreme-value approximation.
        if n < 2:
            return (n - 1) * benchmark(2.0)
        gamma = 0.5772156649015329
        return max(
            0.0,
            dispersion
            * ((1 - gamma) * NORM.inv_cdf(1 - 1 / n) + gamma * NORM.inv_cdf(1 - 1 / (math.e * n))),
        )

    b0 = benchmark(effective)
    b1 = benchmark(raw_trials)
    rows = {}
    for j, i in enumerate(use):
        sr = float(trial[j])
        m2 = float(np.mean(dev[j] ** 2))
        skew = float(np.mean(dev[j] ** 3)) / m2**1.5
        kurt = float(np.mean(dev[j] ** 4)) / m2**2
        var = 1 - skew * sr + (kurt - 1) * sr * sr / 4
        rows[labels[i]] = dict(
            sr_monthly=sr,
            skew=skew,
            kurtosis=kurt,
            effective=NORM.cdf((sr - b0) * math.sqrt(23 / var)) if var > 0 else None,
            raw=NORM.cdf((sr - b1) * math.sqrt(23 / var)) if var > 0 else None,
        )
    return dict(
        defined=m,
        raw_trials=raw_trials,
        unique_trials=len(labels),
        mean_correlation=rho,
        effective_trials=effective,
        effective_null_sharpe=b0,
        raw_null_sharpe=b1,
        rows=rows,
        unavailable=[labels[i] for i in np.flatnonzero(sd == 0)],
    )


def selection_bias(paths: Row) -> Row:
    labels, values, aliases = panel_array(paths)
    peak = values[:, :, :, 1].max(axis=2)
    require(bool(np.all(peak > 0)), "zero full-window peak")
    series = values[:, :, :, 0] / peak[:, :, None]
    return dict(
        raw=len(paths),
        unique=len(labels),
        aliases=aliases,
        pbo=cscv(values, labels, paths),
        dsr={o: dsr(series[:, i], labels, len(labels)) for i, o in enumerate(ORDERS)},
    )
