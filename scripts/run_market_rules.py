"""Replay P12 and Q10 with two as-of rules policies against the published delisting controls."""

from __future__ import annotations

import argparse
import fcntl
import json
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

from scripts import delist_storage as storage
from scripts import research_sweep as run
from scripts.delist_storage_gate import STUDY_SHA
from scripts.research_accounting_output import require
from scripts.research_sweep_matrix import _digest
from scripts.results_accounting import verified
from scripts.run_delist_study import PERIODS, freeze
from scripts.run_stability import replay
from scripts.stability_metrics import _scientific_hash

Row = dict[str, Any]
SCHEMA = "grid-market-rules-study-v1"
PARENT = Path("/opt/grid-runs/delist-20261218")
PRIOR_SHA = "f3022181b470c22a6ac4adc485729a219cd023662745bbeaa21a4e71f6e15d3e"
PLANS = {
    "12-ohlc": "a49dde3fbb8a320e1c738c45ac86ac7720584007083c0f4de83c4dda93d15c57",
    "12-olhc": "58042c2defadfb7d9cea547db6280d25254cd83b1d8f9fd88241f84994d9a124",
    "24-ohlc": "f904817dc87bf8785b2612da73ad84cb399339b8c6cc61d58d05896f96ba45f2",
    "24-olhc": "9a6ae1e0fadea7f86db496606ff9c2021b2f890d3c9c42e307a933a7b77c7231",
}
LABELS = ("P12", "Q10")
POLICIES = ("B1", "B2")
MODE = "block_entries"
SUFFIX = "-observed-r60-1-" + MODE
TOTAL = len(PERIODS) * len(POLICIES) * len(LABELS)


def controls() -> dict[tuple[str, str], Row]:
    published = json.loads(verified(PARENT / "results.json", PRIOR_SHA).read_bytes())
    selected = {
        (r["period"], r["label"]): r
        for r in published
        if r["packet"] == r["period"] + SUFFIX and r["label"] in LABELS
    }
    require(len(selected) == TOTAL // len(POLICIES), "incomplete delisting controls")
    return selected


def manifest(root: Path, binary_sha: str) -> Row:
    # The four parent plans bind the same markets, delistings and conversions.
    # Check the compiler's evidence once, without copying it into each packet.
    source = PARENT / "runs" / ("24-ohlc" + SUFFIX) / "plan.json"
    plan = run.read_json(verified(source, PLANS["24-ohlc"]))
    digest = run.sha256(root / "calendar.json")
    calendar = run.read_json(verified(root / "calendar.json", digest))
    require(calendar.get("schema") == "market_rules_v1", "invalid market rules study")
    coverage = run.read_json(verified(root / "rule-coverage.json", calendar["coverage_sha256"]))
    inputs = coverage["inputs"]
    require(
        coverage["schema"] == "market_rules_coverage_v1"
        and calendar["inputs_sha256"] == _digest(inputs)
        and coverage["events_sha256"] == _digest(calendar["events"])
        and inputs["sources"] == _digest(plan["sources"])
        and inputs["units"] == _digest(plan["token_units_v1"])
        and inputs["delistings"] == _digest(plan["delistings_v1"]),
        "rules coverage differs from study inputs",
    )
    return dict(
        schema=SCHEMA,
        parent=str(PARENT),
        parent_sha256=STUDY_SHA,
        parent_plans=PLANS,
        prior_sha256=PRIOR_SHA,
        binary_sha256=binary_sha,
        calendar_sha256=digest,
        labels=list(LABELS),
        periods=list(PERIODS),
        policies=list(POLICIES),
        delisting_mode=MODE,
        comparisons=TOTAL,
    )


def make_plan(root: Path, period: str, policy: str, digest: str) -> Row:
    require(policy in POLICIES and period in PERIODS, "unknown rules scenario")
    source = PARENT / "runs" / (period + SUFFIX) / "plan.json"
    plan = run.read_json(verified(source, PLANS[period]))
    calendar = run.read_json(verified(root / "calendar.json", digest))
    require(
        plan.get("single_daily_v1") is True
        and "joint_daily_v1" not in plan
        and "shared_joint_right_v1" not in plan,
        "P12 and Q10 must be independent single strategies",
    )
    configs = [c for c in plan["configurations"] if c["id"] != "full-P10"]
    require(
        [c["id"] for c in configs] == ["full-" + label for label in LABELS]
        and plan["delistings_v1"]["mode"] == MODE
        and len(plan["sources"]) == 5212
        and bool(calendar["events"]),
        "unexpected control or empty rules calendar",
    )
    return dict(
        plan,
        schema="grid-research-sweep-plan-v2",
        configurations=configs,
        output_dir=str(root / "runs" / f"{period}-{policy}" / "engine"),
        market_rules_v1=dict(events=calendar["events"], sha256=digest, policy=policy),
        threads=len(configs),
        resume=False,
    )


def packet_hashes(folder: Path, study: Row, plan: Row) -> dict[str, str]:
    require((folder / "engine").resolve() == folder.absolute() / "engine", "linked packet")
    receipt = run.read_json(folder / "verified.json")
    actual = run.read_json(verified(folder / "plan.json", receipt["plan_sha256"]))
    summary = run.read_json(verified(folder / "engine/summary.json", receipt["summary_sha256"]))
    rules = summary["market_rules_v1"]
    require(
        actual == dict(plan, resume=actual["resume"], runtime_limits=actual["runtime_limits"])
        and receipt["exit_code"] == 0
        and receipt["cancelled"] is False
        and not receipt["resource_error"]
        and receipt["summary"] == summary
        and summary["status"] == "COMPLETE_DIAGNOSTIC"
        and not summary["duration_stopped"]
        and summary["audit"]["source_sha256_verified"] is True
        and summary["configuration_count"] == len(LABELS)
        and summary["plan_sha256"] == _scientific_hash(plan)
        and receipt["binary_sha256"] == summary["build_sha256"] == study["binary_sha256"]
        and rules["policy"] == plan["market_rules_v1"]["policy"]
        and rules["sha256"] == study["calendar_sha256"] == plan["market_rules_v1"]["sha256"]
        and rules["count"] == len(plan["market_rules_v1"]["events"])
        and summary["delistings_v1"]["mode"] == MODE,
        f"unverified rules packet {folder.name}",
    )
    files = {
        summary[k]["file"]: summary[k]["sha256"]
        for k in ("portfolio_phases_v1", "binary_configurations")
    }
    require(set(files) == set(storage.FINANCIAL), "wrong packet files")
    return files


def audit(root: Path, study: Row, period: str, policy: str) -> list[Row]:
    from scripts.market_rules_audit import verify

    name = f"{period}-{policy}"
    folder = root / "runs" / name
    plan = make_plan(root, period, policy, study["calendar_sha256"])
    hashes = packet_hashes(folder, study, plan)
    prior = controls()
    with storage.packet_files(folder) as data:
        rows: list[Row] = verify(data)
    for row, label in zip(rows, LABELS, strict=True):
        old = prior[period, label]
        require(
            old["config_id"] == row["config_id"]
            and row["mode"] == MODE
            and row["order"] == old["order"]
            and row["months"] == old["months"]
            and row["processed_records"] == old["processed_records"]
            and row["build_sha256"] == study["binary_sha256"]
            and row["series_sha256"] == hashes["series.bin"],
            "rules case differs from benchmark",
        )
        row.update(
            label=label, period=period, packet=name, policy=policy, prior_pct=old["monthly_rp_pct"]
        )
    run.write_json(root / "checks" / f"{name}.json", rows)
    storage.pack_packet(folder, hashes)
    return rows


def publication_packets(root: Path) -> dict[str, dict[str, str]]:
    """Admit only all eight matched, audited packets of this pilot."""
    status = run.read_json(root / "status.json")
    require(
        status["status"] == "COMPLETE"
        and status["completed"] == status["audited"] == status["total"] == TOTAL,
        "incomplete market rules pilot",
    )
    study = run.read_json(verified(root / "study.json", status["study_sha256"]))
    require(study == manifest(root, study["binary_sha256"]), "invalid market rules study")
    results = json.loads(verified(root / "results.json", status["results_sha256"]).read_bytes())
    prior = controls()
    checked = []
    hashes = {}
    for policy in POLICIES:
        for period in PERIODS:
            name = f"{period}-{policy}"
            plan = make_plan(root, period, policy, study["calendar_sha256"])
            hashes[name] = packet_hashes(root / "runs" / name, study, plan)
            rows = json.loads((root / "checks" / f"{name}.json").read_bytes())
            for row, label in zip(rows, LABELS, strict=True):
                old = prior[period, label]
                require(
                    row["config_id"] == old["config_id"]
                    and row["period"] == period
                    and row["label"] == label
                    and row["mode"] == MODE
                    and row["packet"] == name
                    and row["policy"] == policy
                    and row["prior_pct"] == old["monthly_rp_pct"]
                    and row["build_sha256"] == study["binary_sha256"]
                    and row["series_sha256"] == hashes[name]["series.bin"],
                    "wrong market rules comparison",
                )
            checked.extend(rows)
    require(results == checked and len(results) == TOTAL, "changed market rules checks")
    return hashes


def execute(root: Path, binary: Path) -> None:
    parent = run.read_json(verified(PARENT / "study.json", STUDY_SHA))
    gate = verified(PARENT / "gate59.json", parent["gate59_sha256"])
    freeze(root / "gate59.json", run.read_json(gate))
    study = manifest(root, run.sha256(binary))
    freeze(root / "study.json", study)
    (root / "rank-checks").mkdir(exist_ok=True)
    runs = root / "runs"
    runs.mkdir(exist_ok=True)
    status = root / "status.json"
    started = run.read_json(status)["started"] if status.exists() else time.time()
    results: list[Row] = []

    def progress(state: str, **extra: Any) -> None:
        completed = sum(
            len(LABELS)
            for policy in POLICIES
            for period in PERIODS
            if (runs / f"{period}-{policy}" / "verified.json").is_file()
        )
        run.write_json(
            status,
            dict(
                status=state,
                started=started,
                updated=time.time(),
                completed=completed,
                audited=len(results),
                total=TOTAL,
                **extra,
            ),
        )
        print(time.ctime(), state, completed, len(results), extra, flush=True)

    try:
        controls()
        # One memory-managed queue, longest periods first. A short packet
        # need not wait for every packet in the other policy to finish.
        plans = {
            f"{period}-{policy}": make_plan(root, period, policy, study["calendar_sha256"])
            for period in PERIODS
            for policy in POLICIES
        }
        while True:
            progress("RUNNING", active=list(plans))
            try:
                replay(runs, binary, plans, readers=4)
                break
            except BlockingIOError:
                progress("WAITING_FOR_RESEARCH_LOCK")
                time.sleep(15)
        with ProcessPoolExecutor(max_workers=4) as pool:
            pending = [
                pool.submit(audit, root, study, period, policy)
                for policy in POLICIES
                for period in PERIODS
            ]
            progress("AUDITING")
            for future in pending:
                results.extend(future.result())
                run.write_json(root / "results.json", results)
                progress("AUDITING")
        from scripts.market_rules_report import report

        require(len(results) == TOTAL, "incomplete pilot")
        report(root, results, final=True)
        progress(
            "COMPLETE",
            study_sha256=run.sha256(root / "study.json"),
            results_sha256=run.sha256(root / "results.json"),
        )
    except BaseException as error:
        progress("STOPPED", error=repr(error))
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--binary", type=Path, required=True)
    args = parser.parse_args()
    root = args.root.resolve()
    require(root.parent == PARENT.parent and root.name.startswith("rules-"), "invalid output")
    with (root / "run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if (
            not (root / "status.json").exists()
            or run.read_json(root / "status.json")["status"] != "COMPLETE"
        ):
            execute(root, args.binary.resolve())
        packets = publication_packets(root)
        for name, expected in packets.items():
            storage.check_packet(root / "runs" / name, expected)
        for name, expected in packets.items():
            storage.remove_checkpoints(root / "runs" / name, expected)
        from scripts.auto_publish_gallery import publish_completed

        publish_completed(root)


if __name__ == "__main__":
    main()
