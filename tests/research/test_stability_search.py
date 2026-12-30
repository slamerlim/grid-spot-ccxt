"""Only verified, distinct, whole-percentage offline trials can enter the next batch."""

import os
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from scripts import research_sweep as run
from scripts import run_stability_search as queue
from scripts import stability_families as base
from scripts import stability_search as search
from scripts import stability_top_leaders as r13
from tests.research.test_stability_first_only import _plan, _results
from tests.research.test_stability_search_stats import _history
from tests.research.test_tp_fast_replay import engine as engine

Row = dict[str, Any]


def _history_with_controls() -> Row:
    source = list(_history().values())
    return {
        name: dict(
            cases=source[i]["cases"],
            settings=search.settings(
                arm.config(), arm.review, 30 if arm.group == "standard" else 15, i + 1
            ),
        )
        for i, (name, arm) in enumerate(base.CONTROLS.items())
    }


def test_eight_paired_trajectories_and_fresh_suggestions(tmp_path: Path) -> None:
    previous = _history_with_controls()
    batch = queue.propose(previous, [], 16, paired=True)
    study = queue.manifest(tmp_path, {}, "prior", 1, batch)
    arms = search.arms_for(study)
    assert [a.parent for a in arms[:8]] == list(base.CONTROLS) * 2
    assert [a.control for a in arms] == [True] * 4 + [False] * 12
    for old, new in zip(arms[:4], arms[4:8], strict=True):
        assert old.config() == base.CONTROLS[old.parent].config()
        assert new.settings == dict(old.settings, first_only=1)
        assert new.config()["first_buy_only_v1"]
    for a in arms[4:]:
        assert sum(v != previous[a.parent]["settings"][k] for k, v in a.settings.items()) == 1
    assert len(study["packets"]) == 4 * len({a.group for a in arms})
    study["configurations"][4].pop("first_buy_only_v1")
    with pytest.raises(ValueError, match="changed search roster"):
        search.arms_for(study)


def test_mixed_clock_packet_and_executable(engine: Path, tmp_path: Path) -> None:
    hist = _history_with_controls()
    with patch.object(queue, "choose", side_effect=lambda h, p, n: list(p)[:n]):
        batch = queue.propose(hist, [], 20, paired=True)
    study = queue.manifest(tmp_path, {}, "prior", 1, batch)
    book = search.arms_for(study)
    plan = _plan(engine, tmp_path, "N01", [100, 99, 93, 88, 83, 104, 105, 98, 97, 93])
    plan.update(configurations=[a.config() for a in book if a.group == "standard"], threads=8)
    assert len(plan["configurations"]) > 8
    search.validate_plan(plan, "standard")
    frames = _results(engine, plan, tmp_path / "full")
    for f, cfg in zip(frames, plan["configurations"], strict=True):
        assert f.get("first_buy_only_v1") == cfg.get("first_buy_only_v1")
        assert f["id"] == cfg["id"]
    with pytest.raises(ValueError):
        search.validate_plan(dict(plan, delay_buy_1m_v1=False), "standard")


def test_inactive_terms_and_duplicate_clock() -> None:
    s = _history_with_controls()["N01"]["settings"]
    assert search.identity(s) != search.identity(dict(s, review=60))
    assert search.packet_identity(s) == search.packet_identity(dict(s, review=60))
    alt = dict(s, first_only=1)
    assert not search.valid(dict(alt, cap=2))
    assert all(v["age"] == s["age"] and not v["cap"] for v in queue.neighbors(alt))
    assert not search.valid(dict(s, coin=1, step=1))
    invalid: Row = {**s, "depth": 50.5}
    assert not search.valid(invalid)


def test_budget_controls_admission_only() -> None:
    def forecast(seconds: int, free: int) -> Row:
        return queue.forecast(seconds, [3500, 2500, 3000], [queue.GIB * 0.2], free * queue.GIB)

    assert forecast(3100, 120)["series"] == 0
    assert forecast(3400, 120)["series"] == 1
    assert forecast(72000, 32)["series"] == 0
    ample = forecast(72000, 130)
    assert 10 <= ample["batch"] <= 20
    assert ample["series"] * ample["seconds_per_series"] <= 72000
    assert ample["series"] * ample["bytes_per_series"] <= 94 * queue.GIB


@pytest.mark.parametrize("compensate", [False, True])
def test_audit_downtime_is_not_replay_cost(tmp_path: Path, compensate: bool) -> None:
    previous = tmp_path / "stability-r14"
    previous.mkdir()
    board = tmp_path / "search20"
    board.mkdir()
    for file, at in (("study.json", 1000), ("status.json", 1000 + 16 * 3600)):
        path = previous / file
        path.write_text("{}")
        os.utime(path, (at, at))
    binary = tmp_path / "engine"
    binary.write_bytes(b"new build")
    old = dict(
        schema="grid-stability-v14",
        r12=r13.PARENT,
        binary="old build",
        configurations=[{}] * 12,
    )
    with (
        patch.object(queue, "checked", return_value=(old, "parent", {})),
        patch.object(queue, "archived", return_value=[]),
        patch.object(time, "time", return_value=1000 + 36 * 3600),
    ):
        queue.schedule(tmp_path, binary, 20, board, initial_idle=15 * 3600, compensate=compensate)
    assert run.read_json(board / "stability-r14.json")["seconds"] == 3600
    status = run.read_json(board / "status.json")
    assert status["projected_end"] == 1000 + (35 if compensate else 20) * 3600
    assert status["status"] == "COMPLETE"
