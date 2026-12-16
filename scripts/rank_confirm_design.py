"""One-factor screen and a first-year-only, paired choice for each research base."""

from __future__ import annotations

from fractions import Fraction as F
from typing import Any

import numpy as np

from scripts.research_accounting_output import require
from scripts.risk_factorial_design import configuration
from scripts.sell_days_report import sell_share
from scripts.tp_adaptive_model import improvement, predict
from scripts.turnover_days import score

Row = dict[str, Any]
BASES = {"A": (18, 2, 5, 60, 30), "B": (16, 5, 7, 50, 30)}
KNOBS = ("top_down", "top_up", "venue_down", "venue_up")
TRIGGERS = ("any_departure", "confirmed_at_departure", "first_confirmed_outside")
SEED = 20261213


def case(family: str, knob: str = "center", trigger: str = "ordinary") -> Row:
    require(knob in ("center", *KNOBS) and trigger in ("ordinary", *TRIGGERS), "unknown trial")
    k, step, tp, depth, age = BASES[family]
    k += (knob == "top_up") - (knob == "top_down")
    venue = 4 + (knob == "venue_up") - (knob == "venue_down")
    row = configuration((k, step, tp, depth, age), venue, int(trigger != "ordinary"), 120)
    if trigger != "ordinary":
        row["rank_exit_v1"]["trigger"] = trigger
        if trigger != "any_departure":
            row["id"] += "-" + trigger.replace("_", "-")
    return row


def screen() -> list[Row]:
    return [
        c
        for family in BASES
        for c in (
            case(family),
            *(case(family, k) for k in KNOBS),
            *(case(family, trigger=t) for t in TRIGGERS),
        )
    ]


def choose(training: Row) -> Row:
    """This API accepts only the first twelve dated months. Both orders share every draw."""
    require(set(training) == {c["id"] for c in screen()}, "unexpected first-stage roster")
    months = [f"{2024 + (10 + i) // 12}-{(10 + i) % 12 + 1:02}" for i in range(12)]
    for paths in training.values():
        require(
            set(paths) == {"ohlc", "olhc"}
            and all([r["month"] for r in path] == months for path in paths.values()),
            "design requires November 2024 through October 2025 only",
        )
    ids, x, families = [], [], []
    for f in BASES:
        for k in ("center", *KNOBS):
            for t in ("ordinary", *TRIGGERS):
                c = case(f, k, t)
                ids.append(c["id"])
                x.append(
                    [
                        (k == "top_up") - (k == "top_down"),
                        (k == "venue_up") - (k == "venue_down"),
                        *(int(t == policy) for policy in TRIGGERS),
                    ]
                )
                families.append(f)
    labels, idx, y, ok, latent, p, length = predict(
        training,
        12,
        SEED,
        2048,
        design=(ids, np.asarray(x, dtype=float)),
        families=np.asarray(families),
        holding_only=True,
    )
    robust = y.min(axis=1)
    selected, evidence, coverage_fallback = {}, {}, {}
    for family in BASES:
        mask = np.asarray([families[i] == family for i in idx]) & ok
        require(bool(mask.any()), "no fully covered training control for this family")
        front = robust[mask]
        ref = front.min(axis=0) - np.maximum(np.ptp(front, axis=0) * 0.1, 0.25)
        gain = improvement(latent.min(axis=2), front, ref).mean(axis=0) * p
        pool = []
        for knob in KNOBS:
            cid = case(family, knob)["id"]
            s = score(training[cid], 0, 12)
            share = sell_share(s)
            eligible = bool(ok[labels.index(cid)]) and share is not None
            forecast = float(
                np.mean([gain[ids.index(case(family, knob, t)["id"])] for t in TRIGGERS])
            )
            evidence[cid] = dict(
                eligible=eligible,
                active_venue_months=s["active"],
                possible_venue_months=s["possible"],
                paired_expected_gain=forecast,
                sell_day_fraction=str(share),
                holding_days=s["days"],
            )
            require(share is not None and s["days"] is not None, "missing observed training data")
            pool.append((-s["active"], -forecast, -(share or F(0)), F(s["days"]), cid, knob))
        winner = min(pool)
        selected[family] = winner[-1]
        coverage_fallback[family] = not evidence[winner[-2]]["eligible"]
    cases = [case(f, selected[f], t) for f in BASES for t in TRIGGERS]
    return dict(
        seed=SEED,
        draws=2048,
        train_months=months,
        length_scale=length,
        selected=selected,
        training_coverage_fallback=coverage_fallback,
        candidates=evidence,
        cases=cases,
        method="paired hierarchical Matern-5/2 GP, robust EHVI for RP and negative holding",
    )
