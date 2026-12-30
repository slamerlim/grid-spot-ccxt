"""Each R14 comparison has a single, explicit departure from an archived control."""

import json
import subprocess
from pathlib import Path

import pytest

from scripts import research_sweep as run
from scripts import stability_families as panel
from scripts.research_sweep_binary import engine_results
from tests.research.test_research_sweep_gap_policy import START, source
from tests.research.test_single_daily import single_plan
from tests.research.test_sweep_portfolio_selection import prepare_feature_plan
from tests.research.test_tp_fast_replay import engine as engine


def test_only_one_parameter_changes_per_book() -> None:
    assert len(panel.BY_ID) == len(panel.ARMS) == 12
    assert [a.parent for a in panel.ARMS] == [
        k for k in ("N01", "N02", "N06", "P12") for _ in range(3)
    ]
    for arm, field in zip(
        panel.ARMS,
        [
            "grid_depth_pct",
            "max_additions_v1",
            "review",
            "grid_depth_pct",
            "max_additions_v1",
            "tp_pct",
            "grid_depth_pct",
            "max_additions_v1",
            "tp_pct",
            "grid_depth_pct",
            "max_additions_v1",
            "review",
        ],
        strict=True,
    ):
        old = panel.CONTROLS[arm.parent]
        left, right = old.config(), arm.config()
        assert left.pop("id") != right["id"] and len(right.pop("id")) <= 128
        left.pop("two_hour_review_v1", None)
        right.pop("two_hour_review_v1", None)
        left["review"] = old.review
        right["review"] = arm.review
        assert {k for k in left.keys() | right.keys() if left.get(k) != right.get(k)} == {field}
        assert (
            right[field]
            == {
                "grid_depth_pct": "40" if arm.number == 1 else "50",
                "max_additions_v1": 3,
                "review": 60 if arm.number == 3 else 30,
                "tp_pct": "7.0",
            }[field]
        )


@pytest.mark.parametrize("group", panel.GROUPS)
def test_native_family_books(engine: Path, tmp_path: Path, group: str) -> None:
    bar = 30 if group == "standard" else 15
    review = 60 if group == "standard" else int(group[8:])
    warm = 30 * 1440
    prices = [100 + (i // bar) % 2 for i in range(warm)]
    prices.extend([100, 99, 93, 92, 87, 86, 81, 80, 75, 74, 69, 68, 63, 62, 61])
    market = source(tmp_path / "prices", "gate", "A", prices)
    path, _ = prepare_feature_plan(tmp_path / "features", [market], 1)
    start = START + warm * 60_000
    run.write_json(
        path,
        dict(
            json.loads(path.read_bytes()),
            schema="grid-portfolio-selection-features-v2",
            bar_minutes=bar,
            end_ms=start + bar * 60_000,
            observed_bars_v1=True,
        ),
    )
    done = subprocess.run(
        [engine, "selection-features", path], capture_output=True, check=True, timeout=30
    )
    plan = single_plan(tmp_path, market, {"parts": json.loads(done.stdout)["parts"]})
    cfg = panel.configurations(group)
    plan.update(
        start_ms=start,
        configurations=cfg,
        selection_review_minutes=review,
        observed_bars_v1=True,
        result_output="framed_msgpack_v1",
        threads=len(cfg),
        release_closed_pairs_on_venue_tp_v1=True,
        reprice_sell_on_scope_tp_v1=True,
        reprice_sell_on_new_minute_v1=True,
        record_exit_episodes_v1=True,
        record_tp_sell_wait_v1=True,
    )
    panel.validate_plan(plan, group)
    with pytest.raises(ValueError):
        panel.validate_plan(dict(plan, configurations=cfg[:-1]), group)
    with pytest.raises(ValueError):
        panel.validate_plan(dict(plan, reprice_sell_on_new_minute_v1=False), group)
    folder = tmp_path / "full"
    summary = run.engine_run(engine, plan, folder)["summary"]
    rows = list(engine_results(folder / "engine", summary))
    assert summary["selection_bar_minutes"] == bar
    for row, c in zip(rows, cfg, strict=True):
        assert row["id"] == c["id"]
        assert row["independent_minute_tp_cycles_v1"]
        assert row.get("selection_review_minutes", review) == panel.BY_ID[c["id"]].review
        assert row.get("max_additions_v1") == c.get("max_additions_v1")
        assert row["total"]["buy_count"] > 0
        if "max_additions_v1" in c:
            assert row["total"]["buy_count"] == 4
