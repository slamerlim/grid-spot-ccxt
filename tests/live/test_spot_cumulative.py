"""Exact cumulative amounts outrank price-derived SDK estimates."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from grid.exchange.spot import CCXTSpotTransport
from tests.live.test_private_spot import COMMAND, bingx_spot, gate_order
from tests.live.test_spot_snapshot import BTC, MID

type Row = dict[str, Any]


def partial(venue: str) -> Row:
    if venue == "gate":
        return dict(gate_order(), amount="4", left="1", filled_amount="3", filled_total="100")
    return dict(
        bingx_spot("buy", price="100", origQty="4", executedQty="3", cummulativeQuoteQty="100")[
            "data"
        ]
    )


async def observe(venue: str, raw: Row, route: str) -> Row:
    if route == "cancel":
        raw = dict(raw, status="cancelled" if venue == "gate" else "CANCELED")
    reply: Any = raw
    if route == "page":
        reply = [raw] if venue == "gate" else {"orders": [raw]}
    if venue == "bingx":
        reply = dict(code=0, msg="", data=reply)
    t = CCXTSpotTransport(venue, "invented", mock_responses=[reply])
    try:
        if route == "page":
            await t._sdk.account_markets({BTC: MID})
            rows, _ = await t._account_page("open", {MID: (BTC, MID)}, None, MID, {})
            (row,) = rows
        elif route == "lookup":
            row = await t.order(BTC, MID, "100001")
        else:
            cmd = dict(COMMAND, venue=venue, amount="4")
            if route == "cancel":
                cmd.update(kind="Cancel", external_id="100001")
            row = await t.execute(cmd)
        assert not t._replies
        return row
    finally:
        await t.close()


@pytest.mark.parametrize("venue", ["gate", "bingx"])
@pytest.mark.parametrize("route", ["page", "lookup", "place", "cancel"])
def test_recurring_average_does_not_contradict_exact_native_totals(venue: str, route: str) -> None:
    row = asyncio.run(observe(venue, partial(venue), route))
    assert (row["amount"], row["filled"], row["remaining"]) == ("4", "3", "1")
    assert row["cost"] == "100" and row["average"] is None


@pytest.mark.parametrize("route", ["page", "place"])
@pytest.mark.parametrize(
    ("venue", "conflict"),
    [
        ("gate", {"fill_price": "99"}),
        ("gate", {"filled_total": "-100"}),
        ("gate", {"filled_amount": "2"}),
        ("gate", {"avg_deal_price": "0"}),
        ("gate", {"avg_deal_price": "33.333333333333333333"}),
        ("bingx", {"cummulativeQuoteQty": "0"}),
        ("bingx", {"Z": "99"}),
        ("bingx", {"z": "2"}),
        ("bingx", {"quantity": "5"}),
        ("bingx", {"avgPrice": "33.333333333333333333"}),
        ("bingx", {"avgPrice": "0"}),
        ("bingx", {"avgPrice": "33", "ap": "34", "cummulativeQuoteQty": "99"}),
    ],
)
def test_cumulative_conflict_blocks_acceptance(venue: str, conflict: Row, route: str) -> None:
    with pytest.raises(ValueError):
        asyncio.run(observe(venue, partial(venue) | conflict, route))


@pytest.mark.parametrize("route", ["page", "place"])
def test_gate_legacy_total_overrides_limit_times_filled(route: str) -> None:
    raw = partial("gate")
    raw["fill_price"] = raw.pop("filled_total")
    result = asyncio.run(observe("gate", raw, route))
    assert result["cost"] == "100" and result["average"] is None
    assert result["price"] == "100" and result["filled"] == "3"


@pytest.mark.parametrize("venue", ["gate", "bingx"])
def test_sparse_partial_ack_never_invents_quote_amount(venue: str) -> None:
    raw = partial(venue)
    del raw["filled_total" if venue == "gate" else "cummulativeQuoteQty"]
    result = asyncio.run(observe(venue, raw, "place"))
    assert result["filled"] == "3" and result["cost"] is None


@pytest.mark.parametrize("venue", ["gate", "bingx"])
def test_exact_averages_and_equivalent_aliases_are_retained(venue: str) -> None:
    raw = partial(venue)
    if venue == "gate":
        raw.update(filled_total="99", fill_price="99.00", avg_deal_price="33")
    else:
        raw.update(cummulativeQuoteQty="99", Z="99.00", avgPrice="33", ap="33.0", z="3.0")
    result = asyncio.run(observe(venue, raw, "page"))
    assert result["average"] == "33" and result["cost"] == "99"
