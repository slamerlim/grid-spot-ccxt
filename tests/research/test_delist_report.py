import json
from pathlib import Path
from typing import Any

import pytest

from scripts.delist_report import MODES, PERIODS, report
from scripts.research_sweep_reference import VENUES


def _panel(label: str) -> list[dict[str, Any]]:
    rows = []
    for mode in MODES:
        for period in PERIODS:
            months = int(period[:2])
            venues = {
                v: dict(buy_count=2, sell_count=1, active_months=months, available_months=months)
                for v in VENUES
            }
            venues["xt"].update(available_months=7, active_months=7)
            rows.append(
                dict(
                    label=label,
                    mode=mode,
                    period=period,
                    order=period[3:].upper(),
                    months=months,
                    prior_pct=12.5,
                    spent_peak="100",
                    spent="70",
                    stuck_spent="60" if mode == "stop_only" else "41/2",
                    rp=str(10 * months),
                    holding_days="8/3",
                    max_drawdown="3",
                    ticker_crossings=[],
                    sell_count=7,
                    buy_count=14,
                    venue_tp_signals=8,
                    venue_tp_completed=6,
                    global_tp_signals=3,
                    global_tp_completed=2,
                    venues=venues,
                )
            )
    return rows


def test_interim_pairs_exact_rp_coverage_and_july_event(tmp_path: Path) -> None:
    rows = _panel("P10")
    for r in rows:
        if r["period"] == "24-olhc":
            r["july5"] = dict(rp="-12", gate59_spent="27/2", gate56_spent="10")
    rows[-1].update(rp="239.9999999999999999999", ticker_crossings=[dict(source_id="gate:DON")])
    rows[-1]["venues"]["xt"]["active_months"] = 6
    report(tmp_path, rows[::-1], final=False)
    result = json.loads((tmp_path / "comparison.json").read_text())
    assert result["verdict"] == {"block_entries": None, "block_all": None}
    p10 = result["strategies"]["P10"]
    assert p10["stop_only"]["goal"] and p10["stop_only"]["coverage"]
    assert not p10["block_entries"]["goal"] and not p10["block_entries"]["coverage"]
    assert p10["block_entries"]["crossings"] == ["gate:DON"]
    s = result["summary"]["block_entries"]["24-olhc"]
    assert s["tp"]["global_tp_completed"] == 2 and s["tp"]["venue_tp_completed"] == 6
    assert s["venues"]["xt"]["available_months"] == 7
    assert s["median_change"]["stuck_spent"] == "-79/2"
    assert "|Контроль|-12,000|13,500|10,000|" in (tmp_path / "comparison.md").read_text()


def test_final_verdict_requires_both_metrics_in_each_scenario(tmp_path: Path) -> None:
    rows = [row for i in range(72) for row in _panel(str(i))]
    for row in rows:
        if row["mode"] == "block_all" and row["period"] == "12-olhc":
            row["holding_days"] = "2.66666666666666666666666667"
    report(tmp_path, rows, final=True)
    result = json.loads((tmp_path / "comparison.json").read_text())
    assert result["verdict"] == {"block_all": False, "block_entries": True}


def test_unmatched_rows_are_not_published(tmp_path: Path) -> None:
    rows = _panel("A")
    for panel in (rows[:-1], rows + rows[:1]):
        with pytest.raises(ValueError, match="incomplete or duplicate"):
            report(tmp_path, panel, final=False)
    with pytest.raises(ValueError, match="incomplete or duplicate"):
        report(tmp_path, rows, final=True)
    rows[-1]["prior_pct"] = 3
    with pytest.raises(ValueError, match="archive"):
        report(tmp_path, rows, final=False)
    assert not list(tmp_path.iterdir())
