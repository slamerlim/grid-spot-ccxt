"""Paired MR replay contracts with small, synthetic parent receipts."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from scripts import mr_isolation as isolation
from scripts import research_sweep as run
from scripts.equity_variants import PERIODS, PROFILES
from scripts.run_daily_balances import GIB, ReplayMemory
from scripts.run_mr_study import prepare_workers
from scripts.run_stability import _schedule
from scripts.stability_metrics import _scientific_hash

Row = dict[str, Any]


def _lower(profile: str) -> Row:
    return dict(
        id=f"{profile}-mr-lower",
        venue_funding_v1={"A": "4000", "B": "6000"},
        portfolio_selection_v1=dict(top_k=220, score="protected", one_per_venue=True),
        mr_v1=dict(
            lower_entry=True,
            trail_minutes=5,
            wick_minimum=True,
            carry_gaps=True,
            confirm_minutes=15,
        ),
    )


@pytest.mark.parametrize("profile", PROFILES)
def test_only_timing_and_execution_change(profile: str) -> None:
    control = _lower(profile)
    rows = isolation.variants(control)
    assert control == _lower(profile)
    assert len(rows) == len({x["id"] for x in rows}) == 6
    for row in rows:
        prefix, name, timing, execution = row["id"].split("-")
        assert (prefix, name) == (profile, "mri")
        policy = dict(control["mr_v1"])
        if timing != "15m":
            del policy["confirm_minutes"]
        if timing == "close":
            policy["tp_close_only"] = True
        if execution == "oc":
            policy["open_close_only"] = True
        assert timing in ("now", "close", "15m") and execution in ("wick", "oc")
        assert row == dict(control, id=row["id"], mr_v1=policy)
    control["mr_v1"]["trail_minutes"] = 10
    with pytest.raises(ValueError, match="lower control"):
        isolation.variants(control)


def test_control_keeps_frame_and_financial_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = tmp_path / "isolation-parent-results.json"
    row: Row = dict(
        packet="12-ohlc-Q10",
        config_id="Q10-mr-lower",
        ending_equity="10001",
        frames={"balance_day_v1": 365},
    )
    parent.write_text(json.dumps([row]))
    monkeypatch.setattr(isolation, "RESULTS_SHA", run.sha256(parent))
    current = dict(row, config_id="Q10-mri-15m-wick", series_sha256="changed")
    isolation.check_control(tmp_path, row["packet"], [current])
    for key in ("ending_equity", "frames"):
        with pytest.raises(ValueError, match=key):
            isolation.check_control(tmp_path, row["packet"], [dict(current, **{key: None})])


def test_paired_replay_binds_parent_and_runs_all_eight_packets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plans: dict[str, Row] = {
        f"{period}-{profile}": dict(
            configurations=[_lower(profile)],
            abn_features_v1=dict(sha256="prior"),
            runtime_limits={},
        )
        for period in PERIODS
        for profile in PROFILES
    }
    parent = tmp_path / "isolation-parent-study.json"
    results = tmp_path / "isolation-parent-results.json"
    results.write_text("[]")
    ledger = tmp_path / "tools/verify_packets.py"
    ledger.parent.mkdir()
    ledger.touch()
    run.write_json(tmp_path / "records.json", {"annual": 1})
    run.write_json(
        parent,
        dict(
            plans={k: _scientific_hash(v) for k, v in plans.items()},
            ledger_sha256=run.sha256(ledger),
            records={"annual": 1},
        ),
    )
    monkeypatch.setattr(isolation, "STUDY_SHA", run.sha256(parent))
    monkeypatch.setattr(isolation, "RESULTS_SHA", run.sha256(results))
    first = next(iter(plans))
    plans[first]["changed"] = True
    with pytest.raises(ValueError, match="wick study"):
        isolation.isolate(plans, tmp_path)
    del plans[first]["changed"]
    isolation.isolate(plans, tmp_path)
    assert all("abn_features_v1" not in p for p in plans.values())
    binary = tmp_path / "grid_backtest"
    binary.touch()
    study = dict(
        binary_sha256=run.sha256(binary),
        plans={k: _scientific_hash(v) for k, v in plans.items()},
        isolation_parent_sha256=isolation.STUDY_SHA,
    )
    prepare_workers(tmp_path, plans, study, {})
    assert sum(p["threads"] for p in plans.values()) == 32
    assert sum(len(p["configurations"]) for p in plans.values()) == 48
    ready = threading.Barrier(8, timeout=5)
    memory = ReplayMemory(10 * GIB)
    stopped = threading.Event()
    monkeypatch.setattr("scripts.run_daily_balances.available_ram", lambda: 116 * GIB)

    def packet(name: str) -> None:
        plan = plans[name]
        assert plan["threads"] == plan["audit_threads"] == (6 if name.startswith("24") else 2)
        with memory.reserve(plan["runtime_limits"]["rss_bytes"], stopped):
            ready.wait()

    with ThreadPoolExecutor(max_workers=8) as pool:
        _schedule(pool, packet, plans, 8, 32, memory, stopped, None)
    folder = tmp_path / "runs" / first
    run.write_json(folder / "plan.json", dict(plans[first], threads=1))
    run.write_json(
        folder / "execution-start.json",
        dict(binary_sha256=run.sha256(binary), plan_sha256=run.sha256(folder / "plan.json")),
    )
    with pytest.raises(ValueError, match="thread counts"):
        prepare_workers(tmp_path, plans, study, {})
