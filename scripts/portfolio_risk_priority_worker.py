"""Process limits for the small annual comparison running alongside the primary study."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from scripts import research_sweep as runner
from scripts.research_accounting_output import require

GIB = 1024**3
SIDE_LIMITS = {**runner.LIMITS, "rss_bytes": 4 * GIB, "max_output_bytes": 4 * GIB}


@contextmanager
def priority_worker(primary: Path, directory: Path) -> Iterator[dict[str, Any]]:
    primary, directory = primary.resolve(), directory.resolve()
    require(primary.is_dir() and (primary / "study.json").is_file(), "missing primary study")
    require(
        not directory.is_relative_to(primary.parent) and not primary.is_relative_to(directory),
        "priority output must be separate from the primary study",
    )
    require(
        not os.environ.get("GRID_RESEARCH_HEAVY_LOCK_FD") and runner._ACTIVE_LOCK_FD is None,
        "priority comparison must have its own controller",
    )
    # All engine, reader and writer threads inherit this mask, including threads
    # created by native dependencies. The main calculation keeps its own mask.
    cpus = sorted(os.sched_getaffinity(0))
    if len(cpus) > 2:
        preferred = [n for n in (6, 7) if n in cpus]
        cpus = (preferred + [n for n in cpus if n not in preferred])[:2]
    os.sched_setaffinity(0, cpus)
    actual = sorted(os.sched_getaffinity(0))
    require(0 < len(actual) <= 2, "priority CPU bound was not applied")
    if os.getpriority(os.PRIO_PROCESS, 0) < 10:
        os.setpriority(os.PRIO_PROCESS, 0, 10)
    subprocess.run(["ionice", "-c", "3", "-p", str(os.getpid())], check=True)
    lock = primary.parent.parent / ".grid-risk-priority.lock"
    with runner.HeavyJobLock(lock):
        previous = runner._ACTIVE_JOB_ROOT
        runner._ACTIVE_JOB_ROOT = directory
        try:
            directory.mkdir(parents=True, exist_ok=True)
            runner.check_resources(runner.resource_observation(directory, os.getpid()), SIDE_LIMITS)
            yield {
                "cpus": actual,
                "nice": os.getpriority(os.PRIO_PROCESS, 0),
                "io_class": "idle",
                "lock": str(lock),
                "limits": dict(SIDE_LIMITS),
            }
        finally:
            runner._ACTIVE_JOB_ROOT = previous
