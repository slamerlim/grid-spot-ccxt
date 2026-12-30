from fractions import Fraction as F

import pytest

from scripts.mr_tp_age import Row, Wait, table
from scripts.results_accounting import DAY


def phase(at: int, delta: int, count: int, tick: str = "1") -> Row:
    return dict(
        kind="portfolio_phase_v1",
        at=at,
        fills=[["gate:A", delta > 0, "1", str(delta)]],
        audit=[["", "", tick, str(count)]],
    )


def signal(at: int, scope: str = "all") -> Row:
    return dict(kind="balance_tp_start_v1", scope=scope, timestamp_ms=at)


def test_first_signal_partial_exit_and_censoring() -> None:
    w = Wait(32 * DAY)
    for event in (
        phase(0, 30, 3),
        signal(DAY, "venue:gate"),
        signal(2 * DAY),
        phase(2 * DAY, -10, 1),
        phase(9 * DAY, -20, 2),
        phase(10 * DAY, 12, 2),
        signal(25 * DAY),
        phase(26 * DAY, -6, 1),
    ):
        w.observe(event)
    row = dict(
        config_id="example",
        period="12-ohlc",
        global_tp_signals=2,
        venue_tp_signals=1,
        tp_wait=dict(
            filled_positions=1,
            open_positions=1,
            filled_cost="36",
            filled_cost_ms=str(176 * DAY),
            open_cost="6",
            open_cost_ms=str(42 * DAY),
        ),
    )
    data = w.finish(row)
    assert F(data["ages"]["1"]["remaining"]) == 26
    assert F(data["ages"]["7"]["remaining"]) == 20
    assert F(data["ages"]["7"]["observed"]) == 30
    assert F(data["ages"]["7"]["censored"]) == 12
    assert F(data["ages"]["30"]["remaining"]) == 0
    assert "20,00 (66,67%)" in table([data])


def test_sell_tick_residue_rejoins_next_buy_and_converted_units() -> None:
    w = Wait(40 * DAY)
    for event in (
        phase(0, 30, 3),
        signal(DAY),
        phase(2 * DAY, -20, 1, "2"),
        signal(3 * DAY),
        phase(4 * DAY, 10, 1),
        dict(kind="token_units_v1", source_id="gate:A", orderable_quantity="4", spent="20"),
        signal(5 * DAY),
        phase(7 * DAY, -20, 4),
    ):
        w.observe(event)
    row = dict(
        config_id="example",
        period="12-ohlc",
        global_tp_signals=3,
        venue_tp_signals=0,
        tp_wait=dict(
            filled_positions=2,
            open_positions=0,
            filled_cost="40",
            filled_cost_ms=str(60 * DAY),
            open_cost="0",
            open_cost_ms="0",
        ),
    )
    data = w.finish(row)
    assert F(data["ages"]["1"]["remaining"]) == 20
    assert F(data["ages"]["7"]["remaining"]) == 0
    with pytest.raises(ValueError, match="mismatch"):
        w.finish(dict(row, global_tp_signals=4))
