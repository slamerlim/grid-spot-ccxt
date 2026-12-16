"""Paired, partially pooled Matérn GP and reproducible two-point constrained EHVI."""

from __future__ import annotations

import itertools
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import numpy as np

from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.run_global_tp_release import ORDERS
from scripts.run_tp_adaptive import ANCHORS, CONTROLS, GRID, SEED, config
from scripts.tp_adaptive_panel import DAY_MS, outcome, read_training

Row = dict[str, Any]
POINTS = {config(x)["id"]: x for x in GRID}
X = np.asarray(GRID, dtype=float)
X = (X - X.min(axis=0)) / np.ptp(X, axis=0)
DRAWS = 512


class InsufficientEvidence(ValueError):
    """The financial inputs can be valid although a model objective is undefined."""


def scores(
    history: Row, labels: list[str], *, expected: int, holding_only: bool = False
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Paired exact point estimates, quarterly totals and hard coverage eligibility."""
    y = []
    blocks = []
    eligible = []
    for cid in labels:
        require(set(history[cid]) == set(ORDERS), "missing price order")
        pair = []
        by_order = []
        active = True
        for o in ORDERS:
            ms = history[cid][o]
            require(
                len(ms) == expected and expected % 3 == 0,
                "unexpected training or validation horizon",
            )
            q = outcome(ms, holding_only=holding_only)
            fields = ("pct", "holding") if holding_only else ("pct", "holding", "concentration")
            if any(q[k] is None for k in fields):
                raise InsufficientEvidence("undefined objective at this training horizon")
            active &= q["active"] == q["possible"]
            goals = [float(F(q["pct"])), -float(F(q["holding"]))]
            if not holding_only:
                goals.append(-float(F(q["concentration"])))
            pair.append(goals)
            chunks = []
            for a in range(0, expected, 3):
                part = ms[a : a + 3]
                p = float(sum(F(v) for m in part for v in m["purchases"]))
                costs = [float(sum(F(m["cost_ms"][j]) for m in part)) / DAY_MS for j in range(7)]
                chunks.append(
                    [float(sum(F(m["rp"]) for m in part)), float(F(q["peak"])), p, *costs]
                )
            by_order.append(chunks)
        y.append(pair)
        blocks.append(by_order)
        eligible.append(active)
    return np.asarray(y), np.asarray(blocks), np.asarray(eligible)


def matern(x: np.ndarray, y: np.ndarray, scale: float) -> np.ndarray:
    d = np.sqrt(np.sum((x[:, None, :] - y[None, :, :]) ** 2, axis=2)) * np.sqrt(5.0) / scale
    return np.asarray((1 + d + d * d / 3) * np.exp(-d))


def calendar_draws(
    blocks: np.ndarray, rng: np.random.Generator, draws: int, *, holding_only: bool = False
) -> np.ndarray:
    # Identical regime weights across orders, observations and objectives; peak stays observed.
    w = rng.dirichlet(np.ones(blocks.shape[2]), draws)
    t = np.einsum("db,iobf->diof", w, blocks)
    area = t[:, :, :, 3:].sum(axis=-1)
    require(
        bool(np.all(t[:, :, :, 1:3] > 0) and np.all(area > 0)),
        "insufficient occupied-cost evidence",
    )
    goals = [100 * t[:, :, :, 0] / (3 * t[:, :, :, 1]), -area / t[:, :, :, 2]]
    if not holding_only:
        goals.append(-100 * t[:, :, :, 3:].max(axis=-1) / area)
    return np.stack(goals, axis=-1)


def predict(
    history: Row,
    months: int,
    seed: int,
    draws: int = DRAWS,
    *,
    design: tuple[list[str], np.ndarray] | None = None,
    families: np.ndarray | None = None,
    holding_only: bool = False,
    observations: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None,
) -> tuple[list[str], np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, float]:
    labels = sorted(history)
    if design is None:
        design_labels, coords = [config(p)["id"] for p in GRID], X
    else:
        design_labels, coords = design
    require(len(set(design_labels)) == len(design_labels) == len(coords), "ambiguous GP design")
    idx = np.array([design_labels.index(k) for k in labels])
    rng = np.random.default_rng(seed)
    if observations is None:
        y, blocks, eligible = scores(history, labels, expected=months, holding_only=holding_only)
        boot = calendar_draws(blocks, rng, draws, holding_only=holding_only)
    else:
        y, eligible, boot = observations
        require(
            y.shape == (len(labels), 2, 3)
            and eligible.shape == (len(labels),)
            and boot.shape == (draws, *y.shape)
            and bool(np.isfinite(y).all())
            and bool(np.isfinite(boot).all()),
            "invalid paired funding observations",
        )
    dimensions = y.shape[-1]

    def kernel(left: np.ndarray, right: np.ndarray, length: float) -> np.ndarray:
        covariance = matern(coords[left], coords[right], length)
        if families is not None:
            require(families.shape == (len(coords),), "unexpected control families")
            # Equal prior variance for the shared surface and the deviation of each control.
            covariance *= 0.5 + 0.5 * (families[left, None] == families[None, right])
        return covariance

    all_indices = np.arange(len(coords))
    center = y.mean(axis=(0, 1))
    scale = np.maximum(y.std(axis=(0, 1)), np.array([0.25, 0.25, 1.0])[:dimensions])
    flat = (y.reshape(-1, dimensions) - center) / scale
    deviations = (boot - boot.mean(axis=0)).reshape(draws, -1, dimensions) / scale
    # Shared response surface plus smaller order-specific deviations. Correlation 0.8
    # corresponds to shared variance 0.8 and independent deviations of variance 0.2.
    order_cov = np.array([[1.0, 0.8], [0.8, 1.0]])
    noise = [
        np.cov(deviations[:, :, j], rowvar=False) + 0.0025 * np.eye(len(flat))
        for j in range(dimensions)
    ]
    candidates = []
    for length in (0.40, 0.75, 1.25):
        base = np.kron(kernel(idx, idx, length), order_cov)
        fs = [np.linalg.cholesky(base + v) for v in noise]
        score = -0.5 * (np.log(length / 0.75) / 0.7) ** 2
        for j, L in enumerate(fs):
            sol = np.linalg.solve(L, flat[:, j])
            score -= 0.5 * np.dot(sol, sol) + np.log(np.diag(L)).sum()
        candidates.append((score, length, fs))
    _, length, fs = max(candidates, key=lambda r: r[0])
    cross = np.kron(kernel(idx, all_indices, length), order_cov)
    full = np.kron(kernel(all_indices, all_indices, length), order_cov)
    # Preserve response covariance when drawing conditional innovations.
    with np.errstate(divide="ignore", invalid="ignore"):
        cor = np.nan_to_num(np.corrcoef(flat.T))
    np.fill_diagonal(cor, 1.0)
    joint = (
        rng.normal(size=(draws, len(full), dimensions))
        @ np.linalg.cholesky(0.7 * np.eye(dimensions) + 0.3 * cor).T
    )
    pred = np.empty_like(joint)
    for j, L in enumerate(fs):
        transform = np.linalg.solve(L, cross)
        mean = transform.T @ np.linalg.solve(L, flat[:, j])
        cov = full - transform.T @ transform
        root = np.linalg.cholesky((cov + cov.T) * 0.5 + 1e-9 * np.eye(len(full)))
        pred[:, :, j] = (mean + joint[:, :, j] @ root.T) * scale[j] + center[j]
    latent = pred.reshape(draws, len(design_labels), 2, dimensions)
    # Each draw must clear both price orders. Unknown activity is estimated in input
    # space, with a Beta(1,1) prior; observed points use their exact activity.
    weights = kernel(all_indices, idx, length)
    p = (1 + weights @ eligible.astype(float)) / (2 + weights.sum(axis=1))
    p[idx] = eligible
    return labels, idx, y, eligible, latent, p, length


def improvement(q: np.ndarray, front: np.ndarray, ref: np.ndarray) -> np.ndarray:
    """Exact additional dominated area or volume of each candidate over the fixed front."""
    v = np.maximum(q - ref, 0)
    f = front[(front > ref).all(axis=1)] - ref
    if not len(f):
        return np.prod(v, axis=-1)
    f = f[~np.array([np.any(np.all(f >= p, axis=1) & np.any(f > p, axis=1)) for p in f])]
    xs = np.unique(np.r_[0.0, f[:, 0]])
    if q.shape[-1] == 2:
        area = np.zeros(q.shape[:-1])
        for i, x in enumerate(xs):
            cover = f[f[:, 0] > x, 1].max(initial=0.0)
            bound = xs[i + 1] - x if i + 1 < len(xs) else np.inf
            area += np.clip(v[..., 0] - x, 0, bound) * np.maximum(v[..., 1] - cover, 0)
        return area
    ys = np.unique(np.r_[0.0, f[:, 1]])
    result = np.zeros(q.shape[:-1])
    for i, x in enumerate(xs):
        width = np.clip(v[..., 0] - x, 0, (xs[i + 1] - x) if i + 1 < len(xs) else np.inf)
        for j, y in enumerate(ys):
            h = f[(f[:, 0] > x) & (f[:, 1] > y), 2].max(initial=0)
            height = np.clip(v[..., 1] - y, 0, (ys[j + 1] - y) if j + 1 < len(ys) else np.inf)
            result += width * height * np.maximum(0, v[..., 2] - h)
    return result


def maximin(seen: list[int], pool: list[int]) -> int:
    return max(pool, key=lambda i: (np.min(np.sum((X[i] - X[seen]) ** 2, axis=1)), -i))


def choose(history: Row, reference_history: Row, n: int, seed: int = SEED) -> Row:
    labels = sorted(history)
    seen = [GRID.index(POINTS[k]) for k in labels]
    pool = [i for i in range(len(GRID)) if i not in seen]
    rng_seed = seed + n
    picked: list[int] = []
    meta: Row = {}
    try:
        labels, idx, y, eligible, latent, p, length = predict(history, 12, rng_seed)
        fixed, _, ok = scores(reference_history, sorted(reference_history), expected=12)
        # Anchor coordinates never change across rounds. Use a full-objective reference even
        # if the first few observations missed a covered venue-month.
        base = fixed.min(axis=1)
        ref = base.min(axis=0) - np.maximum(np.ptp(base, axis=0), [1.0, 1.0, 5.0])
        front = y[eligible].min(axis=1)
        robust = latent.min(axis=2)
        values = improvement(robust, front, ref)
        marginal = values.mean(axis=0) * p
        meta = dict(
            method="paired hierarchical GP constrained qEHVI",
            length=length,
            draws=DRAWS,
            feasible_training=int(eligible.sum()),
            reference=list(ref),
            predictions={},
            objectives=[
                "monthly_closed_RP_percent",
                "negative_holding_days",
                "negative_venue_capital_time_percent",
            ],
        )
        for i in pool:
            sd = np.quantile(robust[:, i, :], [0.025, 0.5, 0.975], axis=0)
            meta["predictions"][config(GRID[i])["id"]] = dict(
                q025_q50_q975=sd.tolist(),
                activity_probability=float(p[i]),
                ehvi=float(marginal[i]),
                both_orders_target_probability=float(np.mean(robust[:, i, 0] >= 10)),
            )
        for _ in range(2):
            if not np.isfinite(marginal[pool]).all():
                raise FloatingPointError("nonfinite acquisition")
            if np.ptp(marginal[pool]) <= 1e-12:
                i = maximin(seen + picked, pool)
                meta.setdefault("maximin_reason", []).append("indistinguishable improvement")
            else:
                i = max(pool, key=lambda j: (marginal[j], -j))
            pool.remove(i)
            picked.append(i)
            if len(picked) == 1:
                overlap = improvement(np.minimum(robust, robust[:, i : i + 1, :]), front, ref)
                marginal = np.maximum(0, (values - p[i] * overlap).mean(axis=0)) * p
                meta["conditional_second_ehvi"] = {
                    config(GRID[j])["id"]: float(marginal[j]) for j in pool
                }
    except (np.linalg.LinAlgError, FloatingPointError, InsufficientEvidence) as err:
        pool = [i for i in range(len(GRID)) if i not in seen]
        picked = []
        meta = dict(method="deterministic maximin", reason=str(err))
        for _ in range(2):
            i = maximin(seen + picked, pool)
            picked.append(i)
            pool.remove(i)
    return dict(
        **meta,
        seed=rng_seed,
        new=[list(GRID[i]) for i in picked],
        training_ids=labels,
        train_end_exclusive="2025-11-01",
        months=12,
    )


def method_identity() -> Row:
    directory = Path(__file__).parent
    return dict(
        numpy_version=np.__version__,
        seed=SEED,
        draws=DRAWS,
        code={
            name: run.sha256(directory / name)
            for name in ("tp_adaptive_model.py", "tp_adaptive_panel.py", "run_tp_adaptive.py")
        },
    )


def choose_round(root: Path, n: int) -> Row:
    require(1 <= n <= 7, "unexpected design round")
    history: Row = {}
    refs = []
    first: Row = {}
    months = [f"{2024 + (10 + i) // 12}-{1 + (10 + i) % 12:02d}" for i in range(12)]
    for i in range(n):
        file = root / "rounds" / f"{i:02d}" / "training.bin"
        prefix = read_training(file.parent)
        require(
            prefix["months"] == months and not history.keys() & prefix["cases"].keys(),
            "wrong training calendar or duplicate",
        )
        for path in itertools.chain.from_iterable(r.values() for r in prefix["cases"].values()):
            require([m["month"] for m in path] == months, "future month in design")
        history.update(prefix["cases"])
        refs.append(run.sha256(file))
        if i == 0:
            first = dict(history)
    require(
        set(first) == {config(x)["id"] for x in CONTROLS + ANCHORS} and len(history) == 6 + 2 * n,
        "incomplete training rounds",
    )
    method = root / "selection-method.json"
    require(
        run.read_json(method) == method_identity(),
        "selection implementation differs from frozen method",
    )
    return dict(**choose(history, first, n), training_sha256=refs, method_sha256=run.sha256(method))
