"""Run matched two-year TP exit LIMIT policies against preserved control trajectories."""

from __future__ import annotations

import argparse
import multiprocessing
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import msgpack  # type: ignore[import-untyped]

from scripts import research_sweep as run
from scripts.research_accounting_output import financial_rows, require
from scripts.research_sweep_binary import engine_results
from scripts.research_sweep_matrix import _verified_results
from scripts.results_accounting import verified
from scripts.run_accounting_study import _interrupted_plan
from scripts.run_global_tp_release import (
    EXPECTED,
    ORDERS,
    WINDOWS,
    read_control,
    save_binary,
    summarize,
)
from scripts.venue_seats_report import principal_and_time

Row = dict[str, Any]
SEATS = Path("/opt/grid-runs/venue-seats-24m-20261207-0ccp23sI")
DENSE = Path("/opt/grid-runs/top10-entry-tp-20261207-5tvaund3/experiment")
STANDARD = Path("/opt/grid-runs/top100-risk-24m-20261204-v8rgm_c3")
PARENTS = {
    SEATS: "be55322f8ef0cc0277873ff4d833d1254be8ad86045ce27c988418d2915034b1",
    DENSE: "9afc6621c7ecc68689783e879c67a8f9ff6b6443d8f75ae25fed21d207668f12",
    STANDARD: "e20c5cc6fc1a51b6185162c9127f4ba8f8c2b8d424a77c182e123ab39a998285",
}
POLICIES = ("control", "signal", "hourly")
FAMILIES = ("ordinary", "release", "dense", "standard")


def descriptor(path: Path) -> Row:
    return dict(path=str(path), sha256=run.sha256(path))


def prepare(root: Path) -> Row:
    pubs = {d: run.read_json(verified(d / "publication.json", h)) for d, h in PARENTS.items()}
    seat = run.read_json(verified(SEATS / "study.json", pubs[SEATS]["files"]["study.json"]))
    two = run.read_json(verified(STANDARD / "study.json", pubs[STANDARD]["study_sha256"]))
    selection = run.read_json(verified(STANDARD / "inputs/selection.json", two["selection_sha256"]))
    wide = msgpack.unpackb(
        verified(
            STANDARD / "inputs/baseline.bin", selection["arms"]["baseline"]["sha256"]
        ).read_bytes(),
        raw=False,
    )
    broad_index = next(i for i, c in enumerate(wide) if c["id"] == "s04-t14-e24-g04")
    cfgs = {
        "standard": [wide[broad_index]],
        "dense": [seat["configs"][0]],
        "ordinary": seat["configs"],
        "release": seat["configs"],
    }
    refs: Row = {}
    for fam in FAMILIES:
        for o in ORDERS:
            key = f"{fam}/{o}"
            if fam == "standard":
                sh = next(
                    x
                    for x in pubs[STANDARD]["shards"]["baseline/" + o]
                    if x["first"] <= broad_index < x["end"]
                )
                d = STANDARD / sh["directory"]
                refs[key] = dict(
                    path=selection["source_template"],
                    sha256=selection["template_sha256"],
                    shard=dict(
                        sh,
                        directory=str(d),
                        ordinal=broad_index,
                        receipt_sha256=run.sha256(d / "verified.json"),
                    ),
                )
                continue
            origin = DENSE if fam == "dense" else SEATS
            sub = ("continuous" if fam == "dense" else fam) + "/" + o
            receipt = origin / "runs" / sub / "verified.json"
            ex = run.read_json(verified(receipt, pubs[origin]["groups"][sub]))["execution"]
            refs[key] = dict(
                path=ex["command"][-1], sha256=ex["plan_sha256"], reference=descriptor(receipt)
            )
    result = dict(
        schema="grid-tp-exit-repricing-v1",
        configs=cfgs,
        policies=POLICIES,
        references=refs,
        records=EXPECTED["continuous"],
        window=WINDOWS["continuous"],
        limits=seat["limits"],
        parents={str(k): v for k, v in PARENTS.items()},
        native={n: run.sha256(root / "native" / n) for n in seat["native"]},
        binary=descriptor(root / "build/grid_backtest"),
        runner=run.sha256(Path(__file__)),
        validation={n: run.sha256(root / n) for n in ("final-ctest.log", "final-fixtures.log")},
    )
    require(
        "58 passed" in (root / "final-fixtures.log").read_text()
        and "100% tests passed" in (root / "final-ctest.log").read_text(),
        "unverified research build",
    )
    result["policies"] = list(POLICIES)
    result["window"] = list(WINDOWS["continuous"])
    frozen = root / "study.json"
    if not frozen.exists():
        run.write_json(frozen, result)
    frozen_inputs = run.read_json(frozen)
    if frozen_inputs["runner"] != result["runner"]:
        revision = run.read_json(root / "launcher-revision.json")
        require(
            revision["study_sha256"] == run.sha256(frozen)
            and revision["from"] == frozen_inputs["runner"]
            and revision["to"] == result["runner"],
            "unbound launcher revision",
        )
        verified(root / "original-runner.py", revision["from"])
    require(dict(result, runner=frozen_inputs["runner"]) == frozen_inputs, "study inputs changed")
    return frozen_inputs


def group(root: Path, family: str, policy: str, order: str) -> str:
    study = run.read_json(root / "study.json")
    key = f"{family}/{policy}/{order}"
    stage = root / "runs" / key
    stage.mkdir(parents=True, exist_ok=True)
    ref = study["references"][family + "/" + order]
    inputs = run.read_json(verified(Path(ref["path"]), ref["sha256"]))
    configs = study["configs"][family]
    binary = verified(Path(study["binary"]["path"]), study["binary"]["sha256"])
    inputs.update(
        configurations=configs,
        resume=False,  # The source replay may itself have resumed from a checkpoint.
        intraminute_order_v1=order.upper(),
        start_ms=study["window"][0],
        end_ms=study["window"][1],
        record_tp_signals_v1=True,
        record_month_end_reserves_v1=True,
    )
    if family == "standard":
        inputs.update(
            wide_control_risk_v1=True,
            balance_statistics="summary",
            trace=False,
            threads=32,
            scheduler="dynamic",
            runtime_limits=study["limits"],
        )
    if policy != "control":
        inputs["reprice_sell_on_scope_tp_v1"] = True
    if policy == "hourly":
        inputs["hourly_pending_sell_reprice_v1"] = True
    stamp = stage / "verified.json"
    identity = dict(study=run.sha256(root / "study.json"), scenario=key, first=0, end=len(configs))
    if stamp.exists():
        receipt = run.read_json(stamp)
        require(receipt["identity"] == identity, "verified group identity differs")
        ex = receipt["execution"]
    else:
        active = stage / "active.json"
        work = Path(tempfile.mkdtemp(dir=stage, prefix=".000000-"))
        plan, checkpoint = _interrupted_plan(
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
            binary, plan, work, stage / "progress.json", checkpoint_grace_seconds=None
        )
    engine = Path(ex["result_dir"])
    require(
        engine.is_relative_to(stage)
        and ex["exit_code"] == 0
        and not ex["cancelled"]
        and not ex["resource_error"],
        "invalid execution",
    )
    actual = run.read_json(verified(Path(ex["command"][-1]), ex["plan_sha256"]))
    require(actual == dict(inputs, output_dir=str(engine), resume=actual["resume"]), "plan differs")
    summary = run.read_json(verified(engine / "summary.json", ex["summary_sha256"]))
    require(
        summary.get("record_tp_signals_v1") is True
        and summary["audit"]["source_sha256_verified"]
        and bool(summary.get("reprice_sell_on_scope_tp_v1")) == (policy != "control")
        and bool(summary.get("hourly_pending_sell_reprice_v1")) == (policy == "hourly")
        and summary["source_count"] == 5212,
        "engine mode differs",
    )
    frames = _verified_results(
        dict(summary, statistics_calendar_scope="venue_own_observed_span_v1"),
        configs,
        actual["sources"],
        full_history=False,
        expected_records=study["records"],
        binary_sha256=study["binary"]["sha256"],
        statistics_required=True,
        result_dir=engine,
    )
    baselines = {}
    if policy == "control" and "reference" in ref:
        pre = ref["reference"]
        ex0 = run.read_json(verified(Path(pre["path"]), pre["sha256"]))["execution"]
        orig = Path(ex0["result_dir"])
        sm = run.read_json(verified(orig / "summary.json", ex0["summary_sha256"]))
        baselines = {f["id"]: f for f in engine_results(orig, sm)}
    rows = {}
    for cfg, frame in zip(configs, frames, strict=True):
        cid = cfg["id"]
        tables, months = financial_rows(frame)
        value = summarize(
            tables["total"],
            months["total"],
            dict(config_id=cid, trade_hash=frame["trade_hash"], pairs=frame["pair_fingerprint"]),
            "continuous",
        )
        cyc = frame["aggregate_cycles"]
        sig = cyc["monthly_tp_signals_v1"]
        reserves = cyc["month_end_reserves_v1"]
        require(
            len(reserves) == 24
            and all(len(q) == 8 for _, q in reserves)
            and all(len(c) == 8 for _, c in sig),
            "missing monthly observations",
        )
        if policy == "control":
            if cid in baselines:
                clean = dict(
                    frame,
                    aggregate_cycles={
                        k: v
                        for k, v in cyc.items()
                        if k not in ("monthly_tp_signals_v1", "month_end_reserves_v1")
                    },
                )
                require(clean == baselines[cid], "control differs from original frame: " + cid)
            else:
                require(
                    family == "standard" and value == read_control(ref["shard"], cid, "continuous"),
                    "control differs from original shard",
                )
        principal, occupied = principal_and_time(frame["total"], frame["balances"]["total"])
        minutes = F(frame.get("portfolio_selection", {}).get("inventory_cost_minutes", occupied))
        require(abs(minutes - occupied) <= principal, "occupied time mismatch")
        months_venues = {
            v["venue"]: [[m["start_ms"], m["buy_count"], m["sell_count"]] for m in v["monthly"]]
            for v in frame["performance"]["venues"]
        }
        rows[cid] = dict(
            **value,
            days=str(minutes / principal / 1440),
            active=sum(bool(b + s) for rows0 in months_venues.values() for _, b, s in rows0),
            by_venue=months_venues,
            venue_tp=sum(sum(c[1:]) for _, c in sig),
            global_tp=sum(c[0] for _, c in sig),
            monthly_tp=sig,
        )
    save_binary(stage / "results.bin", rows)
    expected = dict(
        identity=identity,
        execution=ex,
        results_sha256=run.sha256(stage / "results.bin"),
        cases=len(rows),
        records=study["records"],
    )
    if not stamp.exists():
        run.write_json(stamp, expected)
    require(run.read_json(stamp) == expected, "verified result receipt differs")
    return run.sha256(stamp)


def execute(root: Path) -> None:
    with run.HeavyJobLock():
        study = prepare(root)
        run.LIMITS, run._ACTIVE_JOB_ROOT = study["limits"], root
        done: Row = {}
        started = time.time()
        try:
            with ProcessPoolExecutor(
                max_workers=6, mp_context=multiprocessing.get_context("fork")
            ) as pool:
                group_jobs = {
                    pool.submit(group, root, f, policy, o): f"{f}/{policy}/{o}"
                    for policy in POLICIES
                    for f in FAMILIES
                    for o in ORDERS
                }
                for j in as_completed(group_jobs):
                    done[group_jobs[j]] = j.result()
                    run.write_json(
                        root / "progress.json",
                        dict(status="RUNNING", groups=done, total_groups=24, started=started),
                    )
        except BaseException as err:
            run.write_json(
                root / "progress.json", dict(status="FAILED", groups=done, error=str(err))
            )
            raise
        pub = dict(
            status="VERIFIED",
            schema="grid-tp-exit-repricing-results-v1",
            cases=36,
            study_sha256=run.sha256(root / "study.json"),
            groups=done,
        )
        if (root / "launcher-revision.json").is_file():
            pub["launcher_revision_sha256"] = run.sha256(root / "launcher-revision.json")
        if not (root / "publication.json").exists():
            run.write_json(root / "publication.json", pub)
        require(run.read_json(root / "publication.json") == pub, "publication differs")
        run.write_json(root / "progress.json", dict(status="VERIFIED", groups=len(done), cases=36))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    execute(parser.parse_args().root.resolve(strict=True))
