"""Run the registered 4,096-setting GRID study in 256 paired native packets."""

from __future__ import annotations

import argparse
import difflib
import multiprocessing as mp
import os
import shutil
import signal
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts import run_tp_minute as replay
from scripts.build_results_gallery import verify_comparison
from scripts.research_accounting_output import require
from scripts.research_sweep_matrix import _digest
from scripts.results_accounting import verified
from scripts.risk_factorial_budget import (
    SELECTED_DIR,
    SELECTED_SCHEMA,
    TIMED_DIR,
    Budget,
    Selection,
    TimeBudgetReached,
    collect,
    load_selection,
    prepare,
)
from scripts.risk_factorial_design import (
    BASES,
    REF,
    Base,
    choose,
    configuration,
    historical,
    packets,
    study,
)
from scripts.risk_factorial_report import final_report, get_bin, packet, wave_report
from scripts.run_global_tp_release import ORDERS, save_binary
from scripts.run_tp_buy_grace import PARENT, PARENT_SHA, verify_inputs
from scripts.run_tp_exit_repricing import descriptor
from scripts.tp_minute_report import coverage

Row = dict[str, Any]


def seal(root: Path) -> None:
    """Capture tested research code and bind this build to its verified predecessor."""
    src = Path(__file__).resolve().parents[1]
    evidence = (
        "admission-tests.log",
        "archived-accounting.json",
        "ctest.log",
        "ruff.log",
        "mypy.log",
    )
    require(
        "100% tests passed, 0 tests failed" in (root / "ctest.log").read_text()
        and " passed" in (root / "admission-tests.log").read_text()
        and not any(
            term in (root / "admission-tests.log").read_text().lower()
            for term in ("failed", "skipped", "error")
        )
        and (root / "ruff.log").read_text().strip() == "All checks passed!"
        and (root / "mypy.log").read_text().startswith("Success: no issues")
        and run.read_json(root / "archived-accounting.json")["status"] == "VERIFIED",
        "missing acceptance evidence",
    )
    old_study = run.read_json(
        verified(
            PARENT / "study.json",
            run.read_json(verified(PARENT / "publication.json", PARENT_SHA))["study_sha256"],
        )
    )
    original = run.read_json(verified(PARENT / "validation.json", old_study["validation_sha256"]))
    native = {
        str(p.relative_to(root / "native")): run.sha256(p)
        for p in sorted((root / "native").rglob("*"))
        if p.is_file()
    }
    require(
        native.keys() == original["native"].keys()
        and [k for k in native if native[k] != original["native"][k]] == ["sweep.cpp"],
        "unexpected difference from the admitted wide build",
    )
    old = verified(PARENT / "native/sweep.cpp", original["native"]["sweep.cpp"])
    diff = "".join(
        difflib.unified_diff(
            old.read_text().splitlines(True),
            (root / "native/sweep.cpp").read_text().splitlines(True),
            fromfile="a/sweep.cpp",
            tofile="b/sweep.cpp",
        )
    )
    patch = root / "rank-review.patch"
    if not patch.exists():
        patch.write_text(diff)
    require(patch.read_text() == diff, "native patch differs")
    replay.freeze(
        root / "validation.json",
        dict(
            status="VERIFIED",
            parent=PARENT_SHA,
            native=native,
            patch_sha256=run.sha256(patch),
            binary=descriptor(root / "build/grid_backtest"),
            evidence={k: run.sha256(root / k) for k in evidence},
            tests={
                p.name: run.sha256(p)
                for p in sorted((src / "tests/research").glob("test_*.py"))
                if p.name
                in (
                    "test_risk_factorial.py",
                    "test_rank_exit.py",
                    "test_buy_age_study.py",
                    "test_rank_exit_report.py",
                    "test_turnover_days.py",
                    "test_tp_buy_grace.py",
                    "test_tp_adaptive.py",
                    "test_tp_fast_bayes.py",
                    "test_results_gallery.py",
                )
            },
        ),
    )
    freeze_controller(src, root, root / "validation.json")


def freeze_controller(src: Path, root: Path, validation: Path) -> None:
    dst = root / "controller-source"
    files = sorted(
        [
            *src.joinpath("scripts").rglob("*.py"),
            *src.joinpath("src").rglob("*.py"),
            src / "uv.lock",
            src / "pyproject.toml",
        ]
    )
    hashes = {}
    for f in files:
        relative = f.relative_to(src)
        target = dst / relative
        sha = run.sha256(f)
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, target)
        verified(target, sha)
        hashes[str(relative)] = sha
    replay.freeze(
        root / "runner.json",
        dict(
            directory=str(dst),
            files=hashes,
            python=sys.version,
            validation=descriptor(validation),
        ),
    )


def snapshot(root: Path) -> str:
    path = root / "runner.json"
    meta = run.read_json(path)
    current = Path(__file__).resolve().parents[1]
    require(
        current == Path(meta["directory"]) and bool(meta["files"]),
        "runner is outside its frozen snapshot",
    )
    for name, sha in meta["files"].items():
        verified(current / name, sha)
    return run.sha256(path)


def waves(root: Path, count: int = 16) -> list[Path]:
    return [root / f"wave-{i:02d}" for i in range(1, count + 1)]


def report_progress(
    root: Path,
    completed: int,
    times: list[float],
    status: str,
    *,
    budget: Selection | None = None,
    **extra: Any,
) -> None:
    # Only complete, uninterrupted paired packets are rate samples.
    n = sum(times) / len(times) if len(times) >= 4 else None
    total = budget.configurations if budget else 4096
    total_packets = total // 16
    run.write_json(
        root / "progress.json",
        dict(
            status=status,
            updated_unix=int(time.time()),
            total=total,
            configurations_verified=completed * 16,
            trajectories_verified=completed * 32,
            paired_packets_verified=completed,
            paired_packets_total=total_packets,
            clean_packets=len(times),
            seconds_per_paired_packet=n,
            estimated_remaining_compute_hours=(total_packets - completed) * n / 3600
            if n is not None
            else None,
            **(
                dict(
                    budget.progress_fields(),
                    projected_compute_hours_from_initial_rate=(total_packets - completed)
                    * budget.packet_seconds
                    / 3600,
                )
                if budget
                else {}
            ),
            **extra,
        ),
    )


def drive(root: Path, stop: Any, budget: Selection | None = None) -> None:
    timed = budget if isinstance(budget, Budget) else None
    runner_sha = snapshot(root) if budget is None else None
    parent = run.read_json(PARENT / "study.json")
    run.LIMITS = parent["limits"]
    run._ACTIVE_JOB_ROOT = root
    run.check_resources(run.resource_observation(root, os.getpid()), run.LIMITS)
    verify_inputs(root, parent)
    controls, history = historical()
    if runner_sha is not None:
        st = study(root, controls, runner_sha)
    else:
        st = run.read_json(root / "study.json")
        require(
            st["binary"] == descriptor(root / "build/grid_backtest")
            and st["controls"] == controls
            and st["input_sha256"] == run.sha256(root / "input-verification.json")
            and st["validation_sha256"] == run.sha256(root / "validation.json"),
            "bounded controller cannot reuse this native study",
        )
    c = coverage(st["daily_coverage"])
    require(
        sum(bool(v[0]) for venue in c["venues"].values() for v in venue) == 150,
        "unexpected number of covered exchange-months",
    )
    done: set[Base] = set()
    ctr: Row = {}
    elapsed: list[float] = []
    completed = 0
    study_hash = run.sha256(root / "study.json")
    selected_waves = waves(root, budget.wave_count if budget else 16)
    for num, wave in enumerate(selected_waves, 1):
        if timed and num > 1 and not (wave / "decision.json").exists():
            timed.admit(elapsed, 16, time.time())
        if stop.is_set():
            raise InterruptedError("stopped between waves")
        wave.mkdir(exist_ok=True)
        decision_file = wave / "decision.json"
        if decision_file.exists():
            decision = run.read_json(decision_file)
            require(
                decision["training_sha256"] == _digest(history)
                and decision["wave"] == num
                and decision["study_sha256"] == study_hash,
                "sealed choice does not match prefix",
            )
        else:
            decision = replay.freeze(
                decision_file, dict(choose(history, done, controls, num), study_sha256=study_hash)
            )
        bases = [tuple(b) for b in decision["bases"]]
        require(
            len(bases) == len(set(bases)) == 32
            and not done.intersection(bases)
            and set(bases) <= set(BASES),
            "repeated or unknown base",
        )
        arms = packets(bases, controls, num)
        keys = {arm + "/once60": rows for arm, rows in arms.items()}
        refs = {
            arm + "/" + o: st["references"][arm.partition("-")[0][1:] + "/" + o]
            for arm in arms
            for o in ORDERS
        }
        manifest = wave / "study.json"
        replay.freeze(
            manifest,
            dict(
                study_sha256=study_hash,
                decision_sha256=run.sha256(decision_file),
                arms=list(arms),
                configs=keys,
                references=refs,
                binary=st["binary"],
                records=st["records"],
            ),
        )
        mh = run.sha256(manifest)
        groups: Row = {}
        summaries = []
        folder = wave / "packets"
        folder.mkdir(exist_ok=True)
        # Reference-mode results released for the next wave contain exactly the first twelve months.
        new_prefix: Row = {}
        for arm, cases in arms.items():
            if stop.is_set():
                raise InterruptedError("stopped at a verified packet")
            label = f"{arm}/once60"
            both = [label + "/" + o for o in ORDERS]
            receipt = folder / f"{arm}.json"
            if not receipt.exists():
                if timed:
                    timed.admit(elapsed, 1, time.time())
                obs = run.resource_observation(root, os.getpid())
                run.check_resources(obs, st["limits"])
                report_progress(
                    root,
                    completed,
                    elapsed,
                    "RUNNING",
                    budget=budget,
                    wave=num,
                    packet=arm,
                    active={
                        o: str(wave / "runs" / key / "progress.json")
                        for o, key in zip(ORDERS, both, strict=True)
                    },
                    measured_resources=obs,
                )
                fresh = all(not (wave / "runs" / key / "active.json").exists() for key in both)
                t = time.monotonic()
                batch: Row = {}
                with ProcessPoolExecutor(max_workers=2, mp_context=mp.get_context("fork")) as pool:
                    futures = {pool.submit(replay.group, wave, key, manifest): key for key in both}
                    try:
                        timeout = max(0.0, timed.compute_deadline - time.time()) if timed else None
                        for f in as_completed(futures, timeout=timeout):
                            batch[futures[f]] = f.result()
                    except TimeoutError as exc:
                        stop.set()
                        for f in futures:
                            f.cancel()
                        if timed and time.time() >= timed.compute_deadline:
                            raise TimeBudgetReached("native compute cutoff reached") from exc
                        raise
                    except BaseException:
                        stop.set()
                        for f in futures:
                            f.cancel()
                        raise
                data = packet(wave, arm, cases, batch, st, c)
                binary = folder / f"{arm}.bin"
                save_binary(binary, data)
                replay.freeze(
                    receipt,
                    dict(
                        manifest=mh,
                        cases=[x["id"] for x in cases],
                        groups=batch,
                        data=descriptor(binary),
                        wall_seconds=time.monotonic() - t,
                        clean_packet=fresh,
                        records_per_trajectory=st["records"],
                    ),
                )
            proof = run.read_json(receipt)
            require(
                proof["manifest"] == mh
                and proof["cases"] == [x["id"] for x in cases]
                and set(proof["groups"]) == set(both)
                and proof["records_per_trajectory"] == st["records"],
                "packet receipt does not match frozen conditions",
            )
            for key, sha in proof["groups"].items():
                verified(wave / "runs" / key / "verified.json", sha)
            data = get_bin(proof["data"])
            require(set(data["scores"]) == set(proof["cases"]), "binary result roster differs")
            if st["control"] in data["scores"]:
                ctr = data["scores"][st["control"]]
            for b in bases:
                cid = configuration(b, *REF)["id"]
                if cid in data["monthly"]:
                    require(cid not in new_prefix, "duplicated reference path")
                    new_prefix[cid] = {o: data["monthly"][cid][o][:12] for o in ORDERS}
            groups.update(proof["groups"])
            summaries.append(proof["data"])
            if proof["clean_packet"]:
                elapsed.append(proof["wall_seconds"])
            completed += 1
            report_progress(
                root, completed, elapsed, "PACKET_VERIFIED", budget=budget, wave=num, packet=arm
            )
        require(len(new_prefix) == 32 and bool(ctr), "missing controls or reference-mode training")
        for cid, prefix in new_prefix.items():
            if cid in history:
                for o in ORDERS:
                    # The two oldest controls predate daily bits. All original monthly fields agree.
                    require(
                        all(
                            all(m2.get(k) == v for k, v in m1.items())
                            for m1, m2 in zip(history[cid][o], prefix[o], strict=True)
                        ),
                        "historical first-year observations changed",
                    )
            history[cid] = prefix
        if not (wave / "streamlit-publication.json").is_file():
            report_progress(root, completed, elapsed, "PUBLISHING_WAVE", budget=budget, wave=num)
            wave_report(wave, groups, summaries, ctr, st["control"])
        else:
            saved = run.read_json(wave / "streamlit-publication.json")
            verified(wave / "publication.json", saved["publication"]["sha256"])
            verify_comparison(wave / "publication.json", run.read_json(wave / "publication.json"))
        done.update(bases)
    if budget is not None:
        require(
            completed * 16 == budget.configurations and len(done) * 8 == budget.configurations,
            "bounded design incomplete",
        )
        finish_budget(root, budget, None)
        return
    require(completed == 256 and done == set(BASES), "factorial is incomplete")
    report_progress(root, completed, elapsed, "FINAL_AUDIT")
    folder = root / "final-inputs"
    folder.mkdir(exist_ok=True)
    require(
        verify_inputs(folder, parent) == run.read_json(root / "input-verification.json"),
        "source identity changed",
    )
    if not (root / "publication.json").exists():
        final_report(root, st, waves(root))
    require(
        run.read_json(root / "publication.json")["status"] == "VERIFIED",
        "missing final publication",
    )
    report_progress(
        root, completed, elapsed, "PUBLISHED", publication=descriptor(root / "publication.json")
    )


def finish_budget(root: Path, budget: Selection, reason: str | None) -> None:
    st = run.read_json(root / "study.json")
    out = budget.directory
    selected, design, other, times = collect(root, budget, st)
    count = len(design)
    verified_count = count + sum(p["configurations"] for p in other)
    require(
        verified_count <= budget.configurations
        and (
            (isinstance(budget, Budget) and reason is not None)
            or (reason is None and not other and count == budget.configurations)
        ),
        "completion differs from requested selection",
    )
    evidence = dict(
        requested=budget.configurations,
        published_configurations=count,
        verified_configurations=verified_count,
        other_verified_packets=other,
        limited_by_time=count < budget.configurations,
        policy=descriptor(out / "policy.json"),
        reason=reason,
    )
    if selected:
        final_study = replay.freeze(
            out / "study.json",
            dict(
                st,
                schema="grid-risk-factorial-bounded-v1"
                if isinstance(budget, Budget)
                else SELECTED_SCHEMA,
                design=design,
                requested_configurations=budget.configurations,
                parent_study=descriptor(root / "study.json"),
                **{
                    (
                        "timing_policy" if isinstance(budget, Budget) else "selection_policy"
                    ): evidence["policy"]
                },
                runner_sha256=run.sha256(out / "runner.json"),
                wave_decisions=[descriptor(w / "decision.json") for w in selected],
            ),
        )
        report_progress(root, verified_count // 16, times, "FINAL_AUDIT", budget=budget)
        folder = out / "final-inputs"
        folder.mkdir(exist_ok=True)
        require(
            verify_inputs(folder, run.read_json(PARENT / "study.json"))
            == run.read_json(root / "input-verification.json"),
            "source identity changed",
        )
        if not (out / "publication.json").exists():
            final_report(out, final_study, selected)
        pub = run.read_json(out / "publication.json")
        require(
            pub["configurations"] == count
            and pub["trajectories"] == 2 * count
            and pub["study"] == descriptor(out / "study.json"),
            "bounded publication differs",
        )
        evidence["publication"] = descriptor(out / "publication.json")
    status = "PUBLISHED" if count == budget.configurations else "TIME_BUDGET_REACHED"
    replay.freeze(out / "outcome.json", dict(evidence, status=status))
    report_progress(
        root,
        verified_count // 16,
        times,
        status,
        budget=budget,
        published_configurations=count,
        outcome=descriptor(out / "outcome.json"),
    )


def execute(root: Path, bounded: bool = False, selected: bool = False) -> None:
    budget = None
    if bounded or selected:
        budget = load_selection(
            root, snapshot(root / (TIMED_DIR if bounded else SELECTED_DIR)), timed=bounded
        )
    timed = budget if isinstance(budget, Budget) else None
    if budget is not None:
        outcome = budget.directory / "outcome.json"
        if outcome.exists():
            result = run.read_json(outcome)
            require(
                result["policy"] == descriptor(budget.directory / "policy.json")
                and (
                    (
                        result["status"] == "PUBLISHED"
                        and result["published_configurations"]
                        == result["verified_configurations"]
                        == budget.configurations
                        and "publication" in result
                    )
                    or (timed is not None and result["status"] == "TIME_BUDGET_REACHED")
                ),
                "unbound completed budget",
            )
            if "publication" in result:
                verified(Path(result["publication"]["path"]), result["publication"]["sha256"])
            return
    if timed:
        # The legacy timed mode also respects its deadline across explicit restarts.
        remaining = timed.deadline - time.time() - 60
        if remaining <= 0:
            raise TimeBudgetReached("absolute deadline reached")
        signal.signal(signal.SIGALRM, signal.SIG_DFL)
        signal.setitimer(signal.ITIMER_REAL, remaining)
    stop = mp.get_context("fork").Event()
    replay._STOP = stop
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    with ExitStack() as stack:
        while not stop.is_set():
            try:
                stack.enter_context(run.HeavyJobLock())
                break
            except BlockingIOError:
                if timed and time.time() >= timed.compute_deadline:
                    raise TimeBudgetReached(
                        "time budget expired while waiting for the lock"
                    ) from None
                stop.wait(5)
        if stop.is_set():
            raise InterruptedError("stopped while queued")
        if timed and time.time() >= timed.compute_deadline:
            finish_budget(root, timed, "compute deadline reached before resumption")
            return
        try:
            drive(root, stop, budget)
        except TimeBudgetReached as exc:
            if not timed:
                raise
            finish_budget(root, timed, str(exc))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    controls = parser.add_mutually_exclusive_group()
    controls.add_argument("--seal", action="store_true")
    controls.add_argument("--seal-20h-start", type=int, metavar="ORIGINAL_START_UNIX")
    controls.add_argument("--bounded", action="store_true")
    controls.add_argument(
        "--seal-selected",
        action="store_true",
        help="freeze the two-wave selection without a deadline",
    )
    controls.add_argument("--selected", action="store_true", help="complete both selected waves")
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    if args.seal_20h_start is not None or args.seal_selected:
        out = root / (SELECTED_DIR if args.seal_selected else TIMED_DIR)
        freeze_controller(Path(__file__).resolve().parents[1], out, root / "validation.json")
        old = run.read_json(root / "runner.json")["files"]
        new = run.read_json(out / "runner.json")["files"]
        allowed = {
            "scripts/run_risk_factorial.py",
            "scripts/risk_factorial_report.py",
            "scripts/risk_factorial_budget.py",
        }
        require(
            {k: v for k, v in old.items() if k not in allowed}
            == {k: v for k, v in new.items() if k not in allowed},
            "native replay dependency changed",
        )
        prepare(root, args.seal_20h_start, run.sha256(out / "runner.json"))
        return
    if args.seal:
        seal(root)
        return
    try:
        execute(root, args.bounded, args.selected)
    except TimeBudgetReached as exc:
        if not args.bounded:
            raise
        run.write_json(
            root / "budget-20h" / "time-limit.json",
            dict(status="TIME_BUDGET_REACHED", reason=str(exc), updated_unix=int(time.time())),
        )
    except BaseException as exc:
        path = root / "progress.json"
        previous = run.read_json(path) if path.exists() else {}
        status = (
            "INTERRUPTED" if isinstance(exc, (InterruptedError, KeyboardInterrupt)) else "FAILED"
        )
        run.write_json(
            path, dict(previous, status=status, error=str(exc), updated_unix=int(time.time()))
        )
        raise


if __name__ == "__main__":
    main()
