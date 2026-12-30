"""Corporate actions only change inventory units. Market moves remain executable."""

from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as run
from tests.research.test_independent_minute_tp import MIN, independent
from tests.research.test_research_sweep_gap_policy import START, run_failure, source
from tests.research.test_single_daily import single_plan
from tests.research.test_sweep_limit_orders import trades
from tests.research.test_sweep_portfolio_selection import feature_file, observation
from tests.research.test_tp_fast_replay import engine as engine
from tests.research.test_tp_fast_replay import recover


def event(
    market: dict[str, Any], before: int = 1, after: int = 3, old: int = 1000, new: int = 1
) -> dict[str, Any]:
    return dict(
        id=market["id"],
        sha256=market["sha256"],
        before_ms=START + before * MIN,
        at_ms=START + after * MIN,
        suspension_ms=START + (before + 1) * MIN,
        old_units=old,
        new_units=new,
        url="https://www.gate.com/announcements/article/48913",
    )


def pump(root: Path, final: float = 1.11957) -> dict[str, Any]:
    # Exercise conversions on an invented, tradable spot product.
    a = source(root / "raw", "gate", "SPLIT", [0.001139, 0.0011313, 1.1167, final], [0, 1, 3, 4])
    a["rules"].update(price_tick="0.00001", amount_tick="0.01", min_amount="0.01", min_cost="3")
    return a


@pytest.mark.parametrize("blocks", [1, 2, 3, 4])
def test_split_cancels_old_orders_and_keeps_dust(engine: Path, tmp_path: Path, blocks: int) -> None:
    a = pump(tmp_path)
    b = source(tmp_path / "raw", "gate", "B", [100, 100, 100, 100, 100])
    p = dict(independent(tmp_path, [a, b]), token_units_v1=[event(a)])
    frame = run.engine_run(engine, p, tmp_path / "full")["summary"]["configurations"][0]
    (action,) = frame["token_units_v1"][a["id"]]["adjustments"]
    assert F(action["before"]) == F("2631.58")
    assert F(action["after"]) == F("2.63158")
    assert F(action["orderable_quantity"]) == F("2.63")
    assert F(action["residue"]) == F(".00158")
    assert F(action["residue_spent"]) == F(".00158") * F("1.14")
    assert F(action["spent"]) == F("3.0000012")
    assert [t["side"] for t in trades(tmp_path / "full")] == ["BUY", "BUY"]
    assert F(frame["total"]["spent"]) == F("103.0000012")
    recover(engine, tmp_path, p, frame, blocks)


def test_pending_exit_obeys_minimum_and_never_sells_residue(engine: Path, tmp_path: Path) -> None:
    a = pump(tmp_path, 1.15)
    b = source(tmp_path / "raw", "gate", "B", [100, 103, 104, 104, 104])
    p = dict(independent(tmp_path, [a, b]), token_units_v1=[event(a)])
    frame = run.engine_run(engine, p, tmp_path / "full")["summary"]["configurations"][0]
    sales = [t for t in trades(tmp_path / "full") if t["side"] == "SELL"]
    sell = sales[-1]
    assert F(sell["quantity"]) == F("2.63")
    assert F(sell["price"]) == F("1.14069") and F(sell["cost"]) >= 3
    assert sell["timestamp_ms"] == START + 4 * MIN
    assert F(frame["token_units_v1"][a["id"]]["residue_spent"]) == F(".0018012")
    recover(engine, tmp_path, p, frame, 3)


def test_preserve_genuine_price_movement_and_forward_split(engine: Path, tmp_path: Path) -> None:
    a = source(tmp_path / "raw", "gate", "TEST", [240, 240, 1, 1.05, 1.06], [0, 1, 3, 4, 5])
    p = dict(independent(tmp_path, [a]), token_units_v1=[event(a, old=1, new=240)])
    frame = run.engine_run(engine, p, tmp_path / "full")["summary"]["configurations"][0]
    buy, sell = trades(tmp_path / "full")[:2]
    assert (F(buy["quantity"]), F(sell["quantity"])) == (1, 240)
    assert sell["timestamp_ms"] == START + 5 * MIN
    assert F(sell["cost"]) == 252
    recover(engine, tmp_path, p, frame, 3)


@pytest.mark.parametrize("key", ["duplicate", "sha256", "before_ms", "at_ms", "old_units"])
def test_reject_bad_calendar(engine: Path, tmp_path: Path, key: str) -> None:
    a = pump(tmp_path)
    change = event(a)
    if key != "duplicate":
        change[key] = {
            "sha256": "0" * 64,
            "before_ms": START,
            "at_ms": START + 2 * MIN,
            "old_units": 0,
        }[key]
    p = dict(independent(tmp_path, [a]), token_units_v1=[change] * (2 if key == "duplicate" else 1))
    run_failure(engine, p, tmp_path / "full")


@pytest.mark.parametrize("pending", [True, False])
def test_tiny_position_survives_with_no_executable_sell(
    engine: Path, tmp_path: Path, pending: bool
) -> None:
    a = source(tmp_path / "raw", "gate", "A", [1, 1, 1000, 1100, 1200], [0, 1, 3, 4, 5])
    b = source(tmp_path / "raw", "gate", "B", [100, 103 if pending else 100, 100, 100, 100, 100])
    p = dict(independent(tmp_path, [a, b]), token_units_v1=[event(a)])
    frame = run.engine_run(engine, p, tmp_path / "full")["summary"]["configurations"][0]
    assert F(frame["token_units_v1"][a["id"]]["residue"]) == F(".001")
    assert F(frame["token_units_v1"][a["id"]]["residue_spent"]) == 1
    assert F(frame["balances"]["total"]["base_cost_free"]) == F("1.2")
    assert [t["side"] for t in trades(tmp_path / "full") if t["source_id"] == a["id"]] == ["BUY"]
    recover(engine, tmp_path, p, frame, 4)


def test_double_conversion_and_fees(engine: Path, tmp_path: Path) -> None:
    a = source(tmp_path / "raw", "gate", "A", [10, 10, 100, 100, 10, 10, 11], [0, 1, 3, 4, 6, 7, 8])
    a["rules"].update(min_cost="30")
    p = dict(independent(tmp_path, [a]), token_units_v1=[event(a, old=10), event(a, 4, 6, 1, 10)])
    frame = run.engine_run(engine, p, tmp_path / "full")["summary"]["configurations"][0]
    report = frame["token_units_v1"][a["id"]]
    assert [F(e["after"]) for e in report["adjustments"]] == [F(".3"), 3]
    assert F(report["residue"]) == 0
    assert F(frame["total"]["fees"]) == F("0.06")
    assert F(frame["total"]["realized_gross"]) == 0
    recover(engine, tmp_path, p, frame, 4)


def test_pure_price_spike_keeps_original_trades(engine: Path, tmp_path: Path) -> None:
    a = pump(tmp_path)
    p = independent(tmp_path, [a])
    run.engine_run(engine, p, tmp_path / "full")
    _, sale = trades(tmp_path / "full")[:2]
    assert sale["side"] == "SELL" and F(sale["quantity"]) == F("2631.58")
    assert sale["timestamp_ms"] == START + 3 * MIN


def test_move_during_suspension_cannot_execute(engine: Path, tmp_path: Path) -> None:
    a = source(tmp_path / "raw", "gate", "A", [100, 99, 200, 101, 1020, 1030, 1040, 1050])
    a["rules"]["min_cost"] = "1000"
    p = dict(
        independent(tmp_path, [a]),
        token_units_v1=[dict(event(a, 3, 4, 10), suspension_ms=START + 2 * MIN)],
    )
    frame = run.engine_run(engine, p, tmp_path / "full")["summary"]["configurations"][0]
    assert all(
        not (START + 2 * MIN <= t["timestamp_ms"] <= START + 4 * MIN)
        for t in trades(tmp_path / "full")
    )
    recover(engine, tmp_path, p, frame, 3)


def test_converted_preposted_grid_is_still_funded(engine: Path, tmp_path: Path) -> None:
    # Whole lots at the new denomination cost more per level. Reposting every
    # possible level would exceed the budget of the original 5% ladder.
    a = source(tmp_path / "in", "gate", "A", [1, 1, 100, 100, 100], [0, 1, 3, 4, 5])
    a["rules"].update(min_cost="300")
    calendar = [event(a, old=100)]
    features = feature_file(
        tmp_path / "features.bin", [a], {a["id"]: [observation(0.3, anchor=1)]}, calendar=calendar
    )
    plan = dict(single_plan(tmp_path, a, features), token_units_v1=calendar)
    plan["configurations"][0]["prepost_full_grid_v1"] = True
    frame = run.engine_run(engine, plan, tmp_path / "full")["summary"]["configurations"][0]
    assert F(frame["balances"]["total"]["spent"]) == 300
    reserve = F(frame["balances"]["total"]["quote_used"])
    assert reserve == F("5080.87")
    assert F(frame["token_units_v1"][a["id"]]["adjustments"][0]["after"]) == 3
    recover(engine, tmp_path, plan, frame, 4)
    state = run.read_json(tmp_path / "stop/engine/checkpoint.latest.json")["configurations"][0]
    budget = F(state["selection"]["rows"][0][5])
    # The unspent part no longer funds even one additional minimum order.
    assert 0 <= budget - (300 + reserve) * F("1.002") < 300
