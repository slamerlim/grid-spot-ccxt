"""Repeat the verified 3% and 4% grids with each execution-side assumption."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.equity_variants import PERIODS, PROFILES
from scripts.mr_inputs import copy_study_input, snapshot_study
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.stability_metrics import _scientific_hash

Row = dict[str, Any]
STUDY_SHA = "98e333e92f3c1886ae4e7f4f56034eb1a6e6c0a69ec025d74e57a673dcd4baa3"
MODES = {"buy": "buy_open_close_only", "sell": "sell_open_close_only", "both": "open_close_only"}


def variants(controls: list[Row], profile: str) -> list[Row]:
    result = []
    for step in (3, 4):
        (cfg,) = [c for c in controls if c["id"] == f"{profile}-mrr-step{step}"]
        policy = cfg["mr_v1"]
        require(
            cfg["step_pct"] == f"{step}.0"
            and policy
            == dict(
                lower_entry=True,
                trail_minutes=5,
                confirm_minutes=15,
                wick_minimum=True,
                carry_gaps=True,
            ),
            "unexpected step control",
        )
        for side, switch in MODES.items():
            result.append(
                dict(cfg, id=f"{profile}-mrs-s{step}-{side}-oc", mr_v1=policy | {switch: True})
            )
    return result


def matched_plans(root: Path) -> dict[str, Row]:
    study = run.read_json(verified(root / "steps-parent-study.json", STUDY_SHA))
    require(
        run.read_json(root / "records.json") == study["records"]
        and run.sha256(root / "calendar.json") == study["calendar_sha256"]
        and run.sha256(root / "tools/verify_packets.py") == study["ledger_sha256"],
        "changed grid step study inputs",
    )
    plans = {}
    for period in PERIODS:
        plan = run.read_json(root / "templates" / f"{period}.json")
        require(
            _scientific_hash(plan) == study["plans"][period + "-bar15"]
            and not plan["resume"]
            and not plan.get("duration_seconds")
            and not plan.get("stop_after_blocks"),
            "wrong grid step baseline",
        )
        slots = 6 if period.startswith("24") else 2
        for profile in PROFILES:
            name = f"{period}-{profile}"
            plans[name] = dict(
                plan,
                configurations=variants(plan["configurations"], profile),
                threads=slots,
                audit_threads=slots,
                runtime_limits=dict(plan["runtime_limits"], rss_bytes=19 * 2**30),
                output_dir=str(root / "runs" / name / "engine"),
            )
    return plans


def prepare(parent: Path, root: Path) -> None:
    parent = parent.resolve(strict=True)
    root = root.resolve()
    original = verified(parent / "study.json", STUDY_SHA)
    study = run.read_json(original)
    binary = verified(parent / "grid_backtest", study["binary_sha256"])
    root.mkdir(mode=0o700)
    shutil.copyfile(original, root / "steps-parent-study.json")
    (root / "templates").mkdir()
    (root / "tools").mkdir()
    for name in ("calendar.json", "records.json", "tools/verify_packets.py"):
        copy_study_input(parent / name, root / name)
    for period in PERIODS:
        folder = parent / "runs" / f"{period}-bar15"
        receipt = run.read_json(folder / "verified.json")
        shutil.copyfile(
            verified(folder / "plan.json", receipt["plan_sha256"]),
            root / "templates" / f"{period}.json",
        )
    matched_plans(root)
    snapshot_study(root, binary)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("mr_steps RESILIENCE_STUDY NEW_ROOT")
    prepare(Path(sys.argv[1]), Path(sys.argv[2]))
