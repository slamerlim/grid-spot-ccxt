"""Schedule compatible offline replays. Daily packs are verified separately before publication."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import tempfile
import threading
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from scripts import research_sweep as runner
from scripts.research_accounting_output import require

THREADS = 32
BATCH = 144
GIB = 1024**3
LIMITS = dict(runner.LIMITS, rss_bytes=90 * GIB, max_output_bytes=250 * GIB)
Row = dict[str, Any]


class ReplaySlots:
    """Share spare slots between admitted engines, without changing their plans."""

    def __init__(self, jobs: dict[str, tuple[int, int]], budget: int = THREADS) -> None:
        self.widths = {name: base for name, (base, _) in jobs.items()}
        self.configs = {name: count for name, (_, count) in jobs.items()}
        self.budget = min(budget, THREADS, len(os.sched_getaffinity(0)))
        self.lock = threading.Lock()
        self.running: dict[str, int] = {}

    def lend(self, admitted: list[str]) -> None:
        # Monotonic within each execution. The scheduler charges the whole
        # grant until the packet returns, even across checkpoints and retries.
        with self.lock:
            self._lend(admitted)

    def _lend(self, admitted: list[str]) -> None:
        free = self.budget - sum(self.widths[n] for n in admitted)
        if free <= 0 or not admitted:
            return
        for _ in range(free):
            name = min(
                admitted,
                key=lambda n: (self.widths[n] >= self.configs[n], self.widths[n]),
            )
            self.widths[name] += 1
        for name, fd in self.running.items():
            self._publish(name, fd)

    def _publish(self, name: str, fd: int) -> None:
        if os.pwrite(fd, bytes([self.widths[name]]), 0) != 1:
            raise OSError("incomplete replay worker grant")

    @contextmanager
    def packet(self, name: str, *, retire_lane: bool = False) -> Iterator[None]:
        fd = os.memfd_create("grid-replay-workers")
        try:
            with self.lock:
                self._publish(name, fd)
                self.running[name] = fd
            with runner.worker_grant(fd):
                yield
        finally:
            with self.lock:
                os.close(fd)
                self.running.pop(name, None)
                if retire_lane:
                    del self.widths[name]
                    self._lend(list(self.widths))


@dataclass(frozen=True)
class Batch:
    binary: Path
    plan: Row

    @property
    def slots(self) -> int:
        return min(THREADS, len(self.plan["configurations"]))


def batches(inputs: Iterable[Batch]) -> list[Batch]:
    """Share a reader only across identical engine, source, clock and rule inputs."""
    groups: dict[tuple[Path, bytes], list[Batch]] = defaultdict(list)
    for item in inputs:
        template = dict(item.plan)
        configs = template.pop("configurations")
        require(
            bool(configs)
            and not template.get("resume")
            and not template.get("trace")
            and not template.get("stop_after_blocks")
            and not template.get("duration_seconds")
            and template.get("statistics_mode") == "monthly_v1"
            and template.get("balance_statistics") in ("summary", "daily"),
            "expected an untraced monthly plan from a fresh start",
        )
        template.pop("output_dir", None)
        template.update(threads=THREADS, scheduler="dynamic", balance_statistics="daily")
        fingerprint = hashlib.sha256(
            json.dumps(template, sort_keys=True, allow_nan=False).encode()
        ).digest()
        group = groups[item.binary.resolve(), fingerprint]
        for config in configs:
            if (
                not group
                or len(group[-1].plan["configurations"]) == BATCH
                or any(entry["id"] == config["id"] for entry in group[-1].plan["configurations"])
            ):
                group.append(Batch(item.binary, dict(template, configurations=[])))
            group[-1].plan["configurations"].append(config)
    return [b for series in groups.values() for b in series]


def waves(items: Iterable[Batch]) -> Iterator[list[Batch]]:
    """Fill 32 slots, with at most four simultaneous, separately buffered source readers."""
    pending = sorted(items, key=lambda b: -b.slots)
    while pending:
        wave: list[Batch] = []
        remaining: list[Batch] = []
        free = THREADS
        for b in pending:
            if b.slots <= free and len(wave) < 4:
                wave.append(b)
                free -= b.slots
            else:
                remaining.append(b)
        yield wave
        pending = remaining


def parallel_lanes(items: list[Batch], readers: int) -> list[list[tuple[Batch, int]]]:
    """Pack long replays first. Each lane admits another job as soon as it finishes."""
    require(1 <= readers <= min(len(items), 6), "invalid number of daily readers")
    budgets = [THREADS // readers + (i < THREADS % readers) for i in range(readers)]
    lanes: list[list[tuple[Batch, int]]] = [[] for _ in budgets]
    load = [0.0] * readers

    def duration(b: Batch, slots: int) -> float:
        # A shared scan plus work per configuration and scheduled ranking.
        n = len(b.plan["configurations"])
        span = int(b.plan["end_ms"] - b.plan["start_ms"]) / 86_400_000
        reviews = 60 / int(b.plan.get("selection_review_minutes", 60))
        return 1.0 + span / 365 * (1 + n / slots * (1 + reviews) / 4)

    for job in sorted(items, key=lambda b: -duration(b, budgets[-1])):
        i = min(range(readers), key=lambda j: load[j] + duration(job, budgets[j]))
        lanes[i].append((job, budgets[i]))
        load[i] += duration(job, budgets[i])
    return lanes


def replay_rss(plan: Row, readers: int) -> int:
    """The feature reader touches every mapped file before allocating the replay state."""
    share = LIMITS["rss_bytes"] // readers
    feature = plan.get("selection_features")
    if not feature:
        return share
    size = sum(Path(p["path"]).stat().st_size for p in feature.get("parts", [feature]))
    # Allow space for pair state, source buffers and checkpoint serialization.
    needed = ((size + GIB - 1) // GIB + 4) * GIB
    return max(needed, min(share, (12 if size > 2 * GIB else 8) * GIB))


class ReplayMemory:
    def __init__(
        self, shared_readonly: int = 0, *, shared_groups: int = 1, pack_bytes: int = 0
    ) -> None:
        require(0 <= pack_bytes < LIMITS["rss_bytes"], "invalid packaging memory reservation")
        self.capacity = LIMITS["rss_bytes"] - pack_bytes
        self.reserved = shared_readonly * shared_groups
        require(
            shared_groups >= 1 and 0 <= self.reserved < self.capacity,
            "invalid common read-only reservation",
        )
        # Charge each distinct group's file mapping once for the whole replay.
        # Each individual process still enforces its full RSS ceiling.
        self.shared_readonly = shared_readonly
        self.free = self.capacity - self.reserved
        self.changed = threading.Condition()
        self.waiters: list[tuple[object, int]] = []

    @contextmanager
    def reserve(self, size: int, stopped: threading.Event, needed: int = 0) -> Iterator[None]:
        if size > self.capacity:
            raise PacketTooLarge("daily packet exceeds the total RSS budget")
        require(
            size > self.shared_readonly and 0 <= needed <= size, "invalid daily memory reservation"
        )
        ticket = (object(), needed or size)
        charge = size - self.shared_readonly
        with self.changed:
            self.waiters.append(ticket)
            try:
                while True:
                    if stopped.is_set():
                        raise InterruptedError("daily study stopped")
                    headroom = available_ram() - LIMITS["min_available_bytes"]
                    used = self.capacity - self.reserved - self.free
                    first: tuple[object, int] | None
                    if used:
                        # Children may not have faulted in any pages yet. Account for
                        # all granted quotas even if MemAvailable hasn't changed.
                        first = self.waiters[0]
                        fits = self.free >= charge and used + self.reserved + charge <= headroom
                    else:
                        # With no workers, let the oldest runnable packet start alone.
                        # A single worker's ceiling can exceed its working set.
                        first = next((t for t in self.waiters if t[1] <= headroom), None)
                        fits = True
                    if ticket is first and fits:
                        self.free -= charge
                        break
                    self.changed.wait(timeout=2)
            finally:
                self.waiters.remove(ticket)
                self.changed.notify_all()
        try:
            yield
        finally:
            with self.changed:
                self.free += charge
                self.changed.notify_all()


def available_ram() -> int:
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) * 1024
    raise RuntimeError("cannot inspect available RAM")


class PacketTooLarge(runner.ResourceLimit):
    """A single daily packet cannot be admitted even when all siblings have finished."""


def _retain_attempt(binary: Path, folder: Path) -> bool:
    engine = folder / "engine"
    resume = any((engine / f"checkpoint.{name}.json").is_file() for name in ("latest", "previous"))
    if (folder / "execution-start.json").exists():
        attempts = folder.parent / ".attempts"
        attempts.mkdir(exist_ok=True)
        saved = Path(tempfile.mkdtemp(dir=attempts, prefix=folder.name + "-"))
        if resume:
            runner.copy_checkpoint(binary, folder, saved)
            # On resume the engine retains the original emitted plan. Keep
            # this evidence with the verified tape prefix for the ledger audit.
            if (engine / "plan.json").is_file():
                shutil.copyfile(engine / "plan.json", saved / "engine/plan.json")
        folder.rename(saved / "interrupted")
        folder.mkdir()
        if resume:
            (saved / "engine").rename(engine)
    return resume


def run_packet(
    binary: Path, plan: Row, folder: Path, memory: ReplayMemory, stopped: threading.Event
) -> Row:
    """Wait for a larger reservation on worker RSS pressure. Never abort peer replays for it."""
    needed = min(18 * GIB, int(plan["runtime_limits"]["rss_bytes"]))
    retry = False
    exclusive = False
    while True:
        size = int(plan["runtime_limits"]["rss_bytes"])
        with memory.reserve(memory.capacity if exclusive else size, stopped, needed):
            try:
                if retry:
                    plan = dict(plan, resume=_retain_attempt(binary, folder))
                (folder / "waiting.json").unlink(missing_ok=True)
                return runner.engine_run(
                    binary,
                    plan,
                    folder,
                    folder / "progress.json",
                    stop_requested=stopped.is_set,
                    checkpoint_grace_seconds=None,
                )
            except runner.ResourceLimit as exc:
                reason = str(exc)
                rss = reason.startswith("rss_bytes=") or "RSS limit" in reason
                host = reason.startswith("available_bytes=") or "available-memory" in reason
                if not (rss or host) or stopped.is_set():
                    raise
                if rss and size >= memory.capacity:
                    raise PacketTooLarge(reason) from exc
                next_size = min(size * 2, memory.capacity) if rss else size
                if rss:
                    needed = min(size + 2 * GIB, next_size)
                else:
                    # Prevent workers that hit the host floor together from
                    # repeatedly draining the same memory on synchronized retries.
                    exclusive = True
                retry = True
                plan = dict(
                    plan,
                    runtime_limits=dict(plan["runtime_limits"], rss_bytes=next_size),
                )
                runner.write_json(
                    folder / "waiting.json",
                    dict(
                        reason=reason,
                        previous_rss=size,
                        requested_rss=next_size,
                        checkpoint=(folder / "engine/checkpoint.latest.json").is_file(),
                    ),
                )
        if host and stopped.wait(2):
            raise InterruptedError("daily study stopped")


def replay_plan(job: Batch, folder: Path, budget: int, readers: int) -> Row:
    return dict(
        job.plan,
        output_dir=str(folder / "engine"),
        threads=min(job.slots, budget),
        audit_threads=min(budget, job.plan.get("audit_threads", 4)),
        runtime_limits=dict(LIMITS, rss_bytes=replay_rss(job.plan, readers)),
    )


def execute(
    inputs: Iterable[Batch],
    root: Path,
    *,
    on_complete: Callable[[Path, Row], None] | None = None,
    readers: int | None = None,
) -> list[Path]:
    """Own the heavy lock once. Memory pressure is isolated to the affected packet."""
    queue = batches(inputs)
    require(bool(queue), "empty daily study")
    stopped = threading.Event()
    memory = ReplayMemory()
    completed: list[Path] = []
    oversized: list[Path] = []
    root.mkdir(parents=True, exist_ok=False)

    def launch_lane(name: str, tasks: list[tuple[Batch, int, Path]], count: int) -> list[Path]:
        done = []
        for job, budget, folder in tasks:
            if stopped.is_set():
                break
            try:
                plan = replay_plan(job, folder, budget, count)
                with slots.packet(name, retire_lane=folder == tasks[-1][2]):
                    outcome = run_packet(job.binary, plan, folder, memory, stopped)
                summary = outcome["summary"]
                require(
                    summary["configuration_count"] == len(plan["configurations"])
                    and summary["daily_balance_series_v1"]["workers"] == plan["threads"]
                    and summary["audit"]["source_sha256_verified"]
                    and not summary["duration_stopped"],
                    "incomplete daily run",
                )
                if on_complete is not None:
                    on_complete(folder, outcome)
                done.append(folder)
            except PacketTooLarge:
                oversized.append(folder)
            except BaseException:
                stopped.set()
                raise
        return done

    with runner.HeavyJobLock():
        original = runner._ACTIVE_JOB_ROOT
        runner._ACTIVE_JOB_ROOT = root
        previous = {
            s: signal.signal(s, lambda *_: stopped.set()) for s in (signal.SIGINT, signal.SIGTERM)
        }
        try:
            rounds = (
                [parallel_lanes(queue, readers)]
                if readers is not None
                else [[[(b, b.slots)] for b in w] for w in waves(queue)]
            )
            index = 0
            for lanes in rounds:
                # Successive packets on a lane never run together. Charge the
                # largest one once, then lend its slots on the last return.
                slots = ReplaySlots(
                    {
                        str(i): (
                            max(min(b.slots, n) for b, n in lane),
                            max(len(b.plan["configurations"]) for b, _ in lane),
                        )
                        for i, lane in enumerate(lanes)
                        if lane
                    }
                )
                slots.lend(list(slots.widths))
                with ThreadPoolExecutor(max_workers=len(lanes)) as pool:
                    pending = []
                    for i, lane in enumerate(lanes):
                        tasks = [(b, n, root / f"{j:06d}") for j, (b, n) in enumerate(lane, index)]
                        index += len(tasks)
                        pending.append(pool.submit(launch_lane, str(i), tasks, len(lanes)))
                    for result in pending:
                        completed.extend(result.result())
                if stopped.is_set():
                    raise InterruptedError("daily study stopped")
        finally:
            runner._ACTIVE_JOB_ROOT = original
            for sig, handler in previous.items():
                signal.signal(sig, handler)
    if oversized:
        raise PacketTooLarge(f"daily packets exceed the total RSS budget: {oversized}")
    return completed
