from fractions import Fraction

from scripts.futures_portfolio_panel import VENUES
from scripts.futures_portfolio_study import PATHS, SEEDS, SPACE, choose_schedule, summaries


def months(candidate, returns, held, silent=frozenset(), liquidated=frozenset()):
    return [
        {
            "candidate": f"{candidate}:long",
            "start_ms": month,
            "end_ms": month + 1,
            "trade_path": trade_path,
            "precedence": precedence,
            "net_return": str(net),
            "venues": {
                venue: {
                    "tp_fills": int((month, path_index, venue) not in silent),
                    "held_ms": held,
                    "covered_ms": 100,
                    "liquidations": int((month, path_index, venue) in liquidated),
                }
                for venue in VENUES
            },
        }
        for month, net in enumerate(returns)
        for path_index, (trade_path, precedence) in enumerate(PATHS)
    ]


def test_all_declared_tp_and_age_cutoff_controls_in_seed_batch():
    assert len(SEEDS) == len({policy.id for policy in SEEDS}) == 12
    assert set(SEEDS) <= set(SPACE)
    assert {
        (p.tp_pct, p.age_days, p.stop_additions_age_days)
        for p in SEEDS
        if p.step_pct == 6 and p.max_entries == 4
    } == {(tp, age, stop) for tp, age in ((1, 0), (2, 0), (2, 3), (2, 7)) for stop in (0, 7)}


def test_selection_prioritizes_all_venues_then_holding_and_vetoes_liquidation():
    rows = (
        months("unsafe", [3, 3], 0, liquidated={(0, 1, "okx")})
        + months("unchecked", [2, 2], 1, silent={(1, 3, "bitfinex")})
        + months("high_return", [1, 1], 30)
        + months("shorter_hold", [Fraction(1, 100), Fraction(1, 10)], 20)
    )
    ranking = summaries(rows, (0, 1, 2))
    assert [item["candidate"] for item in ranking] == [
        "shorter_hold:long",
        "high_return:long",
        "unchecked:long",
        "unsafe:long",
    ]
    assert ranking[2]["venue_months_with_close_by_venue"]["bitfinex"] == 1
    assert ranking[0]["mean_monthly_nav_return_lower"] == "11/200"


def test_fold_ranks_only_earlier_months_and_cash_does_not_force_a_pick():
    rows = months("quiet", [0, 2, 1], 10, silent={(0, 0, "gate"), (0, 0, "xt")}) + months(
        "checked", [0, -1, 100], 20, silent={(1, 1, "okx")}
    )
    schedule, decisions = choose_schedule(rows, (0, 1, 2, 3), 1, "long")
    assert schedule == [
        {"start_ms": 1, "config_id": "checked"},
        {"start_ms": 2, "config_id": "cash"},
    ]
    assert decisions[0]["training_ranking"][0]["mean_monthly_nav_return_lower"] == "0"
