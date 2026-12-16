"""Guard the paired TP experiment's panel and its durable replay handoff."""

from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as run
from scripts import run_tp_minute as study
from scripts.run_global_tp_release import ORDERS
from scripts.run_tp_exit_repricing import descriptor


def test_panel_inherits_the_two_controls_and_only_changes_venue_tp() -> None:
    base: dict[str, Any] = dict(
        id="s10-t16-e10-g04+ps-k10-protected-fixed",
        step_pct="5.0",
        tp_pct="8.0",
        exchange_tp_pct="5.0",
        global_tp_pct="2.0",
        grid_depth_pct="60",
        portfolio_selection_v1=dict(score="protected", weight="fixed", top_k=10),
    )
    seated = dict(
        base,
        id=base["id"] + "-venue-seats",
        portfolio_selection_v1=dict(base["portfolio_selection_v1"], one_per_venue=True),
    )
    keys = set()
    for f, control in (("A", base), ("D", seated)):
        configs = study.configurations(f, [base, seated])
        for p, rows in configs.items():
            assert [r["exchange_tp_pct"] for r in rows] == (
                ["4.0", "6.0"] if p.endswith("/signal") else ["4.0", "5.0", "6.0"]
            )
            for r in rows:
                assert dict(r, id=control["id"], exchange_tp_pct="5.0") == control
                for order in ORDERS:
                    keys.add((p, order, r["id"]))
        assert configs[f + "/minute"][1] == control
    assert len(keys) == 20
    with pytest.raises(ValueError, match="control changed"):
        study.configurations("A", [dict(base, global_tp_pct="4.0"), seated])


@pytest.mark.parametrize("policy", ["minute", "signal"])
def test_completed_group_recovers_before_receipt_without_running_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, policy: str
) -> None:
    key = f"A/{policy}/ohlc"
    stage = tmp_path / "runs" / key
    work = stage / ".000000-test"
    engine = work / "engine"
    engine.mkdir(parents=True)
    binary = tmp_path / "binary"
    binary.write_bytes(b"test build")
    ref = tmp_path / "ref.json"
    run.write_json(ref, dict(resume=True, sources=[dict(venue="okx")]))
    source = descriptor(ref)
    cid = "s10-t16-e08-g04"
    configs = [dict(id=cid)]
    meta = dict(
        binary=descriptor(binary),
        references={"A/ohlc": source},
        configs={"A/" + policy: configs},
        records=42,
    )
    run.write_json(tmp_path / "study.json", meta)
    identity = dict(study=run.sha256(tmp_path / "study.json"), scenario=key, first=0, end=1)
    run.write_json(stage / "active.json", dict(identity=identity, workdir=str(work)))
    plan = dict(
        run.read_json(ref),
        configurations=configs,
        resume=False,
        record_tp_sell_wait_v1=True,
        output_dir=str(engine),
    )
    summary: dict[str, Any] = dict(
        record_tp_sell_wait_v1=True, record_tp_signals_v1=True, reprice_sell_on_scope_tp_v1=True
    )
    if policy == "minute":
        plan["pending_sell_reprice_minutes_v1"] = 1
        summary["pending_sell_reprice_minutes_v1"] = 1
    run.write_json(work / "plan.json", plan)
    run.write_json(engine / "summary.json", summary)
    run.write_json(
        work / "execution.json",
        dict(
            command=[str(binary), "research-sweep", str(work / "plan.json")],
            exit_code=0,
            cancelled=False,
            resource_error=None,
            binary_sha256=run.sha256(binary),
            result_dir=str(engine),
            plan_sha256=run.sha256(work / "plan.json"),
            summary_sha256=run.sha256(engine / "summary.json"),
        ),
    )
    frame = dict(
        id=cid,
        trade_hash="a" * 64,
        pair_fingerprint={"rows": 1},
        aggregate_cycles=dict(
            tp_sell_wait_v1={}, monthly_tp_signals_v1=[], month_end_reserves_v1=[[]] * 24
        ),
    )
    monkeypatch.setattr(study, "_verified_results", lambda *a, **kw: iter([frame]))

    def forbid_replay(*a: Any, **kw: Any) -> None:
        pytest.fail("completed group replayed")

    monkeypatch.setattr(run, "engine_run", forbid_replay)
    receipt = study.group(tmp_path, key)
    assert study.group(tmp_path, key) == receipt
    (stage / "results.bin").write_bytes(b"torn")
    with pytest.raises(ValueError, match="output differs"):
        study.group(tmp_path, key)
