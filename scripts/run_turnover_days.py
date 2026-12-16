"""Two-year paired study of hourly top size, grid spacing and purchase depth."""

from __future__ import annotations

import argparse
import multiprocessing as mp
import signal
import time
from contextlib import ExitStack
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import numpy as np

from scripts import research_sweep as run
from scripts import run_tp_minute as replay
from scripts.research_accounting_output import require
from scripts.research_sweep_matrix import _digest
from scripts.results_accounting import verified
from scripts.run_global_tp_release import ORDERS, read_binary, save_binary
from scripts.run_rank_exit import QueuedStop
from scripts.run_tp_buy_age import RECORDS, stage
from scripts.run_tp_exit_repricing import descriptor
from scripts.tp_adaptive_model import InsufficientEvidence, improvement, predict
from scripts.tp_minute_report import coverage
from scripts.turnover_days import score, source_days

Row = dict[str, Any]
PARENT = Path("/opt/grid-runs/tp-rank-exit-24m-20261211")
PARENT_SHA = "a304341c1909903b3d13b12320643a105b7ff0101c826ad4c1cf0ddaf6200f38"
EDITION = "d25b90f697e08be0e55fe85ddb61781d1c8da3229c05dd33a48a0b18c4fea3d9"
SEED = 20261211
TRAIN_MONTHS = ["2024-11", "2024-12", *(f"2025-{m:02d}" for m in range(1, 11))]


def first_year(history: Row) -> bool:
    return bool(history) and all(
        set(paths) == set(ORDERS)
        and all([m["month"] for m in paths[o]] == TRAIN_MONTHS for o in ORDERS)
        for paths in history.values()
    )


def configuration(coin: int, top: int, step: int, depth: int = 50) -> Row:
    require(
        coin in (5, 8) and top in (10, 11, 12) and step in (4, 5) and depth in (40, 45, 50),
        "unregistered turnover setting",
    )
    age, cut = (14, 1) if coin == 8 else (30, 0)
    cid = (
        f"s{2 * step:02d}-t{2 * coin:02d}-e08-g04+ps-k{top}-protected-fixed-venue-seats"
        f"-d{depth}-a{age}-cancel-ranktp{cut}-ranked"
    )
    return dict(
        id=cid,
        step_pct=f"{step}.0",
        tp_pct=f"{coin}.0",
        exchange_tp_pct="4.0",
        global_tp_pct="2.0",
        grid_depth_pct=str(depth),
        portfolio_selection_v1=dict(
            top_k=top, score="protected", weight="fixed", one_per_venue=True
        ),
        addition_age_v1=dict(days=age, resting_buy="cancel"),
        rank_exit_v1=dict(lower_tp_points=cut, resting_buy="ranked"),
    )


def terms(cfg: Row) -> tuple[int, int, int]:
    return (int(F(cfg["tp_pct"])), cfg["portfolio_selection_v1"]["top_k"], int(F(cfg["step_pct"])))


def prepare(root: Path) -> Row:
    pub = run.read_json(verified(PARENT / "publication.json", PARENT_SHA))
    parent = run.read_json(verified(PARENT / "study.json", pub["study_sha256"]))
    old = read_binary(PARENT / "comparison.bin", pub["results_sha256"])
    matrix = [configuration(c, k, g) for c in (8, 5) for k in (10, 11, 12) for g in (4, 5)]
    initial = [
        configuration(c, k, g)
        for c, k, g in [(8, 10, 5), (5, 12, 4), (8, 10, 4), (5, 12, 5), (8, 11, 5), (5, 11, 4)]
    ]
    controls = {}
    for cfg in initial[:2]:
        cid = cfg["id"]
        require(old["configs"][cid] == cfg, "changed parent control")
        controls[cid] = old["evidence"][cid]
    binary = descriptor(root / "build/grid_backtest")
    v = run.read_json(root / "validation.json")
    require(
        v["binary"] == binary and v["parent_sha256"] == PARENT_SHA and v["status"] == "VERIFIED",
        "unverified study executable",
    )
    for name, sha in v["evidence"].items():
        verified(root / name, sha)
    for name, sha in v["native"].items():
        verified(root / "native" / name, sha)
    refs: Row = {}
    common_inputs = None
    for order in ORDERS:
        ref = parent["references"][order]
        plan = run.read_json(verified(Path(ref["path"]), ref["sha256"]))
        inputs = _digest(
            {k: v for k, v in plan.items() if k not in ("intraminute_order_v1", "output_dir")}
        )
        require(
            common_inputs in (None, inputs)
            and len(plan["sources"]) == 5212
            and plan["intraminute_order_v1"] == order.upper()
            and plan["threads"] == 32
            and plan["execution_model"] == "limit_orders_v1"
            and plan["record_monthly_holding_v1"]
            and plan["selection_review_minutes"] == 60
            and parent["window"]
            == [plan["start_ms"], plan["end_ms"]]
            == [1730419200000, 1793491200000]
            and parent["records"] == RECORDS,
            "different sources, period or execution policy",
        )
        common_inputs = inputs
        output = root / "inputs" / (order + ".json")
        replay.freeze(output, dict(plan, record_trade_days_v1=True))
        refs[order] = descriptor(output)
    stamp = root / "source-days.json"
    raw_ref = parent["references"]["ohlc"]
    if not stamp.exists():
        raw = run.read_json(verified(Path(raw_ref["path"]), raw_ref["sha256"]))
        data = source_days(raw["sources"], *parent["window"])
        save_binary(root / "source-days.bin", data)
        replay.freeze(
            stamp,
            dict(
                file=descriptor(root / "source-days.bin"),
                reference=raw_ref,
                records=RECORDS,
                window=parent["window"],
                source_count=len(raw["sources"]),
            ),
        )
    days = run.read_json(stamp)
    require(
        days["reference"] == raw_ref
        and days["source_count"] == 5212
        and days["window"] == parent["window"]
        and days["records"] == RECORDS
        and days["file"]["path"] == str(root / "source-days.bin"),
        "unbound daily availability",
    )
    cov = coverage(days["file"])
    require(
        sum(v[0] for months in cov["venues"].values() for v in months) == RECORDS,
        "source day count differs",
    )
    return replay.freeze(
        root / "study.json",
        dict(
            schema="grid-turnover-days-v1",
            parent_sha256=PARENT_SHA,
            control_parent=str(PARENT),
            archive_edition=EDITION,
            controls=controls,
            binary=binary,
            references=refs,
            window=parent["window"],
            records=RECORDS,
            limits=parent["limits"],
            validation_sha256=run.sha256(root / "validation.json"),
            daily_coverage=days["file"],
            availability_receipt=run.sha256(stamp),
            matrix=matrix,
            initial=initial,
            depths=[40, 45],
            batch_size=12,
            adaptive_batch=2,
            seed=SEED,
            folds=[12, 15, 18, 21],
            training_months=12,
            target_pct=10,
            objectives=[
                "min_monthly_realized_rp_pct",
                "max_holding_days",
                "min_venue_active_day_share",
            ],
            calendar="UTC; count venues with observations in the window",
            coverage="every observed venue-month in both orders",
        ),
    )


def next_two(st: Row, history: Row) -> Row:
    options = {cfg["id"]: cfg for cfg in st["matrix"]}
    labels = sorted(options)
    remaining = sorted(set(labels) - history.keys())
    require(
        bool(remaining) and history.keys() <= options.keys() and first_year(history),
        "adaptive selection requires the first year",
    )
    level = [terms(options[c]) for c in labels]
    coords = np.array([[(k - 10) / 2, g - 4] for _, k, g in level])
    family = np.asarray([c for c, _, _ in level])
    decision: Row = dict(training_sha256=_digest(history), months=12)
    try:
        names, _, y, eligible, draws, probability, length = predict(
            history,
            12,
            st["seed"] + len(history),
            design=(labels, coords),
            families=family,
            holding_only=True,
        )
        anchors = y[[names.index(k) for k in st["controls"]]].min(axis=1)
        floor = anchors.min(axis=0) - np.maximum(np.ptp(anchors, axis=0), 1)
        gain = (
            improvement(draws.min(axis=2), y[eligible].min(axis=1), floor).mean(axis=0)
            * probability
        )
        require(bool(np.isfinite(gain).all()), "invalid expected improvement")
        remaining.sort(key=lambda k: (-gain[labels.index(k)], k))
        decision.update(
            method="paired hierarchical Matern GP, constrained expected hypervolume improvement",
            length=length,
            acquisition={k: float(gain[labels.index(k)]) for k in remaining},
        )
    except (InsufficientEvidence, np.linalg.LinAlgError, FloatingPointError) as exc:
        decision.update(method="registered exhaustive order", reason=str(exc))
    return dict(decision, configurations=[options[k] for k in remaining[:2]])


def depth_cases(st: Row, history: Row) -> Row:
    configs = {c["id"]: c for c in st["matrix"]}
    require(
        configs.keys() == history.keys() and first_year(history),
        "incomplete first-year design",
    )
    scores = {k: score(p, 0, 12) for k, p in history.items()}
    eligible = [
        k for k, s in scores.items() if s["active"] == s["possible"] and s["rp"] is not None
    ]

    def key(k: str, fast: bool) -> tuple[Any, ...]:
        s = scores[k]
        rp, days, share = F(s["rp"]), F(s["days"]), F(s["day_share"])
        return (days if fast else -rp, -share, -rp if fast else days, k)

    anchors = (
        list(dict.fromkeys(min(eligible, key=lambda k: key(k, fast)) for fast in (False, True)))
        if eligible
        else []
    )
    return dict(
        training_sha256=_digest(history),
        months=12,
        anchors=anchors,
        eligible=len(eligible),
        scores_sha256=_digest(scores),
        configurations=[
            configuration(*terms(configs[k]), depth=d) for k in anchors for d in st["depths"]
        ],
    )


def execute(root: Path, pilot: bool) -> None:
    stop = mp.get_context("fork").Event()
    replay._STOP = stop

    def leave(*_: Any) -> None:
        raise QueuedStop("stopped while queued")

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, leave)
    with ExitStack() as stack:
        while True:
            try:
                stack.enter_context(run.HeavyJobLock())
                break
            except BlockingIOError:
                time.sleep(10)
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stop.set())
        st = prepare(root)
        run.LIMITS, run._ACTIVE_JOB_ROOT = st["limits"], root
        run.check_resources(run.resource_observation(root), st["limits"])
        if (root / "streamlit-publication.json").is_file():
            from scripts.build_results_gallery import verify_comparison

            proof = run.read_json(root / "streamlit-publication.json")
            path = verified(root / "publication.json", proof["publication_sha256"])
            verify_comparison(path, run.read_json(path))
            run.write_json(
                root / "progress.json",
                dict(status="PUBLISHED", completed=proof["cases"], total=proof["cases"]),
            )
            return
        if not pilot:
            source = Path(__file__).resolve().parents[1]
            modules = sorted([*source.glob("scripts/**/*.py"), *source.glob("src/**/*.py")])
            replay.freeze(
                root / "runner.json",
                dict(
                    study_sha256=run.sha256(root / "study.json"),
                    files={str(f.relative_to(source)): run.sha256(f) for f in modules},
                    dependencies=run.sha256(source / "uv.lock"),
                ),
            )
        stages = {"initial": st["initial"]}
        groups: Row = {}
        history = stage(root, st, "initial", st["initial"], groups, 0, 32, stop)
        if pilot:
            return
        for n in range(1, 4):
            if stop.is_set():
                raise InterruptedError("stopped at verified boundary")
            label = f"adaptive-{n}"
            decision = replay.freeze(root / (label + ".json"), next_two(st, history))
            cases = decision["configurations"]
            stages[label] = cases
            history.update(stage(root, st, label, cases, groups, 2 * len(history), 32, stop))
        depth = replay.freeze(root / "depth-decision.json", depth_cases(st, history))
        fresh = depth["configurations"]
        total = 2 * (len(history) + len(fresh))
        if stop.is_set():
            raise InterruptedError("stopped before depth comparison")
        if fresh:
            stages["depth"] = fresh
            stage(root, st, "depth", fresh, groups, 2 * len(history), total, stop)
        if stop.is_set():
            raise InterruptedError("stopped before analysis")
        replay.freeze(
            root / "runs-verified.json",
            dict(
                study_sha256=run.sha256(root / "study.json"),
                decision_sha256=run.sha256(root / "depth-decision.json"),
                groups=groups,
                trajectories=total,
            ),
        )
        run.write_json(
            root / "progress.json", dict(status="ANALYSIS", completed=total, total=total)
        )
        from scripts.turnover_days_report import publish

        publish(root, st, groups, stages)
        run.write_json(
            root / "progress.json",
            dict(status="PUBLISHED", completed=total, total=total, finished_utc=int(time.time())),
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("initial", "run"))
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    try:
        execute(root, args.action == "initial")
    except QueuedStop:
        return
    except BaseException as err:
        p = root / "progress.json"
        state = run.read_json(p) if p.is_file() else {}
        run.write_json(
            p,
            dict(
                state,
                status="INTERRUPTED" if isinstance(err, InterruptedError) else "FAILED",
                error=str(err),
                updated_utc=int(time.time()),
            ),
        )
        raise


if __name__ == "__main__":
    main()
