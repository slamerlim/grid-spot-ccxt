"""Paired two-year LIMIT experiment in coin TP and cancellation of an accepted BUY."""

from __future__ import annotations

import argparse
import multiprocessing as mp
import signal
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import numpy as np

from scripts import research_sweep as run
from scripts import run_tp_minute as replay
from scripts.build_results_gallery import verify_comparison
from scripts.research_accounting_output import require
from scripts.research_sweep_matrix import _digest
from scripts.research_sweep_sources import identity
from scripts.results_accounting import verified
from scripts.run_global_tp_release import ORDERS, WINDOWS, read_binary
from scripts.run_rank_exit import QueuedStop
from scripts.run_tp_buy_age import RECORDS, leader_configuration, stage
from scripts.run_turnover_days import SEED, first_year
from scripts.tp_adaptive_model import InsufficientEvidence, improvement, predict
from scripts.tp_adaptive_panel import VENUES, monthly
from scripts.tp_fast_report import original_frame
from scripts.tp_minute_report import coverage

Row = dict[str, Any]
PARENT = Path("/opt/grid-runs/tp-turnover-days-24m-20261211")
PARENT_SHA = "161d823a3e057de136f4d0809a91b3d68ed680dade6152dfd4394d810cb52c76"
PRIOR = PARENT.parent / "tp-leader-additions-24m-20261210"
PRIOR_SHA = "20b36990df3e3e75390e3bc9586ff595214b600149c62667424396805ea2ba8d"
EDITION = "b7dd9cbcea814511fc03696f9dd0e04e2fd42d93c5a423bf10dfdea511534ed2"


def config(tp: int, grace: bool, depth: int = 40) -> Row:
    require(tp in (5, 6, 7) and depth in (40, 45, 50), "unexpected TP or BUY depth")
    row = leader_configuration(12, days=30, coin=tp)
    row["id"] = row["id"].replace("-d50-", f"-d{depth}-")
    row["grid_depth_pct"] = str(depth)
    if grace:
        row["id"] += "-ranktp0-ranked"
        row["rank_exit_v1"] = dict(lower_tp_points=0, resting_buy="ranked")
    return row


def parent_data(path: Path, checksum: str) -> tuple[Row, Row]:
    pub = run.read_json(verified(path / "publication.json", checksum))
    verify_comparison(path / "publication.json", pub)
    return pub, read_binary(path / "comparison.bin", pub["results_sha256"])


def verify_inputs(root: Path, st: Row) -> Row:
    refs = st["references"]
    plans = [run.read_json(verified(Path(refs[o]["path"]), refs[o]["sha256"])) for o in ORDERS]
    require(
        [p["intraminute_order_v1"] for p in plans] == [o.upper() for o in ORDERS]
        and all(
            {k: v for k, v in plans[0].items() if k not in ("output_dir", "intraminute_order_v1")}
            == {k: v for k, v in p.items() if k not in ("output_dir", "intraminute_order_v1")}
            for p in plans[1:]
        ),
        "orders differ in their research inputs",
    )
    plan = plans[0]
    sources = plan["sources"]
    require(
        len(sources) == len({s["id"] for s in sources}) == 5212
        and {s["venue"] for s in sources} == set(VENUES)
        and [plan["start_ms"], plan["end_ms"]] == st["window"] == list(WINDOWS["continuous"])
        and plan["record_trade_days_v1"]
        and plan["record_monthly_holding_v1"]
        and plan["selection_review_minutes"] == 60
        and plan["threads"] == 32
        and plan["execution_model"] == "limit_orders_v1"
        and plan["runtime_limits"] == st["limits"]
        and st["records"] == RECORDS,
        "source universe, schedule or execution differs",
    )
    for s in sources:
        require(
            identity(Path(s["path"]).lstat()) == s["identity"]
            and s["audit"]["complete"]
            and s["audit"]["sha256"] == s["sha256"],
            f"source evidence differs for {s['id']}",
        )
    rule_files = sorted(
        {
            (r["snapshot_path"], r["snapshot_sha256"])
            if "snapshot_path" in r
            else (r["path"], r["sha256"])
            for r in (s["rules_snapshot"] for s in sources)
        }
    )
    for path, sha in rule_files:
        verified(Path(path), sha)
    for part in plan["selection_features"]["parts"]:
        verified(Path(part["path"]), part["sha256"])
    evidence = dict(
        parent_sha256=PARENT_SHA,
        references=refs,
        binary=st["binary"],
        sources_sha256=_digest([[s["id"], s["identity"], s["sha256"]] for s in sources]),
        rules_sha256=_digest([[s["id"], s["rules"], s["rules_snapshot"]] for s in sources]),
        feature_parts=plan["selection_features"]["parts"],
        source_count=len(sources),
        bytes=sum(s["bytes"] for s in sources),
        records=RECORDS,
    )
    receipt = root / "input-verification.json"
    if not receipt.exists():

        def check(s: Row) -> None:
            path = Path(s["path"])
            verified(path, s["sha256"])
            require(
                identity(path.lstat()) == s["identity"], "source changed during hash verification"
            )

        with ThreadPoolExecutor(max_workers=8) as readers:
            for _ in readers.map(check, sources):
                pass
    return replay.freeze(receipt, evidence)


def prepare(root: Path) -> tuple[Row, Row]:
    pub, result = parent_data(PARENT, PARENT_SHA)
    pst = run.read_json(verified(PARENT / "study.json", pub["study_sha256"]))
    _, old = parent_data(PRIOR, PRIOR_SHA)
    verified(Path(pst["binary"]["path"]), pst["binary"]["sha256"])
    stamp = run.read_json(verified(PARENT / "source-days.json", pst["availability_receipt"]))
    require(stamp["file"] == pst["daily_coverage"], "changed daily coverage reference")
    observed = coverage(pst["daily_coverage"])
    verify_inputs(root, pst)
    training: Row = {}
    for tp, grace, depth in (
        (5, False, 50),
        (6, False, 50),
        (7, False, 50),
        (5, True, 40),
        (5, True, 45),
        (5, True, 50),
    ):
        cfg = config(tp, grace, depth)
        src = result if grace else old
        cid = cfg["id"]
        require(src["configs"][cid] == cfg, "changed historical training terms")
        training[cid] = {o: src["monthly"][cid][o][:12] for o in ORDERS}
    require(first_year(training), "unexpected training months")
    baseline = config(5, True)["id"]
    reuse = result["evidence"][baseline]
    for order in ORDERS:
        proof = reuse[order]
        group = proof["group"]
        require(proof["receipt_sha256"] == pub["groups"][group], "unbound control group")
        f = original_frame(
            PARENT / "runs" / group / "verified.json", proof["receipt_sha256"], baseline
        )
        require(
            f["trade_hash"] == proof["trade_hash"]
            and f["pair_fingerprint"] == proof["pairs"]
            and monthly(f, observed, 24) == result["monthly"][baseline][order],
            "saved control differs from its native financial frame",
        )
    st = replay.freeze(
        root / "study.json",
        dict(
            schema="grid-tp-buy-grace-study-v1",
            parent_sha256=PARENT_SHA,
            training_parent_sha256=PRIOR_SHA,
            configurations=[config(tp, g) for tp in (5, 6) for g in (True, False)],
            control=baseline,
            controls={},
            reused_control=reuse,
            training_sha256=_digest(training),
            input_receipt_sha256=run.sha256(root / "input-verification.json"),
            archive_edition=EDITION,
            seed=SEED,
            folds=[12, 15, 18, 21],
            target_pct=10,
            minimum_month_coverage="all_observed",
            **{
                k: pst[k]
                for k in ("references", "binary", "records", "limits", "window", "daily_coverage")
            },
        ),
    )
    return st, training


def choose(st: Row, history: Row) -> Row:
    require(first_year(history), "adaptive choice accepts only the first twelve months")
    allowed = {
        config(t, g, d)["id"]: (t, g, d)
        for t, g, d in [
            (5, False, 50),
            (6, False, 50),
            (7, False, 50),
            (5, True, 45),
            (5, True, 50),
            (5, True, 40),
            (6, True, 40),
            (5, False, 40),
            (6, False, 40),
        ]
    }
    options = {c["id"] for c in st["configurations"]} - history.keys()
    require(bool(options) and history.keys() <= allowed.keys(), "unexpected or exhausted design")
    labels = sorted(allowed)
    coords = np.array([[(allowed[k][0] - 5) / 2, (allowed[k][2] - 40) / 10] for k in labels])
    families = np.array([int(allowed[k][1]) for k in labels])
    decision: Row = dict(months=12, training_sha256=_digest(history))
    try:
        names, _, y, valid, draws, probability, length = predict(
            history, 12, st["seed"], design=(labels, coords), families=families, holding_only=True
        )
        front = y[valid].min(axis=1)
        require(len(front) > 0, "missing monthly-covered training control")
        floor = y[names.index(st["control"])].min(axis=0) - np.maximum(np.ptp(front, axis=0), 1)
        gain = improvement(draws.min(axis=2), front, floor).mean(axis=0) * probability
        require(bool(np.isfinite(gain).all()), "invalid acquisition score")
        order = sorted(options, key=lambda k: (-gain[labels.index(k)], k))
        decision.update(
            method="paired hierarchical Matern GP, constrained EHVI",
            length=length,
            acquisition={k: float(gain[labels.index(k)]) for k in order},
        )
    except (InsufficientEvidence, np.linalg.LinAlgError, FloatingPointError) as exc:
        order = sorted(options)
        decision.update(method="registered order", reason=str(exc))
    first = config(6, True)["id"]
    return dict(decision, choice=first if first in options else order[0])


def execute(root: Path, first_only: bool) -> None:
    stop = mp.get_context("fork").Event()
    replay._STOP = stop

    def queued(*_: Any) -> None:
        raise QueuedStop("stopped while waiting for worker")

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, queued)
    with ExitStack() as stack:
        while True:
            try:
                stack.enter_context(run.HeavyJobLock())
                break
            except BlockingIOError:
                time.sleep(5)
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stop.set())
        if (root / "streamlit-publication.json").is_file():
            proof = run.read_json(root / "streamlit-publication.json")
            path = verified(root / "publication.json", proof["publication_sha256"])
            verify_comparison(path, run.read_json(path))
            run.write_json(root / "progress.json", dict(status="PUBLISHED", completed=8, total=8))
            return
        run._ACTIVE_JOB_ROOT = root
        pst = run.read_json(PARENT / "study.json")
        run.LIMITS = pst["limits"]
        run.check_resources(run.resource_observation(root), run.LIMITS)
        st, history = prepare(root)
        source = Path(__file__).resolve().parents[1]
        replay.freeze(
            root / ("first-runner.json" if first_only else "runner.json"),
            dict(
                study_sha256=run.sha256(root / "study.json"),
                files={
                    str(p.relative_to(source)): run.sha256(p)
                    for p in sorted([*source.glob("scripts/**/*.py"), *source.glob("src/**/*.py")])
                },
                dependencies=run.sha256(source / "uv.lock"),
            ),
        )
        groups: Row = {}
        stages: Row = {}
        for i in range(1, 4):
            if stop.is_set():
                raise InterruptedError("stopped at a verified boundary")
            name = f"trial-{i}"
            decision = replay.freeze(root / (name + ".json"), choose(st, history))
            cid = decision["choice"]
            cfg = next(c for c in st["configurations"] if c["id"] == cid)
            stages[name] = [cfg]
            history.update(stage(root, st, name, [cfg], groups, i * 2, 8, stop))
            if first_only:
                return
        replay.freeze(
            root / "runs-verified.json",
            dict(
                study_sha256=run.sha256(root / "study.json"),
                groups=groups,
                fresh=6,
                reused=2,
                total=8,
                decisions=[run.sha256(root / (n + ".json")) for n in stages],
            ),
        )
        if stop.is_set():
            raise InterruptedError("stopped before publication")
        run.write_json(root / "progress.json", dict(status="ANALYSIS", completed=8, total=8))
        from scripts.tp_buy_grace_report import publish

        publish(root, st, stages, groups)
        run.write_json(
            root / "progress.json",
            dict(status="PUBLISHED", completed=8, total=8, finished_utc=int(time.time())),
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("first", "run"))
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    try:
        execute(root, args.action == "first")
    except QueuedStop:
        return
    except BaseException as exc:
        path = root / "progress.json"
        prior = run.read_json(path) if path.is_file() else {}
        run.write_json(
            path,
            dict(
                prior,
                status="INTERRUPTED" if isinstance(exc, InterruptedError) else "FAILED",
                error=str(exc),
            ),
        )
        raise


if __name__ == "__main__":
    main()
