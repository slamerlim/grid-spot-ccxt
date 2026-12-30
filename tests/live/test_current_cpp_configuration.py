"""The admitted Python family against an explicitly selected C++ reference.

New research-only settings may extend beyond this live family's validated scope.
"""

from __future__ import annotations

import json
import os
from fractions import Fraction
from pathlib import Path

import pytest

from grid.live.config import ConfigurationError, validate_configuration
from grid.live.selection import rank_and_limit
from scripts import research_sweep as runner
from tests.native.test_portfolio_conformance import prepare
from tests.native.test_runtime import config
from tests.research.test_research_sweep_gap_policy import run_failure, source
from tests.research.test_sweep_portfolio_selection import (
    feature_file,
    observation,
    plan_for,
    result,
)


@pytest.fixture
def binary() -> Path:
    value = os.environ.get("GRID_SWEEP_TEST_BINARY")
    if not value:
        pytest.skip("set GRID_SWEEP_TEST_BINARY to the current C++ research executable")
    executable = Path(value).resolve()
    assert executable.is_file()
    return executable


@pytest.mark.parametrize("count", [93, 200])
@pytest.mark.parametrize("seats", [False, True])
def test_top_200_extension_matches_research_rank_and_venue_seats(
    tmp_path: Path, binary: Path, count: int, seats: bool
) -> None:
    # Explicit invented feature observations isolate selection from floating
    # statistical precision. The real research engine still computes ranking.
    markets = [
        source(tmp_path / "prices", "okx" if i == 0 else "gate", f"COIN{i}", [100])
        for i in range(201)
    ]
    features = feature_file(
        tmp_path / "features.bin",
        markets,
        {row["id"]: [observation((i + 1) / 1000)] for i, row in enumerate(markets)},
    )
    directory = tmp_path / "research"
    plan = plan_for(markets, directory, features, top_k=count)
    if seats:
        plan["configurations"][0]["portfolio_selection_v1"]["one_per_venue"] = True
    recorded = result(binary, plan, directory)["portfolio_selection"]["end_selected"]
    selected = rank_and_limit(
        list(enumerate(markets)),
        count,
        seats,
        lambda item: (-(item[0] + 1) / 1000, Fraction(1), item[1]["id"]),
        lambda item: item[1]["venue"],
    )
    assert len(recorded) == len(selected) == count
    assert {row["source_id"] for row in recorded} == {row["id"] for _, row in selected}
    configuration = config(tmp_path)
    configuration["max_active_allocations"] = max(count, configuration["max_active_allocations"])
    configuration["profile"]["configuration"]["portfolio_selection_v1"]["top_k"] = count
    assert validate_configuration(configuration) == configuration


@pytest.mark.parametrize("minutes", [15, 30, 60, 120, 240])
def test_hourly_feature_review_admission_matches_research(
    tmp_path: Path, binary: Path, minutes: int
) -> None:
    configuration, _, _, _ = prepare(
        tmp_path,
        binary,
        [("okx", "A", 110, [100])],
        {"okx": "10000"},
        top_k=1,
    )
    configuration["profile"]["strategy_plan_options"]["selection_review_minutes"] = minutes
    plan = json.loads((tmp_path / "research" / "plan.json").read_bytes())
    directory = tmp_path / "review"
    plan.update(selection_review_minutes=minutes, output_dir=str(directory / "engine"))
    if minutes < 60:
        with pytest.raises(ConfigurationError, match="complete hourly feature bars"):
            validate_configuration(configuration)
        assert "selection review must use complete feature bars" in run_failure(
            binary, plan, directory
        )
    else:
        assert validate_configuration(configuration) == configuration
        assert runner.engine_run(binary, plan, directory)["summary"]


def test_above_200_selection_requires_separate_live_conformance(tmp_path: Path) -> None:
    # Concurrent research work can widen its own count (currently to 300).
    # Python explicitly refuses values beyond the independently checked subset.
    configuration = config(tmp_path)
    configuration["profile"]["configuration"]["portfolio_selection_v1"]["top_k"] = 201
    with pytest.raises(ConfigurationError, match="top K"):
        validate_configuration(configuration)
