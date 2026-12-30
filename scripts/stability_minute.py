"""R11. Independent spot books with minute TP review and matched venue BUY controls."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts import stability_leaders as prior
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.run_daily_balances import Batch, replay_plan
from scripts.run_global_tp_release import WINDOWS
from scripts.run_stability import PARENTS, current_plan, replay, status

Row = dict[str, Any]
R10_SHA = "b9bd31e97a4b26383665cd086af0f6f3307e5210de4c3b9e9b55997f9a755635"
OBSERVED_SHA = "43e8d70dd09b7d3b8b8994a2e0f0e46a04951e8b93b7820c46af90b6336f716a"
BINARY_SHA = "dee81ebb0caff2149e47f4a1d70387e6d3f394eab4743bea31b55e74f7b85121"
READERS = 8  # 4 * 6 + 4 * 2 maximum workers, subject to FIFO memory admission.
OMIT = (
    "hourly_pending_sell_reprice_v1",
    "pending_sell_reprice_minutes_v1",
    "reprice_on_each_observation_v1",
    "review_pending_sell_once_after_hour_v1",
    "review_pending_sell_once_after_day_v1",
    "keep_accepted_sell_on_scope_tp_v1",
)


@dataclass(frozen=True)
class MinuteArm:
    number: int
    base: prior.Arm
    release: bool = True
    independent: bool = False

    @property
    def parent(self) -> str:
        return f"M{self.number:02d}" if self.independent else f"S{self.base.number:02d}"

    @property
    def family(self) -> str:
        return f"{'N' if self.independent else 'M'}{self.number:02d}"

    @property
    def group(self) -> str:
        return self.base.group + ("" if self.release else "hold")

    @property
    def review(self) -> int:
        return self.base.review

    def config(self) -> Row:
        cfg = self.base.config()
        cfg["id"] += "-tp-next-open" + ("" if self.release else "-holdvenue")
        if self.independent:
            require(self.release, "independent TP requires free pairs")
            cfg["id"] += "-independent"
            cfg["independent_minute_tp_cycles_v1"] = True
        return cfg


S13 = prior.ARMS[12]
ARMS = (
    *(MinuteArm(i, prior.ARMS[j - 1]) for i, j in enumerate((1, 2, 7, 8, 9, 10, 13), 1)),
    MinuteArm(8, replace(S13, venue=2)),
    MinuteArm(9, replace(S13, step=4)),
    MinuteArm(10, replace(S13, coin=7)),
    *(MinuteArm(i, prior.ARMS[i - 5], False) for i in range(11, 15)),
)
BY_ID = {a.config()["id"]: a for a in ARMS}
GROUPS = (*prior.GROUPS, "completehold", "observedhold")


def configurations(group: str) -> list[Row]:
    require(group in GROUPS, "unknown minute review group")
    return [a.config() for a in ARMS if a.group == group]


def validate_plan(plan: Row, group: str) -> None:
    require(
        plan["configurations"] == configurations(group)
        and plan.get("selection_review_minutes") == (60 if group == "standard" else 15)
        and plan.get("observed_bars_v1", False) is (not group.startswith("complete"))
        and plan.get("release_closed_pairs_on_venue_tp_v1") is (not group.endswith("hold"))
        and plan.get("release_closed_pairs_on_global_tp_v1") is True
        and plan.get("reprice_sell_on_scope_tp_v1") is True
        and plan.get("reprice_sell_on_new_minute_v1") is True
        and ("delay_buy_1m_v1" not in plan or plan["delay_buy_1m_v1"] is True)
        and plan.get("grid_buy_policy_v2") == "skip"
        and not set(OMIT).intersection(plan)
        and not plan.get("stale_zero_tp_v1")
        and plan.get("single_daily_v1") is True
        and not plan.get("joint_daily_v1")
        and not plan.get("duration_seconds"),
        "wrong R11 settings",
    )


def make_inputs(binary: Path, root: Path, observed: Path) -> dict[str, Row]:
    verified(binary, BINARY_SHA)
    verified(observed, OBSERVED_SHA)
    previous = root.parent / "stability-r10"
    receipt = run.read_json(verified(previous / "verified/verified.json", R10_SHA))
    study = run.read_json(verified(previous / "study.json", receipt["study"]))
    require(
        study["configurations"] == [a.config() for a in prior.ARMS]
        and study["features"] == [prior.COMPLETE_SHA, OBSERVED_SHA]
        and len(BY_ID) == 14,
        "wrong parent or configurations",
    )
    templates = prior.make_inputs(binary, root, observed)
    plans = {}
    for group in GROUPS:
        for packet, base in templates.items():
            prefix, source = packet.rsplit("-", 1)
            if group.removesuffix("hold") != source:
                continue
            name = f"{prefix}-{group}"
            cfg = {k: v for k, v in current_plan(base).items() if k not in OMIT}
            cfg.update(
                configurations=configurations(group),
                release_closed_pairs_on_global_tp_v1=True,
                release_closed_pairs_on_venue_tp_v1=not group.endswith("hold"),
                reprice_sell_on_scope_tp_v1=True,
                reprice_sell_on_new_minute_v1=True,
            )
            validate_plan(cfg, group)
            plans[name] = replay_plan(
                Batch(binary, cfg), root / name, len(cfg["configurations"]), READERS
            )
    require(
        len(plans) == 20 and sum(len(p["configurations"]) for p in plans.values()) == 56,
        "incomplete minute panel",
    )
    return plans


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--observed", type=Path, required=True)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    root = args.root.resolve()
    binary = args.binary.resolve(strict=True)
    observed = args.observed.resolve(strict=True)
    plans = make_inputs(binary, root, observed)
    manifest = dict(
        schema="grid-stability-v11",
        binary=BINARY_SHA,
        parents=[list(p) for p in PARENTS],
        annual=prior.ANNUAL_SHA,
        features=[prior.COMPLETE_SHA, OBSERVED_SHA],
        r10=R10_SHA,
        packets=list(plans),
        windows={k: list(v) for k, v in WINDOWS.items()},
        assumptions="historical_LIMIT_simulation",
        threads=32,
        configurations=[a.config() for a in ARMS],
        arms=[
            dict(family=a.family, parent=a.parent, group=a.group, venue_release=a.release)
            for a in ARMS
        ],
        weights=[1],
        readers=READERS,
        grid_policies=["skip"],
        reprice_sell_on_new_minute_v1=True,
    )
    if args.resume:
        require(
            run.read_json(root / "study.json") == manifest and not (root / "verified").exists(),
            "changed or already published R11 study",
        )
    else:
        root.mkdir(parents=True)
        run.write_json(root / "study.json", manifest)
    try:
        replay(root, binary, plans, readers=READERS)
        from scripts.stability_minute_report import publish

        publish(root, plans)
    except Exception as exc:
        status(
            root,
            "INTERRUPTED" if isinstance(exc, InterruptedError) else "FAILED",
            error=str(exc),
            completed=[n for n in plans if (root / n / "verified.json").exists()],
        )
        raise


if __name__ == "__main__":
    main()
