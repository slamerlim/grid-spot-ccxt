"""Sequential single-strategy experiments using only completed four-path observations."""

from __future__ import annotations

from fractions import Fraction as F
from typing import Any

import numpy as np
from numpy.typing import NDArray

from scripts import stability_family_stats as family
from scripts import stability_leader_stats as stats
from scripts import stability_validation as sv
from scripts.research_accounting_output import require
from scripts.run_global_tp_release import ORDERS
from scripts.tp_adaptive_model import predict

Row = dict[str, Any]
Array = NDArray[np.float64]
FIELDS = (
    "step",
    "coin",
    "venue",
    "global_tp",
    "depth",
    "top",
    "review",
    "bar",
    "age",
    "lower",
    "cap",
    "first_only",
)
SEARCH_DRAWS = 192


def _observations(history: dict[str, Row], draws: int) -> tuple[sv.Paths, Array, Array]:
    """Pair the two orders, keep the worse horizon and reuse calendar weights across books."""
    require(bool(history), "missing completed histories")
    paths: sv.Paths = {}
    calendars: dict[int, list[int]] = {}
    weights = np.random.default_rng(sv.SEED).dirichlet(np.ones(8), draws)
    gains = np.empty((draws, len(history), 2))
    y = np.empty((len(history), 2, 6))
    for i, k in enumerate(sorted(history)):
        cases = history[k]["cases"]
        require(cases.keys() == set(stats.CASES), "incomplete price orders or horizons")
        paths[k] = cases
        for j, order in enumerate(ORDERS):
            pair = [cases[n, order] for n in sv.HORIZONS]
            samples = []
            for n, row in zip(sv.HORIZONS, pair, strict=True):
                active, available = row["monthly_active"], row["monthly_available"]
                monthly = list(map(F, row["monthly_rp"]))
                peak = F(row["peak"])
                require(
                    row["months"] == n
                    and row.get("order", order) == order
                    and len(active)
                    == len(available)
                    == len(monthly)
                    == len(row["monthly_peak"])
                    == n
                    and all(0 <= a <= b <= 7 for a, b in zip(active, available, strict=True))
                    and sum(active) == row["active"]
                    and sum(available) == row["available"] > 0
                    and calendars.setdefault(n, available) == available
                    and sum(monthly) == F(row["rp"])
                    and max(map(F, row["monthly_peak"])) == peak > 0
                    and F(row["day_loss_pct"]) >= 0
                    and row["dd_pct"] >= 0
                    and row["shock_pct"] >= 0
                    and row["hold_days"] >= 0
                    and 0 <= row["sell_pct"] <= 100,
                    "inconsistent rolling portfolio observations",
                )
                blocks = (
                    np.array([float(100 * x / peak) for x in monthly]).reshape(-1, 3).mean(axis=1)
                )
                w = weights[:, -len(blocks) :]
                samples.append((w @ blocks) / w.sum(axis=1))
            gains[:, i, j] = np.minimum(*samples)
            y[i, j] = (
                float(min(map(sv._rate, pair))),
                -float(max(F(r["day_loss_pct"]) for r in pair)),
                -max(r["dd_pct"] for r in pair),
                -max(r["shock_pct"] for r in pair),
                -max(r["hold_days"] for r in pair),
                min(r["sell_pct"] for r in pair),
            )
    require(bool(np.isfinite(y).all() and np.isfinite(gains).all()), "nonfinite rolling objectives")
    return paths, y, gains


def diagnostics(history: dict[str, Row]) -> Row:
    """Report every completed trial, including variants rejected by the coverage check."""
    paths, _, samples = _observations(history, sv.DRAWS)
    losses = {
        k: {h: F(row["day_loss_pct"]) for h, row in cases.items()} for k, cases in paths.items()
    }
    ranking = family._rank(paths, losses)
    intervals = np.quantile(samples.min(axis=2), [0.05, 0.95], axis=0).T
    by_name = dict(zip(paths, intervals.tolist(), strict=True))
    for row in ranking:
        row["lower"], row["upper"] = by_name[row["id"]]
    cohort = stats._cohorts({"Все": paths})["Все"]
    return dict(
        ranking=ranking, bias=cohort["bias"], walk=cohort["walk"], draws=sv.DRAWS, seed=sv.SEED
    )


def _benefit(observed: Array, predicted: Array) -> Array:
    """Expected Pareto improvement via randomized Chebyshev directions.

    All dimensions are maximized. Measure improvement against the best measured
    point along each sampled direction. Occupation and sale-frequency guides
    inform the ideal point but never remove a strategy.
    """
    ideal = np.maximum(observed.max(axis=0), [10, 0, 0, 0, -7, 30])
    scale = np.maximum(1, ideal - observed.min(axis=0))
    directions = np.random.default_rng(sv.SEED + 2).dirichlet(np.ones(len(ideal)), len(predicted))
    weights = directions[:, None, :] / scale
    best = np.max((ideal - observed) * weights, axis=2).min(axis=1)
    potential = np.max((ideal - predicted) * weights, axis=2)
    return np.maximum(0, best[:, None] - potential)


def choose(history: dict[str, Row], candidates: dict[str, Row], count: int) -> list[str]:
    """Acquire a batch of distinct IDs without accessing pending outcomes."""
    require(
        1 <= count <= len(candidates) and not history.keys() & candidates.keys(),
        "invalid rolling batch or repeated id",
    )
    names = sorted(history) + sorted(candidates)
    designs = [(history[k] if k in history else candidates[k])["settings"] for k in names]
    require(
        all(type(cfg[f]) is int for cfg in designs for f in (*FIELDS, "group")),
        "non-integer search coordinates",
    )
    x = np.asarray([[s[f] for f in FIELDS] for s in designs], dtype=float)
    x = (x - x.min(axis=0)) / np.maximum(1, np.ptp(x, axis=0))
    groups = np.asarray([s["group"] for s in designs])
    paths, y, samples = _observations(history, SEARCH_DRAWS)
    active = np.array(
        [all(r["active"] == r["available"] for r in cases.values()) for cases in paths.values()]
    )
    # The shared GP implementation fits three outputs per block. Block one
    # includes calendar uncertainty. Block two conditions on measured risk.
    n = len(paths)
    forecasts = np.empty((SEARCH_DRAWS, len(candidates), 6))
    chance = np.empty(len(candidates))
    for block in range(2):
        cols = slice(3 * block, 3 * block + 3)
        targets = y[:, :, cols]
        boot = np.repeat(targets[None, ...], SEARCH_DRAWS, axis=0)
        if block == 0:
            boot[..., 0] = samples
        _, _, _, _, draws, p, _ = predict(
            history,
            24,
            sv.SEED + block,
            SEARCH_DRAWS,
            design=(names, x),
            families=groups,
            observations=(targets, active, boot),
        )
        forecasts[..., cols] = draws[:, n:].min(axis=2)
        if block == 0:
            chance = p[n:]
    forecasts[..., 1:5] = np.minimum(0, forecasts[..., 1:5])
    forecasts[..., 5] = np.clip(forecasts[..., 5], 0, 100)
    baseline = y[active] if active.any() else y
    gain = _benefit(baseline.min(axis=1), forecasts)
    require(bool(np.isfinite(gain).all()), "nonfinite rolling acquisition")
    # Give priority to improvements meeting the target. As those are
    # exhausted, explore the observed frontier. Never certify a forecast.
    passed = np.where(forecasts[..., 0] >= 10, gain, 0)
    selected: list[str] = []
    remaining = set(range(len(candidates)))
    best = np.zeros((SEARCH_DRAWS, 1))
    goal = np.zeros_like(best)
    distance = np.full(len(candidates), np.inf)
    for _ in range(count):
        extra = np.maximum(0, gain - best).mean(axis=0) * chance
        target = np.maximum(0, passed - goal).mean(axis=0) * chance
        pick = max(remaining, key=lambda j: (target[j], extra[j], distance[j], chance[j], -j))
        selected.append(names[n + pick])
        remaining.remove(pick)
        best = np.maximum(best, gain[:, [pick]])
        goal = np.maximum(goal, passed[:, [pick]])
        delta = ((x[n:] - x[n + pick]) ** 2).sum(axis=1) + (groups[n:] != groups[n + pick])
        distance = np.minimum(distance, delta)
    return selected
