"""Only the first observation of a new UTC minute can move a pending TP LIMIT."""

import hashlib
import struct
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as run
from tests.research.test_research_sweep_gap_policy import START, run_failure, source
from tests.research.test_sweep_limit_orders import plan_for, trades
from tests.research.test_tp_fast_replay import engine as engine
from tests.research.test_tp_fast_replay import recover


def market_bars(root: Path, *bars: tuple[float, float, float, float]) -> dict[str, Any]:
    market = source(root / "in", "bingx", "A", [100, *(bar[0] for bar in bars)])
    path = Path(market["path"])
    raw = bytearray(path.read_bytes())
    for minute, bar in enumerate(bars, 1):
        struct.pack_into("<ffff", raw, 24 * minute + 8, *bar)
    path.write_bytes(raw)
    market["sha256"] = hashlib.sha256(raw).hexdigest()
    return market


def minute_plan(markets: list[dict[str, Any]], root: Path, global_tp: str = "15") -> dict[str, Any]:
    return dict(
        plan_for(markets, root / "full", "2", global_tp),
        release_closed_pairs_on_global_tp_v1=True,
        release_closed_pairs_on_venue_tp_v1=True,
        reprice_sell_on_scope_tp_v1=True,
        reprice_sell_on_new_minute_v1=True,
        record_exit_episodes_v1=True,
        record_tp_sell_wait_v1=True,
    )


@pytest.mark.parametrize(("order", "trigger", "fill"), [("OHLC", 63, 121), ("OLHC", 62, 122)])
@pytest.mark.parametrize(("global_tp", "scope"), [("15", "venue"), ("2", "global")])
def test_tp_late_in_candle_reprices_at_next_open_and_recovers(
    tmp_path: Path, engine: Path, order: str, trigger: int, fill: int, global_tp: str, scope: str
) -> None:
    # Cost 100 + 90. The trigger occurs at C in OHLC or H in OLHC.
    # The next O of 97 is less than 60 seconds later. Only the later H crosses 97.
    # In OLHC the intervening L of 95 must not reprice it again.
    market = market_bars(tmp_path, (100, 100, 89, 98), (97, 97.5, 95, 96))
    plan = dict(minute_plan([market], tmp_path, global_tp), intraminute_order_v1=order)
    summary = run.engine_run(engine, plan, tmp_path / "full")["summary"]
    assert summary["reprice_sell_on_new_minute_v1"] is True
    frame = summary["configurations"][0]
    (sale,) = [e for e in trades(tmp_path / "full") if e["side"] == "SELL"]
    assert (sale["exit_scope"], F(sale["price"]), sale["timestamp_ms"] - START) == (
        scope,
        F(97),
        fill * 1000,
    )
    cycles = frame["aggregate_cycles"]
    (episode,) = cycles["tp_exit_episodes_v1"]
    assert episode["start_ms"] == START + trigger * 1000
    assert episode["last_fill_ms"] == sale["timestamp_ms"] and episode["remaining"] == 0
    assert cycles["tp_sell_wait_v1"]["total"]["periodic_replacements"] == 1
    recover(engine, tmp_path, plan, frame, 2)


def test_same_close_and_open_still_review_once_per_minute(tmp_path: Path, engine: Path) -> None:
    # Resting 103 survives L=95 and C=96. O=96 in the next bar must review it
    # even though the price did not change since the preceding close.
    market = market_bars(tmp_path, (103, 103, 95, 96), (96, 97, 96, 97))
    run.engine_run(engine, minute_plan([market], tmp_path), tmp_path / "full")
    (sale,) = [e for e in trades(tmp_path / "full") if e["side"] == "SELL"]
    assert (F(sale["price"]), sale["timestamp_ms"]) == (F(96), START + 121_000)


@pytest.mark.parametrize(
    ("prices", "minimum", "limit", "replacements"),
    [
        ([101], "0", 100, 0),  # The old LIMIT sees the new open first.
        ([98, 95, 94, 95], "0", 94, 3),
        ([98.125, 98.5, 99, 99.25], "0", 99, 1),
        ([98, 97, 100, 101], "100", 100, 0),
    ],
)
def test_fresh_quotes_after_gap_obey_tick_minimum_and_old_limit(
    tmp_path: Path, engine: Path, prices: list[float], minimum: str, limit: int, replacements: int
) -> None:
    times = [0, 1, *range(7, 7 + len(prices))]
    a = source(tmp_path / "in", "bingx", "A", [100, 100, *prices], times)
    a["rules"].update(price_tick="1", min_cost=minimum)
    b = source(tmp_path / "in", "bingx", "B", [100, 106, 107])
    frame = run.engine_run(engine, minute_plan([a, b], tmp_path), tmp_path / "full")["summary"][
        "configurations"
    ][0]
    (sale,) = [
        e for e in trades(tmp_path / "full") if e["side"] == "SELL" and e["source_id"] == a["id"]
    ]
    assert (F(sale["price"]), sale["timestamp_ms"]) == (F(limit), START + times[-1] * 60_000)
    stats = frame["aggregate_cycles"]["tp_sell_wait_v1"]["total"]
    assert stats["periodic_replacements"] == replacements
    assert stats["filled_positions"] == 2 and not stats["open_positions"]


@pytest.mark.parametrize(
    "changes",
    [
        {"reprice_sell_on_scope_tp_v1": False},
        {"pending_sell_reprice_minutes_v1": 1},
        {"hourly_pending_sell_reprice_v1": True},
        {"review_pending_sell_once_after_hour_v1": True},
        {"review_pending_sell_once_after_day_v1": True},
        {"reprice_on_each_observation_v1": True},
    ],
)
def test_new_minute_review_is_exclusive(
    tmp_path: Path, engine: Path, changes: dict[str, Any]
) -> None:
    plan = minute_plan([source(tmp_path / "in", "gate", "A", [100, 100])], tmp_path)
    plan.update(changes)
    assert "exclusive" in run_failure(engine, plan, tmp_path / "bad").lower()
