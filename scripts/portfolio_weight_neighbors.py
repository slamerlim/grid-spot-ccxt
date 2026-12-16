"""Exact two-book weights and matched integer neighbors for two GRID controls."""

from __future__ import annotations

import itertools
from fractions import Fraction as F
from functools import lru_cache
from typing import Any

import numpy as np

from scripts.portfolio_funding_model import calendar_blocks, targets
from scripts.portfolio_funding_results import Comparison
from scripts.research_accounting_output import require
from scripts.risk_factorial_design import configuration
from scripts.run_global_tp_release import ORDERS
from scripts.sell_days_design import terms
from scripts.tp_adaptive_model import improvement, predict

Row = dict[str, Any]
CONTROLS = ("static-00025", "static-07454")
WEIGHTS = ((1, 1), (1, 2), (2, 1))
# Top K, grid, coin TP, depth, maximum age for adds, venue TP, global TP.
SCALE = np.array([2, 1, 1, 5, 10, 1, 1])


def double_scope(scope: Any) -> Any:
    times, words, special = scope
    out = np.empty_like(words)
    out[:, 0] = words[:, 0] << np.uint64(1)
    out[:, 1] = (words[:, 1] << np.uint64(1)) | (words[:, 0] >> np.uint64(63))
    extra = {i: 2 * v for i, v in special.items()}
    for j in np.flatnonzero(words[:, 1] >> np.uint64(63)):
        i = int(j)
        if i not in extra:
            extra[i] = F(2 * ((int(words[i, 1]) << 64) + int(words[i, 0])))
        out[i] = 0
    return times, out, extra


def twice(x: str) -> str:
    return str(2 * F(x))


class WeightedComparison(Comparison):
    def book_key(self, key: str, copies: int) -> str:
        require(key in self.books and copies in (1, 2), "unknown book or unsupported weight")
        if copies == 1:
            return key
        scaled = "2*" + key
        if scaled not in self.books:
            data = self.books[key]
            by_order = {}
            for o in ORDERS:
                months = []
                for m in data["monthly"][o]:
                    row = dict(m)
                    for name in ("opening", "peak", "rp"):
                        row[name] = twice(m[name])
                    for name in ("closing", "cost_ms", "purchases", "venue_rp"):
                        row[name] = list(map(twice, m[name]))
                    for name in ("buys", "sells"):
                        row[name] = [2 * n for n in m[name]]
                    months.append(row)
                by_order[o] = months
            self.books[scaled] = {"monthly": by_order, "source_book": key, "copies": 2}
        return scaled

    @lru_cache(maxsize=12)  # noqa: B019  # One comparison for the bounded lifetime of this study.
    def doubled_series(self, key: str, order: str) -> tuple[Any, Any]:
        scopes, ages = super().series(key, order)
        return [double_scope(s) for s in scopes], [
            {k: list(map(twice, vals)) for k, vals in m.items()} for m in ages
        ]

    def series(self, key: str, o: str) -> tuple[Any, Any]:
        if key.startswith("2*"):
            return self.doubled_series(key[2:], o)
        return super().series(key, o)

    def ratios(self, pair: list[str]) -> Row:
        return {
            f"{a}:{b}": self.pair(self.book_key(pair[0], a), self.book_key(pair[1], b))
            for a, b in WEIGHTS
        }


def roster(books: Row, pairs: list[list[str]], known: set[str]) -> Row:
    proposals: Row = {}
    controls: Row = {}
    # Deduplicate equivalent native rules even when both control families approach them.
    for idx in range(4):
        family, slot = idx // 2, idx % 2
        leg = pairs[family][slot]
        native = books[leg]
        x = terms(native["config"])
        k, step, coin, depth, _, venue, global_tp = x
        axes = (
            (k - 2, k + 2),
            (step - 1, step + 1),
            (coin - 1, coin + 1),
            (depth - 5, depth + 5),
            (21, 45),
            (venue - 1, venue + 1),
            (global_tp - 1, global_tp + 1),
        )
        cut = native["config"]["rank_exit_v1"]["lower_tp_points"]

        def make(values: list[int], cut: int = cut, cadence: int = native["minutes"]) -> Row:
            a, b, c, d, e, v, g = values
            return configuration((a, b, c, d, e), v, cut, cadence, global_tp=g)

        require(make(x) == native["config"], "control rules differ from generated neighborhood")
        controls[str(idx)] = dict(
            index=idx,
            origin=x,
            leg=leg,
            minutes=native["minutes"],
            pair=pairs[family],
            control=CONTROLS[family],
        )
        for n in (1, 2):
            for ids in itertools.combinations(range(7), n):
                for levels in itertools.product(*(axes[i] for i in ids)):
                    y = x.copy()
                    for i, val in zip(ids, levels, strict=True):
                        y[i] = val
                    if min(y) < 1 or not 30 <= y[3] <= 60:
                        continue
                    cfg = make(y)
                    key = cfg["id"]
                    if key in known:
                        continue
                    entry = dict(group=idx, config=cfg, coords=y, axes=list(ids))
                    old = proposals.get(key)
                    if old is None or len(old["axes"]) > n:
                        proposals[key] = entry
    require(
        len(controls) == 4
        and all(sum(a["group"] == i for a in proposals.values()) >= 20 for i in range(4)),
        "too few unique integer neighbors",
    )
    return dict(controls=controls, proposals=proposals)


def select(
    arms: Row, done: Row, books: Row, group: int, size: int, seed: int, *, objective: str = "pareto"
) -> Row:
    controls, pool = arms["controls"], arms["proposals"]
    center = controls[str(group)]["origin"]
    available = sorted(k for k, v in pool.items() if v["group"] == group and k not in done)
    require(len(available) >= size, "incomplete candidate pool")
    if not any(k in done for k in pool if pool[k]["group"] == group):
        # Test one change at a time first, covering as many different levers as possible.
        count = [0] * len(center)
        chosen: list[str] = []
        for _ in range(size):

            def priority(k: str) -> tuple[Any, ...]:
                axes = pool[k]["axes"]
                return (
                    len(axes),
                    sum(count[i] for i in axes),
                    max(count[i] for i in axes),
                    tuple(axes),
                    k,
                )

            key = min((k for k in available if k not in chosen), key=priority)
            chosen.append(key)
            for i in pool[key]["axes"]:
                count[i] += 1
        return dict(method="matched integer neighbors", selected=chosen)
    history = sorted(done)
    labels = history + available
    coordinates, families = [], []
    for k in labels:
        if k in pool:
            r = pool[k]
            fam, x = r["group"], r["coords"]
        else:
            fam = int(k.removeprefix("control-leg-"))
            x = controls[str(fam)]["origin"]
        coordinates.append((np.array(x) - controls[str(fam)]["origin"]) / SCALE)
        families.append(fam)
    obs = [calendar_blocks(books, done[k], 12, 3) for k in history]
    blocks = np.stack([r[0] for r in obs])
    valid = np.array([r[1] for r in obs])
    data = targets(blocks, np.full((1, 4), 0.25), 3)[0]
    draws = 256
    weights = np.random.default_rng(seed).dirichlet(np.ones(4), draws)
    boot = targets(blocks, weights, 3)
    _, _, y, ok, latent, chance, length = predict(
        done,
        12,
        seed,
        draws,
        design=(labels, np.array(coordinates)),
        families=np.array(families),
        observations=(data, valid, boot),
    )
    observed = y.min(axis=1)
    ref = observed.min(axis=0) - np.maximum(0.25, 0.1 * np.ptp(observed, axis=0))
    gain = improvement(latent.min(axis=2), observed[ok], ref).mean(axis=0) * chance
    require(objective in ("pareto", "rp", "practical"), "unknown acquisition objective")
    secondary = np.zeros_like(gain)
    primary = gain
    if objective != "pareto":
        worst = latent.min(axis=2)
        feasible = np.ones_like(worst[..., 0], dtype=bool)
        allowed = ok.copy()
        if objective == "practical":
            feasible = (worst[..., 1] >= -7) & (worst[..., 2] >= 30)
            allowed &= (observed[:, 1] >= -7) & (observed[:, 2] >= 30)
        secondary = feasible.mean(axis=0) * chance
        if np.any(allowed):
            incumbent = observed[allowed, 0].max()
            primary = (np.maximum(0, worst[..., 0] - incumbent) * feasible).mean(axis=0) * chance
        else:
            primary = secondary
    order = sorted(
        range(len(history), len(labels)),
        key=lambda i: (-float(primary[i]), -float(secondary[i]), -float(gain[i]), labels[i]),
    )
    chosen = [labels[i] for i in order[:size]]
    decision = dict(
        method="shared and family Matern GP, coverage-weighted expected hypervolume",
        training_months=12,
        block_months=3,
        draws=draws,
        seed=seed,
        length=length,
        selected=chosen,
        training=history,
        acquisition={labels[i]: float(gain[i]) for i in order},
    )
    if objective != "pareto":
        decision.update(
            objective=objective, constrained_gain={labels[i]: float(primary[i]) for i in order}
        )
    return decision
