"""Frame staging must preserve exact data, recovery, and the durable read path."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as runner
from scripts.portfolio_risk_profile import choose_staging

from .test_sweep_portfolio_selection import binary as binary
from .test_sweep_portfolio_selection import plan_for, rotating_case


def trials(tmpfs_time: float) -> list[dict[str, Any]]:
    return [
        dict(
            stage=stage,
            data_sha256="same",
            measurements={
                "wall_seconds": 100 if stage == "disk" else tmpfs_time,
                "native_bytes": 512,
                "tmpfs_frame_bytes": 512 if stage == "tmpfs" else 0,
            },
        )
        for stage in ("disk", "tmpfs")
        for _ in range(3)
    ]


def test_selection_requires_measurable_gain_actual_staging_and_exact_results() -> None:
    assert choose_staging(trials(95))["selected"] == "disk"
    results = trials(94)
    assert choose_staging(results)["selected"] == "tmpfs"
    results[-1]["measurements"]["tmpfs_frame_bytes"] = 0
    assert choose_staging(results)["selected"] == "disk"
    results[-1]["data_sha256"] = "different"
    with pytest.raises(ValueError, match="staging changed results"):
        choose_staging(results)


def test_native_spool_yields_identical_on_disk_frames(tmp_path: Path, binary: Path) -> None:
    markets, features = rotating_case(tmp_path)
    results = []
    for staged in False, True:
        directory = tmp_path / f"stage-{staged}"
        plan = plan_for(markets, directory, features)
        plan.update(
            result_output="framed_msgpack_v1",
            balance_statistics="summary",
            pair_monthly_v1=True,
            tmpfs_frame_staging_v1=staged,
        )
        event = runner.engine_run(binary, plan, directory)
        summary = event["summary"]
        data = (directory / "engine/configurations.bin").read_bytes()
        results.append(data)
        staged_bytes = summary["tmpfs_staged_frame_bytes"]
        assert staged_bytes in (0, len(data)) if staged else staged_bytes == 0
        if staged:
            try:
                fd = os.open("/dev/shm", os.O_TMPFILE | os.O_RDWR, 0o600)
            except OSError:
                pass
            else:
                os.close(fd)
                assert staged_bytes == len(data)
    assert results[0] == results[1]


def test_function_timings_match_independent_cpu_counter(tmp_path: Path) -> None:
    import math
    import pstats
    import time

    from scripts.portfolio_risk_profile import python_profile

    with python_profile(tmp_path) as timing:
        sum(math.sqrt(i) for i in range(50_000))
        time.sleep(0.02)
    stats = pstats.Stats(str(tmp_path / "python.prof"))
    assert timing["python_clock"] == "process_time_ns"
    assert 0 < timing["accounted_cpu_seconds"] <= timing["python_cpu_seconds"] + 0.001
    assert "Ordered by: internal time" in (tmp_path / "python-functions.txt").read_text()
    stats.strip_dirs()
