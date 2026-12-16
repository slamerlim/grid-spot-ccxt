"""Run the continuous two-year, 75-setting LIMIT SELL comparison under the shared worker lock."""

from __future__ import annotations

import argparse
import itertools
import multiprocessing as mp
import signal
from concurrent.futures import ProcessPoolExecutor, as_completed
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import numpy as np

from scripts import research_sweep as run
from scripts import run_tp_minute as replay
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.run_global_tp_release import ORDERS
from scripts.tp_adaptive_model import InsufficientEvidence, improvement, predict, scores
from scripts.tp_adaptive_panel import monthly, persist_training, read_training, source_frames
from scripts.tp_minute_report import coverage
from scripts.tp_sell_roster import POLICIES, prepare

Row = dict[str, Any]
SEED = 20261208


def trial(base: str, policy: str) -> str:
    return base + "|" + policy


def coordinates(bases: Row) -> tuple[list[str], np.ndarray]:
    labels, coords = [], []
    for name, b in sorted(bases.items()):
        if b["group"] != "main":
            continue
        c = b["config"]
        for i, p in enumerate(POLICIES):
            labels.append(trial(name, p))
            coords.append(
                [
                    (c["portfolio_selection_v1"]["top_k"] - 8) / 4,
                    (int(F(c["tp_pct"])) - 6) / 2,
                    int(F(c["exchange_tp_pct"])) - 4,
                    *(0.5 * int(j == i) for j in range(3)),
                ]
            )
    return labels, np.array(coords)


def select_next(bases: Row, history: Row, candidates: list[str], reference: Row, n: int) -> Row:
    design = coordinates(bases)
    labels, x = design
    months = ["2024-11", "2024-12", *(f"2025-{i:02d}" for i in range(1, 11))]
    require(
        all([m["month"] for m in v] == months for p in history.values() for v in p.values()),
        "selection requires exactly the first twelve months",
    )
    options = sorted(candidates)
    try:
        _, idx, y, ok, latent, prob, length = predict(history, 12, SEED + n, design=design)
        anchor, _, _ = scores(reference, sorted(reference), expected=12)
        bound = anchor.min(axis=1)
        ref = bound.min(axis=0) - np.maximum(np.ptp(bound, axis=0), [1.0, 1.0, 5.0])
        front = y[ok].min(axis=1)
        robust = latent.min(axis=2)

        # The unit of selection is one matched triad. Use inclusion/exclusion for its
        # incremental volume in each paired posterior draw. Return all three policies together.
        def gain(names: list[str]) -> float:
            points = [labels.index(trial(b, p)) for b in names for p in POLICIES]
            value = np.zeros(len(latent))
            for size in range(1, len(points) + 1):
                for indices in itertools.combinations(points, size):
                    ix = list(indices)
                    value += (
                        (-1) ** (size + 1)
                        * float(prob[ix].prod())
                        * improvement(robust[:, ix, :].min(axis=1), front, ref)
                    )
            return float(np.maximum(value, 0).mean())

        estimates = {b: gain([b]) for b in options}
        require(all(np.isfinite(v) for v in estimates.values()), "nonfinite GP acquisition")
        if len(options) > 2 and max(estimates.values()) <= 1e-12:
            raise InsufficientEvidence("equal zero expected improvement")
        first = min(options, key=lambda b: (-estimates[b], b))
        remaining = [b for b in options if b != first]
        conditional = {b: gain([first, b]) - estimates[first] for b in remaining}
        chosen = (
            [first, min(remaining, key=lambda b: (-conditional[b], b))] if remaining else [first]
        )
        return dict(
            method="paired hierarchical Matern 5/2 GP, constrained qEHVI",
            new=chosen,
            seed=SEED + n,
            kernel_length=length,
            gains=estimates,
            conditional=conditional,
            training_count=len(idx),
            horizon="2025-11-01T00:00:00Z",
        )
    except (np.linalg.LinAlgError, InsufficientEvidence, FloatingPointError) as err:
        seen = [labels.index(k) for k in history]
        chosen = []
        for _ in range(min(2, len(options))):
            b = min(
                options,
                key=lambda b: (
                    -float(
                        np.min(np.sum((x[labels.index(trial(b, "signal"))] - x[seen]) ** 2, axis=1))
                    ),
                    b,
                ),
            )
            options.remove(b)
            chosen.append(b)
            seen.extend(labels.index(trial(b, p)) for p in POLICIES)
        return dict(
            method="space filling",
            reason=str(err),
            new=chosen,
            seed=SEED + n,
            horizon="2025-11-01T00:00:00Z",
        )


def stage(
    root: Path,
    study: Row,
    label: str,
    names: list[str],
    stop: Any,
    groups: Row,
    stages: Row,
    *,
    primary: bool,
) -> Row:
    folder = root / "rounds" / label
    folder.mkdir(parents=True, exist_ok=True)
    bases = study["bases"]
    # Each batch shares a price/ranking input. A config ID can recur under another feature cadence.
    families = sorted({bases[b]["family"] for b in names})
    arms: Row = {}
    refs: Row = {}
    bindings: Row = {}
    for f in families:
        batch = label if primary else f
        subset = [b for b in names if bases[b]["family"] == f]
        for p in POLICIES:
            arm = batch + "/" + p
            arms[arm] = [bases[b]["config"] for b in subset]
            bindings[arm] = {bases[b]["config"]["id"]: b for b in subset}
            require(len(bindings[arm]) == len(subset), "ambiguous configuration inside a batch")
        refs.update({batch + "/" + o: study["references"][f + "/" + o] for o in ORDERS})
    manifest = folder / "study.json"
    replay.freeze(
        manifest,
        dict(
            binary=study["binary"],
            records=study["records"],
            configs=arms,
            references=refs,
            binding=bindings,
            study_sha256=run.sha256(root / "study.json"),
            decision=run.sha256(folder / "decision.json"),
        ),
    )
    keys = [arm + "/" + o for arm in arms for o in ORDERS]
    require(not (set(keys) & set(groups)), "duplicate execution group")

    def progress() -> None:
        run.write_json(
            root / "progress.json",
            dict(
                status="RUNNING",
                stage=label,
                completed=sum(r["count"] for r in stages.values()),
                total=study["cases"],
                active=[k for k in keys if k not in groups],
                groups=groups,
            ),
        )

    progress()
    with ProcessPoolExecutor(
        max_workers=min(6, len(keys)), mp_context=mp.get_context("fork")
    ) as pool:
        jobs = {pool.submit(replay.group, root, k, manifest): k for k in keys}
        try:
            for job in as_completed(jobs):
                key = jobs[job]
                groups[key] = job.result()
                stages[key] = dict(round=label, count=len(arms[key.rsplit("/", 1)[0]]))
                progress()
        except BaseException:
            stop.set()
            for job in jobs:
                job.cancel()
            raise
    prefix: Row = {}
    if primary:
        cov = coverage()
        for key in keys:
            arm, o = key.rsplit("/", 1)
            policy = arm.split("/")[1]
            for frame in source_frames(root, key, groups[key]):
                name = trial(bindings[arm][frame["id"]], policy)
                prefix.setdefault(name, {})[o] = monthly(frame, cov, 12)
        require(
            len(prefix) == len(names) * 3 and all(set(v) == set(ORDERS) for v in prefix.values()),
            "incomplete training batch",
        )
        persist_training(folder, dict(months=cov["months"][:12], cases=prefix))
        return dict(read_training(folder)["cases"])
    return {}


def execute(root: Path) -> None:
    with run.HeavyJobLock():
        stop = mp.get_context("fork").Event()
        replay._STOP = stop
        for s in (signal.SIGTERM, signal.SIGINT):
            signal.signal(s, lambda *_: stop.set())
        try:
            if (
                (root / "streamlit-publication.json").exists()
                and (root / "progress.json").exists()
                and run.read_json(root / "progress.json")["status"] == "PUBLISHED"
            ):
                return
            validation = run.read_json(root / "analysis-validation.json")
            require(
                validation["study_sha256"] == run.sha256(root / "study.json")
                and validation["status"] == "VERIFIED",
                "unbound analysis validation",
            )
            for filename, signature in validation["source"].items():
                verified(Path(__file__).with_name(filename), signature)
            for filename, signature in validation["evidence"].items():
                verified(root / filename, signature)
            study = prepare(root)
            run.LIMITS, run._ACTIVE_JOB_ROOT = study["limits"], root
            run.check_resources(run.resource_observation(root), study["limits"])
            bases = study["bases"]
            main = sorted(b for b, v in bases.items() if v["group"] == "main")
            original = [
                b
                for b in main
                if bases[b]["original_k"] == bases[b]["config"]["portfolio_selection_v1"]["top_k"]
            ]
            method_files = (
                "run_tp_sell_study.py",
                "tp_sell_roster.py",
                "tp_adaptive_model.py",
                "tp_adaptive_panel.py",
                "run_tp_minute.py",
            )
            method = replay.freeze(
                root / "selection-method.json",
                dict(
                    seed=SEED,
                    numpy=np.__version__,
                    fit_months=12,
                    prior_order_correlation=0.8,
                    source={k: run.sha256(Path(__file__).with_name(k)) for k in method_files},
                ),
            )
            pending = set(main)
            history: Row = {}
            reference: Row = {}
            groups: Row = {}
            stages: Row = {}
            for n in range(4):
                label = f"primary{n:02d}"
                folder = root / "rounds" / label
                folder.mkdir(parents=True, exist_ok=True)
                if n:
                    choice = select_next(bases, history, sorted(pending), reference, n)
                else:
                    choice = dict(method="fixed three leaders", new=original)
                decision = replay.freeze(
                    folder / "decision.json",
                    dict(
                        **choice,
                        training_receipts=[
                            run.sha256(
                                root / "rounds" / f"primary{j:02d}" / "training-receipt.json"
                            )
                            for j in range(n)
                        ],
                        method_sha256=run.sha256(root / "selection-method.json"),
                    ),
                )
                chosen = decision["new"]
                require(
                    set(chosen) <= pending and len(chosen) == len(set(chosen)) == (2 if n else 3),
                    "invalid sequential batch",
                )
                pending.difference_update(chosen)
                training = stage(root, study, label, chosen, stop, groups, stages, primary=True)
                history.update(training)
                if not n:
                    reference = training
                if stop.is_set():
                    raise InterruptedError("stopped at a verified boundary")
            require(
                not pending and len(history) == 27 and method["fit_months"] == 12,
                "incomplete main experiment",
            )
            # Group diagnostic configurations with the same feature inputs.
            for category in ("frequent", "pending"):
                names = sorted(b for b, v in bases.items() if v["group"] == category)
                folder = root / "rounds" / category
                folder.mkdir(parents=True, exist_ok=True)
                replay.freeze(
                    folder / "decision.json", dict(method="fixed archive shortlist", new=names)
                )
                stage(root, study, category, names, stop, groups, stages, primary=False)
                if stop.is_set():
                    raise InterruptedError("stopped at a verified boundary")
            require(sum(r["count"] for r in stages.values()) == 150, "incomplete comparison")
            replay.freeze(
                root / "runs-verified.json",
                dict(groups=groups, stages=stages, study_sha256=run.sha256(root / "study.json")),
            )
            run.write_json(
                root / "progress.json", dict(status="ANALYSIS", completed=150, total=150)
            )
            from scripts.tp_sell_study_report import publish

            publish(root)
            run.write_json(
                root / "progress.json",
                dict(status="PUBLISHED", configurations=75, completed=150, total=150),
            )
        except BaseException as err:
            previous = (
                run.read_json(root / "progress.json") if (root / "progress.json").exists() else {}
            )
            run.write_json(
                root / "progress.json",
                dict(
                    previous,
                    status="INTERRUPTED" if isinstance(err, InterruptedError) else "FAILED",
                    error=str(err),
                ),
            )
            raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    execute(parser.parse_args().root.resolve(strict=True))
