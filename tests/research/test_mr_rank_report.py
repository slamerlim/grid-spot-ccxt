"""Rank study checks on isolated published packets, including tied and null scores."""

from pathlib import Path

import numpy as np
import pytest

from scripts import mr_defense_report as defense
from scripts import mr_rank_report as report
from scripts import research_sweep as run
from scripts.mr_isolation_report import PERIODS, Row

from .test_mr_defense_report import IDS, _publish


def test_verified_rank_report_uses_only_continuous_history_for_validation(tmp_path: Path) -> None:
    root = tmp_path / "rank"
    policies: list[Row] = [dict(venue_half=h) for h in (False, True, False, True)]
    policies.extend(
        dict(spacing="ranked", max_step_pct=k, wick_signal=s)
        for k in report.CAPS
        for s in report.SIGNALS
    )
    configs = [dict(id=IDS[i], mr_v1=p) for i, p in enumerate(policies)]
    _publish(root, configs)
    study = run.read_json(root / "study.json")
    run.write_json(root / "study.json", dict(study, adaptive=dict(stage="rank")))
    status = run.read_json(root / "status.json")
    run.write_json(root / "status.json", dict(status, study_sha256=run.sha256(root / "study.json")))
    report.write_report(root)
    result = run.read_json(root / "rank-report.json")
    assert result["results_sha256"] == run.sha256(root / "results.json")
    assert len(result["cases"]) == 12
    assert (root / "rank-report.md").read_text().count("| P12-D") == 48
    r = result["cases"][IDS[0]]["24-ohlc"]
    assert r["monthly_equity"] == r["monthly_pnl"] == [240] + [0] * 23
    assert r["active"] == r["available"] == 168
    assert r["pnl"] == r["growth"] == 10 < r["rp"]
    assert result["robust"]["choice"] == IDS[11]
    assert len(result["gp"]["acquisition"]) == 10
    assert len(result["paired"]["half_minus_top"]["pnl"]["quarters"][0]) == 8
    assert result["bias"]["OLHC"]["pbo"] is None
    assert [r["train_months"] for r in result["walk"]] == [12, 15, 18, 21]
    assert all(r["growth"] == [0, 0] for r in result["walk"])
    _, _, data = defense._read(root, 12)
    data[IDS[1], "12-ohlc"]["funding"] = {}
    with pytest.raises(ValueError, match="unmatched venue balances"):
        report.analyze(configs, data)


def test_hierarchy_preserves_symmetry_and_quarter_uncertainty() -> None:
    data = np.array([[1.0, 2.0, 3.0, 4.0] * 2, [3.0, 2.0, 4.0, 1.0] * 2])
    a = report._hierarchy(data)
    b = report._hierarchy(-data)
    assert a["effect"] == pytest.approx(-b["effect"])
    assert 0 < a["effect"] < data.mean()
    assert a["p_positive"] == pytest.approx(1 - b["p_positive"])
    assert a["ci95"][0] == pytest.approx(-b["ci95"][1])
    assert report._hierarchy(data - data)["p_positive"] == pytest.approx(0.5)
    with pytest.raises(ValueError, match="paired quarters"):
        report._hierarchy(data[:, :-1])


def test_archive_contrast_uses_matched_windows_and_parameters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "before"
    ids = IDS[:3]
    monkeypatch.setattr(report, "PRIOR_IDS", ids)
    _publish(root, [dict(id=k, mr_v1=dict(spacing="narrow")) for k in IDS])
    sha, base, old = defense._read(root, 16)
    base.update(
        adaptive=dict(stage="defense", templates={}),
        delisting_mode="block_all",
        tp_freshness_v1="last_known_capped",
    )
    monkeypatch.setattr(defense, "_read", lambda *_: (sha, base, old))
    cfg = [dict(c, id="new-" + c["id"]) for c in base["catalogue"][:3]]
    meta = dict(prior=str(root), prior_results_sha256=sha, templates={}, stage="rank")
    study = dict(base, catalogue=cfg, adaptive=meta)
    data = {("new-" + k, p): old[k, p] for k in ids for p in PERIODS}
    paths = {c["id"]: {p: report._path(data[c["id"], p]) for p in PERIODS} for c in cfg}
    paths[cfg[1]["id"]]["24-olhc"]["hours"] += 3
    diff = report.prior_effect(study, data, paths)
    assert diff["deltas"][ids[1]]["24-olhc"]["hours"] == 3
    assert diff["deltas"][ids[1]]["12-olhc"]["hours"] == 0
    assert diff["paired"]["growth"]["effect"] == 0
    with pytest.raises(ValueError, match="unmatched funding-order archive"):
        report.prior_effect(dict(study, windows={}), data, paths)
    cfg[1]["mr_v1"] = dict(spacing="ranked")
    with pytest.raises(ValueError, match="changed funding-order control"):
        report.prior_effect(study, data, paths)


def test_walk_does_not_use_future_and_pbo_accounts_for_ties() -> None:
    raw = np.random.default_rng(12).normal(3, 2, size=(2, 2, 24, 2))
    v = report._validation(raw, ["a", "b"])
    chosen = v["walk"][0]["leader"]
    raw[int(chosen == "a"), :, 12:, 0] += 40
    new = report._validation(raw, ["a", "b"])
    assert new["walk"][0] == v["walk"][0]
    ties = report._bias(np.tile(np.arange(24.0), (2, 1)), ["a", "b"])
    assert ties["splits"] == 70 and ties["pbo"] == 0.5
    assert v["bias"]["OHLC"]["dsr"]["raw_trials"] == 2


def test_worst_case_regret_screen_and_gp_estimates() -> None:
    values = dict(growth=10, pnl=9, dd=4, hours=6, tail=5, sigma=3, eligible=True)
    s = {"a": values, "b": dict(values, growth=12), "c": dict(values, growth=20, eligible=False)}
    assert report._robust(s)["front"] == ["b"]
    assert report._robust({"c": s["c"]})["choice"] is None
    widths = {(k, d): f"{k}-{d}" for k in report.CAPS for d in report.SIGNALS}
    worst = {v: dict(values, growth=12 - k / 10, dd=k, hours=2 * k) for (k, _), v in widths.items()}
    result = report._gp(widths, worst)
    points = result["acquisition"]
    assert [r["ei"] for r in points] == sorted((r["ei"] for r in points), reverse=True)
    assert {r["cap"] for r in points if r["extrapolation"]} == {5, 7}
    assert all(min(r["sd"]) > 0 for r in points)
