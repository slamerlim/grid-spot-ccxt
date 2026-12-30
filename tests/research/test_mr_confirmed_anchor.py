"""Confirmed floor belongs to the empty grid, not a transient high."""

from fractions import Fraction as F
from pathlib import Path

import pytest

from .test_leader_prepost import _result
from .test_market_rule_execution import check_restart
from .test_research_sweep_gap_policy import engine as engine
from .test_stability_ladder import fills
from .test_sweep_mr import _grid


@pytest.mark.parametrize(("order", "cut"), [("OHLC", 4), ("OLHC", 7)])
def test_raise_to_low_not_last_price_and_resume(
    engine: Path, tmp_path: Path, order: str, cut: int
) -> None:
    # Repricing at 150 would place a BUY at 135. Lowest point over the
    # sustained rise is 110, so only the last 98 may fill, at 99.
    bars = [(100,) * 4, (120,) * 4, (120, 130, 110, 120)] + [(120,) * 4] * 3
    plan = _grid(tmp_path, bars + [(150,) * 4, (105,) * 4, (98,) * 4])
    plan["intraminute_order_v1"] = order
    plan["configurations"][0]["mr_v1"].update(trail_minimum=True, carry_gaps=True)
    row = _result(engine, plan, tmp_path / "full")
    assert [F(t["price"]) for t in fills(tmp_path / "full")] == [99]
    assert row["grid_uplifts_v1"] == {"raised": 1, "first_buy_within_5m": 1}
    check_restart(engine, tmp_path, plan, row, cut)


def test_no_cash_for_confirmed_minimum(engine: Path, tmp_path: Path) -> None:
    plan = _grid(tmp_path, [(p,) * 4 for p in [100] + [120] * 6 + [107, 89]], "250")
    plan["configurations"][0]["mr_v1"]["trail_minimum"] = True
    row = _result(engine, plan, tmp_path / "full")
    assert [F(t["price"]) for t in fills(tmp_path / "full")] == [90]
    assert row["grid_uplifts_v1"]["raised"] == 0
