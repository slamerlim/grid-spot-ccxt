"""Migration of signed legacy reports and matched ranks for funded Equity studies."""

from fractions import Fraction
from typing import Any

import pytest

from scripts.equity_variants import PERIODS, PROFILES, batches, configurations, ranking
from scripts.realized_metrics import equity_result, monthly_realized_pnl, realized_amounts


def test_losses_are_separate_from_positive_closes() -> None:
    source = dict(
        rp="-4",
        profit_closed="10",
        loss_closed="14",
        initial_capital="10000",
        ending_equity="9994",
        months=12,
        spent_peak="500",
        worst_realized_day="-14",
        negative_realized_days=1,
        monthly_rp_pct=float(Fraction(-1, 15)),
        monthly_rp_on_capital_pct=float(Fraction(-1, 300)),
    )
    row = equity_result(source)
    assert row == equity_result(row)
    assert "rp" not in row and source["rp"] == "-4"
    assert "monthly_rp_pct" not in row
    assert row["negative_realized_pnl_days"] == 1
    assert row["worst_realized_pnl_day"] == "-14"
    assert realized_amounts(row) == dict(
        realized_profit=10, realized_loss=14, realized_pnl=-4, unrealized_pnl=-2, total_pnl=-6
    )
    assert row["monthly_realized_profit_usdt"] == "5/6"
    assert row["monthly_realized_pnl_pct_of_initial_capital"] == "-1/300"
    assert row["monthly_realized_pnl_pct_of_peak_spent"] == "-1/15"
    assert row["monthly_total_pnl_pct_of_initial_capital"] == "-1/200"
    assert monthly_realized_pnl(source, 12) == monthly_realized_pnl(row, 12) == Fraction(-1, 3)
    with pytest.raises(ValueError, match="legacy rate"):
        equity_result(dict(source, monthly_rp_pct=0))


def test_only_signed_result_does_not_reveal_gross_profit() -> None:
    assert realized_amounts(dict(rp="6"))["realized_profit"] is None
    assert realized_amounts(dict(rp="-6"))["realized_loss"] is None
    assert realized_amounts(
        dict(net_profit_closed="10", net_loss_closed="4", total_pnl="4")
    ) == dict(realized_profit=10, realized_loss=4, realized_pnl=6, unrealized_pnl=-2, total_pnl=4)
    assert realized_amounts(dict(rp="0", profit_closed="0"))["realized_profit"] == 0
    no_trades = equity_result(
        dict(
            rp="0",
            profit_closed="0",
            initial_capital="10000",
            ending_equity="10000",
            spent_peak="0",
            months=24,
        )
    )
    assert no_trades["monthly_realized_profit_pct_of_peak_spent"] is None


@pytest.mark.parametrize(
    "extra",
    [
        dict(realized_pnl="10"),
        dict(profit_closed="9"),
        dict(realized_loss="-1"),
        dict(realized_profit="-1"),
        dict(net_loss_closed="3"),
        dict(unrealized_pnl="0"),
    ],
)
def test_conflicting_or_invalid_amounts_are_rejected(extra: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        realized_amounts(dict(rp="6", net_profit_closed="10", total_pnl="4", **extra))


def test_equity_matrix_changes_at_most_one_tp_and_preserves_wallets() -> None:
    base: dict[str, dict[str, Any]] = {
        p: dict(
            tp_pct="8.0",
            exchange_tp_pct="5.0",
            global_tp_pct="10.0",
            portfolio_selection_v1=dict(top_k=40, one_per_venue=True),
            venue_funding_v1=dict(gate=p),
        )
        for p in PROFILES
    }
    seen = set()
    for batch in batches().values():
        rows = configurations(base, batch)
        assert len(rows) == 10
        for c in rows:
            profile = c["id"].split("-")[0]
            k = c["portfolio_selection_v1"]["top_k"]
            assert c["venue_funding_v1"] == base[profile]["venue_funding_v1"]
            assert c["portfolio_selection_v1"]["one_per_venue"] and k in range(120, 301, 20)
            tps = tuple(Fraction(c[key]) for key in ("tp_pct", "exchange_tp_pct", "global_tp_pct"))
            assert sum(x != y for x, y in zip(tps, (8, 5, 10), strict=True)) <= 1
            step = Fraction(c["step_pct"])
            assert not (k <= 200 and step >= 4 and tps == tuple(map(Fraction, (8, 5, 10))))
            seen.add((profile, k, step, tps))
    assert len(seen) == 300 and all(
        c["portfolio_selection_v1"]["top_k"] == 40 for c in base.values()
    )


def test_ranks_do_not_reward_a_high_rp_with_a_failing_equity_scenario() -> None:
    def cases(name: str, net: int, profit: int, growth: int, drawdown: int) -> list[dict[str, Any]]:
        return [
            dict(
                config_id=name,
                period=p,
                full_coverage=True,
                max_drawdown=drawdown,
                holding_days="3/2",
                monthly_realized_profit_pct_of_initial_capital=profit,
                monthly_realized_pnl_pct_of_initial_capital=net,
                monthly_total_pnl_pct_of_initial_capital=growth if i == 3 else 21,
            )
            for i, p in enumerate(PERIODS)
        ]

    rows = (
        cases("largest", 16, 30, 9, 1)
        + cases("growth", 14, 20, 15, 8)
        + cases("steady", 12, 18, 10, 2)
    )
    scores = ranking(rows + cases("partial", 99, 99, 99, 0)[:3])
    assert [s["config_id"] for s in scores] == ["growth", "steady", "largest"]
    assert scores[2]["rank_realized_profit"] == scores[2]["rank_realized_pnl"] == 1
    assert not scores[2]["target_met"] and "rank_stability_at_target" not in scores[2]
    assert scores[0]["rank_realized_pnl_at_target"] == scores[1]["rank_stability_at_target"] == 1
    with pytest.raises(ValueError, match="Duplicate"):
        ranking(rows + rows[:1])
