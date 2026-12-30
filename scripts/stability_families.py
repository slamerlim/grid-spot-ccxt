"""R14. Twelve single-factor neighbours of four independent LIMIT controls."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from itertools import product
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts import stability_independent as r12
from scripts import stability_top_leaders as r13
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.run_daily_balances import Batch, replay_plan
from scripts.run_stability import current_plan, replay, status
from scripts.stability_minute import MinuteArm

Row = dict[str, Any]
# Four 6-book packets and at most two 3-book packets share the worker budget.
READERS = 6
CONTROLS: dict[str, MinuteArm | r13.TopArm] = {
    "N01": r12.ARMS[0],
    "N02": r12.ARMS[1],
    "N06": r12.ARMS[5],
    "P12": r13.ARMS[11],
}
GROUPS = ("standard", "observed15", "observed60", "observed30")


@dataclass(frozen=True)
class FamilyArm:
    number: int
    parent: str
    change: str
    value: int

    @property
    def family(self) -> str:
        return f"Q{self.number:02d}"

    @property
    def review(self) -> int:
        return self.value if self.change == "review" else CONTROLS[self.parent].review

    @property
    def group(self) -> str:
        return "standard" if self.parent in ("N01", "N02") else f"observed{self.review}"

    @property
    def seats(self) -> bool:
        return True

    def config(self) -> Row:
        cfg = CONTROLS[self.parent].config()
        key = cfg["id"]
        if self.change == "depth":
            old = cfg["grid_depth_pct"]
            key = (
                key.replace(f"-d{old}-", f"-d{self.value}-")
                if f"-d{old}-" in key
                else key + f"-d{self.value}"
            )
            cfg["grid_depth_pct"] = str(self.value)
        elif self.change == "cap":
            cfg["max_additions_v1"] = self.value
            key += f"-cap{self.value}"
        elif self.change == "coin":
            cfg["tp_pct"] = f"{self.value}.0"
            key = key.replace("-t16-", f"-t{2 * self.value:02d}-")
        else:
            require(self.change == "review", "unknown family probe")
            if self.parent == "N01":
                require(cfg.pop("two_hour_review_v1") and self.value == 60, "wrong hourly review")
            key = key.replace(f"-r{CONTROLS[self.parent].review}-", f"-r{self.value}-")
        return dict(cfg, id=key + "-" + self.family.lower())


ARMS = (
    FamilyArm(1, "N01", "depth", 40),
    FamilyArm(2, "N01", "cap", 3),
    FamilyArm(3, "N01", "review", 60),
    FamilyArm(4, "N02", "depth", 50),
    FamilyArm(5, "N02", "cap", 3),
    FamilyArm(6, "N02", "coin", 7),
    FamilyArm(7, "N06", "depth", 50),
    FamilyArm(8, "N06", "cap", 3),
    FamilyArm(9, "N06", "coin", 7),
    FamilyArm(10, "P12", "depth", 50),
    FamilyArm(11, "P12", "cap", 3),
    FamilyArm(12, "P12", "review", 30),
)
BY_ID = {a.config()["id"]: a for a in ARMS}


def configurations(group: str) -> list[Row]:
    require(group in GROUPS, "unknown R14 packet")
    return [a.config() for a in ARMS if a.group == group]


def validate_plan(plan: Row, group: str) -> None:
    review = 60 if group == "standard" else int(group.removeprefix("observed"))
    require(
        plan["configurations"] == configurations(group)
        and plan["selection_review_minutes"] == review
        and "selection_review_offset_minutes_v1" not in plan,
        "changed R14 roster or clock",
    )
    # Keep exactly the verified execution policy of the parent packets.
    source = "standard" if group == "standard" else "observed"
    r12.validate_plan(
        dict(
            plan,
            configurations=r12.configurations(source),
            selection_review_minutes=60 if source == "standard" else 15,
        ),
        source,
    )


def make_inputs(root: Path, binary: Path, parent: str) -> tuple[Row, dict[str, Row]]:
    base = root.parent / "stability-r13"
    proof = run.read_json(verified(base / "verified/verified.json", parent))
    study = run.read_json(verified(base / "study.json", proof["study"]))
    require(
        study["schema"] == "grid-stability-v13"
        and proof["trajectories"] == 48
        and study["binary"] == run.sha256(binary)
        and study["r12"] == r13.PARENT
        and study["configurations"] == [a.config() for a in r13.ARMS]
        and len(BY_ID) == 12,
        "wrong R13 study, executable or controls",
    )
    previous = base.parent / "stability-r12"
    previous_proof = run.read_json(verified(previous / "verified/verified.json", r13.PARENT))
    plans = {}
    for months, order, group in product((24, 12), ("ohlc", "olhc"), GROUPS):
        standard = group == "standard"
        src, stamp = (
            (previous, previous_proof) if standard or group == "observed15" else (base, proof)
        )
        old_group = (
            "standard" if standard else "observed" if group == "observed15" else "observed60"
        )
        old = f"{months}-{order}-{old_group}"
        folder = src / old
        receipt = run.read_json(verified(folder / "verified.json", stamp["receipts"][old]))
        template = run.read_json(verified(folder / "plan.json", receipt["plan_sha256"]))
        (r12 if src == previous else r13).validate_plan(template, old_group)
        require(
            receipt["summary"]["selection_bar_minutes"] == (30 if standard else 15)
            and receipt["binary_sha256"] == study["binary"],
            "changed feature cadence or engine",
        )
        name = f"{months}-{order}-{group}"
        cfg = dict(current_plan(template), configurations=configurations(group), resume=False)
        if group == "observed30":
            cfg["selection_review_minutes"] = 30
        validate_plan(cfg, group)
        plans[name] = replay_plan(
            Batch(binary, cfg), root / name, len(cfg["configurations"]), READERS
        )
    return dict(
        study,
        schema="grid-stability-v14",
        r13=parent,
        packets=list(plans),
        configurations=[a.config() for a in ARMS],
        retained=list(CONTROLS),
        arms=[
            dict(
                family=a.family,
                parent=a.parent,
                group=a.group,
                change=a.change,
                value=a.value,
                review=a.review,
                seats=True,
                venue_release=True,
            )
            for a in ARMS
        ],
    ), plans


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--parent", required=True)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    binary, root = args.binary.resolve(strict=True), args.root.resolve()
    study, plans = make_inputs(root, binary, args.parent)
    if args.resume:
        require(
            run.read_json(root / "study.json") == study and not (root / "verified").exists(),
            "changed or already published R14 study",
        )
    else:
        root.mkdir(parents=True, exist_ok=False)
        run.write_json(root / "study.json", study)
    try:
        replay(root, binary, plans, readers=READERS)
        from scripts.stability_independent_report import publish

        publish(root, plans, args.parent, families=True)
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
