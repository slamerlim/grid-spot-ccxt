"""Two adjacent hourly selections before funding a new protected MR grid."""

import struct
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts.leader_execution_audit import check_execution_settings

from .test_leader_prepost import _result
from .test_market_rule_execution import check_restart
from .test_research_sweep_gap_policy import START, run_failure, source
from .test_research_sweep_gap_policy import engine as engine
from .test_stability_ladder import MINUTE, fills
from .test_sweep_mr_ladder import _plan
from .test_sweep_mr_windows import WIDE, _windows
from .test_sweep_portfolio_selection import feature_file, observation


def _case(root: Path, sigma: int = 30, wick: int = 14) -> dict[str, Any]:
    market = source(
        root / "prices", "gate", "A", [100, 95, 100, 95, 90, 110], [0, 1, 60, 61, 62, 63]
    )
    plan = _plan(
        root,
        [market],
        **dict(WIDE, spacing="narrow"),
        wick_minimum=True,
        wick_days=wick,
        sigma_days=sigma,
        confirm_minutes=15,
        local_tp="step",
        cap_reentry=True,
    )
    cfg = plan["configurations"][0]
    cfg.update(step_pct="3", tp_pct="8", global_tp_pct="3", exchange_tp_pct="5")
    cfg["portfolio_selection_v1"].update(top_k=220, one_per_venue=True, first_buy_confirm_reviews=2)
    plan["selection_features"] = feature_file(
        root / "base.bin", [market], {market["id"]: [observation(0.1)] * 2}
    )
    _windows(root, plan, {}, struct.pack("<dd", 0.2, 0.3) * 24)
    return plan


@pytest.mark.parametrize(("sigma", "wick", "stop"), [(30, 14, 2), (90, 14, 3), (90, 60, 4)])
def test_mr_waits_for_second_review_then_posts_entire_grid(
    engine: Path, tmp_path: Path, sigma: int, wick: int, stop: int
) -> None:
    plan = _case(tmp_path, sigma, wick)
    full = tmp_path / "full"
    row = _result(engine, plan, full)
    assert row["portfolio_selection"]["first_buy_confirm_reviews"] == 2
    # The first dip to 95 cannot fill. After confirmation the whole ladder
    # is available, and closing the basket does not need a third review.
    first, second, sale = fills(full)
    assert [t["timestamp_ms"] for t in (first, second, sale)] == [
        START + m * MINUTE for m in (61, 62, 63)
    ]
    assert [F(first["price"]), F(second["price"])] == [96, F("92.16")]
    assert sale["side"] == "SELL" and F(sale["quantity"]) == 2
    # Before confirmation, after funding and after the first fill.
    check_restart(engine, tmp_path, plan, row, stop)


@pytest.mark.parametrize("mode", ["buy_open_close_only", "sell_open_close_only", "open_close_only"])
def test_mr_execution_stress_keeps_confirmation(engine: Path, tmp_path: Path, mode: str) -> None:
    plan = _case(tmp_path)
    cfg = plan["configurations"][0]
    cfg["mr_v1"][mode] = True
    row = _result(engine, plan, tmp_path / "full")
    check_execution_settings(cfg, row, plan, freshness="last_known_capped")
    assert fills(tmp_path / "full")[0]["timestamp_ms"] == START + 61 * MINUTE
    del row["portfolio_selection"]["first_buy_confirm_reviews"]
    with pytest.raises(ValueError):
        check_execution_settings(cfg, row, plan, freshness="last_known_capped")


def test_mr_pending_grid_withdrawn_after_lost_selection(engine: Path, tmp_path: Path) -> None:
    plan = _case(tmp_path)
    market = source(
        tmp_path / "prices",
        "gate",
        "A",
        [100, 100, 95, 100, 95, 100, 95],
        [0, 60, 120, 180, 181, 240, 241],
    )
    active = observation(0.1)
    plan["sources"] = [market]
    plan["selection_features"] = feature_file(
        tmp_path / "base.bin",
        [market],
        {market["id"]: [active, active, (0, 0, 0, 0, 0, 0, 0), active, active]},
    )
    _windows(tmp_path, plan, {}, struct.pack("<dd", 0.2, 0.3) * 24)
    row = _result(engine, plan, tmp_path / "full")
    (first,) = fills(tmp_path / "full")
    assert first["timestamp_ms"] == START + 241 * MINUTE and F(first["price"]) == 96
    check_restart(engine, tmp_path, plan, row, 3)


def test_mr_confirmation_requires_protected_reentry(engine: Path, tmp_path: Path) -> None:
    plan = _case(tmp_path)
    del plan["configurations"][0]["mr_v1"]["cap_reentry"]
    assert "invalid full grid selection" in run_failure(engine, plan, tmp_path / "full")
