"""Matched single-factor checks against archived 15-minute Equity TP controls."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.equity_variants import PERIODS, PROFILES
from scripts.mr_inputs import snapshot_study
from scripts.mr_isolation import copy_inputs
from scripts.research_accounting_output import require
from scripts.research_sweep_matrix import _digest
from scripts.results_accounting import verified
from scripts.stability_metrics import _scientific_hash

Row = dict[str, Any]
STUDY_SHA = "a8a67b8da81fd14511708571b8f2ef5ccf05fa441b27425c44f9b394c4afccbf"
PINS_SHA = "f794c840684b2cc4de15ae628fcc03496f3c03b20e4eaf072e1f779298819a3a"
RESULTS_SHA = "bde4289d2efb5e8ce033c29508b60ea7455ad4297239fff6abf79caa7d9e75cd"
ISOLATION_SHA = "43c55441578fa041ec14c974bc20173687eef4af0564e6766f4200eac4a6f501"
BARS = (15, 30, 60)


def variants(control: Row, minutes: int) -> list[Row]:
    profile = control["id"].removesuffix("-mri-15m-wick")
    require(
        profile in PROFILES
        and control["id"] == f"{profile}-mri-15m-wick"
        and control["step_pct"] == "2.0"
        and minutes in BARS,
        "unexpected resilience control",
    )
    prefix = f"{profile}-mrr-"
    if minutes != 15:
        return [dict(control, id=f"{prefix}bar{minutes}")]
    return [
        dict(control, id=prefix + "buy-oc", mr_v1=dict(control["mr_v1"], buy_open_close_only=True)),
        dict(
            control, id=prefix + "sell-oc", mr_v1=dict(control["mr_v1"], sell_open_close_only=True)
        ),
        dict(control, id=prefix + "step3", step_pct="3.0"),
        dict(control, id=prefix + "step4", step_pct="4.0"),
    ]


def features(root: Path, minutes: int) -> Row:
    """Vary only the observation interval. The decision clock stays hourly."""
    base = run.read_json(root / "features/plan.json")
    base.pop("output_file")
    require(base["bar_minutes"] == 15 and minutes in BARS, "wrong control interval")
    folder = root / ("features" if minutes == 15 else f"features{minutes}")
    plan = run.read_json(folder / "plan.json")
    plan.pop("output_file")
    receipt = run.read_json(folder / "receipt.json")
    require(
        plan == dict(base, bar_minutes=minutes)
        and receipt["plan_sha256"] == _digest(plan)
        and receipt["source_manifest_sha256"] == base["source_manifest_sha256"]
        and receipt["bar_minutes"] == minutes
        and receipt["parts"]
        and all(p["plan_sha256"] == receipt["plan_sha256"] for p in receipt["parts"]),
        "selection inputs differ beyond bar minutes",
    )
    # The engine verifies the full part hashes before the replay.
    return {"parts": receipt["parts"]}


def matched_plans(root: Path, parents: dict[str, Row]) -> dict[str, Row]:
    parent = run.read_json(verified(root / "resilience-parent-study.json", STUDY_SHA))
    require(
        parent["plans"] == {name: _scientific_hash(p) for name, p in parents.items()},
        "resilience control plan mismatch",
    )
    plans = {}
    for minutes in BARS:
        selection = features(root, minutes)
        for period in PERIODS:
            # Both families read the same tape. Wallets belong to each configuration.
            base = parents[f"{period}-P12"]
            configs = []
            for profile in PROFILES:
                p = parents[f"{period}-{profile}"]
                require(
                    p == dict(base, configurations=p["configurations"], output_dir=p["output_dir"]),
                    "different input data between families",
                )
                (control,) = [
                    c for c in p["configurations"] if c["id"] == f"{profile}-mri-15m-wick"
                ]
                configs.extend(variants(control, minutes))
            name = f"{period}-bar{minutes}"
            rss = {15: 20, 30: 12, 60: 9}[minutes]
            plans[name] = dict(
                base,
                configurations=configs,
                selection_features=selection,
                threads=len(configs),
                audit_threads=len(configs),
                runtime_limits=dict(base["runtime_limits"], rss_bytes=rss * 2**30),
                output_dir=str(root / "runs" / name / "engine"),
            )
    return plans


def prepare(parent: Path, root: Path, binary: Path) -> None:
    from scripts.mr_study import plans_for

    parent, root, binary = (p.resolve(strict=True) for p in (parent, root, binary))
    require(
        parent != root and {p.name for p in root.iterdir()} == {"features30", "features60"},
        "expected only the two new selection caches",
    )
    study = verified(parent / "study.json", STUDY_SHA)
    verified(parent / "results.json", RESULTS_SHA)
    verified(parent / "isolation.json", ISOLATION_SHA)
    copy_inputs(parent, root, verified(parent / "pinned.sha256", PINS_SHA))
    shutil.copyfile(study, root / "resilience-parent-study.json")
    plans_for(root)
    snapshot_study(root, binary, resilience=True)


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit("mr_resilience ISOLATION_STUDY NEW_ROOT BINARY")
    prepare(*map(Path, sys.argv[1:]))
