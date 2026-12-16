import signal
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as run
from scripts import run_tp_minute as replay
from scripts.risk_factorial_budget import (
    SELECTED_SCHEMA,
    Budget,
    Selection,
    TimeBudgetReached,
    collect,
    load_selection,
    prepare,
)
from scripts.run_global_tp_release import ORDERS, save_binary
from scripts.run_risk_factorial import report_progress, waves
from scripts.run_tp_exit_repricing import descriptor


def test_budget_counts_both_orders_without_extending_original_clock(tmp_path: Path) -> None:
    budget = Budget(tmp_path, 2000, 1620)
    assert budget.deadline == 74000 and budget.compute_deadline == 66800
    assert len(waves(tmp_path, budget.wave_count)) == 2
    budget.admit([], 16, 3600)
    budget.admit([1500] * 4, 16, 34000)
    with pytest.raises(TimeBudgetReached):
        budget.admit([2200] * 4, 16, 34000)
    with pytest.raises(TimeBudgetReached):
        budget.admit([], 1, budget.compute_deadline)
    report_progress(tmp_path, 1, [1620] * 4, "RUNNING", budget=budget)
    now = run.read_json(tmp_path / "progress.json")
    assert (
        now["total"],
        now["paired_packets_total"],
        now["configurations_verified"],
        now["trajectories_verified"],
    ) == (512, 32, 16, 32)
    assert now["estimated_remaining_compute_hours"] == 31 * 1620 / 3600
    assert now["deadline_unix"] == 74000


def test_keep_verified_partial_packet_and_refuse_corrupt_bin(tmp_path: Path) -> None:
    budget = Budget(tmp_path / "reduced", 1, 1600)
    wave = tmp_path / "wave-01"
    configs = [dict(id=f"cfg-{i}") for i in range(16)]
    parent: dict[str, Any] = dict(
        records=1234, binary={"sha256": "test"}, design=[[[], [], c["id"]] for c in configs]
    )
    run.write_json(tmp_path / "study.json", parent)
    run.write_json(wave / "decision.json", {"bases": []})
    arm = "r60-p01"
    manifest = wave / "study.json"
    run.write_json(
        manifest,
        dict(
            arms=[arm],
            configs={arm + "/once60": configs},
            records=1234,
            binary=parent["binary"],
            study_sha256=run.sha256(tmp_path / "study.json"),
            decision_sha256=run.sha256(wave / "decision.json"),
        ),
    )
    groups = {}
    for o in ORDERS:
        key = arm + "/once60/" + o
        stamp = wave / "runs" / key / "verified.json"
        run.write_json(stamp, {"order": o})
        groups[key] = run.sha256(stamp)
    folder = wave / "packets"
    folder.mkdir()
    data = folder / (arm + ".bin")
    save_binary(data, {"scores": {c["id"]: {} for c in configs}})
    receipt = folder / (arm + ".json")
    run.write_json(
        receipt,
        dict(
            manifest=run.sha256(manifest),
            cases=[c["id"] for c in configs],
            groups=groups,
            data=descriptor(data),
            records_per_trajectory=1234,
            wall_seconds=1500,
            clean_packet=False,
        ),
    )
    selected, design, retained, times = collect(tmp_path, budget, parent)
    assert selected == design == times == []
    assert retained == [
        dict(receipt=descriptor(receipt), binary=descriptor(data), configurations=16)
    ]
    data.write_bytes(b"truncated")
    with pytest.raises(ValueError):
        collect(tmp_path, budget, parent)


def test_fixed_selection_resumes_past_old_deadline_without_arming_a_timer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import run_risk_factorial as driver

    run.write_json(tmp_path / "study.json", dict(binary="same-native", records=200))
    run.write_json(tmp_path / "wave-01/study.json", dict(first_wave=True))
    for scope in ("budget-20h", "selected-512"):
        stamp = tmp_path / scope / "runner.json"
        run.write_json(stamp, dict(scope=scope))
        for name in ("regressions.log", "ruff.log", "mypy.log"):
            (stamp.parent / name).write_text("passed")
    for order in ORDERS:
        p = tmp_path / "wave-01/runs/r60-p01/once60" / order / "progress.json"
        run.write_json(p, dict(processed_records=100, elapsed_seconds=750))
    monkeypatch.setattr(time, "time", lambda: 1000)
    prepare(tmp_path, 1000, run.sha256(tmp_path / "budget-20h/runner.json"))
    monkeypatch.setattr(time, "time", lambda: 1000 + 7 * 86400)
    runner = run.sha256(tmp_path / "selected-512/runner.json")
    selection = prepare(tmp_path, None, runner)
    assert type(selection) is Selection and selection.packet_seconds == 1500
    assert selection.configurations == 512 and selection.wave_count == 2
    assert selection.starting_time == 1000
    monkeypatch.setattr(driver, "snapshot", lambda path: run.sha256(path / "runner.json"))
    monkeypatch.setattr(run, "HeavyJobLock", nullcontext)
    monkeypatch.setattr(signal, "signal", lambda *_: None)
    monkeypatch.setattr(signal, "setitimer", lambda *_: pytest.fail("unexpected alarm"))
    monkeypatch.setattr(replay, "_STOP", None)
    received: list[Selection] = []
    monkeypatch.setattr(driver, "drive", lambda root, stop, policy: received.append(policy))
    driver.execute(tmp_path, selected=True)
    assert received == [selection]
    report_progress(tmp_path, 1, [1600] * 4, "RUNNING", budget=selection)
    current = run.read_json(tmp_path / "progress.json")
    assert current["paired_packets_total"] == 32 and current["time_limit_seconds"] is None
    assert current["estimated_remaining_compute_hours"] == 31 * 1600 / 3600
    assert "deadline_unix" not in current and "compute_deadline_unix" not in current
    policy_path = selection.directory / "policy.json"
    run.write_json(policy_path, dict(run.read_json(policy_path), compute_deadline_unix=42))
    with pytest.raises(ValueError, match="unexpected time limit"):
        load_selection(tmp_path, runner)


@pytest.mark.parametrize(
    ("policy_type", "published", "outside", "expected"),
    [
        (Budget, 256, 16, "TIME_BUDGET_REACHED"),
        (Budget, 512, 0, "PUBLISHED"),
        (Selection, 256, 16, "INCOMPLETE"),
        (Selection, 512, 0, "PUBLISHED"),
    ],
)
def test_outcome_counts_only_complete_waves(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    policy_type: type[Selection],
    published: int,
    outside: int,
    expected: str,
) -> None:
    from scripts import run_risk_factorial as driver

    budget = policy_type(tmp_path / "budget", 1, 1600)
    design = [[[], [], str(i)] for i in range(published)]
    selected = [tmp_path / f"wave-{i:02d}" for i in range(1, published // 256 + 1)]
    for w in selected:
        run.write_json(w / "decision.json", dict(wave=w.name))
    for d in (
        tmp_path / "study.json",
        budget.directory / "runner.json",
        budget.directory / "policy.json",
        tmp_path / "input-verification.json",
    ):
        run.write_json(d, {})
    parent = tmp_path / "previous"
    run.write_json(parent / "study.json", {})
    monkeypatch.setattr(driver, "PARENT", parent)
    monkeypatch.setattr(driver, "verify_inputs", lambda *_: {})
    monkeypatch.setattr(
        driver,
        "collect",
        lambda *_: (selected, design, [dict(configurations=outside)] if outside else [], []),
    )

    def publish(folder: Path, st: dict[str, Any], ws: list[Path]) -> None:
        assert st["design"] == design and ws == selected and st["requested_configurations"] == 512
        if policy_type is Selection:
            assert st["schema"] == SELECTED_SCHEMA and "selection_policy" in st
        run.write_json(
            folder / "publication.json",
            dict(
                configurations=published,
                trajectories=published * 2,
                study=descriptor(folder / "study.json"),
            ),
        )

    monkeypatch.setattr(driver, "final_report", publish)
    if expected == "INCOMPLETE":
        for reason in (None, "time reserve"):
            with pytest.raises(ValueError, match="completion differs"):
                driver.finish_budget(tmp_path, budget, reason)
        assert not (budget.directory / "outcome.json").exists()
        return
    driver.finish_budget(tmp_path, budget, None if expected == "PUBLISHED" else "time reserve")
    outcome = run.read_json(budget.directory / "outcome.json")
    assert outcome["status"] == expected
    assert outcome["requested"] == 512
    assert outcome["published_configurations"] == published
    assert outcome["verified_configurations"] == published + outside
    assert not (tmp_path / "publication.json").exists()
