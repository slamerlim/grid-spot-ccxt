"""Window report uses a dynamic 30/7 reference within each path."""

from itertools import product
from pathlib import Path

import pytest

from scripts import research_sweep as run
from scripts.mr_inputs import write
from scripts.mr_isolation_report import PERIODS, Cases
from scripts.mr_windows import STEPS, config_id
from scripts.mr_windows_report import CONTROL, combined, compare, render


def sample(spacing: str, gain: int = 0) -> Cases:
    cases: Cases = {}
    for w, s, period in product((7, 14, 30, 60, 90, 180), (7, 30, 90), PERIODS):
        cid = config_id(spacing, w, s)
        n = int(period[:2])
        cases[cid, period] = dict(
            mr_v1=dict(
                spacing=spacing, wick_days=w, sigma_days=s, wick_rank=True, wick_signal="either"
            ),
            growth=n + gain + int((w, s) != (30, 7) and period == "24-ohlc"),
            funding={"gate": "10000"},
            coverage=True,
            dd="3",
            days_below=5,
            hold="1",
            worst_30d="-2",
            realized_profit=500 * n,
            realized_pnl=-100 * n,
            uid="abc",
            wick_share_local_pct=None,
            venues={"gate": dict(available_months=n, active_months=n, buy_count=3, sell_count=2)},
            cycle_step_counts={str(max(STEPS[spacing])): 3, str(STEPS[spacing][1]): 5},
        )
    return cases


def test_signed_monthly_metrics_and_paired_control() -> None:
    cases = sample("wide")
    scores = compare(cases)
    row = next(r for r in scores if r["config_id"] == "P12-w090-s90")
    assert (row["pnl"], row["profit"]) == ("-1", "5")
    assert row["growth_delta_pp"] == {p: str(int(p == "24-ohlc")) for p in PERIODS}
    assert "15% × 5, 50% × 3" in render(scores, cases)
    cases[CONTROL, "24-ohlc"]["mr_v1"]["spacing"] = "fixed"
    with pytest.raises(ValueError, match="inconsistent window"):
        compare(cases)
    cases.pop((CONTROL, "24-ohlc"))
    with pytest.raises(ValueError, match="incomplete"):
        compare(cases)


def test_combined_matrix_requires_identical_inputs(tmp_path: Path) -> None:
    queue = tmp_path / "results"
    queue.mkdir()
    extension = tmp_path / "extension"
    extension.mkdir()
    profiles = ("narrow", "narrow5", "narrow6", "narrow7", "medium", "narrow9", "narrow10")
    for gain, (letter, spacing) in enumerate(zip("abcdefg", profiles, strict=True)):
        group = queue if gain < 3 else extension
        root = group.with_name(group.name + "-" + letter)
        root.mkdir()
        cases = sample(spacing, gain)
        scores = compare(cases, spacing)
        assert f"от 3 до {4 + gain}%" in render(scores, cases, spacing)
        write(
            root / "study.json",
            dict(
                binary_sha256="common" if gain < 3 else "new",
                adaptive=dict(templates={}, windows_features_v1={}, spacing=spacing),
            ),
        )
        write(
            root / "status.json",
            dict(
                status="COMPLETE",
                study_sha256=run.sha256(root / "study.json"),
                results_sha256="results",
            ),
        )
        write(
            root / "windows-report.json",
            dict(
                spacing=spacing,
                results_sha256="results",
                scenarios=[dict(config_id=cid, period=p, **r) for (cid, p), r in cases.items()],
            ),
        )
        write(
            root / "handoff.json",
            dict(
                status_sha256=run.sha256(root / "status.json"),
                report_sha256=run.sha256(root / "windows-report.json"),
            ),
        )
    combined(queue)
    scores = run.read_json(queue / "comparison.json")["ranking"]
    assert len(scores) == 54 and scores[0]["config_id"].startswith("P12-C-")
    assert set(scores[0]["delta_vs_a_pp"].values()) == {"2"}
    assert "P12-B-w090-s90" in (queue / "comparison.md").read_text()
    proof = dict(old="common", new="new", matched=9, records=2000)
    write(extension / "extended-check.json", proof)
    combined(extension, queue)
    report = run.read_json(extension / "comparison.json")
    assert report["builds"] == {"abc": "common", "defg": "new"}
    assert len(report["ranking"]) == 126
    assert set(report["ranking"][0]["delta_vs_a_pp"].values()) == {"6"}
    assert "P12-G-w180-s90" in (extension / "comparison.md").read_text()
    write(extension / "extended-check.json", dict(proof, new="unverified"))
    with pytest.raises(ValueError, match="incompatible grid comparison"):
        combined(extension, queue)
    write(extension / "extended-check.json", proof)
    for key in "bc":
        folder = tmp_path / f"results-{key}"
        study = folder / "study.json"
        status = folder / "status.json"
        handoff = folder / "handoff.json"
        write(study, dict(run.read_json(study), binary_sha256="new"))
        write(status, dict(run.read_json(status), study_sha256=run.sha256(study)))
        write(handoff, dict(run.read_json(handoff), status_sha256=run.sha256(status)))
    with pytest.raises(ValueError, match="incompatible grid comparison"):
        combined(queue)
    check = queue / "performance-check.json"
    write(check, dict(proof, reference_sha256="c" * 64, series_sha256="b" * 64))
    with pytest.raises(ValueError, match="unverified performance build"):
        combined(extension, queue)
    write(check, dict(proof, reference_sha256="c" * 64, series_sha256="c" * 64))
    combined(queue)
    combined(extension, queue)
    assert run.read_json(extension / "comparison.json")["builds"] == {
        "a": "common",
        "bc": "new",
        "defg": "new",
    }
    (tmp_path / "results-b" / "windows-report.json").write_text("{}")
    with pytest.raises(ValueError):
        combined(queue)
