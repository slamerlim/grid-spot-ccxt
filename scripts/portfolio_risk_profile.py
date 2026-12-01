"""Measured native and Python costs on the same real input for the three replay paths."""

from __future__ import annotations

import cProfile
import pstats
import shutil
import signal
import statistics
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from scripts import portfolio_risk_output as output
from scripts import research_sweep as runner
from scripts.research_accounting_output import require, write_shard
from scripts.results_accounting import verified
from scripts.run_accounting_study import execute

if TYPE_CHECKING:
    from scripts.portfolio_risk_matrix import MatrixRun


def choose_staging(trials: list[dict[str, Any]]) -> dict[str, Any]:
    require(len({t["data_sha256"] for t in trials}) == 1, "frame staging changed results")
    groups = {s: [t["measurements"] for t in trials if t["stage"] == s] for s in ("disk", "tmpfs")}
    require(all(len(g) == 3 for g in groups.values()), "incomplete frame staging comparison")
    times = {s: statistics.median(r["wall_seconds"] for r in rows) for s, rows in groups.items()}
    actually_staged = all(
        r["native_bytes"] > 0 and r["tmpfs_frame_bytes"] == r["native_bytes"]
        for r in groups["tmpfs"]
    )
    return {
        "trials": trials,
        "median_seconds": times,
        "available": actually_staged,
        "selected": "tmpfs"
        if actually_staged and times["tmpfs"] < 0.95 * times["disk"]
        else "disk",
        "scope": "engine start through checksummed durable catalog; includes tmpfs to disk copy",
    }


@contextmanager
def native_profile(dest: Path, binary: Path) -> Iterator[dict[str, Any]]:
    dest.mkdir(parents=True, exist_ok=True)
    stats: dict[str, Any] = {}
    stop = threading.Event()
    main = threading.get_native_id()
    owners = Path(f"/proc/self/task/{main}/children")

    def sample() -> None:
        tool = shutil.which("perf")
        if not tool:
            stats["perf"] = "unavailable"
            return
        try:
            while not stop.wait(0.02):
                pids = owners.read_text().split()
                for pid in pids:
                    try:
                        if Path(f"/proc/{pid}/exe").resolve(strict=True) != binary.resolve():
                            continue
                    except FileNotFoundError:
                        continue
                    record = dest / "perf.data"
                    with (dest / "perf.log").open("wb") as log:
                        proc = subprocess.Popen(
                            [
                                tool,
                                "record",
                                "-q",
                                "-F",
                                "97",
                                "-e",
                                "cpu-clock:u",
                                "-p",
                                pid,
                                "-o",
                                str(record),
                            ],
                            stdout=log,
                            stderr=log,
                        )
                        try:
                            while proc.poll() is None and not stop.wait(0.05):
                                pass
                        finally:
                            if proc.poll() is None:
                                proc.send_signal(signal.SIGINT)
                            try:
                                proc.wait(5)
                            except subprocess.TimeoutExpired:
                                proc.kill()
                                proc.wait()
                    if record.exists() and record.stat().st_size:
                        with (dest / "perf-functions.txt").open("wb") as report:
                            result = subprocess.run(
                                [
                                    tool,
                                    "report",
                                    "--stdio",
                                    "--no-children",
                                    "--percent-limit",
                                    "0.5",
                                    "-i",
                                    str(record),
                                ],
                                stdout=report,
                                stderr=subprocess.STDOUT,
                                timeout=20,
                                check=False,
                            )
                        if not result.returncode:
                            stats["perf"] = "perf-functions.txt"
                            return
                    stats["perf"] = (dest / "perf.log").read_text(errors="replace")[
                        :1500
                    ] or "no samples"
                    return
            stats["perf"] = "worker ended before sampling"
        except (OSError, subprocess.SubprocessError) as error:
            stats["perf"] = str(error)

    monitor = threading.Thread(target=sample, name="risk-perf", daemon=True)
    monitor.start()
    try:
        yield stats
    finally:
        stop.set()
        monitor.join()


@contextmanager
def python_profile(dest: Path) -> Iterator[dict[str, Any]]:
    """Instrument only the consumer. A monotonic process clock is shared by all threads."""
    dest.mkdir(parents=True, exist_ok=True)
    profiler = cProfile.Profile(time.process_time_ns, 1e-9)
    cpu_start = time.process_time_ns()
    stats: dict[str, Any] = {}
    with profiler:
        yield stats
    elapsed = (time.process_time_ns() - cpu_start) * 1e-9
    samples = profiler.getstats()
    accounted = sum(s.inlinetime for s in samples)
    require(
        0 <= accounted <= elapsed + 0.001
        and all(0 <= s.inlinetime <= s.totaltime + 1e-7 for s in samples),
        "Python profile CPU timings are inconsistent",
    )
    stats.update(
        python_cpu_seconds=elapsed,
        accounted_cpu_seconds=accounted,
        python_clock="process_time_ns",
        python_scope="verified native frame consumption",
    )
    profiler.dump_stats(str(dest / "python.prof"))
    with (dest / "python-functions.txt").open("w") as report:
        data = pstats.Stats(profiler, stream=report)
        data.sort_stats("time").print_stats(35)
        data.sort_stats("cumulative").print_stats(35)


def _checked_frames(
    frames: Iterator[dict[str, Any]], mode: str, bindings: dict[str, Any]
) -> Iterator[dict[str, Any]]:
    for frame in frames:
        if mode != "risk":
            values = {
                key: (s["overall"]["net_profit_closed"], s["overall"]["net_loss_closed"])
                for key, s in output._scope_reports(frame).items()
            }
            signature = frame["trade_hash"], frame["pair_fingerprint"], values
            if mode == "P":
                bindings[frame["id"]] = signature
            else:
                require(bindings[frame["id"]] == signature, "profiled P binding differs")
        yield frame


def profile_paths(
    job: MatrixRun,
    policy: dict[str, Any],
    optimized: bool,
    window: tuple[int, int],
    sample: list[dict[str, Any]],
) -> dict[str, Any]:
    # The historical P binary is a control. Its projection is reconciled against the
    # independent, more detailed no-risk run with account balances and pair months.
    from scripts.portfolio_risk_matrix import _record_count

    root = job.root / "function-profiles"
    expected = _record_count(job.sources, window)
    results: dict[str, Any] = {}
    bindings: dict[str, Any] = {}
    build = job.pub.manifest["matrix_binary"]
    old = verified(Path(build["binary"]), build["binary_sha256"])
    for mode in ("P", "baseline", "risk"):
        binary = old if mode == "P" else job.binary
        configs = (
            [dict(c, portfolio_selection_v1=policy) for c in sample] if mode == "risk" else sample
        )
        plan = job.plan(configs, "matrix", "overall", "olhc", optimized=optimized, window=window)
        if mode == "P":
            plan["balance_statistics"] = "none"
            plan.pop("pair_monthly_v1")
        else:
            plan["selection_profile"] = True
        stage = root / mode
        stage.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=stage) as tmp:
            work = Path(tmp)
            start = time.monotonic()
            with native_profile(stage, binary) as native_stats:
                runner.engine_run(
                    binary,
                    dict(plan, output_dir=str(work / "engine")),
                    work,
                    work / "progress.json",
                    checkpoint_grace_seconds=None,
                )
            with python_profile(stage) as cpu:
                frames = _checked_frames(execute(binary, plan, work, expected), mode, bindings)

                if mode == "P":
                    require(sum(1 for _ in frames) == len(sample), "incomplete profiled P")
                else:
                    count = write_shard(
                        work / "catalog",
                        frames,
                        0,
                        {"mode": mode},
                        None,
                        resource_root=job.root,
                        extra=lambda cat, i, row, sums, months: output.write_extra(
                            cat, i, row, job.sources
                        ),
                    )
                    require(count == len(sample), "incomplete profiled catalog")
            elapsed = time.monotonic() - start
            event = runner.read_json(work / "execution.json")
            native = event["summary"]
            results[mode] = {
                "profile_directory": str(stage.relative_to(job.root)),
                "functions": {**native_stats, **cpu},
                "wall_seconds_profiled": elapsed,
                "engine_seconds": event["wall_seconds"],
                "native_timings": native["timings"],
                "selection": native.get("selection_profile"),
                "binary_sha256": event["binary_sha256"],
            }
    return {"samples": len(sample), "records": expected, "window": list(window), "paths": results}
