"""A matched stress changes one side's execution assumption and nothing else."""

from pathlib import Path
from typing import Any

import pytest

from scripts import mr_steps, run_mr_study
from scripts import research_sweep as run
from scripts.equity_variants import PERIODS, PROFILES
from scripts.mr_study import plans_for
from scripts.stability_metrics import _scientific_hash


def test_step_plans(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "tools").mkdir()
    (tmp_path / "templates").mkdir()
    ledger = tmp_path / "tools/verify_packets.py"
    ledger.touch()
    calendar = tmp_path / "calendar.json"
    calendar.write_text("{}")
    binary = tmp_path / "grid_backtest"
    binary.touch()
    run.write_json(tmp_path / "records.json", {"annual": 1, "continuous": 2})
    controls: dict[str, dict[str, Any]] = {
        f"{p}-mrr-step{s}": dict(
            id=f"{p}-mrr-step{s}",
            step_pct=f"{s}.0",
            tp_pct="8.0",
            venue_funding_v1={"venue": str(1000 + s)},
            mr_v1=dict(
                lower_entry=True,
                trail_minutes=5,
                confirm_minutes=15,
                wick_minimum=True,
                carry_gaps=True,
            ),
        )
        for p in PROFILES
        for s in (3, 4)
    }
    plans: dict[str, Any] = {}
    for t in PERIODS:
        data = dict(
            configurations=list(controls.values()), resume=False, period=t, runtime_limits={}
        )
        plans[t + "-bar15"] = _scientific_hash(data)
        run.write_json(tmp_path / "templates" / (t + ".json"), data)
    parent = tmp_path / "steps-parent-study.json"
    run.write_json(
        parent,
        dict(
            plans=plans,
            ledger_sha256=run.sha256(ledger),
            calendar_sha256=run.sha256(calendar),
            records={"annual": 1, "continuous": 2},
        ),
    )
    monkeypatch.setattr(mr_steps, "STUDY_SHA", run.sha256(parent))
    sweep = plans_for(tmp_path)
    study = dict(
        steps_parent_sha256=mr_steps.STUDY_SHA,
        binary_sha256=run.sha256(binary),
        plans={k: _scientific_hash(v) for k, v in sweep.items()},
    )
    assert len(run_mr_study.prepare_workers(tmp_path, sweep, study, {})) == 8
    assert sum(p["threads"] for p in sweep.values()) == 32
    for packet, plan in sweep.items():
        period, profile = packet.rsplit("-", 1)
        assert plan["period"] == period
        assert plan["threads"] == plan["audit_threads"] == (6 if period.startswith("24") else 2)
        assert len({row["id"] for row in plan["configurations"]}) == 6
        for row in plan["configurations"]:
            p, tag, step, side, clock = row["id"].split("-")
            assert (p, tag, clock) == (profile, "mrs", "oc")
            control = controls[f"{p}-mrr-step{step[1:]}"]
            switch = {
                "buy": "buy_open_close_only",
                "sell": "sell_open_close_only",
                "both": "open_close_only",
            }[side]
            policy = dict(control["mr_v1"])
            assert policy.pop("wick_minimum") is True
            assert row == dict(control, id=row["id"], mr_v1=policy | {switch: True})
    bad = tmp_path / "templates/24-ohlc.json"
    run.write_json(bad, dict(run.read_json(bad), selection_review_minutes=120))
    with pytest.raises(ValueError, match="baseline"):
        plans_for(tmp_path)
