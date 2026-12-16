"""Calendar-block inference and sequential admission experiments for two independent books."""

from __future__ import annotations

import hashlib
import itertools
from fractions import Fraction as F
from typing import Any

import msgpack  # type: ignore[import-untyped]
import numpy as np

from scripts.portfolio_funding_design import PARTNERS
from scripts.research_accounting_output import require
from scripts.run_global_tp_release import ORDERS
from scripts.tp_adaptive_model import improvement, predict
from scripts.tp_adaptive_panel import DAY_MS

Row = dict[str, Any]
MODES = ("ordinary", "market-inside", "asset-inside", "market-venue", "asset-venue")


def design(books: Row) -> Row:
    arms = {}
    for i, partner in enumerate(PARTNERS):
        for mode, delayed in itertools.product(MODES, (0, 1)):
            minutes = books[partner]["minutes"]
            offset = minutes // 2 if delayed else 0
            key = f"fund-p{i + 1}-{mode}-offset{offset}"
            arms[key] = dict(
                partner=partner,
                family=i,
                mode=mode,
                cadence=minutes,
                offset=offset,
                book=partner if not delayed and mode == "ordinary" else key,
            )
    require(
        len(arms) == 40 and len({a["book"] for a in arms.values()}) == 40, "nonunique experiment"
    )
    return arms


def calendar_blocks(books: Row, row: Row, end: int, size: int) -> tuple[np.ndarray, bool]:
    """Block RP at observed peaks, principal-days, purchases, SELL days and observed days."""
    require(end in (12, 24) and end % size == 0, "invalid inference window")
    result = []
    eligible = True
    for order in ORDERS:
        left, right = (books[k]["monthly"][order][:end] for k in row["books"])
        scopes = row["orders"][order]["peaks"]
        peaks = [max(map(F, s[:end])) for s in scopes]
        funding = sum(peaks[:7])
        require(0 < peaks[7] <= funding, "missing peak in model window")
        ox = []
        for start in range(0, end, size):
            unit = [0.0] * 18
            for a, b in zip(left[start : start + size], right[start : start + size], strict=True):
                require(
                    a["month"] == b["month"] and a["observed_days"] == b["observed_days"],
                    "incompatible partner calendars",
                )
                rp = F(a["rp"]) + F(b["rp"])
                unit[0] += float(100 * rp / peaks[7])
                unit[1] += float(100 * rp / funding)
                unit[2] += float(sum(F(x) for m in (a, b) for x in m["cost_ms"]) / DAY_MS)
                unit[3] += float(sum(F(x) for m in (a, b) for x in m["purchases"]))
                for j, obs in enumerate(a["observed_days"]):
                    sells = a["trade_days"][j][1] | b["trade_days"][j][1]
                    require(sells & ~obs == 0, "execution outside coverage")
                    unit[4 + j] += sells.bit_count()
                    unit[11 + j] += obs.bit_count()
                    eligible &= not obs or bool(
                        a["buys"][j] + b["buys"][j] + a["sells"][j] + b["sells"][j]
                    )
            ox.append(unit)
        result.append(ox)
    return np.array(result), eligible


def targets(blocks: np.ndarray, weights: np.ndarray, size: int) -> np.ndarray:
    total = np.einsum("dq,ioqf->diof", weights, blocks)
    require(bool(np.all(total[..., 3] > 0)), "undefined holding on sampled data")
    obs = total[..., 11:18]
    share = np.divide(total[..., 4:11], obs, out=np.full_like(obs, np.inf), where=obs > 0).min(
        axis=-1
    )
    return np.stack(
        (total[..., :2].min(axis=-1) / size, -total[..., 2] / total[..., 3], 100 * share), axis=-1
    )


def next_packet(arms: Row, done: Row, books: Row, seed: int, draws: int = 512) -> Row:
    """Train on the first year only. Group decisions sharing the same archived input pass."""
    labels = sorted(arms)
    history = sorted(done)
    available = sorted(set(labels) - set(history))
    require(bool(available) and len(history) >= 4, "no sequential experiment")
    # Observe both basic changes in each family before fitting the interactions.
    anchors = [
        k
        for k in available
        if (
            arms[k]["mode"] == "ordinary"
            or (arms[k]["mode"] == "market-inside" and arms[k]["offset"] == 0)
        )
    ]

    def bucket(k: str) -> tuple[int, int, bool]:
        a = arms[k]
        return a["cadence"], a["offset"], a["mode"] != "ordinary"

    if anchors:
        chosen = [k for k in anchors if bucket(k) == bucket(anchors[0])]
        return dict(method="initial matched controls", selected=chosen)
    points = [calendar_blocks(books, done[k], 12, 3) for k in history]
    data = np.stack([b for b, _ in points])
    active = np.asarray([v for _, v in points], dtype=bool)
    central = targets(data, np.full((1, 4), 0.25), 3)[0]
    rng = np.random.default_rng(seed)
    boot = targets(data, rng.dirichlet(np.ones(4), draws), 3)
    coord = []
    families = []
    for k in labels:
        a = arms[k]
        m = a["mode"]
        coord.append(
            [
                float(m != "ordinary"),
                float(m.startswith("asset")),
                float(m.endswith("venue")),
                float(a["offset"] > 0),
            ]
        )
        families.append(a["family"])
    _, _, y, ok, latent, chance, length = predict(
        done,
        12,
        seed,
        draws,
        design=(labels, np.array(coord)),
        families=np.array(families),
        observations=(central, active, boot),
    )
    front = y[ok].min(axis=1)
    # An uncovered base remains an observation, but never qualifies as a confirmed choice.
    all_scores = y.min(axis=1)
    ref = all_scores.min(axis=0) - np.maximum(0.25, 0.1 * np.ptp(all_scores, axis=0))
    samples = latent.min(axis=2)
    gain = improvement(samples, front, ref)
    ix = {k: labels.index(k) for k in available}
    pairs = [(a, b) for a, b in itertools.combinations(available, 2) if bucket(a) == bucket(b)]

    def expected(a: str, b: str) -> float:
        i, j = ix[a], ix[b]
        overlap = improvement(np.minimum(samples[:, i], samples[:, j]), front, ref)
        return float(
            (
                chance[i] * gain[:, i] + chance[j] * gain[:, j] - chance[i] * chance[j] * overlap
            ).mean()
        )

    options = [(float(gain[:, i].mean() * chance[i]), [k]) for k, i in ix.items()]
    options.extend((expected(a, b), [a, b]) for a, b in pairs)
    value, chosen = min(options, key=lambda x: (-x[0], x[1]))
    # The remaining members in the same input pass add configurations, not extra archive reads.
    rest = sorted(
        (k for k in available if bucket(k) == bucket(chosen[0]) and k not in chosen),
        key=lambda k: (-float(gain[:, ix[k]].mean() * chance[ix[k]]), k),
    )
    return dict(
        method="hierarchical paired Matérn-5/2 GP with constrained qEHVI",
        seed=seed,
        training_end_exclusive="2025-11-01",
        training=history,
        first_year_sha256=hashlib.sha256(
            msgpack.packb([history, data.tolist(), active.tolist()])
        ).hexdigest(),
        draws=draws,
        length_scale=length,
        selected=chosen + rest,
        acquisition_batch=chosen,
        expected_hypervolume_improvement=value,
    )


def posterior(books: Row, row: Row, seed: int) -> Row:
    out = {}
    for size in (3, 6):
        vals, _ = calendar_blocks(books, row, 24, size)
        w = np.random.default_rng(seed + size).dirichlet(np.ones(24 // size), 4096)
        samples = targets(vals[None, ...], w, size)[:, 0].min(axis=1)
        out[str(size)] = dict(
            draws=len(w),
            probability_joint_rp_at_least_10=float(np.mean(samples[:, 0] >= 10)),
            robust_monthly_pct_q05_q50_q95=np.quantile(samples[:, 0], [0.05, 0.5, 0.95]).tolist(),
        )
    return out
