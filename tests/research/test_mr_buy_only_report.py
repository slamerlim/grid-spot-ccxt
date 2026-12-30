"""Independent minute risk and comparison across both fixed-SELL batches."""

from fractions import Fraction as F
from pathlib import Path

import pytest

from scripts import minute_series as ms
from scripts import mr_buy_only_report as report
from scripts import mr_defense_report as defense
from scripts import mr_rank_report as rank
from scripts import research_sweep as run
from scripts.mr_isolation_report import PERIODS, Cases, Row
from scripts.results_accounting import DAY


def test_recovery_restarts_at_last_peak_and_frames_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    minute = ms.MINUTE
    scope = dict(
        start_ms=0, end_ms=2 * DAY, capital=10000, scope=0, positions=[[0, 1440], [DAY, 1440]]
    )
    doc = dict(scopes={"total": scope}, packet="a", config=0, bytes=0)
    (tmp_path / "a.bin.zst").touch()
    monkeypatch.setattr(ms, "_select", lambda *_: doc)
    daily = [[0] * 1439 + [1000], [-1200, -1000, 2200] + [0] * 1437]

    def frame(_stream: object, p: list[int], *_: object) -> tuple[int, list[list[int]]]:
        zeros = [0] * 1440
        return 1, [[1000 if p[0] else 0] + [0] * 1439, zeros, zeros, daily[p[0] // DAY]]

    monkeypatch.setattr(ms, "_frame", frame)
    row = dict(
        config_id="X",
        period="12-ohlc",
        packet="a",
        initial_capital=10000,
        days=2,
        ending_equity=11000,
    )
    risk = report._risk(tmp_path, "x", row)
    assert F(risk["dd_pct"]) == 20
    assert risk["peak_ms"] == DAY and risk["trough_ms"] == DAY + 2 * minute
    assert risk["recovery_minutes"] == 3
    daily[1][2] = 0
    row["ending_equity"] = 8800
    assert report._risk(tmp_path, "x", row)["recovery_minutes"] is None
    row["ending_equity"] = 9000
    with pytest.raises(ValueError, match="minute Equity"):
        report._risk(tmp_path, "x", row)


@pytest.mark.parametrize("lift", [False, True])
def test_buy_only_report_matched_comparisons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lift: bool
) -> None:
    suffix = "-lift" if lift else ""

    def batch(root: Path, reuse: bool) -> tuple[str, int, list[Row], Cases]:
        b = int(root.name)
        data: Cases = {}
        catalogue = []
        for i in range((b - 1) * 12 + 1, b * 12 + 1):
            cid = f"P12-F{i:02d}-test{suffix}"
            policy: Row = dict(
                local_tp="fixed",
                max_step_pct=rank.CAPS[(i - 1) % 4],
                wick_signal="up" if i > 8 else "either",
            )
            if lift:
                policy["lift_open_grid"] = True
            catalogue.append(dict(id=cid, mr_v1=policy))
            for p in PERIODS:
                m = int(p[:2])
                venues = {
                    v: dict(available_months=m, active_months=m, buy_count=2, sell_count=2)
                    for v in defense.VENUES
                }
                data[cid, p] = dict(
                    venues=venues,
                    months=m,
                    full_coverage=True,
                    monthly_equity_pct=10,
                    holding_days=1,
                    realized_pnl=1000 * m,
                    realized_profit=1100 * m,
                    dd=2,
                    daily_dd=1,
                    minute={"dd_pct": "2"},
                    variance=0,
                    tail=0,
                    negative=0,
                    negative_realized_pnl_days=0,
                    rp_flat=1,
                    buy_count=14,
                    sell_count=14,
                    global_tp_signals=2,
                    venue_tp_signals=5,
                    funding={"same": "10000"},
                    cycle_step_counts={"4": 1},
                    cycle_level_counts={"4": 8},
                    wicks=dict(local_profit=100, wick_profit=25, wick_buys=7),
                    monthly_pnl=[10] * m,
                    monthly_equity=[10] * m,
                )
                if lift:
                    data[cid, p]["grid_uplifts_v1"] = dict(raised=9, raised_with_sell=2)
        return root.name, b, catalogue, data

    monkeypatch.setattr(report, "_read", batch)
    first, second = tmp_path / "1", tmp_path / "2"
    for root in (first, second):
        report.write_report(root)
        assert run.read_json(root / "buy_only-report.json")["results_sha256"] == root.name
    report.write_report(first, second)
    result = run.read_json(second / "buy_only-combined.json")
    assert result["results_sha256"] == ["1", "2"]
    assert result["paired"]["ranked_minus_listing_cap4"]["pairs"] == [
        ["P12-F01-test" + suffix, "P12-F17-test" + suffix],
        ["P12-F02-test" + suffix, "P12-F21-test" + suffix],
    ]
    assert len(result["paired"]["ranked_half_minus_F02"]["pairs"]) == 4
    assert result["bias"]["OHLC"]["dsr"]["raw_trials"] == 24
    assert result["worst"]["P12-F01-test" + suffix]["dd"] == 2
    case = result["cases"]["P12-F24-test" + suffix]["24-ohlc"]
    assert (case["growth"], case["pnl"], case["rp"], case["buy"], case["sell"]) == (
        10,
        10,
        11,
        50,
        25,
    )
    text = (second / "buy_only-combined.md").read_text()
    assert text.count("| P12-F") == 96
    assert ("grid_uplifts_v1" in case) is lift
    assert text.count(" 2 / 9 |") == (96 if lift else 0)
    _, _, mixed, rows = batch(first, False)
    mixed[0]["mr_v1"]["lift_open_grid"] = not lift
    with pytest.raises(ValueError, match="mixed grid lift"):
        report.analyze(mixed, rows)
