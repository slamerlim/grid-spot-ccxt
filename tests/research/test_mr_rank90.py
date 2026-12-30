"""Only the ranking can change relative to the pinned L30 plans."""

from pathlib import Path

import pytest

from scripts import mr_rank90 as study
from scripts import mr_rank90_report as report
from scripts import research_sweep as run
from scripts.mr_inputs import write
from scripts.mr_isolation_report import PERIODS, Cases, Row
from scripts.mr_windows import config_id
from scripts.stability_metrics import _scientific_hash

from .test_mr_windows_report import sample


def control() -> Row:
    return dict(
        id=study.CONTROL,
        mr_v1=dict(
            spacing="narrow",
            local_tp="step",
            cap_reentry=True,
            wick_rank=True,
            wick_signal="either",
            wick_days=30,
            sigma_days=7,
        ),
        venue_funding_v1={"gate": "10000"},
    )


def test_rank90_keeps_the_same_l30_control_for_all_candidates(tmp_path: Path) -> None:
    scores = tmp_path / "scores.bin"
    scores.write_bytes(b"ABN")
    meta: Row = dict(
        schema=study.SCHEMA,
        stage="rank90",
        templates={},
        abn_features_v1=dict(path=str(scores), sha256=run.sha256(scores)),
    )
    (tmp_path / "templates").mkdir()
    template = dict(
        configurations=[control()],
        usdt_listings_v1=True,
        selection_features=dict(parts=[dict(sha256="L30")]),
        windows_features_v1=dict(sha256="wick30"),
    )
    for period in PERIODS:
        write(tmp_path / "templates" / (period + ".json"), template)
        meta["templates"][period] = _scientific_hash(template)
    plans = study.matched_plans(tmp_path, meta)
    assert len(plans) == 4
    for name, p in plans.items():
        assert p["threads"] == len(p["configurations"]) == 3
        assert p["windows_features_v1"] == template["windows_features_v1"]
        for cfg, delta in zip(
            p["configurations"],
            (dict(sigma_days=90), dict(score="abn10"), dict(score="abn_eqb")),
            strict=True,
        ):
            assert cfg["mr_v1"] == control()["mr_v1"] | delta
            assert cfg["venue_funding_v1"] == control()["venue_funding_v1"]
        rows = [
            dict(
                config_id=c["id"],
                period=name[:7],
                mr_v1=c["mr_v1"],
                funding=c["venue_funding_v1"],
                listing_days_v1=30,
                cycle_step_counts={"3": 10},
                cycle_level_counts={"3": 300},
            )
            for c in p["configurations"]
        ]
        study.check_packet(name, rows, p)
        rows[1]["listing_days_v1"] = 90
        with pytest.raises(ValueError, match="inconsistent rank90 result"):
            study.check_packet(name, rows, p)
    write(tmp_path / "templates" / "12-ohlc.json", dict(template, listing_days_v1=90))
    with pytest.raises(ValueError, match="changed L30"):
        study.matched_plans(tmp_path, meta)


def test_report_reuses_only_l30_and_preserves_coverage_gaps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = sample("narrow")
    old = []
    new: Cases = {}
    for period in PERIODS:
        case = dict(
            fixture[config_id("narrow", 30, 7), period],
            listing_days_v1=30,
            mr_v1=control()["mr_v1"],
            wicks=dict(wick_buys=1),
            tp_wait=dict(open_cost="2"),
        )
        old.append(dict(case, config_id=study.CONTROL, period=period))
        old.append(dict(case, config_id="P12-A-step-cap-L07", period=period, listing_days_v1=7))
        for c in study.variants(control()):
            new[c["id"], period] = dict(case, mr_v1=c["mr_v1"])
    target = new[study.IDS[2], "24-olhc"]
    target.update(coverage=False, venues={"gate": dict(target["venues"]["gate"], active_months=19)})
    write(tmp_path / "reference.json", dict(results_sha256="prior", scenarios=old))
    write(
        tmp_path / "adaptive.json",
        dict(
            reference=dict(
                results_sha256="prior", report_sha256=run.sha256(tmp_path / "reference.json")
            )
        ),
    )
    write(tmp_path / "results.json", [])
    write(tmp_path / "status.json", dict(results_sha256=run.sha256(tmp_path / "results.json")))
    monkeypatch.setattr(report, "load", lambda root, stage: new.copy())
    report.main(tmp_path)
    out = run.read_json(tmp_path / "rank90-report.json")
    assert len(out["scenarios"]) == 16
    last = out["ranking"][-1]
    assert last["config_id"] == study.IDS[2] and last["missed"] == 5 and not last["target"]
    assert all(r["listing_days_v1"] == 30 for r in out["scenarios"])
    target["funding"] = {"htx": "10000"}
    with pytest.raises(ValueError, match="funding"):
        report.main(tmp_path)
