"""Invented candles exercise every member of the new packet and its Python audits."""

import struct
from fractions import Fraction as F
from pathlib import Path

from scripts import mr_paired
from scripts import research_sweep as run
from scripts.leader_execution_audit import check_execution_settings
from scripts.research_sweep_binary import engine_results
from scripts.run_equity_tp import check_signal
from scripts.stability_metrics import _scientific_hash

from .test_leader_prepost import _result
from .test_market_rule_execution import check_restart
from .test_research_sweep_gap_policy import engine as engine
from .test_research_sweep_gap_policy import source
from .test_sweep_equity_tp import _signals
from .test_sweep_mr_ladder import _plan
from .test_sweep_mr_windows import WIDE, _windows
from .test_sweep_portfolio_selection import feature_file, observation


def test_mixed_rank_step_and_tp_windows(engine: Path, tmp_path: Path) -> None:
    markets = [source(tmp_path / "prices", "gate", f"M{i:03}", [100]) for i in range(257)]
    plan = _plan(tmp_path, markets, **WIDE)
    cfg = plan["configurations"][0]
    cfg["portfolio_selection_v1"]["top_k"] = 2
    cfg.update(tp_pct="8", exchange_tp_pct="5", global_tp_pct="3")
    # M000 always wins despite the penalty. The second seat switches between
    # M001 and M002. Bit 0 (seven days) must not penalize M002 at 30 days.
    values = [4.0, 1.0, 0.8] + [0.1] * 254
    features = {m["id"]: [observation(s, pairs=8)] for m, s in zip(markets, values, strict=True)}
    plan.update(
        configurations=[c for p in ("A", "E") for c in mr_paired.variants(cfg, p)],
        wide_control_risk_v1=True,
        block_bytes=256 * 1024,
        threads=3,
        selection_features=feature_file(tmp_path / "features.bin", markets, features),
    )
    bits = {markets[i]["id"]: bytes([flag]) for i, flag in enumerate([4, 4, 1])}
    _windows(tmp_path, plan, bits, struct.pack("<dd", 0.2, 0.3) * (24 * len(markets)))
    reports = []
    for optimized in (True, False):
        folder = tmp_path / ("shared" if optimized else "direct")
        plan.update(selection_optimizations=optimized, output_dir=str(folder / "engine"))
        summary = run.engine_run(engine, plan, folder)["summary"]
        assert summary["plan_sha256"] == _scientific_hash(plan)
        rows = list(engine_results(folder / "engine", summary))
        reports.append([row["portfolio_selection"] for row in rows])
        for config, row in zip(plan["configurations"], rows, strict=True):
            check_execution_settings(config, row, plan, freshness="last_known_capped")
            _, profile, arm = config["id"].split("-")
            top = 4 if profile == "A" else 8
            step = top if arm in ("both", "widen") else 3
            second = 1 if arm in ("none", "widen") else 2
            actual = {
                r["source_id"]: F(r["cycle_step_pct"])
                for r in row["portfolio_selection"]["end_selected"]
            }
            assert actual == {
                markets[0]["id"]: step,
                markets[second]["id"]: step if second == 1 else 3,
            }
    assert reports[0] == reports[1]


def test_venue_mean_uses_grid_step_through_restart(engine: Path, tmp_path: Path) -> None:
    m = source(tmp_path / "prices", "gate", "A", [100, 39, 68, 68, 68, 69])
    plan = _plan(tmp_path, [m], **WIDE, confirm_minutes=2)
    cfg = mr_paired.variants(plan["configurations"][0], "A")[-1]
    cfg.update(venue_funding_v1={"gate": "1600"}, global_tp_pct="15", tp_pct="8")
    plan["configurations"] = [cfg]
    plan["selection_features"] = feature_file(
        tmp_path / "past.bin", [m], {m["id"]: [observation(0.4)]}
    )
    _windows(tmp_path, plan, {}, bytes(24 * 16))
    row = _result(engine, plan, tmp_path / "full")
    (signal,) = _signals(tmp_path)
    assert signal["scope_index"] == 1 and F(signal["target_pct"]) == 4
    check_signal(signal, cfg, [F(1600)] * 2)
    check_restart(engine, tmp_path, plan, row, 3)
