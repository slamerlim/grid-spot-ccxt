"""Independent LIMIT TP cycles must still fund every original, unfilled SELL."""

from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as run
from tests.research.test_minute_exit_sell import minute_plan
from tests.research.test_research_sweep_gap_policy import START, run_failure, source
from tests.research.test_sweep_daily import _bars
from tests.research.test_sweep_limit_orders import trades
from tests.research.test_tp_fast_replay import engine as engine
from tests.research.test_tp_fast_replay import recover

FLAG = "independent_minute_tp_cycles_v1"
MIN = 60_000


def independent(root: Path, markets: list[dict[str, Any]], target: str = "2") -> dict[str, Any]:
    plan = minute_plan(markets, root, target)
    plan.update(record_tp_signals_v1=True, balance_statistics="daily")
    plan["configurations"][0][FLAG] = True
    return plan


@pytest.mark.parametrize(("target", "scope"), [("2", "global"), ("15", "venue")])
@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
def test_new_cycle_while_minimum_sell_waits(
    engine: Path, tmp_path: Path, target: str, scope: str, order: str
) -> None:
    # A is worth 99 at the signal. Its legal SELL of 100 cannot fill on
    # missing bars or at equality. Only B can trade again in this sample.
    a = source(tmp_path / "in", "bingx", "A", [100, 99, 100], [0, 1, 5])
    a["rules"]["min_cost"] = "100"
    b = source(tmp_path / "in", "bingx", "B", [100, 106, 107, 109.5, 110, 111])
    plan = dict(independent(tmp_path, [a, b], target), intraminute_order_v1=order)
    full = tmp_path / "full"
    frame = run.engine_run(engine, plan, full)["summary"]["configurations"][0]
    cycles = frame["aggregate_cycles"]
    assert frame[FLAG] is cycles[FLAG] is True
    global_tp = scope == "global"
    state = cycles["global"] if global_tp else cycles["venues"][0]
    pending = "pending_original_positions" if global_tp else "pending_venue_positions"
    assert not state["exiting"] and state[pending] == state["completed_count"] == 1
    assert state["open_positions"] == 2 and F(state["peak_spent"]) == 111
    # B at 109.50 earns 2.067 net on 107, below 2%. At 110 it clears 2%
    # of 107 but not 2% of 207. A's old cost still belongs to the portfolio.
    first, second = cycles["tp_exit_episodes_v1"]
    assert (first["original"], first["remaining"], F(first["remaining_spent"])) == (2, 1, F(100))
    assert (second["original"], second["remaining"]) == (1, 0)
    slot = 0 if global_tp else 1
    counts = cycles["monthly_tp_signals_v1"][0][1]
    assert counts[slot] == sum(counts) == 2
    assert [
        (e["timestamp_ms"], e["scope_index"])
        for e in _bars(full)
        if e["kind"] == "balance_tp_start_v1"
    ] == [(START + MIN, slot), (START + 4 * MIN, slot)]
    rows = trades(full)
    assert [(t["side"], F(t["price"])) for t in rows if t["source_id"] == a["id"]] == [
        ("BUY", F(100))
    ]
    assert [
        (t["exit_scope"], F(t["price"]), t["timestamp_ms"]) for t in rows if t["side"] == "SELL"
    ] == [(scope, F(106), START + 2 * MIN), (scope, F(110), START + 5 * MIN)]
    wait = cycles["tp_sell_wait_v1"]["total"]
    assert F(wait["filled_cost_ms"]) == 207 * MIN and F(wait["open_cost_ms"]) == 500 * MIN
    assert wait["periodic_replacements"] == 0
    total, balance = frame["total"], frame["balances"]["total"]
    assert F(total["spent"]) == F(total["peak_spent"]) == F(balance["base_cost_used"]) == 211
    assert F(balance["base_cost_free"]) == 0 and F(balance["quote_used"]) == F("99.90")
    assert F(balance["rp_total"]) == 9 - F(100 + 106 + 107 + 110, 500)
    fees = F(100 + 100 + 106 + 107 + 110 + 111, 500)
    assert F(total["fees"]) == fees and F(total["total_pnl"]) == 9 - fees
    # Checkpoint with two pending orders belonging to different signals of the same scope.
    recover(engine, tmp_path, plan, frame, 5)
    assert _bars(tmp_path / "resumed") == _bars(full)


def test_late_loss_stays_in_accounts_but_out_of_next_target(engine: Path, tmp_path: Path) -> None:
    a = source(tmp_path / "in", "bingx", "A", [100, 103, 80, 81, 83, 84])
    b = source(tmp_path / "in", "bingx", "B", [100, 103, 104, 105, 107, 108])
    plan = independent(tmp_path, [a, b])
    full = tmp_path / "full"
    frame = run.engine_run(engine, plan, full)["summary"]["configurations"][0]
    # Old A reprices once to 80, without adding any BUY through the gap.
    # Its -20 must not prevent the fresh cycle's +5 gross from earning 2%.
    assert [
        (t["side"], F(t["price"]), (t["timestamp_ms"] - START) // MIN)
        for t in trades(full)
        if t["source_id"] == a["id"]
    ] == [
        ("BUY", F(100), 0),
        ("SELL", F(80), 3),
        ("BUY", F(81), 3),
        ("SELL", F(83), 5),
        ("BUY", F(84), 5),
    ]
    cycles = frame["aggregate_cycles"]
    assert cycles["tp_sell_wait_v1"]["total"]["periodic_replacements"] == 1
    assert cycles["global"]["completed_count"] == 2
    assert F(frame["total"]["realized_gross"]) == -12
    assert F(frame["balances"]["total"]["rp_total"]) == -12 - F(
        100 + 100 + 80 + 103 + 81 + 104 + 83 + 107, 500
    )
    recover(engine, tmp_path, plan, frame, 3)


@pytest.mark.parametrize("missing", [False, True])
def test_global_adopts_pending_venue_once_and_preserves_first_wait(
    engine: Path, tmp_path: Path, missing: bool
) -> None:
    # A's venue SELL is still part of the global target. With A missing
    # at minute 2, gate issues its own signal before global can take over both.
    a = source(tmp_path / "in", "bingx", "A", [100, 103, 102, 103], [0, 1, 3 if missing else 2, 4])
    b = source(tmp_path / "in", "gate", "B", [100, 98, 110, 110, 112])
    plan = independent(tmp_path, [a, b], "4")
    full = tmp_path / "full"
    frame = run.engine_run(engine, plan, full)["summary"]["configurations"][0]
    cycles = frame["aggregate_cycles"]
    v, *other, g = cycles["tp_exit_episodes_v1"]
    assert (v["scope"], v["original"], v["start_ms"]) == ("bingx", 1, START + MIN)
    assert [e["scope"] for e in other] == (["gate"] if missing else [])
    assert (g["scope"], g["original"], g["start_ms"]) == ("total", 2, START + (2 + missing) * MIN)
    assert v["remaining"] == g["remaining"] == 0
    assert cycles["monthly_tp_signals_v1"][0][1] == [1, 1, int(missing), 0, 0, 0, 0, 0]
    assert cycles["global"]["completed_count"] == 1
    assert all(s["completed_count"] == 0 for s in cycles["venues"])
    assert [
        (t["exit_scope"], F(t["price"]), t["timestamp_ms"])
        for t in trades(full)
        if t["side"] == "SELL"
    ] == [("global", F(102), START + 4 * MIN), ("global", F(110), START + 4 * MIN)]
    wait = cycles["tp_sell_wait_v1"]["total"]
    assert wait["filled_positions"] == 2 and F(wait["filled_cost_ms"]) == 100 * (3 + 2) * MIN
    recover(engine, tmp_path, plan, frame, 3 + missing)


def test_legacy_and_independent_cycles_can_share_batch(engine: Path, tmp_path: Path) -> None:
    a = source(tmp_path / "in", "bingx", "A", [100, 100])
    b = source(tmp_path / "in", "bingx", "B", [100, 106, 107, 110, 111])
    plan = independent(tmp_path, [a, b])
    old = dict(plan["configurations"][0], id="legacy")
    del old[FLAG]
    plan.update(threads=2, trace=False, configurations=[old, *plan["configurations"]])
    legacy, new = run.engine_run(engine, plan, tmp_path / "full")["summary"]["configurations"]
    assert FLAG not in legacy and FLAG not in legacy["aggregate_cycles"]
    assert (legacy["total"]["sell_count"], new["total"]["sell_count"]) == (1, 2)


def test_active_missing_quote_still_blocks_decision(engine: Path, tmp_path: Path) -> None:
    a = source(tmp_path / "in", "bingx", "A", [100])
    b = source(tmp_path / "in", "bingx", "B", [100, 108, 109])
    full = tmp_path / "full"
    frame = run.engine_run(engine, independent(tmp_path, [a, b]), full)["summary"][
        "configurations"
    ][0]
    assert not frame["aggregate_cycles"]["tp_exit_episodes_v1"]
    assert [t["side"] for t in trades(full)] == ["BUY", "BUY"]


@pytest.mark.parametrize(
    "changes",
    [
        {"release_closed_pairs_on_global_tp_v1": False},
        {"release_closed_pairs_on_venue_tp_v1": False},
        {"reprice_sell_on_new_minute_v1": False},
        {"record_exit_episodes_v1": False},
        {"record_tp_sell_wait_v1": False},
        {"stale_zero_tp_v1": True},
        {FLAG: True},
    ],
)
def test_requires_minute_repricing_fresh_prices_and_both_releases(
    engine: Path, tmp_path: Path, changes: dict[str, bool]
) -> None:
    plan = independent(tmp_path, [source(tmp_path / "in", "gate", "A", [100, 101])])
    plan.update(changes)
    assert FLAG in run_failure(engine, plan, tmp_path / "bad")
