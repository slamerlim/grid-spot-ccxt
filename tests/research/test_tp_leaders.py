from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as run
from scripts.run_tp_leaders import configurations
from scripts.tp_leaders_report import ranking
from tests.research.test_research_sweep_gap_policy import START, source
from tests.research.test_sweep_limit_orders import plan_for, trades


def test_leader_variants_keep_all_unselected_parameters() -> None:
    a: dict[str, Any] = dict(
        id="s10-t16-e12-g04+ps-k10-protected-fixed",
        step_pct="5.0",
        tp_pct="8.0",
        exchange_tp_pct="6.0",
        global_tp_pct="2.0",
        grid_depth_pct="60",
        portfolio_selection_v1=dict(score="protected", weight="fixed", top_k=10),
    )
    d: dict[str, Any] = dict(
        a,
        id="s10-t16-e08-g04+ps-k10-protected-fixed-venue-seats",
        exchange_tp_pct="4.0",
        portfolio_selection_v1=dict(
            score="protected", weight="fixed", top_k=10, one_per_venue=True
        ),
    )
    arms = configurations({"A": a, "D": d})
    assert arms["A/15min"] == [a] and arms["D/15min"] == [d]
    tp3, top12 = arms["D/signal"]
    assert {k for k in d if tp3[k] != d[k]} == {"id", "exchange_tp_pct"}
    assert tp3["exchange_tp_pct"] == "3.0"
    assert {k for k in d if top12[k] != d[k]} == {"id", "portfolio_selection_v1"}
    assert top12["portfolio_selection_v1"] == dict(d["portfolio_selection_v1"], top_k=12)
    with pytest.raises(ValueError, match="control"):
        configurations({"A": a, "D": dict(d, grid_depth_pct="50")})


def test_ranking_requires_two_orders_and_prefers_shorter_then_less_concentrated() -> None:
    def case(rp: str, days: str, share: str, coverage: int = 150) -> dict[str, object]:
        return dict(
            money={"pct": rp}, days=days, largest_share=share, possible=150, coverage=coverage
        )

    p = case("10", "3", "50")
    rows = ranking(
        {
            "short": dict(ohlc=p, olhc=p),
            "concentrated": dict(ohlc=p, olhc=case("11", "3", "70")),
            "long": dict(ohlc=case("12", "4", "40"), olhc=p),
            "below": dict(ohlc=case("9.99999", "1", "30"), olhc=case("12", "1", "30")),
            "missing": dict(ohlc=p, olhc=case("12", "1", "30", 149)),
        }
    )
    assert [r["label"] for r in rows if r["meets_goal"]] == ["short", "concentrated", "long"]
    assert Fraction(next(r["gap"] for r in rows if r["label"] == "below")) == Fraction(1, 100000)


def test_fifteen_minute_review_waits_then_requires_strict_crossing(tmp_path: Path) -> None:
    import os

    name = os.environ.get("GRID_SWEEP_TEST_BINARY")
    if not name:
        pytest.skip("set GRID_SWEEP_TEST_BINARY to the offline research executable")
    ticks = [0, 1, 15, 16, 17, 18]
    markets = [
        source(tmp_path / "in", "gate", "A", [100, 100, 93, 98, 98, 99], ticks),
        source(tmp_path / "in", "gate", "B", [100, 106, 107, 107, 107, 107], ticks),
    ]
    work = tmp_path / "run"
    plan = dict(
        plan_for(markets, work, "2", "15"),
        reprice_sell_on_scope_tp_v1=True,
        pending_sell_reprice_minutes_v1=15,
        record_tp_sell_wait_v1=True,
        start_ms=START,
        end_ms=START + 19 * 60_000,
    )
    out = run.engine_run(Path(name), plan, work)
    frame = out["summary"]["configurations"][0]
    sells = [
        (e["timestamp_ms"] - START, Fraction(e["price"]))
        for e in trades(work)
        if e["side"] == "SELL" and e["source_id"] == "gate:A/USDT"
    ]
    assert sells == [(18 * 60_000, Fraction(98))]
    assert frame["aggregate_cycles"]["tp_sell_wait_v1"]["total"]["periodic_replacements"] == 1
