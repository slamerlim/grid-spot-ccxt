"""Paired Bayesian bootstrap of calendar blocks at each path's observed two-year peak."""

from __future__ import annotations

import random
from fractions import Fraction as F
from math import sumprod
from typing import Any

from scripts.research_accounting_output import require
from scripts.run_global_tp_release import ORDERS

Row = dict[str, Any]
DRAWS = 65_536
SEED = 20261208


def interval(samples: list[float]) -> list[float]:
    ordered = sorted(samples)
    result = []
    for p in (0.025, 0.5, 0.975):
        x = p * (len(ordered) - 1)
        i = int(x)
        result.append(ordered[i] + (x - i) * (ordered[min(i + 1, len(ordered) - 1)] - ordered[i]))
    return result


def baseline(label: str) -> str | None:
    base, policy = label.split("/")
    if policy == "control":
        return None
    return base + ("/control" if policy == "each" else "/each")


def posterior(
    cases: dict[str, dict[str, Row]],
    months: list[str],
    block: int,
    *,
    draws: int = DRAWS,
    seed: int = SEED,
    references: dict[str, str | None] | None = None,
) -> Row:
    require(
        block in (3, 6) and len(months) == len(set(months)) == 24 and draws > 0,
        "expected 24 matching months in three- or six-month blocks",
    )
    chunks = len(months) // block
    parents = references if references is not None else {k: baseline(k) for k in cases}
    require(
        set(parents) == set(cases)
        and all(v is None or (v in cases and v != k) for k, v in parents.items()),
        "unmatched Bayesian comparison",
    )
    grouped: dict[str, list[list[F]]] = {}
    for label in sorted(cases):
        grouped[label] = []
        for order in ORDERS:
            money = cases[label][order]["money"]
            seq = money["monthly"]
            peak = F(money["peak_spent"])
            require(
                [r[0] for r in seq] == months and peak > 0 and max(F(r[2]) for r in seq) == peak,
                "Bayesian inputs or peak do not match",
            )
            by_month = [F(r[1]) * 100 / peak for r in seq]
            require(
                sum(by_month) / 24 == F(money["pct"]),
                "monthly contributions do not reproduce exact RP",
            )
            grouped[label].append(
                [sum(by_month[i : i + block], F()) / block for i in range(0, 24, block)]
            )

    # Center exactly before converting. Equality with the target counts; a tie with a
    # control is not an improvement. Equal paths therefore remain equal in every draw.
    target = {k: [[float(v - 10) for v in seq] for seq in pair] for k, pair in grouped.items()}
    delta = {}
    for k, pair in grouped.items():
        parent = parents[k]
        if parent is not None:
            delta[k] = [
                [float(v - b) for v, b in zip(seq, base, strict=True)]
                for seq, base in zip(pair, grouped[parent], strict=True)
            ]
    score: dict[str, list[float]] = {k: [] for k in grouped}
    diffs: dict[str, list[float]] = {k: [] for k in delta}
    hits = dict.fromkeys(grouped, 0)
    wins = dict.fromkeys(delta, 0)
    rng = random.Random(seed)
    for _ in range(draws):
        weights = [rng.expovariate(1) for _ in range(chunks)]
        total = sum(weights)
        for k, (oh, ol) in target.items():
            below = min(sumprod(weights, oh), sumprod(weights, ol))
            hits[k] += below >= 0
            score[k].append(10 + below / total)
        for k, (oh, ol) in delta.items():
            change = min(sumprod(weights, oh), sumprod(weights, ol))
            wins[k] += change > 0
            diffs[k].append(change / total)
    rows = {}
    for k in grouped:
        rows[k] = dict(
            target_draws=hits[k], rp_interval_pct=interval(score[k]), reference=parents[k]
        )
        if k in delta:
            rows[k].update(improvement_draws=wins[k], delta_interval_pp=interval(diffs[k]))
    return dict(
        block_months=block,
        blocks=chunks,
        draws=draws,
        seed=seed,
        alpha_per_block=1,
        target_pct=10,
        interval_mass=0.95,
        rows=rows,
    )
