"""Admit a new offline batch only after the preceding four-path audit has finished."""

from __future__ import annotations

import argparse
import fcntl
import re
import shutil
import time
from fractions import Fraction as F
from itertools import product
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts import stability_families as r14
from scripts import stability_search as search
from scripts import stability_top_leaders as r13
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.run_global_tp_release import read_binary
from scripts.run_stability import ROOT, replay, status
from scripts.stability_search_report import load_history
from scripts.stability_search_stats import choose

Row = dict[str, Any]
GIB = 1 << 30
ARCHIVE = re.compile(
    r"s(\d+)-t(\d+)-e(\d+)-g(\d+)\+ps-k(\d+)-protected-fixed-venue-seats"
    r"-d(\d+)-a(\d+)-cancel-ranktp(\d+)-ranked(-r120)?"
)


def archived(folder: Path) -> list[Row]:
    src = folder / "stability-r12/verified"
    stamp = run.read_json(verified(src / "verified.json", r13.PARENT))
    data = read_binary(src / "archive.bin", stamp["files"]["archive.bin"])
    books: list[Row] = []
    for row in data["leaders"]:
        if not (row["legacy"] and not row["order"] and row["months"] == 24 and row["complete"]):
            continue
        name = row["name"].split(" · ")[0]
        match = ARCHIVE.fullmatch(name)
        if not match:
            continue
        step, coin, venue, tp, top, depth, age, lower = map(int, match.groups()[:8])
        if any(x % 2 for x in (step, coin, venue, tp)):
            continue
        s = dict(
            step=step // 2,
            coin=coin // 2,
            venue=venue // 2,
            global_tp=tp // 2,
            depth=depth,
            top=top,
            age=age,
            lower=lower,
            bar=30,
            review=120 if match[9] else 60,
            cap=0,
            first_only=0,
            group=5 + len(books),
        )
        require(search.valid(s), "unexpected archive leader")
        books.append(dict(settings=s, parent=name))
    return books


def neighbors(s: search.Settings) -> list[search.Settings]:
    step = 2 if s["bar"] == 30 else 10
    moves = {k: [s[k] - 1, s[k] + 1] for k in ("step", "coin", "venue", "global_tp")}
    moves.update(
        depth=[s["depth"] - 5, s["depth"] + 5],
        top=[s["top"] - step, s["top"] + step],
        cap=[0, 2, 3],
        first_only=[0, 1],
        review=[15, 30, 60, 120],
    )
    if s["age"]:
        moves.update(lower=[0, 1, 2])
        if not s["first_only"]:
            moves.update(age=[14, 21, 30, 45, 60])
    return [
        v
        for k, options in moves.items()
        for a in options
        if a != s[k] and search.valid(v := {**s, k: a})
    ]


def seeds(history: Row) -> list[str]:
    def key(k: str) -> tuple[Any, ...]:
        cases = history[k]["cases"].values()
        floor = min(100 * F(r["rp"]) / F(r["peak"]) / r["months"] for r in cases)
        coverage = min(F(r["active"], r["available"]) for r in cases)
        # Prefer consistent participation, then RP up to target. Keep instability separate.
        return (
            -coverage,
            -min(floor, 10),
            max(r["dd_pct"] for r in cases),
            max(F(r["day_loss_pct"]) for r in cases),
            max(r["hold_days"] for r in cases),
            -min(r["sell_pct"] for r in cases),
            -floor,
            k,
        )

    ordered = sorted(history, key=key)
    strongest: dict[int, str] = {}
    for k in ordered:
        strongest.setdefault(history[k]["settings"]["group"], k)
    return list(dict.fromkeys([*strongest.values(), *ordered[:24]]))


def propose(history: Row, leaders: list[Row], count: int, *, paired: bool = False) -> list[Row]:
    seen = {search.identity(r["settings"]) for r in history.values()}
    keys: set[tuple[int, ...]] = set()
    anchors = []
    if paired:
        # Four unchanged replays also test the new executable against two independent studies.
        for first in (0, 1):
            for parent in r14.CONTROLS:
                s = dict(history[parent]["settings"], first_only=first)
                keys.add(search.packet_identity(s))
                anchors.append(dict(parent=parent, settings=s))

    def unused(s: search.Settings) -> bool:
        token = search.packet_identity(s)
        if search.identity(s) in seen or token in keys:
            return False
        keys.add(token)
        return True

    anchors.extend(r for r in leaders if unused(r["settings"]))
    anchors = anchors[:count]
    pool: dict[str, Row] = {}
    for k in seeds(history):
        for v in neighbors(history[k]["settings"]):
            if unused(v):
                pool[f"candidate{len(pool):04d}"] = dict(parent=k, settings=v)
    labels = choose(history, pool, count - len(anchors)) if len(anchors) < count else []
    return anchors + [pool[k] for k in labels]


def manifest(previous: Path, prior: Row, digest: str, index: int, books: list[Row]) -> Row:
    arms = [search.SearchArm(index, i, b["parent"], b["settings"]) for i, b in enumerate(books, 1)]
    groups = {a.group for a in arms}
    packets = [
        f"{n}-{o}-{g}" for n, o, g in product((24, 12), ("ohlc", "olhc"), r14.GROUPS) if g in groups
    ]
    study = dict(
        prior,
        schema=search.SCHEMA,
        iteration=index,
        previous=previous.name,
        parent=digest,
        readers=4,
        retained=[],
        packets=packets,
        configurations=[a.config() for a in arms],
        arms=[
            dict(
                family=a.family,
                settings=a.settings,
                parent=a.parent,
                group=a.group,
                review=a.review,
                seats=True,
                venue_release=True,
            )
            for a in arms
        ],
    )
    search.arms_for(study)
    return study


def forecast(remaining: float, times: list[float], sizes: list[float], free: int) -> Row:
    # Times include reconciliation and analysis. The budget controls admission, never termination.
    seconds = sum(times[-3:]) / len(times[-3:]) * 1.05
    predicted = max(0, int(remaining / seconds))
    per_book = sum(sizes[-3:]) / len(sizes[-3:]) * 1.10
    space = max(0, free - 36 * GIB)
    count = max(10, min(20, int(space / max(predicted, 1) / per_book)))
    return dict(
        series=min(predicted, int(space / (count * per_book))),
        batch=count,
        seconds_per_series=round(seconds),
        bytes_per_series=int(per_book * count),
        free_bytes=free,
        remaining_seconds=round(remaining),
    )


def checked(root: Path) -> tuple[Row, str, Row]:
    state = run.read_json(root / "status.json")
    require(state["status"] == "COMPLETE", "incomplete search parent")
    digest = state["receipt"]
    proof = run.read_json(verified(root / "verified/verified.json", digest))
    study = run.read_json(verified(root / "study.json", proof["study"]))
    require(
        proof["trajectories"] == 4 * len(study["configurations"]) == state["verified_rows"],
        "incomplete parent trajectories",
    )
    return study, digest, proof


def schedule(
    folder: Path,
    binary: Path,
    hours: int,
    board: Path,
    *,
    initial_idle: int = 0,
    compensate: bool = False,
) -> None:
    from scripts.stability_independent_report import publish

    prior = folder / "stability-r14"
    start = (prior / "study.json").stat().st_mtime
    projected_end = start + hours * 3600 + (initial_idle if compensate else 0)
    require(initial_idle >= 0 and hours > 0, "invalid time budget")
    baseline, digest, proof = checked(prior)
    require(
        baseline["schema"] == "grid-stability-v14"
        and baseline["binary"] != run.sha256(binary)
        and baseline["r12"] == r13.PARENT,
        "incompatible queue root",
    )
    queue = board / "queue.json"
    baseline = dict(baseline, baseline_binary=baseline["binary"], binary=run.sha256(binary))
    facts = dict(hours=hours, start=start, binary=baseline["binary"], r14=digest)
    if initial_idle:
        facts.update(idle_seconds=initial_idle, projected_end=projected_end)
    if queue.exists():
        require(run.read_json(queue) == facts, "changed search inputs")
    else:
        run.write_json(queue, facts)
    leaders = archived(folder)
    costs, sizes = [], []
    index = 0
    completed = 0
    while True:
        duration = (prior / "status.json").stat().st_mtime - (prior / "study.json").stat().st_mtime
        if not index:
            # A delay before resuming the initial audit is not replay cost.
            duration -= initial_idle
        require(duration > 0, "invalid study clock")
        size = sum(p.stat().st_blocks * 512 for p in prior.rglob("*") if p.is_file())
        num = len(baseline["configurations"])
        costs.append(duration)
        sizes.append(size / num)
        completed += num
        record = board / (prior.name + ".json")
        if not record.exists():
            meta: Row = dict(receipt=digest, configurations=num, bytes=size, seconds=duration)
            if index and ROOT in prior.resolve().parents:
                status(board, "PUBLISHING", study=prior.name, completed=completed)
                try:
                    from scripts.auto_publish_gallery import publish_completed

                    meta["gallery"] = publish_completed(prior)
                except Exception as e:
                    # Verified research is retained even if the read-only viewer is unavailable.
                    print("Gallery failed", prior.name, repr(e), flush=True)
                    meta["gallery_error"] = repr(e)
                costs[-1] = meta["seconds"] = time.time() - (prior / "study.json").stat().st_mtime
            run.write_json(record, meta)
        saved = run.read_json(record)
        require(saved["receipt"] == digest, "changed published study")
        costs[-1] = saved["seconds"]
        index += 1
        root = folder / f"stability-i{index:02d}"
        values = forecast(projected_end - time.time(), costs, sizes, shutil.disk_usage(folder).free)
        progress = dict(
            completed=completed,
            last=prior.name,
            estimate=values,
            start=start,
            hours=hours,
            projected_end=projected_end,
            initial_idle=initial_idle,
        )
        if not root.exists() and not values["series"]:
            status(
                board,
                "COMPLETE",
                reason="projected_duration"
                if values["remaining_seconds"] < values["seconds_per_series"]
                else "storage",
                **progress,
            )
            return
        if (root / "study.json").exists():
            study = run.read_json(root / "study.json")
            books = study["arms"]
            require(
                study == manifest(prior, baseline, digest, index, books)
                and run.sha256(root / "study.json")
                == run.read_json(board / (root.name + ".plan.json"))["sha256"],
                "changed pending batch",
            )
        else:
            status(board, "SELECTING", study=root.name, **progress)
            history = load_history(prior / "verified", proof)
            books = propose(
                history,
                leaders,
                max(14, values["batch"]) if index == 1 else values["batch"],
                paired=index == 1,
            )
            study = manifest(prior, baseline, digest, index, books)
            root.mkdir(exist_ok=True)
            run.write_json(root / "study.json", study)
            run.write_json(
                board / (root.name + ".plan.json"), dict(sha256=run.sha256(root / "study.json"))
            )
        if not (root / "verified").exists():
            plans = search.make_plans(root, study, binary)
            status(board, "RUNNING", study=root.name, configurations=len(books), **progress)
            print(root.name, progress, flush=True)
            try:
                replay(root, binary, plans, readers=4)
                publish(root, plans, digest, iteration=index)
            except Exception as exc:
                status(
                    root,
                    "INTERRUPTED" if isinstance(exc, InterruptedError) else "FAILED",
                    error=str(exc),
                    completed=[k for k in plans if (root / k / "verified.json").exists()],
                )
                raise
        prior = root
        baseline, digest, proof = checked(root)


def main() -> None:
    arg = argparse.ArgumentParser(description=__doc__)
    arg.add_argument("folder", type=Path)
    arg.add_argument("--binary", type=Path, required=True)
    arg.add_argument("--hours", type=int, required=True)
    arg.add_argument("--initial-idle-seconds", type=int, default=0)
    arg.add_argument("--compensate-idle", action="store_true")
    args = arg.parse_args()
    folder = args.folder.resolve(strict=True)
    board = folder / "search20"
    board.mkdir(exist_ok=True)
    with (board / ".lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            schedule(
                folder,
                args.binary.resolve(strict=True),
                args.hours,
                board,
                initial_idle=args.initial_idle_seconds,
                compensate=args.compensate_idle,
            )
        except Exception as exc:
            status(
                board,
                "INTERRUPTED" if isinstance(exc, InterruptedError) else "FAILED",
                error=repr(exc),
            )
            raise


if __name__ == "__main__":
    main()
