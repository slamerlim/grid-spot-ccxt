"""Run the paired, two-stage rank-loss experiment from a sealed offline snapshot."""

from __future__ import annotations

import argparse
import multiprocessing as mp
import os
import signal
import time
from contextlib import ExitStack
from multiprocessing.synchronize import Event
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts import run_tp_minute as replay
from scripts.rank_confirm_design import BASES, case, choose, screen
from scripts.rank_confirm_report import check_events, publish
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.risk_factorial_report import get_bin
from scripts.run_global_tp_release import ORDERS, save_binary
from scripts.run_risk_factorial import freeze_controller, snapshot
from scripts.run_sell_days_study import configuration_packet
from scripts.run_tp_buy_grace import verify_inputs
from scripts.run_tp_exit_repricing import descriptor
from scripts.sell_days_design import bound
from scripts.sell_days_report import sell_share
from scripts.tp_adaptive_panel import monthly, source_frames
from scripts.tp_minute_report import coverage

Row = dict[str, Any]
PREVIOUS = Path("/opt/grid-runs/grid-sell-days-24m-20261213")
PREVIOUS_SHA = "f9130b3830ab50b0370681c1dde0892751bf38b03df60d6c9935d07a65bb7ced"


def seal(root: Path) -> None:
    pub = run.read_json(verified(PREVIOUS / "publication.json", PREVIOUS_SHA))
    old = run.read_json(bound(pub["study"]))
    archive = get_bin(pub["comparison"])
    require(
        pub["status"] == "VERIFIED" and pub["records_per_trajectory"] == 2849453500,
        "parent incomplete",
    )
    val = run.read_json(root / "validation.json")
    binary = descriptor(root / "build/grid_backtest")
    require(
        val["status"] == "VERIFIED"
        and val["binary"] == binary
        and val["native_parent"] == old["native_validation"],
        "unvalidated build",
    )
    for ref in val["checks"].values():
        bound(ref)
    native = root / "native"
    files = {str(f.relative_to(native)): run.sha256(f) for f in native.rglob("*") if f.is_file()}
    parent_files = run.read_json(bound(val["native_parent"]))["native"]
    require(
        files == val["native"]
        and files.keys() == parent_files.keys()
        and {k for k in files if files[k] != parent_files[k]}
        == {
            "sweep.cpp",
            "sweep_rank_exit.inc",
            "sweep_limit_orders.inc",
            "portfolio_selection.inc",
        },
        "unexpected native source changes",
    )
    controls = {}
    for f, arm in (("A", "c1-p003"), ("B", "c1-p004")):
        cid = case(f)["id"]
        receipt = run.read_json(PREVIOUS / "packets" / arm / "receipt.json")
        require(receipt["data"] in archive["packets"], "control not in published archive")
        prior = get_bin(receipt["data"])
        cfgs = run.read_json(bound(receipt["manifest"]))["configs"][arm + "/once60"]
        saved = prior["scores"][cid]
        require(
            case(f) in cfgs
            and dict(saved, sell_day_share=str(sell_share(saved))) == archive["scores"][cid],
            "base settings or archived observations differ",
        )
        refs = {}
        for o in ORDERS:
            key = arm + "/once60/" + o
            sha = receipt["groups"][key]
            require(
                sha == prior["evidence"][cid][o]["receipt_sha256"],
                "unbound control financial frame",
            )
            refs[o] = descriptor(verified(PREVIOUS / "runs" / key / "verified.json", sha))
        controls[cid] = dict(receipts=refs, results=receipt["data"], daily_masks=True)
    inputs = descriptor(root / "input-verification.json")
    require(inputs["sha256"] == old["input_evidence"]["sha256"], "selected source evidence differs")
    for ref in old["references"].values():
        bound(ref)
    repo = Path(__file__).resolve().parents[1]
    review = bound(old["controls_file"]).parent
    freeze_controller(repo, root, root / "validation.json")
    replay.freeze(
        root / "study.json",
        dict(
            schema="grid-rank-confirm-two-stage-v1",
            previous=descriptor(PREVIOUS / "publication.json"),
            binary=binary,
            validation=descriptor(root / "validation.json"),
            runner_sha256=run.sha256(root / "runner.json"),
            controls=controls,
            official_controls=old["anchors"],
            archive_scores=pub["comparison"],
            archive_venues=descriptor(review / "two-year-venue-results.parquet"),
            annual_comparisons=descriptor(review / "annual-comparisons.parquet"),
            references=old["references"],
            input_evidence=inputs,
            input_study=old["input_study"],
            daily_coverage=old["daily_coverage"],
            window=old["window"],
            records=old["records"],
            limits=old["limits"],
            stage1=screen(),
            selection_months=12,
            expected_new_configurations=20,
            expected_new_trajectories=40,
            replayed_base_trajectories=4,
            runtime_limit_seconds=None,
            objective=old["objective"],
            holding=old["holding"],
            diversification=old["monthly_coverage"],
            selling_activity=old["selling_activity"],
        ),
    )


def drive(root: Path, stop: Event) -> None:
    st = run.read_json(root / "study.json")
    require(st["runner_sha256"] == snapshot(root), "changed controller")
    bound(st["binary"])
    bound(st["input_evidence"])
    bound(st["validation"])
    run.LIMITS, run._ACTIVE_JOB_ROOT = st["limits"], root
    cover = coverage(st["daily_coverage"])
    proofs: list[Row] = []
    audits = {}
    configs: list[Row] = st["stage1"]
    first = {case(f)["id"] for f in BASES}
    families = {}

    def progress(state: str, **extra: Any) -> None:
        run.write_json(
            root / "progress.json",
            dict(
                status=state,
                updated_epoch=time.time(),
                new_configurations=20,
                new_trajectories=40,
                verified_native_trajectories=2 * sum(len(p["cases"]) for p in proofs),
                replayed_controls=2,
                time_limit_seconds=None,
                **extra,
            ),
        )

    def decide(groups: Row) -> None:
        train: Row = {}
        for o in ORDERS:
            key = "stage1/once60/" + o
            for frame in source_frames(root, key, groups[key]):
                train.setdefault(frame["id"], {})[o] = monthly(frame, cover, 12)
        # Pass only the first year to the design, before scoring the two-year output.
        roll = root / "first-year.bin"
        save_binary(roll, train)
        decision = choose(train)
        replay.freeze(
            root / "decision.json",
            dict(
                study=descriptor(root / "study.json"),
                training=descriptor(roll),
                stage1_group_hashes=groups,
                **decision,
            ),
        )

    for arm in ("stage1", "stage2"):
        if stop.is_set():
            raise InterruptedError("paused between stages")
        if arm == "stage2":
            d = run.read_json(root / "decision.json")
            require(
                d["study"] == descriptor(root / "study.json")
                and d["stage1_group_hashes"] == proofs[0]["groups"],
                "unbound stage-two decision",
            )
            bound(d["training"])
            configs = d["cases"]
            require(
                len(configs) == 6 and set(proofs[0]["cases"]).isdisjoint(c["id"] for c in configs),
                "invalid second-stage roster",
            )
        for c in configs:
            # Distinct unchanged grid-step/coin-TP signatures identify the two bases in all trials.
            (f,) = [
                f
                for f in BASES
                if c["step_pct"] == case(f)["step_pct"] and c["tp_pct"] == case(f)["tp_pct"]
            ]
            require(c["id"] not in families, "duplicate scheduled trajectory")
            families[c["id"]] = f
        run.check_resources(run.resource_observation(root, os.getpid()), st["limits"])
        progress(
            "RUNNING",
            stage=arm,
            stage_configurations=len(configs),
            active={o: str(root / "runs" / arm / "once60" / o / "progress.json") for o in ORDERS},
        )
        p = configuration_packet(
            root, st, cover, "A+B", arm, configs, 120, stop, decide if arm == "stage1" else None
        )
        proofs.append(p)
        progress("VERIFYING_STAGE", stage=arm)
        data = get_bin(p["data"])
        for o in ORDERS:
            key = arm + "/once60/" + o
            receipt = run.read_json(
                verified(root / "runs" / key / "verified.json", p["groups"][key])
            )
            ex = receipt["execution"]
            folder = Path(ex["result_dir"])
            summary = run.read_json(verified(folder / "summary.json", ex["summary_sha256"]))
            audits[key] = check_events(
                folder, summary, configs, {k: v[o]["rank"] for k, v in data["panels"].items()}
            )
    require(len(set(families) - first) == 20, "incomplete experiment")
    progress("FINAL_VERIFICATION")
    out = root / "final-inputs"
    out.mkdir(exist_ok=True)
    verify_inputs(out, run.read_json(bound(st["input_study"])))
    require(
        descriptor(out / "input-verification.json")["sha256"] == st["input_evidence"]["sha256"],
        "sources changed",
    )
    publish(root, st, proofs, families, audits)
    progress("PUBLISHED", publication=descriptor(root / "publication.json"))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("directory", type=Path)
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--seal", action="store_true")
    group.add_argument("--study-sha256")
    args = ap.parse_args()
    root = args.directory.resolve()
    if args.seal:
        seal(root)
        return
    verified(root / "study.json", args.study_sha256)
    stop = mp.get_context("fork").Event()
    replay._STOP = stop
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    try:
        with ExitStack() as stack:
            while not stop.is_set():
                try:
                    stack.enter_context(run.HeavyJobLock())
                    break
                except BlockingIOError:
                    stop.wait(5)
            if stop.is_set():
                raise InterruptedError("paused while queued")
            drive(root, stop)
    except BaseException as exc:
        p = root / "progress.json"
        state = run.read_json(p) if p.is_file() else {}
        run.write_json(
            p,
            dict(
                state,
                status="INTERRUPTED" if stop.is_set() else "STOPPED",
                error=str(exc),
                updated_epoch=time.time(),
            ),
        )
        raise


if __name__ == "__main__":
    main()
