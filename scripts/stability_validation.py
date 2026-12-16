"""Retrospective analysis of matched LIMIT experiments in four scenarios."""

from __future__ import annotations

import math
from collections.abc import Iterable
from fractions import Fraction as F
from itertools import product
from pathlib import Path
from typing import Any

import numpy as np

from scripts.research_accounting_output import require
from scripts.run_global_tp_release import ORDERS, save_binary
from scripts.run_stability import B_WIDTHS
from scripts.top_cadence_report import atomic_text
from scripts.tp_adaptive_model import improvement, predict
from scripts.tp_adaptive_validation import cscv, dsr, panel_array

Row = dict[str, Any]
Paths = dict[str, dict[tuple[int, str], Row]]
HORIZONS = (12, 24)
K = {"A": 16, "B": 18, "C": 14, "BC11": 14, "BC12": 14}
R5_FAMILIES = ("B", "C", "BC11", "BC12")
SIGNAL_MODES = ("fresh", "venue", "portfolio", "zero")
R6_FAMILIES = ("B", "C", "BC12")
TP_LEVELS = {"base": (3, 2), "venue2": (2, 2), "global3": (3, 3)}
EXIT_CYCLES = ("wait", "restart")
ADD_FAMILIES = ("B", "BC11", "BC12")
ADD_POLICIES = ("control", "young5", "day1", "both")
DRAWS = 1024
SEED = 20261216


def _split_tp(rows: Iterable[Row]) -> bool:
    return any(row.get("freshness") in ("venue", "portfolio") for row in rows)


def _settings(row: Row) -> tuple[int, int | None]:
    """Top K and maximum additional purchases. A keeps its original uncapped ladder."""
    high = row["variant"] == "high"
    if row["family"] == "A":
        return (18 if high else 14), None
    return K[row["family"]], 3 if high else 2


def _match(rows: list[Row]) -> Paths:
    paths: Paths = {}
    calendar: dict[int, list[int]] = {}
    corrected = any("buy_policy" in row for row in rows)
    r3 = any("variant" in row for row in rows)
    r4 = any("freshness" in row for row in rows)
    r5 = _split_tp(rows)
    r6 = any("exit_cycle" in row or "tp_level" in row for row in rows)
    r7 = any("add_policy" in row for row in rows)
    width = any("b_top_k" in row for row in rows)
    ladder = any("resting_buys" in row for row in rows)
    require(not ladder or width, "missing ladder K")
    require(not width or (r6 and not r7), "mixed width studies")
    require(not (r3 and r4) and (not r6 or r4) and (not r7 or r6), "mixed study designs")
    mode = "buy_policy" if corrected else "delay"
    levels: tuple[str | bool, ...] = ("wait", "skip") if corrected else (False, True)
    if r3:
        mode, levels = "variant", ("low", "high")
    if r4:
        mode, levels = "freshness", SIGNAL_MODES if r5 else ("fresh", "zero")
    fields: tuple[str, ...] = ("family", "seats", mode)
    expected: set[tuple[Any, ...]]
    if width:
        fields = ("family", "b_top_k")
        expected = set(product(ADD_FAMILIES, B_WIDTHS))
        expected.add(("C", 0))
        if ladder:
            tops = {r.get("b_top_k") for r in rows} - {0}
            require(
                len(tops) == 2 and 18 in tops and tops <= set(B_WIDTHS),
                "wrong ladder K",
            )
            fields = (*fields, "resting_buys")
            expected = set(product(ADD_FAMILIES, tops, (1, 2, 3)))
            expected.add(("C", 0, 1))
    elif r7:
        fields = ("family", "seats", "add_policy")
        expected = set(product(ADD_FAMILIES, (True,), ADD_POLICIES))
        expected.add(("C", True, "control"))
    elif r6:
        fields = ("family", "tp_level", "exit_cycle")
        expected = set(product(R6_FAMILIES, TP_LEVELS, EXIT_CYCLES))
    else:
        expected = set(product(R5_FAMILIES if r5 else K, (True,) if r5 else (False, True), levels))
    for row in rows:
        k, n, order = row["id"], row["months"], row["order"]
        key = n, order
        cases = paths.setdefault(k, {})
        require(
            n in HORIZONS and order in ORDERS and key not in cases,
            "duplicate or unknown case",
        )
        if r3 or r4:
            require(
                row.get("family") in K
                and row.get(mode) in levels
                and row.get("buy_policy") == "skip"
                and row.get("delay") is True
                and type(row.get("seats")) is bool,
                "inconsistent skip arm",
            )
            if r3:
                top, cap = _settings(row)
                label = f"k{top}" if cap is None else f"cap{cap}"
            elif r6:
                require(
                    row["seats"]
                    and row["freshness"] == "portfolio"
                    and row.get("tp_level") in TP_LEVELS
                    and row.get("exit_cycle") in EXIT_CYCLES,
                    "inconsistent exit cycle or TP level",
                )
                label = f"portfolio-{row['tp_level']}-{row['exit_cycle']}"
                if width:
                    top = row.get("b_top_k", -1)
                    require(
                        row["tp_level"] == "venue2"
                        and row["exit_cycle"] == "restart"
                        and type(top) is int
                        and (top == 0 if row["family"] == "C" else top in B_WIDTHS),
                        "inconsistent B top K",
                    )
                    tag = f"k{top}" if top else "control"
                    if ladder:
                        depth = row.get("resting_buys")
                        require(
                            type(depth) is int and depth in (1, 2, 3),
                            "wrong order count",
                        )
                        if top:
                            tag += f"x{depth}"
                    label = f"portfolio-venue2-{tag}-restart"
                if r7:
                    require(
                        row["tp_level"] == "venue2"
                        and row["exit_cycle"] == "restart"
                        and row.get("add_policy") in ADD_POLICIES,
                        "inconsistent addition policy",
                    )
                    label = f"portfolio-venue2-{row['add_policy']}-restart"
            else:
                label = row["freshness"]
            reserve = "seats" if row["seats"] else "global"
            require(
                k == f"{row['family']}-{reserve}-skip-{label}",
                "skip arm identity mismatch",
            )
        elif corrected:
            require(
                row.get("delay") is True
                and row.get("buy_policy") in ("wait", "skip")
                and type(row.get("seats")) is bool,
                "inconsistent BUY placement policy",
            )
        require(
            all(len(row[f"monthly_{f}"]) == n for f in ("rp", "peak", "active", "available"))
            and sum(map(F, row["monthly_rp"])) == F(row["rp"])
            and max(map(F, row["monthly_peak"])) == F(row["peak"]) > 0
            and min(map(F, row["monthly_peak"])) >= 0,
            "monthly RP or spent mismatch",
        )
        a, b = row["monthly_active"], row["monthly_available"]
        require(
            calendar.setdefault(n, b) == b
            and sum(a) == row["active"]
            and sum(b) == row["available"] > 0
            and all(0 <= x <= y <= 7 for x, y in zip(a, b, strict=True)),
            "venue coverage mismatch",
        )
        require(
            all(
                math.isfinite(row[f])
                for f in (
                    "hold_days",
                    "dd_pct",
                    "shock_pct",
                    "sell_pct",
                    "best_day_pct",
                )
            )
            and row["hold_days"] >= 0
            and 0 <= row["sell_pct"] <= 100,
            "invalid stability metrics",
        )
        cases[key] = row
    terms = {k: {tuple(r[f] for f in fields) for r in cases.values()} for k, cases in paths.items()}
    require(
        len(paths) == len(expected)
        and all(len(c) == 4 for c in paths.values())
        and all(len(t) == 1 for t in terms.values())
        and set.union(*terms.values()) == expected,
        f"expected the {len(expected)} matched controls in all four scenarios",
    )
    return {k: paths[k] for k in sorted(paths)}


def _rate(r: Row) -> F:
    return 100 * F(r["rp"]) / F(r["peak"]) / int(r["months"])


def _paired_changes(paths: Paths, a: Row, b: Row, factor: str) -> Row:
    differences = [
        _rate(paths[b["id"]][h]) - _rate(paths[a["id"]][h]) for h in product(HORIZONS, ORDERS)
    ]
    pair: Row = dict(
        wins=sum(v > 0 for v in differences),
        ties=sum(v == 0 for v in differences),
        worst_change=str(F(b["worst_rp"]) - F(a["worst_rp"])),
        without_best_change=str(F(b["without_best"]) - F(a["without_best"])),
        holding_change=b["hold"] - a["hold"],
    )
    if factor != "buy_policy":
        pair.update(factor=factor, rp_changes=list(map(str, differences)))
    if factor not in ("buy_policy", "top_k", "max_additions"):
        pair.update(
            dd_change=b["dd"] - a["dd"],
            coverage_change=str(F(b["coverage"]) - F(a["coverage"])),
        )
    return pair


def _contrasts(paths: Paths, ranking: list[Row], mode: str, low: str, high: str) -> list[Row]:
    """Compare matched arms while holding strategy and venue reservation fixed."""
    pairs = {}
    for score in ranking:
        r = paths[score["id"]][24, ORDERS[0]]
        pairs[r["family"], r["seats"], r[mode]] = score
    contrasts = []
    for family, seats in product(K, (True, False)):
        a, b = (pairs[family, seats, policy] for policy in (low, high))
        factor = mode
        if mode == "variant":
            factor = "top_k" if family == "A" else "max_additions"
        contrasts.append({low: a["id"], high: b["id"], **_paired_changes(paths, a, b, factor)})
    return contrasts


def _placements(paths: Paths, ranking: list[Row]) -> list[Row]:
    return _contrasts(paths, ranking, "buy_policy", "wait", "skip")


def _cycle_tp(paths: Paths, ranking: list[Row]) -> list[Row]:
    """One factor at a time, within each family and all four calendar/order pairs."""
    scores = {r["id"]: r for r in ranking}
    pairs = [(f"{tp}-wait", f"{tp}-restart", "restart") for tp in TP_LEVELS]
    pairs.extend(
        (f"base-{cycle}", f"{tp}-{cycle}", tp)
        for cycle, tp in product(EXIT_CYCLES, ("venue2", "global3"))
    )
    effects = []
    for family, (base, changed, factor) in product(R6_FAMILIES, pairs):
        a, b = (scores[f"{family}-seats-skip-portfolio-{arm}"] for arm in (base, changed))
        effects.append(
            dict(
                control=a["id"],
                candidate=b["id"],
                **_paired_changes(paths, a, b, factor),
            )
        )
    return effects


def _additions(paths: Paths, ranking: list[Row]) -> list[Row]:
    """Paired 2×2 B interventions. C is shared and has no separate treatment."""
    scores = {r["id"]: r for r in ranking}
    pairs = (
        ("control", "young5", "young5"),
        ("control", "day1", "day1"),
        ("control", "both", "both"),
        ("day1", "both", "young5"),
        ("young5", "both", "day1"),
    )
    effects = []
    for family in ADD_FAMILIES:
        arms = {
            p: scores[f"{family}-seats-skip-portfolio-venue2-{p}-restart"] for p in ADD_POLICIES
        }
        for before, after, factor in pairs:
            a, b = arms[before], arms[after]
            changes = _paired_changes(paths, a, b, factor)
            if factor == "both":
                # Compute interaction inside each paired scenario, never between
                # minima that may have occurred under different price orders.
                changes["interaction"] = []
                for h in product(HORIZONS, ORDERS):
                    base, young, day, both = (_rate(paths[arm["id"]][h]) for arm in arms.values())
                    changes["interaction"].append(str(both - young - day + base))
            effects.append(dict(control=a["id"], candidate=b["id"], **changes))
    return effects


def _factorial(paths: Paths) -> list[Row]:
    """2×2 TP signal contrasts within the same family, horizon and price order."""
    effects = []
    for family, horizon, order in product(R5_FAMILIES, HORIZONS, ORDERS):
        fresh, venue, portfolio, both = (
            _rate(paths[f"{family}-seats-skip-{mode}"][horizon, order]) for mode in SIGNAL_MODES
        )
        effects.append(
            dict(
                family=family,
                months=horizon,
                order=order,
                venue_only=str(venue - fresh),
                venue_given_portfolio=str(both - portfolio),
                portfolio_only=str(portfolio - fresh),
                portfolio_given_venue=str(both - venue),
                venue_main=str((venue - fresh + both - portfolio) / 2),
                portfolio_main=str((portfolio - fresh + both - venue) / 2),
                combined=str(both - fresh),
                interaction=str(both - portfolio - venue + fresh),
            )
        )
    return effects


def _rank(paths: Paths, *, include_wait: bool = False) -> list[Row]:
    """Pareto layers on observed stress cases. No weighted score or relaxed cutoff."""
    scores: dict[str, tuple[Any, ...]] = {}
    goals: dict[str, Row] = {}
    for k, cases in paths.items():
        rows = list(cases.values())
        rp = min(map(_rate, rows))
        activity = min(F(r["active"], r["available"]) for r in rows)
        dd = max(abs(r["dd_pct"]) for r in rows)
        shock = max(abs(r["shock_pct"]) for r in rows)
        hold = max(r["hold_days"] for r in rows)
        sell = min(r["sell_pct"] for r in rows)
        without_best = min(
            _rate(r) - 100 * F(r["best_day_rp"]) / F(r["peak"]) / r["months"] for r in rows
        )
        scores[k] = (dd, shock, hold, -sell, -without_best, -rp)
        goals[k] = dict(
            id=k,
            worst_rp=str(rp),
            rp_pass=rp >= 10,
            coverage=str(activity),
            feasible=rp >= 10 and activity == 1,
            dd=dd,
            shock=shock,
            hold=hold,
            sell=sell,
            best_day=max(r["best_day_pct"] for r in rows),
            without_best=str(without_best),
        )
        if include_wait:
            waiting = max(
                (r["wait_days"] for r in rows if r["wait_days"] is not None), default=None
            )
            goals[k]["wait_days"] = waiting
            scores[k] = (dd, shock, hold, waiting is None, waiting or 0, -sell, -without_best, -rp)
    remaining = set(scores)
    level = 0
    while remaining:
        level += 1
        front = {
            k
            for k in remaining
            if not any(
                goals[j]["coverage"] == goals[k]["coverage"]
                and goals[j]["rp_pass"] == goals[k]["rp_pass"]
                and scores[j] != scores[k]
                and all(a <= b for a, b in zip(scores[j], scores[k], strict=True))
                for j in remaining
            )
        }
        for k in front:
            goals[k]["pareto"] = level
        remaining -= front
    return sorted(
        goals.values(),
        key=lambda r: (
            not r["rp_pass"],
            -F(r["coverage"]),
            r["pareto"],
            scores[r["id"]],
            r["id"],
        ),
    )


def _bias(paths: Paths) -> Row:
    exact = {
        k: {
            o: list(zip(c[24, o]["monthly_rp"], c[24, o]["monthly_peak"], strict=True))
            for o in ORDERS
        }
        for k, c in paths.items()
    }
    names, data, aliases = panel_array(exact)
    # Four quarters without spent can leave at least one CSCV split undefined.
    peaks = data[..., 1].reshape(len(names), 2, 8, 3).max(axis=-1)
    usable = ((peaks == 0).sum(axis=-1) < 4).all(axis=1)
    pbo = cscv(data, names, exact) if usable.sum() >= 2 else None
    ratio = data[..., 0] / peaks.max(axis=-1, keepdims=True)
    # Repeated non-binary constants may have a small but nonzero floating point SD.
    ratio[np.ptp(ratio, axis=2) == 0] = 0
    return dict(
        pbo=pbo,
        aliases=aliases,
        unique=len(names),
        dsr={o: dsr(ratio[:, j], names, len(paths)) for j, o in enumerate(ORDERS)},
    )


def _window(cases: dict[tuple[int, str], Row], start: int, end: int) -> Row:
    rates = []
    covered = True
    for o in ORDERS:
        row = cases[24, o]
        covered &= row["monthly_active"][start:end] == row["monthly_available"][start:end]
        peak = max(map(F, row["monthly_peak"][start:end]))
        if peak:
            rates.append(100 * sum(map(F, row["monthly_rp"][start:end])) / peak / (end - start))
    return dict(rp=str(min(rates)) if len(rates) == 2 else None, covered=covered)


def _walk(paths: Paths) -> list[Row]:
    folds = []
    for n in (12, 15, 18, 21):
        # Neither future activity nor the later fresh-start annual run enters selection.
        prefix = {k: _window(c, 0, n) for k, c in paths.items()}
        valid = [k for k, v in prefix.items() if v["covered"] and v["rp"] is not None]
        winner = min(valid, key=lambda k: (-F(prefix[k]["rp"]), k), default=None)
        held = {k: _window(c, n, n + 3) for k, c in paths.items()}
        folds.append(dict(train=n, choice=winner, train_scores=prefix, held_scores=held))
    return folds


def _experiment(paths: Paths) -> Row:
    names = sorted(paths)
    first = paths[names[0]][24, ORDERS[0]]
    r3, r4 = "variant" in first, "freshness" in first
    r5 = _split_tp(c[24, ORDERS[0]] for c in paths.values())
    r7 = "add_policy" in first
    width = "b_top_k" in first
    design = []
    groups = []
    points = []
    for shift, k in product((0, -2, 2), names):
        r = paths[k][24, ORDERS[0]]
        group = r["family"]
        groups.append(group)
        # Avoid repeating A's K=16 in R3 and K=14/18 in R4.
        delta = shift // 2 if (r3 or r4) and group == "A" else shift
        if width:
            top = (r["b_top_k"] or K["C"]) + shift // 2
            features = [(top - 16) / 4, float(group == "C")]
            if "resting_buys" in r:
                features.append((r["resting_buys"] - 1) / 2)
            points.append(features)
        elif r3:
            top, cap = _settings(r)
            top += delta
            points.append([r["seats"], (top - 16) / 4, cap is not None, cap == 3])
        elif r7:
            # K in a mixed portfolio now refers to B, the only changing leg.
            top = K["C" if group == "C" else "B"] + delta
            policy = r["add_policy"]
            points.append(
                [
                    policy in ("young5", "both"),
                    policy in ("day1", "both"),
                    (top - 16) / 4,
                ]
            )
        elif "exit_cycle" in r:
            top = K[group] + delta
            venue, portfolio = TP_LEVELS[r["tp_level"]]
            points.append([r["exit_cycle"] == "restart", venue - 3, portfolio - 2, (top - 16) / 4])
        elif r5:
            top = K[group] + delta
            signal = r["freshness"]
            points.append(
                [
                    signal in ("venue", "zero"),
                    signal in ("portfolio", "zero"),
                    (top - 16) / 4,
                ]
            )
        else:
            top = K[group] + delta
            if r4:
                mode = r["freshness"] == "zero"
            else:
                mode = r["buy_policy"] == "skip" if "buy_policy" in r else r["delay"]
            points.append([r["seats"], mode, (top - 16) / 4])
        design.append(k if not shift else f"{k}-K{top}")

    # Use common calendar weights. The 12-month empty start shares the last four
    # quarters of the continuous history. It is never an independent replication.
    weights = np.random.default_rng(SEED).dirichlet(np.ones(8), DRAWS)
    y = np.empty((len(paths), 2, 3))
    boot = np.empty((DRAWS, *y.shape))
    eligible = []
    for i, k in enumerate(names):
        cases = paths[k]
        eligible.append(all(x["available"] == x["active"] for x in cases.values()))
        for j, order in enumerate(ORDERS):
            pair = [cases[n, order] for n in HORIZONS]
            y[i, j] = [
                float(min(map(_rate, pair))),
                -max(abs(r["dd_pct"]) for r in pair),
                -max(abs(r["shock_pct"]) for r in pair),
            ]
            samples = []
            for r in pair:
                by_month = [float(100 * F(x) / F(r["peak"])) for x in r["monthly_rp"]]
                q = np.asarray(by_month).reshape(-1, 3).mean(axis=1)
                w = weights[:, -len(q) :]
                samples.append((w @ q) / w.sum(axis=1))
            boot[:, i, j, 0] = np.minimum(*samples)
            boot[:, i, j, 1:] = y[i, j, 1:]
    _, _, _, ok, posterior, p_active, length = predict(
        paths,
        24,
        SEED,
        DRAWS,
        design=(design, np.asarray(points)),
        families=np.asarray(groups),
        observations=(y, np.asarray(eligible), boot),
    )
    observed = y.min(axis=1)
    robust = posterior.min(axis=2)
    robust[..., 1:] = np.minimum(robust[..., 1:], 0)
    # A positive gain requires a projected worst-case RP above the owner's target.
    ref = observed.min(axis=0) - np.maximum(1, np.ptp(observed, axis=0) * 0.1)
    ref[0] = 10
    front = observed[ok]
    gain = improvement(robust, front, ref)
    n = len(names)
    overlap = improvement(np.minimum(robust[:, n : 2 * n], robust[:, 2 * n :]), front, ref)
    # Activity for two neighboring settings is dependent. Use the lower marginal
    # eligibility score for both, without claiming a joint probability.
    value = (gain[:, n : 2 * n] + gain[:, 2 * n :] - overlap).mean(axis=0) * np.minimum(
        p_active[n : 2 * n], p_active[2 * n :]
    )
    proposals: list[Row] = []
    for i, k in enumerate(names):
        f = groups[i]
        if ((r3 or r4) and not eligible[i]) or ((r7 or width) and f == "C"):
            continue
        leg = "B" if r7 or width else "C" if f.startswith("BC") else f
        base = _settings(paths[k][24, ORDERS[0]])[0] if r3 else K[leg]
        step = 1 if (r3 or r4) and f == "A" else 2
        if width:
            base, step = paths[k][24, ORDERS[0]]["b_top_k"], 1
        proposals.append(
            dict(
                parent=k,
                leg=leg,
                k=[base - step, base + step],
                paired_gain=float(value[i]),
                gp_median_rp=[float(np.median(robust[:, idx, 0])) for idx in (n + i, 2 * n + i)],
            )
        )
    if r3 or r4:
        # Zero sampled improvement supplies no preference. Compare one fully covered
        # parent per family, resolving ties by the observed robust ranking.
        position = {r["id"]: i for i, r in enumerate(_rank(paths))}
        proposals.sort(key=lambda z: (-z["paired_gain"], position[z["parent"]]))
        by_family: dict[str, Row] = {}
        for p in proposals:
            by_family.setdefault(paths[p["parent"]][24, ORDERS[0]]["family"], p)
        selected = list(by_family.values())
        if r5:
            # These panels have fewer than five families. Fill to five pairs
            # in acquisition order without relaxing observed coverage.
            for p in proposals:
                if len(selected) >= 5:
                    break
                if p not in selected and not (
                    width
                    and any(
                        paths[q["parent"]][24, ORDERS[0]]["family"]
                        == paths[p["parent"]][24, ORDERS[0]]["family"]
                        and paths[q["parent"]][24, ORDERS[0]].get("resting_buys")
                        == paths[p["parent"]][24, ORDERS[0]].get("resting_buys")
                        and set(p["k"]).intersection(q["k"])
                        for q in selected
                    )
                ):
                    selected.append(p)
    else:
        proposals.sort(key=lambda z: (-z["paired_gain"], -min(z["gp_median_rp"]), z["parent"]))
        selected = proposals[:5]
    return dict(
        seed=SEED,
        draws=DRAWS,
        kernel_length=length,
        reference=ref.tolist(),
        conditional_rp_q05_q50_q95=dict(
            zip(
                names,
                np.quantile(boot[..., 0].min(axis=2), [0.05, 0.5, 0.95], axis=0).T.tolist(),
                strict=True,
            )
        ),
        candidates=proposals,
        next_batch=selected,
    )


def _pct(v: Any, digits: int = 2) -> str:
    if v is None:
        return "—"
    value = F(v)
    label = f"{float(value):.{digits}f}"
    if value < 10 and F(label) == 10:
        return "<10%"
    return label + "%"


def _report(result: Row) -> str:
    ranking, bias, exp = result["ranking"], result["bias"], result["experiment"]
    placement = result.get("placement")
    contrasts = result.get("contrasts")
    factorial = result.get("factorial")
    cycle_tp = result.get("cycle_tp")
    additions = result.get("additions")
    widths = result.get("widths")
    ladder = result.get("ladder")
    reserved_only = factorial or cycle_tp or additions or widths
    r4 = contrasts and contrasts[0]["factor"] == "freshness"
    cohort = "группы" if reserved_only else "двадцатки"
    size = len(ranking)
    table = [
        "# Устойчивость на двух календарях и в обоих порядках цен",
        "",
        f"RP ≥ 10% во всех четырёх случаях у {sum(r['rp_pass'] for r in ranking)} из {size}. "
        f"С учётом активности на биржах проходят {sum(r['feasible'] for r in ranking)}.",
        "",
        "Для каждого сценария берём чистый RP / число месяцев / пик одновременного spent. "
        "Для каждого показателя в таблице берём худшее из четырёх значений. "
        "Активность означает хотя бы одну сделку в каждом доступном бирже-месяце. "
        "Дни продаж рассчитаны относительно дней наблюдения на наименее активной бирже.",
        "",
        "Группируем по достижению цели RP и покрытию. На каждом уровне Парето остаются варианты, "
        "которые нельзя улучшить сразу по всем критериям без ухудшения какого-либо. "
        "При равенстве приоритет имеют меньшая просадка, меньший внутридневной размах балансов, "
        "короткое удержание, больше дней продаж, затем RP без лучшего дня и полный RP. "
        "Для проверки чувствительности вычитаем из RP лучший день каждого сценария, "
        "сохраняя пик spent и число месяцев. Порог сравнивается до округления.",
        "",
        (
            "Для B проверена 1, 2 или 3 заранее выставленные заявки BUY с резервом средств. "
            "У C всегда одна заявка. Оба общих TP равны 2%. В каждой группе фиксирован размер "
            "рейтинга B. В BC11 использованы B + C, в BC12 использованы B + 2C."
            if ladder
            else "У B меняется только число активов в рейтинге от 10 до 20 с шагом 2. "
            "Контроль использует топ-18. У C всегда топ-14. Для всех вариантов действуют "
            "резерв мест, пропуск пройденных уровней, 30 суток докупок и оба TP по 2%. "
            "BC11 означает B + C, BC12 означает B + 2C. Используется совместный пик spent."
            if widths
            else "Во всех вариантах действуют seats, skip, portfolio и restart с биржевым и "
            "глобальным TP по 2%. Меняем только B. В control докупки разрешены первые 30 суток "
            "позиции. В young5 разрешены до пяти BUY вместе с первым, если позиция открыта "
            "до истечения 30 суток от начала истории пары. Лимит действует до закрытия позиции. "
            "В day1 докупки разрешены строго до истечения 24 часов с открытия. В both действуют "
            "оба ограничения. C остаётся общей для всех вариантов. BC11 означает B+C, BC12 "
            "означает B+2C. Их результаты зависимы. Для каждого портфеля используем совместный "
            "пик spent."
            if additions
            else "Везде используются seats, skip и portfolio. Только для сигнала глобального TP "
            "позиции без свежей цены оцениваются в ноль. Биржевой и глобальный TP равны "
            "3% и 2% в base, 2% и 2% в venue2, 3% и 3% в global3. "
            "Режим wait ждёт исполнения всех глобальных SELL для нового цикла TP. "
            "В restart при однократной часовой проверке выделяем глобальные SELL, для которых "
            "минимальная сумма ордера подняла лимитную цену выше текущей цены с учётом шага "
            "биржи. После остальных исполнений могут начаться новые циклы TP бирж и портфеля. "
            "Выделенные ордера остаются в исходном выходе. До исполнения их позиции входят "
            "в общий spent и финансовые результаты, но исключаются из новых циклов TP. "
            "BUY на этих парах заблокированы. На свободных парах BUY разрешены в обоих режимах."
            if cycle_tp
            else "Все варианты используют skip. В режиме fresh проверка биржевого или глобального "
            "TP требует свежей цены для каждой открытой позиции в области сигнала. В режиме "
            "zero позиции без свежей цены оцениваются в ноль только при проверке порога TP. "
            "Правила оценки баланса сохраняются. После сигнала для такой позиции лимитный "
            "SELL выставляется на следующей наблюдаемой цене. Исполнение возможно лишь при "
            "последующем строгом пересечении."
            + (
                " Все варианты резервируют место для каждой биржи. В режиме venue нулевая "
                "оценка разрешена только для биржевого TP, в portfolio только для глобального. "
                "Для второго TP требуется свежая цена каждой позиции."
                if factorial
                else ""
            )
            if r4 or factorial
            else "Все варианты работают в режиме skip. При постановке пропускаются уровни BUY "
            "на текущей цене и выше. Следующая докупка возможна с последующей наблюдаемой "
            "минуты и требует строгого пересечения после постановки. В A меняется число "
            "мест в топе с 14 до 18. В остальных семействах меняется предел докупок "
            "с двух до трёх сверх первого BUY, для смешанных портфелей в обоих компонентах. "
            "Все скачки цены сохранены."
            if contrasts
            else "В режиме wait уровень BUY сохраняется до появления цены строго выше него. "
            "В режиме skip ещё не выставленные уровни на текущей цене и выше пропускаются "
            "до нижней границы сетки. В обоих режимах следующая докупка выставляется не раньше "
            "следующей наблюдаемой минуты. Для исполнения нужно строгое пересечение после "
            "постановки. Все скачки цены сохранены. Размах учитывает оценку позиций до SELL."
            if placement
            else "Все результаты условны. Историческая модель может исполнить несколько уровней "
            "BUY на одной точке. Задержка разделяет докупки до продажи. В обоих режимах модель "
            "списывает лимитную цену даже при постановке BUY выше текущей котировки. "
            "Размах включает оценку количества монет до SELL, в том числе на разрывах масштаба "
            "цены. Непрерывность единиц токена и ликвидность не подтверждены."
        ),
        "",
        "| Вариант | RP | Без лучшего дня | Покрытие | Парето | Просадка | Размах | "
        "Дней удержания | Дни продаж |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in ranking:
        table.append(
            f"| {r['id']} | {_pct(r['worst_rp'], 4)} | {_pct(r['without_best'], 4)} "
            f"| {_pct(100 * F(r['coverage']))} "
            f"| {r['pareto']} | {_pct(r['dd'])} | {_pct(r['shock'])} "
            f"| {r['hold']:.2f} | {_pct(r['sell'])} |"
        )
    survivors = sum(r["feasible"] and F(r["without_best"]) >= 10 for r in ranking)
    if reserved_only or placement or contrasts:
        table.extend(
            [
                "",
                f"После вычета лучшего дня цель RP при полном покрытии сохраняют {survivors} "
                f"из {size} вариантов. Это проверка чувствительности при тех же сделках.",
                "",
            ]
        )
    if cycle_tp or additions or widths:
        title = (
            "Влияние числа заранее выставленных BUY относительно одной заявки при том же K"
            if ladder
            else "Влияние размера рейтинга B относительно топ-18"
            if widths
            else "Влияние ограничений докупок"
            if additions
            else "Влияние перезапуска цикла и порогов TP"
        )
        comparison = (
            "Сравниваем каждое правило и оба вместе с контролем, затем добавляем второе "
            "правило к первому в обоих направлениях. "
            if additions
            else "В каждой строке меняем одно условие. "
        )
        table.extend(
            [
                f"## {title}",
                "",
                comparison + "Победы и ничьи считаем попарно по RP "
                "в четырёх сценариях. В столбцах Δ из худшего значения нового варианта вычитаем "
                "худшее значение контроля. Худшие сценарии могут различаться.",
                "",
                "| Контроль | Вариант | Побед | Ничьих | Δ RP, п.п. | Δ RP без лучшего дня, п.п. "
                "| Δ удержания, дней | Δ просадки, п.п. |",
                "|---|---|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for pair in cycle_tp or additions or widths or []:
            table.append(
                f"| {pair['control']} | {pair['candidate']} | {pair['wins']} | {pair['ties']} "
                f"| {float(F(pair['worst_change'])):+.4f} "
                f"| {float(F(pair['without_best_change'])):+.4f} "
                f"| {pair['holding_change']:+.2f} | {pair['dd_change']:+.2f} |"
            )
        if additions:
            table.extend(
                [
                    "",
                    "Взаимодействие двух правил по RP в процентных пунктах равно "
                    "both − young5 − day1 + control внутри одного сценария. Положительное "
                    "значение означает, что общий эффект выше суммы отдельных изменений.",
                    "",
                    "| Основа | 12 OHLC | 12 OLHC | 24 OHLC | 24 OLHC |",
                    "|---|---:|---:|---:|---:|",
                ]
            )
            for pair in additions:
                if pair["factor"] == "both":
                    values = " | ".join(f"{float(F(x)):+.4f}" for x in pair["interaction"])
                    table.append(f"| {pair['control'].split('-')[0]} | {values} |")
    elif factorial:
        table.extend(
            [
                "## Раздельное влияние проверки биржевого и глобального TP",
                "",
                "Изменения среднего месячного RP приведены в процентных пунктах. В каждом "
                "сценарии сравниваем режимы с fresh при неизменных остальных настройках. "
                "У каждого варианта свой пик spent. Взаимодействие равно изменению при включении "
                "обоих режимов за вычетом суммы двух отдельных изменений. Положительное значение "
                "означает, что совместный эффект превысил эту сумму.",
                "",
                "| Основа | Мес. | Порядок | Только биржевой | Только глобальный | "
                "Оба | Взаимодействие |",
                "|---|---:|---|---:|---:|---:|---:|",
            ]
        )
        for e in factorial:
            table.append(
                f"| {e['family']} | {e['months']} | {e['order'].upper()} "
                f"| {float(F(e['venue_only'])):+.4f} | {float(F(e['portfolio_only'])):+.4f} "
                f"| {float(F(e['combined'])):+.4f} | {float(F(e['interaction'])):+.4f} |"
            )
    elif placement or contrasts:
        if r4:
            low, high, title = "fresh", "zero", "Влияние оценки позиций без свежей цены"
        elif contrasts:
            low, high, title = "low", "high", "Влияние K и предела докупок"
        else:
            low, high, title = "wait", "skip", "Влияние постановки BUY"
        table.extend(
            [
                f"## {title}",
                "",
                f"Сравниваем {high} с {low} при тех же параметрах и распределении мест. "
                "Победы и ничьи считаем попарно в четырёх сценариях. Изменения ниже равны "
                f"разности худших значений {high} и {low}. Худшие сценарии могут различаться.",
                "",
                f"| {low} | {high} | Побед {high} | Ничьих | Δ RP, п.п. "
                "| Δ RP без лучшего дня, п.п. | Δ удержания, дней |",
                "|---|---|---:|---:|---:|---:|---:|",
            ]
        )
        for pair in contrasts or placement or []:
            table.append(
                f"| {pair[low]} | {pair[high]} | {pair['wins']} | {pair['ties']} "
                f"| {float(F(pair['worst_change'])):+.4f} "
                f"| {float(F(pair['without_best_change'])):+.4f} "
                f"| {pair['holding_change']:+.2f} |"
            )
    pbo = bias["pbo"]
    table.extend(
        [
            "",
            "## Проверка на переобучение",
            "",
            f"Из {size} конфигураций получено {bias['unique']} различных пар месячных рядов "
            "за 24 месяца. Годовой старт перекрывается с этим периодом. "
            f"Диагностика условна для этой {cohort}, отобранной по прошлым исследованиям. "
            "Она не учитывает весь предшествующий подбор и не доказывает будущую доходность.",
            "",
            (
                f"PBO по {pbo['splits']} разбиениям восьми кварталов пополам "
                f"составляет {_pct(100 * pbo['pbo'])}. В сравнении участвуют {pbo['usable']} "
                "различных пар. Проверяем, как часто победитель по худшему RP оказывается "
                "в нижней половине на оставшихся кварталах."
                if pbo
                else "Для PBO недостаточно различных рядов с положительным пиком spent."
            ),
            "",
            "DSR ниже использует месячный RP с единым знаменателем за два года и поправку на "
            f"{size} попыток. Это оценка по зафиксированным закрытиям, без переоценки позиций. "
            "Интервал RP показывает 5-й и 95-й процентили при общих случайных весах кварталов "
            "и фиксированных наблюдаемых пиках spent. Прочерк означает отсутствие разброса "
            "или неопределённую статистику.",
            "",
            "| Вариант | DSR OHLC | DSR OLHC | Интервал худшего RP |",
            "|---|---:|---:|---:|",
        ]
    )
    for r in ranking:
        k = r["id"]
        raw = [bias["dsr"][o]["rows"].get(bias["aliases"][k], {}).get("raw") for o in ORDERS]
        lo, _, hi = exp["conditional_rp_q05_q50_q95"][k]
        a, b = [_pct(100 * x if x is not None else None) for x in raw]
        table.append(f"| {k} | {a} | {b} | {_pct(lo)} … {_pct(hi)} |")
    if contrasts:
        reserved = result["seats_bias"]
        p = reserved["pbo"]
        table.extend(
            [
                "",
                "## Проверка только вариантов с резервом места для каждой биржи",
                "",
                "Состав задан правилом seats до просмотра результатов. Оценки PBO относятся "
                "к выбору по RP за 24 месяца. Для DSR этой группы учтено 10 попыток. "
                "DSR не оценивает вероятность достичь целевых 10%.",
                "",
                (
                    f"PBO равен {_pct(100 * p['pbo'])} по {p['splits']} разбиениям "
                    f"для {p['usable']} различных пар рядов."
                    if p
                    else "Для PBO недостаточно различных рядов."
                ),
                "",
                "| Вариант | DSR OHLC | DSR OLHC |",
                "|---|---:|---:|",
            ]
        )
        for k, alias in reserved["aliases"].items():
            raw = [reserved["dsr"][o]["rows"].get(alias, {}).get("raw") for o in ORDERS]
            a, b = [_pct(100 * x if x is not None else None) for x in raw]
            table.append(f"| {k} | {a} | {b} |")
    table.extend(
        [
            "",
            "## Последовательная проверка",
            "",
            "На каждом шаге выбираем максимальный худший RP среди вариантов с полной активностью "
            "в начале непрерывной истории. Затем оцениваем следующие три месяца с их собственным "
            "пиком spent. Остатки переходят между месяцами. Это ретроспективный срез с переносом "
            "позиций. Удержание и размах за весь период не участвуют в выборе на срезе.",
            "",
            "| Обучение, мес. | Выбор | RP обучения | RP квартала | Вся активность |",
            "|---:|---|---:|---:|---|",
        ]
    )
    for fold in result["walk_forward"]:
        k = fold["choice"]
        if k is None:
            table.append(f"| {fold['train']} | — | — | — | — |")
            continue
        train, held = fold["train_scores"][k], fold["held_scores"][k]
        table.append(
            f"| {fold['train']} | {k} | {_pct(train['rp'])} | {_pct(held['rp'])} "
            f"| {'да' if held['covered'] else 'нет'} |"
        )
    table.extend(
        [
            "",
            f"## Предложение следующей серии из {2 * len(exp['next_batch'])} вариантов",
            "",
            "Для B меняется только число мест K. Оба значения сравниваются с исходным "
            "вариантом при тех же ограничениях докупок. C остаётся прежней."
            if additions or widths
            else "Меняется только число мест K у указанной стратегии. Для смешанных портфелей "
            "компонент B остаётся прежним. Оба значения K сравниваются с исходным вариантом.",
            "",
            "| Основа | Компонент | K меньше | K больше |",
            "|---|---|---:|---:|",
        ]
    )
    for proposal in exp["next_batch"]:
        lo, hi = proposal["k"]
        table.append(f"| {proposal['parent']} | {proposal['leg']} | {lo} | {hi} |")
    table.extend(
        [
            "",
            "Иерархическая модель с гауссовским процессом Matérn 5/2 объединяет наблюдения "
            "по семействам и порядкам цен. Календарные веса общие для обоих порядков и "
            "перекрывающихся кварталов. Для оценки неопределённости RP использован байесовский "
            f"бутстрэп по кварталам ({exp['draws']} выборки). Наблюдаемые просадки и размах "
            "фиксированы при перевзвешивании. "
            + (
                (
                    "Модель учитывает число заявок BUY у B и размер топа. Проверяем K±1. "
                    if ladder
                    else "У B проверены шесть размеров топа. Исследуем K±1. "
                    if widths
                    else (
                        "Число BUY для молодых пар и срок докупок заданы раздельно. "
                        if additions
                        else "Режим цикла, пороги TP биржи и портфеля и K заданы раздельно. "
                        if cycle_tp
                        else "Для биржевого TP, глобального TP и K заданы отдельные признаки. "
                    )
                    + "Внутри каждого семейства наблюдалось одно K, направление эффекта "
                    "неизвестно. При K±2 режимы TP сохраняются. "
                    if reserved_only
                    else "Режим проверки TP и число мест K заданы раздельно. Внутри каждого "
                    "семейства наблюдалось одно K, направление эффекта неизвестно. "
                    "Для A предлагается K±1, для остальных K±2. Режим проверки TP сохраняется. "
                    if r4
                    else "Число мест K и ограничение докупок заданы раздельно. Эффект изменения K "
                    "наблюдался только у A, для неё предлагается K±1, для остальных K±2. "
                    "Предел докупок сохраняется. "
                )
                + "Среди основ с полной активностью во всех "
                "четырёх сценариях выбираем одну на семейство по ожидаемому расширению "
                "области Парето по RP выше 10%, просадке и размаху с поправкой на активность. "
                "При равенстве используем наблюдаемый рейтинг устойчивости."
                + (
                    " Затем в том же порядке дополняем выбор до пяти пар при наличии "
                    "достаточного числа основ с полным покрытием."
                    if reserved_only
                    else ""
                )
                if contrasts or reserved_only
                else "Для каждой пары K±2 оцениваем ожидаемое расширение области Парето по RP "
                "выше 10%, просадке и размаху с поправкой на активность. При равенстве "
                "сравниваем худшую медиану RP модели. Внутри каждого семейства наблюдалось "
                "только одно K. Направление эффекта пока не установлено."
            )
            + " Все предложения требуют отдельного прогона.",
            "",
        ]
    )
    if contrasts or reserved_only:
        zero = sum(p["paired_gain"] == 0 for p in exp["next_batch"])
        if not exp["next_batch"]:
            table.extend(["Нет исходных вариантов с полным покрытием.", ""])
        elif zero:
            table.extend(
                [
                    f"У {zero} из {len(exp['next_batch'])} пар модель не обнаружила улучшения "
                    "в выборках. Это исследовательские проверки без подтверждённого преимущества. "
                    "Нулевой результат выборок не исключает улучшения в отдельном прогоне.",
                    "",
                ]
            )
    return "\n".join(table)


def analyze(rows: list[Row], output: Path) -> Row:
    """Write a reproducible matched analysis. No new simulation or data access."""
    paths = _match(rows)
    result: Row = dict(
        ranking=_rank(paths),
        bias=_bias(paths),
        walk_forward=_walk(paths),
        experiment=_experiment(paths),
    )
    if "b_top_k" in rows[0]:
        scores = {r["id"]: r for r in result["ranking"]}
        result["widths"] = []
        for k, score in scores.items():
            case = paths[k][24, ORDERS[0]]
            if "resting_buys" in case:
                result["ladder"] = True
                if case["resting_buys"] == 1:
                    continue
                base = f"{case['family']}-seats-skip-portfolio-venue2-k{case['b_top_k']}x1-restart"
            elif case["b_top_k"] not in (18, 0):
                base = f"{case['family']}-seats-skip-portfolio-venue2-k18-restart"
            else:
                continue
            result["widths"].append(
                dict(
                    control=base,
                    candidate=k,
                    **_paired_changes(
                        paths,
                        scores[base],
                        score,
                        "resting_buys" if "resting_buys" in case else "b_top_k",
                    ),
                )
            )
    elif "add_policy" in rows[0]:
        result["additions"] = _additions(paths, result["ranking"])
    elif "exit_cycle" in rows[0]:
        result["cycle_tp"] = _cycle_tp(paths, result["ranking"])
    elif _split_tp(rows):
        result["factorial"] = _factorial(paths)
    elif "variant" in rows[0] or "freshness" in rows[0]:
        reserved = {k: c for k, c in paths.items() if c[24, ORDERS[0]]["seats"]}
        result["seats_bias"] = _bias(reserved)
        contrast = (
            ("freshness", "fresh", "zero") if "freshness" in rows[0] else ("variant", "low", "high")
        )
        result["contrasts"] = _contrasts(paths, result["ranking"], *contrast)
    elif "buy_policy" in rows[0]:
        result["placement"] = _placements(paths, result["ranking"])
    output.mkdir(parents=True, exist_ok=True)
    save_binary(output / "validation.bin", result)
    atomic_text(output / "VALIDATION.md", _report(result))
    return result
