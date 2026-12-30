"""Replay the frozen 72-strategy LIMIT study in four matched, resumable groups."""

from __future__ import annotations

import argparse
import fcntl
import json
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.delist_calendar import MODES, compile_calendar, payload
from scripts.delist_report import report
from scripts.mr_inputs import CALENDAR_NAMES, write_calendar_json
from scripts.research_accounting_output import require
from scripts.research_sweep_matrix import _digest
from scripts.results_accounting import verified
from scripts.run_stability import replay
from scripts.token_units import CALENDAR, _features, token_events

Row = dict[str, Any]
PARENT = Path("/opt/grid-runs/unit-rerun-72-20261218")
INVENTORY = Path("/opt/grid-runs/unit-audit-20261218/scan/sources.jsonl")
BATCH_SHA = "48aaf54aa10f09338740a40e83c5bd496e1d24dd3591adfe6349dba47e0913d0"
RESULT_SHA = "ce6d91a2d4e8846a5d25b31682b120c6123f209aa3b00f6800c5645346b65d5e"
GROUPS = (
    ("observed-r60-1", "observed-r30-1", "original30-r60-3"),
    ("observed-r15-1", "original30-r60-2"),
    ("complete-r15-1", "complete-r60-1", "original30-r60-4"),
    ("original30-r60-1a", "original30-r60-1b"),
)
PERIODS = ("24-olhc", "24-ohlc", "12-olhc", "12-ohlc")


def schedule(packets: list[Row]) -> list[list[tuple[Row, str]]]:
    by_name = {p["name"]: p for p in packets}
    groups = []
    seen = set()
    for suffixes in GROUPS:
        group: list[tuple[Row, str]] = []
        members = set()
        for suffix in suffixes:
            reference = by_name[f"24-olhc-{suffix}"]["labels"]
            for period in PERIODS:
                packet = by_name[f"{period}-{suffix}"]
                labels = packet["labels"]
                require(packet["period"] == period and labels == reference, "unmatched labels")
                for label in labels:
                    require((period, label) not in seen, "duplicate case")
                    seen.add((period, label))
                    members.add(label)
                group.extend((packet, mode) for mode in MODES)
        require(10 <= len(members) <= 20, "invalid series size")
        groups.append(group)
    require(len(seen) == 288 and len(by_name) == len(packets) == 40, "incomplete inventory")
    return groups


def audit(folder: Path, mode: str, digest: str) -> list[Row]:
    from scripts.delist_audit import verify

    receipt = run.read_json(folder / "verified.json")
    verified(folder / "plan.json", receipt["plan_sha256"])
    verified(folder / "engine/summary.json", receipt["summary_sha256"])
    require(receipt["summary"]["delistings_v1"]["sha256"] == digest, "wrong calendar")
    rows = verify(folder)
    require(all(row["mode"] == mode for row in rows), "mode mismatch")
    return rows


def freeze(path: Path, data: Row) -> None:
    if path.exists():
        require(run.read_json(path) == data, f"changed study input {path}")
    elif path.name in CALENDAR_NAMES:
        write_calendar_json(path, data)
    else:
        run.write_json(path, data)


def study(root: Path) -> None:
    run_dir = root / "runs"
    run_dir.mkdir(exist_ok=True)
    (root / "rank-checks").mkdir(exist_ok=True)
    binary = root / "tools/grid_backtest"
    batches = run.read_json(verified(PARENT / "batches.json", BATCH_SHA))
    parent = run.read_json(verified(PARENT / "study.json", batches["study_sha256"]))
    inputs = json.loads(verified(PARENT / "inputs.json", parent["inputs_sha256"]).read_bytes())
    verified(CALENDAR, parent["calendar_sha256"])
    units = token_events(inputs)
    previous = json.loads(verified(PARENT / "results.json", RESULT_SHA).read_bytes())
    prior = {(r["period"], r["label"]): r for r in previous}
    groups = schedule(batches["batches"])
    calendar = compile_calendar(root / "sources", INVENTORY, inputs)
    freeze(root / "calendar.json", calendar)
    bindings = {mode: payload(calendar, inputs, mode) for mode in MODES}
    require(len(inputs) == 5212 and len(prior) == 288 and len(units) == 314, "invalid study")
    require(len(bindings["stop_only"]["events"]) == 583, "unexpected calendar")
    freeze(
        root / "study.json",
        dict(
            schema="grid-delist-study-v1",
            parent=str(PARENT),
            parent_sha256=batches["study_sha256"],
            batches_sha256=BATCH_SHA,
            prior_sha256=RESULT_SHA,
            binary_sha256=run.sha256(binary),
            calendar_sha256=_digest(calendar),
            modes_sha256={m: _digest(b) for m, b in bindings.items()},
            gate59_sha256=run.sha256(root / "gate59.json"),
            groups=[list(g) for g in GROUPS],
            limits=parent["limits"],
            modes=list(MODES),
            periods=list(PERIODS),
            comparisons=864,
        ),
    )
    started = time.time()
    if (root / "status.json").exists():
        started = run.read_json(root / "status.json")["started"]
    results: list[Row] = []
    packets = {p["name"] + "-" + m: len(p["labels"]) for group in groups for p, m in group}

    def progress(state: str, **kw: Any) -> None:
        done = sum(n for k, n in packets.items() if (run_dir / k / "verified.json").is_file())
        run.write_json(
            root / "status.json",
            dict(
                status=state,
                started=started,
                updated=time.time(),
                completed=done,
                total=864,
                audited=len(results),
                **kw,
            ),
        )
        print(time.ctime(), state, done, len(results), kw, flush=True)

    def make_plan(p: Row, mode: str, name: str) -> Row:
        features = PARENT / "features" / p["cache"]
        limits = dict(
            parent["limits"], rss_bytes=(12 if p["cache"] == "original30" else 18) * 2**30
        )
        job = dict(
            p["settings"],
            configurations=p["configurations"],
            sources=inputs,
            token_units_v1=units,
            delistings_v1=bindings[mode],
            resume=False,
            output_dir=str(run_dir / name / "engine"),
            checkpoint_seconds=180,
            threads=min(8, len(p["labels"])),
            audit_threads=5,
            runtime_limits=limits,
        )
        job["selection_features"] = _features(
            job, features / "plan.json", features / "receipt.json"
        )
        return job

    try:
        for number, group in enumerate(groups, 1):
            with ProcessPoolExecutor(max_workers=4) as pool:
                pending = []
                for index in range(0, len(group), 4):
                    chunk = {p["name"] + "-" + m: (p, m) for p, m in group[index : index + 4]}
                    plans = {k: make_plan(p, m, k) for k, (p, m) in chunk.items()}
                    progress("RUNNING", series=number, active=list(plans))
                    while True:
                        try:
                            replay(run_dir, binary, plans, readers=4)
                            break
                        except BlockingIOError:
                            progress("WAITING_FOR_RESEARCH_LOCK", series=number)
                            time.sleep(15)
                    for k, (p, m) in chunk.items():
                        pending.append(
                            (k, p, pool.submit(audit, run_dir / k, m, _digest(bindings[m])))
                        )
                progress("AUDITING", series=number)
                for name, packet, future in pending:
                    rows = future.result()
                    for row, label in zip(rows, packet["labels"], strict=True):
                        old = prior[packet["period"], label]
                        require(old["config_id"] == row["config_id"], "changed strategy")
                        row.update(
                            label=label,
                            period=packet["period"],
                            packet=name,
                            prior_pct=old["monthly_rp_pct"],
                        )
                    run.write_json(root / "checks" / (name + ".json"), rows)
                    results.extend(rows)
            run.write_json(root / "results.json", results)
            report(root, results, final=number == len(groups))
            progress("SERIES_COMPLETE", series=number)
        progress("COMPLETE")
    except BaseException as error:
        progress("STOPPED", error=str(error))
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    root = parser.parse_args().root.resolve()
    require(root.parent == PARENT.parent and root.name.startswith("delist-"), "invalid output")
    with (root / "run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if (
            not (root / "status.json").exists()
            or run.read_json(root / "status.json")["status"] != "COMPLETE"
        ):
            study(root)
        # A failed publication is retried against the verified files, never by replaying trades.
        from scripts.auto_publish_gallery import publish_completed

        publish_completed(root)


if __name__ == "__main__":
    main()
