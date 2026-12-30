"""Separate a market's rank and its next funded BUY step."""

import struct
from fractions import Fraction
from pathlib import Path

import pytest

from scripts import mr_defense, mr_eqb, mr_eqb_report
from scripts import research_sweep as run
from scripts.equity_variants import PERIODS
from scripts.leader_execution_audit import check_execution_settings
from scripts.mr_study import Row
from scripts.research_sweep_binary import engine_results
from scripts.run_stability import _feature_memory

from .test_mr_defense import template
from .test_research_sweep_gap_policy import engine as engine
from .test_research_sweep_gap_policy import source
from .test_sweep_mr_ladder import _plan
from .test_sweep_mr_spacing import TRAIL
from .test_sweep_mr_windows import _windows
from .test_sweep_portfolio_selection import feature_file, observation


def test_matched_eqb_groups() -> None:
    control = template()
    d08 = mr_defense.variants(control)[7]
    usdt, eqb = (mr_eqb.variants(control, name) for name in mr_eqb.GROUPS)
    for a, b in zip(usdt, eqb, strict=True):
        assert a == dict(b, id=a["id"])
        assert dict(a, id=d08["id"], mr_v1=d08["mr_v1"]) == d08
    assert dict(usdt[1], id=d08["id"]) == d08
    assert len({a["id"] for a in usdt + eqb}) == 8


def test_report_matches_each_price_order_before_computing_differences() -> None:
    sample = mr_eqb_report.metrics(
        dict(
            wicks=dict(wick_buys=5, wick_reversals=2, wick_profit="1", local_profit="8"),
            buy_count=20,
            cycle_step_counts={"3": 6, "4": 2},
            monthly_equity_pct="4",
            monthly_realized_pnl_pct_of_initial_capital="-2",
            monthly_realized_profit_pct_of_initial_capital="9",
            dd=Fraction(1, 2),
            variance=Fraction(9),
            holding_days="1/2",
            spent_peak="200",
            venues={"example": dict(available_months=9, active_months=8)},
        )
    )
    assert (sample["buy"], sample["reversals"], sample["sell"]) == (25, 10, 12.5)
    assert (sample["pnl"], sample["rp"], sample["hold"], sample["missed"]) == (-2, 9, 12, 1)
    cases: Row = {
        f"P12-F-{group}-{arm}": {
            p: dict(sample, growth=i if group == "usdt" else 3 - i) for i, p in enumerate(PERIODS)
        }
        for group in mr_eqb.GROUPS
        for arm in mr_eqb.ARMS
    }
    changes = mr_eqb_report.comparisons(cases)
    assert len(changes) == 12
    assert [changes["usdt-both → eqb-both"][p]["growth"] for p in PERIODS] == [3, 1, -1, -3]
    assert "-3.00 … +3.00" in mr_eqb_report.render(cases, changes)


def test_memory_reserves_each_distinct_listing_graph(tmp_path: Path) -> None:
    plans = {}
    for group in mr_eqb.GROUPS:
        path = tmp_path / group
        path.write_bytes(b"12345678")
        parts = [dict(path=str(path), sha256=run.sha256(path))]
        plan: Row = dict(selection_features=dict(parts=parts))
        if group == "eqb":
            plan["all_quote_listings_v1"] = True
        plans[group] = plan
    memory = _feature_memory(plans)
    assert memory.reserved == 2 * memory.shared_readonly == 16
    del plans["eqb"]["all_quote_listings_v1"]
    with pytest.raises(ValueError, match="mismatched shared features"):
        _feature_memory(plans)


def test_w60_penalty_and_widening_are_independent(tmp_path: Path, engine: Path) -> None:
    markets = [source(tmp_path / "prices", "gate", f"M{i:03}", [100]) for i in range(257)]
    plan = _plan(tmp_path, markets)
    cfg = plan["configurations"][0]
    cfg.update(template(), step_pct="3", tp_pct="8", exchange_tp_pct="5", global_tp_pct="3")
    cfg["mr_v1"].update(TRAIL, wick_minimum=True, confirm_minutes=15)
    cfg["portfolio_selection_v1"]["top_k"] = 2
    # A always wins, B loses to C only on a ranking penalty. Only A and B
    # are flagged over sixty days. C's 30-day flag must not affect the step.
    values = [4.0, 1.0, 0.8] + [0.1] * 254
    inputs = {m["id"]: [observation(v, pairs=2)] for m, v in zip(markets, values, strict=True)}
    plan.update(
        configurations=mr_eqb.variants(cfg, "usdt"),
        wide_control_risk_v1=True,
        block_bytes=256 * 1024,
        threads=4,
        selection_features=feature_file(tmp_path / "features.bin", markets, inputs),
    )
    flags = {markets[i]["id"]: bytes([flag]) for i, flag in enumerate((8, 8, 4))}
    _windows(tmp_path, plan, flags, b"".join(struct.pack("<dd", v, v) * 24 for v in values))
    for fast in (True, False):
        folder = tmp_path / str(fast)
        plan.update(selection_optimizations=fast, output_dir=str(folder / "engine"))
        summary = run.engine_run(engine, plan, folder)["summary"]
        frames = engine_results(folder / "engine", summary)
        for cfg, frame in zip(plan["configurations"], frames, strict=True):
            check_execution_settings(cfg, frame, plan, freshness="last_known_capped")
            arm = cfg["id"].split("-")[-1]
            second = 2 if arm in ("rank", "both") else 1
            step = 4 if arm in ("widen", "both") else 3
            assert {
                r["source_id"]: Fraction(r["cycle_step_pct"])
                for r in frame["portfolio_selection"]["end_selected"]
            } == {markets[0]["id"]: step, markets[second]["id"]: step if second == 1 else 3}
