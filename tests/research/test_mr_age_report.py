from pathlib import Path

import pytest

from scripts import mr_age_report as report
from scripts import research_sweep as run
from scripts.mr_inputs import write
from scripts.mr_isolation_report import PERIODS, Cases
from scripts.mr_windows import config_id

from .test_mr_windows_report import sample


@pytest.fixture
def cases() -> Cases:
    reference = sample("narrow")
    return {
        (cid, p): dict(
            reference[config_id("narrow", 30, 7), p],
            listing_days_v1=days,
            dd="1/2" if days == 30 else "1/3",
            wicks=dict(wick_buys=1 if days == 30 else 0),
            tp_wait=dict(open_cost="2"),
            spent_peak="80",
        )
        for cid, days in ((report.CONTROL, 30), (report.TEST, 7))
        for p in PERIODS
    }


def test_age_report_pairs_paths_and_preserves_exact_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cases: Cases
) -> None:
    cases[report.TEST, "24-olhc"]["growth"] = "23"
    write(tmp_path / "results.json", [])
    digest = run.sha256(tmp_path / "results.json")
    write(tmp_path / "status.json", dict(results_sha256=digest))
    monkeypatch.setattr(report, "load", lambda root, stage: cases)
    report.main(tmp_path)
    saved = run.read_json(tmp_path / "age-report.json")
    assert saved["results_sha256"] == digest
    assert len(saved["scenarios"]) == 8
    assert {r["pnl"] for r in saved["ranking"]} == {"-1"}
    assert {r["profit"] for r in saved["ranking"]} == {"5"}
    changes = saved["differences"]
    assert [d["growth"] for d in changes] == ["0", "0", "0", "-1"]
    for d in changes:
        assert d["dd"] == "-1/6"
        assert d["wick_share_buy_pct"] == "-100/3"
        assert d["wick_share_local_pct"] is None
    assert "24-olhc | -1,00 | -0,17" in (tmp_path / "age-report.md").read_text()


def test_age_report_rejects_different_periods_policy_or_funding(cases: Cases) -> None:
    key = (report.TEST, "12-ohlc")
    original = cases.pop(key)
    with pytest.raises(ValueError, match="incomplete"):
        report.compare(cases)
    for change in (
        dict(listing_days_v1=30),
        dict(mr_v1={"spacing": "wide"}),
        dict(funding={"htx": "10000"}),
    ):
        cases[key] = original | change
        with pytest.raises(ValueError, match="inconsistent"):
            report.compare(cases)


def test_long_report_pins_previous_results_and_compares_against_thirty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cases: Cases
) -> None:
    historical = [dict(config_id=k, period=p, **r) for (k, p), r in cases.items()]
    reference = tmp_path / "reference.json"
    write(reference, dict(results_sha256="old", scenarios=historical))
    ref = dict(report_sha256=run.sha256(reference), results_sha256="old")
    write(tmp_path / "adaptive.json", dict(reference=ref))
    write(tmp_path / "results.json", [])
    write(tmp_path / "status.json", dict(results_sha256=run.sha256(tmp_path / "results.json")))
    new = {
        (report.LONG, p): dict(cases[report.CONTROL, p], listing_days_v1=90, dd="3/4")
        for p in PERIODS
    }
    monkeypatch.setattr(report, "load", lambda root, stage: new.copy())
    report.main(tmp_path)
    saved = run.read_json(tmp_path / "age-report.json")
    assert len(saved["scenarios"]) == 12 and saved["reference_results_sha256"] == "old"
    assert [d["dd"] for d in saved["differences"] if d["config_id"] == report.LONG] == ["1/4"] * 4
    write(reference, dict(results_sha256="other", scenarios=historical))
    with pytest.raises(ValueError):
        report.main(tmp_path)
