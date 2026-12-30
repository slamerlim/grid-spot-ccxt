"""Offline sequential design for absolute listing counts. No engine inputs from outcomes."""

from __future__ import annotations

import hashlib
import itertools
import json
import sys
from collections import defaultdict
from fractions import Fraction as F
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from scripts.equity_variants import PERIODS
from scripts.mr_listing_study import MIN4_CURVES, TOP_EXPONENT
from scripts.research_accounting_output import require

ROOT = Path("/opt/grid-runs")
ARCHIVE = tuple(
    ROOT / f"equity-{s}-20261230-w{i}" for s in ("listing", "split9") for i in (1, 2, 3)
) + (ROOT / "equity-wide-listing-20261230",)
FEATURE_Q = (1, 2, 3, 4, 5, 7, 10, 20)
TARGETS = ("rp_min", "equity_min", "coverage_min", "buys_month_max", "hold_max")
Point = tuple[int, int]
Row = dict[str, Any]


def step(cap: int, exponent: int, q: int) -> int:
    d = int(q**exponent)
    return 3 + (2 * (cap - 3) + d) // (2 * d)


@lru_cache(maxsize=16384)
def _log_pct(q: int, lo: int, hi: int) -> int:
    # Exact comparison with the half-percentage boundaries. No log rounding.
    target = q**94
    for pct in range(50, 3, -1):
        if target <= hi ** (101 - 2 * pct) * lo ** (2 * pct - 7):
            return pct
    return 3


def top_step(curve: str, q: int, lo: int, hi: int, below: int, above: int) -> int:
    """Independently verify the frozen BUY terms against the selected cohort."""
    require(
        isinstance(curve, str)
        and (curve == "log" or curve in TOP_EXPONENT or curve in MIN4_CURVES)
        and all(type(i) is int for i in (q, lo, hi, below, above))
        and 1 <= lo <= q <= hi <= 10000
        and min(below, above) >= 0
        and below + above < 10000
        and (below > 0) == (q > lo)
        and (above > 0) == (q < hi),
        "invalid top listing basis",
    )
    if lo == hi:
        return 50
    if curve == "log":
        return _log_pct(q, lo, hi)
    # Fraction arithmetic is independent of the engine's integer power loop.
    x = F(above, below + above)
    if curve == "density4":
        return int(1 / ((1 - x) / 4 + x / 50) + F(1, 2))
    if curve == "rank3clip4":
        return max(4, 3 + int(47 * x**3 + F(1, 2)))
    if curve in MIN4_CURVES:
        y = (x**3 + x**4) / 2 if curve == "rank34min4" else x ** (4 if curve == "rank4min4" else 3)
        return 4 + int(46 * y + F(1, 2))
    return 3 + int(47 * x ** TOP_EXPONENT[curve] + F(1, 2))


def observed(roots: tuple[Path, ...]) -> dict[str, Row]:
    """Restrict the emulator to base rating, minimum lots and all-EQB steps."""
    by_id: dict[str, dict[str, Row]] = defaultdict(dict)
    for root in roots:
        raw = (root / "results.json").read_bytes()
        receipt = json.loads((root / "status.json").read_text())
        require(
            receipt["status"] == "COMPLETE"
            and hashlib.sha256(raw).hexdigest() == receipt["results_sha256"],
            "unverified study",
        )
        for r in json.loads(raw):
            p = r["mr_v1"]["listing_study_v1"]
            s = p.get("split_v1", {})
            if (
                p["rating"] != "base"
                or (p["source"] != "eqb" and p["ceiling"] != 3)
                or s.get("av_tenths", -1) != -1
            ):
                continue
            cid = r["config_id"].split("-")[1]
            previous = by_id[cid].get(r["period"])
            require(
                not previous or previous["trade_hash"] == r["trade_hash"], "unmatched duplicate"
            )
            by_id[cid][r["period"]] = r
    result = {}
    for cid, obs in sorted(by_id.items()):
        require(set(obs) == set(PERIODS), "missing period")
        policy = next(iter(obs.values()))["mr_v1"]["listing_study_v1"]
        split = policy.get("split_v1", {})
        cap = policy["ceiling"]
        width = split.get("buy_increment", 10 if cap == 50 else 5 if cap == 30 else 1)
        # Proxy for the old schedules: lower bound imposed by the smoothing rule at Q.
        # It can differ from the exact historical cross-sectional percentile.
        if "top_rank_v1" in policy:
            continue  # Requires the observed joint composition, not just Q.
        if spec := policy.get("path_power_v1"):
            steps = [step(spec["max_pct"], spec["exponent"], q) for q in FEATURE_Q]
        else:
            steps = [max(3, width, cap - (q - 1) * width) for q in FEATURE_Q]
        values = []
        for p, r in obs.items():
            v = list(r["venues"].values())
            values.append(
                [
                    float(F(r["monthly_realized_profit_pct_of_peak_spent"])),
                    float(F(r["monthly_equity_pct"])),
                    sum(a["active_months"] for a in v) / sum(a["available_months"] for a in v),
                    r["buy_count"] / int(p[:2]),
                    float(F(r["holding_days"])),
                ]
            )
        z = np.asarray(values)
        result[cid] = dict(
            steps=steps,
            seats=split.get("venue_seats", 1),
            inverse=int(bool(split)),
            values=[*z.min(0)[:3].tolist(), *z.max(0)[3:].tolist()],
        )
    return result


Array = NDArray[np.float64]
NOISE = 0.04


def predict(history: dict[str, Row], schedules: list[list[int]]) -> tuple[Array, Array, Array]:
    """Forecast the next candidate BUY curves with the identical venue and SELL rules."""
    cases = list(history.values())
    n = len(cases)
    require(n >= 2, "at least two verified profiles required")
    cases.extend(dict(steps=s, seats=20, inverse=1) for s in schedules)
    x = np.array(
        [
            [*(np.log(t["steps"]) / np.sqrt(len(FEATURE_Q))), t["seats"] / 30, t["inverse"]]
            for t in cases
        ]
    )
    d = np.linalg.norm(x[:, None] - x[None], axis=-1) * np.sqrt(3)
    kernel = (1 + d) * np.exp(-d)
    # Independent outputs, common Matern 3/2 kernel. Fixed nugget for
    # interpolation error and the approximate historical step features.
    y = np.asarray([t["values"] for t in cases[:n]], dtype=float)
    y[:, [0, 3, 4]] = np.log1p(y[:, [0, 3, 4]])
    centre = y.mean(0)
    weights = np.linalg.solve(kernel[:n, :n] + NOISE * np.eye(n), kernel[:n, n:])
    cov = kernel[n:, n:] - weights.T @ kernel[:n, n:]
    mean = centre + weights.T @ (y - centre)
    mean[:, [0, 3, 4]] = np.expm1(mean[:, [0, 3, 4]])
    sd = np.sqrt(np.diag(cov)) * y[:, 0].std(ddof=1)
    return mean, cov, sd


def design(history: dict[str, Row], tested: tuple[Point, ...] = (), count: int = 10) -> Row:
    # Broad single-listing reference curve, its slope controls, then matched
    # single-listing caps. Select remaining cells by conditional GP variance.
    fixed = [(50, 1), (50, 2), (50, 3), (50, 4), (30, 2), (20, 2), (9, 2)] if not tested else []
    options = [
        c for c in itertools.product((9, 15, 20, 30, 40, 50), range(1, 5)) if c not in tested
    ]
    schedules = [[step(cap, power, q) for q in FEATURE_Q] for cap, power in options]
    mean, cov, sd = predict(history, schedules)
    chosen: list[Point] = []
    require(len(fixed) <= count <= len(options), "bad number of trials")
    for i in range(count):
        if i < len(fixed):
            j = options.index(fixed[i])
        else:
            # Exploration near and above the target; the floor keeps
            # uncertainty away from the current optimum in contention.
            acquisition = np.diag(cov) * (0.25 + 0.75 * np.clip(mean[:, 0] / 10, 0, 1))
            j = max(
                (k for k, opt in enumerate(options) if opt not in chosen),
                key=lambda k: acquisition[k],
            )
        chosen.append(options[j])
        cov -= np.outer(cov[:, j], cov[j, :]) / (cov[j, j] + NOISE)
    return dict(
        history=history,
        feature_q=FEATURE_Q,
        selected=chosen,
        fixed=fixed,
        forecast=[
            dict(
                cap=m,
                exponent=a,
                steps=schedules[i],
                log1p_rp_sd=float(sd[i]),
                **dict(zip(TARGETS, mean[i].tolist(), strict=True)),
            )
            for i, (m, a) in enumerate(options)
        ],
    )


if __name__ == "__main__":
    # Only the original archive feeds the initial locked forecasts.
    report = design(observed(ARCHIVE))
    with Path(sys.argv[1]).open("x") as output:
        json.dump(report, output, allow_nan=False, indent=2)
    print(report["selected"])
