from __future__ import annotations

import calendar
import math
from dataclasses import replace

import pytest

pytest.importorskip("numpy")

from scripts.futures_discovery_model import (  # noqa: E402
    Candidate,
    Observation,
    diagnostics_readiness,
    rank_candidates,
)


def test_short_coverage_can_seed_but_cannot_fit_monthly_returns() -> None:
    candidates = [Candidate(f"grid_{step}", (step,)) for step in (3, 5, 7, 9)]
    observed = [Observation(candidates[0], "gate", "BTC", "2025-11", 0.1, 0.2, 3, 480)]
    result = rank_candidates(observed, candidates, batch_size=2)
    assert result["status"] == "space_filling_no_complete_months"
    assert result["complete_observation_count"] == 0
    assert result["observed_venues"] == []
    assert result["incomplete_observation_count"] == 1
    assert [row["key"] for row in result["suggestions"]] == ["grid_5", "grid_9"]


def test_hierarchical_gp_is_reproducible_and_tracks_observed_coverage() -> None:
    candidates = [Candidate(f"grid_{step}", (step,)) for step in (3, 5, 7, 9)]
    observed = [
        Observation(
            item,
            venue,
            "BTC",
            f"2025-{month:02d}",
            (step - 4) / 100 + offset / 300,
            0.4 - step / 100,
            offset + step,
            calendar.monthrange(2025, month)[1] * 1440,
        )
        for item, step in zip(candidates[:2], (3, 5), strict=True)
        for venue, offset in (("gate", 0), ("okx", 1))
        for month in (11, 12)
    ]
    result = rank_candidates(observed, candidates, batch_size=2, seed=2)
    assert result == rank_candidates(observed, candidates, batch_size=2, seed=2)
    assert result["status"] == "hierarchical_gp_exploratory"
    assert result["measured_frontier_comparators"] == 2
    assert result["observed_venues"] == ["gate", "okx"]
    assert result["complete_observation_count"] == 8
    assert {row["key"] for row in result["suggestions"]} == {"grid_7", "grid_9"}
    assert all(0 <= row["probability_frontier_improvement"] <= 1 for row in result["suggestions"])
    with pytest.raises(ValueError, match="duplicate resolved"):
        rank_candidates([*observed, replace(observed[0], net_return=0.99)], candidates)


def test_incomplete_candidate_panel_has_no_measured_frontier() -> None:
    a, b, c = Candidate("a", (2,)), Candidate("b", (3,)), Candidate("c", (4,))
    october = Observation(a, "gate", "BTC", "2025-10", 0.1, 0.2, 10, 44640)
    november = Observation(b, "okx", "ETH", "2025-11", 0.05, 0.1, 8, 43200)
    result = rank_candidates([october, november], [a, b, c])
    assert result["measured_frontier_comparators"] == 0
    assert result["suggestions"][0]["probability_frontier_improvement"] is None


def test_pbo_dsr_require_contiguous_distinct_complete_evidence() -> None:
    months = [f"{year}-{month:02d}" for year in (2024, 2025) for month in range(1, 13)]
    panel = {
        str(i): {m: 0.01 * i + 0.02 * math.sin(n + i) for n, m in enumerate(months)}
        for i in range(4)
    }
    result = diagnostics_readiness(panel)
    assert result["status"] == "available_diagnostic_only"
    assert result["common_complete_months"] == 24
    assert result["pbo"] == 0
    assert result["pbo_splits"] == 70
    assert 0 <= result["dsr"] <= 1

    for row in panel.values():
        row["2026-01"] = 0.03
        row.pop("2024-07")
    result = diagnostics_readiness(panel)
    assert result["common_complete_months"] == 24
    assert result["pbo"] is result["dsr"] is None

    same = dict.fromkeys(months, 0.05)
    result = diagnostics_readiness({str(i): same for i in range(4)})
    assert result["status"] == "insufficient_distinct_return_paths"
    assert result["pbo"] is result["dsr"] is None
