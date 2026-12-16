"""Check TP ownership and duration-limited changes without exchange or replay calls."""

from decimal import Decimal as D
from fractions import Fraction
from pathlib import Path
from struct import pack
from typing import Any

import pytest

from scripts.results_accounting import DAY
from scripts.stability_archive import SCOPES
from scripts.stability_drivers import Fill, Journal, _account, _driver, _effects, _events, _mark

Row = dict[str, Any]


def test_takeover_counts_one_sale_and_only_global_rp() -> None:
    episodes = [
        dict(original=1, scope=v, start_ms=t, remaining=0, remaining_spent="0", last_fill_ms=4000)
        for v, t in (("gate", 2000), ("total", 3000))
    ]
    book = Journal({"aggregate_cycles": {"tp_exit_episodes_v1": episodes}})
    book.feed(dict(at=1000, spent="100", fills=[["gate:X", True, "100", "100"]], audit=[["seed"]]))
    book.feed(dict(at=4000, spent="0", fills=[["gate:X", False, "90", "-100"]], audit=[["global"]]))
    starts: Row = {v: [] for v in SCOPES}
    starts.update(gate=[2000], total=[3000])
    scopes: dict[str, Row] = {v: dict(buy=0, sell=0, rp="0") for v in SCOPES}
    scopes["gate"].update(buy=1, sell=1, rp="-10.38")
    scopes["total"].update(buy=1, sell=1, rp="-10.38")
    extra = book.finish(starts, scopes)
    global_tp = scopes["total"]["tp"]
    venue_tp = scopes["gate"]["tp"]
    assert global_tp["completed"] == global_tp["sells"] == 1
    assert Fraction(global_tp["completed_rp"]) == Fraction("-10.38")
    assert venue_tp["taken_over"] == 1 and venue_tp["completed"] == venue_tp["sells"] == 0
    assert venue_tp["rp"] == venue_tp["completed_rp"] == extra["coin_rp"] == "0"


def test_extreme_ties_and_censored_followup() -> None:
    bars = {
        i * DAY: [[str(n)] * 4 for _ in range(9)] for i, n in enumerate([0, 2, 2, 0, 1, 2, 1, 1, 3])
    }
    meta = dict(start_ms=0, end_ms=len(bars) * DAY, capital="10", spent_max="2", rp_total="3")
    activity = dict(
        buy=1,
        sell=1,
        active=1,
        possible=1,
        holding={},
        sell_days=1,
        trades=[["m", 255, 1, 1, 2, 4]],
        spent_end="3",
        dd="0",
        day_indices=list(range(8)),
    )
    rec = _account(list(bars.items()), meta, activity, 1)
    assert rec["extremes"]["quote_total"]["high"] == ["12", [[1, 2], [5, 5]]]
    assert rec["buy_days"] == 1 and rec["trade_days"] == 2
    events = _events(rec, bars)
    assert [d for d, e in events.items() if "rp.high" in e["hits"]] == [DAY, 2 * DAY, 5 * DAY]
    assert events[DAY]["d7"]["rp"] == "1" and events[2 * DAY]["d7"] is None
    assert _effects(bars, 8 * DAY) == dict(d1=None, d7=None)
    with pytest.raises(ValueError, match="missing calendar day"):
        _account(list(bars.items())[1:], meta, activity, 1)


def test_extreme_attribution_follows_candle_order_and_carries_a_missing_close(
    tmp_path: Path,
) -> None:
    path = tmp_path / "bars.bin"
    path.write_bytes(pack("<q4f", 0, 40, 45, 39, 42) + pack("<q4f", 120000, 58, 60, 57, 59))
    src = {"path": str(path), "records": 2}
    assert _mark(src, 1000, "OHLC") == (0, D(45))
    assert _mark(src, 1000, "OLHC") == (0, D(39))
    assert _mark(src, 61000, "OHLC") == (0, D(42))
    sale = Fill(61000, "gate:X", D(-40), D(-1), D(42), D("1.836"), "individual", None)
    with pytest.raises(ValueError, match="no raw candle"):
        _driver(sale, src, "OHLC")
    with pytest.raises(ValueError, match="SELL did not cross"):
        _driver(sale._replace(at=3000), src, "OHLC")
    assert _driver(sale._replace(at=1000), src, "OHLC")["observed"] == "45"


def test_driver_tracks_two_open_exits_without_reassigning_old_sale() -> None:
    book = Journal(
        {
            "independent_minute_tp_cycles_v1": True,
            "aggregate_cycles": {
                "tp_exit_episodes_v1": [
                    dict(
                        original=1,
                        scope="gate",
                        start_ms=2000,
                        remaining=0,
                        remaining_spent="0",
                        last_fill_ms=5000,
                    ),
                    dict(
                        original=1,
                        scope="gate",
                        start_ms=4000,
                        remaining=1,
                        remaining_spent="100",
                        last_fill_ms=None,
                    ),
                ]
            },
        }
    )
    book.feed(dict(at=1000, spent="100", fills=[["gate:A", True, "100", "100"]]))
    book.feed(dict(at=3000, spent="200", fills=[["gate:B", True, "100", "100"]]))
    book.feed(dict(at=5000, spent="100", fills=[["gate:A", False, "104", "-100"]]))
    scopes: dict[str, Row] = {v: dict(buy=0, sell=0, rp="0") for v in SCOPES}
    scopes["gate"].update(buy=2, sell=1, rp="3.592")
    scopes["total"].update(buy=2, sell=1, rp="3.592")
    book.finish({v: [2000, 4000] if v == "gate" else [] for v in SCOPES}, scopes)
    assert book.fills[0][-1].trigger == 2000
    stats = scopes["gate"]["tp"]
    assert stats["completed"] == stats["older_sells"] == stats["pending_owned"] == 1
    assert stats["overlap_signals"] == 1
    assert Fraction(stats["completed_rp"]) == Fraction("3.592")


def test_terminal_gap_only_in_active_books(tmp_path: Path) -> None:
    from scripts.stability_drivers import _terminal_gaps

    path = tmp_path / "minutes.bin"
    path.write_bytes(pack("<qffff", 0, 100, 100, 100, 100))
    src = {"gate:A": dict(venue="gate", path=str(path), records=1)}
    episodes = [
        dict(
            original=1,
            scope="gate",
            start_ms=2000,
            remaining=1,
            remaining_spent="100",
            last_fill_ms=None,
        )
    ]
    book = Journal(
        dict(
            aggregate_cycles=dict(tp_exit_episodes_v1=episodes),
            independent_minute_tp_cycles_v1=True,
        )
    )
    starts: Row = dict(total=[], gate=[])
    book.feed(dict(at=1000, spent="100", fills=[["gate:A", True, "100", "100"]]))
    assert not _terminal_gaps(book, src, starts, 60000)
    assert set(_terminal_gaps(book, src, starts, 120000)) == {"gate", "total"}
    book.exits.advance(3000)
    assert set(_terminal_gaps(book, src, starts, 120000)) == {"total"}
    starts["total"] = [60000]
    with pytest.raises(ValueError, match="last required quote"):
        _terminal_gaps(book, src, starts, 120000)
