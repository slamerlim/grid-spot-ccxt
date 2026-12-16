from datetime import UTC, datetime
from fractions import Fraction as F
from typing import Any

import pytest

from scripts.venue_seats_report import VENUES, compare, summarize_frame


def test_calendar_holding_closed_fees_and_missing_venue_prices() -> None:
    bounds = [datetime(2024 + (10 + i) // 12, (10 + i) % 12 + 1, 1, tzinfo=UTC) for i in range(25)]
    labels = [d.strftime("%Y-%m") for d in bounds[:-1]]
    total_days = (bounds[-1] - bounds[0]).days
    held_days = (bounds[-2] - bounds[0]).days
    coverage: dict[str, Any] = {"months": labels, "venues": {}}
    frame: dict[str, Any] = dict(
        balances={"venues": []},
        venues=[],
        performance={"venues": []},
        aggregate_cycles={"venues": []},
        portfolio_selection={
            "inventory_cost_minutes": str(100 * held_days * 1440),
            "end_positions": [],
        },
    )
    money: dict[str, Any] = {"monthly": [], "open_positions": 0, "rp": "9.58"}
    raw_venues: dict[str, Any] = {}
    for name in VENUES:
        gate = name == "gate"
        raw_venues[name] = [[int(i == 0 or (gate and i == 23))] for i in range(24)]
        metrics = dict(
            venue=name,
            fees="0.42" if gate else "0",
            spent="0",
            realized_gross="10" if gate else "0",
            buy_count=int(gate),
            sell_count=int(gate),
        )
        bal = dict(
            venue=name,
            minutes=total_days * 1440,
            end_ms=int(bounds[-1].timestamp()) * 1000,
            spent_mean=str(F(100 * held_days, total_days)) if gate else "0",
        )
        history = []
        for i in range(24):
            buy, sell = gate and i == 0, gate and i == 23
            net = "9.58" if sell else "0"
            history.append(
                dict(
                    start_ms=int(bounds[i].timestamp()) * 1000,
                    buy_count=int(buy),
                    sell_count=int(sell),
                    net_profit_closed=net,
                    net_loss_closed="0",
                    realized_gross="10" if sell else "0",
                    fees="0.20" if buy else "0.22" if sell else "0",
                    spent_open="100" if gate and i else "0",
                    spent="100" if gate and not sell else "0",
                )
            )
            if gate:
                money["monthly"].append([labels[i], net, "100", int(sell)])
        frame["venues"].append(metrics)
        frame["balances"]["venues"].append(bal)
        frame["performance"]["venues"].append(dict(venue=name, monthly=history))
        frame["aggregate_cycles"]["venues"].append(dict(venue=name, open_positions=0))
        if gate:
            frame["total"] = metrics
            frame["balances"]["total"] = bal
            frame["performance"]["total"] = dict(monthly=history)
    coverage["venues"] = raw_venues
    facts = summarize_frame(frame, money, coverage, False)
    assert facts["days"] == str(held_days)
    assert facts["principal"] == "100"
    assert (facts["possible"], facts["coverage"], facts["seven_possible"], facts["all_seven"]) == (
        8,
        2,
        1,
        0,
    )
    assert F(facts["venues"]["gate"]["rp"]) == F("9.58")
    assert (
        facts["years"]["2024-11"]["spent_end"] == facts["years"]["2025-11"]["spent_open"] == "100"
    )
    raw_venues["gate"][-1][0] = 0
    with pytest.raises(ValueError, match="trade without a source"):
        summarize_frame(frame, money, coverage, False)


def test_exact_two_order_threshold_and_holding_breadth_tradeoff() -> None:
    def case(pct: str, days: int, coverage: int) -> dict[str, Any]:
        return dict(
            money={"pct": pct},
            days=str(days),
            coverage=coverage,
            possible=150,
            largest_share="50",
            worst_venue_coverage="1/2",
        )

    rows = {
        "A": {"ohlc": case("10", 10, 80), "olhc": case("9.99999999999", 10, 80)},
        "B": {o: case("9", 9, 100) for o in ("ohlc", "olhc")},
        "C": {o: case("9", 10, 75) for o in ("ohlc", "olhc")},
        "D": {o: case("10", 12, 150) for o in ("ohlc", "olhc")},
    }
    compared = compare(rows)
    assert compared["frontier"] == ["A", "B", "D"]
    assert not compared["worst_order"]["A"]["target"]
    assert compared["worst_order"]["D"]["target"]
