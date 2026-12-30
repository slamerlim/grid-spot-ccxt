from __future__ import annotations

import struct
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest

from scripts import leader_execution_extremes as audit
from scripts.results_accounting import DAY, METRICS
from scripts.stability_archive import day
from scripts.stability_drivers import END, Fill, Journal


def _book() -> Journal:
    return Journal(dict(aggregate_cycles=dict(tp_exit_episodes_v1=[])))


def _row(peak: str, rp: str, spent: str, result: str, held: str) -> dict[str, Any]:
    bars = [["0"] * 4 for _ in METRICS]
    bars[0][3], bars[1][3], bars[8][3] = result, rp, spent
    return dict(peak=peak, rp=rp, daily={"total": [[END - DAY, bars]]}, exact_holding=held)


def test_per_lot_ages_exclude_threshold_day_and_future_mark(tmp_path: Path) -> None:
    # A single position has multiple ages. The last close before cutoff is stale.
    p = tmp_path / "marks.bin"
    p.write_bytes(
        struct.pack("<q4f", END - 31 * DAY, 1, 1, 1, 1) + struct.pack("<q4f", END, 3, 3, 3, 3)
    )
    sources = {"xt:M": dict(path=str(p), records=2)}
    book = _book()
    for i, age in enumerate((181, 180, 90, 30), 1):
        book.feed(dict(at=END - age * DAY, fills=[["xt:M", True, "1", "25"]], spent=str(i * 25)))
    r = _row("100", "0", "100", "-0.2", "481/4")
    assert book.fills[END - 90 * DAY][0].kind == "buy"
    ages = audit._ages(r, book, sources, "OLHC")
    assert ages["peak"]["older_pct"] == {"30": "75", "90": "50", "180": "0"}
    assert ages["end"]["older_pct"] == {"30": "75", "90": "50", "180": "25"}
    assert ages["end"]["positions"]["xt:M"]["candle_ms"] == END - 31 * DAY
    assert ages["closed_days"] is None
    with pytest.raises(ValueError, match="holding"):
        audit._ages(dict(r, exact_holding="30"), book, sources, "OLHC")
    with pytest.raises(ValueError, match="ending equity"):
        audit._ages(_row("100", "0", "100", "0", "481/4"), book, sources, "OLHC")


def test_first_peak_after_complete_phase_and_empty_cutoff(tmp_path: Path) -> None:
    book = _book()
    t = END - 10 * DAY
    p = tmp_path / "pair.bin"
    p.write_bytes(struct.pack("<q4f", t, 1, 1, 1, 1))
    book.feed(dict(at=t, fills=[["gate:M", True, "1", "50"]] * 2, spent="100"))
    book.feed(
        dict(
            at=t + 5 * DAY,
            fills=[["htx:M", True, "1", "60"], ["gate:M", False, "2", "-100"]],
            spent="60",
        )
    )
    book.feed(dict(at=t + 9 * DAY, fills=[["htx:M", False, "2", "-60"]], spent="0"))
    r = _row("100", "159.04", "0", "159.04", "37/8")
    ages = audit._ages(r, book, {"gate:M": dict(path=str(p), records=1)}, "OHLC")
    assert ages["peak"]["at"] == t
    assert ages["closed_days"] == "37/8"
    assert ages["extra_same_phase_buys"] == 1
    assert ages["largest_burst"] == dict(pair="gate:M", count=2, at=t)
    assert ages["end"]["older_pct"] == dict.fromkeys(("30", "90", "180"))


def test_rp_loss_equity_gain_and_observed_recovery() -> None:
    origin = END - 10 * DAY
    later = origin + 7 * DAY
    scope = dict(
        first_ms=origin,
        extremes={
            "rp": {"worst": ["-2", [[0, 0]]], "best": ["0", [[7, 7]]], "widest": ["0", [[0, 7]]]}
        },
    )
    bars = [[str(x)] * 4 for x in (1, -2, "-12.02", "-12.02", 0, "13.02", 0, "13.02", 10)]
    days = [(origin, bars), (later, [["0"] * 4 for _ in METRICS])]
    fills = [
        Fill(origin, "xt:B", D(15), D(15), D(1), D(0), "buy", None),
        Fill(origin, "xt:B", D(-5), D(-5), D(1), D(-2), "venue", origin - 1000),
    ]
    change = audit._changes(scope, days, {origin: fills})[day(origin)]
    assert change["recovery_ms"] == {"rp": later}
    assert change["open_change"] == "3"
    assert change["released"] == "5"
    with pytest.raises(ValueError, match="daily movement"):
        audit._changes(scope, days, {})
    assert audit._changes(scope, days[:1], {origin: fills})[day(origin)]["recovery_ms"] == {
        "rp": None
    }


def test_relative_to_venue_dates_are_rebased_before_matching() -> None:
    first = END - 12 * DAY
    row = dict(
        scopes={
            "xt": dict(
                first_ms=first + 8 * DAY, extremes={"spent": {"low": ["0", [[0, 1], [3, 3]]]}}
            )
        }
    )
    result = audit._aligned(row, first)
    assert result["xt"]["spent"]["low"] == ["0", [[8, 9], [11, 11]]]


def test_refuse_mixed_or_duplicate_scenarios_before_reading_results(tmp_path: Path) -> None:
    panel = [
        dict(base=b, stage="prepost", months=m, order=o)
        for b in "ABCDE"
        for m in (12, 24)
        for o in ("ohlc", "olhc")
    ]
    for wrong in [panel[0], dict(panel[-1], stage="other")]:
        with pytest.raises(ValueError, match="incomplete full grid"):
            audit.analyze([*panel[:-1], wrong], tmp_path)
    assert not (tmp_path / "extremes.bin").exists()
