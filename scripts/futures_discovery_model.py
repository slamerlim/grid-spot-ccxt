"""Exploratory futures model, using only complete observed contract months.

Execution ambiguity belongs in the caller's observations: collapse its fixed
paths to adverse metrics before fitting. This model does not price trades,
forecast unavailable venues, or certify a strategy on short evidence.
"""

from __future__ import annotations

import calendar
import itertools
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from statistics import NormalDist
from typing import Any

import numpy as np
import numpy.typing as npt

_Array = npt.NDArray[np.float64]
_Indices = npt.NDArray[np.int64]
_SHRINKAGE = {"month": 0.7, "venue": 0.5, "instrument": 0.5}


@dataclass(frozen=True)
class Candidate:
    key: str
    knobs: tuple[int, ...]


@dataclass(frozen=True)
class Observation:
    candidate: Candidate
    venue: str
    instrument: str
    month: str
    net_return: float
    held_fraction: float
    activity_fills: int
    eligible_minutes: int
    liquidations: int = 0


def _month_number(value: str) -> int:
    year, month = int(value[:4]), int(value[5:])
    if value != f"{year:04d}-{month:02d}" or not 1 <= month <= 12:
        raise ValueError(f"invalid UTC month: {value!r}")
    return 12 * year + month - 1


def _month_minutes(value: str) -> int:
    year, month = divmod(_month_number(value), 12)
    return calendar.monthrange(year, month + 1)[1] * 1440


def _complete(observations: Sequence[Observation]) -> list[Observation]:
    used = []
    seen = set()
    for row in observations:
        key = (row.candidate.key, row.venue, row.instrument, row.month)
        if key in seen:
            raise ValueError(f"duplicate resolved execution observation: {key}")
        seen.add(key)
        minutes = _month_minutes(row.month)
        if (
            not row.venue
            or not row.instrument
            or not math.isfinite(row.net_return)
            or not 0 <= row.held_fraction <= 1
            or not 0 < row.eligible_minutes <= minutes
            or row.activity_fills < 0
            or row.liquidations < 0
        ):
            raise ValueError(f"invalid observation: {key}")
        if row.eligible_minutes == minutes:
            used.append(row)
    return used


def _kernel(left: _Array, right: _Array) -> _Array:
    difference = left[:, None, :] - right[None, :, :]
    distance = np.sqrt(3.0 * np.mean(difference**2, axis=2)) / 0.5
    return np.asarray((1 + distance) * np.exp(-distance), dtype=np.float64)


def _labels(values: Sequence[Any], offset: int) -> dict[Any, int]:
    return {value: offset + index for index, value in enumerate(sorted(set(values)))}


class _HierarchicalGP:
    """Conjugate Gaussian fit with an exact candidate GP and group intercepts."""

    def __init__(
        self,
        rows: Sequence[Observation],
        index: Mapping[str, int],
        training: _Array,
        proposals: _Array,
    ) -> None:
        self.settings = len(training)
        groups = [(row.venue, row.instrument) for row in rows]
        months = [row.month for row in rows]
        venues = [row.venue for row in rows]
        self.months = _labels(months, self.settings + 1)
        self.venues = _labels(venues, self.settings + 1 + len(self.months))
        self.instruments = _labels(groups, self.settings + 1 + len(self.months) + len(self.venues))
        self.count = self.settings + 1 + len(self.months) + len(self.venues) + len(self.instruments)
        if self.count > 1600:
            raise ValueError("research GP exceeds its latent-dimension bound")
        terms = np.asarray(
            [
                [
                    index[row.candidate.key],
                    self.settings,
                    self.months[m],
                    self.venues[v],
                    self.instruments[g],
                ]
                for row, m, v, g in zip(rows, months, venues, groups, strict=True)
            ],
            dtype=np.int64,
        )
        kernel = _kernel(training, training)
        kernel.flat[:: self.settings + 1] += 1e-6
        inverse = np.linalg.solve(kernel, np.eye(self.settings))
        precision = np.eye(self.count)
        precision[: self.settings, : self.settings] = inverse
        for key, labels in (
            ("month", self.months),
            ("venue", self.venues),
            ("instrument", self.instruments),
        ):
            for position in labels.values():
                precision[position, position] = 1 / _SHRINKAGE[key] ** 2
        columns = terms.T
        self.noise_precision = 1 / 0.7**2
        for left in columns:
            for right in columns:
                np.add.at(precision, (left, right), self.noise_precision)
        self.terms: _Indices = terms
        self.covariance = np.linalg.solve(precision, np.eye(self.count))
        cross = _kernel(proposals, training)
        self.projection = np.zeros((len(proposals), self.count))
        self.projection[:, : self.settings] = cross @ inverse
        self.projection[:, self.settings] = 1
        self.residual = np.maximum(
            0.0, 1 - np.sum(self.projection[:, : self.settings] * cross, axis=1)
        )
        for position in self.months.values():
            self.projection[:, position] = 1 / len(self.months)

    def posterior(self, values: _Array, scale_floor: float) -> tuple[_Array, float, float]:
        center = float(np.mean(values))
        scale = max(float(np.std(values)), scale_floor)
        targets = (values - center) * (self.noise_precision / scale)
        updates = np.zeros(self.count)
        for column in self.terms.T:
            np.add.at(updates, column, targets)
        return np.asarray(self.covariance @ updates), center, scale

    def projection_for(self, venue: str | None = None) -> _Array:
        projection = self.projection.copy()
        names = (venue,) if venue is not None else tuple(self.venues)
        for name in names:
            projection[:, self.venues[name]] = 1 / len(names)
            markets = [i for (v, _), i in self.instruments.items() if name == v]
            for index in markets:
                projection[:, index] = 1 / (len(names) * len(markets))
        return projection

    def predict(
        self, posterior: tuple[_Array, float, float], projection: _Array
    ) -> tuple[_Array, _Array]:
        means, center, scale = posterior
        variance = np.sum((projection @ self.covariance) * projection, axis=1) + self.residual
        return center + scale * (projection @ means), scale * np.sqrt(np.maximum(variance, 0))


def _frontier(rows: Sequence[Observation]) -> _Array:
    grouped: dict[str, list[Observation]] = {}
    for row in rows:
        grouped.setdefault(row.candidate.key, []).append(row)
    contexts = {(r.venue, r.instrument, r.month) for r in rows}
    points = []
    for candidate in grouped.values():
        if {(r.venue, r.instrument, r.month) for r in candidate} != contexts or any(
            row.liquidations for row in candidate
        ):
            continue
        venues: dict[str, list[Observation]] = {}
        for row in candidate:
            venues.setdefault(row.venue, []).append(row)
        means = [sum(r.net_return for r in v) / len(v) for v in venues.values()]
        holds = [sum(r.held_fraction for r in v) / len(v) for v in venues.values()]
        activity = min(
            1440 * sum(r.activity_fills for r in v) / sum(r.eligible_minutes for r in v)
            for v in venues.values()
        )
        points.append((sum(means) / len(means), -sum(holds) / len(holds), math.log1p(activity)))
    return np.asarray(points, dtype=np.float64).reshape((-1, 3))


def rank_candidates(
    observations: Sequence[Observation],
    candidates: Sequence[Candidate],
    *,
    batch_size: int = 8,
    seed: int = 0,
) -> dict[str, Any]:
    """Propose a short sequential batch against the observed robust frontier.

    Return and holding use the supplied adverse execution paths. The third
    objective is the minimum activity rate across observed venues, with days
    measured from data coverage. This is a search aid, with liquidation and
    actual per-venue activity still decided by complete replay.
    """
    if not 1 <= batch_size <= 64 or len(candidates) > 2048 or len(observations) > 100_000:
        raise ValueError("research GP request exceeds its size bound")
    by_key: dict[str, Candidate] = {}
    for item in itertools.chain(candidates, (r.candidate for r in observations)):
        if item != by_key.setdefault(item.key, item):
            raise ValueError(f"configuration key changed integer knobs: {item.key!r}")
    widths = {len(item.knobs) for item in by_key.values()}
    if (
        len(widths) != 1
        or not 1 <= next(iter(widths)) <= 16
        or any(
            not item.key or any(type(x) is not int for x in item.knobs) for item in by_key.values()
        )
    ):
        raise ValueError("GP needs consistent, nonempty vectors of integer knobs")

    rows = _complete(observations)
    tested = {row.candidate.key for row in observations}
    pending = sorted({item for item in candidates if item.key not in tested}, key=lambda x: x.key)
    detail: dict[str, Any] = {
        "complete_observation_count": len(rows),
        "incomplete_observation_count": len(observations) - len(rows),
        "months": sorted({r.month for r in rows}),
        "observed_venues": sorted({r.venue for r in rows}),
        "suggestions": [],
        "evidence_scope": "exploratory_observed_venues_and_months_only",
    }
    if not pending:
        return {**detail, "status": "no_untested_candidates"}
    observed = sorted({row.candidate for row in rows}, key=lambda x: x.key)
    space = np.asarray([item.knobs for item in [*observed, *pending]], dtype=np.float64)
    space = (space - space.min(axis=0)) / np.maximum(1, np.ptp(space, axis=0))
    if not observed:
        first = int(np.argmax(np.sum((space - 0.5) ** 2, axis=1)))
        chosen = [first]
        while len(chosen) < min(len(pending), batch_size):
            distance = np.min(np.sum((space[:, None, :] - space[chosen]) ** 2, axis=2), axis=1)
            distance[chosen] = -1
            chosen.append(int(np.argmax(distance)))
        return {
            **detail,
            "status": "space_filling_no_complete_months",
            "suggestions": [{"key": pending[i].key} for i in chosen],
        }
    index = {item.key: i for i, item in enumerate(observed)}
    model = _HierarchicalGP(rows, index, space[: len(observed)], space[len(observed) :])
    net = model.posterior(np.asarray([r.net_return for r in rows]), 0.01)
    holding = model.posterior(np.asarray([r.held_fraction for r in rows]), 0.05)
    rate = model.posterior(
        np.log1p(np.asarray([1440 * r.activity_fills / r.eligible_minutes for r in rows])), 0.05
    )
    overall = model.projection_for()
    net_mean, net_sd = model.predict(net, overall)
    held_mean, held_sd = model.predict(holding, overall)
    rng = np.random.default_rng(seed)
    draws = 128
    samples = np.empty((len(pending), draws, 3))
    samples[:, :, 0] = rng.normal(net_mean[:, None], net_sd[:, None], (len(pending), draws))
    samples[:, :, 1] = -np.clip(
        rng.normal(held_mean[:, None], held_sd[:, None], (len(pending), draws)), 0, 1
    )
    samples[:, :, 2] = np.inf
    for venue in model.venues:
        mean, deviation = model.predict(rate, model.projection_for(venue))
        values = rng.normal(mean[:, None], deviation[:, None], (len(pending), draws))
        samples[:, :, 2] = np.minimum(samples[:, :, 2], np.maximum(values, 0))
    frontier = _frontier(rows)
    # Keep allocations bounded by evaluating one measured comparator at a time.
    dominated = np.zeros((len(pending), draws), dtype=np.bool_)
    for point in frontier:
        dominated |= np.all(samples <= point, axis=2)
    chances = 1 - dominated.mean(axis=1) if len(frontier) else None
    # In a sparse or imbalanced panel there may be no common measured frontier.
    # Use candidate uncertainty for exploration instead of publishing a fake probability.
    ranked = sorted(
        range(len(pending)),
        key=lambda i: (
            -float(chances[i] if chances is not None else net_sd[i] + held_sd[i]),
            -float(net_mean[i] - net_sd[i]),
            float(held_mean[i] + held_sd[i]),
            pending[i].key,
        ),
    )
    proposals = [
        {
            "key": pending[i].key,
            "probability_frontier_improvement": None if chances is None else float(chances[i]),
            "monthly_return_estimate": float(net_mean[i]),
            "monthly_return_sd": float(net_sd[i]),
            "held_fraction_estimate": float(np.clip(held_mean[i], 0, 1)),
            "held_fraction_sd": float(held_sd[i]),
            "worst_venue_activity_per_day_estimate": float(np.expm1(np.median(samples[i, :, 2]))),
        }
        for i in ranked[:batch_size]
    ]
    return {
        **detail,
        "status": "hierarchical_gp_exploratory",
        "measured_frontier_comparators": len(frontier),
        "suggestions": proposals,
    }


def diagnostics_readiness(
    returns: Mapping[str, Mapping[str, float]], *, minimum_months: int = 24
) -> dict[str, Any]:
    """Aligned-month diagnostics for mean-net-return selection, separate from walk-forward."""
    if minimum_months < 8:
        raise ValueError("PBO/DSR require at least eight complete months")
    months = sorted(set.intersection(*(set(row) for row in returns.values()))) if returns else []
    contiguous = all(
        _month_number(end) == _month_number(start) + 1
        for start, end in zip(months, months[1:], strict=False)
    )
    base: dict[str, Any] = {
        "common_complete_months": len(months),
        "declared_trials": len(returns),
        "minimum_months": minimum_months,
        "pbo": None,
        "dsr": None,
    }
    if len(months) < minimum_months or len(returns) < 3 or not contiguous:
        return {**base, "status": "insufficient_aligned_months_or_trials"}
    keys = sorted(returns)
    panel = np.asarray([[returns[k][month] for month in months] for k in keys])
    if not np.isfinite(panel).all():
        raise ValueError("non-finite value in the aligned monthly panel")
    keep = sorted(
        set(range(len(keys)))
        - {
            i
            for i, row in enumerate(panel)
            if any(np.array_equal(row, other) for other in panel[:i])
        }
    )
    panel = panel[keep]
    base["unique_trials"] = len(keep)
    if len(keep) < 3:
        return {**base, "status": "insufficient_distinct_return_paths"}

    blocks = np.array_split(np.arange(len(months)), 8)
    splits = 0
    below = 0.0
    for train_blocks in itertools.combinations(range(8), 4):
        train = np.concatenate([blocks[i] for i in train_blocks])
        test = np.concatenate([b for i, b in enumerate(blocks) if i not in train_blocks])
        fit_mean = np.mean(panel[:, train], axis=1)
        test_mean = np.mean(panel[:, test], axis=1)
        chosen = int(np.argmax(fit_mean))
        worse = int(np.sum(test_mean < test_mean[chosen]))
        tied = int(np.sum(test_mean == test_mean[chosen]))
        middle_rank = (worse + (tied + 1) / 2) / (len(keep) + 1)
        below += float(middle_rank < 0.5) + 0.5 * float(middle_rank == 0.5)
        splits += 1
    base["pbo"] = below / splits
    base["pbo_splits"] = splits
    base["pbo_selection_metric"] = "mean_monthly_net_return"

    stddev = np.std(panel, axis=1, ddof=1)
    has_variation = stddev > 0
    if int(np.sum(has_variation)) < 3:
        return {**base, "status": "pbo_available_dsr_has_too_few_nonconstant_trials"}
    valid = panel[has_variation]
    sharpe = np.mean(valid, axis=1) / stddev[has_variation]
    n = len(months)
    centered = valid - np.mean(valid, axis=1)[:, None]
    corr = np.asarray(np.corrcoef(centered), dtype=np.float64)
    effective = max(1.0, len(corr) ** 2 / float(np.sum(corr**2)))
    winner = int(np.argmax(sharpe))
    series = centered[winner]
    variance = float(np.mean(series**2))
    skewness = float(np.mean(series**3)) / variance**1.5
    kurtosis = float(np.mean(series**4)) / variance**2
    raw_sharpe = float(sharpe[winner])
    variance_factor = 1 - skewness * raw_sharpe + (kurtosis - 1) * raw_sharpe**2 / 4
    # Report a simple positive-autocorrelation sensitivity instead of treating
    # serially dependent observations as additional independent returns.
    serial_factor = 1 + 2 * sum(
        max(0.0, float(series[lag:] @ series[:-lag]) / (n * variance)) for lag in (1, 2, 3)
    )
    sample_effective = max(2.0, n / serial_factor)
    if variance_factor <= 0:
        return {**base, "status": "pbo_available_dsr_invalid_variance"}

    normal = NormalDist()
    gamma = 0.5772156649015329
    dispersion = float(np.std(sharpe, ddof=1))

    def score(count: float) -> float:
        expected_max = (
            0.0
            if count < 2
            else dispersion
            * (
                (1 - gamma) * normal.inv_cdf(1 - 1 / count)
                + gamma * normal.inv_cdf(1 - 1 / (count * math.e))
            )
        )
        return normal.cdf(
            (raw_sharpe - expected_max) * math.sqrt((sample_effective - 1) / variance_factor)
        )

    winner_name = [keys[index] for index, ok in zip(keep, has_variation, strict=True) if ok][winner]
    return {
        **base,
        "status": "available_diagnostic_only",
        "dsr": score(len(returns)),
        "dsr_effective_trial_sensitivity": score(effective),
        "dsr_chosen_by_sharpe": winner_name,
        "effective_trials_from_return_correlation": effective,
        "effective_months_serial_sensitivity": sample_effective,
    }
