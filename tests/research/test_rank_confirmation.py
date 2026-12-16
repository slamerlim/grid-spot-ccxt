from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as run
from scripts.rank_confirm_design import BASES, KNOBS, TRIGGERS, case, choose, screen
from scripts.results_viewer_jobs import _raw_frames
from tests.research.test_rank_exit import fixture
from tests.research.test_research_sweep_gap_policy import START
from tests.research.test_sweep_portfolio_selection import binary, result

__all__ = ["binary"]


def events(work: Path, aid: str) -> list[dict[str, Any]]:
    return [
        r
        for r in _raw_frames(work / "engine/series.bin")
        if r["kind"] == "rank_sell_v1" and r["source_id"] == aid
    ]


@pytest.mark.parametrize(
    ("trigger", "actions", "limit"),
    [
        ("any_departure", ["departure", "armed", "replacement", "fill"], "107"),
        ("confirmed_at_departure", ["departure", "fill"], "108"),
        ("first_confirmed_outside", ["departure", "confirmed", "replacement", "fill"], "107"),
    ],
)
def test_missing_then_fresh(
    tmp_path: Path, binary: Path, trigger: str, actions: list[str], limit: str
) -> None:
    cfg, aid = fixture(
        tmp_path,
        [0, 60, 120, 121, 122],
        [100, 100, 107, 107, 109],
        ["top", "missing", "rank"],
        1,
        "cancel",
    )
    cfg["configurations"][0]["rank_exit_v1"]["trigger"] = trigger
    result(binary, cfg, tmp_path / "run")
    rows = events(tmp_path / "run", aid)
    assert [r["event"] for r in rows] == actions
    assert rows[0]["detail"] == 3
    assert F(rows[-1]["detail"][0]) == F(limit) and rows[-1]["timestamp_ms"] == START + 122 * 60000
    if "confirmed" in actions:
        assert rows[1]["timestamp_ms"] == START + 120 * 60000


def test_return_disarms_and_next_rank_arms(tmp_path: Path, binary: Path) -> None:
    cfg, aid = fixture(
        tmp_path,
        [0, 60, 120, 180, 181],
        [100, 100, 100, 107, 109],
        ["top", "missing", "top", "rank"],
        1,
        "cancel",
    )
    cfg["configurations"][0]["rank_exit_v1"]["trigger"] = "first_confirmed_outside"
    result(binary, cfg, tmp_path / "run")
    rows = events(tmp_path / "run", aid)
    assert [r["event"] for r in rows] == [
        "departure",
        "returned",
        "departure",
        "armed",
        "replacement",
        "fill",
    ]
    assert rows[2]["detail"] == rows[3]["detail"] == 6


@pytest.mark.parametrize("blocks", [2, 3])
def test_waiting_and_confirmed_resume(tmp_path: Path, binary: Path, blocks: int) -> None:
    cfg, aid = fixture(
        tmp_path,
        [0, 60, 120, 180, 181],
        [100, 100, 106, 107, 109],
        ["top", "missing", "rank", "rank"],
        1,
        "ranked",
    )
    cfg["configurations"][0]["rank_exit_v1"]["trigger"] = "first_confirmed_outside"
    cfg.update(balance_statistics="summary", trace=False)
    full = result(binary, cfg, tmp_path / "run")
    stopped, restored = tmp_path / "stop", tmp_path / "resume"
    run.engine_run(
        binary,
        dict(cfg, output_dir=str(stopped / "engine"), stop_after_blocks=blocks),
        stopped,
        expected_codes=(3,),
    )
    restored.mkdir()
    assert result(binary, run.copy_checkpoint(binary, stopped, restored), restored) == full
    assert events(restored, aid) == events(tmp_path / "run", aid)
    assert (restored / "engine/series.bin").read_bytes() == (
        tmp_path / "run/engine/series.bin"
    ).read_bytes()


@pytest.mark.parametrize("scope", ["exchange_tp_pct", "global_tp_pct"])
def test_scope_cancels_waiting(tmp_path: Path, binary: Path, scope: str) -> None:
    cfg, aid = fixture(
        tmp_path, [0, 60, 120, 121], [100, 106, 107, 110], ["top", "missing", "rank"], 1, "cancel"
    )
    cfg["configurations"][0].update({scope: "2"})
    cfg["configurations"][0]["rank_exit_v1"]["trigger"] = "first_confirmed_outside"
    row = result(binary, cfg, tmp_path / "run")
    obs = events(tmp_path / "run", aid)
    assert [r["event"] for r in obs] == ["departure", "scope_takeover", "fill"]
    assert (
        obs[-1]["detail"][1] in ("global", "venue")
        and row["rank_counts"]["reduced_tp_closures"] == 0
    )


def test_any_departure_matches_legacy(tmp_path: Path, binary: Path) -> None:
    cfg, _ = fixture(
        tmp_path, [0, 60, 120], [100, 105, 109], ["top", "missing", "rank"], 1, "ranked"
    )
    old = result(binary, cfg, tmp_path / "run")
    cfg["configurations"][0]["rank_exit_v1"]["trigger"] = "any_departure"
    dst = tmp_path / "audited"
    fresh = result(binary, dict(cfg, output_dir=str(dst / "engine")), dst)
    fresh["rank_exit_v1"].pop("trigger")
    assert fresh == old


def test_stages_have_only_declared_changes() -> None:
    first = {r["id"] for r in screen()}
    assert len(first) == 16
    for f in BASES:
        for k in KNOBS:
            ids = {case(f, k, t)["id"] for t in TRIGGERS}
            assert len(ids) == 3 and ids.isdisjoint(first)
    leaked = {cid: {o: [dict(month="2025-11")] for o in ("ohlc", "olhc")} for cid in first}
    with pytest.raises(ValueError, match="November 2024"):
        choose(leaked)


def test_trigger_audit_bound_to_fills(tmp_path: Path, binary: Path) -> None:
    from scripts.rank_confirm_report import check_events

    cfg, _ = fixture(
        tmp_path, [0, 60, 120, 121], [100, 100, 107, 109], ["top", "missing", "rank"], 1, "cancel"
    )
    cfg.update(balance_statistics="summary", trace=False)
    c = cfg["configurations"][0]
    c["rank_exit_v1"]["trigger"] = "first_confirmed_outside"
    row = result(binary, cfg, tmp_path / "run")
    folder = tmp_path / "run/engine"
    sm = run.read_json(folder / "summary.json")
    ranks = {c["id"]: row["rank_counts"]}
    checked = check_events(folder, sm, [c], ranks)
    assert checked["counts"][c["id"]]["reduced_fills"] == 1
    with (folder / "series.bin").open("ab") as stream:
        stream.write(b"x")
    with pytest.raises(ValueError, match="size"):
        check_events(folder, sm, [c], ranks)


def test_new_mode_keeps_the_already_crossed_sell(tmp_path: Path, binary: Path) -> None:
    cfg, aid = fixture(
        tmp_path, [0, 60, 120], [100, 100, 112], ["top", "missing", "rank"], 1, "ranked"
    )
    cfg["configurations"][0]["rank_exit_v1"]["trigger"] = "first_confirmed_outside"
    result(binary, cfg, tmp_path / "run")
    rows = events(tmp_path / "run", aid)
    assert [r["event"] for r in rows] == ["departure", "confirmed", "fill"]
    assert F(rows[-1]["detail"][0]) == 108 and rows[-1]["detail"][1] == "individual"


@pytest.mark.parametrize("mode,lower", [("other", 1), ("any_departure", 0)])
def test_invalid_sell_trigger_fails(tmp_path: Path, binary: Path, mode: str, lower: int) -> None:
    cfg, _ = fixture(tmp_path, [0, 60], [100, 99], ["top", "rank"], lower, "ranked")
    cfg["configurations"][0]["rank_exit_v1"]["trigger"] = mode
    ex = run.engine_run(binary, cfg, tmp_path / "run", expected_codes=(1, 2))
    assert ex["exit_code"] != 0 and "trigger" in (tmp_path / "run/stderr.log").read_text()


def test_confirmed_review_without_quote_waits_for_next_observation(
    tmp_path: Path, binary: Path
) -> None:
    from tests.research.test_research_sweep_gap_policy import source
    from tests.research.test_sweep_portfolio_selection import feature_file, observation, plan_for

    held = source(tmp_path, "bingx", "A", [100, 100, 107.5], [0, 60, 121])
    other = source(tmp_path, "gate", "B", [100, 100, 100, 100], [0, 60, 120, 121])
    sources = [held, other]
    missing = (0, 0, 0.0, 0, 0.0, 0.0, 0.0)
    features = feature_file(
        tmp_path / "input.bin",
        sources,
        {
            held["id"]: [observation(0.3), missing, observation(0.01)],
            other["id"]: [observation(0.1)] * 3,
        },
    )
    plan = plan_for(sources, tmp_path / "run", features)
    plan.update(buy_age_tp_study_v1=True, balance_statistics="summary", trace=False)
    plan["configurations"][0].update(
        tp_pct="8",
        rank_exit_v1=dict(
            lower_tp_points=1, resting_buy="ranked", trigger="first_confirmed_outside"
        ),
    )
    result(binary, plan, tmp_path / "run")
    rows = events(tmp_path / "run", held["id"])
    assert [(r["event"], r["timestamp_ms"] - START) for r in rows] == [
        ("departure", 60 * 60000),
        ("confirmed", 120 * 60000),
        ("replacement", 121 * 60000),
        ("fill", 121 * 60000 + 1000),
    ]
