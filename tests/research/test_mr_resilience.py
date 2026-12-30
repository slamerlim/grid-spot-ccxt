"""The observation clock, the fill side and the grid spacing are independent."""

from pathlib import Path
from typing import Any

import pytest

from scripts import mr_resilience as m
from scripts import research_sweep as run
from scripts.equity_variants import PERIODS, PROFILES
from scripts.research_sweep_matrix import _digest
from scripts.stability_metrics import _scientific_hash

Row = dict[str, Any]


def _baseline(profile: str) -> Row:
    return dict(
        id=f"{profile}-mri-15m-wick",
        step_pct="2.0",
        venue_funding_v1={"a": "7000", "b": "3000"}
        if profile == "P12"
        else {"a": "9000", "b": "1000"},
        mr_v1=dict(
            lower_entry=True,
            trail_minutes=5,
            confirm_minutes=15,
            carry_gaps=True,
            wick_minimum=True,
        ),
    )


def _features(folder: Path, clock: int) -> None:
    folder.mkdir(exist_ok=True)
    plan = dict(bar_minutes=clock, observed_bars_v1=True, source_manifest_sha256="a" * 64)
    digest = _digest(plan)
    run.write_json(folder / "plan.json", dict(plan, output_file=str(folder / "features.bin")))
    run.write_json(
        folder / "receipt.json",
        dict(
            source_manifest_sha256=plan["source_manifest_sha256"],
            bar_minutes=clock,
            plan_sha256=digest,
            parts=[dict(path=str(folder / "features.bin"), sha256="b" * 64, plan_sha256=digest)],
        ),
    )


def test_matched_resilience_plans(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    parents = {
        f"{period}-{profile}": dict(
            configurations=[_baseline(profile)],
            selection_review_minutes=60,
            output_dir=str(tmp_path / (period + profile)),
            runtime_limits={},
        )
        for period in PERIODS
        for profile in PROFILES
    }
    for minutes in m.BARS:
        _features(tmp_path / ("features" if minutes == 15 else f"features{minutes}"), minutes)
    frozen = tmp_path / "resilience-parent-study.json"
    run.write_json(frozen, dict(plans={name: _scientific_hash(p) for name, p in parents.items()}))
    monkeypatch.setattr(m, "STUDY_SHA", run.sha256(frozen))
    plans = m.matched_plans(tmp_path, parents)
    assert len(plans) == 12
    assert sum(len(p["configurations"]) for p in plans.values()) == 48
    for period in PERIODS:
        names = set()
        for minutes in m.BARS:
            p = plans[f"{period}-bar{minutes}"]
            assert p["selection_review_minutes"] == 60
            assert p["threads"] == len(p["configurations"])
            assert p["selection_features"] == m.features(tmp_path, minutes)
            for row in p["configurations"]:
                name = row["id"]
                names.add(name)
                profile, arm = name.split("-mrr-")
                base = _baseline(profile)
                if arm in ("buy-oc", "sell-oc"):
                    assert minutes == 15
                    base["mr_v1"][arm[:-3] + "_open_close_only"] = True
                elif arm.startswith("step"):
                    assert minutes == 15 and arm[-1] in ("3", "4")
                    base["step_pct"] = arm[-1] + ".0"
                else:
                    assert minutes != 15 and arm == f"bar{minutes}"
                assert row == dict(base, id=name)
        assert len(names) == 12
    parents["24-ohlc-Q10"]["selection_review_minutes"] = 30
    with pytest.raises(ValueError, match="control plan"):
        m.matched_plans(tmp_path, parents)


def test_same_candles_and_different_rank_bars(tmp_path: Path) -> None:
    _features(tmp_path / "features", 15)
    _features(tmp_path / "features30", 60)
    with pytest.raises(ValueError, match="selection inputs"):
        m.features(tmp_path, 30)
    _features(tmp_path / "features30", 30)
    f = tmp_path / "features30/plan.json"
    run.write_json(f, dict(run.read_json(f), observed_bars_v1=False))
    with pytest.raises(ValueError, match="selection inputs"):
        m.features(tmp_path, 30)
