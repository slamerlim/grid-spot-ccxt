"""Offline contracts for the 18 matched ranking windows in each grid profile."""

from itertools import product
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts import mr_inputs
from scripts import mr_windows as windows
from scripts import research_sweep as run
from scripts.equity_variants import PERIODS
from scripts.mr_study import plans_for
from scripts.stability_metrics import _scientific_hash


@pytest.mark.parametrize(
    ("spacing", "prefix", "base_step"),
    [
        ("wide", "P12", "10.0"),
        ("narrow", "P12-A", "3.0"),
        ("narrow5", "P12-B", "3.0"),
        ("narrow6", "P12-C", "3.0"),
        ("narrow7", "P12-D", "3.0"),
        ("medium", "P12-E", "3.0"),
        ("narrow9", "P12-F", "3.0"),
        ("narrow10", "P12-G", "3.0"),
    ],
)
def test_window_series_retains_only_matching_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spacing: str, prefix: str, base_step: str
) -> None:
    monkeypatch.setattr(mr_inputs, "SHARED_INPUTS", tmp_path / "shared")
    baseline, cache, root = (tmp_path / x for x in ("b", "cache", "windows"))
    calendar = baseline / "calendar.json"
    run.write_json(calendar, {})
    ledger = baseline / "tools/verify_packets.py"
    ledger.parent.mkdir()
    ledger.write_text("# synthetic")
    source = dict(
        selection_features={"parts": [{"path": "features.bin", "sha256": "original"}]},
        market_rules_v1={"sha256": run.sha256(calendar), "policy": "B1"},
    )
    run.write_json(cache / "plan.json", source)
    table = cache / "windows.bin"
    table.write_bytes(b"fixture")
    receipt = dict(
        path=str(table),
        sha256=run.sha256(table),
        schema="grid-windows-receipt-v1",
        bytes=table.stat().st_size,
        trade_count=5212,
        scanned_records=10000,
    )
    run.write_json(cache / "receipt.json", receipt)
    keys = {}
    policy = dict(wick_rank=True, wick_signal="either", trail_minimum=True)
    wallets = {}
    for i, period in enumerate(PERIODS):
        wallets[period] = {"a": str(5000 + i), "b": str(5000 - i)}
        config = dict(
            id="P12-mrb-rank-either",
            step_pct="3.0",
            tp_pct="8.0",
            venue_funding_v1=wallets[period],
            mr_v1=policy,
        )
        packet = period + "-P12"
        original = dict(
            **source,
            sources=[{}] * 5212,
            configurations=[dict(id="other"), config],
            runtime_limits={},
            wick_features_v1={},
            abn_features_v1={},
        )
        run.write_json(baseline / "runs" / packet / "plan.json", original)
        keys[packet] = _scientific_hash(original)
    study = baseline / "study.json"
    run.write_json(
        study,
        dict(
            calendar_sha256=run.sha256(calendar),
            ledger_sha256=run.sha256(ledger),
            plans=keys,
            records={"annual": 100, "continuous": 200},
        ),
    )
    monkeypatch.setattr(windows, "BASELINE", baseline)
    monkeypatch.setattr(windows, "STUDY_SHA", run.sha256(study))
    monkeypatch.setattr(windows, "CACHE", cache)
    with patch.object(windows, "snapshot_study") as freeze:
        windows.prepare(root, tmp_path / "binary", spacing)
        freeze.assert_called_once()
        with pytest.raises(FileExistsError):
            windows.prepare(root, tmp_path / "binary", spacing)
    assert run.read_json(root / "adaptive.json")["spacing"] == spacing
    plans = plans_for(root)
    assert len(plans) == 8 and sum(p["threads"] for p in plans.values()) == 32
    for period in PERIODS:
        seen = set()
        for group, days in (("short", [7, 14, 30]), ("long", [60, 90, 180])):
            plan = plans[f"{period}-{group}"]
            assert plan["threads"] == plan["audit_threads"] == (5 if period.startswith("24") else 3)
            assert plan["windows_features_v1"] == {"path": str(table), "sha256": run.sha256(table)}
            assert not {"wick_features_v1", "abn_features_v1"} & plan.keys()
            assert plan["selection_features"] == source["selection_features"]
            assert plan["runtime_limits"]["rss_bytes"] == 20 * 2**30
            assert not plan.get("duration_seconds") and not plan["resume"]
            assert len(plan["configurations"]) == 9
            for cfg, (w, s) in zip(plan["configurations"], product(days, (7, 30, 90)), strict=True):
                assert cfg["venue_funding_v1"] == wallets[period]
                assert cfg["tp_pct"] == "8.0" and cfg["step_pct"] == base_step
                assert cfg["id"] == f"{prefix}-w{w:03d}-s{s:02d}"
                assert cfg["mr_v1"] == dict(policy, spacing=spacing, wick_days=w, sigma_days=s)
                seen.add(cfg["id"])
        assert len(seen) == 18 and f"{prefix}-w030-s07" in seen
    table.write_bytes(b"changed")
    with pytest.raises(ValueError, match="checksum"):
        plans_for(root)
    with pytest.raises(ValueError, match="checksum"):
        windows.prepare(tmp_path / "second", tmp_path / "binary", spacing)


def test_windows_verify_actual_steps() -> None:
    row = dict(
        config_id="P12-w030-s07",
        mr_v1={"spacing": "wide"},
        cycle_step_counts={"10": 1, "45": 31, "50": 9},
        cycle_level_counts={"10": 8, "45": 31, "50": 9},
        buy_count=15,
    )
    windows.check_steps([row])
    for counts in ({}, {"3": 1}, {"11": 1}, {"55": 1}):
        with pytest.raises(ValueError, match="dynamic steps"):
            windows.check_steps([dict(row, cycle_step_counts=counts, cycle_level_counts=counts)])


@pytest.mark.parametrize(
    ("spacing", "maximum"),
    [
        ("narrow", 4),
        ("narrow5", 5),
        ("narrow6", 6),
        ("narrow7", 7),
        ("medium", 8),
        ("narrow9", 9),
        ("narrow10", 10),
    ],
)
def test_narrow_arms_verify_only_own_steps(spacing: str, maximum: int) -> None:
    counts = {str(i): 2 for i in range(3, maximum + 1)}
    row = dict(
        config_id=windows.config_id(spacing, 30, 7),
        mr_v1={"spacing": spacing},
        cycle_step_counts=counts,
        cycle_level_counts=counts,
        buy_count=15,
    )
    windows.check_steps([row])
    with pytest.raises(ValueError, match="dynamic steps"):
        windows.check_steps([dict(row, config_id="P12-w030-s07")])
    for step in (2, maximum + 1, 15):
        extra = {**counts, str(step): 1}
        with pytest.raises(ValueError, match="dynamic steps"):
            windows.check_steps([dict(row, cycle_step_counts=extra, cycle_level_counts=extra)])


def test_profile_default_and_unknown_spacing(tmp_path: Path) -> None:
    base = dict(mr_v1={"wick_rank": True})
    assert windows.variants(base, "short") == windows.variants(base, "short", "wide")
    assert (
        len(
            {
                row["id"]
                for spacing in windows.STEPS
                for group in windows.WICK_DAYS
                for row in windows.variants(base, group, spacing)
            }
        )
        == 144
    )
    with pytest.raises(ValueError, match="unsupported MR windows spacing"):
        windows.prepare(tmp_path / "root", tmp_path / "binary", "narrow11")
    assert not (tmp_path / "root").exists()


def test_broader_audit_checks_dynamic_profile_and_inputs() -> None:
    from scripts.leader_execution_audit import _MR_DEFAULTS, _check_mr

    plan: dict[str, object] = {"windows_features_v1": {}}
    policy = dict(
        lower_entry=True,
        trail_minimum=True,
        trail_minutes=5,
        confirm_minutes=15,
        spacing="ramp20",
        wick_rank=True,
        wick_signal="either",
        wick_days=7,
        sigma_days=7,
    )
    cfg = dict(
        step_pct="3.0",
        grid_depth_pct="60",
        portfolio_selection_v1=dict(score="protected", weight="fixed"),
        tp_freshness_v1="last_known_capped",
        equity_tp_v1=True,
        mr_v1=policy,
    )
    frame = dict(mr_v1=_MR_DEFAULTS | policy, equity_tp_v1=True)
    assert _check_mr(cfg, frame, plan) == frame["mr_v1"]
    for override in (dict(step_pct="10"), dict(grid_depth_pct="50")):
        with pytest.raises(ValueError, match="broader MR"):
            _check_mr(cfg | override, frame, plan)
    for change in (
        dict(spacing="ramp22"),
        dict(wick_days=90),
        dict(sigma_days=30),
        dict(wick_rank=False),
    ):
        invalid = policy | change
        with pytest.raises(ValueError, match="MR"):
            _check_mr(dict(cfg, mr_v1=invalid), dict(frame, mr_v1=_MR_DEFAULTS | invalid), plan)
