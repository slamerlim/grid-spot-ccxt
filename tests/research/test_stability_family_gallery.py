"""Verified cards for four independent LIMIT leader families."""

from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

import pytest
import streamlit as st

from scripts import publish_stability_gallery as gallery
from scripts import research_sweep as run
from scripts import results_gallery_view as view
from scripts import stability_search as search
from scripts.results_gallery import counterpart
from scripts.stability_families import ARMS, FamilyArm

from .test_stability_gallery import _study


def test_family_publication_pairs_only_matching_strategy_and_period(tmp_path: Path) -> None:
    schema = "grid-stability-v14"
    _study(tmp_path, schema)
    title, _, _ = gallery.STUDIES[schema]
    _, _, _, study, cases = gallery._read(tmp_path)
    assert len(study["packets"]) == 16
    assert len(cases) == 48
    for c in cases.values():
        arm = ARMS[c["number"] - 1]
        assert c["scenario"] == f"{arm.family}/{c['months']}m/{c['order']}"
        other = counterpart(
            dict(study=title, scenario=c["scenario"], price_order=c["order"], cid=c["id"])
        )
        assert other is not None and cases[other]["id"] == c["id"] == arm.config()["id"]
        assert cases[other]["months"] == c["months"]
        assert cases[other]["order"] != c["order"]


@pytest.mark.parametrize("arm", ARMS, ids=lambda a: a.family)
def test_family_card_uses_own_review_and_actual_buy_limit(arm: FamilyArm) -> None:
    cfg = arm.config()
    bar = 30 if arm.number <= 6 else 15
    review = (120, 120, 60, 60, 60, 60, 15, 15, 15, 60, 60, 30)[arm.number - 1]
    cap = arm.number in (2, 5, 8, 11)
    plan = dict(
        selection_review_minutes=min(60, review),
        observed_bars_v1=True,
        grid_buy_policy_v2="skip",
        release_closed_pairs_on_venue_tp_v1=True,
        release_closed_pairs_on_global_tp_v1=True,
        reprice_sell_on_new_minute_v1=True,
    )
    summary = dict(
        selection_bar_minutes=bar, selection_review_minutes=plan["selection_review_minutes"]
    )
    frame = dict(cfg, portfolio_selection=cfg["portfolio_selection_v1"])
    for field in ("step_pct", "tp_pct", "exchange_tp_pct", "global_tp_pct", "grid_depth_pct"):
        frame[field] = str(Fraction(cfg[field])) + "/1"
    if review == 120:
        frame["selection_review_minutes"] = review
    params = gallery._parameters(arm, cfg, frame, plan, summary)
    params["buy_floor_pct"] = frame["grid_depth_pct"]
    with patch.object(st, "expander"), patch.object(st, "write") as write, patch.object(st, "json"):
        view.rules({"parameters": params})
    text = " ".join(call.args[0] for call in write.call_args_list)
    assert f"Интервал свечей для рейтинга — {bar} мин." in text
    assert f"Интервал пересмотра рейтинга — {review} мин." in text
    assert "Новый цикл TP начинается сразу" in text and "Резервируем по месту" in text
    assert "непустые интервалы" in text
    assert ("3 исполненных докупки" in text) is cap
    assert f"Глубина BUY {cfg['grid_depth_pct']}%" in text
    assert f"TP монеты {Fraction(cfg['tp_pct'])}%" in text

    for mismatch in (
        {"max_additions_v1": 2},
        {"selection_review_minutes": 45},
        {"grid_depth_pct": "35/1"},
    ):
        with pytest.raises(ValueError, match="settings differ"):
            gallery._parameters(arm, cfg, {**frame, **mismatch}, plan, summary)


@pytest.mark.parametrize("iteration,size", [(1, 10), (23, 16)])
def test_search_publications_keep_the_iteration_and_actual_roster(
    tmp_path: Path, iteration: int, size: int
) -> None:
    base = search.settings(ARMS[7].config(), 15, 15, 1)
    arms = tuple(
        search.SearchArm(iteration, i, "Q08", dict(base, top=20 + i)) for i in range(1, size + 1)
    )
    # This iteration only uses one ranking interval, hence four packets.
    with patch.dict(gallery.STUDIES, {search.SCHEMA: ("fixture", "", arms)}):
        _study(tmp_path, search.SCHEMA)
    manifest = tmp_path / "study.json"
    study = run.read_json(manifest)
    study["iteration"] = iteration
    study["arms"] = [dict(family=a.family, parent=a.parent, settings=a.settings) for a in arms]
    run.write_json(manifest, study)
    proof = tmp_path / "verified/verified.json"
    run.write_json(proof, dict(run.read_json(proof), study=run.sha256(manifest)))
    status = tmp_path / "status.json"
    run.write_json(status, dict(run.read_json(status), receipt=run.sha256(proof)))

    _, _, _, data, cases = gallery._read(tmp_path)
    title, prefix, roster = gallery._study_meta(data)
    assert roster == arms and len(cases) == 4 * size
    assert len(data["packets"]) == 4 and f"I{iteration:02d}" in title
    for row in cases.values():
        arm = arms[row["number"] - 1]
        assert f"{prefix}{arm.number:02d}" == arm.family
        assert row["scenario"] == f"{arm.family}/{row['months']}m/{row['order']}"
    with pytest.raises(ValueError):
        gallery._study_meta(dict(data, iteration=iteration + 1))
