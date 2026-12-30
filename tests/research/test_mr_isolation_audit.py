"""Independent checks on the two clocks in the MR isolation replay."""

from fractions import Fraction as F
from pathlib import Path

import pytest

from scripts import research_sweep as runner
from scripts.leader_execution_audit import check_execution_settings
from scripts.research_sweep_binary import engine_results
from scripts.results_viewer_jobs import _raw_frames
from scripts.run_equity_tp import check_signal

from .test_leader_prepost import _job
from .test_research_sweep_gap_policy import engine as engine
from .test_sweep_equity_tp import _fund


@pytest.mark.parametrize("scope", [0, 1])
def test_trigger_phase_is_independent_of_fill_clock(scope: int) -> None:
    cfg = dict(global_tp_pct="5", exchange_tp_pct="5")
    event = dict(
        scope_index=scope,
        equity_before="100",
        equity_at_signal="105",
        venue_equity_at_signal=["105", *(["0"] * 6)],
    )
    refs = [F(100)] * 8
    for phase in (0, 1000, 2000, 3000):
        check_signal(
            dict(event, timestamp_ms=phase),
            dict(cfg, mr_v1=dict(lower_entry=True, open_close_only=True)),
            refs.copy(),
        )
    close = dict(cfg, mr_v1=dict(lower_entry=True, tp_close_only=True))
    check_signal(dict(event, timestamp_ms=3000), close, refs.copy())
    for phase in (0, 1000, 2000, 3001):
        with pytest.raises(ValueError, match="confirmation interval"):
            check_signal(dict(event, timestamp_ms=phase), close, refs.copy())
    delayed = dict(cfg, mr_v1=dict(confirm_minutes=15, carry_gaps=True))
    timed = dict(event, confirmation_start_ms=1000, target_pct="5")
    check_signal(dict(timed, timestamp_ms=901_000), delayed, refs.copy())
    for when in (900_000, 901_001):
        with pytest.raises(ValueError, match="confirmation interval"):
            check_signal(dict(timed, timestamp_ms=when), delayed, refs.copy())
    with pytest.raises(ValueError, match="signal fields"):
        check_signal(dict(timed, timestamp_ms=903_000), close, refs.copy())


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
def test_open_close_audit_rejects_false_evidence(
    engine: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    pytest.importorskip("numpy")
    from scripts import mr_wicks

    plan = _job(tmp_path, [(100,) * 4, (89, 115, 80, 89), (95, 110, 88, 109)])
    plan["intraminute_order_v1"] = order
    cfg = _fund(plan)
    cfg.update(
        venue_funding_v1={"gate": "10000"},
        mr_v1=dict(
            lower_entry=True,
            trail_minutes=5,
            carry_gaps=True,
            wick_minimum=True,
            tp_close_only=True,
            open_close_only=True,
        ),
    )
    folder = tmp_path / "full"
    summary = runner.engine_run(engine, plan, folder)["summary"]
    (frame,) = engine_results(folder / "engine", summary)
    assert "wick_minimum" not in frame["mr_v1"]
    check_execution_settings(cfg, frame, plan, freshness="last_known_capped")
    historical = dict(frame, mr_v1=dict(frame["mr_v1"], wick_minimum=True))
    check_execution_settings(cfg, historical, plan, freshness="last_known_capped")
    wrong = dict(cfg, mr_v1=dict(cfg["mr_v1"], wick_minimum=False))
    with pytest.raises(ValueError, match="mr_v1"):
        check_execution_settings(wrong, historical, plan, freshness="last_known_capped")
    for flag in ("tp_close_only", "open_close_only"):
        altered = dict(frame, mr_v1=dict(frame["mr_v1"], **{flag: False}))
        with pytest.raises(ValueError, match="mr_v1"):
            check_execution_settings(cfg, altered, plan, freshness="last_known_capped")
    report = mr_wicks.audit_wicks(folder, plan, summary)[cfg["id"]]
    assert report["local_sells"] == 1 and report["high_sells"] == 0

    frames = [
        e for e in _raw_frames(folder / "engine/series.bin") if e["kind"] == "portfolio_phase_v1"
    ]
    assert [e["at"] % 60_000 for e in frames] == [0, 3000]
    monkeypatch.setattr(mr_wicks, "_raw_frames", lambda _: iter(frames))
    for event in frames:
        at = event["at"]
        for offset in (1000, 2000, 3001):
            event["at"] = at - at % 60_000 + offset
            with pytest.raises(ValueError, match="fill phase"):
                mr_wicks.audit_wicks(folder, plan, summary)
        event["at"] = at
        order_price = event["fills"][0][2]
        audit = event["audit"][0]
        mark = audit[1]
        audit[1] = str(F(order_price) * F(audit[2]))
        with pytest.raises(ValueError, match="uncrossed"):
            mr_wicks.audit_wicks(folder, plan, summary)
        audit[1] = mark
