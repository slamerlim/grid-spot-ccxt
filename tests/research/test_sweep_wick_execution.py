"""A strict crossing fills every resting level. No invented trades in gaps."""

from fractions import Fraction as F
from pathlib import Path

import pytest

from .test_leader_prepost import _job, _result
from .test_market_rule_execution import check_restart
from .test_research_sweep_gap_policy import START, source
from .test_research_sweep_gap_policy import engine as engine
from .test_stability_ladder import MINUTE, fills
from .test_sweep_equity_tp import _fund, _signals
from .test_sweep_mr import _grid
from .test_sweep_portfolio_selection import feature_file, observation


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
@pytest.mark.parametrize("close", [91, 90, 85, 81, 60])
@pytest.mark.parametrize("legacy", [None, False, True])
def test_all_preposted_buys_fill_at_first_crossing(
    engine: Path, tmp_path: Path, order: str, close: int, legacy: bool | None
) -> None:
    plan = _grid(tmp_path, [(100,) * 4, (91, 91, 60, close), (60,) * 4])
    policy = plan["configurations"][0]["mr_v1"]
    policy["carry_gaps"] = True
    if legacy is not None:
        policy["wick_minimum"] = legacy
    plan["intraminute_order_v1"] = order
    row = _result(engine, plan, tmp_path / "full")
    assert "wick_minimum" not in row["mr_v1"]
    buys = [t for t in fills(tmp_path / "full") if t["side"] == "BUY"]
    assert [F(t["price"]) for t in buys] == [90, 81, F("72.9")]
    assert [F(t["quantity"]) for t in buys] == [1, 1, 1]
    assert all(t["timestamp_ms"] == START + MINUTE + order.index("L") * 1000 for t in buys)
    check_restart(engine, tmp_path, plan, row, 2)


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
def test_touch_is_not_a_buy(engine: Path, tmp_path: Path, order: str) -> None:
    plan = _grid(tmp_path, [(100,) * 4, (100, 100, 90, 100)])
    plan["intraminute_order_v1"] = order
    plan["configurations"][0]["mr_v1"]["wick_minimum"] = True
    _result(engine, plan, tmp_path / "full")
    assert not fills(tmp_path / "full")


@pytest.mark.parametrize("continuous_market", [False, True])
@pytest.mark.parametrize("global_exit", [False, True])
def test_clock_carries_last_value_but_cannot_fill_in_gap(
    engine: Path, tmp_path: Path, continuous_market: bool, global_exit: bool
) -> None:
    plan = _job(tmp_path, [(100,) * 4] * 20)
    a = source(tmp_path / "sparse", "gate", "A", [100, 110, 110, 111], [0, 1, 18, 19])
    plan["sources"] = [a]
    if continuous_market:
        plan["sources"].append(source(tmp_path / "data", "gate", "B", [100] * 20))
    plan["selection_features"] = feature_file(
        tmp_path / "sparse.features",
        plan["sources"],
        {s["id"]: [observation(0.3)] for s in plan["sources"]},
    )
    _fund(plan).update(
        global_tp_pct="2" if global_exit else "10",
        mr_v1={"confirm_minutes": 15, "carry_gaps": True, "wick_minimum": True},
    )
    row = _result(engine, plan, tmp_path / "full")
    (signal,) = _signals(tmp_path)
    assert signal["scope_index"] == (0 if global_exit else 1)
    assert signal["confirmation_start_ms"] == START + MINUTE
    assert signal["timestamp_ms"] == START + (16 if continuous_market else 18) * MINUTE
    (sale,) = [t for t in fills(tmp_path / "full") if t["side"] == "SELL"]
    assert sale["timestamp_ms"] == START + 19 * MINUTE
    check_restart(engine, tmp_path, plan, row, 2)


@pytest.mark.parametrize(("last", "expected"), [(120, [108]), (100, [])])
def test_gap_keeps_trail_timer_only_while_condition_holds(
    engine: Path, tmp_path: Path, last: int, expected: list[int]
) -> None:
    plan = _grid(tmp_path, [(100,) * 4] * 8)
    market = source(tmp_path / "sparse", "gate", "A", [100, 120, last, 107], [0, 1, 6, 7])
    plan["sources"] = [market]
    plan["selection_features"] = feature_file(
        tmp_path / "sparse.features", [market], {market["id"]: [observation(0.3)]}
    )
    plan["configurations"][0]["mr_v1"].update(wick_minimum=True, carry_gaps=True)
    row = _result(engine, plan, tmp_path / "full")
    assert [F(t["price"]) for t in fills(tmp_path / "full")] == expected
    check_restart(engine, tmp_path, plan, row, 2)
