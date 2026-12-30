"""MR paired comparisons. Fixtures do not use any historical study directory."""

import json
from fractions import Fraction as F
from pathlib import Path

import pytest

from scripts import mr_paired as paired
from scripts import mr_paired_report as report
from scripts import mr_windows as windows
from scripts import research_sweep as run
from scripts.equity_variants import PERIODS
from scripts.mr_study import plans_for
from scripts.run_equity_tp import check_signal

from .test_mr_windows_report import sample


def test_study_before_and_after_control_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "windows.bin"
    cache.write_bytes(b"fixture")
    meta = dict(
        templates={},
        windows_features_v1=dict(path=str(cache), sha256=run.sha256(cache)),
    )
    source = dict(
        id=windows.TEMPLATE,
        tp_pct="8.0",
        exchange_tp_pct="5.0",
        global_tp_pct="3",
        mr_v1=dict(wick_rank=True, wick_signal="either", trail_minutes=5),
        venue_funding_v1={"gate": "10000"},
    )
    for p in PERIODS:
        path = tmp_path / f"templates/{p}.json"
        run.write_json(
            path,
            dict(
                configurations=[source], abn_features_v1={}, wick_features_v1={}, runtime_limits={}
            ),
        )
        meta["templates"][p] = run.sha256(path)
    archives = {p: tmp_path / p for p in paired.PROFILES}
    monkeypatch.setattr(paired, "ARCHIVES", archives)
    monkeypatch.setattr(windows, "prepare_inputs", lambda root: meta)
    monkeypatch.setattr(paired, "snapshot_study", lambda root, binary: None)
    paired.prepare(tmp_path, tmp_path / "binary")
    plans = plans_for(tmp_path)
    assert len(plans) == 8
    assert sum(p["threads"] for p in plans.values()) == 32
    assert sum(len(p["configurations"]) for p in plans.values()) == 72
    assert all(
        not p["resume"] and p["windows_features_v1"] == meta["windows_features_v1"]
        for p in plans.values()
    )
    with pytest.raises(FileNotFoundError):
        paired.bind_controls(tmp_path, meta)

    for key, spacing in paired.PROFILES.items():
        baseline = windows.variant(source, spacing, 30, 7)
        folder = archives[key]
        run.write_json(
            folder / "study.json", dict(adaptive=dict(meta, stage="windows", spacing=spacing))
        )
        refs = []
        for p in PERIODS:
            cases = plans[f"{p}-{key}"]["configurations"]
            assert cases[0] == baseline | {"id": f"P12-{key}-rank"}
            policies = [c["mr_v1"] for c in cases]
            assert [(m["wick_rank"], m["spacing"]) for m in policies[:4]] == [
                (True, spacing),
                (False, spacing),
                (False, spacing + "_wick"),
                (True, spacing + "_wick"),
            ]
            assert policies[4:-1] == [
                dict(policies[0], local_tp=t) for t in ("half", "step", "double", "recover")
            ]
            assert policies[-1] == dict(policies[0], venue_mean=True)
            refs.append(
                dict(
                    config_id=baseline["id"],
                    period=p,
                    funding=source["venue_funding_v1"],
                    mr_v1=baseline["mr_v1"],
                    cycle_step_counts={"3": 1},
                    cycle_level_counts={"3": 5},
                    realized_pnl="30",
                    series_sha256="old",
                )
            )
        (folder / "results.json").write_text(json.dumps(refs))
        run.write_json(
            folder / "status.json",
            dict(
                status="COMPLETE",
                study_sha256=run.sha256(folder / "study.json"),
                results_sha256=run.sha256(folder / "results.json"),
            ),
        )
        run.write_json(
            folder / "handoff.json", dict(status_sha256=run.sha256(folder / "status.json"))
        )
    digest = paired.bind_controls(tmp_path, meta)
    controls = run.read_json(tmp_path / "controls.json")
    assert controls.keys() == plans.keys()
    for key, plan in plans.items():
        rows = [
            dict(controls[key], config_id=cfg["id"], mr_v1=cfg["mr_v1"], series_sha256="new")
            for cfg in plan["configurations"]
        ]
        paired.check_packet(tmp_path, key, rows, digest)
        with pytest.raises(ValueError, match="control changed"):
            paired.check_packet(
                tmp_path, key, [dict(rows[0], realized_pnl="31"), *rows[1:]], digest
            )
        rows[-1]["cycle_step_counts"] = {"9": 1}
        with pytest.raises(ValueError, match="grid steps"):
            paired.check_packet(tmp_path, key, rows, digest)
    run.write_json(tmp_path / "study.json", dict(paired_controls_sha256=digest))
    monkeypatch.setattr(paired, "ARCHIVES", {})
    assert paired.bind_controls(tmp_path, meta) == digest
    (tmp_path / "controls.json").write_text("{}")
    with pytest.raises(ValueError, match="checksum"):
        paired.bind_controls(tmp_path, meta)


def test_compare_like_for_like_and_venue_mean() -> None:
    cases = {}
    for key, spacing in paired.PROFILES.items():
        template = sample(spacing)
        for p in PERIODS:
            old = template[windows.config_id(spacing, 30, 7), p]
            for i, cfg in enumerate(paired.variants(old, key)):
                cases[cfg["id"], p] = dict(old, growth=i + (key == "E") * 10)
    scores, diff = report.compare(cases)
    assert len(scores) == 18 and len(diff) == 8
    assert all(
        r["growth_delta_pp"] == dict.fromkeys(PERIODS, "0")
        for r in scores
        if r["config_id"].endswith("-rank")
    )
    assert diff[0]["growth_delta_pp"] == dict.fromkeys(PERIODS, "-1")
    assert "P12-A-rank − P12-A-none" in report.render(scores, diff, cases)
    cases["P12-E-mean", "24-ohlc"]["funding"] = {"gate": "9999"}
    with pytest.raises(ValueError, match="funding"):
        report.compare(cases)
    cfg = dict(
        global_tp_pct="3",
        exchange_tp_pct="5",
        mr_v1=dict(wick_days=30, spacing="medium", venue_mean=True),
    )
    event = dict(
        scope_index=1,
        working_grids=2,
        grid_step_sum_half_pct=22,
        target_pct="11/2",
        equity_before="100",
        equity_at_signal="110",
        timestamp_ms=60_000,
    )
    check_signal(event, cfg, [F(100)] * 2)
    for steps in (10, 21, 34):
        with pytest.raises(ValueError, match="invalid paired grid mean"):
            check_signal(dict(event, grid_step_sum_half_pct=steps), cfg, [F(100)] * 2)
