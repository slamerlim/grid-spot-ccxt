"""Collect the required GRID execution tapes with the approved engine and resumable receipts."""

from __future__ import annotations

import argparse
import multiprocessing as mp
import os
import signal
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts import run_tp_minute as replay
from scripts.portfolio_funding_design import ORDINARY, PARENT, PARENT_SHA, PARTNERS, PRIMARY
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.risk_factorial_report import get_bin
from scripts.run_global_tp_release import ORDERS
from scripts.run_tp_exit_repricing import descriptor
from scripts.sell_days_design import bound
from scripts.tp_adaptive_panel import monthly, source_frames
from scripts.tp_minute_report import coverage

Row = dict[str, Any]


def tape_ref(receipt: Row) -> Row:
    ex = receipt["execution"]
    directory = Path(ex["result_dir"])
    sm = run.read_json(verified(directory / "summary.json", ex["summary_sha256"]))
    tape = sm["portfolio_phases_v1"]
    require(
        tape["file"] == "series.bin" and (directory / "series.bin").stat().st_size == tape["bytes"],
        "invalid execution tape",
    )
    return descriptor(verified(directory / "series.bin", tape["sha256"]))


def static_batches(cat: Row) -> list[tuple[int, list[str]]]:
    books = cat["books"]
    priority = [k for p in cat["priority"] for k in p] + list(PARTNERS)
    ordered = list(dict.fromkeys(priority + sorted(books)))
    ordered = [k for k in ordered if k not in (PRIMARY, ORDINARY)]
    batches = []
    for mins in (60, 120):
        row = [k for k in ordered if books[k]["minutes"] == mins]
        require(all(books[k]["minutes"] in (60, 120) for k in ordered), "unknown cadence")
        # The first paired packet contains both priority comparisons wherever possible.
        for start in range(0, len(row), 24):
            batches.append((mins, row[start : start + 24]))
    return sorted(batches, key=lambda b: min(ordered.index(k) for k in b[1]))


def paired_group(root: Path, arm: str, manifest: Path, stop: Any) -> Row:
    groups = {}
    with ProcessPoolExecutor(max_workers=2, mp_context=mp.get_context("fork")) as pool:
        futures = {
            pool.submit(replay.group, root, f"{arm}/once60/{o}", manifest): o for o in ORDERS
        }
        try:
            for future in as_completed(futures):
                groups[futures[future]] = future.result()
        except BaseException:
            stop.set()
            raise
    return groups


def status(root: Path, stage: str, state: str, **extra: Any) -> None:
    run.write_json(
        root / (stage + "-progress.json"), dict(status=state, updated_epoch=time.time(), **extra)
    )


def prepare_capture(root: Path) -> None:
    """Prepare a fresh capture, or verify the frozen identity of an existing one."""
    from scripts.portfolio_funding_design import prepare
    from scripts.portfolio_funding_tapes import get_parent_tape, primary_observations, write_books
    from scripts.run_risk_factorial import freeze_controller
    from scripts.run_tp_buy_grace import verify_inputs

    root.mkdir(parents=True, exist_ok=True)
    plan = root / "capture-plan.json"
    if plan.exists():
        owner = run.read_json(plan)
        bound(owner["study"])
        verified(root / "runner.json", owner["runner_sha256"])
        return
    if not (root / "study.json").exists():
        prepare(root)
    st = run.read_json(root / "study.json")
    pub = run.read_json(verified(PARENT / "publication.json", PARENT_SHA))
    verify_inputs(root, run.read_json(bound(st["input_study"])))
    require(
        run.sha256(root / "input-verification.json") == st["input_evidence"]["sha256"],
        "raw input audit differs from the archived control",
    )
    book = get_bin(st["catalog"])["books"]
    primary = primary_observations(root, st)
    replay.freeze(root / "primary.json", primary)
    controls = {
        o: write_books(
            root, get_parent_tape(pub, o), o, {k: book[k] for k in (PRIMARY, ORDINARY)}, st["edges"]
        )
        for o in ORDERS
    }
    replay.freeze(root / "control-tapes.json", controls)
    freeze_controller(Path(__file__).resolve().parents[1], root, PARENT / "validation.json")
    replay.freeze(
        plan,
        dict(study=descriptor(root / "study.json"), runner_sha256=run.sha256(root / "runner.json")),
    )


def static_run(root: Path) -> None:
    from scripts.run_risk_factorial import snapshot

    owner = run.read_json(root / "capture-plan.json")
    require(snapshot(root) == owner["runner_sha256"], "capture controller changed")
    st = run.read_json(bound(owner["study"]))
    require(
        st["parent"] == descriptor(verified(PARENT / "publication.json", PARENT_SHA)),
        "wrong design parent",
    )
    cat = get_bin(st["catalog"])
    bound(st["binary"])
    require(
        st["input_evidence"]["sha256"] == run.sha256(root / "input-verification.json"),
        "source audit differs",
    )
    run.LIMITS, run._ACTIVE_JOB_ROOT = st["limits"], root
    stop = mp.get_context("fork").Event()
    replay._STOP = stop
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    batches = static_batches(dict(cat, priority=st["priority"]))
    cover = coverage(st["daily_coverage"])
    receipts = []
    completed = 0
    try:
        with run.HeavyJobLock():
            for i, (minutes, ids) in enumerate(batches):
                if stop.is_set():
                    raise InterruptedError("remaining books queued")
                run.check_resources(run.resource_observation(root, os.getpid()), st["limits"])
                arm = f"static-{i:02d}"
                folder = root / "packets" / arm
                folder.mkdir(parents=True, exist_ok=True)
                manifest = folder / "study.json"
                configs = [
                    dict(cat["books"][k]["config"], record_portfolio_phases_v1=True) for k in ids
                ]
                replay.freeze(
                    manifest,
                    dict(
                        parent=descriptor(root / "study.json"),
                        binary=st["binary"],
                        records=st["records"],
                        configs={arm + "/once60": configs},
                        references={
                            arm + "/" + o: st["references"][f"{minutes}/{o}"] for o in ORDERS
                        },
                    ),
                )
                status(
                    root,
                    "static",
                    "RUNNING",
                    packet=i + 1,
                    packets=len(batches),
                    completed_books=completed,
                    current_books=len(ids),
                    progress={
                        o: str(root / "runs" / arm / "once60" / o / "progress.json") for o in ORDERS
                    },
                )
                stamp = folder / "receipt.json"
                if not stamp.exists():
                    group = paired_group(root, arm, manifest, stop)
                    tapes = {}
                    for o in ORDERS:
                        key = arm + "/once60/" + o
                        rec = run.read_json(
                            verified(root / "runs" / key / "verified.json", group[o])
                        )
                        tapes[o] = tape_ref(rec)
                        found = set()
                        for f in source_frames(root, key, group[o]):
                            k = f["id"]
                            book = cat["books"][k]
                            ev = book["evidence"][o]
                            require(
                                k not in found
                                and (f["trade_hash"], f["pair_fingerprint"])
                                == (ev["trade_hash"], ev["pairs"])
                                and monthly(f, cover, 24) == book["monthly"][o],
                                "archived control disagrees: " + k,
                            )
                            found.add(k)
                        require(found == set(ids), "missing static tapes")
                    replay.freeze(
                        stamp,
                        dict(manifest=descriptor(manifest), ids=ids, groups=group, tapes=tapes),
                    )
                receipt = run.read_json(stamp)
                require(
                    receipt["manifest"] == descriptor(manifest) and receipt["ids"] == ids,
                    "incompatible captured group",
                )
                for o in ORDERS:
                    verified(
                        root / "runs" / arm / "once60" / o / "verified.json", receipt["groups"][o]
                    )
                    bound(receipt["tapes"][o])
                receipts.append(descriptor(stamp))
                completed += len(ids)
            replay.freeze(
                root / "static-capture.json",
                dict(
                    status="VERIFIED",
                    parent=descriptor(root / "study.json"),
                    reused=[PRIMARY, ORDINARY],
                    packets=receipts,
                ),
            )
            status(root, "static", "CAPTURED", completed_books=completed, reused=2)
    except BaseException as exc:
        status(
            root,
            "static",
            "PAUSED" if stop.is_set() else "STOPPED",
            error=str(exc),
            completed_books=completed,
        )
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--prepare", action="store_true", help="freeze the capture and control tapes"
    )
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    (prepare_capture if args.prepare else static_run)(args.root.resolve())
