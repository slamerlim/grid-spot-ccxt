from copy import deepcopy

import pytest

from scripts import mr_path_design as design
from scripts.mr_listing_study import PATH_DESIGN


def _history() -> dict[str, design.Row]:
    return {
        "A": dict(steps=[3] * 8, seats=1, inverse=0, values=[40, 3, 1, 2000, 5]),
        "B": dict(steps=[50] * 8, seats=20, inverse=1, values=[5, 1, 1, 100, 10]),
    }


def test_sequential_selection_preserves_controls_and_excludes_tried_profiles() -> None:
    archive = _history()
    before = deepcopy(archive)
    initial = design.design(archive)
    assert initial == design.design(archive)
    assert archive == before
    assert initial["selected"][:7] == list(PATH_DESIGN[:7])
    assert len(set(initial["selected"])) == 10
    assert len(initial["forecast"]) == 24
    assert all(r["log1p_rp_sd"] > 0 for r in initial["forecast"])
    remaining = design.design(archive, tested=PATH_DESIGN, count=3)
    assert len(remaining["forecast"]) == 14
    assert not set(remaining["selected"]).intersection(PATH_DESIGN)
    assert len(set(remaining["selected"])) == 3


def test_design_requires_enough_data_and_unique_options() -> None:
    with pytest.raises(ValueError, match="two verified"):
        design.design({})
    with pytest.raises(ValueError, match="number of trials"):
        design.design(_history(), tested=PATH_DESIGN, count=15)
