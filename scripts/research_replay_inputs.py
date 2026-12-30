"""Freeze verified single-strategy LIMIT inputs separately from financial outputs."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.research_sweep_matrix import _digest
from scripts.results_accounting import verified
from scripts.run_global_tp_release import read_binary, save_binary
from scripts.shared_research_inputs import DIRECTORY as SHARED
from scripts.stability_metrics import _scientific_hash

Row = dict[str, Any]
COMMON = ("sources", "token_units_v1", "delistings_v1", "market_rules_v1")
SCHEMA = "grid-spot-replay-inputs-v1"
FEATURE_PARTS = SHARED.parent / "ranking-parts-v1"


def freeze_plans(root: Path, destination: Path, expected: int) -> str:
    """Read only verified packets. Store identical rosters and calendars once."""
    study = run.read_json(root / "study.json")
    build = study["binary_sha256"]
    objects: Row = {}
    plans: Row = {}
    count = 0
    for file in sorted((root / "runs").glob("*/verified.json")):
        folder = file.parent
        receipt = run.read_json(file)
        plan = run.read_json(verified(folder / "plan.json", receipt["plan_sha256"]))
        summary = run.read_json(verified(folder / "engine/summary.json", receipt["summary_sha256"]))
        require(
            summary == receipt["summary"]
            and summary["build_sha256"] == receipt["binary_sha256"] == build
            and summary["plan_sha256"] == _scientific_hash(plan)
            and plan["execution_model"] == "limit_orders_v1"
            and plan.get("single_daily_v1") is True
            and not plan.get("joint_daily_v1")
            and not plan.get("delay_buy_1m_v1")
            and all(not c.get("delay_buy_1m_v1") for c in plan["configurations"]),
            f"unverified single-strategy plan: {folder.name}",
        )
        count += len(plan["configurations"])
        for field in COMMON:
            if field in plan:
                value = plan[field]
                key = _digest(value)
                objects.setdefault(key, value)
                plan[field] = key
        plan.pop("output_dir")
        plan["resume"] = False
        plans[folder.name] = dict(plan=plan, identity=summary["plan_sha256"])
    require(count == expected and expected > 0, "incomplete study")
    require(not destination.exists() and not destination.is_symlink(), "choose a new input edition")
    require(not destination.resolve().is_relative_to("/opt/datasets"), "immutable data directory")
    save_binary(
        destination,
        dict(
            schema=SCHEMA,
            study=run.sha256(root / "study.json"),
            build=build,
            count=count,
            objects=objects,
            plans=plans,
        ),
    )
    return run.sha256(destination)


def read_plan(archive: Row, packet: str, destination: Path) -> Row:
    """Reconstruct a fresh replay from the same scientific inputs, never a checkpoint."""
    require(archive["schema"] == SCHEMA, "incorrect replay input schema")
    row = archive["plans"][packet]
    plan = dict(row["plan"], output_dir=str(destination), resume=False)
    for field in COMMON:
        if field in plan:
            plan[field] = archive["objects"][plan[field]]
    require(_scientific_hash(plan) == row["identity"], "changed replay inputs")
    return plan


def prepare(
    archive: Path,
    digest: str,
    packet: str,
    binary: Path,
    output: Path,
    *,
    strategy: Row | None = None,
) -> Path:
    bank = read_binary(archive, digest)
    verified(binary, bank["build"])
    require(
        output.resolve() == output
        and not any(
            output.is_relative_to(parent)
            for parent in (
                "/opt/datasets",
                "/opt/module1_n",
                "/opt/module_1_multi",
            )
        ),
        "unsafe output",
    )
    plan = read_plan(bank, packet, output / "engine")
    if strategy is not None:
        # Wallets calibrated for a different strategy cannot be inherited.
        require(
            isinstance(strategy.get("id"), str)
            and bool(strategy["id"])
            and all(strategy["id"] != c["id"] for c in plan["configurations"])
            and "delay_buy_1m_v1" not in strategy
            and "joint_daily_v1" not in strategy
            and "venue_funding_v1" not in strategy
            and all("venue_funding_v1" not in c for c in plan["configurations"]),
            "expected a new single strategy without a previous calibration",
        )
        plan.update(configurations=[strategy], threads=1)
    for source in plan["sources"]:
        info = Path(source["path"]).stat()
        require(
            [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
            == source["identity"],
            f"refresh changed dataset before preparing {source['id']}",
        )
    for part in plan["selection_features"]["parts"]:
        path = Path(part["path"])
        if not path.exists() and not path.is_symlink():
            path = FEATURE_PARTS / part["sha256"]
        require(path.resolve() == path, "unsafe selection feature path")
        part["path"] = str(verified(path, part["sha256"]))
    output.mkdir(parents=True, exist_ok=False)
    run.write_json(output / "plan.json", plan)
    return output / "plan.json"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("sha256")
    parser.add_argument("packet")
    parser.add_argument("binary", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--strategy", type=Path, help="new complete single LIMIT configuration")
    args = parser.parse_args()
    print(
        prepare(
            args.archive,
            args.sha256,
            args.packet,
            args.binary,
            args.output.absolute(),
            strategy=run.read_json(args.strategy) if args.strategy else None,
        )
    )
