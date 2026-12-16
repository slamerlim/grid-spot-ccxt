from __future__ import annotations

from typing import Any

from scripts.futures_discovery import ranked, score, walk_forward


def month_row(
    candidate: str,
    venue: str,
    start: int,
    *,
    tp: int,
    held: int,
    instrument: str = "BTC",
    returns: str = "1/100",
) -> dict[str, Any]:
    return {
        "candidate": candidate,
        "venue": venue,
        "instrument": instrument,
        "start_ms": start,
        "end_ms": start + 100,
        "covered_ms": 100,
        "net_return_lower": returns,
        "held_ms_upper": held,
        "entries_lower": 1,
        "tp_lower": tp,
        "liquidations_upper": 0,
    }


def test_monthly_venue_rule_accepts_close_from_one_contract_but_not_entries() -> None:
    rows = [
        month_row("a", "gate", 0, tp=0, held=1),
        month_row("a", "gate", 0, tp=1, held=1, instrument="ETH"),
        month_row("a", "gate", 100, tp=1, held=1),
        month_row("a", "okx", 0, tp=0, held=1),
        month_row("a", "okx", 100, tp=1, held=1),
    ]
    measured = score(rows)
    assert measured["venues_active"] == 2
    assert measured["venues_qualifying"] == 1
    assert measured["venue_months_with_close"] == 3
    assert not measured["passes_monthly_activity"]


def test_walk_forward_selects_on_past_activity_and_hold_before_return() -> None:
    rows = [
        month_row("shorter-hold", "gate", 0, tp=1, held=10),
        month_row("shorter-hold", "gate", 100, tp=1, held=10),
        month_row("shorter-hold", "gate", 200, tp=0, held=80, returns="-1/100"),
        month_row("return-leader", "gate", 0, tp=1, held=30, returns="9/100"),
        month_row("return-leader", "gate", 100, tp=1, held=30, returns="9/100"),
        month_row("return-leader", "gate", 200, tp=1, held=10),
    ]
    assert ranked(rows)[0]["candidate"] == "return-leader"
    [fold] = walk_forward(rows)
    assert fold["candidate"] == "shorter-hold"
    assert fold["training"]["passes_monthly_activity"]
    assert not fold["test"]["passes_monthly_activity"]
