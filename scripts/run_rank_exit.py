"""Two published controls × three individual TP targets × three resting BUY policies."""

from __future__ import annotations

import argparse
import multiprocessing as mp
import signal
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts import run_tp_minute as replay
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.results_gallery import DEFAULT, Gallery
from scripts.run_global_tp_release import ORDERS, read_binary
from scripts.run_tp_buy_age import RECORDS, leader_configuration, stage
from scripts.run_tp_exit_repricing import descriptor

Row = dict[str, Any]
PARENT = Path("/opt/grid-runs/tp-leader-additions-24m-20261210")
PARENT_SHA = "20b36990df3e3e75390e3bc9586ff595214b600149c62667424396805ea2ba8d"
BUY_POLICIES = ("cancel", "ranked", "ranked_or_missing")
TOTAL = 36


class QueuedStop(InterruptedError):
    """The interrupt arrived before this process owned the study."""


def design() -> tuple[list[Row], list[Row]]:
    singles: list[Row] = []
    joint: list[Row] = []
    for top, days, coin in ((10, 14, 8), (12, 30, 5)):
        base = leader_configuration(top, days=days, coin=coin)
        for cut in (0, 1, 2):
            for policy in BUY_POLICIES:
                changed = cut != 0 or policy != "cancel"
                cfg = dict(base)
                if changed:
                    cfg.update(
                        id=f"{base['id']}-ranktp{cut}-{policy}",
                        rank_exit_v1=dict(lower_tp_points=cut, resting_buy=policy),
                    )
                (joint if cut and policy != "cancel" else singles).append(cfg)
    require(
        len(singles) == 10 and len(joint) == 8 and len({c["id"] for c in singles + joint}) == 18,
        "incomplete rank exit matrix",
    )
    return singles, joint


def prepare(root: Path) -> Row:
    pub = run.read_json(verified(PARENT / "publication.json", PARENT_SHA))
    parent = run.read_json(verified(PARENT / "study.json", pub["study_sha256"]))
    old = read_binary(PARENT / "comparison.bin", pub["results_sha256"])
    validation = run.read_json(root / "validation.json")
    binary = descriptor(root / "build/grid_backtest")
    require(
        validation["status"] == "VERIFIED"
        and validation["binary_sha256"] == binary["sha256"]
        and parent["records"] == RECORDS
        and parent["window"] == [1730419200000, 1793491200000],
        "unmatched replay build or parent window",
    )
    for k, v in validation["native"].items():
        verified(root / "native" / k, v)
    for k, v in validation["evidence"].items():
        verified(root / k, v)
    refs = parent["references"]
    templates = [run.read_json(verified(Path(refs[o]["path"]), refs[o]["sha256"])) for o in ORDERS]
    for o, p in zip(ORDERS, templates, strict=True):
        require(
            len(p["sources"]) == 5212
            and len({s["venue"] for s in p["sources"]}) == 7
            and p["sources"] == templates[0]["sources"]
            and p["selection_features"] == templates[0]["selection_features"]
            and p["intraminute_order_v1"] == o.upper()
            and p["selection_review_minutes"] == 60
            and p["execution_model"] == "limit_orders_v1"
            and p["threads"] == 32
            and p["buy_age_tp_study_v1"] is True
            and p["balance_statistics"] == "summary",
            "unexpected data or execution rules",
        )
    singles, joint = design()
    controls = {}
    for cfg in singles:
        cid = cfg["id"]
        if "rank_exit_v1" not in cfg:
            require(old["configs"][cid] == cfg, "published control terms changed")
            controls[cid] = old["evidence"][cid]
    path = root / "study.json"
    edition = (
        run.read_json(path)["archive_edition"] if path.exists() else Gallery(DEFAULT).directory.name
    )
    return replay.freeze(
        path,
        dict(
            schema="grid-rank-exit-study-v1",
            control_parent=str(PARENT),
            parent_sha256=PARENT_SHA,
            archive_edition=edition,
            limits=parent["limits"],
            window=parent["window"],
            records=RECORDS,
            binary=binary,
            references=refs,
            controls=controls,
            required={"single": singles},
            interactions=joint,
            batch_size=10,
            seed=20261211,
            selection_months=12,
            folds=[12, 15, 18, 21],
            objectives=["net_closed_rp_over_months_and_peak_spent", "holding_days"],
            coverage="every observed venue-month in each order",
            validation_sha256=run.sha256(root / "validation.json"),
        ),
    )


def execute(root: Path, pilot: bool = False) -> None:
    st = prepare(root)
    stop = mp.get_context("fork").Event()
    replay._STOP = stop

    def leave_queue(*_: Any) -> None:
        raise QueuedStop("stopped while queued")

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, leave_queue)
    with ExitStack() as stack:
        while True:
            try:
                stack.enter_context(run.HeavyJobLock())
                break
            except BlockingIOError:
                time.sleep(10)
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stop.set())
        if not pilot:
            source = Path(__file__).resolve().parents[1]
            files = sorted([*source.glob("scripts/**/*.py"), *source.glob("src/**/*.py")])
            replay.freeze(
                root / "runner.json",
                dict(
                    study_sha256=run.sha256(root / "study.json"),
                    files={str(p.relative_to(source)): run.sha256(p) for p in files},
                    dependencies=run.sha256(source / "uv.lock"),
                ),
            )
        if (root / "streamlit-publication.json").is_file():
            from scripts.build_results_gallery import verify_comparison

            receipt = run.read_json(root / "streamlit-publication.json")
            file = verified(root / "publication.json", receipt["publication_sha256"])
            publication = run.read_json(file)
            verify_comparison(file, publication)
            require(
                receipt["cases"] == publication["total_cases"] == TOTAL, "incomplete publication"
            )
            if run.read_json(root / "progress.json")["status"] != "PUBLISHED":
                run.write_json(
                    root / "progress.json", dict(status="PUBLISHED", completed=TOTAL, total=TOTAL)
                )
            return
        run.LIMITS, run._ACTIVE_JOB_ROOT = st["limits"], root
        run.check_resources(run.resource_observation(root), st["limits"])
        groups: Row = {}
        base = st["required"]["single"]
        history = stage(root, st, "single", base, groups, 0, TOTAL, stop)
        if stop.is_set():
            raise InterruptedError("stopped after the single-rule stage")
        if pilot:
            return
        from scripts.rank_exit_report import interaction_order, publish

        decision = replay.freeze(
            root / "joint-decision.json",
            dict(
                **interaction_order(st, history),
                training_sha256=run.sha256(root / "rounds/single/training-receipt.json"),
            ),
        )
        ordered = decision["configurations"]
        require(
            sorted(c["id"] for c in ordered) == sorted(c["id"] for c in st["interactions"]),
            "interaction roster changed",
        )
        stages = {"single": base, "joint-a": ordered[:4], "joint-b": ordered[4:]}
        done = 2 * len(base)
        for name in ("joint-a", "joint-b"):
            if stop.is_set():
                raise InterruptedError("stopped before next group")
            stage(root, st, name, stages[name], groups, done, TOTAL, stop)
            done += 2 * len(stages[name])
        require(done == TOTAL, "incomplete factorial")
        replay.freeze(
            root / "runs-verified.json",
            dict(
                groups=groups,
                trajectories=TOTAL,
                study_sha256=run.sha256(root / "study.json"),
                decision_sha256=run.sha256(root / "joint-decision.json"),
            ),
        )
        run.write_json(root / "progress.json", dict(status="ANALYSIS", completed=done, total=TOTAL))
        publish(root, st, groups, stages)
        run.write_json(
            root / "progress.json",
            dict(status="PUBLISHED", completed=done, total=TOTAL, finished_utc=int(time.time())),
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("pilot", "run"))
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    try:
        execute(root, args.action == "pilot")
    except QueuedStop:
        return
    except BaseException as err:
        file = root / "progress.json"
        prev = run.read_json(file) if file.exists() else {}
        run.write_json(
            file,
            dict(
                prev,
                status="INTERRUPTED" if isinstance(err, InterruptedError) else "FAILED",
                error=str(err),
                updated_utc=int(time.time()),
            ),
        )
        raise


if __name__ == "__main__":
    main()
