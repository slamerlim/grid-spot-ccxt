"""Only positions eligible for a new scope SELL may trigger independent TP."""

from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as run
from tests.research.test_independent_minute_tp import FLAG, MIN, independent
from tests.research.test_research_sweep_gap_policy import START, run_failure, source
from tests.research.test_sweep_daily import _bars
from tests.research.test_sweep_limit_orders import trades
from tests.research.test_tp_fast_replay import engine as engine
from tests.research.test_tp_fast_replay import recover

Row = dict[str, Any]


def _portfolio(root: Path, markets: list[Row], target: str = "2") -> Row:
    plan = independent(root, markets, target)
    plan["configurations"][0]["tp_freshness_v1"] = "portfolio"
    return plan


def _frame(engine: Path, root: Path, plan: Row) -> Row:
    frame: Row = run.engine_run(engine, plan, root / "full")["summary"]["configurations"][0]
    return frame


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
@pytest.mark.parametrize("venue_tp,expected", [("15", "total"), ("2", "bingx")])
def test_global_exit_checks_current_basket_after_both_fees(
    tmp_path: Path, engine: Path, order: str, venue_tp: str, expected: str
) -> None:
    # A realizes 14.57, enough to trigger the old global exit with B at 99.
    # B alone still loses at 100.40 after fees, then covers cost at 100.41.
    a = source(tmp_path / "in", "bingx", "A", [100, 116, 116, 116, 116])
    b = source(tmp_path / "in", "bingx", "B", [100, 99, 100.40, 100.41, 101])
    plan = dict(_portfolio(tmp_path, [a, b]), intraminute_order_v1=order)
    plan["configurations"][0].update(global_exit_net_check_v1=True, exchange_tp_pct=venue_tp)
    frame = _frame(engine, tmp_path, plan)
    assert frame["global_exit_net_check_v1"] is True
    first = frame["aggregate_cycles"]["tp_exit_episodes_v1"][0]
    assert (first["scope"], first["start_ms"]) == (
        expected,
        START + (3 if expected == "total" else 1) * MIN,
    )
    recover(engine, tmp_path, plan, frame, 2)


def test_global_exit_allows_offsetting_loss_and_excludes_old_pending_sell(
    tmp_path: Path, engine: Path
) -> None:
    # Both A (-1) and B (+6) enter the first global exit together. A remains
    # outstanding and unquoted while B reaches the next target by itself.
    a = source(tmp_path / "in", "bingx", "A", [100, 99])
    b = source(tmp_path / "in", "bingx", "B", [100, 106, 107, 109.5, 110, 111])
    plan = _portfolio(tmp_path, [a, b])
    plan["configurations"][0]["global_exit_net_check_v1"] = True
    frame = _frame(engine, tmp_path, plan)
    episodes = frame["aggregate_cycles"]["tp_exit_episodes_v1"]
    assert [(s["scope"], s["start_ms"], s["original"]) for s in episodes] == [
        ("total", START + MIN, 2),
        ("total", START + 4 * MIN, 1),
    ]
    assert F(episodes[0]["remaining_spent"]) == 100
    recover(engine, tmp_path, plan, frame, 3)


@pytest.mark.parametrize(("target", "slot"), [("2", 0), ("15", 1)])
@pytest.mark.parametrize("explicit", [False, True])
def test_flat_profit_waits_for_new_inventory_without_cancelling_buy(
    tmp_path: Path, engine: Path, target: str, slot: int, explicit: bool
) -> None:
    # An individual SELL of 115 realizes 14.57 after fees, clearing 2% while
    # the scope is flat. Keep the 103.50 BUY until a strict crossing at 103.
    a = source(tmp_path / "in", "bingx", "A", [100, 116, 103.5, 103])
    plan = (_portfolio if explicit else independent)(tmp_path, [a], target)
    frame = _frame(engine, tmp_path, plan)
    assert [
        (t["side"], F(t["price"]), t["timestamp_ms"] - START) for t in trades(tmp_path / "full")
    ] == [("BUY", 100, 0), ("SELL", 115, MIN), ("BUY", F("103.5"), 3 * MIN)]
    cycles = frame["aggregate_cycles"]
    (signal,) = cycles["tp_exit_episodes_v1"]
    assert (signal["start_ms"], signal["original"]) == (START + 3 * MIN, 1)
    counts = cycles["monthly_tp_signals_v1"][0][1]
    assert sum(counts) == counts[slot] == 1
    assert [
        (r["scope_index"], r["timestamp_ms"])
        for r in _bars(tmp_path / "full")
        if r["kind"] == "balance_tp_start_v1"
    ] == [(slot, START + 3 * MIN)]
    recover(engine, tmp_path, plan, frame, 2)
    saved = run.read_json(tmp_path / "stop/engine/checkpoint.latest.json")["configurations"][0]
    scopes = saved["aggregate_cycles"]
    for scope in (scopes["global"], scopes["venues"][0]):
        assert F(scope["peak_spent"]) == 100 and scope["last_exit_ms"] == 0
    assert F(saved["pairs"][0]["buy"]) == F("103.5")


@pytest.mark.parametrize(("target", "scope"), [("2", "total"), ("15", "bingx")])
def test_empty_signal_is_an_explicit_control_only(
    tmp_path: Path, engine: Path, target: str, scope: str
) -> None:
    a = source(tmp_path / "in", "bingx", "A", [100, 116])
    plan = _portfolio(tmp_path, [a], target)
    plan["configurations"][0]["empty_reset_control_v1"] = True
    frame = _frame(engine, tmp_path, plan)
    (signal,) = frame["aggregate_cycles"]["tp_exit_episodes_v1"]
    assert (signal["scope"], signal["original"], signal["start_ms"]) == (scope, 0, START + MIN)
    assert [F(t["price"]) for t in trades(tmp_path / "full")] == [100, 115, 116]


def test_empty_control_requires_independent_portfolio_mode(tmp_path: Path, engine: Path) -> None:
    plan = _portfolio(tmp_path, [source(tmp_path / "in", "bingx", "A", [100, 116])])
    cfg = plan["configurations"][0]
    del cfg[FLAG]
    cfg["empty_reset_control_v1"] = True
    assert "empty_reset_control_v1" in run_failure(engine, plan, tmp_path / "invalid")


def test_global_zero_policy_never_relaxes_venue_freshness(tmp_path: Path, engine: Path) -> None:
    a = source(tmp_path / "in", "bingx", "A", [5])
    b = source(tmp_path / "in", "bingx", "B", [100, 108, 109])
    # At 108 even a zero value for A clears the 2% venue target. Only the
    # global decision may use that assumption, and its 15% is out of reach.
    frame = _frame(engine, tmp_path, _portfolio(tmp_path, [a, b], "15"))
    assert not frame["aggregate_cycles"]["tp_exit_episodes_v1"]
    assert F(frame["total"]["spent"]) == 105


@pytest.mark.parametrize(("target", "scope"), [("2", "total"), ("15", "bingx")])
def test_old_pending_sell_alone_does_not_make_a_scope_active(
    tmp_path: Path, engine: Path, target: str, scope: str
) -> None:
    # A still has an open SELL from the first TP when B closes its second
    # position at its individual TP. There is nobody left for another signal.
    a = source(tmp_path / "in", "bingx", "A", [100, 99, 100, 100])
    a["rules"]["min_cost"] = "100"
    b = source(tmp_path / "in", "bingx", "B", [100, 106, 107, 125])
    frame = _frame(engine, tmp_path, _portfolio(tmp_path, [a, b], target))
    (signal,) = frame["aggregate_cycles"]["tp_exit_episodes_v1"]
    assert (signal["scope"], signal["original"], signal["remaining"]) == (scope, 2, 1)
    assert F(signal["remaining_spent"]) == F(frame["total"]["spent"]) == 100
    assert [F(t["price"]) for t in trades(tmp_path / "full") if t["side"] == "SELL"] == [
        106,
        F("123.05"),
    ]


@pytest.mark.parametrize("explicit", [False, True])
def test_stale_venue_takeover_waits_for_new_limit_and_crossing(
    tmp_path: Path, engine: Path, explicit: bool
) -> None:
    # A's venue TP at 5.25 still counts globally. With A now worth zero
    # for the signal only, B at 110 clears 4% of 105 after both fees.
    a = source(tmp_path / "in", "bingx", "A", [5, 5.25, 7, 7, 8], [0, 1, 4, 5, 6])
    b = source(tmp_path / "in", "gate", "B", [100, 98, 110, 111])
    plan = (_portfolio if explicit else independent)(tmp_path, [a, b], "4")
    frame = _frame(engine, tmp_path, plan)
    cycles = frame["aggregate_cycles"]
    v, g = cycles["tp_exit_episodes_v1"]
    assert (v["scope"], v["original"], v["start_ms"]) == ("bingx", 1, START + MIN)
    assert (g["scope"], g["original"], g["start_ms"]) == ("total", 2, START + 2 * MIN)
    assert v["remaining"] == g["remaining"] == 0
    assert cycles["global"]["completed_count"] == 1
    assert cycles["venues"][0]["completed_count"] == 0
    assert [
        (t["exit_scope"], F(t["price"]), t["timestamp_ms"] - START)
        for t in trades(tmp_path / "full")
        if t["side"] == "SELL"
    ] == [("global", F(110), 3 * MIN), ("global", F(7), 6 * MIN)]
    wait = cycles["tp_sell_wait_v1"]["total"]
    assert F(wait["filled_cost_ms"]) == (5 * 5 + 100) * MIN
    recover(engine, tmp_path, plan, frame, 3)
    saved = run.read_json(tmp_path / "stop/engine/checkpoint.latest.json")["configurations"][0]
    p = saved["pairs"][0]
    assert p["pending_global_sell"] and not p.get("pending_venue_sell")
    assert p["awaiting_exit_quote"] and F(p["accepted_sell_lots"]) == 0
    assert F(p["metrics"]["value"]) == F("5.25") and F(p["metrics"]["spent"]) == 5
    assert _bars(tmp_path / "resumed") == _bars(tmp_path / "full")


def test_revaluing_missing_inventory_excludes_fresh_detached_sell(
    tmp_path: Path, engine: Path
) -> None:
    # A's resting SELL at 100 belongs to the first global TP. B and C re-enter
    # at 109 and 6. C goes missing. B at 113 clears 2% with the stale mark or
    # with A counted twice, but only 118 clears it using fresh active value.
    a = source(tmp_path / "in", "bingx", "A", [100, 99, 100, 100, 100])
    a["rules"]["min_cost"] = "100"
    b = source(tmp_path / "in", "bingx", "B", [100, 108, 109, 113, 118])
    c = source(tmp_path / "in", "bingx", "C", [5, 5, 6])
    plan = _portfolio(tmp_path, [a, b, c])
    frame = _frame(engine, tmp_path, plan)
    first, second = frame["aggregate_cycles"]["tp_exit_episodes_v1"]
    assert (first["scope"], first["remaining"], F(first["remaining_spent"])) == ("total", 1, F(100))
    assert (second["scope"], second["start_ms"], second["original"]) == (
        "total",
        START + 4 * MIN,
        2,
    )
    assert F(second["remaining_spent"]) == 115
    balance = frame["balances"]["total"]
    assert F(balance["spent"]) == 215 and F(frame["total"]["open_value"]) == 224
    assert F(balance["base_cost_free"]) == 6
    recover(engine, tmp_path, plan, frame, 3)


def test_fallback_rebuilds_pending_inventory_exactly_once(tmp_path: Path, engine: Path) -> None:
    # Both snapshots contain an accepted SELL and another awaiting a fresh
    # quote. A lost footer is only noticed after the first restore attempt.
    a = source(tmp_path / "in", "bingx", "A", [5, 7, 7, 8], [0, 3, 4, 5])
    b = source(tmp_path / "in", "gate", "B", [100, 108, 108, 109])
    plan = _portfolio(tmp_path, [a, b])
    expected = _frame(engine, tmp_path, plan)
    stop, resumed = tmp_path / "stop", tmp_path / "resumed"
    run.engine_run(
        engine,
        dict(plan, checkpoint_seconds=0, stop_after_blocks=3, output_dir=str(stop / "engine")),
        stop,
        expected_codes=(3,),
    )
    latest = stop / "engine/checkpoint.latest.json"
    for path in (latest, stop / "engine/checkpoint.previous.json"):
        pending, accepted = run.read_json(path)["configurations"][0]["pairs"]
        assert pending["pending_global_sell"] and pending["awaiting_exit_quote"]
        assert accepted["pending_global_sell"] and F(accepted["accepted_sell_lots"]) == 1
    latest.write_bytes(b"".join(latest.read_bytes().splitlines(keepends=True)[:-1]))
    resumed.mkdir()
    result = run.engine_run(engine, run.copy_checkpoint(engine, stop, resumed), resumed)
    assert run.read_json(resumed / "engine/progress.json")["checkpoint_fallback"]
    assert result["summary"]["configurations"][0] == expected
    assert trades(resumed) == trades(tmp_path / "full")
    assert _bars(resumed) == _bars(tmp_path / "full")
