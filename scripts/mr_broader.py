"""Compare broader listing-based grids with archived A using identical funded inputs."""

from __future__ import annotations

import sys
from pathlib import Path

from scripts import mr_windows as windows
from scripts import research_sweep as run
from scripts.equity_variants import PERIODS
from scripts.mr_inputs import snapshot_study, write
from scripts.mr_paired import ARCHIVES
from scripts.mr_study import Row
from scripts.research_accounting_output import require
from scripts.results_accounting import verified

STEPS = {**windows.BROADER_STEPS, "wide": tuple(windows.STEPS["wide"])}
WICKS = (7, 30)


def config_id(spacing: str, wick: int) -> str:
    return f"P12-{spacing}-w{wick:03d}-s07"


def variants(control: Row, wick: int) -> list[Row]:
    require(wick in WICKS, "unsupported broader lookback")
    return [
        dict(
            control,
            id=config_id(spacing, wick),
            step_pct=f"{min(steps)}.0",
            mr_v1=dict(control["mr_v1"], spacing=spacing, wick_days=wick, sigma_days=7),
        )
        for spacing, steps in STEPS.items()
    ]


def _pin_controls(root: Path, meta: Row) -> None:
    folder = ARCHIVES["A"]
    handoff = run.read_json(folder / "handoff.json")
    status = run.read_json(verified(folder / "status.json", handoff["status_sha256"]))
    study = run.read_json(verified(folder / "study.json", status["study_sha256"]))
    old = study["adaptive"]
    report = run.read_json(verified(folder / "windows-report.json", handoff["report_sha256"]))
    require(
        status["status"] == "COMPLETE"
        and status["completed"] == status["total"] == len(report["scenarios"]) == 72
        and status["results_sha256"] == report["results_sha256"]
        and old["stage"] == "windows"
        and old["spacing"] == report["spacing"] == "narrow"
        and old["templates"] == meta["templates"]
        and old["windows_features_v1"] == meta["windows_features_v1"],
        "different inputs for A",
    )
    controls = {}
    for wick in WICKS:
        ref = windows.config_id("narrow", wick, 7)
        for period in PERIODS:
            (scenario,) = [
                row
                for row in report["scenarios"]
                if row["config_id"] == ref and row["period"] == period
            ]
            controls[f"{period}-w{wick:03d}"] = scenario
    write(root / "controls.json", controls)
    meta.update(
        control_build_sha256=study["binary_sha256"],
        control_report_sha256=handoff["report_sha256"],
        controls_sha256=run.sha256(root / "controls.json"),
    )


def references(root: Path, meta: Row) -> dict[str, Row]:
    return run.read_json(verified(root / "controls.json", meta["controls_sha256"]))


def matched_plans(root: Path, meta: Row) -> dict[str, Row]:
    controls = references(root, meta)
    plans = {}
    for period, base, control in windows.packet_templates(root, meta):
        for wick in WICKS:
            name = f"{period}-w{wick:03d}"
            old = controls[name]
            expected = windows.variant(control, "narrow", wick, 7)
            require(
                old["config_id"] == expected["id"]
                and old["period"] == period
                and old["mr_v1"] == expected["mr_v1"]
                and old["funding"] == expected["venue_funding_v1"],
                f"different A control in {name}",
            )
            plans[name] = dict(
                base,
                configurations=variants(control, wick),
                output_dir=str(root / "runs" / name / "engine"),
                runtime_limits=base["runtime_limits"].copy(),
            )
    return plans


def check_packet(root: Path, packet: str, rows: list[Row], meta: Row) -> None:
    old = references(root, meta)[packet]
    wick = old["mr_v1"]["wick_days"]
    for spacing, row in zip(STEPS, rows, strict=True):
        counts = row["cycle_step_counts"]
        require(
            row["config_id"] == config_id(spacing, wick)
            and row["period"] == old["period"]
            and row["funding"] == old["funding"]
            and row["mr_v1"] == dict(old["mr_v1"], spacing=spacing)
            and counts.keys() == row["cycle_level_counts"].keys()
            and counts.keys() <= {str(p) for p in STEPS[spacing]}
            and (bool(counts) or not row["buy_count"]),
            f"unexpected broader policy, funding or steps for {row['config_id']}",
        )


def prepare(root: Path, binary: Path) -> None:
    meta = dict(windows.prepare_inputs(root), schema="grid-mr-broader-v1", stage="broader")
    _pin_controls(root, meta)
    write(root / "adaptive.json", meta)
    matched_plans(root, meta)
    snapshot_study(root, binary)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("mr_broader NEW_ROOT GRID_BACKTEST")
    prepare(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(strict=True))
