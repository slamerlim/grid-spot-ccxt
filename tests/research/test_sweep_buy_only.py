"""Fixed local exits and independent ranks for the approved BUY ladders."""

from fractions import Fraction as F
from pathlib import Path

import pytest

from scripts.leader_execution_audit import _check_mr

from .test_leader_prepost import _result
from .test_market_rule_execution import check_restart
from .test_research_sweep_gap_policy import engine as engine
from .test_research_sweep_gap_policy import source
from .test_stability_ladder import fills
from .test_sweep_mr_ranked_funding import _funded
from .test_sweep_mr_windows import _windows
from .test_sweep_portfolio_selection import feature_file, observation


@pytest.mark.parametrize("cap", [4, 5, 7, 10])
@pytest.mark.parametrize("half", [False, True])
def test_fixed_sell_at_different_buy_ranks(
    engine: Path, tmp_path: Path, half: bool, cap: int
) -> None:
    # The best market has seven listings. Both it and the one-listing
    # runner-up cross exactly one BUY level, even for the widest ladder.
    scores = {"AAA": [0.6], "BBB": [0.1], "CCC": [0.2], "MMM": [0.9]}
    markets = [
        source(tmp_path / "prices", "gate", k, [100, (99 - cap if k == "AAA" else 96), 112])
        for k in sorted(scores)
    ]
    plan = _funded(tmp_path, markets, scores, half)
    cfg = plan["configurations"][0]
    cfg["venue_funding_v1"] = {"gate": "10000"}
    cfg["mr_v1"].update(spacing="ranked", max_step_pct=cap, local_tp="fixed")
    plan["selection_features"] = feature_file(
        tmp_path / "base.bin",
        markets,
        {
            m["id"]: [observation(scores[k][0], pairs=7 if k == "MMM" else 1)]
            for m, k in zip(markets, sorted(scores), strict=True)
        },
    )
    _windows(tmp_path, plan, {}, bytes(len(markets) * 24 * 16))
    row = _result(engine, plan, tmp_path / "full")
    _check_mr(cfg, row, plan)
    trades = fills(tmp_path / "full")
    assert len(trades) == 4
    for symbol, step in (("AAA", cap), ("MMM", 3)):
        pair = [t for t in trades if t["source_id"] == f"gate:{symbol}/USDT"]
        assert [t["side"] for t in pair] == ["BUY", "SELL"]
        assert F(pair[0]["price"]) == 100 - step
        assert F(pair[1]["price"]) == (100 - step) * F("1.08")
    check_restart(engine, tmp_path, plan, row, stop=2)


def test_venue_rank_frozen_across_review_and_restart(engine: Path, tmp_path: Path) -> None:
    scores = {
        "AAA": [0.9, 0.6],
        "BBB": [0.6, 0.9],
        "CCC": [0.2] * 2,
        "DDD": [0.1] * 2,
        "XXX": [0.8] * 2,
        "ZZZ": [0.3] * 2,
    }
    markets = [
        source(
            tmp_path / "prices", "gate" if k < "X" else "okx", k, [100, 89, 90, 90], [0, 1, 60, 61]
        )
        for k in sorted(scores)
    ]
    plan = _funded(tmp_path, markets, scores, True)
    cfg = plan["configurations"][0]
    cfg["venue_funding_v1"] = {"gate": "10000", "okx": "10000"}
    cfg["mr_v1"].update(spacing="ranked", max_step_pct=10, local_tp="fixed")
    row = _result(engine, plan, tmp_path / "full")
    _check_mr(cfg, row, plan)
    selected = row["portfolio_selection"]["end_selected"]
    assert len({r["funding_rank"] for r in selected}) == 3
    assert {
        r["source_id"]: (
            r["step_rank"],
            r["step_count"],
            r["cycle_rank"],
            r["cycle_count"],
            F(r["cycle_step_pct"]),
        )
        for r in selected
    } == {
        "gate:AAA/USDT": (2, 2, 1, 2, F(7)),
        "gate:BBB/USDT": (1, 2, 2, 2, F(10)),
        "okx:XXX/USDT": (1, 1, 1, 1, F(7)),
    }
    check_restart(engine, tmp_path, plan, row, stop=3)


@pytest.mark.parametrize("target", [4, 6, 8])
@pytest.mark.parametrize("half", [False, True])
def test_minute_summary_after_two_buys(
    engine: Path, tmp_path: Path, target: int, half: bool
) -> None:
    from math import ceil

    # One SELL for the entire basket at the tick-rounded average times the
    # configured multiplier, through a period of constant, non-crossing quotes.
    scores = {"AAA": [0.9], "BBB": [0.2]}
    markets = [
        source(
            tmp_path / "prices", "gate", k, [100, 91, 91, 91, 99, 111] if k == "AAA" else [100] * 6
        )
        for k in sorted(scores)
    ]
    plan = _funded(tmp_path, markets, scores, half)
    cfg = plan["configurations"][0]
    cfg["mr_v1"]["local_tp"] = "fixed"
    cfg["tp_pct"] = str(target)
    plan["minute_balances_v1"] = True
    row = _result(engine, plan, tmp_path / "full")
    _check_mr(cfg, row, plan)
    buys = [F(t["price"]) for t in fills(tmp_path / "full") if t["side"] == "BUY"]
    assert len(buys) == 2
    (sale,) = [t for t in fills(tmp_path / "full") if t["side"] == "SELL"]
    assert F(sale["price"]) == F(ceil(sum(buys) * (100 + target) / 2), 100)
    check_restart(engine, tmp_path, plan, row, stop=3)
    assert (tmp_path / "full/engine/minutes.bin.zst").read_bytes() == (
        tmp_path / "resume/engine/minutes.bin.zst"
    ).read_bytes()
