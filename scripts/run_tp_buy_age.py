"""Paired two-year LIMIT study of grid spacing, aged BUYs and aggregate TP thresholds."""

from __future__ import annotations

import argparse
import multiprocessing as mp
import signal
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts import run_tp_minute as replay
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.results_gallery import DEFAULT, Gallery
from scripts.run_global_tp_release import ORDERS, read_binary
from scripts.run_tp_exit_repricing import descriptor
from scripts.tp_adaptive_panel import (
    compare_control,
    monthly,
    persist_training,
    read_training,
    source_frames,
)
from scripts.tp_fast_report import original_frame
from scripts.tp_minute_report import coverage

Row = dict[str, Any]
PARENT = Path("/opt/grid-runs/tp-sell-policy-24m-20261208-r2")
PARENT_SHA = "92c1d95d2e8fda3133459fbc63974e1cb5919c7c108df34f9b6ab07c61fae4c4"
LEADER_PARENT = Path("/opt/grid-runs/tp-buy-age-levels-24m-20261209")
LEADER_PARENT_SHA = "c4d607b7b38b6301b781dae32eba7e3c0648e6f00292674723923e1808975f7d"
RECORDS = 2_849_453_500


def configuration(
    top: int,
    step: int = 5,
    venue: int = 4,
    global_tp: int = 2,
    days: int = 0,
    resting: str = "",
    *,
    coin: int | None = None,
    additions: int | None = None,
) -> Row:
    center = 8 if top == 10 else 6
    coin = center if coin is None else coin
    require(
        top in (10, 12)
        and step in (4, 5, 6)
        and venue in range(2, 7)
        and global_tp in range(1, 7)
        and (
            (days == 0 and not resting)
            or (days in (14, 21, 30, 45, 60) and resting in ("keep", "cancel"))
        )
        and coin in (center - 1, center, center + 1)
        and additions in (None, 2, 3),
        "unknown study setting",
    )
    cid = (
        f"s{step * 2:02d}-t{coin * 2:02d}-e{venue * 2:02d}-g{global_tp * 2:02d}"
        f"+ps-k{top}-protected-fixed-venue-seats-d50"
    )
    rule = {"addition_age_v1": {"days": days, "resting_buy": resting}} if days else {}
    return dict(
        id=cid
        + (f"-a{days}-{resting}" if days else "")
        + (f"-maxadd{additions}" if additions else ""),
        step_pct=f"{step}.0",
        tp_pct=f"{coin}.0",
        exchange_tp_pct=f"{venue}.0",
        global_tp_pct=f"{global_tp}.0",
        grid_depth_pct="50",
        portfolio_selection_v1=dict(
            one_per_venue=True, score="protected", top_k=top, weight="fixed"
        ),
        **rule,
        **({"max_additions_v1": additions} if additions else {}),
    )


def required_cases() -> dict[str, list[Row]]:
    grid = [configuration(k, s) for k in (10, 12) for s in (4, 5, 6)]
    age = [
        configuration(k, days=d, resting=p)
        for k in (10, 12)
        for d in (30, 60)
        for p in ("cancel", "keep")
    ]
    tp = [
        configuration(k, venue=v, global_tp=g)
        for k in (10, 12)
        for v in range(2, 7)
        for g in range(1, 7)
        if (v, g) != (4, 2)
    ]
    return {"grid": grid, "age": age, "tp": tp}


def leader_configuration(
    top: int, *, days: int | None = None, coin: int | None = None, additions: int | None = None
) -> Row:
    return configuration(
        top,
        5 if top == 10 else 4,
        days=(60 if top == 10 else 30) if days is None else days,
        resting="cancel",
        coin=coin,
        additions=additions,
    )


def leader_cases() -> dict[str, list[Row]]:
    cases: list[Row] = []
    for top, center in ((10, 8), (12, 6)):
        cases.extend(leader_configuration(top, days=d) for d in (14, 21, 30, 45, 60))
        cases.extend(leader_configuration(top, coin=c) for c in (center - 1, center + 1))
        cases.extend(leader_configuration(top, additions=n) for n in (2, 3))
    return {"single": cases}


def prepare(root: Path, leaders: bool = False) -> Row:
    parent, parent_sha = (LEADER_PARENT, LEADER_PARENT_SHA) if leaders else (PARENT, PARENT_SHA)
    publication = run.read_json(verified(parent / "publication.json", parent_sha))
    prev = run.read_json(verified(parent / "study.json", publication["study_sha256"]))
    parent_results = read_binary(parent / "comparison.bin", publication["results_sha256"])
    require(
        prev["records"] == RECORDS and prev["window"] == [1730419200000, 1793491200000],
        "wrong two-year parent",
    )
    validation = run.read_json(root / "validation.json")
    binary = descriptor(root / "build/grid_backtest")
    require(
        validation["status"] == "VERIFIED" and binary["sha256"] == validation["binary_sha256"],
        "build or validation mismatch",
    )
    for file, sha in validation["evidence"].items():
        verified(root / file, sha)
    for file, sha in validation["native"].items():
        verified(root / "native" / file, sha)
    (root / "inputs").mkdir(exist_ok=True)
    refs: Row = {}
    for o in ORDERS:
        ref = prev["references"][o if leaders else "seats/" + o]
        template = run.read_json(verified(Path(ref["path"]), ref["sha256"]))
        require(
            len(template["sources"]) == 5212
            and len({r["venue"] for r in template["sources"]}) == 7
            and template["intraminute_order_v1"] == o.upper()
            and template["threads"] == 32
            and template["execution_model"] == "limit_orders_v1"
            and template["selection_review_minutes"] == 60,
            "different input or execution setting",
        )
        if refs:
            other = run.read_json(Path(next(iter(refs.values()))["path"]))
            require(
                template["sources"] == other["sources"]
                and template["selection_features"] == other["selection_features"],
                "input order mismatch",
            )
        file = root / "inputs" / (o + ".json")
        replay.freeze(file, dict(template, buy_age_tp_study_v1=True))
        refs[o] = descriptor(file)
    controls = {}
    for top in (10, 12):
        if leaders:
            cfg = leader_configuration(top)
            cid = cfg["id"]
            require(parent_results["configs"][cid] == cfg, "published leader parameters changed")
            controls[cid] = parent_results["evidence"][cid]
            continue
        cfg = configuration(top)
        name = "seats|" + cfg["id"]
        require(prev["bases"][name]["config"] == cfg, "parent control terms changed")
        controls[cfg["id"]] = parent_results["evidence"][name + "|once60"]
    path = root / "study.json"
    edition = (
        run.read_json(path)["archive_edition"] if path.exists() else Gallery(DEFAULT).directory.name
    )
    return replay.freeze(
        path,
        dict(
            schema="grid-leader-additions-study-v1" if leaders else "grid-buy-age-tp-study-v1",
            parent_sha256=parent_sha,
            **(dict(control_parent=str(parent), batch_size=18) if leaders else {}),
            archive_edition=edition,
            records=RECORDS,
            binary=binary,
            limits=prev["limits"],
            window=prev["window"],
            references=refs,
            controls=controls,
            required=leader_cases() if leaders else required_cases(),
            max_joint_per_control=1 if leaders else 2,
            selection_months=12,
            folds=[12, 15, 18, 21],
            seed=20261210 if leaders else 20261209,
            validation_sha256=run.sha256(root / "validation.json"),
        ),
    )


def stage(
    root: Path, st: Row, name: str, cases: list[Row], groups: Row, done: int, total: int, stop: Any
) -> Row:
    folder = root / "rounds" / name
    folder.mkdir(parents=True, exist_ok=True)
    arms = {}
    refs = {}
    batch_size = st.get("batch_size", 16)
    for first in range(0, len(cases), batch_size):
        batch = f"{name}{first // batch_size:02d}"
        arms[batch + "/once60"] = cases[first : first + batch_size]
        for o in ORDERS:
            refs[batch + "/" + o] = st["references"][o]
    path = folder / "study.json"
    replay.freeze(
        path,
        dict(
            configs=arms,
            references=refs,
            study_sha256=run.sha256(root / "study.json"),
            binary=st["binary"],
            records=st["records"],
        ),
    )
    keys = [arm + "/" + o for arm in arms for o in ORDERS]
    seal = folder / "verified.json"
    if seal.is_file():
        receipt = run.read_json(seal)
        require(
            receipt["manifest_sha256"] == run.sha256(path)
            and receipt["records_per_config"] == RECORDS
            and set(receipt["groups"]) == set(keys)
            and receipt["control_orders"] == 2 * sum(c["id"] in st["controls"] for c in cases),
            "completed stage differs from frozen design",
        )
        verified(folder / "training-receipt.json", receipt["training_receipt"])
        for key, sha in receipt["groups"].items():
            verified(root / "runs" / key / "verified.json", sha)
            groups[key] = sha
        prefix: Row = read_training(folder)["cases"]
        return prefix

    def progress() -> None:
        run.write_json(
            root / "progress.json",
            dict(
                status="RUNNING",
                stage=name,
                completed=done,
                total=total,
                active=[k for k in keys if k not in groups],
                verified_groups=groups,
                updated_utc=int(time.time()),
            ),
        )

    progress()
    if keys:
        with ProcessPoolExecutor(max_workers=2, mp_context=mp.get_context("fork")) as pool:
            jobs = {pool.submit(replay.group, root, k, path): k for k in keys}
            try:
                for job in as_completed(jobs):
                    key = jobs[job]
                    groups[key] = job.result()
                    done += len(arms[key.rsplit("/", 1)[0]])
                    progress()
            except BaseException:
                stop.set()
                for job in jobs:
                    job.cancel()
                raise
    history: Row = {}
    cov = coverage(st.get("daily_coverage"))
    for key in keys:
        arm, o = key.rsplit("/", 1)
        for cfg, frame in zip(arms[arm], source_frames(root, key, groups[key]), strict=True):
            cid = cfg["id"]
            require(
                frame["id"] == cid
                and frame.get("addition_age_v1") == cfg.get("addition_age_v1")
                and frame.get("max_additions_v1") == cfg.get("max_additions_v1")
                and frame.get("rank_exit_v1") == cfg.get("rank_exit_v1"),
                "unexpected financial frame",
            )
            if cid in st["controls"]:
                parent = st["controls"][cid][o]
                original = original_frame(
                    Path(st.get("control_parent", PARENT))
                    / "runs"
                    / parent["group"]
                    / "verified.json",
                    parent["receipt_sha256"],
                    cid,
                )
                compare_control(frame, original, trade_days="daily_coverage" in st)
            history.setdefault(cid, {})[o] = monthly(frame, cov, 12)
    require(
        len(history) == len(cases) and all(set(x) == set(ORDERS) for x in history.values()),
        "incomplete paired stage",
    )
    persist_training(folder, dict(months=cov["months"][:12], cases=history))
    replay.freeze(
        folder / "verified.json",
        dict(
            groups={k: groups[k] for k in keys},
            records_per_config=RECORDS,
            control_orders=sum(k in st["controls"] for k in history) * 2,
            manifest_sha256=run.sha256(path),
            training_receipt=run.sha256(folder / "training-receipt.json"),
        ),
    )
    persisted: Row = read_training(folder)["cases"]
    return persisted


def execute(root: Path, grid_only: bool, leaders: bool = False) -> None:
    st = prepare(root, leaders)
    stop = mp.get_context("fork").Event()
    replay._STOP = stop
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    with ExitStack() as stack:
        while True:
            try:
                stack.enter_context(run.HeavyJobLock())
                break
            except BlockingIOError:
                if stop.wait(30):
                    return
        if not grid_only:
            base = Path(__file__).resolve().parents[1]
            files = sorted([*base.glob("scripts/**/*.py"), *base.glob("src/**/*.py")])
            replay.freeze(
                root / "runner.json",
                dict(
                    study_sha256=run.sha256(root / "study.json"),
                    files={str(p.relative_to(base)): run.sha256(p) for p in files},
                    dependencies=run.sha256(base / "uv.lock"),
                ),
            )
        if (root / "streamlit-publication.json").is_file():
            saved = run.read_json(root / "streamlit-publication.json")
            pub = run.read_json(verified(root / "publication.json", saved["publication_sha256"]))
            from scripts.build_results_gallery import verify_comparison

            verify_comparison(root / "publication.json", pub)
            require(saved["cases"] == pub["cases"], "published trajectory count changed")
            if run.read_json(root / "progress.json")["status"] != "PUBLISHED":
                run.write_json(
                    root / "progress.json",
                    dict(status="PUBLISHED", completed=pub["cases"], total=pub["cases"]),
                )
            return
        run.LIMITS, run._ACTIVE_JOB_ROOT = st["limits"], root
        run.check_resources(run.resource_observation(root), st["limits"])
        groups: Row = {}
        history: Row = {}
        count = 0
        required = sum(map(len, st["required"].values())) * 2
        stages = ("single",) if leaders else ("grid", "age", "tp")
        for name in stages:
            if stop.is_set():
                raise InterruptedError("stopped at a verified boundary")
            cases = st["required"][name]
            history.update(stage(root, st, name, cases, groups, count, required, stop))
            count += 2 * len(cases)
            if grid_only:
                return
        from scripts.tp_buy_age_report import choose_joint, publish

        require(
            len(history) == (18 if leaders else 72) and count == required,
            "incomplete mandatory stages",
        )
        decision = replay.freeze(
            root / "joint-decision.json",
            dict(
                **choose_joint(st, history),
                training={
                    n: run.sha256(root / "rounds" / n / "training-receipt.json") for n in stages
                },
            ),
        )
        joint = decision["configurations"]
        total = count + 2 * len(joint)
        if joint and not stop.is_set():
            stage(root, st, "joint", joint, groups, count, total, stop)
        if stop.is_set():
            raise InterruptedError("stopped at a verified boundary")
        replay.freeze(
            root / "runs-verified.json",
            dict(
                groups=groups,
                trajectories=total,
                study_sha256=run.sha256(root / "study.json"),
                decision_sha256=run.sha256(root / "joint-decision.json"),
            ),
        )
        run.write_json(
            root / "progress.json", dict(status="ANALYSIS", completed=total, total=total)
        )
        publish(root, st, groups, joint)
        run.write_json(
            root / "progress.json",
            dict(status="PUBLISHED", completed=total, total=total, finished_utc=int(time.time())),
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "grid", "run"))
    parser.add_argument("root", type=Path)
    parser.add_argument(
        "--leaders",
        action="store_true",
        help="Compare the two published leaders, their ages, coin TP and filled additions",
    )
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    if args.action == "prepare":
        prepare(root, args.leaders)
        return
    try:
        execute(root, args.action == "grid", args.leaders)
    except BlockingIOError:
        raise
    except BaseException as err:
        path = root / "progress.json"
        status = run.read_json(path) if path.exists() else {}
        run.write_json(
            path,
            dict(
                status,
                status="INTERRUPTED" if isinstance(err, InterruptedError) else "FAILED",
                error=str(err),
                updated_utc=int(time.time()),
            ),
        )
        raise


if __name__ == "__main__":
    main()
