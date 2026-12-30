"""Broader MR spacing keeps the reference windows and venue budgets frozen."""

from fractions import Fraction as F
from pathlib import Path

import pytest

from scripts import mr_broader as study
from scripts import mr_broader_report as report
from scripts import mr_windows as windows
from scripts import research_sweep as run
from scripts.leader_execution_audit import check_execution_settings
from scripts.mr_isolation_report import PERIODS, Cases, Row
from scripts.mr_study import plans_for
from scripts.research_sweep_binary import engine_results

from . import test_mr_adaptive as adaptive
from .test_mr_windows_report import sample
from .test_research_sweep_gap_policy import engine as engine
from .test_research_sweep_gap_policy import source
from .test_sweep_mr_ladder import _plan
from .test_sweep_mr_windows import WIDE, _windows
from .test_sweep_portfolio_selection import feature_file, observation


def _prepare(root: Path, patch: pytest.MonkeyPatch) -> Row:
    cache = root / "windows.bin"
    cache.write_bytes(b"fixture")
    source = dict(
        id=windows.TEMPLATE,
        mr_v1=dict(wick_rank=True, wick_signal="either"),
        venue_funding_v1={"gate": "10000"},
    )
    meta: Row = dict(
        windows_features_v1=dict(path=str(cache), sha256=run.sha256(cache)), templates={}
    )
    for p in PERIODS:
        path = root / "templates" / f"{p}.json"
        run.write_json(
            path,
            dict(
                configurations=[source], abn_features_v1={}, wick_features_v1={}, runtime_limits={}
            ),
        )
        meta["templates"][p] = run.sha256(path)
    folder = root / "archive"
    run.write_json(
        folder / "study.json",
        dict(binary_sha256="old", adaptive=dict(meta, stage="windows", spacing="narrow")),
    )
    run.write_json(
        folder / "status.json",
        dict(
            status="COMPLETE",
            completed=72,
            total=72,
            study_sha256=run.sha256(folder / "study.json"),
            results_sha256="archived",
        ),
    )
    run.write_json(
        folder / "windows-report.json",
        dict(
            spacing="narrow",
            results_sha256="archived",
            scenarios=[
                dict(config_id=k, period=p, **row) for (k, p), row in sample("narrow").items()
            ],
        ),
    )
    run.write_json(
        folder / "handoff.json",
        dict(
            status_sha256=run.sha256(folder / "status.json"),
            report_sha256=run.sha256(folder / "windows-report.json"),
        ),
    )
    patch.setattr(study, "ARCHIVES", {"A": folder})
    patch.setattr(windows, "prepare_inputs", lambda root: meta)
    patch.setattr(study, "snapshot_study", lambda root, binary: None)
    study.prepare(root, root / "grid_backtest")
    return run.read_json(root / "adaptive.json")


def test_frozen_controls_and_complete_packets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    meta = _prepare(tmp_path, monkeypatch)
    assert meta["stage"] == "broader" and meta["control_build_sha256"] == "old"
    # The launch must no longer depend on the completed study's output tree.
    monkeypatch.setattr(study, "ARCHIVES", {})
    refs = study.references(tmp_path, meta)
    plans = plans_for(tmp_path)
    assert plans.keys() == refs.keys() and len(plans) == 8
    assert sum(p["threads"] for p in plans.values()) == 32
    for name, plan in plans.items():
        assert plan["windows_features_v1"] == meta["windows_features_v1"]
        assert not {"wick_features_v1", "abn_features_v1"} & plan.keys() and not plan["resume"]
        assert len(plan["configurations"]) == 9
        ref = refs[name]
        w = name[-4:]
        assert ref["config_id"] == f"P12-A-{w}-s07"
        rows = []
        for cfg in plan["configurations"]:
            spacing = cfg["mr_v1"]["spacing"]
            assert cfg["id"] == f"P12-{spacing}-{w}-s07"
            assert F(cfg["step_pct"]) == (10 if spacing == "wide" else 3)
            assert cfg["mr_v1"] == dict(ref["mr_v1"], spacing=spacing)
            assert cfg["venue_funding_v1"] == ref["funding"]
            counts = dict.fromkeys(map(str, study.STEPS[spacing]), 2)
            rows.append(
                dict(
                    ref,
                    config_id=cfg["id"],
                    mr_v1=cfg["mr_v1"],
                    cycle_step_counts=counts,
                    cycle_level_counts=counts,
                )
            )
        study.check_packet(tmp_path, name, rows, meta)
        rows[0].update(cycle_step_counts={"4": 1}, cycle_level_counts={"4": 2})
        with pytest.raises(ValueError, match="unexpected broader"):
            study.check_packet(tmp_path, name, rows, meta)
    (tmp_path / "controls.json").write_text("{}")
    with pytest.raises(ValueError, match="checksum"):
        plans_for(tmp_path)


def test_matched_windows_do_not_mix_controls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    meta = _prepare(tmp_path, monkeypatch)
    refs = study.references(tmp_path, meta)
    cases: Cases = {}
    for packet, plan in plans_for(tmp_path).items():
        raw = refs[packet].copy()
        p = raw.pop("period")
        raw.pop("config_id")
        for variant in plan["configurations"]:
            mr = variant["mr_v1"]
            cases[variant["id"], p] = dict(
                raw, mr_v1=mr, growth=raw["growth"] + 1, hold="2", dd="2"
            )
    run.write_json(tmp_path / "results.json", {})
    run.write_json(
        tmp_path / "status.json", dict(results_sha256=run.sha256(tmp_path / "results.json"))
    )
    monkeypatch.setattr(report, "load", lambda root, stage: cases)
    report.main(tmp_path)
    doc = run.read_json(tmp_path / "broader-report.json")
    assert len(doc["ranking"]) == 18 and len(doc["scenarios"]) == 72
    assert "P12-wide-w030-s07" in (tmp_path / "broader-report.md").read_text()
    for row in doc["ranking"]:
        assert row["control"] == "P12-A-" + row["config_id"].split("-", 2)[2]
        assert set(row["growth_delta_pp"].values()) == {"1"}
        assert set(row["dd_delta"].values()) == {"-1"}
        assert set(row["hold_delta"].values()) == {"1"}
        assert set(row["wick_share_local_pct_delta"].values()) == {None}
    cases["P12-wide-w030-s07", "24-ohlc"]["funding"] = {"gate": "1"}
    with pytest.raises(ValueError, match="funding"):
        report.main(tmp_path)


def test_publication_handoff(tmp_path: Path) -> None:
    adaptive.test_handoff_retries_publication_and_deletes_only_after_report(
        tmp_path, "broader", "broader"
    )


def test_runner_packet_needs_no_wide_neighbor(engine: Path, tmp_path: Path) -> None:
    # Steps greater than 10% must work even when no old wide profile shares the cache.
    markets = [source(tmp_path / "prices", "gate", f"M{i:03}", [100]) for i in range(257)]
    plan = _plan(tmp_path, markets, **WIDE, wick_minimum=True)
    control = plan["configurations"][0]
    control.update(tp_pct="8", exchange_tp_pct="5", global_tp_pct="3")
    control["portfolio_selection_v1"].update(top_k=1, one_per_venue=True)
    features = {m["id"]: [observation(1 if i == 0 else 0.1)] for i, m in enumerate(markets)}
    plan.update(
        block_bytes=256 * 1024,
        threads=2,
        wide_control_risk_v1=True,
        selection_features=feature_file(tmp_path / "past.bin", markets, features),
    )
    _windows(tmp_path, plan, {}, bytes(24 * 16 * len(markets)))
    reports = []
    for include_wide in (True, False):
        folder = tmp_path / ("all" if include_wide else "new")
        cfgs = [
            c for c in study.variants(control, 7) if include_wide or c["mr_v1"]["spacing"] != "wide"
        ]
        plan.update(configurations=cfgs, output_dir=str(folder / "engine"))
        summary = run.engine_run(engine, plan, folder)["summary"]
        rows = list(engine_results(folder / "engine", summary))
        for cfg, row in zip(cfgs, rows, strict=True):
            check_execution_settings(cfg, row, plan, freshness="last_known_capped")
            (picked,) = row["portfolio_selection"]["end_selected"]
            assert F(picked["cycle_step_pct"]) == max(study.STEPS[cfg["mr_v1"]["spacing"]])
        reports.append([r["portfolio_selection"] for r in rows])
    assert reports[0][:-1] == reports[1]
