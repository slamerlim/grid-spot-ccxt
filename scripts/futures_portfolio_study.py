"""Select and replay fixed-funded futures policies on one sealed seven-venue panel."""

from __future__ import annotations

import argparse
import itertools
import json
import subprocess
import time
from collections import defaultdict
from dataclasses import asdict, dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from scripts import futures_discovery as discovery
from scripts.futures_discovery_model import (
    Candidate,
    Observation,
    diagnostics_readiness,
    rank_candidates,
)
from scripts.futures_portfolio_panel import (
    Panel,
    Sleeve,
    load_panel,
    portfolio_months,
    slice_dataset,
)

PATHS = tuple(
    itertools.product(("OHLC", "OLHC"), ("mark_funding_before_trade", "trade_before_mark_funding"))
)
SIDES = ("long", "short")
TPS = ((1, 0), (2, 0), (2, 3), (2, 7))


@dataclass(frozen=True)
class Policy(discovery.Policy):
    stop_additions_age_days: int = 0

    @property
    def id(self) -> str:
        return f"{super().id}-b{self.stop_additions_age_days}"

    def knobs(self, side: str) -> tuple[int, ...]:
        return (*super().knobs(side), self.stop_additions_age_days)


def policy(step: int, cap: int, tp: int, age: int, stop: int = 0) -> Policy:
    return Policy(step, tp, 20, cap, age, 1 if age else tp, "basic", 1, stop)


SEEDS = (
    policy(6, 4, 1, 0),
    policy(6, 4, 2, 7, 7),
    policy(6, 4, 2, 3),
    *(
        policy(6, 4, tp, age, stop)
        for tp, age in TPS
        for stop in (0, 7)
        if (tp, age, stop) not in {(1, 0, 0), (2, 7, 7), (2, 3, 0)}
    ),
    policy(6, 2, 1, 0),
    policy(6, 2, 2, 7),
    policy(2, 4, 2, 7),
    policy(4, 4, 2, 7),
)
SPACE = tuple(
    policy(step, cap, tp, age, stop)
    for step, cap, (tp, age), stop in itertools.product((2, 4, 6, 8), (2, 4), TPS, (0, 7))
)


def batch(
    binary: Path,
    sleeve: Sleeve,
    manifest: Path,
    start_ms: int,
    output: Path,
    policies: list[Policy],
    *,
    schedule: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], float]:
    output.mkdir()
    plan = output / "plan.json"
    result = output / "result.json"
    payload: dict[str, Any] = {
        "schema": discovery.PLAN_SCHEMA,
        "configurations": [p.wire() for p in policies],
        "initial_collateral": sleeve.capital_at(start_ms),
        "include_legacy_baseline": False,
    }
    if schedule is not None:
        payload["schedule"] = schedule
    discovery.write_new(plan, payload)
    data_id = discovery.digest(manifest)
    plan_id = discovery.digest(plan)
    began = time.monotonic()
    with result.open("x") as stream, (output / "stderr.log").open("x") as errors:
        child = subprocess.run(
            [str(binary), str(manifest), str(plan)], stdout=stream, stderr=errors, check=False
        )
    seconds = time.monotonic() - began
    if child.returncode:
        raise ValueError(f"futures child failed, see {output / 'stderr.log'}")
    report = json.loads(result.read_text())
    expected_ids = ["scheduled"] if schedule is not None else [p.id for p in policies]
    expected = {
        (name, side, *path) for name, side, path in itertools.product(expected_ids, SIDES, PATHS)
    }
    actual = {
        (r["config_id"], r["side"], r["trade_path"], r["precedence"]) for r in report["scenarios"]
    }
    if (
        report["schema"] != discovery.RESULT_SCHEMA
        or report["manifest_sha256"] != data_id
        or report["plan_sha256"] != plan_id
        or discovery.digest(manifest) != data_id
        or discovery.digest(plan) != plan_id
        or actual != expected
        or len(report["scenarios"]) != len(expected)
        or report["venue"] != sleeve.venue
        or report["symbol"] != sleeve.symbol
        or any(
            Fraction(r["initial_collateral"]) != Fraction(payload["initial_collateral"])
            for r in report["scenarios"]
        )
    ):
        raise ValueError(
            f"futures child returned a different data, plan, or scenario identity: {output}"
        )
    discovery.write_new(
        output / "receipt.json",
        {
            "dataset": str(manifest),
            "manifest_sha256": data_id,
            "plan_sha256": plan_id,
            "result_sha256": discovery.digest(result),
            "elapsed_seconds": seconds,
        },
    )
    return report, seconds


def model_observations(
    reports: dict[str, dict[str, Any]],
    panel: Panel,
    candidates: dict[str, Candidate],
) -> list[Observation]:
    rows = discovery.robust_months(list(reports.values()))
    # Apply FX to both NAV endpoints. For positive opening NAV this is monotonic
    # in the local-currency return, so the worst execution path is preserved.
    sleeves = {sleeve.venue: sleeve for sleeve in panel.sleeves}
    result = []
    for row in rows:
        sleeve = sleeves[row["venue"]]
        if row["net_return_lower"] is None:
            continue
        fx_ratio = sleeve.fx_at(row["end_ms"]) / sleeve.fx_at(row["start_ms"])
        net = (1 + Fraction(row["net_return_lower"])) * fx_ratio - 1
        result.append(
            Observation(
                candidates[row["candidate"]],
                row["venue"],
                row["instrument"],
                discovery.month_key(row["start_ms"]),
                float(net),
                row["held_ms_upper"] / row["covered_ms"],
                row["tp_lower"],
                row["covered_ms"] // 60_000,
                row["liquidations_upper"],
            )
        )
    return result


def summaries(rows: list[dict[str, Any]], boundaries: tuple[int, ...]) -> list[dict[str, Any]]:
    """Summarize identical complete UTC windows, retaining coherent path returns."""
    by_candidate: dict[str, list[dict[str, Any]]] = defaultdict(list)
    wanted = set(zip(boundaries, boundaries[1:], strict=False))
    for row in rows:
        if (row["start_ms"], row["end_ms"]) in wanted:
            by_candidate[row["candidate"]].append(row)
    ranks = []
    for candidate, cells in sorted(by_candidate.items()):
        seen = {(r["start_ms"], r["end_ms"], r["trade_path"], r["precedence"]) for r in cells}
        expected = {(start, end, *path) for (start, end), path in itertools.product(wanted, PATHS)}
        if seen != expected or len(cells) != len(expected):
            raise ValueError(f"incomplete or duplicate portfolio months for {candidate}")
        venues = set(cells[0]["venues"])
        if any(set(row["venues"]) != venues for row in cells):
            raise ValueError("portfolio monthly venue set changed")
        venue_months = {
            venue: {
                start: min(r["venues"][venue]["tp_fills"] for r in cells if r["start_ms"] == start)
                for start, _ in wanted
            }
            for venue in sorted(venues)
        }
        by_path = [
            [r for r in cells if (r["trade_path"], r["precedence"]) == path] for path in PATHS
        ]
        net = [
            sum((Fraction(r["net_return"]) for r in path), Fraction()) / len(wanted)
            for path in by_path
            if all(r["net_return"] is not None for r in path)
        ]
        holding = max(
            Fraction(
                sum(v["held_ms"] for r in path for v in r["venues"].values()),
                sum(v["covered_ms"] for r in path for v in r["venues"].values()),
            )
            for path in by_path
        )
        qualifying = sum(all(n > 0 for n in table.values()) for table in venue_months.values())
        ranks.append(
            {
                "candidate": candidate,
                "venues_qualifying": qualifying,
                "venues_covered": len(venues),
                "passes_monthly_activity": qualifying == len(venues),
                "venue_months_with_close": sum(
                    n > 0 for table in venue_months.values() for n in table.values()
                ),
                "venue_months_with_close_by_venue": {
                    v: sum(n > 0 for n in table.values()) for v, table in venue_months.items()
                },
                "max_held_fraction": str(holding),
                "mean_monthly_nav_return_lower": str(min(net)) if len(net) == len(PATHS) else None,
                "liquidations_upper": max(
                    sum(v["liquidations"] for r in path for v in r["venues"].values())
                    for path in by_path
                ),
            }
        )
    return sorted(
        ranks,
        key=lambda r: (
            r["liquidations_upper"] > 0,
            r["mean_monthly_nav_return_lower"] is None,
            -r["venues_qualifying"],
            -r["venue_months_with_close"],
            Fraction(r["max_held_fraction"]),
            -Fraction(r["mean_monthly_nav_return_lower"] or 0),
            r["candidate"],
        ),
    )


def choose_schedule(
    rows: list[dict[str, Any]],
    boundaries: tuple[int, ...],
    training_months: int,
    side: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    schedule = []
    decisions = []
    for cutoff in range(training_months, len(boundaries) - 1):
        # Exact prefix only. Never rank a result whose end is after the decision.
        leading = summaries(
            [r for r in rows if r["candidate"].endswith(f":{side}")], boundaries[: cutoff + 1]
        )
        winner = next(
            (
                r
                for r in leading
                if r["passes_monthly_activity"]
                and not r["liquidations_upper"]
                and r["mean_monthly_nav_return_lower"] is not None
            ),
            None,
        )
        selected = winner["candidate"].rsplit(":", 1)[0] if winner else "cash"
        schedule.append({"start_ms": boundaries[cutoff], "config_id": selected})
        decisions.append(
            {
                "decision_at_ms": boundaries[cutoff],
                "selected": selected,
                "training_ranking": leading,
            }
        )
    return schedule, decisions


def holding_receipts(reports: dict[str, dict[str, Any]], side: str) -> list[dict[str, Any]]:
    rows = []
    for venue, report in sorted(reports.items()):
        for scenario in report["scenarios"]:
            if scenario["side"] != side:
                continue
            episodes = scenario["closed_episodes"]
            rows.append(
                {
                    "venue": venue,
                    "instrument": report["symbol"],
                    "side": side,
                    "trade_path": scenario["trade_path"],
                    "precedence": scenario["precedence"],
                    "completed_tp_cycles": scenario["tp_fills"],
                    "closed_episodes_including_liquidation": episodes,
                    "mean_closed_hold_ms": (
                        str(Fraction(scenario["closed_hold_ms_sum"], episodes))
                        if episodes
                        else None
                    ),
                    "max_closed_hold_ms": scenario["closed_hold_ms_max"],
                    "unfinished_hold_ms_at_end": scenario["open_hold_ms"],
                }
            )
    return rows


def run(binary: Path, source: Path, output: Path) -> dict[str, Any]:
    binary, output = binary.resolve(), output.resolve()
    if not output.is_relative_to(discovery.RUN_ROOT) or output == discovery.RUN_ROOT:
        raise ValueError("use a new research output directory under /opt/grid-runs")
    if not binary.is_file():
        raise ValueError("standalone futures binary unavailable")
    # Resolve the entire sealed 7-venue panel before the first strategy run.
    manifest_id = discovery.digest(source)
    panel = load_panel(source)
    identity = discovery.digest(binary)
    bounds = panel.boundaries
    training = 12 if len(bounds) == 37 else 6
    output.mkdir()
    discovery.write_new(
        output / "study.json",
        {
            "source": str(source.resolve()),
            "source_sha256": manifest_id,
            "binary_sha256": identity,
            "boundaries_ms": bounds,
            "training_months": training,
            "seed_policies": [asdict(p) for p in SEEDS],
            "space": [p.wire() for p in SPACE],
            "planned_seconds": discovery.FIVE_HOURS,
            "planning_ceiling_seconds": discovery.TWELVE_HOURS,
            "pbo_dsr_screen": "24 aligned months and sufficient distinct returns",
        },
    )
    training_tapes = {}
    oos_tapes = {}
    full_tapes = {}
    (output / "tapes").mkdir()
    for sleeve in panel.sleeves:
        location = output / "tapes" / sleeve.venue
        location.mkdir()
        training_tapes[sleeve.venue] = slice_dataset(
            sleeve, bounds[0], bounds[training], location / "training"
        )
        full_tapes[sleeve.venue] = slice_dataset(sleeve, bounds[0], bounds[-1], location / "panel")
        oos_tapes[sleeve.venue] = slice_dataset(
            sleeve, bounds[training], bounds[-1], location / "held-out"
        )

    def matrix(
        label: str,
        tapes: dict[str, Path],
        selected: list[Policy],
        start_ms: int,
        schedule: list[dict[str, Any]] | None = None,
    ) -> tuple[dict[str, dict[str, Any]], float]:
        destination = output / label
        destination.mkdir()
        reports = {}
        elapsed = 0.0
        for sleeve in panel.sleeves:
            report, seconds = batch(
                binary,
                sleeve,
                tapes[sleeve.venue],
                start_ms,
                destination / sleeve.venue,
                selected,
                schedule=schedule,
            )
            reports[sleeve.venue] = report
            elapsed += seconds
        return reports, elapsed

    selected = list(SEEDS[:3])
    train_reports, calibration = matrix("calibration", training_tapes, selected, bounds[0])
    per_training = max(calibration / len(selected), 1.0)
    full_multiplier = (bounds[-1] - bounds[0]) / (bounds[training] - bounds[0])
    per_candidate = 4 * per_training * (1 + full_multiplier)
    overhead = 8 * per_training * (full_multiplier - 1)
    cap = min(discovery.MAX_CONFIGS, int((discovery.FIVE_HOURS - overhead) // per_candidate))
    mandatory = len(SEEDS) - 2
    cap = max(mandatory, cap)
    estimate = cap * per_candidate + overhead
    discovery.write_new(
        output / "budget.json",
        {
            "calibration_seconds": calibration,
            "candidate_cap": cap,
            "estimate_seconds": estimate,
            "includes_adaptive_training_full_panel_and_two_continuous_replays": True,
        },
    )
    if estimate > discovery.TWELVE_HOURS:
        value = {"status": "calibration_exceeds_planning_ceiling", "estimate_seconds": estimate}
        discovery.write_new(output / "summary.json", value)
        return value
    seeds = list(SEEDS[3:cap])
    more, _ = matrix("fixed-controls", training_tapes, seeds, bounds[0])
    selected.extend(seeds)
    for venue, report in more.items():
        train_reports[venue]["scenarios"].extend(report["scenarios"])
    pool = {p.id: p for p in SPACE}
    candidates = {
        f"{p.id}:{side}": Candidate(f"{p.id}:{side}", p.knobs(side))
        for p in SPACE
        for side in SIDES
    }
    for stage in (1, 2):
        size = (cap - len(selected) + (2 - stage)) // (3 - stage)
        if not size:
            continue
        acquisition = rank_candidates(
            model_observations(train_reports, panel, candidates),
            list(candidates.values()),
            batch_size=size * 2,
            seed=stage,
        )
        discovery.write_new(output / f"acquisition-{stage}.json", acquisition)
        next_policies: dict[str, Policy] = {}
        for suggestion in acquisition["suggestions"]:
            key = suggestion["key"].rsplit(":", 1)[0]
            if pool[key] not in selected:
                next_policies[key] = pool[key]
            if len(next_policies) == size:
                break
        if next_policies:
            more, _ = matrix(
                f"adaptive-{stage}", training_tapes, list(next_policies.values()), bounds[0]
            )
            selected.extend(next_policies.values())
            for venue, report in more.items():
                train_reports[venue]["scenarios"].extend(report["scenarios"])
    discovery.write_new(output / "selected-policies.json", [p.wire() for p in selected])
    histories, _ = matrix("static-coherent-paths", full_tapes, selected, bounds[0])
    months = portfolio_months(histories, panel)
    discovery.write_new(output / "static-portfolio-months.json", months)
    ranks = summaries(months, bounds)
    discovery.write_new(output / "all-ranked-configurations.json", ranks)
    statistics = {}
    for trade_path, precedence in PATHS:
        returns: dict[str, dict[str, float]] = defaultdict(dict)
        for row in months:
            if (row["trade_path"], row["precedence"]) == (trade_path, precedence) and row[
                "net_return"
            ] is not None:
                returns[row["candidate"]][discovery.month_key(row["start_ms"])] = float(
                    Fraction(row["net_return"])
                )
        statistics[f"{trade_path}:{precedence}"] = diagnostics_readiness(returns)
    forward = {}
    venue_rows: list[dict[str, Any]] = []
    holding: list[dict[str, Any]] = []
    for side in SIDES:
        schedule, decisions = choose_schedule(months, bounds, training, side)
        discovery.write_new(output / f"walk-forward-{side}-decisions.json", decisions)
        ids = {row["config_id"] for row in schedule}
        results, _ = matrix(
            f"walk-forward-{side}",
            oos_tapes,
            [p for p in selected if p.id in ids],
            bounds[training],
            schedule,
        )
        holding.extend(holding_receipts(results, side))
        for report in results.values():
            report["scenarios"] = [r for r in report["scenarios"] if r["side"] == side]
        realized = portfolio_months(results, panel)
        discovery.write_new(output / f"walk-forward-{side}-months.json", realized)
        summary = summaries(realized, bounds[training:])[0]
        value = summary["mean_monthly_nav_return_lower"]
        forward[side] = {
            **summary,
            "held_out_months": len(schedule),
            "meets_portfolio_criteria": len(schedule) == 24
            and value is not None
            and Fraction(value) >= discovery.TARGET
            and summary["passes_monthly_activity"]
            and not summary["liquidations_upper"],
            "two_year_target": (
                "insufficient_held_out_months"
                if len(schedule) < 24
                else "reached"
                if value is not None and Fraction(value) >= discovery.TARGET
                else "unavailable"
                if value is None
                else "below_target"
            ),
        }
        for row in realized:
            venue_rows.extend(
                {
                    "side": side,
                    "start_ms": row["start_ms"],
                    "end_ms": row["end_ms"],
                    "trade_path": row["trade_path"],
                    "precedence": row["precedence"],
                    "venue": venue,
                    **measures,
                }
                for venue, measures in row["venues"].items()
            )
    discovery.csv_rows(output / "walk-forward-activity-by-venue.csv", venue_rows)
    discovery.csv_rows(output / "walk-forward-holding-by-venue.csv", holding)
    if discovery.digest(binary) != identity or discovery.digest(source) != manifest_id:
        raise ValueError("sealed executable or seven-venue manifest changed during the study")
    result = {
        "status": "research_complete",
        "configurations": len(selected),
        "venues": 7,
        "walk_forward": forward,
        "pbo_dsr_by_execution_path": statistics,
    }
    discovery.write_new(output / "summary.json", result)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--panel", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(run(args.binary, args.panel, args.output), indent=2))
    except (OSError, KeyError, ValueError) as exc:
        parser.exit(2, f"futures portfolio study: {exc}\n")


if __name__ == "__main__":
    main()
