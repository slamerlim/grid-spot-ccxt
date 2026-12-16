"""Compare futures Grid settings on the existing sealed research tapes."""

from __future__ import annotations

import argparse
import csv
import hashlib
import itertools
import json
import math
import os
import subprocess
import time
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

RUN_ROOT = Path("/opt/grid-runs")
LONG_TAPE = RUN_ROOT / "gate-futures-complete-prefix-20261216-01/dataset.json"
PILOT_ROOT = RUN_ROOT / "futures-public-gate-okx-20261216-sample02/normalized"
PILOTS = tuple(
    PILOT_ROOT / name / "dataset.json"
    for name in (
        "gate-BTC",
        "gate-ETH",
        "okx-BTC",
        "okx-ETH",
    )
)
PLAN_SCHEMA = "grid-futures-discovery-plan-v1"
RESULT_SCHEMA = "grid-futures-discovery-v1"
FIVE_HOURS = 5 * 3600
TWELVE_HOURS = 12 * 3600
MAX_CONFIGS = 24
TARGET = Fraction(1, 10)


def month_key(timestamp_ms: int) -> str:
    return datetime.fromtimestamp(timestamp_ms // 1000, tz=UTC).strftime("%Y-%m")


@dataclass(frozen=True)
class Policy:
    step_pct: int
    tp_pct: int
    depth_pct: int
    max_entries: int
    age_days: int
    aged_tp_pct: int
    profile: str
    leverage: int

    @property
    def id(self) -> str:
        return (
            f"s{self.step_pct}-t{self.tp_pct}-d{self.depth_pct}-m{self.max_entries}"
            f"-a{self.age_days}-r{self.aged_tp_pct}-{self.profile}-l{self.leverage}"
        )

    def knobs(self, side: str) -> tuple[int, ...]:
        return (
            self.step_pct,
            self.tp_pct,
            self.depth_pct,
            self.max_entries,
            self.age_days,
            self.aged_tp_pct,
            int(self.profile == "full"),
            self.leverage,
            int(side == "short"),
        )

    def wire(self) -> dict[str, Any]:
        return {"id": self.id, **asdict(self)}


# Integer experimental designs. Include paired age/no-age and exposure controls.
SEEDS = (
    Policy(2, 2, 20, 3, 0, 2, "basic", 1),
    Policy(2, 2, 20, 3, 7, 1, "basic", 1),
    Policy(10, 3, 50, 8, 0, 3, "full", 1),
    Policy(4, 2, 20, 3, 0, 2, "basic", 1),
    Policy(4, 2, 20, 3, 7, 1, "basic", 1),
    Policy(4, 4, 30, 4, 14, 2, "basic", 1),
    Policy(6, 2, 30, 4, 7, 1, "basic", 1),
    Policy(6, 4, 30, 4, 0, 4, "full", 1),
    Policy(2, 1, 20, 2, 0, 1, "basic", 1),
    Policy(2, 2, 20, 3, 7, 1, "basic", 3),
    Policy(10, 3, 50, 8, 0, 3, "basic", 1),
    Policy(4, 4, 30, 4, 14, 2, "basic", 3),
)


def universe() -> list[Policy]:
    policies = set(SEEDS)
    for step, tp, depth, entries, profile in itertools.product(
        (2, 4, 6, 10), (1, 2, 3, 4), (20, 30), (2, 4), ("basic", "full")
    ):
        policies.add(Policy(step, tp, depth, entries, 0, tp, profile, 1))
        if tp > 1:
            for age in (7, 14):
                policies.add(Policy(step, tp, depth, entries, age, max(1, tp // 2), profile, 1))
    return sorted(policies, key=lambda candidate: candidate.id)


def digest(path: Path) -> str:
    with path.open("rb") as reader:
        return hashlib.file_digest(reader, "sha256").hexdigest()


def write_new(path: Path, payload: Any) -> None:
    with path.open("x") as output:
        json.dump(payload, output, indent=2, sort_keys=True, allow_nan=False)
        output.write("\n")


def csv_rows(path: Path, rows: list[dict[str, Any]]) -> None:
    with path.open("x", newline="") as output:
        if rows:
            writer = csv.DictWriter(output, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)


def replay(
    binary: Path, dataset: Path, directory: Path, policies: list[Policy], *, baseline: bool = False
) -> tuple[dict[str, Any], float]:
    directory.mkdir()
    plan = directory / "plan.json"
    result_path = directory / "result.json"
    write_new(
        plan,
        {
            "schema": PLAN_SCHEMA,
            "configurations": [p.wire() for p in policies],
            "include_legacy_baseline": baseline,
        },
    )
    manifest_sha = digest(dataset)
    started = time.monotonic()
    with result_path.open("x") as result, (directory / "stderr.log").open("x") as errors:
        child = subprocess.run(
            [str(binary), str(dataset), str(plan)], stdout=result, stderr=errors, check=False
        )
    elapsed = time.monotonic() - started
    if child.returncode:
        raise ValueError(f"futures replay failed in {directory}; see stderr.log")
    report = json.loads(result_path.read_text())
    ids = [p.id for p in policies] + (["legacy-basic-1x", "legacy-full-1x"] if baseline else [])
    expected = set(
        itertools.product(
            ids,
            ("long", "short"),
            ("OHLC", "OLHC"),
            ("mark_funding_before_trade", "trade_before_mark_funding"),
        )
    )
    scenarios = report["scenarios"]
    actual = {(r["config_id"], r["side"], r["trade_path"], r["precedence"]) for r in scenarios}
    if (
        report.get("schema") != RESULT_SCHEMA
        or report.get("manifest_sha256") != manifest_sha
        or report.get("plan_sha256") != digest(plan)
        or digest(dataset) != manifest_sha
        or len(scenarios) != len(expected)
        or actual != expected
    ):
        raise ValueError(f"futures result identity, coverage or matrix mismatch in {directory}")
    write_new(
        directory / "receipt.json",
        {
            "dataset": str(dataset),
            "dataset_sha256": manifest_sha,
            "plan_sha256": digest(plan),
            "result_sha256": digest(result_path),
            "elapsed_seconds": elapsed,
            "scenarios": len(actual),
        },
    )
    return report, elapsed


def robust_months(reports: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str, str, int, int], list[dict[str, Any]]] = defaultdict(list)
    for report in reports:
        for scenario in report["scenarios"]:
            for month in scenario["monthly"]:
                if not month["complete"]:
                    continue
                key = (
                    f"{scenario['config_id']}:{scenario['side']}",
                    report["venue"],
                    report["symbol"],
                    month["start_ms"],
                    month["end_ms"],
                )
                groups[key].append(month)
    rows = []
    for (key, venue, symbol, start, end), paths in sorted(groups.items()):
        if len(paths) != 4:
            raise ValueError("month does not have exactly four execution paths")
        eq = [Fraction(path["opening_equity"]) for path in paths]
        returns = [
            (Fraction(path["ending_equity"]) - opening) / opening
            for path, opening in zip(paths, eq, strict=True)
            if opening > 0
        ]
        rows.append(
            {
                "candidate": key,
                "venue": venue,
                "instrument": symbol,
                "start_ms": start,
                "end_ms": end,
                "covered_ms": end - start,
                "net_return_lower": str(min(returns)) if len(returns) == 4 else None,
                "held_ms_upper": max(path["held_ms"] for path in paths),
                "entries_lower": min(path["entry_fills"] for path in paths),
                "tp_lower": min(path["tp_fills"] for path in paths),
                "liquidations_upper": max(path["liquidations"] for path in paths),
            }
        )
    return rows


def score(rows: list[dict[str, Any]]) -> dict[str, Any]:
    venues = {r["venue"] for r in rows}
    active = {r["venue"] for r in rows if r["entries_lower"] + r["tp_lower"] > 0}
    closures: dict[tuple[str, int], int] = defaultdict(int)
    for row in rows:
        closures[(row["venue"], row["start_ms"])] += row["tp_lower"]
    qualifying = venues - {venue for (venue, _), count in closures.items() if count == 0}
    net = [Fraction(r["net_return_lower"]) for r in rows if r["net_return_lower"] is not None]
    avg = sum(net, Fraction()) / len(rows) if len(net) == len(rows) else None
    return {
        "venues_covered": len(venues),
        "venues_active": len(active),
        "venues_qualifying": len(qualifying),
        "covered_venue_months": len(closures),
        "venue_months_with_close": sum(count > 0 for count in closures.values()),
        "passes_monthly_activity": bool(venues) and qualifying == venues,
        "active_market_months": sum(r["entries_lower"] + r["tp_lower"] > 0 for r in rows),
        "covered_market_months": len(rows),
        "entries": sum(r["entries_lower"] for r in rows),
        "tp": sum(r["tp_lower"] for r in rows),
        "held_fraction_upper": str(
            Fraction(sum(r["held_ms_upper"] for r in rows), sum(r["covered_ms"] for r in rows))
        ),
        "mean_monthly_return_lower": str(avg) if avg is not None else None,
        "liquidations_upper": sum(r["liquidations_upper"] for r in rows),
    }


def ranked(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    candidates: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        candidates[row["candidate"]].append(row)
    rankings = [{"candidate": key, **score(items)} for key, items in candidates.items()]

    def order(item: dict[str, Any]) -> tuple[Any, ...]:
        avg = item["mean_monthly_return_lower"]
        return (
            item["liquidations_upper"] > 0,
            avg is None,
            not item["passes_monthly_activity"],
            -item["venues_qualifying"],
            -item["venue_months_with_close"],
            Fraction(item["held_fraction_upper"]),
            -Fraction(avg or 0),
            item["candidate"],
        )

    return sorted(rankings, key=order)


def walk_forward(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    months = sorted({r["start_ms"] for r in rows})
    folds = []
    for test in months[2:]:
        train = [r for r in rows if r["end_ms"] <= test]
        leaders = ranked(train)
        winner = next(
            (
                x
                for x in leaders
                if x["passes_monthly_activity"]
                and not x["liquidations_upper"]
                and x["tp"] > 0
                and x["mean_monthly_return_lower"] is not None
            ),
            None,
        )
        if not winner:
            folds.append({"test_start_ms": test, "status": "no_eligible_training_candidate"})
            continue
        held_out = [
            r for r in rows if r["start_ms"] == test and r["candidate"] == winner["candidate"]
        ]
        folds.append(
            {
                "test_start_ms": test,
                "candidate": winner["candidate"],
                "training": winner,
                "test": score(held_out) if held_out else None,
            }
        )
    return folds


def recent_activity(report: dict[str, Any], keys: set[str]) -> list[dict[str, Any]]:
    rows = []
    for r in report["scenarios"]:
        key = f"{r['config_id']}:{r['side']}"
        if key not in keys:
            continue
        rows.append(
            {
                "candidate": key,
                "venue": report["venue"],
                "instrument": report["symbol"],
                "trade_path": r["trade_path"],
                "precedence": r["precedence"],
                "covered_minutes": report["records"],
                "entries": r["entry_fills"],
                "tp_fills": r["tp_fills"],
                "liquidations": r["liquidations"],
                "held_ms": r["held_ms"],
                "open_hold_ms": r["open_hold_ms"],
            }
        )
    return rows


def venue_activity(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize within a venue using simultaneous covered contract-minutes."""
    by_policy: dict[tuple[str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        by_policy[(row["candidate"], row["venue"], row["trade_path"], row["precedence"])].append(
            row
        )
    output = []
    for (candidate, venue, path, order), cells in sorted(by_policy.items()):
        minutes = sum(row["covered_minutes"] for row in cells)
        entries, tp = sum(row["entries"] for row in cells), sum(row["tp_fills"] for row in cells)
        output.append(
            {
                "candidate": candidate,
                "venue": venue,
                "trade_path": path,
                "precedence": order,
                "contracts": len(cells),
                "covered_contract_minutes": minutes,
                "entries": entries,
                "tp_fills": tp,
                "fills_per_covered_contract_day": str(Fraction((entries + tp) * 1440, minutes)),
            }
        )
    return output


def coherent_returns(reports: list[dict[str, Any]]) -> dict[str, dict[str, dict[str, float]]]:
    """Keep each execution path's chronological NAV series intact for diagnostics."""
    paths: dict[str, dict[str, dict[str, float]]] = defaultdict(dict)
    for report in reports:
        for row in report["scenarios"]:
            path = f"{row['trade_path']}:{row['precedence']}"
            candidate = f"{row['config_id']}:{row['side']}"
            values = paths[path].setdefault(candidate, {})
            for month in row["monthly"]:
                opening = Fraction(month["opening_equity"])
                if month["complete"] and opening > 0:
                    values[month_key(month["start_ms"])] = float(
                        (Fraction(month["ending_equity"]) - opening) / opening
                    )
    return paths


def run(binary: Path, output: Path) -> dict[str, Any]:
    from scripts.futures_discovery_model import (
        Candidate,
        Observation,
        diagnostics_readiness,
        rank_candidates,
    )

    binary, output = binary.resolve(), output.resolve()
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise ValueError("futures-only research executable unavailable")
    if not output.is_relative_to(RUN_ROOT) or output == RUN_ROOT:
        raise ValueError("study artifacts require a new output directory under /opt/grid-runs")
    output.mkdir()
    binary_hash = digest(binary)
    write_new(
        output / "study.json",
        {
            "binary": str(binary),
            "binary_sha256": binary_hash,
            "training_full_months": 2,
            "datasets": [str(LONG_TAPE), *(str(path) for path in PILOTS)],
            "target_months": 24,
            "mean_monthly_nav_target": str(TARGET),
            "maximum_setting_count_for_sparse_study": MAX_CONFIGS,
            "time_reference_seconds": [FIVE_HOURS, TWELVE_HOURS],
        },
    )
    warm_policies = list(SEEDS[:3])
    pilot, measured = replay(binary, LONG_TAPE, output / "calibration", warm_policies)
    # Conservative for variation in trade count and trajectory length. No runtime cutoff.
    per_setting = 4 * max(1.0, measured / len(warm_policies))
    budget_count = min(MAX_CONFIGS, math.floor(FIVE_HOURS / per_setting))
    if budget_count < len(SEEDS):
        raise ValueError("observed throughput cannot support the frozen seed design")
    first, _ = replay(binary, LONG_TAPE, output / "design", list(SEEDS[3:]))
    observed = robust_months([pilot, first])
    cut = sorted({r["start_ms"] for r in observed})[2]
    all_policies = {p.id: p for p in universe()}
    candidates = {
        f"{p.id}:{side}": Candidate(f"{p.id}:{side}", p.knobs(side))
        for p in all_policies.values()
        for side in ("long", "short")
    }
    model_rows = [
        Observation(
            candidates[r["candidate"]],
            r["venue"],
            r["instrument"],
            month_key(r["start_ms"]),
            float(Fraction(r["net_return_lower"])),
            r["held_ms_upper"] / r["covered_ms"],
            r["tp_lower"],
            r["covered_ms"] // 60_000,
            r["liquidations_upper"],
        )
        for r in observed
        if r["end_ms"] <= cut and r["net_return_lower"] is not None
    ]
    acquisition = rank_candidates(
        model_rows, list(candidates.values()), batch_size=(budget_count - len(SEEDS)) * 2, seed=0
    )
    write_new(output / "acquisition.json", acquisition)
    selected: list[Policy] = []
    for suggestion in acquisition["suggestions"]:
        key = suggestion["key"]
        policy = all_policies[key.rsplit(":", 1)[0]]
        if policy not in SEEDS and policy not in selected:
            selected.append(policy)
        if len(selected) == budget_count - len(SEEDS):
            break
    reports = [pilot, first]
    if selected:
        adaptive, _ = replay(binary, LONG_TAPE, output / "sequential", selected)
        reports.append(adaptive)
    monthly = robust_months(reports)
    csv_rows(output / "months.csv", monthly)
    old, _ = replay(binary, LONG_TAPE, output / "legacy-control", [], baseline=True)
    csv_rows(output / "legacy-months.csv", robust_months([old]))
    full_rank = ranked(monthly)
    csv_rows(output / "four-month-ranking.csv", full_rank)
    folds = walk_forward(monthly)
    frozen_keys = {r["candidate"] for r in folds if "candidate" in r}
    frozen = [all_policies[key] for key in sorted({k.rsplit(":", 1)[0] for k in frozen_keys})]
    coverage = []
    if frozen:
        for i, dataset in enumerate(PILOTS):
            report, _ = replay(binary, dataset, output / f"venue-check-{i}", frozen)
            coverage.extend(recent_activity(report, frozen_keys))
    csv_rows(output / "matched-eight-hour-activity.csv", coverage)
    csv_rows(output / "matched-eight-hour-by-venue.csv", venue_activity(coverage))
    summary = {
        "status": "exploratory_complete",
        "settings": len(SEEDS) + len(selected),
        "long_tape_trajectories": sum(len(report["scenarios"]) for report in reports),
        "matched_venue_trajectories": len(coverage),
        "available_full_months": len({r["start_ms"] for r in monthly}),
        "estimate_seconds_for_selected_settings": per_setting * (len(SEEDS) + len(selected)),
        "calibration_seconds": measured,
        "folds": folds,
        "pbo_dsr_by_execution_path": {
            name: diagnostics_readiness(values)
            for name, values in coherent_returns(reports).items()
        },
        "two_year_target_status": "insufficient_walk_forward_coverage",
        "forecast_or_live_readiness": "not_established",
    }
    if digest(binary) != binary_hash:
        raise ValueError("futures executable changed during discovery")
    write_new(output / "summary.json", summary)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(run(args.binary, args.output), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
