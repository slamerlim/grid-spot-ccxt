"""Exercise the declared MR variants together, including the two review clocks."""

from pathlib import Path

import pytest

from scripts import mr_defense as study
from scripts import research_sweep as run
from scripts.leader_execution_audit import check_execution_settings
from scripts.mr_study import Row
from scripts.research_sweep_binary import engine_results

from .test_mr_rank90 import control
from .test_research_sweep_gap_policy import engine as engine
from .test_sweep_mr_ladder import _review_plan


def template() -> Row:
    return dict(
        control(),
        portfolio_selection_v1=dict(
            score="protected", weight="fixed", top_k=220, one_per_venue=True
        ),
    )


def test_defense_design_and_stress_are_matched() -> None:
    ref = template()
    original = study.variants(ref)
    assert len({c["id"] for c in original}) == 16
    assert [c["mr_v1"].get("review_minutes", 60) for c in original] == [60] * 14 + [1440] * 2
    assert [c["mr_v1"]["wick_days"] for c in original] == [30] * 4 + [7, 14, 14, 60] + [30] * 8
    assert [c["mr_v1"]["spacing"] for c in original].count("narrow5") == 2
    for i, c in enumerate(original, 1):
        assert c["venue_funding_v1"] == ref["venue_funding_v1"]
        assert ("one_per_venue" not in c["portfolio_selection_v1"]) == (i in (11, 12, 13, 14, 16))
    for first in original:
        for second in original:
            pair = [first["id"], second["id"]]
            if first == second:
                with pytest.raises(ValueError, match="distinct"):
                    study.stress_variants(original, pair)
                continue
            cases = study.stress_variants(original, pair)
            assert len(cases) == 4
            for c, parent, side in zip(
                cases, [first, first, second, second], ["buy", "sell"] * 2, strict=True
            ):
                assert c == dict(
                    parent,
                    id=f"{parent['id']}-{side}-oc",
                    mr_v1=parent["mr_v1"] | {side + "_open_close_only": True},
                )
    assert ref == template()


def test_mixed_clocks_and_stress_match_independent_replays(engine: Path, tmp_path: Path) -> None:
    plan = _review_plan(tmp_path, "abn10", 7, 1440, False)
    cfg = plan["configurations"][0]
    cfg["id"] = study.CONTROLS[0]
    for k in ("review_minutes", "venue_half", "score"):
        cfg["mr_v1"].pop(k)
    candidates = study.variants(cfg)
    stress = study.stress_variants(candidates, [candidates[0]["id"], candidates[-1]["id"]])
    for label, arms in (
        ("ratings", candidates[:8]),
        ("selection", candidates[8:]),
        ("stress", stress),
    ):
        job = dict(plan, configurations=arms, threads=3)
        out = tmp_path / label
        job["output_dir"] = str(out / "engine")
        summary = run.engine_run(engine, job, out)["summary"]
        for one, frame in zip(arms, engine_results(out / "engine", summary), strict=True):
            check_execution_settings(one, frame, job, freshness="last_known_capped")
            single = dict(job, configurations=[one], threads=1)
            if one["mr_v1"].get("score") != "abn10":
                del single["abn_features_v1"]
            individual = tmp_path / label / one["id"]
            single["output_dir"] = str(individual / "engine")
            receipt = run.engine_run(engine, single, individual)["summary"]
            (result,) = engine_results(individual / "engine", receipt)
            assert result == frame
