"""Run the three independent top-100 windows with one reusable ranking at a time."""

from __future__ import annotations

import signal
import sys
import threading
from collections import defaultdict
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from pathlib import Path

from scripts import delist_storage as storage
from scripts import research_sweep as run
from scripts.research_accounting_output import require
from scripts.results_accounting import verified
from scripts.run_daily_balances import (
    GIB,
    LIMITS,
    ReplayMemory,
    ReplaySlots,
    _retain_attempt,
    run_packet,
)
from scripts.token_units import _features
from scripts.top100_inputs import CACHES, WINDOWS, Row, freeze, generate, prepare

WORKERS = 4


class SharedRankingMemory(ReplayMemory):
    """Concurrent readers map the identical cache files in the same cgroup."""

    def __init__(self, shared_bytes: int) -> None:
        super().__init__()
        self.shared = shared_bytes

    @contextmanager
    def reserve(self, size: int, stopped: threading.Event, needed: int = 0) -> Iterator[None]:
        # Four equal shares of the read-only mapping. Retries requesting
        # the whole allowance stay exclusive, as in the daily runner.
        if size < self.capacity:
            size -= self.shared * (WORKERS - 1) // WORKERS
        with super().reserve(size, stopped, min(needed, size)):
            yield


def packets(study: Row, cache: str) -> dict[str, Row]:
    groups = defaultdict(list)
    for entry in study["strategies"].values():
        if entry["cache"] == cache:
            cfg = entry["configuration"]
            groups[entry["review"], bool(cfg.get("two_hour_review_v1"))].append(cfg)
    result = {}
    for period in WINDOWS:
        for (review, double), cfgs in sorted(groups.items(), reverse=True):
            # Bound the raw series retained while checksums and compression run.
            size = 7 if period == "full" else 8
            for i in range(0, len(cfgs), size):
                for order in study["orders"]:
                    cadence = review * (2 if double else 1)
                    name = f"{period}-{order.lower()}-{cache}-r{cadence}-{1 + i // size}"
                    require(name not in result, "duplicate packet")
                    result[name] = dict(
                        period=period, order=order, review=review, configurations=cfgs[i : i + size]
                    )
    return result


def make_plan(
    folder: Path, template: Row, batch: Row, cache: str, features: Row, mapped: int
) -> Row:
    start, end = WINDOWS[batch["period"]]
    count = len(batch["configurations"])
    plan = dict(
        template,
        start_ms=start,
        end_ms=end,
        output_dir=str(folder / "engine"),
        threads=min(count, 32 // WORKERS),
        audit_threads=32 // WORKERS,
        resume=False,
        selection_features=features,
        selection_review_minutes=batch["review"],
        intraminute_order_v1=batch["order"],
        configurations=batch["configurations"],
        runtime_limits=dict(LIMITS, rss_bytes=mapped + 7 * GIB),
    )
    if cache != "complete":
        plan["observed_bars_v1"] = True
    return plan


def run_one(
    folder: Path,
    study: Row,
    plan: Row,
    period: str,
    memory: ReplayMemory,
    stopped: threading.Event,
    slots: ReplaySlots,
) -> None:
    from scripts.top100_verification import verify

    if stopped.is_set():
        raise InterruptedError("stopped before starting packet")
    binary = folder.parent.parent / "grid_backtest"
    receipt = folder / "verified.json"
    print("Starting", folder.name, len(plan["configurations"]), flush=True)
    with slots.packet(folder.name, retire_lane=True):
        if receipt.exists():
            result = run.read_json(receipt)
        elif (folder / "execution.json").exists() and (folder / "engine/summary.json").exists():
            result = run.read_json(folder / "execution.json")
        else:
            if (folder / "execution-start.json").exists():
                plan = dict(plan, resume=_retain_attempt(binary, folder))
            result = run_packet(binary, plan, folder, memory, stopped)
    hashes, rows = verify(
        folder, plan, result, study["binary_sha256"], study["expected_records"][period]
    )
    freeze(receipt, result)
    storage.pack_packet(folder, hashes)
    freeze(
        folder / "results.json",
        dict(packet=folder.name, verified_sha256=run.sha256(receipt), hashes=hashes, rows=rows),
    )
    print("Verified and compressed", folder.name, flush=True)


def finish(root: Path, study: Row, jobs: dict[str, Row]) -> None:
    receipts: dict[str, str] = {}
    rows: list[Row] = []
    for name, job in jobs.items():
        folder = root / "runs" / name
        report = run.read_json(folder / "results.json")
        receipts[name] = run.sha256(folder / "verified.json")
        require(
            receipts[name] == report["verified_sha256"] and report["packet"] == name,
            "changed packet receipt",
        )
        storage.check_packet(folder, report["hashes"])
        require(
            [r["config_id"] for r in report["rows"]] == [c["id"] for c in job["configurations"]]
            and all(
                r["order"] == job["order"]
                and (r["start_ms"], r["end_ms"]) == WINDOWS[job["period"]]
                for r in report["rows"]
            ),
            "wrong packet membership",
        )
        rows.extend(dict(r, packet=name, period=job["period"]) for r in report["rows"])
    observed = {(r["config_id"], r["period"], r["order"]) for r in rows}
    require(
        len(rows) == len(observed) == study["scenarios"]
        and observed
        == {
            (e["configuration"]["id"], p, o)
            for e in study["strategies"].values()
            for p in WINDOWS
            for o in study["orders"]
        },
        "incomplete top-100 comparison",
    )
    freeze(
        root / "results.json",
        dict(
            schema="grid-top100-results-v1",
            study_sha256=run.sha256(root / "study.json"),
            rows=rows,
            packets=receipts,
        ),
    )
    for name in jobs:
        folder = root / "runs" / name
        storage.remove_checkpoints(folder, run.read_json(folder / "results.json")["hashes"])
    run.write_json(
        root / "status.json",
        dict(
            status="COMPLETE",
            results_sha256=run.sha256(root / "results.json"),
            completed=len(rows),
            scenarios=study["scenarios"],
        ),
    )


def execute(root: Path, lock: int, stopped: threading.Event) -> None:
    study = prepare(root)
    template = run.read_json(verified(root / "template.json", study["template_sha256"]))
    jobs: dict[str, Row] = {}
    run._ACTIVE_JOB_ROOT = root
    for cache in CACHES:
        group = packets(study, cache)
        jobs.update(group)
        pending = {
            k: v for k, v in group.items() if not (root / "runs" / k / "results.json").exists()
        }
        folder = root / "features" / cache
        if not pending:
            continue
        run.write_json(
            root / "status.json", dict(status="RANKING", cache=cache, scenarios=study["scenarios"])
        )
        generate(root, cache, lock, study["binary_sha256"])
        data = run.read_json(folder / "plan.json")
        features = _features(
            dict(data, sources=template["sources"]), folder / "plan.json", folder / "receipt.json"
        )
        paths = [Path(p["path"]) for p in features["parts"]]
        mapped = sum(p.stat().st_size for p in paths)
        memory = SharedRankingMemory(mapped)
        plans = {
            name: make_plan(root / "runs" / name, template, batch, cache, features, mapped)
            for name, batch in pending.items()
        }
        slots = ReplaySlots(
            {name: (plan["threads"], len(plan["configurations"])) for name, plan in plans.items()}
        )
        slots.lend(list(plans))
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futures = {}
            for name, batch in pending.items():
                f = root / "runs" / name
                task = pool.submit(
                    run_one, f, study, plans[name], batch["period"], memory, stopped, slots
                )
                futures[task] = name
            try:

                def status(cache: str, pending_names: list[str]) -> None:
                    completed = sum(
                        len(b["configurations"])
                        for k, b in jobs.items()
                        if (root / "runs" / k / "results.json").is_file()
                    )
                    run.write_json(
                        root / "status.json",
                        dict(
                            status="RUNNING",
                            cache=cache,
                            completed=completed,
                            scenarios=study["scenarios"],
                            pending=pending_names,
                        ),
                    )

                status(cache, [n for t, n in futures.items() if not t.done()])
                for future in as_completed(futures):
                    future.result()
                    status(cache, [n for t, n in futures.items() if not t.done()])
            except BaseException:
                for task in futures:
                    task.cancel()
                raise
        # Only release this study's regenerable scratch, never shared research inputs.
        require(
            all((root / "runs" / k / "results.json").is_file() for k in group), "incomplete ranking"
        )
        for i, path in enumerate(paths):
            expected = folder / ("features.bin" + (f".part-{i}" if i else ""))
            require(path == expected and not path.is_symlink(), "unexpected scratch path")
            path.unlink()
    finish(root, study, jobs)


def main(root: Path) -> None:
    stopped = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stopped.set())
    with run.HeavyJobLock() as lock:
        try:
            execute(root, lock.fileno(), stopped)
        except BaseException as exc:
            run.write_json(
                root / "status.json",
                dict(status="INTERRUPTED" if stopped.is_set() else "FAILED", reason=str(exc)),
            )
            raise
    print("All scenarios verified", flush=True)
    from scripts.auto_publish_gallery import publish_completed

    publish_completed(root)


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
