"""Verification of the five-batch full-grid gallery import."""

from fractions import Fraction as F
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts import build_results_gallery as gallery
from scripts import publish_stability_gallery as publish
from scripts import research_sweep as run


@pytest.mark.parametrize("months", [12, 24])
def test_panel_binds_exact_signed_months_and_peak_across_period(months: int) -> None:
    monthly = [
        dict(net_profit_closed="4", net_loss_closed="1", peak_spent="7"),
        dict(net_profit_closed="1", net_loss_closed="2", peak_spent="3"),
    ] * (months // 2)
    frame = dict(performance=dict(total=dict(monthly=monthly)))
    total = dict(rp=str(months), spent_max="7", max_drawdown="1/3")
    row = dict(
        id="full-A01",
        peak="7",
        rp=str(months),
        pct=float(F(100, 7)),
        dd_pct=float(F(100, 21)),
        hold_days=float(F(2, 3)),
        monthly_peak=["7", "3"] * (months // 2),
        monthly_rp=["3", "-1"] * (months // 2),
    )
    scenario = f"full-A01/{months}m/ohlc"
    with (
        patch.object(publish, "financial_rows", return_value=({"total": total}, {})),
        patch.object(gallery, "event_times", return_value={"total": F(100)}),
        patch.object(gallery, "holding_stats", return_value={"holding_days": "2/3"}),
    ):
        card = publish._panel_case(frame, row, ["gate"], scenario, months, "ohlc")
        assert card["scenario"] == scenario and card["rate"] == F(100, 7)
        assert card["dd"] == F(100, 21) and F(card["hold"]) == F(2, 3)
        for change in (
            dict(monthly_rp=["1"] * months),
            dict(monthly_peak=["7"] * months),
            dict(peak="70000000000000000001/10000000000000000000"),
            dict(hold_days=1.0),
            dict(dd_pct=0.0),
        ):
            with pytest.raises(ValueError, match="financial results"):
                publish._panel_case(frame, {**row, **change}, ["gate"], scenario, months, "ohlc")


def test_panel_rejects_unbound_or_incomplete_batches_before_staging(tmp_path: Path) -> None:
    matrix = tmp_path / "analysis/matrix.json"
    run.write_json(
        matrix,
        dict(candidates=[dict(config=dict(id=str(i))) for i in range(67)], total=67, scenarios=268),
    )
    packets = [dict(batch=i % 5 + 1, name=str(i)) for i in range(36)]
    study = tmp_path / "study.json"
    run.write_json(
        study,
        dict(
            state="PREPARED",
            cases=268,
            plans_checked=36,
            config_count=67,
            packets=packets,
            matrix_sha256=run.sha256(matrix),
        ),
    )
    run.write_json(tmp_path / "analysis/checks.json", dict(study_sha256=run.sha256(study)))
    status = dict(status="REPLAY_COMPLETE", series=5, total=268, completed_cases=267)
    run.write_json(tmp_path / "status.json", status)
    with pytest.raises(ValueError, match="incomplete leader panel"):
        publish._read(tmp_path)
    run.write_json(tmp_path / "status.json", dict(status, completed_cases=268))
    (tmp_path / "analysis/summary67.py").write_text("# report")
    run.write_json(tmp_path / "reports/series-05/cases.json", [])
    names = [p["name"] for p in packets if p["batch"] == 1]
    run.write_json(
        tmp_path / "runs/series-01/status.json",
        dict(status="REPLAY_COMPLETE", completed=names, packets=len(names)),
    )
    run.write_json(
        tmp_path / "reports/series-01/batch.json",
        dict(binding=dict(study=run.sha256(study), script="0" * 64)),
    )
    with pytest.raises(ValueError, match="unbound leader batch"):
        publish._read(tmp_path)
    matrix.write_text("{}")
    with pytest.raises(ValueError):
        publish._read(tmp_path)
