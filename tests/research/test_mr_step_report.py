"""Step sensitivity compares matched paths and never substitutes another venue budget."""

import json
from fractions import Fraction as F
from itertools import product
from pathlib import Path

import pytest

from scripts import mr_step_report as report
from scripts import research_sweep as run
from scripts.equity_variants import PROFILES
from scripts.mr_isolation_report import PERIODS, Cases, Row


def test_step_report_matches_archived_and_new_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "new"
    parent = tmp_path / "equity-mr-resilience-20261228"
    prior: list[Row] = []
    controls: list[Row] = []
    rows: list[Row] = []
    new: Cases = {}
    for p, step, mode, period in product(PROFILES, report.STEPS, report.MODES, PERIODS):
        name = report.cid(p, step, mode)
        i = PROFILES.index(p) * 4 + PERIODS.index(period)
        offset = {"wick": 0, "buy": 1, "sell": 3, "both": 7}[mode]
        case = dict(
            growth=str(100 * i + 2 * step - offset),
            dd=str(5 - step),
            worst_30d=str(F(step - offset, 3)),
            days_below=step + offset,
            hold="3/2",
            uid="a" * 32,
            coverage=i != 7,
        )
        entry = dict(config_id=name, period=period, funding={"x": str(i), "y": str(10000 - i)})
        if step == 2 or mode == "wick":
            controls.append(dict(config_id=name, period=period, **case))
            if step != 2:
                prior.append(entry)
        else:
            new[name, period] = case
            rows.append(entry)

    run.write_json(parent / "study.json", {})
    run.write_json(parent / "results.json", prior)
    monkeypatch.setattr(report, "STUDY_SHA", run.sha256(parent / "study.json"))
    monkeypatch.setattr(report, "RESULTS_SHA", run.sha256(parent / "results.json"))
    run.write_json(parent / "resilience.json", dict(source=report.RESULTS_SHA, cases=controls))
    monkeypatch.setattr(report, "REPORT_SHA", run.sha256(parent / "resilience.json"))
    run.write_json(root / "study.json", dict(steps_parent_sha256=report.STUDY_SHA))
    run.write_json(
        root / "status.json",
        dict(
            status="COMPLETE", completed=48, total=48, study_sha256=run.sha256(root / "study.json")
        ),
    )
    run.write_json(root / "results.json", rows)

    def daily(folder: Path, matched: list[Row], *, rolling_30: bool) -> Cases:
        assert folder == root and matched == rows and rolling_30
        return new.copy()

    monkeypatch.setattr(report, "daily_cases", daily)
    report.main(root)
    summary = json.loads((root / "steps.json").read_bytes())
    assert len(summary["cases"]) == 96
    assert len(summary["changes"]) == 168
    deltas = {(r["before"], r["after"], r["period"]): r for r in summary["changes"]}
    assert len(deltas) == 168
    for p, period in product(PROFILES, PERIODS):
        d = deltas[f"{p}-mrr-buy-oc", f"{p}-mrs-s4-buy-oc", period]
        assert F(d["growth"]) == 4 and F(d["dd"]) == -2
        d = deltas[f"{p}-mrr-step3", f"{p}-mrs-s3-both-oc", period]
        assert F(d["growth"]) == -7 and F(d["worst_30d"]) == F(-7, 3)
    text = (root / "steps.md").read_text()
    assert text.count("record=") == 96 and text.count(" → ") == 42
    assert "P12 · 3% | -1,00 | 2,00 | 10 | -1,33 | 1,50 | 16/16" in text
    assert "Q10 · 4% | 401,00 | 1,00 | 11 | -1,00 | 1,50 | 12/16" in text

    run.write_json(root / "results.json", rows[:-1] + [rows[0]])
    with pytest.raises(ValueError, match="roster"):
        report.matched_cases(root)
    run.write_json(root / "results.json", [dict(rows[0], funding=rows[1]["funding"]), *rows[1:]])
    with pytest.raises(ValueError, match="balances"):
        report.matched_cases(root)
    run.write_json(parent / "resilience.json", {"cases": []})
    with pytest.raises(ValueError, match="checksum mismatch"):
        report.matched_cases(root)
