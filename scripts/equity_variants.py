"""Matched, single-strategy variations of the two funded Equity controls."""

from collections import defaultdict
from fractions import Fraction
from typing import Any

Row = dict[str, Any]
PERIODS = ("24-ohlc", "24-olhc", "12-ohlc", "12-olhc")
PROFILES = ("P12", "Q10")
GRID_WEIGHTS = ("fixed", "raw", "sqrt")
# Apart from the grid step, change at most one TP from the 8 / 5 / 10 control.
TAKES = {
    "base": {},
    "coin10": {"tp_pct": "10.0"},
    "venue3": {"exchange_tp_pct": "3.0"},
    "global5": {"global_tp_pct": "5.0"},
    "global2": {"global_tp_pct": "2.0"},
}


def batches() -> dict[str, tuple[int, int, str]]:
    """30 packets of ten. The existing k120–200 step-4 controls are already verified."""
    jobs = {}
    for tp in TAKES:
        for step in (4, 3, 2):
            for first in (120, 220):
                if (tp, step, first) == ("base", 4, 120):
                    continue
                jobs[f"step{step}-{tp}-k{first}"] = (step, first, tp)
        if tp == "base":
            jobs["step5-base-k220"] = (5, 220, tp)
    return jobs


def configurations(origins: dict[str, Row], job: tuple[int, int, str]) -> list[Row]:
    step, first, tp = job
    return [
        dict(
            origins[profile],
            id=f"{profile}-k{k}-step{step}-{tp}",
            step_pct=f"{step}.0",
            portfolio_selection_v1=dict(origins[profile]["portfolio_selection_v1"], top_k=k),
            **TAKES[tp],
        )
        for profile in PROFILES
        for k in range(first, first + 100, 20)
    ]


def grid_weight_variants(control: Row) -> list[Row]:
    """Keep the control step as plan metadata. Adaptive grids set their own step per cycle."""
    policy = control["portfolio_selection_v1"]
    if policy["weight"] != "fixed" or not control.get("prepost_full_grid_v1"):
        raise ValueError("Expected a fixed full-grid control")
    return [
        dict(
            control,
            id=f"{control['id']}-{weight}",
            portfolio_selection_v1=dict(policy, weight=weight),
        )
        for weight in GRID_WEIGHTS
    ]


def ranking(rows: list[Row]) -> list[Row]:
    """Rank exact four-scenario minima on initial capital, keeping each criterion separate."""
    groups: dict[str, dict[str, Row]] = defaultdict(dict)
    for r in rows:
        group = groups[r["config_id"]]
        if r["period"] not in PERIODS or r["period"] in group:
            raise ValueError("Duplicate or unknown Equity scenario")
        group[r["period"]] = r
    scores: list[Row] = []
    for cid, cases in groups.items():
        if len(cases) != len(PERIODS):
            continue
        score: Row = {
            "config_id": cid,
            "full_coverage": all(r["full_coverage"] for r in cases.values()),
        }
        for key in ("total_pnl", "realized_pnl", "realized_profit"):
            field = f"monthly_{key}_pct_of_initial_capital"
            rates = {p: Fraction(r[field]) for p, r in cases.items()}
            score[key + "_pct"] = {p: str(rates[p]) for p in PERIODS}
            score["min_" + key + "_pct"] = str(min(rates.values()))
        score["target_met"] = Fraction(score["min_total_pnl_pct"]) >= 10
        for key in ("max_drawdown", "holding_days"):
            score["worst_" + key] = str(max(Fraction(r[key]) for r in cases.values()))
        scores.append(score)

    def risk(s: Row) -> tuple[Fraction, Fraction]:
        return Fraction(s["worst_max_drawdown"]), Fraction(s["worst_holding_days"])

    for metric in ("total_pnl", "realized_pnl", "realized_profit"):
        field = "min_" + metric + "_pct"
        ordered = sorted(scores, key=lambda s: (-Fraction(s[field]), *risk(s), s["config_id"]))
        for i, s in enumerate(ordered, 1):
            s["rank_" + metric] = i
    eligible = [s for s in scores if s["full_coverage"] and s["target_met"]]
    for i, s in enumerate(sorted(eligible, key=lambda s: (risk(s), s["config_id"])), 1):
        s["rank_stability_at_target"] = i
    for i, s in enumerate(sorted(eligible, key=lambda s: s["rank_realized_pnl"]), 1):
        s["rank_realized_pnl_at_target"] = i
    return sorted(scores, key=lambda s: s["rank_total_pnl"])
