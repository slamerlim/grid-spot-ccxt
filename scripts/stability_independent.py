"""R12. Match R11's ten free-pair strategies with immediately independent TP cycles."""

from __future__ import annotations

import argparse
from dataclasses import replace
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts import stability_minute as prior
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.run_daily_balances import Batch, replay_plan
from scripts.run_stability import current_plan, replay, status

Row = dict[str, Any]
ARMS = tuple(replace(a, independent=True) for a in prior.ARMS if a.release)
BY_ID = {a.config()["id"]: a for a in ARMS}
GROUPS = ("standard", "complete", "observed")


def resolve_panel(plan: Row, group: str, root: Path | None = None) -> Any:
    """Identify the exact roster even when studies reuse a cadence label."""
    from scripts import stability_families, stability_independent, stability_top_leaders

    for panel in (stability_independent, stability_top_leaders, stability_families):
        if group in panel.GROUPS and plan["configurations"] == panel.configurations(group):
            panel.validate_plan(plan, group)
            return panel
    if root is not None and (root / "study.json").is_file():
        from scripts.stability_search import SearchPanel, validate_plan

        active = SearchPanel(root)
        validate_plan(plan, group)
        require(active.configurations(group) == plan["configurations"], "unbound search packet")
        return active
    raise ValueError("unknown independent TP roster")


def configurations(group: str) -> list[Row]:
    require(group in GROUPS, "unknown independent TP group")
    return [a.config() for a in ARMS if a.group == group]


def validate_plan(plan: Row, group: str) -> None:
    require(plan["configurations"] == configurations(group), "wrong independent TP strategies")
    prior.validate_plan(dict(plan, configurations=prior.configurations(group)), group)


def make_inputs(root: Path, binary: Path, parent: str) -> tuple[Row, dict[str, Row]]:
    src = root.parent / "stability-r11"
    proof = run.read_json(verified(src / "verified/verified.json", parent))
    control = run.read_json(verified(src / "study.json", proof["study"]))
    require(
        control["schema"] == "grid-stability-v11"
        and control["binary"] == prior.BINARY_SHA
        and control["configurations"] == [a.config() for a in prior.ARMS]
        and proof["trajectories"] == 56,
        "wrong R11 control",
    )
    plans = {}
    for name, sha in proof["receipts"].items():
        group = name.split("-")[-1]
        if group not in GROUPS:
            continue
        folder = src / name
        receipt = run.read_json(verified(folder / "verified.json", sha))
        template = run.read_json(verified(folder / "plan.json", receipt["plan_sha256"]))
        prior.validate_plan(template, group)
        cfg = dict(current_plan(template), configurations=configurations(group), resume=False)
        validate_plan(cfg, group)
        plans[name] = replay_plan(
            Batch(binary, cfg), root / name, len(cfg["configurations"]), prior.READERS
        )
    require(
        len(ARMS) == 10
        and set(plans)
        == {f"{m}-{o}-{g}" for m in (12, 24) for o in ("ohlc", "olhc") for g in GROUPS},
        "incomplete independent TP study",
    )
    manifest = dict(
        control,
        schema="grid-stability-v12",
        binary=run.sha256(binary),
        r11=parent,
        configurations=[a.config() for a in ARMS],
        packets=list(plans),
        arms=[
            dict(family=a.family, parent=a.parent, group=a.group, venue_release=True) for a in ARMS
        ],
    )
    return manifest, plans


def main(*, top: bool = False) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--parent", required=True, help="SHA-256 of preceding verified study")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    binary, root = args.binary.resolve(strict=True), args.root.resolve()
    if top:
        from scripts.stability_top_leaders import make_inputs as top_inputs

        study, plans = top_inputs(root, binary, args.parent)
    else:
        study, plans = make_inputs(root, binary, args.parent)
    if args.resume:
        require(
            run.read_json(root / "study.json") == study and not (root / "verified").exists(),
            "changed or already published TP study",
        )
    else:
        root.mkdir(parents=True)
        run.write_json(root / "study.json", study)
    try:
        replay(root, binary, plans, readers=prior.READERS)
        from scripts.stability_independent_report import publish

        publish(root, plans, args.parent, top=top)
    except Exception as exc:
        status(
            root,
            "INTERRUPTED" if isinstance(exc, InterruptedError) else "FAILED",
            error=str(exc),
            completed=[k for k in plans if (root / k / "verified.json").exists()],
        )
        raise


if __name__ == "__main__":
    main()
