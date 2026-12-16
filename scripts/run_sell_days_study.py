"""Run paired two-year GRID neighbors with executed-SELL diversification and no runtime cutoff."""

from __future__ import annotations

import argparse
import multiprocessing as mp
import os
import signal
import statistics
import time
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import ExitStack
from multiprocessing.synchronize import Event
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts import run_tp_minute as replay
from scripts.research_accounting_output import require
from scripts.research_sweep_matrix import _digest
from scripts.results_accounting import verified
from scripts.risk_factorial_report import get_bin, packet
from scripts.run_global_tp_release import ORDERS, save_binary
from scripts.run_risk_factorial import freeze_controller, snapshot
from scripts.run_tp_buy_grace import PARENT, verify_inputs
from scripts.run_tp_exit_repricing import descriptor
from scripts.sell_days_design import HOURS, PACKET, bound, candidates, case, catalog_ids, per_family
from scripts.sell_days_report import publish
from scripts.tp_minute_report import coverage

Row = dict[str, Any]


def seal(root: Path, review: Path) -> None:
    controls_doc = descriptor(review / "controls.json")
    gp = descriptor(review / "next-candidates.json")
    controls = run.read_json(bound(controls_doc))
    proposals = run.read_json(bound(gp))
    parent = run.read_json(bound(controls["study"]))
    selected = run.read_json(bound(parent["study"]))
    original = run.read_json(bound(selected["parent_study"]))
    anchors = controls["controls"]
    require(
        controls["equal_priority"] is True
        and len(anchors) == 2
        and set(anchors) == set(proposals)
        and parent["status"] == "VERIFIED"
        and parent["configurations"] == 512
        and selected["binary"] == original["binary"]
        and selected["references"] == original["references"],
        "two compatible published controls required",
    )
    known, index = catalog_ids()
    require(set(anchors) <= known, "archived controls absent")
    pool = {}
    for cid, ref in anchors.items():
        require(ref["configuration"]["id"] == cid, "wrong control identity")
        evidence = get_bin(ref["results"])["evidence"][cid]
        for o in ORDERS:
            receipt = run.read_json(bound(ref["receipts"][o]))
            require(
                receipt["records"] == original["records"]
                and evidence[o]["receipt_sha256"] == ref["receipts"][o]["sha256"],
                "unbound control evidence",
            )
        pool[cid] = candidates(ref, proposals[cid], known)
    require(min(map(len, pool.values())) >= PACKET, "insufficient untested neighbors")
    roster_path = root / "candidate-pool.bin"
    save_binary(roster_path, pool)
    ref_folder = bound(selected["parent_study"]).parent
    native_validation = verified(ref_folder / "validation.json", original["validation_sha256"])
    native = run.read_json(native_validation)
    require(
        native["status"] == "VERIFIED" and native["binary"] == original["binary"],
        "unvalidated native binary",
    )
    bound(original["binary"])
    input_proof = verified(root / "input-verification.json", original["input_sha256"])
    parent_inputs = run.read_json(PARENT / "study.json")
    for o in ORDERS:
        ordinary = original["references"]["60/" + o]
        require(ordinary == parent_inputs["references"][o], "unbound baseline plan")
        plan = run.read_json(bound(ordinary))
        r120 = run.read_json(bound(original["references"]["120/" + o]))
        require(
            r120 == dict(plan, rank_review_120m_v1=True, selection_review_minutes=120),
            "two-hour study changed another trading condition",
        )
    prior_times = []
    for w in parent["waves"]:
        # The publication binds each wave via its immutable receipt.
        wave = run.read_json(bound(parent["waves"][w]))
        wp = run.read_json(bound(wave["publication"]))
        folder = bound(wave["publication"]).parent
        for r in sorted((folder / "packets").glob("*.json")):
            p = run.read_json(r)
            if p["clean_packet"] and len(p["cases"]) == 16:
                prior_times.append(p["wall_seconds"])
        require(wp["status"] == "VERIFIED", "incomplete prior wave")
    require(len(prior_times) > 0, "could not estimate prior throughput")
    freeze_controller(Path(__file__).resolve().parents[1], root, root / "validation.json")
    replay.freeze(
        root / "study.json",
        dict(
            schema="grid-sell-days-two-controls-v1",
            anchors=anchors,
            controls={},
            previous=controls["study"],
            controls_file=controls_doc,
            gp_first_year=gp,
            candidate_pool=descriptor(roster_path),
            candidates_per_control={k: len(v) for k, v in pool.items()},
            gallery=index,
            binary=original["binary"],
            template_parent=selected["parent_study"],
            references=original["references"],
            native_validation=descriptor(native_validation),
            runner_sha256=run.sha256(root / "runner.json"),
            input_evidence=descriptor(input_proof),
            input_study=descriptor(PARENT / "study.json"),
            limits=original["limits"],
            records=original["records"],
            window=original["window"],
            daily_coverage=original["daily_coverage"],
            packet_size=PACKET,
            planning_hours=HOURS,
            previous_16_pair_mean_seconds=statistics.mean(prior_times),
            previous_clean_packets=len(prior_times),
            runtime_limit_seconds=None,
            capacity_rule="equal prefix per control fixed after first two full paired packets",
            objective="100 * net realized profit after both fees / 24 / maximum simultaneous spent",
            monthly_coverage="at least one executed BUY or SELL per venue-month with observations",
            selling_activity="minimum SELL-fill days / observed days over venues and both orders",
            holding="invested principal weighted including open inventory to end of window",
        ),
    )


def check_receipt(
    root: Path, manifest: Path, arm: str, cases: list[Row], anchor: str, st: Row
) -> Row:
    p = run.read_json(root / "packets" / arm / "receipt.json")
    require(
        p["manifest"] == descriptor(manifest)
        and p["cases"] == [c["id"] for c in cases]
        and p["anchor"] == anchor
        and p["records_per_trajectory"] == st["records"]
        and set(p["groups"]) == {f"{arm}/once60/{o}" for o in ORDERS},
        "completed packet differs from scheduled input",
    )
    for k, sha in p["groups"].items():
        verified(root / "runs" / k / "verified.json", sha)
    bound(p["data"])
    return p


def run_packet(
    root: Path, st: Row, cover: Row, anchor: str, arm: str, coords: list[list[int]], stop: Event
) -> Row:
    cfgs = [case(c, st["anchors"][anchor]) for c in coords]
    return configuration_packet(
        root, st, cover, anchor, arm, cfgs, st["anchors"][anchor]["selection_review_minutes"], stop
    )


def configuration_packet(
    root: Path,
    st: Row,
    cover: Row,
    anchor: str,
    arm: str,
    cfgs: list[Row],
    mins: int,
    stop: Event,
    before_scoring: Callable[[Row], None] | None = None,
) -> Row:
    folder = root / "packets" / arm
    folder.mkdir(parents=True, exist_ok=True)
    manifest = folder / "study.json"
    replay.freeze(
        manifest,
        dict(
            parent=descriptor(root / "study.json"),
            anchor=anchor,
            binary=st["binary"],
            records=st["records"],
            configs={arm + "/once60": cfgs},
            references={arm + "/" + o: st["references"][f"{mins}/{o}"] for o in ORDERS},
        ),
    )
    if not (folder / "receipt.json").exists():
        keys = [f"{arm}/once60/{o}" for o in ORDERS]
        clean = all(not (root / "runs" / key / "active.json").exists() for key in keys)
        start = time.monotonic()
        groups = {}
        with ProcessPoolExecutor(max_workers=2, mp_context=mp.get_context("fork")) as pool:
            fs = {pool.submit(replay.group, root, k, manifest): k for k in keys}
            try:
                for f in as_completed(fs):
                    groups[fs[f]] = f.result()
            except BaseException:
                stop.set()
                raise
        if before_scoring is not None:
            before_scoring(groups)
        data = packet(root, arm, cfgs, groups, st, cover)
        require(set(data["scores"]) == {c["id"] for c in cfgs}, "incomplete native finance")
        save_binary(folder / "results.bin", data)
        replay.freeze(
            folder / "receipt.json",
            dict(
                manifest=descriptor(manifest),
                anchor=anchor,
                cases=[c["id"] for c in cfgs],
                groups=groups,
                data=descriptor(folder / "results.bin"),
                clean_packet=clean,
                wall_seconds=time.monotonic() - start,
                records_per_trajectory=st["records"],
            ),
        )
    return check_receipt(root, manifest, arm, cfgs, anchor, st)


def drive(root: Path, stop: Event) -> None:
    st = run.read_json(root / "study.json")
    require(snapshot(root) == st["runner_sha256"], "controller changed")
    bound(st["input_evidence"])
    run.LIMITS = st["limits"]
    run._ACTIVE_JOB_ROOT = root
    inp = run.read_json(bound(st["input_study"]))
    verify_inputs(root, inp)
    cover = coverage(st["daily_coverage"])
    pools = get_bin(st["candidate_pool"])
    anchors = sorted(st["anchors"])
    available = min(len(pools[k]) for k in anchors)
    proofs: list[Row] = []
    seen: set[str] = set()
    schedule = root / "schedule.json"
    fallback = st["previous_16_pair_mean_seconds"] * PACKET / 16
    estimate = per_family(fallback, fallback, available)
    n = PACKET
    offset = 0

    def progress(status: str, **extra: Any) -> None:
        run.write_json(
            root / "progress.json",
            dict(
                status=status,
                updated_epoch=time.time(),
                planning_hours=HOURS,
                time_limit_seconds=None,
                completed_new_configurations=len(seen),
                verified_paired_packets=len(proofs),
                new_configurations=run.read_json(schedule)["total"] if schedule.exists() else None,
                estimated_new_configurations=2 * estimate,
                reused_controls=2,
                records_per_trajectory=st["records"],
                **extra,
            ),
        )

    while offset < n:
        for i, anchor in enumerate(anchors):
            if stop.is_set():
                raise InterruptedError("paused between packets")
            arm = f"c{i + 1}-p{offset // PACKET + 1:03}"
            end = min(n, offset + PACKET)
            obs = run.resource_observation(root, os.getpid())
            run.check_resources(obs, st["limits"])
            progress(
                "RUNNING",
                packet=arm,
                anchor=anchor,
                packet_configurations=end - offset,
                resources=obs,
                active={
                    o: str(root / "runs" / arm / "once60" / o / "progress.json") for o in ORDERS
                },
            )
            receipt = run_packet(root, st, cover, anchor, arm, pools[anchor][offset:end], stop)
            ids = receipt["cases"]
            require(
                len(ids) == len(set(ids)) and seen.isdisjoint(ids),
                "duplicate scheduled configuration",
            )
            seen.update(ids)
            proofs.append(receipt)
        offset = end
        if offset == PACKET:
            times = [p["wall_seconds"] if p["clean_packet"] else fallback for p in proofs]
            n = per_family(times[0], times[1], available)
            batches = {
                k: [case(row, st["anchors"][k])["id"] for row in pools[k][:n]] for k in anchors
            }
            require(
                len(set().union(*map(set, batches.values()))) == 2 * n, "duplicate final roster"
            )
            replay.freeze(
                schedule,
                dict(
                    study=descriptor(root / "study.json"),
                    per_control=n,
                    total=2 * n,
                    trajectories=4 * n,
                    planning_hours=HOURS,
                    time_limit_seconds=None,
                    paired_packet_seconds=times,
                    used_historical_fallback=[not p["clean_packet"] for p in proofs],
                    pilot_receipts=[
                        descriptor(root / "packets" / f"c{i + 1}-p001" / "receipt.json")
                        for i in range(2)
                    ],
                    roster_sha256=_digest(batches),
                    roster_prefix_length_per_control=n,
                ),
            )
            estimate = n
    require(len(seen) == 2 * n, "incomplete selected search")
    progress("FINAL_VERIFICATION")
    after = root / "final-inputs"
    after.mkdir(exist_ok=True)
    verify_inputs(after, inp)
    require(
        descriptor(after / "input-verification.json")["sha256"] == st["input_evidence"]["sha256"],
        "sources changed",
    )
    publish(root, st, proofs, seen)
    progress("PUBLISHED", publication=descriptor(root / "publication.json"))


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("root", type=Path)
    cli.add_argument("--seal", metavar="REVIEW", type=Path)
    cli.add_argument("--study-sha256", help="identity of the sealed schedule inputs")
    args = cli.parse_args()
    root = args.root.resolve()
    if args.seal:
        seal(root, args.seal)
        return
    require(bool(args.study_sha256), "provide the sealed study hash")
    verified(root / "study.json", args.study_sha256)
    stop = mp.get_context("fork").Event()
    replay._STOP = stop
    interrupted = False

    def request_stop(*_: Any) -> None:
        nonlocal interrupted
        interrupted = True
        stop.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, request_stop)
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
        old = run.read_json(p) if p.is_file() else {}
        run.write_json(
            p,
            dict(
                old,
                status="INTERRUPTED"
                if interrupted or isinstance(exc, InterruptedError)
                else "STOPPED",
                error=str(exc),
                updated_epoch=time.time(),
            ),
        )
        raise


if __name__ == "__main__":
    main()
