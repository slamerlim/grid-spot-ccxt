"""Publication boundaries for the single-strategy minute SELL panel."""

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import streamlit as st

from scripts import publish_stability_gallery as publish
from scripts import research_sweep as run
from scripts import results_gallery_view as view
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
