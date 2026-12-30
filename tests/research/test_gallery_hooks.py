"""Exercise automatic gallery handoff without touching the installed Streamlit catalog."""

import fcntl
import os
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from scripts import auto_publish_gallery as gallery
from scripts import leader_execution_audit as audit
from scripts import leader_execution_report, run_equity_tp, stability_search, stability_top_leaders
from scripts import research_sweep as run
from scripts import run_stability as runner
from scripts import run_stability_search as queue
from scripts.results_gallery import DEFAULT


@pytest.fixture
def publish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.setattr(runner, "ROOT", tmp_path / "runs")
    monkeypatch.setattr(queue, "ROOT", runner.ROOT)
    mock = Mock(return_value="edition")
    monkeypatch.setattr("scripts.auto_publish_gallery.publish", mock)
    return mock


def test_equity_handoff_retries_without_replaying(
    publish: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_equity_tp, "ROOT", runner.ROOT)
    root = runner.ROOT / "equity-tp-example"
    run.write_json(root / "study.json", dict(schema="grid-equity-tp-v2"))
    publish.side_effect = [OSError("disk full"), "edition"]
    with patch.object(run_equity_tp, "execute") as replay:
        replay.side_effect = lambda path: run.write_json(
            path / "status.json", dict(status="COMPLETE")
        )
        with pytest.raises(OSError, match="disk full"):
            run_equity_tp.main(root)
        assert run.read_json(root / "status.json")["status"] == "COMPLETE"
        run_equity_tp.main(root)
        replay.assert_called_once_with(root)
    assert run.read_json(root / "publication/status.json")["status"] == "PUBLISHED"


@pytest.mark.parametrize("schema", ["grid-equity-variants-v2", "grid-equity-mr-v1"])
def test_pending_publishes_frozen_runner_once_after_completion(publish: Mock, schema: str) -> None:
    root = runner.ROOT / "equity"
    run.write_json(root / "study.json", dict(schema=schema))
    run.write_json(root / "status.json", dict(status="RUNNING"))
    other = runner.ROOT / "other"
    run.write_json(other / "study.json", dict(schema="unrelated"))
    run.write_json(other / "status.json", dict(status="COMPLETE"))
    assert gallery.publish_pending(runner.ROOT) == 0
    publish.assert_not_called()
    run.write_json(root / "status.json", dict(status="COMPLETE"))
    status = root / "publication/status.json"
    run.write_json(status, dict(status="PUBLISHING"))
    with (status.parent / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert gallery.publish_pending(runner.ROOT) == 0
        publish.assert_not_called()
    assert gallery.publish_pending(runner.ROOT) == 0
    assert gallery.publish_pending(runner.ROOT) == 0
    publish.assert_called_once_with(root, commit=True, pointer=DEFAULT)
    assert run.read_json(status)["edition"] == "edition"
    assert not (other / "publication").exists()


def test_pending_retries_only_failed_publication_without_stalling_queue(publish: Mock) -> None:
    first, second = runner.ROOT / "one", runner.ROOT / "two"
    for root in (first, second):
        run.write_json(root / "study.json", dict(schema="grid-equity-tp-v2"))
        run.write_json(root / "status.json", dict(status="COMPLETE"))
    publish.side_effect = [OSError("interrupted"), "second", "first"]
    assert gallery.publish_pending(runner.ROOT) == 1
    status = first / "publication/status.json"
    failed = run.read_json(status)
    assert failed["status"] == "FAILED"
    assert run.read_json(first / "status.json") == {"status": "COMPLETE"}
    assert run.read_json(second / "publication/status.json")["edition"] == "second"
    assert gallery.publish_pending(runner.ROOT) == 0
    assert publish.call_count == 2
    run.write_json(status, dict(failed, updated=0))
    assert gallery.publish_pending(runner.ROOT) == 0
    assert run.read_json(status)["edition"] == "first"
    assert publish.call_count == 3


def test_pending_routes_history_to_its_own_verifier(publish: Mock) -> None:
    root = runner.ROOT / "history"
    run.write_json(root / "study.json", dict(schema="grid-top100-history-v1"))
    run.write_json(root / "status.json", dict(status="COMPLETE"))
    with patch("scripts.top100_gallery.publish", return_value="history") as commit:
        assert gallery.publish_pending(runner.ROOT) == 0
        commit.assert_called_once_with(root, commit=True, pointer=DEFAULT)
    publish.assert_not_called()


@pytest.mark.parametrize("version", range(10, 15))
def test_standalone_publishes_only_after_audit(version: int, publish: Mock) -> None:
    root = runner.ROOT / "study"
    run.write_json(root / "study.json", {"schema": f"grid-stability-v{version}"})
    for state in ("RUNNING", "AUDITING", "FAILED", "REPLAY_COMPLETE", "COMPLETE"):
        runner.status(root, state)
    publish.assert_not_called()

    def check_status(path: Path, *, commit: bool, pointer: Path) -> str:
        assert commit and pointer == DEFAULT
        assert run.read_json(path / "publication/status.json")["status"] == "PUBLISHING"
        state = run.read_json(path / "status.json")
        assert state["status"] == "COMPLETE" and state["receipt"] == "checked"
        return "edition"

    publish.side_effect = check_status
    runner.status(root, "COMPLETE", verified_rows=40, receipt="checked")
    publish.assert_called_once_with(root, commit=True, pointer=DEFAULT)
    assert run.read_json(root / "publication/status.json")["status"] == "PUBLISHED"


def test_local_or_unsupported_studies_stay_offline(tmp_path: Path, publish: Mock) -> None:
    for root, version in ((tmp_path / "fixture", 11), (runner.ROOT / "legacy", 9)):
        run.write_json(root / "study.json", {"schema": f"grid-stability-v{version}"})
        runner.status(root, "COMPLETE", verified_rows=40, receipt="checked")
    publish.assert_not_called()


def test_edition_error_does_not_invalidate_research(
    publish: Mock, capsys: pytest.CaptureFixture[str]
) -> None:
    root = runner.ROOT / "study"
    run.write_json(root / "study.json", {"schema": "grid-stability-v14"})
    publish.side_effect = OSError("disk full")
    runner.status(root, "COMPLETE", verified_rows=48, receipt="checked")
    assert "disk full" in capsys.readouterr().out
    assert run.read_json(root / "status.json")["status"] == "COMPLETE"
    assert run.read_json(root / "publication/status.json")["status"] == "FAILED"


def test_five_leaders_wait_for_independent_audit(publish: Mock) -> None:
    root = runner.ROOT / "leaders"
    run.write_json(
        root / "study.json",
        dict(schema="grid-five-prepost-v3", compare_empty=True, bingx_limit_notional_v1=True),
    )
    runner.status(root, "REPLAY_COMPLETE", completed=[])
    with (
        patch.object(audit, "inputs", return_value=[]),
        patch.object(audit, "ProcessPoolExecutor"),
        patch.object(leader_execution_report, "compare_empty") as report,
    ):
        report.side_effect = ValueError("verification failed")
        with pytest.raises(ValueError, match="verification failed"):
            audit.publish(root)
        publish.assert_not_called()
        report.side_effect = None
        audit.publish(root)
    assert (root / "verified/verified.json").exists()
    publish.assert_called_once_with(root, commit=True, pointer=DEFAULT)


def test_search_owns_iteration_publication_and_resume(publish: Mock) -> None:
    folder = runner.ROOT / "search"
    prior, iteration, board = folder / "stability-r14", folder / "stability-i01", folder / "board"
    board.mkdir(parents=True)
    binary = folder / "engine"
    binary.write_bytes(b"new build")
    old = dict(
        schema="grid-stability-v14",
        r12=stability_top_leaders.PARENT,
        binary="old",
        configurations=[{}],
    )
    study = dict(schema=stability_search.SCHEMA, arms=[], configurations=[{}])
    run.write_json(prior / "study.json", old)
    run.write_json(prior / "status.json", dict(status="COMPLETE"))
    run.write_json(iteration / "study.json", study)
    (iteration / "verified").mkdir()
    runner.status(iteration, "COMPLETE", receipt="checked", verified_rows=4)
    publish.assert_not_called()
    for root in (prior, iteration):
        os.utime(root / "study.json", (1000, 1000))
    plan = dict(sha256=run.sha256(iteration / "study.json"))
    run.write_json(board / "stability-i01.plan.json", plan)
    with (
        patch.object(
            queue, "checked", side_effect=[(old, "parent", {}), (study, "checked", {})] * 2
        ),
        patch.object(queue, "archived", return_value=[]),
        patch.object(queue, "manifest", return_value=study),
        patch.object(
            queue,
            "forecast",
            return_value=dict(series=0, remaining_seconds=0, seconds_per_series=1),
        ),
    ):
        queue.schedule(folder, binary, 20, board)
        queue.schedule(folder, binary, 20, board)
    assert run.read_json(board / "stability-i01.json")["gallery"] == "edition"
    publish.assert_called_once_with(iteration, commit=True, pointer=DEFAULT)


def test_direct_mr_restart_after_failed_handoff_skips_replay(tmp_path: Path, publish: Mock) -> None:
    from scripts import run_mr_study

    root = tmp_path / "study"
    run.write_json(root / "study.json", dict(schema="grid-equity-mr-v1"))
    run.write_json(root / "status.json", dict(status="COMPLETE"))
    publish.side_effect = [OSError("interrupted"), "ready"]
    with patch.object(run_mr_study, "replay") as replay:
        with pytest.raises(OSError, match="interrupted"):
            run_mr_study.execute(root)
        assert run.read_json(root / "status.json")["status"] == "COMPLETE"
        run_mr_study.execute(root)
        run_mr_study.execute(root)
    replay.assert_not_called()
    assert publish.call_count == 2
    assert run.read_json(root / "publication/status.json")["edition"] == "ready"


def test_pending_waits_for_explicit_checked_experiment(tmp_path: Path, publish: Mock) -> None:
    from scripts import mr_experiment
    from scripts.equity_variants import PERIODS

    src = tmp_path / "scratch"
    base = tmp_path / "studies"
    root = base / "experiment"
    calendar = tmp_path / "shared" / "calendar.json"
    run.write_json(calendar, {})
    manifest = dict(plans=dict.fromkeys(PERIODS, {}), ids={"control": 0})
    run.write_json(src / "manifest.json", manifest)
    mr_experiment.register(src, root, calendar)
    assert (root / "calendar.json").is_symlink()
    assert (root / "calendar.json").samefile(calendar)
    assert gallery.publish_pending(base) == 0
    publish.assert_not_called()
    for name in PERIODS:
        run.write_json(src / name / "verified.json", {})
        run.write_json(src / name / "packed/ok.json", {})
    run.write_json(src / "manifest.json", dict(manifest, ids={"other": 0}))
    assert gallery.publish_pending(base) == 1
    assert not (root / "status.json").exists()
    publish.assert_not_called()
    run.write_json(src / "manifest.json", manifest)
    with (root / ".import.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert gallery.publish_pending(base) == 0
    publish.assert_not_called()
    run.write_json(root / "study.json", dict(schema="grid-equity-mr-v1"))
    run.write_json(root / "status.json", dict(status="COMPLETE"))
    assert gallery.publish_pending(base) == 0
    assert gallery.publish_pending(base) == 0
    publish.assert_called_once_with(root, commit=True, pointer=DEFAULT)
