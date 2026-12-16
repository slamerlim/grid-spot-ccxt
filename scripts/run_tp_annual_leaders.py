"""Append the frozen annual leaders to the two-year study using the same native worker."""

from __future__ import annotations

import argparse
import multiprocessing as mp
import signal
import subprocess
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts import run_tp_minute as replay
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.run_global_tp_release import ORDERS, read_binary
from scripts.tp_annual_leaders import PARENT, prepare

Row = dict[str, Any]


def allocation(study: Row, reused: Row) -> Row:
    grouped: dict[tuple[str, str], list[str]] = defaultdict(list)
    for token, case in sorted(study["cases"].items()):
        if token not in reused:
            grouped[case["plan"], case["policy"]].append(token)
    configs: Row = {}
    bindings: Row = {}
    refs: Row = {}

    def seal(batch: list[str], policy: str, signature: str) -> None:
        family = f"annual{len(configs):03d}"
        arm = family + "/" + policy
        configs[arm] = [study["cases"][t]["config"] for t in batch]
        bindings[arm] = {c["id"]: t for c, t in zip(configs[arm], batch, strict=True)}
        refs.update({family + "/" + o: study["templates"][signature] for o in ORDERS})

    for (signature, policy), tokens in sorted(grouped.items()):
        batch: list[str] = []
        ids: set[str] = set()

        for t in tokens:
            cid = study["cases"][t]["config"]["id"]
            if len(batch) == 16 or cid in ids:
                seal(batch, policy, signature)
                batch, ids = [], set()
            batch.append(t)
            ids.add(cid)
        if batch:
            seal(batch, policy, signature)
    require(
        sum(map(len, configs.values())) + len(reused) == len(study["cases"]),
        "supplementary execution batch lost configurations",
    )
    return dict(
        configs=configs,
        binding=bindings,
        references=refs,
        orders_from_group=True,
        binary=study["binary"],
        records=study["records"],
        reuse=reused,
    )


def parent_refs(st: Row) -> Row:
    receipt = run.read_json(PARENT / "report-receipt.json")
    pub = run.read_json(verified(PARENT / "publication.json", receipt["publication_sha256"]))
    require(
        pub["study_sha256"] == st["parent"]["sha256"] and pub["status"] == "VERIFIED",
        "different original two-year study",
    )
    result = read_binary(PARENT / "comparison.bin", receipt["files"]["comparison.bin"])
    reuse = {}
    for token, case in st["cases"].items():
        if not case["reuse"]:
            continue
        paths = result["evidence"][case["reuse"]]
        require(
            set(paths) == set(ORDERS)
            and all(
                p["config_id"] == case["config"]["id"]
                and pub["groups"][p["group"]] == p["receipt_sha256"]
                for p in paths.values()
            ),
            "invalid proposed parent reuse",
        )
        reuse[token] = {
            o: dict(
                root=str(PARENT),
                group=p["group"],
                receipt_sha256=p["receipt_sha256"],
                cid=p["config_id"],
                trade_hash=p["trade_hash"],
                pairs=p["pairs"],
            )
            for o, p in paths.items()
        }
    return reuse


def execute(root: Path) -> None:
    launch = run.read_json(root / "launch.json")
    st = run.read_json(verified(root / "study.json", launch["study_sha256"]))
    snapshot = Path(__file__).resolve().parents[1]
    for name, digest in launch["runner_files"].items():
        verified(snapshot / name, digest)
    verified(root / "test.log", launch["test_sha256"])
    verified(Path(st["parent"]["path"]), st["parent"]["sha256"])
    verified(Path(st["binary"]["path"]), st["binary"]["sha256"])
    if (root / "streamlit-publication.json").is_file() and run.read_json(
        root / "progress.json"
    ).get("status") == "PUBLISHED":
        return
    stop = mp.get_context("fork").Event()
    replay._STOP = stop
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    total = 2 * len(st["cases"])

    def update(status: str, **other: Any) -> None:
        run.write_json(root / "progress.json", dict(status=status, total=total, **other))

    update(
        "QUEUED",
        parent=str(PARENT),
        completed=0,
        bases=len(st["bases"]),
        eligible_parent_trajectories=2 * sum(bool(c["reuse"]) for c in st["cases"].values()),
    )
    while not stop.is_set():
        ps = run.read_json(PARENT / "progress.json")["status"]
        if ps not in ("PUBLISHED", "FAILED", "INTERRUPTED"):
            state = subprocess.run(
                [
                    "systemctl",
                    "show",
                    "-p",
                    "ActiveState",
                    "--value",
                    "grid-tp-sell-policy-24m-20261208-r2.service",
                ],
                text=True,
                capture_output=True,
                timeout=10,
                check=True,
            ).stdout.strip()
            if state not in ("failed", "inactive"):
                stop.wait(60)
                continue
        try:
            ctx = run.HeavyJobLock()
            ctx.__enter__()
            break
        except BlockingIOError:
            stop.wait(60)
    else:
        update("INTERRUPTED", completed=0)
        return
    try:
        run.LIMITS, run._ACTIVE_JOB_ROOT = st["limits"], root
        run.check_resources(run.resource_observation(root), run.LIMITS)
        manifest = root / "execution-plan.json"
        if manifest.exists():
            plan = run.read_json(manifest)
            require(
                plan["study_sha256"] == run.sha256(root / "study.json"), "changed queue manifest"
            )
        else:
            # A failed predecessor leaves its unverified cases for fresh execution here.
            reuse = parent_refs(st) if (PARENT / "streamlit-publication.json").is_file() else {}
            plan = replay.freeze(
                manifest, dict(allocation(st, reuse), study_sha256=run.sha256(root / "study.json"))
            )
        done: Row = {}
        keys = [arm + "/" + o for arm in plan["configs"] for o in ORDERS]
        completed = 2 * len(plan["reuse"])
        update("RUNNING", completed=completed, groups=done)
        with ProcessPoolExecutor(max_workers=3, mp_context=mp.get_context("fork")) as pool:
            jobs = {pool.submit(replay.group, root, key, manifest): key for key in keys}
            try:
                for job in as_completed(jobs):
                    key = jobs[job]
                    done[key] = job.result()
                    completed += len(plan["configs"][key.rsplit("/", 1)[0]])
                    update("RUNNING", completed=completed, groups=done)
            except BaseException:
                stop.set()
                for job in jobs:
                    job.cancel()
                raise
        require(completed == total, "incomplete trajectory receipts")
        replay.freeze(
            root / "runs-verified.json", dict(groups=done, execution_sha256=run.sha256(manifest))
        )
        update("VERIFYING", completed=completed)
        from scripts.tp_annual_leaders_report import publish

        publish(root, st, plan, done)
        update(
            "PUBLISHED",
            completed=completed,
            configurations=len(st["cases"]),
            finished_utc=int(time.time()),
        )
    finally:
        ctx.__exit__(None, None, None)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "run"))
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    root = args.root.resolve()
    if args.action == "prepare":
        prepare(root)
        return
    try:
        execute(root)
    except BaseException as err:
        p = root / "progress.json"
        before = run.read_json(p) if p.is_file() else {}
        run.write_json(
            p,
            dict(
                before,
                status="INTERRUPTED" if isinstance(err, InterruptedError) else "FAILED",
                error=str(err),
            ),
        )
        raise


if __name__ == "__main__":
    main()
