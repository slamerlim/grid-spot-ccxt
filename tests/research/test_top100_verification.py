from typing import Any

import pytest

from grid.instruments import INSTRUMENT_POLICY_SHA256
from scripts.top100_verification import _financial, _logical_sources
from scripts.venue_funding_inputs import VENUES


def test_extended_source_counts_include_exclusions_but_never_admit_them() -> None:
    sources = []
    blocked = {}
    for i in range(5212):
        symbol = f"T{i}ABC{'3L' if i >= 4744 else ''}/USDT"
        key = f"gate:{symbol}"
        if i >= 4744:
            blocked[key] = "embedded_leverage"
        sources.append(dict(id=key, venue="gate", symbol=symbol, records=2, last_ms=120000))
    sources[0]["tail_v1"] = dict(records=1, first_ms=180000, last_ms=180000)
    summary = dict(
        input_records=2 * len(sources) + 1,
        source_count=len(sources),
        trading_universe_v1=dict(
            instrument_policy_sha256=INSTRUMENT_POLICY_SHA256, eligible_count=4744, excluded=blocked
        ),
    )
    logical = _logical_sources(sources, summary)
    assert logical[0]["records"] == 3 and logical[0]["last_ms"] == 180000
    assert sources[0]["records"] == 2 and sources[0]["last_ms"] == 120000
    blocked.popitem()
    with pytest.raises(ValueError, match="excluded instruments"):
        _logical_sources(sources, summary)


def test_positive_closures_and_full_month_average_survive_partial_last_day() -> None:
    start, end = 0, (31 * 1440 + 14 * 60 + 45) * 60000
    balance = dict(
        start_ms=start,
        end_ms=end,
        minutes=end // 60000,
        capital="125",
        rp_total="-3",
        spent_mean="20",
        committed_max="105",
    )
    overall = dict(
        start_ms=start,
        end_ms=end,
        spent="8",
        peak_spent="100",
        net_profit_closed="10",
        net_loss_closed="13",
        total_pnl="-5",
        buy_count=4,
        sell_count=3,
    )
    months = [
        dict(
            complete_month=True,
            net_profit_closed="10",
            net_loss_closed="4",
            buy_count=4,
            sell_count=2,
        ),
        dict(
            complete_month=False,
            net_profit_closed="0",
            net_loss_closed="9",
            buy_count=0,
            sell_count=1,
        ),
    ]
    stats = dict(overall=overall, monthly=months)
    venues = [dict(stats, venue=VENUES[0])]
    balances = [dict(balance, venue=VENUES[0])]
    for venue in VENUES[1:]:
        empty = dict(overall, buy_count=0, sell_count=0, net_profit_closed="0", net_loss_closed="0")
        venues.append(dict(venue=venue, overall=empty, monthly=[]))
        balances.append(dict(balance, venue=venue, rp_total="0", capital="0"))
    frame: dict[str, Any] = dict(
        id="example",
        trade_hash="hash",
        balances=dict(total=balance, venues=balances),
        performance=dict(total=stats, venues=venues),
        total=dict(max_drawdown="12"),
    )
    row = _financial(frame, start, end)
    assert (row["months"], row["complete_months"], row["scope_days"]) == (2, 1, 32 * 8)
    assert (row["profit_closed"], row["loss_closed"], row["realized_pnl"]) == ("10", "13", "-3")
    assert row["complete_monthly_realized_on_peak_pct"] == "6"
    assert row["venues"][VENUES[0]]["active_months"] == 2
    balances[0]["rp_total"] = "10"
    with pytest.raises(ValueError, match="realised PnL"):
        _financial(frame, start, end)
