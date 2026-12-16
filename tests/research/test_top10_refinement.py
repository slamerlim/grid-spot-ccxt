from fractions import Fraction
from typing import Any

import pytest

from scripts.run_top10_refinement import CONTROL, configurations, rank


def test_only_one_setting_changes_per_challenger() -> None:
    base: dict[str, Any] = dict(
        id=CONTROL,
        step_pct="5.0",
        tp_pct="8.0",
        exchange_tp_pct="5.0",
        global_tp_pct="2.0",
        grid_depth_pct="60",
        portfolio_selection_v1=dict(score="protected", weight="fixed", top_k=10),
    )
    rows = configurations(base)
    assert rows[0] == base
    assert len({r["id"] for r in rows}) == 6
    expected = [(10, 1, 8), (8, 1, 8), (12, 1, 8), (10, 2, 8), (10, 1, 7), (10, 1, 9)]
    assert [
        (
            r["portfolio_selection_v1"]["top_k"],
            r["portfolio_selection_v1"].get("first_buy_confirm_reviews", 1),
            Fraction(r["tp_pct"]),
        )
        for r in rows
    ] == [(top, reviews, Fraction(tp)) for top, reviews, tp in expected]
    for row in rows:
        assert all(
            row[k] == base[k]
            for k in ("step_pct", "grid_depth_pct", "exchange_tp_pct", "global_tp_pct")
        )


def test_rank_uses_all_four_exact_values_and_retains_control_on_ties() -> None:
    samples = {
        CONTROL: ("10", "11", "12", "13"),
        "a-tie": ("12", "14", "10", "12"),
        "b": ("35", "23", "9.999999999999999999999", "20"),
    }
    scenarios = ("annual/ohlc", "annual/olhc", "continuous/ohlc", "continuous/olhc")
    rows = {
        name: {k: {"pct": v} for k, v in zip(scenarios, values, strict=True)}
        for name, values in samples.items()
    }
    order, stats = rank(rows)
    assert order == [CONTROL, "a-tie", "b"]
    assert [stats[k]["target"] for k in order] == [True, True, False]
    del rows["b"]["continuous/olhc"]
    with pytest.raises(ValueError, match="unpaired"):
        rank(rows)
