"""Replay the two published LIMIT controls and their predeclared individual TP conditions."""

from __future__ import annotations

import argparse
import multiprocessing as mp
import os
import signal
import time
from pathlib import Path
from typing import Any

import numpy as np

from scripts import research_sweep as run
from scripts import run_tp_minute as replay
from scripts.rank_confirm_design import case
from scripts.research_accounting_output import require
from scripts.risk_factorial_report import get_bin
from scripts.run_global_tp_release import ORDERS
from scripts.run_risk_factorial import freeze_controller, snapshot
from scripts.run_sell_days_study import configuration_packet
from scripts.run_tp_buy_grace import verify_inputs
from scripts.run_tp_exit_repricing import descriptor
from scripts.sell_days_design import bound
from scripts.tp_adaptive_model import improvement, predict
from scripts.tp_adaptive_panel import monthly, source_frames
from scripts.tp_minute_report import coverage

Row = dict[str, Any]
PARENT = Path("/opt/grid-runs/grid-rank-confirm-24m-20261213-r2")
PARENT_SHA = "750fa2de363b70b5e08df99985ec8d9b2af0b78a6230909d8fee88788b509d5f"
CONDITIONS = ("ordinary", "always", "second_buy", "age14", "either", "both")
WEIGHTS = (1, 2)
FIRST = "single-conditions"
SECOND = "combined-conditions"


def controls() -> list[Row]:
    return [case("A", trigger="any_departure"), case("B", "venue_up")]


def roster() -> list[Row]:
    rows = []
    for base in controls():
        rows.append(dict(base, record_portfolio_phases_v1=True))
        for condition in CONDITIONS[1:]:
            rows.append(dict(base, id=base["id"] + "-" + condition, position_tp_v1=condition))
    return rows


def next_cases(training: Row, cases: list[Row]) -> Row:
    expected = [f"{2024 + (10 + i) // 12}-{(10 + i) % 12 + 1:02d}" for i in range(12)]
    for paths in training.values():
        require(
            set(paths) == set(ORDERS)
            and all([m["month"] for m in rows] == expected for rows in paths.values()),
            "only the first twelve months can order the second wave",
        )
    truth = {
        "ordinary": (0, 0, 0, 0),
        "always": (1, 1, 1, 1),
        "second_buy": (0, 1, 0, 1),
        "age14": (0, 0, 1, 1),
        "either": (0, 1, 1, 1),
        "both": (0, 0, 0, 1),
    }
    modes = [c.get("position_tp_v1", "ordinary") for c in cases]
    ids = [c["id"] for c in cases]
    require(
        set(training)
        == {k for k, m in zip(ids, modes, strict=True) if m not in ("either", "both")},
        "unexpected first wave",
    )
    names, _, observed, ok, samples, chance, length = predict(
        training,
        12,
        20261213,
        1024,
        design=(ids, np.asarray([truth[m] for m in modes], dtype=float)),
        families=np.asarray([c["step_pct"] for c in cases]),
        holding_only=True,
    )
    front = observed[ok].min(axis=1)
    require(len(front) > 0, "no covered first-year reference")
    ref = front.min(axis=0) - np.maximum(np.ptp(front, axis=0) * 0.1, 0.25)
    gain = improvement(samples.min(axis=2), front, ref).mean(axis=0) * chance
    priorities = {cid: float(gain[i]) for i, cid in enumerate(ids) if cid not in names}
    return dict(
        training_months=expected,
        training_ids=names,
        seed=20261213,
        length_scale=length,
        expected_improvement=priorities,
        order=sorted(priorities, key=lambda k: (-priorities[k], k)),
    )


def seal(root: Path) -> None:
    from scripts.results_accounting import verified

    parent = run.read_json(verified(PARENT / "publication.json", PARENT_SHA))
    original = run.read_json(bound(parent["study"]))
    require(parent["status"] == "VERIFIED" and original["records"] == 2849453500, "wrong parent")
    proof = run.read_json(root / "validation.json")
    binary = descriptor(root / "build/grid_backtest")
    require(proof["status"] == "VERIFIED" and proof["binary"] == binary, "unverified executable")
    for ref in proof["checks"].values():
        bound(ref)
    require(
        proof["native"]
        == {
            str(p.relative_to(root / "native")): run.sha256(p)
            for p in (root / "native").rglob("*")
            if p.is_file()
        },
        "native source differs from tested snapshot",
    )
    require(
        descriptor(root / "input-verification.json")["sha256"]
        == parent["input_evidence"]["sha256"],
        "source/rule audit differs",
    )
    references: Row = {}
    for entry in parent["packets"]:
        receipt = run.read_json(bound(entry))
        packet = get_bin(receipt["data"])
        planned = run.read_json(bound(receipt["manifest"]))["configs"]
        for base in controls():
            cid = base["id"]
            if cid not in receipt["cases"]:
                continue
            require(
                cid not in references and any(base in rows for rows in planned.values()),
                "ambiguous control",
            )
            refs = {}
            for order in ORDERS:
                ev = packet["evidence"][cid][order]
                stamp = PARENT / "runs" / ev["group"] / "verified.json"
                require(receipt["groups"][ev["group"]] == ev["receipt_sha256"], "unbound control")
                refs[order] = descriptor(verified(stamp, ev["receipt_sha256"]))
            references[cid] = dict(receipts=refs, results=receipt["data"], daily_masks=True)
    require(set(references) == {c["id"] for c in controls()}, "missing control")
    freeze_controller(Path(__file__).resolve().parents[1], root, root / "validation.json")
    replay.freeze(
        root / "study.json",
        dict(
            schema="grid-independent-portfolios-conditional-tp-v1",
            parent=descriptor(PARENT / "publication.json"),
            binary=binary,
            validation=descriptor(root / "validation.json"),
            runner_sha256=run.sha256(root / "runner.json"),
            input_evidence=descriptor(root / "input-verification.json"),
            input_study=original["input_study"],
            references=original["references"],
            window=original["window"],
            records=original["records"],
            daily_coverage=original["daily_coverage"],
            limits=original["limits"],
            controls=references,
            cases=roster(),
            ratios=[[1, w] for w in WEIGHTS],
            folds=[12, 15, 18, 21],
            seed=20261213,
            runtime_limit_seconds=None,
            objective="100 * net closed RP / months / simultaneous peak spent",
            conditional_tp="one point below ordinary TP after qualifying fills or age",
        ),
    )


def execute(root: Path, study_hash: str) -> None:
    from scripts.portfolio_tp_report import publish
    from scripts.results_accounting import verified

    st = run.read_json(verified(root / "study.json", study_hash))
    require(
        snapshot(root) == st["runner_sha256"] and st["cases"] == roster(), "study inputs changed"
    )
    bound(st["binary"])
    run.LIMITS, run._ACTIVE_JOB_ROOT = st["limits"], root
    stop = mp.get_context("fork").Event()
    replay._STOP = stop
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    progress = root / "progress.json"

    def status(value: str, **extra: Any) -> None:
        run.write_json(
            progress,
            dict(status=value, updated_epoch=time.time(), study_sha256=study_hash, **extra),
        )

    try:
        with run.HeavyJobLock():
            inputs = run.read_json(bound(st["input_study"]))
            verify_inputs(root, inputs)
            run.check_resources(run.resource_observation(root, os.getpid()), st["limits"])
            cover = coverage(st["daily_coverage"])
            decision = root / "decision.json"

            def choose(groups: Row) -> None:
                training: Row = {}
                for o in ORDERS:
                    key = f"{FIRST}/once60/{o}"
                    for f in source_frames(root, key, groups[key]):
                        training.setdefault(f["id"], {})[o] = monthly(f, cover, 12)
                replay.freeze(
                    decision,
                    dict(
                        study_sha256=study_hash, groups=groups, **next_cases(training, st["cases"])
                    ),
                )

            proofs: list[Row] = []
            for arm in (FIRST, SECOND):
                if stop.is_set():
                    raise InterruptedError("paused before next wave")
                if arm == FIRST:
                    cases = [
                        c for c in st["cases"] if c.get("position_tp_v1") not in ("either", "both")
                    ]
                else:
                    order = run.read_json(decision)
                    require(
                        order["study_sha256"] == study_hash
                        and order["groups"] == proofs[0]["groups"],
                        "unbound sequential decision",
                    )
                    by_id = {
                        c["id"]: c
                        for c in st["cases"]
                        if c.get("position_tp_v1") in ("either", "both")
                    }
                    require(
                        set(order["order"]) == set(by_id) and len(order["order"]) == 4,
                        "incomplete second wave",
                    )
                    cases = [by_id[cid] for cid in order["order"]]
                status(
                    "RUNNING",
                    stage=arm,
                    configurations=len(cases),
                    total_configurations=12,
                    verified_trajectories=sum(2 * len(p["cases"]) for p in proofs),
                    active={
                        o: str(root / "runs" / arm / "once60" / o / "progress.json") for o in ORDERS
                    },
                )
                proofs.append(
                    configuration_packet(
                        root,
                        st,
                        cover,
                        "top18+top16",
                        arm,
                        cases,
                        120,
                        stop,
                        choose if arm == FIRST else None,
                    )
                )
            status("VERIFYING")
            final = root / "final-inputs"
            final.mkdir(exist_ok=True)
            verify_inputs(final, inputs)
            require(
                run.sha256(final / "input-verification.json") == st["input_evidence"]["sha256"],
                "source hashes changed",
            )
            publish(root, st, proofs)
            status("PUBLISHED", publication=descriptor(root / "publication.json"))
    except BaseException as exc:
        status("INTERRUPTED" if stop.is_set() else "STOPPED", error=str(exc))
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--seal", action="store_true")
    action.add_argument("--study-sha256")
    args = parser.parse_args()
    if args.seal:
        seal(args.directory.resolve())
    else:
        execute(args.directory.resolve(), args.study_sha256)


if __name__ == "__main__":
    main()
