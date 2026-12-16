"""Replay the two-year venue selection and venue TP experiment on the published inputs."""

from __future__ import annotations

import argparse
import multiprocessing
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.research_sweep_binary import engine_results
from scripts.research_sweep_matrix import _verified_results
from scripts.results_accounting import verified
from scripts.run_accounting_study import _interrupted_plan
from scripts.run_global_tp_release import EXPECTED, ORDERS, WINDOWS, save_binary
from scripts.run_top_cadence import extract
from scripts.top_cadence_report import audit_group

Row = dict[str, Any]
PARENT = Path("/opt/grid-runs/venue-tp-release-20261207-cEzTN8Mx")
PARENT_SHA = "a6ccdb672f470b6a0320c1d9f8441de40605d2ee7cb248fa7dc77f3cfe498265"
RELEASE = "release_closed_pairs_on_venue_tp_v1"
SEATS = "one_per_venue"
GROUPS = tuple(f"{mode}/{order}" for mode in ("ordinary", "release") for order in ORDERS)


def prepare(root: Path) -> Row:
    publication = run.read_json(verified(PARENT / "analysis-publication.json", PARENT_SHA))
    require(publication["status"] == "VERIFIED", "unverified archived selection comparison")
    observed = PARENT / "observed-v2"
    previous = run.read_json(
        verified(observed / "publication.json", publication["ranking_experiment"])
    )
    original = run.read_json(verified(observed / "study.json", previous["study_sha256"]))
    venue_pub = run.read_json(
        verified(PARENT / "publication.json", publication["venue_experiment"])
    )
    venue_study = run.read_json(verified(PARENT / "study.json", venue_pub["study_sha256"]))
    native = {name: run.sha256(root / "native" / name) for name in original["native"]}
    for name, digest in native.items():
        if name == "sweep_limit_orders.inc":
            require(digest == venue_study["native"][name], "venue TP implementation differs")
        elif name not in ("sweep.cpp", "portfolio_selection.inc"):
            require(digest == original["native"][name], f"unexpected native change in {name}")
    binary = (root / "build/grid_backtest").resolve(strict=True)
    refs, plans = {}, {}
    for order in ORDERS:
        old = observed / "runs/continuous" / order / "verified.json"
        refs[order] = previous["groups"][f"continuous/{order}"]
        ex = run.read_json(verified(old, refs[order]))["execution"]
        plan = run.read_json(verified(Path(ex["command"][-1]), ex["plan_sha256"]))
        require(
            plan["observed_bars_v1"] is True
            and not plan.get(RELEASE)
            and plan["intraminute_order_v1"] == order.upper()
            and (plan["start_ms"], plan["end_ms"]) == WINDOWS["continuous"]
            and plan["configurations"] == original["configs"]
            and len(plan["sources"]) == 5212,
            "reference plan differs",
        )
        plans[order] = {"path": ex["command"][-1], "sha256": ex["plan_sha256"]}
    require(len(original["configs"]) == 1, "expected one control")
    control = original["configs"][0]
    require(
        control["portfolio_selection_v1"] == dict(top_k=10, score="protected", weight="fixed"),
        "unexpected base selection",
    )
    candidate = dict(
        control,
        id=control["id"] + "-venue-seats",
        portfolio_selection_v1=dict(control["portfolio_selection_v1"], one_per_venue=True),
    )
    study = dict(
        schema="grid-venue-seats-two-years-v1",
        configs=[control, candidate],
        groups=list(GROUPS),
        arms={"ordinary": ["A", "B"], "release": ["C", "D"]},
        plans=plans,
        references=refs,
        observed_publication=publication["ranking_experiment"],
        venue_publication=publication["venue_experiment"],
        coverage=publication["availability_sha256"],
        template_path=original["template_path"],
        template_sha256=original["template_sha256"],
        windows=original["windows"],
        limits=original["limits"],
        native=native,
        binary=str(binary),
        binary_sha256=run.sha256(binary),
        runner=run.sha256(Path(__file__)),
        preflight=run.sha256(root / "preflight.json"),
    )
    frozen = root / "study.json"
    if frozen.exists():
        require(run.read_json(frozen) == study, "immutable study differs")
    else:
        run.write_json(frozen, study)
    return study


def group(root: Path, name: str) -> str:
    mode, order = name.split("/")
    study = run.read_json(root / "study.json")
    study_hash = run.sha256(root / "study.json")
    ref = study["plans"][order]
    base = run.read_json(verified(Path(ref["path"]), ref["sha256"]))
    cfgs = study["configs"]
    binary = verified(Path(study["binary"]), study["binary_sha256"])
    stage = root / "runs" / name
    stage.mkdir(parents=True, exist_ok=True)
    inputs = dict(base, configurations=cfgs)
    if mode == "release":
        inputs[RELEASE] = True
    stamp = stage / "verified.json"
    if stamp.exists():
        receipt = run.read_json(stamp)
    else:
        work = Path(tempfile.mkdtemp(prefix=".000000-", dir=stage))
        identity = dict(study=study_hash, scenario=name, first=0, end=len(cfgs))
        active = stage / "active.json"
        request, checkpoint = _interrupted_plan(
            run.read_json(active) if active.exists() else {},
            identity,
            dict(inputs, output_dir=str(work / "engine")),
            binary,
            work,
        )
        run.write_json(
            active,
            dict(
                **identity,
                identity=identity,
                workdir=str(work),
                checkpoint_workdir=str(checkpoint) if checkpoint else None,
            ),
        )
        ex = run.engine_run(
            binary, request, work, stage / "progress.json", checkpoint_grace_seconds=None
        )
        summary = run.read_json(verified(work / "engine/summary.json", ex["summary_sha256"]))
        records = EXPECTED["continuous"]
        frames = _verified_results(
            dict(summary, statistics_calendar_scope="venue_own_observed_span_v1"),
            cfgs,
            base["sources"],
            full_history=False,
            expected_records=records,
            binary_sha256=study["binary_sha256"],
            statistics_required=True,
            result_dir=work / "engine",
        )
        rows = {c["id"]: extract(fr, c, "continuous") for c, fr in zip(cfgs, frames, strict=True)}
        save_binary(stage / "results.bin", rows)
        receipt = dict(
            study_sha256=study_hash,
            scenario=name,
            cases=len(cfgs),
            records=records,
            execution=ex,
            results_sha256=run.sha256(stage / "results.bin"),
        )
    require(
        receipt["study_sha256"] == study_hash and receipt["scenario"] == name, "wrong saved group"
    )
    ex = receipt["execution"]
    work = Path(ex["result_dir"])
    actual = run.read_json(verified(Path(ex["command"][-1]), ex["plan_sha256"]))
    summary = run.read_json(verified(work / "summary.json", ex["summary_sha256"]))
    require(
        actual == dict(inputs, output_dir=str(work), resume=actual["resume"])
        and summary["observed_bars_v1"] is True
        and bool(summary.get(RELEASE)) == (mode == "release"),
        "additional change in matched experiment",
    )
    audit_group(
        stage, receipt, study, cfgs, inputs["selection_features"], 30, 60, "continuous", order
    )
    if mode == "ordinary":
        old = PARENT / "observed-v2/runs/continuous" / order / "verified.json"
        prev = run.read_json(verified(old, study["references"][order]))["execution"]
        olddir = Path(prev["result_dir"])
        oldsum = run.read_json(verified(olddir / "summary.json", prev["summary_sha256"]))
        (archived,) = engine_results(olddir, oldsum)
        require(
            next(iter(engine_results(work, summary))) == archived,
            "A differs from the full archived control frame",
        )
    if not stamp.exists():
        run.write_json(stamp, receipt)
    return run.sha256(stamp)


def execute(root: Path) -> None:
    with run.HeavyJobLock():
        if (root / "replays.json").exists():
            saved = run.read_json(root / "replays.json")
            verified(root / "study.json", saved["study_sha256"])
            require(
                saved["status"] == "VERIFIED"
                and saved["cases"] == 8
                and set(saved["groups"]) == set(GROUPS),
                "incomplete replay receipt",
            )
            for name, digest in saved["groups"].items():
                verified(root / "runs" / name / "verified.json", digest)
                require(group(root, name) == digest, "saved replay differs")
            return
        study = prepare(root)
        frozen_runner = root / "runner.py"
        if not frozen_runner.exists():
            frozen_runner.write_bytes(Path(__file__).read_bytes())
        verified(frozen_runner, study["runner"])
        run.LIMITS, run._ACTIVE_JOB_ROOT = study["limits"], root
        started = time.time()
        done: dict[str, str] = {}
        run.write_json(
            root / "progress.json",
            dict(status="RUNNING", groups=list(GROUPS), verified=done, started=started),
        )
        try:
            with ProcessPoolExecutor(
                max_workers=len(GROUPS), mp_context=multiprocessing.get_context("fork")
            ) as pool:
                jobs = {pool.submit(group, root, name): name for name in GROUPS}
                for job in as_completed(jobs):
                    done[jobs[job]] = job.result()
                    run.write_json(
                        root / "progress.json",
                        dict(status="RUNNING", groups=list(GROUPS), verified=done, started=started),
                    )
        except BaseException as err:
            run.write_json(
                root / "progress.json",
                dict(status="FAILED", verified=done, error=str(err), started=started),
            )
            raise
        run.write_json(
            root / "replays.json",
            dict(
                status="VERIFIED",
                study_sha256=run.sha256(root / "study.json"),
                groups=done,
                started=started,
                ended=time.time(),
                cases=8,
            ),
        )
        run.write_json(
            root / "progress.json",
            dict(status="REPLAYS_VERIFIED", groups=list(GROUPS), verified=done, started=started),
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    execute(parser.parse_args().root.resolve(strict=True))
