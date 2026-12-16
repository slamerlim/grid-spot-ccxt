"""Run eight immutable paired rounds of the two-year protected-seat study."""

from __future__ import annotations

import argparse
import itertools
import multiprocessing as mp
import signal
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts import run_tp_minute as replay
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.run_global_tp_release import EXPECTED, ORDERS, WINDOWS
from scripts.run_tp_exit_repricing import descriptor

Row = dict[str, Any]
PARENT = Path("/opt/grid-runs/tp-signal-24m-20261208")
PARENT_SHA = "e975551f8c76e8d6a43d3a14f2ceac8224bc68e46a9a3af87bd39c9c9c714993"
GRID = list(itertools.product((10, 11, 12), (50, 55, 60), (6, 7, 8), (3, 4, 5)))
CONTROLS = [
    (10, 50, 8, 4),
    (10, 60, 8, 3),
    (10, 60, 8, 4),
    (10, 60, 8, 5),
    (12, 50, 8, 4),
    (12, 60, 8, 4),
]
ANCHORS = [(12, 60, 7, 4), (10, 50, 7, 4)]
SEED = 20261208


def config(x: tuple[int, ...]) -> Row:
    k, depth, coin, venue = x
    identity = f"s10-t{2 * coin:02d}-e{2 * venue:02d}-g04+ps-k{k}-protected-fixed-venue-seats"
    if depth != 60:
        identity += f"-d{depth}"
    return dict(
        id=identity,
        step_pct="5.0",
        global_tp_pct="2.0",
        tp_pct=f"{coin}.0",
        exchange_tp_pct=f"{venue}.0",
        grid_depth_pct=str(depth),
        portfolio_selection_v1=dict(top_k=k, weight="fixed", score="protected", one_per_venue=True),
    )


def prepare(root: Path) -> Row:
    pub = run.read_json(verified(PARENT / "publication.json", PARENT_SHA))
    previous = run.read_json(verified(PARENT / "study.json", pub["study_sha256"]))
    require(
        previous["window"] == list(WINDOWS["continuous"])
        and previous["records"] == EXPECTED["continuous"],
        "parent historical window changed",
    )
    inputs = root / "inputs"
    inputs.mkdir(exist_ok=True)
    refs: Row = {}
    for order in ORDERS:
        ref = previous["references"]["D/" + order]
        base = run.read_json(verified(Path(ref["path"]), ref["sha256"]))
        require(
            base["intraminute_order_v1"] == order.upper()
            and base["reprice_sell_on_scope_tp_v1"]
            and base["release_closed_pairs_on_global_tp_v1"]
            and base["release_closed_pairs_on_venue_tp_v1"]
            and base["execution_model"] == "limit_orders_v1"
            and len(base["sources"]) == 5212
            and not any(
                base.get(f)
                for f in (
                    "review_pending_sell_once_after_day_v1",
                    "hourly_pending_sell_reprice_v1",
                    "reprice_on_each_observation_v1",
                    "pending_sell_reprice_minutes_v1",
                )
            ),
            "unexpected rules",
        )
        path = inputs / (order + ".json")
        replay.freeze(path, dict(base, record_monthly_holding_v1=True))
        refs[order] = descriptor(path)
    validation = descriptor(root / "validation.json")
    evidence = run.read_json(root / "validation.json")
    binary = descriptor(root / "build/grid_backtest")
    require(
        evidence["status"] == "VERIFIED" and evidence["binary_sha256"] == binary["sha256"],
        "unverified executable",
    )
    for file, sha in evidence["evidence"].items():
        verified(root / file, sha)
    return replay.freeze(
        root / "study.json",
        dict(
            schema="grid-adaptive-tp-two-year-v1",
            parent=descriptor(PARENT / "publication.json"),
            window=previous["window"],
            records=previous["records"],
            limits=previous["limits"],
            binary=binary,
            validation=validation,
            templates=refs,
            universe=[list(x) for x in GRID],
            controls=[list(x) for x in CONTROLS],
            seed=SEED,
            anchors=[list(x) for x in ANCHORS],
            rounds=8,
            new_per_round=2,
            train_end_exclusive="2025-11-01",
            folds=[[n, n + 3] for n in (12, 15, 18, 21)],
            criteria=[
                "target_both_10_and_full_activity",
                "coverage",
                "shorter_worst_holding",
                "lower_worst_concentration",
                "higher_worst_rp",
            ],
            policy="constant_configuration",
            evidence_labels=["technical_control_replay", "new_retrospective_experiment"],
            inputs_to_selection=[
                "training-prefix months only",
                "input coordinates",
                "predeclared seed",
            ],
        ),
    )


def run_study(root: Path, first_only: bool = False) -> None:
    with run.HeavyJobLock():
        study = prepare(root)
        from scripts.tp_adaptive_model import method_identity

        replay.freeze(root / "selection-method.json", method_identity())
        run.LIMITS, run._ACTIVE_JOB_ROOT = study["limits"], root
        ctx = mp.get_context("fork")
        stop_event = ctx.Event()
        replay._STOP = stop_event

        def stop(*_: Any) -> None:
            stop_event.set()

        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, stop)
        groups: Row = {}
        seen: list[tuple[int, ...]] = []
        for n in range(8):
            folder = root / "rounds" / f"{n:02d}"
            folder.mkdir(parents=True, exist_ok=True)
            decision = folder / "decision.json"
            if n == 0:
                pick = replay.freeze(
                    decision,
                    dict(method="fixed anchors and controls", seed=SEED, new=study["anchors"]),
                )
            else:
                from scripts.tp_adaptive_model import choose_round

                pick = replay.freeze(decision, choose_round(root, n))
            new = [tuple(x) for x in pick["new"]]
            require(
                len(set(new)) == 2 and all(x in GRID and x not in CONTROLS + seen for x in new),
                "duplicate or unauthorized point",
            )
            seen.extend(new)
            # Both readers use identical configurations and share the file cache.
            batches = {f"round{n:02d}": new}
            if n == 0:
                batches.update(controlA=CONTROLS[:3], controlB=CONTROLS[3:])
            manifest = folder / "study.json"
            arms = {f"{key}/signal": [config(x) for x in pts] for key, pts in batches.items()}
            refs = {f"{key}/{o}": study["templates"][o] for key in batches for o in ORDERS}
            replay.freeze(
                manifest,
                dict(
                    binary=study["binary"],
                    records=study["records"],
                    configs=arms,
                    references=refs,
                    parent_sha256=run.sha256(root / "study.json"),
                    decision_sha256=run.sha256(decision),
                ),
            )
            keys = [arm + "/" + o for arm in arms for o in ORDERS]
            run.write_json(
                root / "progress.json",
                dict(status="RUNNING", round=n, new_chosen=len(seen), groups=groups, active=keys),
            )
            with ProcessPoolExecutor(max_workers=len(keys), mp_context=ctx) as pool:
                jobs = {key: pool.submit(replay.group, root, key, manifest) for key in keys}
                try:
                    for key, job in jobs.items():
                        groups[key] = job.result()
                except BaseException:
                    stop_event.set()
                    raise
            from scripts.tp_adaptive_panel import extract_round

            extract_round(root, n, groups)
            if first_only:
                return
        roster = replay.freeze(
            root / "roster.json",
            dict(
                controls=study["controls"],
                new=[list(x) for x in seen],
                decisions=[
                    run.sha256(root / "rounds" / f"{i:02d}" / "decision.json") for i in range(8)
                ],
            ),
        )
        require(len(roster["new"]) == 16 and len(groups) == 20, "incomplete adaptive study")
        replay.freeze(
            root / "publication.json",
            dict(
                schema="grid-adaptive-tp-results-v1",
                status="VERIFIED",
                parent=study["parent"],
                study_sha256=run.sha256(root / "study.json"),
                roster_sha256=run.sha256(root / "roster.json"),
                groups=groups,
                cases=44,
                total_cases=44,
                reused_controls={},
            ),
        )
        from scripts.tp_adaptive_report import publish

        publish(root)
        run.write_json(
            root / "progress.json",
            dict(status="PUBLISHED", groups=groups, configurations=22, new=16),
        )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("--first-only", action="store_true")
    args = p.parse_args()
    root = args.root.resolve(strict=True)
    try:
        run_study(root, args.first_only)
    except Exception as exc:
        # A second launcher can fail on the shared lock. It must not overwrite
        # the active owner's status.
        if replay._STOP is not None:
            state = (
                run.read_json(root / "progress.json") if (root / "progress.json").exists() else {}
            )
            run.write_json(
                root / "progress.json",
                {
                    **state,
                    "status": "INTERRUPTED" if replay._STOP.is_set() else "FAILED",
                    "error": str(exc),
                },
            )
        raise
