from fractions import Fraction as F
from itertools import product
from typing import Any

import pytest

from scripts.run_global_tp_release import ORDERS
from scripts.stability_leader_report import _rank, _scenario
from scripts.stability_leaders import ARMS

Row = dict[str, Any]


def panel() -> list[Row]:
    return [
        dict(
            number=arm.number,
            id=arm.config()["id"],
            months=n,
            order=order,
            rate="10",
            dd=str(arm.number),
            width="4",
            jump="3",
            hold="6",
            max_underwater_days=17,
            sell_days_pct="30",
            without_best="9",
            without_five="8",
            active=79 if n == 12 else 150,
            possible=79 if n == 12 else 150,
        )
        for arm, n, order in product(ARMS, (12, 24), ORDERS)
    ]


def test_gate_uses_all_four_exact_rates_and_all_venues_before_stability() -> None:
    rows = panel()
    rows[3]["rate"] = "9.999999999999999999"
    rows[4]["active"] -= 1
    for r in rows[12:16]:
        r.update(rate="20", hold="1")
    table = _rank(rows)
    assert table[0]["number"] == 3
    assert sum(r["passes"] for r in table) == 13
    assert {r["number"] for r in table[-2:]} == {1, 2}
    with pytest.raises(ValueError):
        _rank([*rows[:-1], rows[0]])
    rows[0]["possible"] = 78
    with pytest.raises(ValueError):
        _rank(rows)


def test_daily_sensitivity_uses_constant_peak_and_consecutive_rp_differences() -> None:
    values = [0, 100, 90, 102, 105, 110, 120] + [120] * 358
    r = dict(
        number=1,
        id="a",
        months=12,
        order="ohlc",
        rp="120",
        peak="100",
        peak_sum="200",
        daily={"total": [[i, [None, [0, 0, 0, str(v)]]] for i, v in enumerate(values)]},
        best_day_rp="100",
        drawdown="22",
        exact_holding="3/2",
        venues={"xt": {"days": 10, "sell_days": 2}},
        active=1,
        available=1,
        trade_hash="h",
    )
    from scripts.results_accounting import METRICS
    from scripts.tp_adaptive_panel import VENUES

    evidence = dict(
        total=dict(
            underwater=[[0, 1, 2, 3, "10"], [300, 301, 302, None, "4"]],
            checks=[dict(confirmed=4)],
            extremes={v: dict(worst=["-2"], best=["1"], widest=["3"]) for v in METRICS},
        )
    )
    exits = dict(scopes={v: dict(rp="0") for v in ("total", *VENUES)}, coin_sales=1, coin_rp="120")
    item = _scenario(r, evidence, exits)
    assert F(item["rate"]) == 10
    assert F(item["without_best"]) == F(20, 12)
    assert F(item["without_five"]) == F(-10, 12)
    assert F(item["sell_days_pct"]) == 20
    assert item["max_underwater_days"] == 64 and item["unrecovered"]
    assert item["worst_day"] == "2025-11-03"
