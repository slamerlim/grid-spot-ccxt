"""Run the 20 new two-year LIMIT trajectories, reusing the four original 5% signal controls."""

from __future__ import annotations

import argparse
import multiprocessing as mp
import signal
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor, as_completed
from multiprocessing.synchronize import Event
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.research_sweep_binary import engine_results
from scripts.research_sweep_matrix import _digest, _verified_results
from scripts.results_accounting import verified
from scripts.run_accounting_study import _interrupted_plan
from scripts.run_global_tp_release import EXPECTED, ORDERS, WINDOWS, read_binary, save_binary
from scripts.run_tp_exit_repricing import descriptor

Row = dict[str, Any]
PARENT = Path("/opt/grid-runs/tp-sell-reprice-24m-20261208-pQoBd6Lh")
PARENT_SHA = "e1473f933501182e63343507a867ae51a50f2d9e41c7647a628a76bf6a9c3955"
FAMILIES = {"A": "ordinary", "D": "release"}
POLICIES = ("signal", "minute")
REVIEW_MINUTES = {"signal": 0, "minute": 1, "15min": 15, "keep": 0, "once60": 0, "original": 0}
_STOP: Event | None = None


def freeze(path: Path, data: Row) -> Row:
    if not path.exists():
        run.write_json(path, data)
    require(run.read_json(path) == data, f"frozen inputs or results changed at {path}")
    return data


def configurations(family: str, prior: list[Row]) -> dict[str, list[Row]]:
    base_id = "s10-t16-e10-g04+ps-k10-protected-fixed"
    model = dict(top_k=10, weight="fixed", score="protected")
    if family == "D":
        base_id += "-venue-seats"
        model["one_per_venue"] = True
    (control,) = [config for config in prior if config["id"] == base_id]
    require(
        control
        == dict(
            id=base_id,
            portfolio_selection_v1=model,
            step_pct="5.0",
            tp_pct="8.0",
            global_tp_pct="2.0",
            exchange_tp_pct="5.0",
            grid_depth_pct="60",
        ),
        "original 5% control changed",
    )
    return {
        family + "/" + policy: [
            dict(
                control, exchange_tp_pct=f"{tp}.0", id=base_id.replace("-e10-", f"-e{2 * tp:02d}-")
            )
            for tp in (4, 5, 6)
            if policy == "minute" or tp != 5
        ]
        for policy in POLICIES
    }


def parent_inputs() -> Row:
    pub_path = verified(PARENT / "publication.json", PARENT_SHA)
    pub = run.read_json(pub_path)
    prior = run.read_json(verified(PARENT / "study.json", pub["study_sha256"]))
    require(
        pub["status"] == "VERIFIED"
        and prior["records"] == EXPECTED["continuous"]
        and prior["window"] == list(WINDOWS["continuous"]),
        "parent period/receipt differs",
    )
    configs: dict[str, list[Row]] = {}
    refs: Row = {}
    reused: Row = {}
    common_digest = None
    for family, original in FAMILIES.items():
        configs.update(configurations(family, prior["configs"][original]))
        cid = configs[f"{family}/minute"][1]["id"]
        for order in ORDERS:
            key = f"{family}/signal/{order}"
            old_key = f"{original}/signal/{order}"
            stamp = verified(PARENT / "runs" / old_key / "verified.json", pub["groups"][old_key])
            receipt = run.read_json(stamp)
            ex = receipt["execution"]
            require(
                receipt["identity"]["study"] == pub["study_sha256"]
                and receipt["identity"]["scenario"] == old_key
                and receipt["records"] == prior["records"]
                and ex["exit_code"] == 0
                and not ex["resource_error"]
                and not ex["cancelled"]
                and ex["binary_sha256"] == prior["binary"]["sha256"],
                "unbound parent replay",
            )
            source = verified(Path(ex["command"][-1]), ex["plan_sha256"])
            plan = run.read_json(source)
            require(
                plan["intraminute_order_v1"] == order.upper()
                and plan["configurations"] == prior["configs"][original]
                and plan["release_closed_pairs_on_global_tp_v1"] is True
                and bool(plan.get("release_closed_pairs_on_venue_tp_v1")) == (family == "D")
                and plan["reprice_sell_on_scope_tp_v1"] is True
                and not plan.get("hourly_pending_sell_reprice_v1")
                and not plan.get("pending_sell_reprice_minutes_v1")
                and plan["observed_bars_v1"] is True
                and plan["execution_model"] == "limit_orders_v1"
                and plan["wide_control_risk_v1"] is True
                and [plan["start_ms"], plan["end_ms"]] == prior["window"]
                and plan["runtime_limits"] == prior["limits"]
                and len(plan["sources"]) == 5212
                and len({s["venue"] for s in plan["sources"]}) == 7,
                "control settings differ",
            )
            common = _digest(
                {
                    k: v
                    for k, v in plan.items()
                    if k
                    not in (
                        "resume",
                        "output_dir",
                        "intraminute_order_v1",
                        "release_closed_pairs_on_venue_tp_v1",
                    )
                }
            )
            require(common_digest in (None, common), "inputs differ between the matched controls")
            common_digest = common
            refs[f"{family}/{order}"] = descriptor(source)
            reduced = read_binary(stamp.parent / "results.bin", receipt["results_sha256"])[cid]
            engine = Path(ex["result_dir"])
            sm = run.read_json(verified(engine / "summary.json", ex["summary_sha256"]))
            require(
                sm["processed_records"] == prior["records"]
                and sm["audit"]["source_sha256_verified"]
                and sm["build_sha256"] == ex["binary_sha256"],
                "invalid parent engine summary",
            )
            (frame,) = [f for f in engine_results(engine, sm) if f["id"] == cid]
            require(
                frame["trade_hash"] == reduced["trade_hash"]
                and frame["pair_fingerprint"] == reduced["pairs"],
                "parent result differs",
            )
            reused[key] = dict(**descriptor(stamp), config_id=cid, trade_hash=frame["trade_hash"])
    return dict(
        parent=descriptor(pub_path),
        references=refs,
        configs=configs,
        reused_controls=reused,
        matched_inputs_sha256=common_digest,
        limits=prior["limits"],
        records=prior["records"],
        window=prior["window"],
    )


def prepare(root: Path) -> Row:
    inputs = parent_inputs()
    binary = descriptor(root / "build/grid_backtest")
    validation = root / "validation.json"
    checks = run.read_json(validation)
    require(
        checks["status"] == "VERIFIED" and checks["binary_sha256"] == binary["sha256"],
        "missing fixture evidence for this executable",
    )
    for name, checksum in checks["evidence"].items():
        verified(root / name, checksum)
    native = root / "native"
    files = {
        str(p.relative_to(native)): run.sha256(p)
        for p in native.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts
    }
    require("CMakeLists.txt" in files and bool(files), "missing frozen native sources")
    return freeze(
        root / "study.json",
        dict(
            schema="grid-tp-minute-study-v1",
            **inputs,
            binary=binary,
            native=files,
            validation=descriptor(validation),
            runner_sha256=run.sha256(Path(__file__)),
        ),
    )


def group(root: Path, key: str, study_file: Path | None = None) -> str:
    family, policy, order = key.split("/")
    minutes = REVIEW_MINUTES[policy]
    manifest = study_file or root / "study.json"
    study = run.read_json(manifest)
    ref = study["references"][family + "/" + order]
    configs = study["configs"][family + "/" + policy]
    plan = run.read_json(verified(Path(ref["path"]), ref["sha256"]))
    if study.get("orders_from_group"):
        require(order in ORDERS and "intraminute_order_v1" not in plan, "ambiguous replay order")
        plan["intraminute_order_v1"] = order.upper()
    plan.update(configurations=configs, resume=False, record_tp_sell_wait_v1=True)
    if policy == "keep":
        plan.pop("reprice_sell_on_scope_tp_v1", None)
        plan["keep_accepted_sell_on_scope_tp_v1"] = True
    elif policy == "once60":
        plan["review_pending_sell_once_after_hour_v1"] = True
    if minutes:
        plan["pending_sell_reprice_minutes_v1"] = minutes
    identity = dict(study=run.sha256(manifest), scenario=key, first=0, end=len(configs))
    stage = root / "runs" / key
    stage.mkdir(parents=True, exist_ok=True)
    stamp = stage / "verified.json"
    active = stage / "active.json"
    binary = verified(Path(study["binary"]["path"]), study["binary"]["sha256"])
    old = run.read_json(active) if active.exists() else {}
    if old:
        require(old["identity"] == identity, "interrupted group identity differs")
    if stamp.exists():
        receipt = run.read_json(stamp)
        require(receipt["identity"] == identity, "completed group identity differs")
        ex = receipt["execution"]
    else:
        ex = {}
        if old:
            previous = Path(old["workdir"])
            require(
                previous.resolve() == previous
                and previous.parent == stage
                and previous.name.startswith(".000000-"),
                "invalid interrupted group directory",
            )
            if (previous / "execution.json").exists():
                outcome = run.read_json(previous / "execution.json")
                if (
                    outcome["exit_code"] == 0
                    and not outcome["cancelled"]
                    and not outcome["resource_error"]
                ):
                    ex = outcome
        if not ex:
            if _STOP is not None and _STOP.is_set():
                raise InterruptedError("remaining group is queued")
            work = Path(tempfile.mkdtemp(dir=stage, prefix=".000000-"))
            replay, cp = _interrupted_plan(
                old, identity, dict(plan, output_dir=str(work / "engine")), binary, work
            )
            run.write_json(
                active,
                dict(
                    **identity,
                    identity=identity,
                    workdir=str(work),
                    checkpoint_workdir=str(cp) if cp else None,
                ),
            )
            ex = run.engine_run(
                binary,
                replay,
                work,
                stage / "progress.json",
                stop_requested=_STOP.is_set if _STOP is not None else None,
                checkpoint_grace_seconds=None,
            )
    engine = Path(ex["result_dir"])
    require(
        engine.resolve() == engine
        and engine.parent.parent == stage
        and ex["exit_code"] == 0
        and not ex["resource_error"]
        and not ex["cancelled"]
        and ex["binary_sha256"] == study["binary"]["sha256"],
        "invalid execution",
    )
    actual = run.read_json(verified(Path(ex["command"][-1]), ex["plan_sha256"]))
    require(
        type(actual["resume"]) is bool
        and actual == dict(plan, output_dir=str(engine), resume=actual["resume"]),
        "actual group plan differs",
    )
    sm = run.read_json(verified(engine / "summary.json", ex["summary_sha256"]))
    observed = (
        "reprice_sell_on_scope_tp_v1",
        "keep_accepted_sell_on_scope_tp_v1",
        "review_pending_sell_once_after_hour_v1",
        "review_pending_sell_once_after_day_v1",
        "reprice_on_each_observation_v1",
        "hourly_pending_sell_reprice_v1",
        "pending_sell_reprice_minutes_v1",
        "record_tp_sell_wait_v1",
        "record_tp_signals_v1",
    )
    require(
        sm["record_tp_sell_wait_v1"] is True and sm["record_tp_signals_v1"] is True,
        "missing TP observations",
    )
    if policy == "original" or study.get("orders_from_group"):
        require(
            all(sm.get(k, False) == plan.get(k, False) for k in observed),
            "engine exit policy differs",
        )
    if policy != "original":
        require(
            sm.get("reprice_sell_on_scope_tp_v1", False) == (policy != "keep")
            and sm.get("keep_accepted_sell_on_scope_tp_v1", False) == (policy == "keep")
            and sm.get("review_pending_sell_once_after_hour_v1", False) == (policy == "once60")
            and sm.get("review_pending_sell_once_after_day_v1", False)
            == plan.get("review_pending_sell_once_after_day_v1", False)
            and not sm.get("hourly_pending_sell_reprice_v1")
            and (sm.get("pending_sell_reprice_minutes_v1") or 0) == minutes,
            "unexpected named exit policy",
        )
    frames = _verified_results(
        dict(sm, statistics_calendar_scope="venue_own_observed_span_v1"),
        configs,
        actual["sources"],
        full_history=False,
        expected_records=study["records"],
        binary_sha256=ex["binary_sha256"],
        statistics_required=True,
        result_dir=engine,
    )
    bindings = {}
    for frame in frames:
        cyc = frame["aggregate_cycles"]
        require(
            "tp_sell_wait_v1" in cyc
            and "monthly_tp_signals_v1" in cyc
            and len(cyc["month_end_reserves_v1"]) == 24,
            "missing exit or monthly accounting",
        )
        cid = frame["id"]
        bindings[cid] = dict(
            config_id=cid, trade_hash=frame["trade_hash"], pairs=frame["pair_fingerprint"]
        )
    save_binary(stage / "results.bin", bindings)
    freeze(
        stamp,
        dict(
            identity=identity,
            execution=ex,
            results_sha256=run.sha256(stage / "results.bin"),
            cases=len(bindings),
            records=study["records"],
        ),
    )
    return run.sha256(stamp)


def run_groups(
    root: Path,
    prepare_study: Callable[[Path], Row],
    arms: list[str],
    schema: str,
    fresh: int,
    reused: int,
) -> None:
    global _STOP
    with run.HeavyJobLock():
        study = prepare_study(root)
        require(
            len(arms) == len(set(arms))
            and set(arms) == set(study["configs"])
            and sum(len(c) for c in study["configs"].values()) * len(ORDERS) == fresh
            and len(study["reused_controls"]) == reused,
            "unexpected study roster",
        )
        run.LIMITS, run._ACTIVE_JOB_ROOT = study["limits"], root
        ctx = mp.get_context("fork")
        _STOP = ctx.Event()

        def stop(_signum: int, _frame: Any) -> None:
            if _STOP is not None:
                _STOP.set()

        handlers = {s: signal.signal(s, stop) for s in (signal.SIGTERM, signal.SIGINT)}
        started = time.time()
        groups: Row = {}
        keys = [f"{arm}/{order}" for arm in arms for order in ORDERS]
        state = dict(
            started=started, total_groups=len(keys), fresh_cases=fresh, reused_cases=reused
        )
        try:
            run.write_json(root / "progress.json", dict(status="RUNNING", groups=groups, **state))
            with ProcessPoolExecutor(max_workers=6, mp_context=ctx) as pool:
                jobs = {pool.submit(group, root, key): key for key in keys}
                for job in as_completed(jobs):
                    try:
                        groups[jobs[job]] = job.result()
                    except BaseException:
                        _STOP.set()
                        raise
                    run.write_json(
                        root / "progress.json", dict(status="RUNNING", groups=groups, **state)
                    )
            require(set(groups) == set(keys), "incomplete matrix")
            freeze(
                root / "publication.json",
                dict(
                    schema=schema,
                    status="VERIFIED",
                    study_sha256=run.sha256(root / "study.json"),
                    parent=study["parent"],
                    groups=groups,
                    cases=fresh,
                    total_cases=fresh + reused,
                    reused_controls=study["reused_controls"],
                ),
            )
            run.write_json(root / "progress.json", dict(status="VERIFIED", groups=groups, **state))
        except BaseException as exc:
            run.write_json(
                root / "progress.json",
                dict(
                    status="INTERRUPTED" if isinstance(exc, InterruptedError) else "FAILED",
                    error=str(exc),
                    groups=groups,
                    **state,
                ),
            )
            raise
        finally:
            for sig, handle in handlers.items():
                signal.signal(sig, handle)
            _STOP = None


def execute(root: Path) -> None:
    arms = [f"{f}/{p}" for p in reversed(POLICIES) for f in FAMILIES]
    run_groups(root, prepare, arms, "grid-tp-minute-results-v1", 20, 4)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "run"))
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    (execute if args.action == "run" else prepare)(args.root.resolve(strict=True))
