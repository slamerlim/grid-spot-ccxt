"""Terminal orders still occupy history when a BUY or replacement is planned."""

import pytest

from grid.live import engine
from tests.live.test_engine import Run, context, places

HISTORY_FULL = "order history capacity requires durable checkpoint"


def test_whole_grid_leaves_history_for_the_first_sell() -> None:
    c = context()
    c.max_order_records = 18
    run = Run(c, start=False)
    refused = run.event("start")
    assert refused.notices == [HISTORY_FULL] and not refused.commands
    assert not run.state["orders"] and run.state["next_id"] == 1
    assert engine.reserved(run.state, c, "QUOTE") == 0

    c.max_order_records = 19
    assert len(places(run.event("start"), "buy")) == 18
    assert len(places(run.fill(1, "first"), "sell")) == 1
    assert len(run.state["orders"]) == 19


def test_grid_preflight_counts_withdrawn_orders_in_history() -> None:
    # A replacement estimate omits the old BUYs to release their quote.
    # Their IDs still occupy history after the cancellation is confirmed.
    run = Run(start=False)
    run.context.max_order_records = 36
    with pytest.raises(engine.EngineError, match=HISTORY_FULL):
        engine._full_grid(run.state, run.context, replacing_buys=18)
    assert not run.state["orders"]
    run.context.max_order_records = 37
    assert len(engine._full_grid(run.state, run.context, replacing_buys=18)) == 18


def test_full_history_preserves_protective_sell_but_allows_withdrawal() -> None:
    c = context()
    c.max_order_records = 19
    run = Run(c)
    run.acknowledge_buys()
    run.fill(1, "first")
    run.report(run.sells()[0]["id"])
    (sell,) = run.sells()
    added = run.fill(2, "second")
    assert added.accepted and added.notices == [HISTORY_FULL] and not added.commands
    assert engine.owned_base(run.state) == 2 and engine.reserved(run.state, c, "BASE") == 1
    assert run.reconcile().notices == [HISTORY_FULL]
    assert run.sells() == [sell] and run.state["replacements"] == 0
    assert not run.order(sell["id"])["cancel_requested"]

    hold = run.event("control", mode="hold_inventory", revision=1)
    assert any(
        cmd["type"] == "Cancel" and cmd["value"]["order_id"] == sell["id"] for cmd in hold.commands
    )


def test_final_history_slot_waits_for_confirmed_sell_cancellation() -> None:
    c = context()
    c.max_order_records = 20
    run = Run(c)
    run.fill(1, "first")
    old = run.sells()[0]["id"]
    run.report(old)
    assert [cmd["type"] for cmd in run.fill(2, "second").commands] == ["Cancel"]
    assert not run.event("cancel_ack", order_id=old).commands
    assert len(run.state["orders"]) == 19 and run.sells()[0]["id"] == old
    (replacement,) = places(run.report(old, "canceled"), "sell")
    assert replacement["amount"] == "2" and run.sells() == [replacement]
    assert len(run.state["orders"]) == 20
