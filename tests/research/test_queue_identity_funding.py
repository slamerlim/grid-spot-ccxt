"""Fresh 70-strategy run with the two verified project strategies carried forward."""

import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from scripts import queue_identity_funding as queue
from scripts import research_sweep as run
from scripts import run_venue_funding as funding
from scripts.run_delist_study import PERIODS
from scripts.venue_funding_inputs import VENUES

Row = dict[str, Any]


def roster(count: int = 72) -> list[Row]:
    wallet = dict.fromkeys(VENUES, "1000")
    wallet[VENUES[0]] = "4000"
    return [
        dict(
            label=str(i),
            period=p,
            order=p[3:].upper(),
            funding_policy=policy,
            funding=wallet.copy(),
        )
        for i in range(count)
        for p in PERIODS
        for policy in funding.POLICIES.values()
    ]


def test_recalibration_keeps_all_labels_and_does_not_replay_controls() -> None:
    b: Row = dict(labels=["P10", "P12", "Q10"], configurations=[dict(id=k) for k in "XYZ"])
    assert funding.evaluation_batch(b, {}) == b
    new = funding.evaluation_batch(b, dict(asset_identity_v1={}))
    assert new == dict(labels=["P10"], configurations=[dict(id="X")])
    assert len(b["configurations"]) == 3


def test_wallet_change_once_per_window_both_orders() -> None:
    rows = roster()
    old = queue.opening_wallets(roster())
    edited = [
        r
        for r in rows
        if r["label"] == "7"
        and r["period"].startswith("24-")
        and r["funding_policy"] == funding.POLICIES["demand"]
    ]
    for row in edited:
        row["funding"].update({VENUES[0]: "3999.999999", VENUES[1]: "1000.000001"})
    change = queue.wallet_changes(old, rows)
    assert change["changed"] == 1 and change["allocations"][0]["months"] == 24
    assert [r for r in rows if "previous_funding" in r] == edited
    with pytest.raises(ValueError, match="order"):
        edited[0]["funding"] = edited[0]["previous_funding"]
        queue.opening_wallets(rows)
    with pytest.raises(ValueError):
        queue.opening_wallets(rows[:-1])


def test_queue_waits_then_dispatches_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    parent = tmp_path / "old"
    root = tmp_path / "new"
    root.mkdir()
    retirement = tmp_path / "cleanup.json"
    run.write_json(retirement, dict(status="WAITING_FOR_FUNDING", seal="sealed"))
    run.write_json(parent / "study.json", {"id": "old"})
    (parent / "run.lock").touch()
    sha = run.sha256(parent / "study.json")
    cfg = dict(
        parent=str(parent),
        identity=dict(previous_study_sha256=sha),
        retirement=str(retirement),
        seal="sealed",
    )
    run.write_json(root / "queue.json", cfg)
    run.write_json(parent / "results.json", roster())
    state: Row = dict(status="RUNNING", study_sha256=sha)
    run.write_json(parent / "status.json", state)
    assert queue.readiness(parent, cfg) == "WAITING_FOR_FUNDING"
    state.update(
        status="COMPLETE",
        audited=576,
        completed=576,
        total=576,
        results_sha256=run.sha256(parent / "results.json"),
    )
    run.write_json(parent / "status.json", state)
    assert queue.readiness(parent, cfg) == "WAITING_FOR_PUBLICATION"
    run.write_json(parent / "publication/status.json", dict(status="PUBLISHED"))
    assert queue.readiness(parent, cfg) == "WAITING_FOR_RETIREMENT"
    calls: list[str] = []

    def complete(_: int) -> None:
        assert not (root / "identity-replay.json").exists() and not calls
        run.write_json(retirement, dict(status="COMPLETE", seal="sealed"))

    def dispatch(args: list[str], *, check: bool) -> None:
        assert check and args[-2:] == ["scripts.run_venue_funding", str(root)]
        assert run.read_json(root / "opening-wallets.json") == queue.opening_wallets(roster())
        calls.append("run")
        run.write_json(root / "status.json", dict(status="COMPLETE", audited=576))
        run.write_json(root / "publication/status.json", dict(status="PUBLISHED", edition="new"))

    monkeypatch.setattr(time, "sleep", complete)
    monkeypatch.setattr(queue, "prepare_features", lambda dest: calls.append("features"))
    monkeypatch.setattr(subprocess, "run", dispatch)
    queue.run_queue(root, run.sha256(root / "queue.json"))
    assert calls == ["features", "run"]
    assert run.read_json(root / "queue-status.json")["status"] == "PUBLISHED"


def test_incomplete_or_changed_parent_does_not_authorize_start(tmp_path: Path) -> None:
    cfg = dict(identity=dict(previous_study_sha256="expected"))
    for pin, n in (("other", 576), ("expected", 575)):
        run.write_json(
            tmp_path / "status.json",
            dict(status="COMPLETE", study_sha256=pin, audited=n, completed=576, total=576),
        )
        with pytest.raises(ValueError):
            queue.readiness(tmp_path, cfg)


def test_corrected_queue_replays_all_controls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent, root = tmp_path / "ticker", tmp_path / "projects"
    run.write_json(parent / "study.json", dict(tp_freshness_v1=funding.TP_POLICY))
    (parent / "run.lock").touch()
    sha = run.sha256(parent / "study.json")
    cfg = dict(
        parent=str(parent),
        tp_freshness_v1=funding.TP_POLICY,
        identity=dict(previous_study_sha256=sha),
    )
    run.write_json(root / "queue.json", cfg)
    rows = roster(84)
    run.write_json(parent / "results.json", rows)
    state = dict(
        status="COMPLETE",
        study_sha256=sha,
        total=672,
        completed=672,
        audited=671,
        results_sha256=run.sha256(parent / "results.json"),
    )
    run.write_json(parent / "status.json", state)
    with pytest.raises(ValueError):
        queue.readiness(parent, cfg)
    run.write_json(parent / "status.json", dict(state, audited=672))
    assert queue.readiness(parent, cfg) == "WAITING_FOR_PUBLICATION"
    run.write_json(parent / "publication/status.json", dict(status="PUBLISHED"))
    calls = []

    def dispatch(args: list[str], *, check: bool) -> None:
        assert check and args[-2:] == [str(root), "--capped-tp"]
        calls.append("run")
        spec = run.read_json(root / "identity-replay.json")
        assert "reuse" not in spec
        study = dict(tp_freshness_v1=funding.TP_POLICY, asset_identity_v1=spec)
        controls = dict(labels=["P10", "P12", "Q10"])
        assert funding.evaluation_batch(controls, study) == controls
        assert not funding.complete_identity_rows(root, study, ({}, {}, {}), rows, writing=True)
        assert run.read_json(root / "wallet-changes.json")["demand_windows"] == 168
        run.write_json(root / "status.json", dict(status="COMPLETE", audited=672))
        run.write_json(root / "publication/status.json", dict(status="PUBLISHED", edition="new"))

    monkeypatch.setattr(queue, "prepare_features", lambda dest: calls.append("features"))
    monkeypatch.setattr(subprocess, "run", dispatch)
    queue.run_queue(root, run.sha256(root / "queue.json"))
    assert calls == ["features", "run"]
    state = run.read_json(root / "queue-status.json")
    assert (state["status"], state["replay"], state["reused"]) == ("PUBLISHED", 672, 0)


def test_measurement_skips_all_opening_wallets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent, root = tmp_path / "old", tmp_path / "new"
    run.write_json(parent / "study.json", {})
    sha = run.sha256(parent / "study.json")
    (parent / "run.lock").touch()
    run.write_json(parent / "results.json", roster(84))
    run.write_json(
        parent / "status.json",
        dict(
            status="COMPLETE",
            study_sha256=sha,
            completed=672,
            audited=672,
            total=672,
            results_sha256=run.sha256(parent / "results.json"),
        ),
    )
    run.write_json(parent / "publication/status.json", dict(status="PUBLISHED"))
    spec = dict(previous_study_sha256=sha, measure_venue_funding_v1=True)
    run.write_json(
        root / "queue.json",
        dict(parent=str(parent), identity=spec, tp_freshness_v1=funding.TP_POLICY),
    )

    def dispatch(args: list[str], *, check: bool) -> None:
        assert check and args[-2:] == [str(root), "--capped-tp"]
        assert not (root / "opening-wallets.json").exists()
        identity = run.read_json(root / "identity-replay.json")
        assert "opening_wallets_sha256" not in identity
        study = dict(
            asset_identity_v1=identity,
            measure_venue_funding_v1=True,
            tp_freshness_v1=funding.TP_POLICY,
        )
        rows = [
            dict(
                label=str(i),
                period=p,
                funding_policy=funding.MEASURE_POLICY,
                required_by_venue=dict.fromkeys(VENUES, "3"),
                required_capital="21",
            )
            for i in range(84)
            for p in PERIODS
        ]
        assert funding.complete_identity_rows(root, study, ({}, {}, {}), rows, writing=True) == {}
        assert not (root / "wallet-changes.json").exists()
        rows[0]["initial_capital"] = "10000"
        with pytest.raises(ValueError, match="coverage"):
            funding.complete_identity_rows(root, study, ({}, {}, {}), rows, writing=False)
        run.write_json(root / "status.json", dict(status="COMPLETE", audited=336))
        run.write_json(root / "publication/status.json", dict(status="PUBLISHED", edition="new"))

    monkeypatch.setattr(queue, "prepare_features", lambda _: None)
    monkeypatch.setattr(subprocess, "run", dispatch)
    queue.run_queue(root, run.sha256(root / "queue.json"))
    state = run.read_json(root / "queue-status.json")
    assert (state["status"], state["replay"], state["reused"]) == ("PUBLISHED", 336, 0)
