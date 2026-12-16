from __future__ import annotations

from fractions import Fraction as F
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.run_tp_annual_leaders import allocation
from scripts.tp_annual_leaders import identity, policy_plan, select
from scripts.tp_annual_transfer import exact_paths, original_digest


def test_nomination_uses_the_weaker_exact_path_and_preserves_ties() -> None:
    def row(cid: str, a: str, b: str) -> dict[str, Any]:
        return dict(cid=cid, paths={"ohlc": {"pct": a}, "olhc": {"pct": b}})

    rows = [
        row("a", "20", "9"),
        row("b", "10", "12"),
        row("c", "11", "10"),
        row("d", "99999999999999999999/10000000000000000000", "10"),
    ]
    assert [(r["cid"], r["winner"], r["at_target"]) for r in select(rows, True)] == [
        ("b", True, True),
        ("c", True, True),
    ]
    below = [row("x", "8", "9"), row("y", "8", "45")]
    assert len(select(below, True)) == 2 and not select(below, True)[0]["at_target"]


def test_original_policy_and_ranking_inputs_survive_mode_changes() -> None:
    original = {
        "selection_review_minutes": 15,
        "release_closed_pairs_on_venue_tp_v1": True,
        "hourly_pending_sell_reprice_v1": True,
        "reprice_sell_on_scope_tp_v1": True,
    }
    assert policy_plan(original, "original") == original
    assert policy_plan(original, "keep") == dict(
        selection_review_minutes=15,
        release_closed_pairs_on_venue_tp_v1=True,
        keep_accepted_sell_on_scope_tp_v1=True,
    )
    hour = policy_plan(original, "once60")
    assert (
        hour["review_pending_sell_once_after_hour_v1"]
        and "hourly_pending_sell_reprice_v1" not in hour
    )
    assert identity(hour, {"id": "x", "step_pct": "2.0"}) == identity(
        hour, {"id": "x", "step_pct": "2"}
    )
    assert identity(hour, {"id": "x"}) != identity(
        dict(hour, selection_review_minutes=60), {"id": "x"}
    )


def test_allocation_separates_id_collisions_both_orders_and_reused_results() -> None:
    st = dict(
        cases={
            str(n): dict(plan="abc", config=dict(id=str(n % 2)), policy="signal") for n in range(6)
        },
        templates={"abc": {"path": "template", "sha256": "a" * 64}},
        binary={},
        records=42,
    )
    plan = allocation(st, {"1": {"ohlc": {}, "olhc": {}}})
    assert sorted(t for a in plan["binding"].values() for t in a.values()) == [
        "0",
        "2",
        "3",
        "4",
        "5",
    ]
    assert all(len(set(c["id"] for c in rows)) == len(rows) for rows in plan["configs"].values())
    assert len(plan["references"]) == 2 * len(plan["configs"])


def test_legacy_recipe_and_cash_ratios() -> None:
    row = {"id": "old", "mature_global_tp_v1": {"days": 0, "tp_pct": "5.5"}, "step_pct": "2.0"}
    assert original_digest(row) == original_digest(
        dict(row, id="new", research_profile_grid_v1=True, step_pct=2)
    )
    paths = exact_paths([["10", "12", "10", "a" * 64], ["15", "18", "10", "b" * 64]])
    assert F(paths["ohlc"]["rp"]) == 12 and paths["olhc"]["pct"] == "15"


def test_prepared_batches_admitted_by_the_pinned_native(tmp_path: Path) -> None:
    import os
    import subprocess

    import pytest

    from tests.research.test_research_sweep_gap_policy import START, source
    from tests.research.test_sweep_portfolio_selection import feature_file, observation

    root_env = os.environ.get("GRID_ANNUAL_LEADER_FIXTURE_STUDY")
    if not root_env:
        pytest.skip("a frozen local annual selection is required")
    root = Path(root_env)
    study = run.read_json(root / "study.json")
    groups = allocation(study, {})
    markets = [
        source(tmp_path / v, v, "AAA", [100, 99, 110, 80, 125])
        for v in ("bingx", "bitfinex", "gate", "htx", "kucoin", "okx", "xt")
    ]
    feat = feature_file(
        tmp_path / "feature.bin", markets, {m["id"]: [observation(0.1)] for m in markets}
    )
    for i, (arm, cfgs) in enumerate(groups["configs"].items()):
        q = run.read_json(Path(groups["references"][arm.split("/")[0] + "/ohlc"]["path"]))
        q.update(
            configurations=cfgs,
            sources=markets,
            start_ms=START,
            end_ms=START + 300000,
            threads=1,
            reader_buffer_records=256,
            block_bytes=65536,
            summary_stdout=False,
            intraminute_order_v1="OHLC",
            output_dir=str(tmp_path / f"job{i}"),
            resume=False,
        )
        # All cases retain their full configuration, scope rules and strict LIMIT crossing.
        # This fixture supplies only one completed hourly feature frame.
        if "selection_features" in q:
            q["selection_features"] = feat
        if "selection_review_minutes" in q:
            q["selection_review_minutes"] = 60
        q.pop("observed_bars_v1", None)
        path = tmp_path / "plan.json"
        run.write_json(path, q)
        result = subprocess.run(
            [study["binary"]["path"], "research-sweep", str(path)],
            capture_output=True,
            text=True,
            timeout=45,
        )
        assert result.returncode == 0, (arm, cfgs, result.stderr, result.stdout)
        sm = run.read_json(Path(q["output_dir"]) / "summary.json")
        assert sm["processed_records"] == 35 and sm["configuration_count"] == len(cfgs)
