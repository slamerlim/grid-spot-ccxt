"""Publication boundaries for the single-strategy minute SELL panel."""

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import streamlit as st

from scripts import publish_stability_gallery as publish
from scripts import research_sweep as run
from scripts import results_gallery_view as view
from scripts.research_daily import checked_signals
from scripts.results_gallery import counterpart
from scripts.run_global_tp_release import ORDERS, save_binary
from scripts.stability_top_leaders import ARMS, TopArm


def _study(root: Path, schema: str = "grid-stability-v11", *, duplicate: bool = False) -> None:
    directory = root / "verified"
    directory.mkdir()
    arms = publish.STUDIES[schema][2]
    groups = sorted({a.group for a in arms})
    windows = [(n, o) for n in (12, 24) for o in ORDERS]
    packets = [f"{n}-{o}-{g}" for n, o in windows for g in groups]
    study = dict(
        schema=schema,
        packets=packets,
        configurations=[a.config() for a in arms],
    )
    run.write_json(root / "study.json", study)
    rows = [
        dict(id=a.config()["id"], number=a.number, months=n, order=o)
        for a in arms
        for n, o in windows
    ]
    if duplicate:
        rows[-1] = rows[0]
    save_binary(directory / "ranking.bin", dict(cases=rows))
    meta = dict(
        study=run.sha256(root / "study.json"),
        trajectories=len(rows),
        receipts=dict.fromkeys(packets, "0" * 64),
        files={"ranking.bin": run.sha256(directory / "ranking.bin")},
    )
    run.write_json(directory / "verified.json", meta)
    run.write_json(
        root / "status.json",
        dict(
            status="COMPLETE",
            receipt=run.sha256(directory / "verified.json"),
            verified_rows=len(rows),
        ),
    )


@pytest.mark.parametrize(
    "schema,prefix,size",
    [
        ("grid-stability-v11", "M", 56),
        ("grid-stability-v12", "N", 40),
        ("grid-stability-v13", "P", 48),
    ],
)
def test_minute_rows_pair_by_original_period_and_exact_release_policy(
    tmp_path: Path, schema: str, prefix: str, size: int
) -> None:
    _study(tmp_path, schema)
    _, _, _, study, cases = publish._read(tmp_path)
    title = publish.STUDIES[study["schema"]][0]
    assert len(cases) == size
    for row in cases.values():
        other = counterpart(
            dict(study=title, scenario=row["scenario"], price_order=row["order"], cid=row["id"])
        )
        assert other is not None and cases[other]["order"] != row["order"]
        assert cases[other]["months"] == row["months"] and cases[other]["id"] == row["id"]
        assert row["scenario"].startswith(f"{prefix}{row['number']:02d}/")
        assert row["id"].endswith("-independent") is (prefix in ("N", "P"))
    (tmp_path / "verified/ranking.bin").write_bytes(b"damaged")
    with pytest.raises(ValueError):
        publish._read(tmp_path)


def test_no_catalog_update_from_incomplete_or_repeated_study(tmp_path: Path) -> None:
    pointer = tmp_path / "untouched"
    run.write_json(tmp_path / "status.json", {"status": "RUNNING"})
    with pytest.raises(ValueError, match="not verified"):
        publish.publish(tmp_path, commit=True, pointer=pointer)
    _study(tmp_path, duplicate=True)
    with pytest.raises(ValueError, match="unmatched ranking"):
        publish.publish(tmp_path, commit=True, pointer=pointer)
    assert not pointer.exists()


def test_empty_reset_control_only_displays_exits_with_positions() -> None:
    scopes = ["total", "gate"]
    starts = [(0, "gate"), (1000, "total"), (60000, "total"), (61000, "gate")]
    cycles: dict[str, Any] = {
        "global": {"completed_count": 1, "exiting": False},
        "independent_minute_tp_cycles_v1": True,
        "empty_reset_control_v1": True,
        "monthly_tp_signals_v1": [[0, [1, 1]], [60000, [1, 1]]],
        "tp_exit_episodes_v1": [
            dict(start_ms=t, scope=s, original=int(t in (1000, 61000)), remaining=0)
            for t, s in starts
        ],
    }
    edges = [0, 60000, 120000]
    assert checked_signals(scopes, starts, edges, cycles)["global_tp"] == [1, 1]
    data = checked_signals(scopes, starts, edges, cycles, exits_only=True)
    assert data["global_tp"] == [1, 0] and data["venues"] == {"gate": [0, 1]}
    assert data["starts_utc"] == {"total": [1000], "gate": [61000]}
    with pytest.raises(ValueError, match="differ from recorded exits"):
        checked_signals(scopes, starts[1:], edges, cycles, exits_only=True)


def test_full_grid_does_not_show_legacy_delay() -> None:
    params = dict(grid_buy_policy_v2="skip", prepost_full_grid_v1=True)
    with patch.object(st, "expander"), patch.object(st, "write") as write, patch.object(st, "json"):
        view.rules({"parameters": params})
    text = " ".join(call.args[0] for call in write.call_args_list)
    assert "Сетку BUY выставляем заранее" in text
    assert "со следующей минуты" not in text


def test_weighted_grid_shows_the_actual_step_policy() -> None:
    from scripts.equity_variants import grid_weight_variants

    control = dict(
        id="control",
        step_pct="3",
        prepost_full_grid_v1=True,
        portfolio_selection_v1=dict(weight="fixed", top_k=180, score="protected"),
    )
    grid = grid_weight_variants(control)
    assert [cfg["id"] for cfg in grid] == ["control-fixed", "control-raw", "control-sqrt"]
    for cfg, label in zip(grid, ("Шаг BUY 3%", "вес E × P", "вес √(E × P)"), strict=True):
        with (
            patch.object(st, "expander"),
            patch.object(st, "write") as write,
            patch.object(st, "json"),
        ):
            view.rules({"parameters": cfg})
        text = " ".join(call.args[0] for call in write.call_args_list)
        assert label in text
        assert ("Шаг BUY 3%" in text) == (cfg["id"] == "control-fixed")


@pytest.mark.parametrize(
    ("local_tp", "formula"),
    [
        ("half", "A × (1 + s/2)"),
        ("step", "A × (1 + s)"),
        ("double", "A × (1 + 2s)"),
        ("recover", "A / (1 − s)"),
    ],
)
def test_mr_gallery_describes_effective_grid_and_daily_venue_selection(
    local_tp: str, formula: str
) -> None:
    params = dict(
        step_pct="2.0",
        tp_pct="8.0",
        exchange_tp_pct="5.0",
        global_tp_pct="3",
        buy_floor_pct="60",
        mr_v1=dict(
            listings=True,
            lower_entry=True,
            trail_minutes=5,
            confirm_minutes=15,
            local_tp=local_tp,
            venue_half=True,
            venue_mean=True,
            score="abn_eqb",
        ),
        portfolio_selection_v1=dict(weight="fixed", top_k=220, score="protected"),
        selection_bar_minutes=15,
        selection_review_minutes=1440,
        reprice_sell_on_new_minute_v1=True,
        grid_buy_policy_v2="skip",
        prepost_full_grid_v1=True,
        equity_tp_v1=True,
    )
    with (
        patch.object(st, "expander"),
        patch.object(st, "write") as write,
        patch.object(st, "caption"),
        patch.object(st, "json") as settings,
    ):
        view.rules({"parameters": params})
    text = " ".join(call.args[0] for call in write.call_args_list)
    for phrase in (
        "Шаг BUY 10–50%",
        f"TP монеты = {formula}",
        "Биржевой TP по среднему шагу",
        "Глобальный TP 3%",
        "на один шаг ниже",
        "5 мин. подряд",
        "подтверждения 15 мин.",
        "00:00 UTC",
        "90 полных суток",
        "10–50% по P",
        "на каждой бирже отдельно",
        "50%",
        "округляем вверх",
        "Нулевая оценка",
    ):
        assert phrase in text
    for stale in (
        "Шаг BUY 2%",
        "TP монеты 8%",
        "Биржевой TP 5%",
        "Топ-220",
        "protected",
        "по общему рейтингу",
        "Интервал свечей для рейтинга",
    ):
        assert stale not in text
    assert settings.call_args.args[0] == params


def test_mr_gallery_separates_daily_abn_from_hourly_review_and_fixed_trading_step() -> None:
    params = dict(
        step_pct="2",
        tp_pct="8",
        exchange_tp_pct="5",
        mr_v1={"score": "abn10"},
        portfolio_selection_v1=dict(
            weight="fixed", top_k=220, score="protected", one_per_venue=True
        ),
        selection_bar_minutes=15,
        selection_review_minutes=60,
    )
    with (
        patch.object(st, "expander"),
        patch.object(st, "write") as write,
        patch.object(st, "caption"),
        patch.object(st, "json"),
    ):
        view.rules({"parameters": params})
    text = " ".join(call.args[0] for call in write.call_args_list)
    assert "Шаг BUY 2% · TP монеты 8% · Биржевой TP 5%" in text
    assert "на всё окно — 10%" in text and "Топ-220" in text and "Резервируем по месту" in text
    assert "Интервал пересмотра рейтинга — 60 мин." in text
    assert all(s not in text for s in ("protected", "10–50%", "поднимаем сетку", "подтверждения"))


@pytest.mark.parametrize(("half", "review"), [(True, 60), (True, 1440), (False, 1440)])
def test_mr_gallery_shows_actual_review_clock(half: bool, review: int) -> None:
    selection: dict[str, Any] = dict(top_k=220, weight="fixed", score="protected")
    if not half:
        selection["one_per_venue"] = True
    params = dict(
        portfolio_selection_v1=selection,
        selection_review_minutes=60,
        mr_v1=dict(
            review_minutes=review,
            venue_half=half,
            score="abn10",
            spacing="narrow",
            wick_signal="either",
            wick_rank=True,
            wick_days=30,
        ),
    )
    with (
        patch.object(st, "expander"),
        patch.object(st, "write") as write,
        patch.object(st, "caption"),
        patch.object(st, "json"),
    ):
        view.rules({"parameters": params})
    text = " ".join(call.args[0] for call in write.call_args_list)
    when = "Каждый час" if review == 60 else "В 00:00 UTC"
    assert "Оценку ABN обновляем в 00:00 UTC" in text
    assert f"{when} проверяем проколы" in text
    assert ("Топ-220" in text) is not half
    if half:
        assert f"{when} на каждой бирже отдельно выбираем лучшие 50%" in text
    else:
        assert "Интервал пересмотра рейтинга — 1440 мин." in text
        assert "Резервируем по месту" in text


@pytest.mark.parametrize("archived", [False, True])
def test_historical_buy_delay_is_only_described_for_affected_runs(archived: bool) -> None:
    params: dict[str, Any] = dict(grid_buy_policy_v2="skip")
    if archived:
        params["delay_buy_1m_v1"] = True
    with (
        patch.object(st, "expander"),
        patch.object(st, "write") as write,
        patch.object(st, "json") as settings,
    ):
        view.rules({"parameters": params})
    text = " ".join(call.args[0] for call in write.call_args_list)
    assert ("со следующей минуты" in text) is archived
    assert "delay_buy_1m_v1" not in settings.call_args.args[0]
    assert ("delay_buy_1m_v1" in params) is archived


@pytest.mark.parametrize("release,independent", [(True, False), (False, False), (True, True)])
def test_minute_rules_distinguish_buy_lock_from_sell_repricing(
    release: bool, independent: bool
) -> None:
    params: dict[str, Any] = dict(
        grid_buy_policy_v2="skip",
        release_closed_pairs_on_venue_tp_v1=release,
        release_closed_pairs_on_global_tp_v1=True,
        reprice_sell_on_scope_tp_v1=True,
        reprice_sell_on_new_minute_v1=True,
        independent_minute_tp_cycles_v1=independent,
    )
    with patch.object(st, "expander"), patch.object(st, "write") as write, patch.object(st, "json"):
        view.rules({"parameters": params})
    text = " ".join(call.args[0] for call in write.call_args_list)
    assert "цена такого SELL сохраняется" not in text
    assert "новой минуты UTC" in text and "строго выше лимита" in text
    assert "SELL перевыставляется" in text
    assert ("Новый цикл TP начинается сразу" in text) is independent
    assert ("Остатки прежнего глобального выхода" in text) is independent
    assert ("на этой бирже заблокированы" in text) is not release
    assert ("после биржевого tp пустые" in text.lower()) is release


@pytest.mark.parametrize("arm", ARMS, ids=lambda a: a.family)
def test_top_leader_rules_show_both_intervals_and_selection_policy(arm: TopArm) -> None:
    params = dict(
        arm.config(),
        selection_bar_minutes=15,
        selection_review_minutes=arm.review,
        observed_bars_v1=arm.observed,
        reprice_sell_on_new_minute_v1=True,
        release_closed_pairs_on_venue_tp_v1=True,
        grid_buy_policy_v2="skip",
    )
    with patch.object(st, "expander"), patch.object(st, "write") as write, patch.object(st, "json"):
        view.rules({"parameters": params})
    text = " ".join(call.args[0] for call in write.call_args_list)
    assert f"Топ-{arm.top} для открытия BUY" in text
    assert "Интервал свечей для рейтинга — 15 мин." in text
    assert f"Интервал пересмотра рейтинга — {arm.review} мин." in text
    assert ("непустые интервалы" in text) is arm.observed
    assert ("полностью покрытые интервалы" in text) is not arm.observed
    assert ("Резервируем по месту" in text) is arm.seats
    assert ("без резерва для бирж" in text) is not arm.seats


def test_observed_venue_coverage_and_sell_wait_include_terminal_costs() -> None:
    frame: dict[str, Any] = dict(
        id="test",
        trade_hash="a" * 64,
        aggregate_cycles=dict(monthly_trade_days_v1=[[0, [[3, 2]]]]),
        venues=[dict(venue="xt", buy_count=2, sell_count=1)],
    )
    result: dict[str, Any] = dict(
        id="test",
        trade_hash="a" * 64,
        months=24,
        venues=dict(xt=dict(buy=2, sell=1, sell_days=1, active=1, days=166, available=7)),
    )
    assert publish._activity(frame, result, ["xt"]) == dict(
        xt=dict(active_days=2, available_days=166, months=1, available_months=7, sell_days=1)
    )
    result["venues"]["xt"]["days"] = 1
    with pytest.raises(ValueError, match="activity"):
        publish._activity(frame, result, ["xt"])
    # 3 units waiting one minute, one unit still open after five minutes.
    wait = dict(filled_cost="3", open_cost="1", filled_cost_ms="180000", open_cost_ms="300000")
    assert view.sell_wait_minutes(wait) == 2
    assert view.sell_wait_minutes(dict.fromkeys(wait, "0")) is None


def test_mr_wick_share_includes_only_local_profits() -> None:
    stats = dict(local_pnl="12", wick_pnl="3", local_sells=9, wick_sells=2)
    with (
        patch.object(st, "expander"),
        patch.object(st, "write") as write,
        patch.object(st, "caption"),
        patch.object(st, "json"),
    ):
        view.rules({"parameters": {"mr_wicks_v1": stats}})
    text = " ".join(call.args[0] for call in write.call_args_list)
    assert "2 из 9" in text and "3 USDT" in text and "25,00%" in text


@pytest.mark.parametrize("oc", [True, False])
@pytest.mark.parametrize(
    ("timing", "description"),
    [
        ({}, "на каждой точке свечи без задержки"),
        ({"tp_close_only": True}, "только на закрытии минуты (Close)"),
        ({"confirm_minutes": 15}, "непрерывного подтверждения 15 мин."),
    ],
)
def test_mr_separates_tp_trigger_from_limit_execution(
    oc: bool, timing: dict[str, Any], description: str
) -> None:
    policy = dict(lower_entry=True, trail_minutes=5, wick_minimum=True, carry_gaps=True, **timing)
    if oc:
        policy["open_close_only"] = True
    params = dict(mr_v1=policy, equity_tp_v1=True, reprice_sell_on_new_minute_v1=True)
    with (
        patch.object(st, "expander"),
        patch.object(st, "write") as write,
        patch.object(st, "caption"),
        patch.object(st, "json"),
    ):
        view.rules({"parameters": params})
    lines = [call.args[0] for call in write.call_args_list]
    triggers = [line for line in lines if line.startswith("Биржевой и глобальный TP")]
    assert len(triggers) == 1 and description in triggers[0]
    text = " ".join(lines)
    assert ("только на Open и Close" in text) is oc
    assert ("на следующем Open или Close" in text) is oc
    assert ("На нижней тени свечи" in text) is not oc


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_mr_execution_restricts_only_selected_side(side: str) -> None:
    params = dict(
        mr_v1={"lower_entry": True, "wick_minimum": True, f"{side}_open_close_only": True},
        mr_wicks_v1={"local_pnl": "10", "wick_pnl": "0", "wick_sells": 0, "local_sells": 3},
        reprice_sell_on_new_minute_v1=True,
        selection_bar_minutes=30,
        selection_review_minutes=60,
    )
    with (
        patch.object(st, "expander"),
        patch.object(st, "write") as write,
        patch.object(st, "caption"),
        patch.object(st, "json"),
    ):
        view.rules({"parameters": params})
    text = " ".join(call.args[0] for call in write.call_args_list)
    assert f"{side.upper()} исполняем только на Open и Close" in text
    assert ("на следующем Open или Close" in text) is (side == "sell")
    assert ("На нижней тени свечи" in text) is (side == "sell")
    assert ("На верхней тени свечи" in text) is (side == "buy")
    assert ("списываем начиная с первых покупок" in text) is (side == "buy")
    assert "свечей для рейтинга — 30 мин." in text
    assert "пересмотра рейтинга — 60 мин." in text


def test_mr_card_describes_full_limit_crossings_without_partial_fills() -> None:
    params = dict(
        mr_v1=dict(lower_entry=True, carry_gaps=True),
        mr_wicks_v1={"local_pnl": "10", "wick_pnl": "5", "wick_sells": 1, "local_sells": 3},
    )
    with (
        patch.object(st, "expander"),
        patch.object(st, "write") as write,
        patch.object(st, "caption"),
        patch.object(st, "json"),
    ):
        view.rules({"parameters": params})
    text = " ".join(call.args[0] for call in write.call_args_list)
    assert "весь объём заявки" in text and "все пересечённые уровни BUY" in text
    assert "один минимальный" not in text and "частичное исполнение" not in text


def test_mr_window_card_distinguishes_grid_spacing_and_score_horizons() -> None:
    params = dict(
        step_pct="10.0",
        portfolio_selection_v1=dict(top_k=220, score="protected", weight="fixed"),
        mr_v1=dict(
            spacing="wide", wick_signal="either", wick_rank=True, wick_days=180, sigma_days=90
        ),
    )
    with (
        patch.object(st, "expander"),
        patch.object(st, "write") as write,
        patch.object(st, "caption"),
        patch.object(st, "json"),
    ):
        view.rules({"parameters": params})
    text = " ".join(call.args[0] for call in write.call_args_list)
    assert "нет дополнительного множителя E × P" in text
    for fragment in ("Шаг BUY 10–50%", "за 180 суток", "волатильности берём 90 суток"):
        assert fragment in text


@pytest.mark.parametrize(
    ("spacing", "text_step"),
    [
        ("narrow", "4% при одной паре, иначе 3%"),
        ("narrow5", "5% при одной паре, 4% при двух, далее 3%"),
        ("narrow6", "6% при одной паре, 5% при двух, 4% при трёх, далее 3%"),
        ("narrow7", "Шаг BUY 3–7% по числу пар"),
        ("medium", "Шаг BUY 3–8% по числу пар"),
        ("narrow9", "Шаг BUY 3–9% по числу пар"),
        ("narrow10", "Шаг BUY 3–10% по числу пар"),
        ("single15", "Шаг BUY 15% при одной паре, иначе 3%"),
        ("single20", "Шаг BUY 20% при одной паре, иначе 3%"),
        ("single25", "Шаг BUY 25% при одной паре, иначе 3%"),
        ("single30", "Шаг BUY 30% при одной паре, иначе 3%"),
        ("ramp15", "15% → 10% → 5% → 3%"),
        ("ramp20", "20% → 15% → 10% → 5% → 3%"),
        ("ramp25", "25% → 20% → 15% → 10% → 5% → 3%"),
        ("ramp30", "30% → 25% → 20% → 15% → 10% → 5% → 3%"),
    ],
)
def test_dynamic_step_labels(spacing: str, text_step: str) -> None:
    params = dict(
        step_pct="3.0",
        portfolio_selection_v1=dict(top_k=220, score="protected", weight="fixed"),
        mr_v1=dict(
            spacing=spacing, wick_signal="either", wick_rank=True, wick_days=30, sigma_days=7
        ),
    )
    with (
        patch.object(st, "expander"),
        patch.object(st, "write") as write,
        patch.object(st, "caption"),
        patch.object(st, "json"),
    ):
        view.rules({"parameters": params})
    text = " ".join(call.args[0] for call in write.call_args_list)
    assert text_step in text and "10–50%" not in text
    if spacing.startswith(("single", "ramp")):
        assert "за предыдущие 30 суток" in text
        assert "Шаг BUY 3%" not in text
        assert ("на 5 п. п." in text) == spacing.startswith("ramp")
