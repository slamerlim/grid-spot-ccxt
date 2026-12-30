from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from scripts import asset_minutes, minute_series, research_sweep
from scripts import mr_listing_analysis as listing
from scripts.mr_listing_analysis import Row
from scripts.results_accounting import DAY


def _fixture(wave: int) -> list[Row]:
    rows = []
    for cid in listing.WAVES[wave - 1]:
        for j, period in enumerate(listing.PERIODS):
            m, i = int(period[:2]), int(cid[1:])
            x = np.tile([11.0 + i / 10, 13.0 + i / 10, 1.0, 2.0, 0.25, 150.0, 17.0], (m, 1))
            x[:, 0] += np.sin(np.arange(m) + i / 10) + j / 100
            x[:, 1] += 0.25 * np.cos(np.arange(m) - i / 10)
            available = 12 if m == 12 else 24
            active = available - int(i == 31)
            venue = dict(
                funding=10000.0,
                available_months=available,
                active_months=active,
                buy_count=1,
                sell_count=1,
                pnl=1.0,
                rp=2.0,
                cost_time_pct=100,
            )
            rows.append(
                dict(
                    case=cid,
                    period=period,
                    months=x.tolist(),
                    active=active,
                    available=available,
                    venues={"gate": venue},
                    wick_buy_pct=10.0,
                    wick_rp_pct=5.0,
                    delist_sales=0,
                    delist_pnl=0.0,
                    no_best_days={"1": 10.0, "5": 8.0},
                    steps={"3": 2},
                    planned_by_step={"3": 5},
                    selected_by_step={"3": 6},
                    equity_sd=float(x[:, 0].std(ddof=1)),
                    pnl_sd=float(x[:, 1].std(ddof=1)),
                    **{k: float(v) for k, v in zip(listing.FIELDS, x.mean(0), strict=True)},
                )
            )
    return rows


def test_sequential_reports_freeze_predictions_and_keep_complete_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def source(path: Path, wave: int) -> tuple[Row, list[Row]]:
        return dict(queue="same", results=str(path)), _fixture(wave)

    def pool(**kwargs: Any) -> ThreadPoolExecutor:
        return ThreadPoolExecutor(max_workers=2)

    monkeypatch.setattr(listing, "_source", source)
    monkeypatch.setattr(listing, "_case", lambda root, digest, r: r)
    monkeypatch.setattr(listing, "ProcessPoolExecutor", pool)
    out = tmp_path / "analysis"
    roots = [tmp_path / str(x) for x in (1, 2, 3)]
    first = listing.analyze(roots[:1], out)
    assert len(first["scenarios"]) == 44 and "forecast" not in first
    second = listing.analyze(roots[:2], out)
    assert len(second["scenarios"]) == 88
    assert sorted(second["forecast"]) == listing.WAVES[2]
    final = listing.analyze(roots, out)
    assert final == listing.analyze(roots, out)
    assert len(final["scenarios"]) == 128
    assert final["forecast"] == second["forecast"]
    assert final["forecast_sha256"] == research_sweep.sha256(out / "wave-2.json")
    assert sorted(final["forecast_mae"]) == sorted(listing.OBJECTIVES)
    assert not next(r for r in final["robust"] if r["case"] == "C31")["eligible"]
    assert final["robust"][0]["pareto"]
    assert len(final["contrasts"]["BUY Q − U"]["pairs"]) == 15
    assert final["contrasts"]["C19 − C18"]["pairs"] == [["C19", "C18"]]
    v = final["validation"]
    assert len(v["dsr"]) == 32 * 2 * 2 * 2 and {r["trials"] for r in v["dsr"]} == {32, 128}
    assert sorted({i["train_months"] for i in v["walk"]}) == [12, 15, 18, 21]
    assert "6 / 5 / 2" in (out / "wave-3.md").read_text()
    with pytest.raises(ValueError, match="stale earlier"):
        listing.analyze([tmp_path / "unrelated", *roots[1:]], out)


def test_study_panel_rejects_mixed_funding_duplicates_and_profit_loss_confusion() -> None:
    rows = _fixture(1)
    with pytest.raises(ValueError, match="missing or repeated"):
        listing._panel(rows + rows[:1], 1)
    with pytest.raises(ValueError, match="funding"):
        rows[-1]["venues"]["gate"]["funding"] += 1
        listing._panel(rows, 1)
    rows = _fixture(1)
    rows[0]["months"][0][-1] = -1.0
    with pytest.raises(ValueError, match="reconciliation"):
        listing._panel(rows, 1)
    names, a = listing._panel([r for i in (1, 2, 3) for r in _fixture(i)], 3)
    with pytest.raises(ValueError, match="cannot see"):
        listing._forecast(names, a)


def test_ties_and_quarter_uncertainty() -> None:
    constant = np.tile([1.0, 0.0, 1.0, 0.0, 0.0, 5.0, 3.0], (4, 2, 24, 1))
    result = listing._validation(list(listing.WAVES[0][:4]), constant)
    for stat in result["pbo"].values():
        assert stat["pct"] == 0.0 and stat["midhalf_pct"] == 50.0
    a = listing._posterior(np.full((4, 8), 0.25), 1.0)
    b = listing._posterior(np.tile([2.5, -2.0] * 4, (4, 1)), 1.0)
    assert a["low"] > 0 and a["positive"] > 0.99
    assert b["low"] < 0 < b["high"] and b["positive"] < a["positive"]


def test_activity_keeps_halt_and_rename_cost_and_fees(monkeypatch: pytest.MonkeyPatch) -> None:
    events = {
        "gate:OLD": [
            (0, True, "10", "1", "1", "10"),
            (DAY // 2, "halt", "1", None, None, "10"),
            (DAY, "out", "1", None, None, "10"),
        ],
        "gate:NEW": [
            (DAY, "in", "1", None, None, "10"),
            (DAY + DAY // 2, False, "12", "1", "1", "-10"),
        ],
    }
    doc = dict(start=0, end=2 * DAY, series="x", refs={"C00": events})
    monkeypatch.setattr(asset_minutes, "_lookup", lambda source: (Path("data/events"), doc))
    monkeypatch.setattr(asset_minutes, "_records", lambda tape, doc, cid, k: iter(events[k]))
    r = dict(
        series_sha256="x",
        packet="data",
        venues={"gate": dict(buy_count=1, sell_count=1)},
        funding={"gate": "10000"},
        holding_days="3/2",
        realized_profit="1.956",
        realized_pnl="1.956",
    )
    venue, exposure = listing._activity((Path(""), "hash", "C00", "24-ohlc"), r, [0, DAY, 2 * DAY])
    assert venue["gate"]["rp"] == venue["gate"]["pnl"] == pytest.approx(1.956)
    assert exposure.tolist() == [[1, 1, 1], [0.5, 1, 0]]
    with pytest.raises(ValueError, match="asset totals"):
        listing._activity(
            (Path(""), "hash", "C00", "24-ohlc"), dict(r, holding_days="1"), [0, DAY, 2 * DAY]
        )


def test_minute_closes_reconcile_signed_and_positive(monkeypatch: pytest.MonkeyPatch) -> None:
    frames = []
    for day, closing, net, profit in [(0, 1, 2, 3), (1, 2, 1, 0)]:
        cols = [[0] * 1440 for _ in range(11)]
        cols[0][0] = closing * 100
        cols[4][0] = net * 100
        cols[-3][0] = profit * 100
        cols[-2][0], cols[-1][0] = 4, 2
        frames.append((day * DAY, 100, cols))
    monkeypatch.setattr(minute_series, "_chart_frames", lambda *args: iter(frames))
    r = dict(
        ending_equity="10002", realized_pnl="1", realized_profit="3", buy_count=8, sell_count=4
    )
    eq, pnl, rp = listing._portfolio((Path(""), "hash", "C00", "24-ohlc"), 0, 2 * DAY, r)
    np.testing.assert_array_equal(eq[::1440], [10000, 10001, 10002])
    np.testing.assert_array_equal(pnl, [0, 2, 1])
    np.testing.assert_array_equal(rp, [0, 3, 3])
    with pytest.raises(ValueError, match="minute economics"):
        listing._portfolio(
            (Path(""), "hash", "C00", "24-ohlc"), 0, 2 * DAY, dict(r, realized_profit=Fraction(1))
        )
