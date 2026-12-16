"""Scope attribution uses actual fills after the signal and checks remaining orders."""

from fractions import Fraction as F
from typing import Any

import pytest

from scripts.stability_tp import SCOPES, _check_panel, _Exits, combine


def event(at: int, symbol: str, kind: str, price: int = 100) -> dict[str, Any]:
    buy = kind == "seed"
    return {
        "at": at,
        "audit": [[kind]],
        "fills": [[f"okx:{symbol}", buy, str(price), "100" if buy else "-100"]],
    }


def test_tp_attribution_after_takeover_and_reentry() -> None:
    book = _Exits(
        [
            dict(
                scope="okx",
                start_ms=2,
                original=2,
                remaining=0,
                remaining_spent="0",
                last_fill_ms=6,
            ),
            dict(
                scope="total",
                start_ms=4,
                original=1,
                remaining=0,
                remaining_spent="0",
                last_fill_ms=6,
            ),
            dict(
                scope="okx",
                start_ms=7,
                original=0,
                remaining=0,
                remaining_spent="0",
                last_fill_ms=None,
            ),
        ]
    )
    book.feed(event(1, "1", "seed"))
    book.feed(event(2, "2", "seed"))
    book.feed(event(3, "1", "venue", 104))
    book.feed(event(5, "1", "seed"))
    book.feed(event(6, "2", "global", 92))
    book.feed(event(7, "1", "individual", 110))
    result = book.finish()
    okx, total = (result["scopes"][s] for s in ("okx", "total"))
    assert okx["sells"] == total["sells"] == 1
    assert okx["taken_over"] == okx["empty"] == total["completed"] == 1
    assert "completed" not in okx
    assert F(okx["rp"]) == F("3.592") and F(total["rp"]) == F("-8.384")
    assert result["coin_rp"] == str(F("9.58"))
    row = dict(
        id="x",
        order="ohlc",
        months=12,
        trade_hash="h",
        peak="400",
        rp="9.576",
        month_names=["1970-01"],
        monthly_rp=["9.576"],
        cids=["o"],
        weights=[2],
        venues={"okx": dict(sell=6)},
        tp={v: [2, 7] if v == "okx" else [4] if v == "total" else [] for v in SCOPES},
    )
    merged = combine(row, {"o": result})
    assert merged["scopes"]["total"]["completed"] == 1
    assert merged["scopes"]["total"]["sells"] == 2


def test_pending_is_not_complete_and_bad_evidence_is_rejected() -> None:
    e = dict(
        scope="okx", start_ms=2, original=1, remaining=1, remaining_spent="100", last_fill_ms=None
    )
    book = _Exits([e])
    book.feed(event(1, "1", "seed"))
    stats = book.finish()["scopes"]["okx"]
    assert stats["pending"] == 1 and "sells" not in stats
    wrong = _Exits([{**e, "remaining_spent": "99"}])
    wrong.feed(event(1, "1", "seed"))
    with pytest.raises(ValueError, match="remaining inventory"):
        wrong.finish()
    bad_scope = _Exits([e])
    bad_scope.feed(event(1, "1", "seed"))
    with pytest.raises(ValueError, match="wrong SELL scope"):
        bad_scope.feed(event(3, "1", "global"))


def test_independent_cycles_credit_older_orders_to_their_own_signal_once() -> None:
    # Venue 2 owns A/B, venue 4 only C. Global 7 takes over B/C and claims D.
    # Venue 9 claims E. Global 11 takes E and F, leaving B/C/D with global 7.
    episodes = [
        dict(
            scope=scope,
            start_ms=t,
            original=n,
            remaining=k,
            remaining_spent=str(100 * k),
            last_fill_ms=last,
        )
        for t, scope, n, k, last in (
            (2, "okx", 2, 0, 12),
            (4, "okx", 1, 1, None),
            (7, "total", 3, 2, 12),
            (9, "okx", 1, 1, None),
            (11, "total", 2, 2, None),
        )
    ]
    tape = [
        event(1, "A", "seed"),
        event(2, "B", "seed"),
        event(3, "C", "seed"),
        event(5, "A", "venue", 101),
        event(6, "D", "seed"),
        event(8, "E", "seed"),
        event(10, "F", "seed"),
        event(12, "B", "global", 102),
    ]
    book = _Exits(episodes, independent=True)
    for phase in tape:
        book.feed(phase)
    result = book.finish()
    venue, portfolio = (result["scopes"][s] for s in ("okx", "total"))
    assert venue["signals"] == 3 and portfolio["signals"] == 2
    assert venue["overlap_signals"] == portfolio["overlap_signals"] == 1
    assert venue["older_sells"] == venue["sells"] == 1
    assert portfolio["older_sells"] == portfolio["sells"] == 1
    assert F(venue["rp"]) == F("0.598") and F(portfolio["rp"]) == F("1.596")
    assert portfolio["pending_owned"] == 4 and not venue.get("pending_owned")
    summary = combine(
        dict(
            id="x",
            order="ohlc",
            months=12,
            trade_hash="h",
            peak="500",
            rp="2.194",
            month_names=["1970-01"],
            monthly_rp=["2.194"],
            cids=["o"],
            weights=[1],
            venues={"okx": dict(sell=2)},
            tp=result["starts"],
        ),
        {"o": result},
    )
    month = summary["monthly"]["1970-01"]
    assert month["global_older_sells"] == month["venue_older_sells"] == "1"
    old = _Exits(episodes)
    with pytest.raises(ValueError, match="overlapping"):
        for phase in tape:
            old.feed(phase)
    with pytest.raises(ValueError, match="invalid independent"):
        _Exits(episodes, independent=True, restart=True)


HOUR = 3_600_000


def test_two_detached_generations_keep_original_owners_and_month_of_fill() -> None:
    feb = 31 * 24 * HOUR
    sold = dict(original=1, remaining=0, remaining_spent="0", last_fill_ms=feb)
    book = _Exits(
        [
            dict(scope="okx", start_ms=2, **sold),
            dict(scope="total", start_ms=3, detached=[["okx:X", HOUR + 3]], **sold),
            dict(
                scope="total",
                start_ms=HOUR + 5,
                original=1,
                remaining=1,
                remaining_spent="100",
                last_fill_ms=None,
                detached=[["okx:Y", 2 * HOUR + 5]],
            ),
            dict(
                scope="okx",
                start_ms=2 * HOUR + 6,
                original=0,
                remaining=0,
                remaining_spent="0",
                last_fill_ms=None,
            ),
        ],
        restart=True,
    )
    book.feed(event(1, "X", "seed"))
    book.feed(event(HOUR + 4, "Y", "seed"))
    book.feed(event(feb, "X", "global", 92))
    book.feed(event(feb + 1, "X", "seed"))
    book.feed(event(feb + 2, "X", "individual", 110))
    result = book.finish()
    total, okx = (result["scopes"][s] for s in ("total", "okx"))
    assert total["signals"] == total["detached"] == 2
    assert total["sells"] == total["detached_sells"] == total["completed"] == 1
    assert total["pending"] == okx["taken_over"] == okx["empty"] == 1
    assert okx["rp"] == "0" and "sells" not in okx
    assert F(total["detached_rp"]) == F(total["rp"]) == F("-8.384")
    assert F(result["coin_rp"]) == F("9.58")
    row = dict(
        id="BC12-seats-skip-portfolio-base-restart",
        order="ohlc",
        months=2,
        trade_hash="",
        peak="400",
        rp="2.392",
        month_names=["1970-01", "1970-02"],
        monthly_rp=["0", "2.392"],
        cids=["c"],
        weights=[2],
        venues={"okx": dict(sell=4)},
        tp=result["starts"],
    )
    merged = combine(row, {"c": result})
    scope = merged["scopes"]["total"]
    assert scope["signals"] == 2 and scope["detached"] == 4
    assert scope["detached_sells"] == scope["sells"] == 2
    assert F(scope["detached_rp"]) == F(scope["rp"]) == F("-16.768")
    jan, february = merged["monthly"].values()
    assert jan["global_detached"] == "4" and "global_completed" not in jan
    assert february["global_completed"] == "1"
    assert february["global_sales"] == february["global_detached_sells"] == "2"
    assert february["global_detached_rp"] == february["global_rp"] == scope["rp"]
    with pytest.raises(ValueError, match="restart policy"):
        combine(dict(row, id="B-seats-skip-portfolio-base-wait"), {"c": result})


def test_detachment_requires_a_unique_live_global_claim_and_blocks_rebuys() -> None:
    detach = ["okx:X", HOUR + 2]
    episode = dict(
        scope="total",
        start_ms=2,
        original=1,
        remaining=1,
        remaining_spent="100",
        last_fill_ms=None,
        detached=[detach],
    )
    with pytest.raises(ValueError, match="invalid global TP detachment"):
        _Exits([episode])
    with pytest.raises(ValueError, match="invalid global TP detachment"):
        _Exits([dict(episode, scope="okx")], restart=True)
    with pytest.raises(ValueError, match="invalid global TP detachment"):
        _Exits([dict(episode, detached=[["okx:X", HOUR + 1]])], restart=True)
    for detached in ([detach, detach], [["okx:Y", HOUR + 2]]):
        bad = _Exits([dict(episode, detached=detached)], restart=True)
        bad.feed(event(1, "X", "seed"))
        with pytest.raises(ValueError, match="matching global TP owner"):
            bad.finish()
    book = _Exits([episode], restart=True)
    book.feed(event(1, "X", "seed"))
    with pytest.raises(ValueError, match="invalid BUY"):
        book.feed(event(HOUR + 3, "X", "seed"))
    pending = book.finish()["scopes"]["total"]
    assert pending["detached"] == pending["pending"] == 1
    assert pending["detached_sells"] == 0 and pending["detached_rp"] == "0"


def test_r6_requires_all_four_views_of_all_eighteen_cases() -> None:
    rows = [
        dict(id=f"{a}-seats-skip-portfolio-{b}-{c}", months=m, order=o)
        for a in ("B", "C", "BC12")
        for b in ("base", "venue2", "global3")
        for c in ("wait", "restart")
        for m in (12, 24)
        for o in ("ohlc", "olhc")
    ]
    _check_panel(rows, "grid-stability-v6")
    with pytest.raises(ValueError, match="incomplete TP panel"):
        _check_panel(rows[:-1], "grid-stability-v6")
    rows[-1]["id"] = "unplanned"
    with pytest.raises(ValueError, match="incomplete TP panel"):
        _check_panel(rows, "grid-stability-v6")
