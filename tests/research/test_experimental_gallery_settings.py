"""The depth and trader comparisons override different controls of their templates."""

from typing import Any
from unittest.mock import patch

import pytest
import streamlit as st

from scripts import results_gallery_view as view
from scripts.leader_execution_audit import _MR_DEFAULTS, check_execution_settings
from scripts.run_venue_funding import TP_POLICY
from scripts.tp_adaptive_panel import VENUES

Row = dict[str, Any]


def _case(spacing: str, *, all_quotes: bool = False, half: bool = False) -> tuple[Row, Row, Row]:
    depth = spacing == "narrow"
    wallets = dict.fromkeys(VENUES, "1000")
    wallets["gate"] = "4000"
    plan: Row = dict(selection_review_minutes=60, grid_buy_policy_v2="skip", single_daily_v1=True)
    plan["all_quote_listings_v1" if all_quotes else "usdt_listings_v1"] = True
    selection: Row = dict(top_k=220, score="protected", weight="fixed")
    if not half:
        selection["one_per_venue"] = True
    policy: Row = dict(
        spacing=spacing,
        lower_entry=True,
        confirm_minutes=15,
        trail_minutes=5,
        trail_minimum=True,
        cap_reentry=True,
        carry_gaps=True,
    )
    if depth:
        plan["windows_features_v1"] = {"path": "windows"}
        policy.update(
            sigma_days=90,
            wick_days=60,
            wick_rank=True,
            wick_signal="either",
            local_tp="fixed",
            lift_open_grid=True,
        )
        selection["research_depth_v1"] = dict(cap=50, listing_weight=25)
    else:
        plan["abn_features_v1"] = {"path": "scores"}
        policy.update(
            listings=True,
            venue_mean=half,
            venue_half=half,
            review_minutes=1440,
            score="abn_eqb" if half else "abn10",
            local_tp="half",
        )
    common = dict(
        id="test",
        step_pct="3" if depth else "10",
        tp_pct="8" if depth else "10",
        grid_depth_pct="60",
        exchange_tp_pct="5",
        global_tp_pct="3",
        prepost_full_grid_v1=True,
        independent_minute_tp_cycles_v1=True,
        tp_freshness_v1=TP_POLICY,
        equity_tp_v1=True,
    )
    cfg = dict(common, portfolio_selection_v1=selection, mr_v1=policy, venue_funding_v1=wallets)
    step = "3" if depth else "30"
    result = dict(
        selection,
        score=policy.get("score", "protected"),
        funding_order="score_cost_sha256",
        cycle_step_counts={step: 1},
        cycle_level_counts={step: 2},
    )
    if depth:
        result["research_depth_v1"] = dict(
            selection["research_depth_v1"],
            admitted=[0, 0, 0, 0, 1, 0, 0],
            orders=[0, 0, 0, 0, 2, 0, 0],
        )
    if half:
        result.update(top_k=None, venue_half=True)
    frame = dict(
        common,
        portfolio_selection=result,
        mr_v1=_MR_DEFAULTS | policy,
        resting_grid_buys_v1=184,
        venue_funding_v1={v: {"initial": x} for v, x in wallets.items()},
        grid_buy_policy_v2="skip",
        single_daily_v1=True,
        selection_review_minutes=1440 if not depth else 60,
    )
    return cfg, frame, plan


def _rules(cfg: Row, plan: Row) -> str:
    params = dict(cfg, **plan, listing_days_v1=30, funding_policy="По спросу")
    with (
        patch.object(st, "expander"),
        patch.object(st, "write") as write,
        patch.object(st, "caption"),
        patch.object(st, "json"),
    ):
        view.rules({"parameters": params})
    return " ".join(call.args[0] for call in write.call_args_list)


def test_depth_and_unchanged_control() -> None:
    cfg, frame, plan = _case("narrow")
    check_execution_settings(cfg, frame, plan, freshness=TP_POLICY)
    text = _rules(cfg, plan)
    assert "Шаг BUY 3%" in text and "Глубина BUY 10–50%" in text
    assert "Вес листингов 25%, места в топе 75%" in text and "Базовый TP монеты 8%" in text
    assert "Шаг BUY меняется" not in text and "4% при одной" not in text
    assert "Глубина BUY 60%" not in text
    assert "контрольной конфигурации S00" in text
    trial = frame["portfolio_selection"]["research_depth_v1"]
    trial["orders"][4] = 3
    with pytest.raises(ValueError, match="depth admissions"):
        check_execution_settings(cfg, frame, plan, freshness=TP_POLICY)
    trial["orders"][4] = 2
    trial["listing_weight"] = 75
    with pytest.raises(ValueError, match="depth settings"):
        check_execution_settings(cfg, frame, plan, freshness=TP_POLICY)
    del cfg["portfolio_selection_v1"]["research_depth_v1"]
    with pytest.raises(ValueError):
        check_execution_settings(cfg, frame, plan, freshness=TP_POLICY)
    del frame["portfolio_selection"]["research_depth_v1"]
    check_execution_settings(cfg, frame, plan, freshness=TP_POLICY)
    assert "4% при одной паре" in _rules(cfg, plan)


def test_static_depth_does_not_use_rank_or_listings() -> None:
    cfg, frame, plan = _case("narrow")
    for data in (cfg["portfolio_selection_v1"], frame["portfolio_selection"]):
        data["research_depth_v1"].update(cap=40, listing_weight=-1)
    check_execution_settings(cfg, frame, plan, freshness=TP_POLICY)
    text = _rules(cfg, plan)
    assert "Глубина BUY 40%" in text and "Вес листингов" not in text
    frame["portfolio_selection"].update(cycle_step_counts={"4": 1}, cycle_level_counts={"4": 2})
    with pytest.raises(ValueError, match="depth settings"):
        check_execution_settings(cfg, frame, plan, freshness=TP_POLICY)


@pytest.mark.parametrize("all_quotes", [False, True])
def test_eqb30_is_not_the_50_percent_ladder(all_quotes: bool) -> None:
    cfg, frame, plan = _case("eqb30", all_quotes=all_quotes)
    check_execution_settings(cfg, frame, plan, freshness=TP_POLICY)
    text = _rules(cfg, plan)
    assert "Шаг BUY 10–30%" in text and "При P ≥ 5 шаг равен 10%" in text
    assert "50%" not in text and "TP монеты = A × (1 + s/2)" in text
    assert "Топ-220" in text and "1440 мин." in text
    assert ("с любой котировкой" if all_quotes else "пар актива к USDT") in text
    frame["portfolio_selection"].update(cycle_step_counts={"35": 1}, cycle_level_counts={"35": 2})
    with pytest.raises(ValueError, match="ABN grid"):
        check_execution_settings(cfg, frame, plan, freshness=TP_POLICY)


def test_abn_half_and_venue_average_are_explicit() -> None:
    cfg, frame, plan = _case("eqb50", all_quotes=True, half=True)
    check_execution_settings(cfg, frame, plan, freshness=TP_POLICY)
    text = _rules(cfg, plan)
    assert "Шаг BUY 10–50%" in text and "При P ≥ 9 шаг равен 10%" in text
    assert "на каждой бирже отдельно" in text and "Биржевой TP по среднему шагу" in text
    assert "Топ-220" not in text and "Биржевой TP 5%" not in text
    for data in (cfg, frame):
        data["mr_v1"]["trail_minimum"] = 1
    with pytest.raises(ValueError, match="ABN grid"):
        check_execution_settings(cfg, frame, plan, freshness=TP_POLICY)


def test_abn_rejects_different_wallets_or_conflicting_listing_sources() -> None:
    cfg, frame, plan = _case("eqb50")
    plan["all_quote_listings_v1"] = True
    with pytest.raises(ValueError, match="ABN grid"):
        check_execution_settings(cfg, frame, plan, freshness=TP_POLICY)
    del plan["usdt_listings_v1"]
    check_execution_settings(cfg, frame, plan, freshness=TP_POLICY)
    frame["venue_funding_v1"]["gate"]["initial"] = "3999"
    with pytest.raises(ValueError, match="experimental grid controls"):
        check_execution_settings(cfg, frame, plan, freshness=TP_POLICY)
