"""Interrupted accounting batches retain an exact, scenario-bound binary prefix."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as runner
from scripts import run_accounting_study as study
from scripts.run_accounting_study import _interrupted_plan

from .test_sweep_balances import fixture


def test_cold_publication_preserves_completed_study_after_audit_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # This deliberately incomplete fixture must fail the real audit before activation.
    def completed(root: Path, batch_size: int, resume: bool, limit_orders: bool) -> None:
        runner.write_json(root / "publication.json", {"status": "VERIFIED"})

    monkeypatch.setattr(study, "run", completed)
    monkeypatch.setitem(sys.modules, "scripts.publish_accounting_study", None)
    study.main([str(tmp_path)])
    assert not (tmp_path / "failure.json").exists()
    with pytest.raises(subprocess.CalledProcessError) as failure:
        study.main([str(tmp_path), "--activate-after-audit"])
    assert failure.value.cmd == [
        sys.executable,
        "-m",
        "scripts.publish_accounting_study",
        str(tmp_path / "publication.json"),
        "--activate",
    ]
    receipt = runner.read_json(tmp_path / "failure.json")
    assert receipt["status"] == "FAILED"
    assert "Требуется проверенная публикация результатов RP" in receipt["error"]
    assert runner.read_json(tmp_path / "publication.json") == {"status": "VERIFIED"}
    assert not (tmp_path / "viewer-release.json").exists()


def _bind(path: Path, plan: dict[str, Any], binary: Path) -> None:
    runner.write_json(path / "plan.json", plan)
    runner.write_json(
        path / "execution-start.json",
        {"binary_sha256": runner.sha256(binary), "plan_sha256": runner.sha256(path / "plan.json")},
    )


def test_accounting_checkpoint_binding_and_prefix(tmp_path: Path) -> None:
    old, attempt, retry = (tmp_path / f".000000-{name}" for name in ("old", "attempt", "retry"))
    engine = old / "engine"
    engine.mkdir(parents=True)
    attempt.mkdir()
    retry.mkdir()
    binary = tmp_path / "binary"
    binary.write_bytes(b"frozen")
    plan = dict(
        runner.make_plan([], engine, "validation", configurations=[{"id": "c"}]),
        balance_statistics="hourly",
        intraminute_order_v1="OLHC",
    )
    plan["runtime_limits"] = dict.fromkeys(runner.LIMITS, 0)
    identity = {"scenario": "shortlist/history/olhc", "first": 0, "end": 1, "study": "study-id"}
    active = {**identity, "identity": identity, "workdir": str(old)}
    _bind(old, plan, binary)

    assert _interrupted_plan(active, identity, plan, binary, attempt) == (plan, None)
    with pytest.raises(ValueError, match="identity changed"):
        _interrupted_plan(active, {**identity, "study": "other"}, plan, binary, attempt)
    with pytest.raises(ValueError, match="plan differs"):
        _interrupted_plan(
            active, identity, dict(plan, configurations=[{"id": "other"}]), binary, attempt
        )
    other = tmp_path / "other-binary"
    other.write_bytes(b"changed")
    with pytest.raises(ValueError, match="executable binding"):
        _interrupted_plan(active, identity, plan, other, attempt)

    prefix = b"committed binary frame"
    original = prefix + b"uncommitted tail"
    (engine / "series.bin").write_bytes(original)
    (engine / "series.jsonl").write_bytes(b"unrelated")
    header = {"series_offset": len(prefix), "series_sha256": hashlib.sha256(prefix).hexdigest()}
    body = json.dumps(header).encode()[:-1] + b',"configurations":[\n{}\n'
    (engine / "checkpoint.previous.json").write_bytes(
        body + b'],"payload_sha256":"' + hashlib.sha256(body).hexdigest().encode() + b'"}\n'
    )
    (engine / "checkpoint.latest.json").write_bytes(b"interrupted checkpoint")
    continued, source = _interrupted_plan(active, identity, plan, binary, attempt)
    assert (
        source == old and continued["resume"] and continued["output_dir"] == str(attempt / "engine")
    )
    assert (attempt / "engine/series.bin").read_bytes() == prefix
    assert not (attempt / "engine/series.jsonl").exists()
    assert (engine / "series.bin").read_bytes() == original

    # The current attempt has copied its checkpoint but has not launched its process yet.
    pointer = dict(active, workdir=str(attempt), checkpoint_workdir=str(old))
    second, source = _interrupted_plan(pointer, identity, plan, binary, retry)
    assert (
        second["resume"] and source == old and (retry / "engine/series.bin").read_bytes() == prefix
    )
    _bind(attempt, continued, binary)
    assert _interrupted_plan(
        active, {**identity, "scenario": "matrix/overall/ohlc"}, plan, binary, retry
    ) == (plan, None)
    (attempt / "engine/series.bin").write_bytes(b"corrupt")
    with pytest.raises(runner.Blocked, match="verified output prefix"):
        _interrupted_plan(pointer, identity, plan, binary, retry)


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
def test_hourly_only_native_resume_matches_uninterrupted(tmp_path: Path, order: str) -> None:
    path = os.environ.get("GRID_SWEEP_TEST_BINARY")
    if not path:
        pytest.skip("explicit compiled offline sweep executable required")
    binary = Path(path)
    old, new = (tmp_path / f".000000-{name}" for name in ("old", "new"))
    new.mkdir()
    full = tmp_path / "uninterrupted"
    plan = dict(
        fixture(tmp_path / "sources", order),
        output_dir=str(old / "engine"),
        max_timestamp_groups=1,
        stop_after_blocks=64,
    )
    runner.engine_run(binary, plan, old, expected_codes=(3,))
    series = old / "engine/series.bin"
    size = series.stat().st_size
    assert size > 0
    with series.open("ab") as handle:
        handle.write(b"uncommitted tail")
    identity = {
        "scenario": f"shortlist/history/{order.lower()}",
        "first": 0,
        "end": 1,
        "study": "fixture",
    }
    restored, source = _interrupted_plan(
        {**identity, "workdir": str(old)}, identity, plan, binary, new
    )
    assert source == old and (new / "engine/series.bin").stat().st_size == size
    outcome = runner.engine_run(binary, restored, new)
    continuous = dict(plan, output_dir=str(full / "engine"))
    del continuous["stop_after_blocks"]
    expected = runner.engine_run(binary, continuous, full)
    assert outcome["summary"]["configurations"] == expected["summary"]["configurations"]
    assert (new / "engine/series.bin").read_bytes() == (full / "engine/series.bin").read_bytes()
