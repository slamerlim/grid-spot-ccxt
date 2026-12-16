from datetime import UTC, datetime
from fractions import Fraction
from typing import Any

import pytest

from scripts.global_tp_release_report import classify
from scripts.results_accounting import MONTH_FIELDS
from scripts.run_global_tp_release import WINDOWS, summarize


def test_monthly_closures_carry_entry_fee_and_use_period_peak() -> None:
    start, end = WINDOWS["annual"]
    cursor = datetime.fromtimestamp(start // 1000, UTC)
    months = []
    for i in range(12):
        following = cursor.replace(
            year=cursor.year + (cursor.month == 12), month=cursor.month % 12 + 1
        )
        month: dict[str, Any] = dict(
            start_ms=int(cursor.timestamp()) * 1000,
            end_ms=int(following.timestamp()) * 1000,
            complete_month=True,
            spent=100 if i == 0 else 0,
            peak_spent=100 if i < 2 else 0,
            realized_gross=10 if i == 1 else 0,
            fees=("0.20", "0.22")[i] if i < 2 else 0,
            buy_count=int(i == 0),
            sell_count=int(i == 1),
        )
        months.append([month.get(k) for k in MONTH_FIELDS])
        cursor = following
    row = dict(
        start_ms=start,
        end_ms=end,
        config_id="test",
        trade_hash="hash",
        rp="9.58",
        spent_max=100,
        spent=0,
        buy_count=1,
        sell_count=1,
        exit_pending=False,
        open_positions=0,
    )
    binding = dict(config_id="test", trade_hash="hash", pairs={"rows": 5212})
    result = summarize(row, months, binding, "annual")
    assert result["months_with_sells"] == 1
    assert [Fraction(m[1]) for m in result["monthly"][:2]] == [0, Fraction("9.58")]
    assert Fraction(result["pct"]) == Fraction("9.58") / 12
    with pytest.raises(ValueError, match="reconciliation"):
        summarize(dict(row, rp="9.80"), months, binding, "annual")


def test_two_window_acceptance_uses_the_weaker_order_with_exact_ties() -> None:
    before = list(map(Fraction, (10, 12, 2, 4)))
    assert classify(before, before) == "без изменения"
    assert classify(before, list(map(Fraction, (10, 10, 4, 3)))) == "улучшение"
    assert classify(before, list(map(Fraction, (13, 9, 5, 5)))) == "снижение"
