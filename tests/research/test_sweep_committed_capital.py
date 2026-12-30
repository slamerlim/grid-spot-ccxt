"""Simultaneous acquisition cost and open BUY principal in the offline sweep."""

from collections import defaultdict
from fractions import Fraction as F
from pathlib import Path
from statistics import mean, median

import pytest

from scripts import research_sweep as runner
from scripts.research_sweep_reference import Position, reference

from .test_delist_execution import calendar
from .test_leader_prepost import LEVELS, _job, _result
from .test_sweep_balances import MINUTE, fixture, values
from .test_tp_fast_replay import engine as engine


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
@pytest.mark.parametrize("mode", ["hourly", "summary"])
def test_weighted_minutes_and_synchronized_extremes(
    engine: Path, tmp_path: Path, order: str, mode: str
) -> None:
    plan = dict(fixture(tmp_path / "fixture", order), balance_statistics=mode)
    summary = runner.engine_run(engine, plan, tmp_path / "run")["summary"]
    balances = summary["configurations"][0]["balances"]
    venues = {s["id"]: s["venue"] for s in plan["sources"]}
    scopes = {"total": balances["total"], **{x["venue"]: x for x in balances["venues"]}}
    points: dict[str, dict[int, list[F]]] = {k: defaultdict(list) for k in scopes}

    def observe(_id: str, ts: int, states: dict[str, Position]) -> None:
        for name, scope in scopes.items():
            if scope["start_ms"] <= ts < scope["end_ms"]:
                active = [p for k, p in states.items() if name == "total" or venues[k] == name]
                row = values(active)
                points[name][ts // MINUTE * MINUTE].append(row[-1] + row[4])

    reference(plan, observe=observe)
    for name, scope in scopes.items():
        closes: list[F] = []
        held = F()
        for minute in range(scope["start_ms"], scope["end_ms"], MINUTE):
            ticks = points[name].get(minute)
            if ticks:
                held = ticks[-1]
            closes.append(held)
        high = max(max(ticks) for ticks in points[name].values())
        assert F(scope["committed_max"]) == high
        assert F(scope["committed_mean"]) == mean(closes)
        assert F(scope["committed_median"]) == median(closes)
        rp = F(scope["rp_total"]) * 43_200 / len(closes)
        for metric, denominator in (
            ("peak", high),
            ("mean", mean(closes)),
            ("median", median(closes)),
        ):
            actual = scope[f"rp_30d_over_committed_{metric}_pct"]
            if denominator:
                assert F(actual) == rp * 100 / denominator
            else:
                assert actual is None


def test_grid_principal_changes_hands_once_and_restores(engine: Path, tmp_path: Path) -> None:
    plan = _job(tmp_path, [(100,) * 4, (90,) * 4, (39,) * 4, (39,) * 4])
    plan["configurations"][0]["venue_funding_v1"] = {"gate": "1207.911"}
    row = _result(engine, plan, tmp_path / "full")
    expected = 100 + sum(LEVELS)
    assert F(row["balances"]["total"]["quote_used"]) == 0
    assert F(row["balances"]["total"]["spent"]) == expected
    for s in [row["balances"]["total"], *row["balances"]["venues"]]:
        for metric in ("mean", "median", "max"):
            assert F(s["committed_" + metric]) == expected
    partial, resume = tmp_path / "partial", tmp_path / "resume"
    runner.engine_run(
        engine,
        dict(plan, stop_after_blocks=2, output_dir=str(partial / "engine")),
        partial,
        expected_codes=(3,),
    )
    resume.mkdir()
    assert _result(engine, runner.copy_checkpoint(engine, partial, resume), resume) == row


def test_no_funded_buys_never_produce_a_percentage(engine: Path, tmp_path: Path) -> None:
    plan = _job(tmp_path, [(100,) * 4])
    plan["configurations"][0]["venue_funding_v1"] = {"gate": "1"}
    total = _result(engine, plan, tmp_path / "full")["balances"]["total"]
    for metric in ("mean", "median", "max"):
        assert F(total["committed_" + metric]) == 0
    for metric in ("mean", "median", "peak"):
        assert total[f"rp_30d_over_committed_{metric}_pct"] is None


def test_cancelling_grid_changes_commitment_without_changing_spent(
    engine: Path, tmp_path: Path
) -> None:
    plan = _job(tmp_path, [(100,) * 4] * 4)
    plan["delistings_v1"] = calendar(plan["sources"][0], block=2, stop=4)
    row = _result(engine, plan, tmp_path / "full")
    for scope in [row["balances"]["total"], *row["balances"]["venues"]]:
        assert F(scope["spent_mean"]) == F(scope["spent_median"]) == 100
        assert F(scope["committed_max"]) == 100 + sum(LEVELS)
        assert F(scope["committed_mean"]) == 100 + sum(LEVELS) / 2
        assert F(scope["committed_median"]) == 100 + sum(LEVELS) / 2


def test_no_observation_means_empty_distribution(engine: Path, tmp_path: Path) -> None:
    plan = dict(fixture(tmp_path / "fixture", "OHLC"), max_records=1)
    result = runner.engine_run(engine, plan, tmp_path / "run")["summary"]["configurations"][0]
    empty = [s for s in result["balances"]["venues"] if s["minutes"] == 0]
    assert len(empty) == 4
    for scope in empty:
        assert F(scope["committed_max"]) == 0
        assert scope["committed_mean"] is scope["committed_median"] is None
        for metric in ("mean", "median", "peak"):
            assert scope[f"rp_30d_over_committed_{metric}_pct"] is None
