"""Verified UTC source availability shared by the 5,212-pair GRID studies."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from scripts.research_accounting_output import require
from scripts.run_global_tp_release import EXPECTED, WINDOWS, read_binary
from scripts.tp_adaptive_panel import VENUES

DIRECTORY = Path("/opt/grid-runs/shared-research-inputs/coverage-5212-v1")
BUNDLE_SHA = "4d97f9b8a4e1fcc22147db9ec7cbd2bf2542f6e0c383a1da5bdd248db0048bd0"
INPUTS_SHA = "8c3e9b1e4c41c951bd6eacc3da7246ad8e7e8c60d4f6b3443431ee3e60eb3ae1"


def read_coverage() -> dict[str, Any] | None:
    """Only installations without the shared edition may use the old archive."""
    try:
        DIRECTORY.lstat()
    except FileNotFoundError:
        return None
    path = DIRECTORY / "coverage.bin"
    require(not DIRECTORY.is_symlink() and not path.is_symlink(), "invalid coverage path")
    bundle = read_binary(path, BUNDLE_SHA)
    require(
        bundle["schema"] == "grid-source-coverage-v1"
        and bundle["inputs_sha256"] == INPUTS_SHA
        and bundle["window"] == list(WINDOWS["continuous"]),
        "wrong coverage roster or calendar",
    )
    # Daily input counts were independently rebuilt from the source timestamps
    # with turnover_days.source_days. A day is observed if any pair has a record.
    full: dict[str, Any] = bundle["coverage"]
    records = bundle["records"]
    require(
        len(full["months"]) == len(full["observed_day_masks"]) == 24
        and set(full["venues"]) == set(records) == set(VENUES),
        "incomplete source coverage",
    )
    totals = [0] * 24
    for v, venue in enumerate(VENUES):
        months = zip(records[venue], full["venues"][venue], full["observed_day_masks"], strict=True)
        for i, (counts, summary, masks) in enumerate(months):
            require(
                sum(counts) == summary[0]
                and sum(1 << d for d, n in enumerate(counts) if n) == masks[v],
                "daily and monthly source coverage differ",
            )
            totals[i] += summary[0]
    require(
        sum(totals) == EXPECTED["continuous"] and sum(totals[-12:]) == EXPECTED["annual"],
        "source record count differs",
    )
    return full
