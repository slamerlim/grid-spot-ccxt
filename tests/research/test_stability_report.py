"""Independent spot phase, calendar and archive checks on small generated rows."""

from __future__ import annotations

import struct
from copy import deepcopy
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import stability_report as s
from scripts.results_accounting import DAY, METRICS
from scripts.run_global_tp_release import ORDERS
from scripts.stability_archive import DATES
from scripts.tp_adaptive_panel import VENUES

SYMBOL = "gate:ABC/USDT"
OHLC = (0, 1, 2, 3)


def source(tmp_path: Path) -> s.Row:
    path = tmp_path / "bars.bin"
    path.write_bytes(struct.pack("<qffff", 0, 100, 120, 70, 90))
    return dict(
        path=str(path),
        records=1,
        rules=dict(
            price_mode="tick", price_tick="1", min_amount="1", min_cost="1", amount_tick="1"
        ),
    )


def phase(t: int, spent: int, *fills: tuple[bool, int, int]) -> s.Row:
    return dict(
        kind="portfolio_phase_v1",
        at=t,
        spent=str(spent),
        fills=[[SYMBOL, b, str(p), str(amount)] for b, p, amount in fills],
    )


def signal(t: int, scope: str) -> s.Row:
    return dict(kind="balance_tp_start_v1", scope_index=s.SCOPES.index(scope), timestamp_ms=t)


def test_minute_and_simultaneous_purchases(tmp_path: Path) -> None:
    q = source(tmp_path)
    book = s._Book(DAY, {0})
    book.feed(phase(0, 100, (True, 100, 100)), {SYMBOL: q}, OHLC)
    hit = phase(2000, 265, (True, 85, 85), (True, 80, 80))
    hit["audit"] = [["grid", "70", "1", "1", 0, 0]] * 2
    book.feed(hit, {SYMBOL: q}, OHLC)
    assert book.days["gate", 0].multi == 1
    assert book.checks[0]["largest"]["addition"]["gap"] == "15"
    assert book.checks[0]["gap_by_type"]["same_phase_buy"] == "10"
    assert book.open[SYMBOL][:2] == (F(265), F(3))
    with pytest.raises(ValueError, match="crossing"):
        s._observe(q, 2000, OHLC, True, True, F(70), F(1))
    with pytest.raises(ValueError, match="crossing"):
        s._observe(q, 1000, OHLC, False, False, F(120), F(3))
    with pytest.raises(ValueError, match="minute"):
        s._observe(q, 60000, OHLC, True, False, F(100), F(1))
    with pytest.raises(ValueError, match="minimum lot"):
        s._observe(q, 0, OHLC, True, False, F(100), F(2))
    with pytest.raises(ValueError, match="candle"):
        hit["at"] = 3000
        hit["spent"] = "365"
        hit["fills"] = [[SYMBOL, True, "100", "100"]]
        hit["audit"] = [["grid", "70", "1", "1", 0, 0]]
        book.feed(hit, {SYMBOL: q}, OHLC)


def test_archived_buy_delay_rejects_a_contradictory_tape() -> None:
    b = s._Book(DAY, set(), delay=True)
    b.feed(phase(0, 100, (True, 100, 100)), {}, OHLC)
    b.feed(phase(61000, 190, (True, 90, 90)), {}, OHLC)
    with pytest.raises(ValueError, match="same-minute"):
        b.feed(phase(62000, 270, (True, 80, 80)), {}, OHLC)


@pytest.mark.parametrize(
    ("at", "buy", "added", "price", "qty"),
    [(0, True, False, 100, 1), (2000, True, True, 81, 2), (1000, False, False, 110, 2)],
)
def test_max_cost_applies_to_whole_limit_before_fees(
    tmp_path: Path, at: int, buy: bool, added: bool, price: int, qty: int
) -> None:
    src = source(tmp_path)
    src["rules"].update(min_cost="85", max_cost=str(price * qty))
    s._observe(src, at, OHLC, buy, added, F(price), F(qty))
    src["rules"]["max_cost"] = str(price * qty - F(1, 1000))
    with pytest.raises(ValueError, match="exceeds max_cost"):
        s._observe(src, at, OHLC, buy, added, F(price), F(qty))


@pytest.mark.parametrize("bad", [None, "first", "omitted", "reserve", "invalid"])
def test_prepost_skips_only_the_level_exceeding_the_order_cap(
    tmp_path: Path, bad: str | None
) -> None:
    # One lot at 90 fits. At 81 the minimum is two lots, over the cap.
    # Two lots at 72 fit. The legal grid therefore reserves 90 + 144.
    src = source(tmp_path)
    src["rules"].update(min_cost="85", max_cost="99" if bad == "first" else "150")
    book = s._Book(DAY, set(), buy_policy="skip", prepost=True)
    book.strategy = dict(step_pct="10", tp_pct="5", grid_depth_pct="30")
    seed = phase(0, 100, (True, 100, 100))
    seed["audit"] = [["seed", "100", "1", "1", 0, 0, -1, "0", "0", 0]]
    if bad == "first":
        with pytest.raises(ValueError, match="BUY exceeds max_cost"):
            book.feed(seed, {SYMBOL: src}, OHLC)
        return
    book.feed(seed, {SYMBOL: src}, OHLC)
    hit = phase(2000, 334, (True, 90, 90), (True, 72, 144))
    hit["audit"] = [
        ["grid", "70", "1", "1", 0, 0, 0, "100", "234", 2],
        ["grid", "70", "1", "2", 0, 0, 0, "100", "144", 1],
    ]
    if bad is None:
        book.feed(hit, {SYMBOL: src}, OHLC)
        assert book.spent == 334 and book.placements == 2
        return
    if bad == "omitted":
        hit["audit"][0][8:] = ["90", 1]
    elif bad == "reserve":
        hit["audit"][0][8] = "396"
    else:
        hit["fills"][1][2:] = ["81", "162"]
    with pytest.raises(ValueError, match="missing funded BUY|quote reserve|BUY exceeds max_cost"):
        book.feed(hit, {SYMBOL: src}, OHLC)


def fresh_book(
    tmp_path: Path, policy: str, *, holding: bool = False, sold: bool = False, archive: bool = True
) -> tuple[s._Book, s.Row]:
    q = source(tmp_path)
    # No minute at 120000. The third observation can only start at 180000.
    with Path(q["path"]).open("wb") as f:
        f.write(struct.pack("<qffff", 0, 100, 120 if sold else 102, 70, 90))
        f.write(struct.pack("<qffff", 60000, 90, 95, 90 if holding else 70, 90))
        f.write(struct.pack("<qffff", 180000, 100, 102, 70, 90))
    q["records"] = 3
    q["rules"]["amount_tick"] = "1/2"
    b = s._Book(DAY, set(), delay=archive, buy_policy=policy)
    b.strategy = dict(
        step_pct="10",
        tp_pct="5",
        grid_depth_pct="50",
        addition_age_v1={"days": 30},
        rank_exit_v1={"lower_tp_points": 1},
    )
    seed = phase(0, 100, (True, 100, 100))
    seed["audit"] = [["seed", "50", "1/2", "2", 0, 0, -1, "0"]]
    b.feed(seed, {SYMBOL: q}, OHLC)
    return b, {SYMBOL: q}


@pytest.mark.parametrize(
    "policy,price,at,mark", [("wait", 90, 61000, "95/2"), ("skip", 81, 60000, "45")]
)
def test_grid_posts_below_mark_then_executes_later(
    tmp_path: Path, policy: str, price: int, at: int, mark: str
) -> None:
    book, data = fresh_book(tmp_path, policy)
    hit = phase(62000, 100 + price, (True, price, price))
    hit["audit"] = [["grid", "35", "1/2", "2", 0, 0, at, mark]]
    book.feed(hit, data, OHLC)
    assert book.placements == 1 and book.earlier_skips == 0
    assert book.confirmed == 2 and book.open[SYMBOL][:2] == (F(100 + price), F(2))


@pytest.mark.parametrize(
    "policy,price,at,mark,reason",
    [
        ("wait", 90, 60000, "45", "not above"),
        ("wait", 90, 61000, "47", "mark mismatch"),
        ("skip", 90, 62000, "35", "placement time"),
        ("skip", 90, 61500, "95/2", "placement time"),
        ("wait", 90, 120000, "95/2", "missing minute"),
        ("wait", 81, 60000, "45", "grid level"),
        ("skip", 72, 60000, "45", "skipped grid"),
    ],
)
def test_reject_invalid_grid_evidence(
    tmp_path: Path, policy: str, price: int, at: int, mark: str, reason: str
) -> None:
    book, data = fresh_book(tmp_path, policy)
    hit = phase(182000 if at == 120000 else 62000, 100 + price, (True, price, price))
    hit["audit"] = [["grid", "35", "1/2", "2", 0, 0, at, mark]]
    with pytest.raises(ValueError, match=reason):
        book.feed(hit, data, OHLC)


def test_restored_grid_checks_price_before_cancelled_post(tmp_path: Path) -> None:
    b, data = fresh_book(tmp_path, "skip", holding=True)
    # At first placement O = 90 skips the level 90. On re-admission O = 100
    # the earlier surviving level 81 is still part of the geometric ladder.
    hit = phase(182000, 181, (True, 81, 81))
    hit["audit"] = [["grid", "35", "1/2", "2", 180000, 0, 180000, "50"]]
    b.feed(hit, data, OHLC)
    assert b.earlier_skips == 1


def test_accepted_order_can_survive_departure_but_not_new_admission(tmp_path: Path) -> None:
    b, data = fresh_book(tmp_path, "wait", holding=True)
    hit = phase(182000, 190, (True, 90, 90))
    hit["audit"] = [["grid", "35", "1/2", "2", 180000, 3780000, 61000, "95/2"]]
    deepcopy(b).feed(hit, data, OHLC)
    hit["audit"][0][5] = 0
    with pytest.raises(ValueError, match="rank"):
        b.feed(hit, data, OHLC)


def test_archived_sell_does_not_unlock_same_minute_reentry_or_placement(tmp_path: Path) -> None:
    b, data = fresh_book(tmp_path, "wait", sold=True)
    sell = phase(1000, 0, (False, 105, -100))
    sell["audit"] = [["individual", "60", "1/2", "2", 0, 0, -1, "0"]]
    b.feed(sell, data, OHLC)
    hit = phase(2000, 94, (True, 94, 94))
    hit["audit"] = [["grid", "35", "1/2", "2", 0, 0, 1000, "60"]]
    with pytest.raises(ValueError, match="same-minute"):
        deepcopy(b).feed(hit, data, OHLC)
    hit["at"] = 62000
    with pytest.raises(ValueError, match="placement time"):
        deepcopy(b).feed(hit, data, OHLC)
    hit["audit"][0][6:] = [61000, "95/2"]
    b.feed(hit, data, OHLC)
    assert b.placements == 1 and b.reentries == 0


def test_strict_audit_rejects_old_evidence_and_sell_with_placement(tmp_path: Path) -> None:
    b, data = fresh_book(tmp_path, "wait", sold=True)
    sell = phase(1000, 0, (False, 105, -100))
    for suffix in ([], [0, "50"]):
        sell["audit"] = [["individual", "60", "1/2", "2", 0, 0, *suffix]]
        with pytest.raises(ValueError, match="placement evidence"):
            deepcopy(b).feed(sell, data, OHLC)


def test_first_crossing_uses_intraminute_order_and_observed_minutes(tmp_path: Path) -> None:
    b, data = fresh_book(tmp_path, "wait")
    q = data[SYMBOL]
    assert s._first_crossing(q, OHLC, 60000, 62000, F(81))
    assert not s._first_crossing(q, (0, 2, 1, 3), 60000, 62000, F(81))
    assert not s._first_crossing(q, OHLC, 3000, 182000, F(81))
    assert s._first_crossing(q, OHLC, 3000, 182000, F(70))
    late = phase(182000, 190, (True, 90, 90))
    late["audit"] = [["grid", "35", "1/2", "2", 0, 0, 61000, "95/2"]]
    with pytest.raises(ValueError, match="missed earlier"):
        b.feed(late, data, OHLC)


def test_verify_real_grid_level_and_sell_limit(tmp_path: Path) -> None:
    src = source(tmp_path)
    b = s._Book(DAY, set())
    b.strategy = dict(
        step_pct="10",
        tp_pct="5",
        grid_depth_pct="50",
        addition_age_v1={"days": 30},
        rank_exit_v1={"lower_tp_points": 1},
    )
    b._verify_limit(SYMBOL, src, OHLC, ["seed"], 0, F(100), F(1), F(), 0, -1)
    buy = ["grid", "70", "1", "1", 0, 0]
    with pytest.raises(ValueError, match="grid level"):
        b._verify_limit(SYMBOL, src, OHLC, buy, 2000, F(89), F(1), F(100), 0, -1)
    b._verify_limit(SYMBOL, src, OHLC, buy, 2000, F(90), F(1), F(100), 0, -1)
    assert b.ladders[SYMBOL].buy == 81
    with pytest.raises(ValueError, match="individual TP"):
        b._verify_limit(SYMBOL, src, OHLC, ["individual"], 60000, F(99), F(2), F(190), 0, -1)
    b._verify_limit(SYMBOL, src, OHLC, ["reduced"], 60000, F(99), F(2), F(190), 0, -1)
    assert b.ladders[SYMBOL].buy == 89


def test_tp_threshold_fees_and_gap_review(tmp_path: Path) -> None:
    q = source(tmp_path)
    path = Path(q["path"])
    with path.open("ab") as f:
        f.write(struct.pack("<qffff", 4200000, 80, 110, 70, 90))
    q["records"] = 2
    b = s._Book(DAY, set())
    b.strategy = {"global_tp_pct": "20", "exchange_tp_pct": "19"}
    b.open[SYMBOL] = F(100), F(1), F(), 0
    for scope in ("total", "gate"):
        b.cycles[scope].peak = b.cycles[scope].spent = F(100)
    # At H=120, closing proceeds net of both fees are 19.56 above cost.
    with pytest.raises(ValueError, match="premature"):
        deepcopy(b)._verify_signal("total", 1000, {SYMBOL: q}, OHLC)
    b._verify_signal("gate", 1000, {SYMBOL: q}, OHLC)
    assert s._scope_limit(q, OHLC, 1000, 4200000, F(1)) == 120
    assert s._scope_limit(q, OHLC, 1000, 4201000, F(1)) == 80


@pytest.mark.parametrize("scope", ["gate", "total"])
def test_zero_signal_keeps_costs_and_actual_value_until_eof(tmp_path: Path, scope: str) -> None:
    src = source(tmp_path)
    b = s._Book(2 * DAY, set(), freshness="zero")
    b.strategy = {"global_tp_pct": "1", "exchange_tp_pct": "1"}
    b.open[SYMBOL] = F(100), F(1), F(), 0
    for cycle in (b.cycles["gate"], b.cycles["total"]):
        cycle.spent = cycle.peak = F(100)
        cycle.rp = F("101.199")
    # The stale mark of 90 must not rescue the signal. Total cost with BUY fee is 100.2.
    with pytest.raises(ValueError, match="premature"):
        deepcopy(b).feed(signal(60000, scope), {SYMBOL: src}, OHLC)
    for policy in ("fresh", None):
        original = deepcopy(b)
        original.freshness = policy
        with pytest.raises(ValueError, match="missing minute"):
            original.feed(signal(60000, scope), {SYMBOL: src}, OHLC)
    b.cycles[scope].rp = F("101.2")
    b.feed(signal(60000, scope), {SYMBOL: src}, OHLC)
    assert b.cycles[scope].pending == {SYMBOL}
    assert b.deferred == 1 and b.free_close == {0: F(90), DAY: F(90)}
    assert b.free_high == {0: F(90)} and b.open[SYMBOL][0] == 100
    if scope == "gate":
        b.cycles["total"].rp = F("101.2")
        b.feed(signal(120000, "total"), {SYMBOL: src}, OHLC)
        assert b.deferred == 1 and b.free_close[DAY] == 90


def test_stale_takeover_waits_for_first_quote_and_resets_review(tmp_path: Path) -> None:
    src = source(tmp_path)
    with Path(src["path"]).open("ab") as f:
        f.write(struct.pack("<qffff", 4200000, 80, 110, 70, 90))
        f.write(struct.pack("<qffff", 7800000, 75, 110, 70, 90))
    src["records"] = 3
    b = s._Book(DAY, set(), freshness="zero")
    b.strategy = dict(
        step_pct="10", tp_pct="5", grid_depth_pct="50", exchange_tp_pct="1", global_tp_pct="1"
    )
    b.feed(phase(0, 100, (True, 100, 100)), {SYMBOL: src}, OHLC)
    b.feed(signal(1000, "gate"), {SYMBOL: src}, OHLC)
    b.cycles["total"].rp = F(102)
    b.feed(signal(61000, "total"), {SYMBOL: src}, OHLC)
    assert not b.free_close and b.free_high[0] == 90
    with pytest.raises(ValueError, match="first fresh quote"):
        s._scope_limit(src, OHLC, 61000, 4200000, F(1), stale_zero=True)
    with pytest.raises(ValueError, match="missing minute"):
        s._scope_limit(src, OHLC, 61000, 4201000, F(1))
    # One-hour clock starts with the fresh posting. At the deadline the old price wins.
    assert s._scope_limit(src, OHLC, 61000, 7800000, F(1), stale_zero=True) == 80
    assert s._scope_limit(src, OHLC, 61000, 7801000, F(1), stale_zero=True) == 75
    sold = phase(4201000, 0, (False, 80, -100))
    sold["audit"] = [["global", "110", "1", "1", 0, 0]]
    b.feed(sold, {SYMBOL: src}, OHLC)
    assert b.days["gate", 0].rp == F("-20.36")
    assert not b.open and not b.cycles["total"].pending


@pytest.mark.parametrize("policy", ["fresh", "venue", "portfolio", "zero"])
@pytest.mark.parametrize("scope", ["gate", "total"])
def test_scoped_stale_policy_applies_to_both_signal_and_sell(
    tmp_path: Path, policy: str, scope: str
) -> None:
    src = source(tmp_path)
    with Path(src["path"]).open("ab") as f:
        f.write(struct.pack("<qffff", 180000, 80, 110, 70, 90))
    src["records"] = 2
    b = s._Book(DAY, set(), freshness=policy)
    b.strategy = dict(
        step_pct="10", tp_pct="5", grid_depth_pct="50", exchange_tp_pct="1", global_tp_pct="1"
    )
    b.feed(phase(0, 100, (True, 100, 100)), {SYMBOL: src}, OHLC)
    b.cycles[scope].rp = F("101.2")
    kind = "global" if scope == "total" else "venue"
    if policy not in ("zero", "portfolio" if scope == "total" else "venue"):
        with pytest.raises(ValueError, match="missing minute"):
            b.feed(signal(60000, scope), {SYMBOL: src}, OHLC)
        with pytest.raises(ValueError, match="missing minute"):
            b._verify_limit(SYMBOL, src, OHLC, [kind], 181000, F(80), F(1), F(100), 0, 60000)
        return
    b.feed(signal(60000, scope), {SYMBOL: src}, OHLC)
    assert b.deferred == 1 and b.free_high[0] == F(90)
    sold = phase(181000, 0, (False, 80, -100))
    sold["audit"] = [[kind, "110", "1", "1", 0, 0]]
    b.feed(sold, {SYMBOL: src}, OHLC)
    assert b.days["gate", 0].rp == F("-20.36") and not b.cycles[scope].pending


def test_complete_scope_panel_and_legacy_length() -> None:
    rows = [
        s.Row(
            id=f"{family}-seats-skip-{mode}",
            family=family,
            seats=True,
            freshness=mode,
            buy_policy="skip",
            delay=True,
            months=months,
            order=order,
        )
        for family in ("B", "C", "BC11", "BC12")
        for mode in s.TP_POLICIES
        for months in (12, 24)
        for order in ORDERS
    ]
    s._validate_panel(rows)
    with pytest.raises(ValueError, match="scope TP"):
        s._validate_panel([*rows[:-1], dict(rows[-1], seats=False)])
    with pytest.raises(ValueError, match="scope TP"):
        s._validate_panel([*rows[:-1], dict(rows[-1], freshness="fresh")])
    with pytest.raises(ValueError, match="incomplete"):
        s._validate_panel(rows[:-1])
    with pytest.raises(ValueError, match="incomplete"):
        s._validate_panel([dict(r, freshness="fresh") for r in rows])


def test_cycle_panel_requires_both_policies_and_three_tp_levels() -> None:
    rows = [
        s.Row(
            id=f"{family}-seats-skip-portfolio-{level}-{policy}",
            family=family,
            seats=True,
            weights=[1, 2] if family == "BC12" else [1],
            freshness="portfolio",
            buy_policy="skip",
            tp_level=level,
            exit_cycle=policy,
            delay=True,
            months=months,
            order=order,
        )
        for family in ("B", "C", "BC12")
        for level in s.TP_LEVELS
        for policy in s.EXIT_CYCLES
        for months in (12, 24)
        for order in ORDERS
    ]
    assert len(rows) == 72
    s._validate_panel(rows)
    for key, wrong in (("exit_cycle", "wait"), ("tp_level", "base"), ("weights", [1, 1])):
        with pytest.raises(ValueError, match="exit cycle"):
            s._validate_panel([*rows[:-1], dict(rows[-1], **{key: wrong})])


def cycle_book(tmp_path: Path, policy: str, scope: str = "total") -> tuple[s._Book, s.Row]:
    src = source(tmp_path)
    with Path(src["path"]).open("ab") as f:
        f.write(struct.pack("<qffff", 3600000, 80, 90, 70, 75))
        f.write(struct.pack("<qffff", 3660000, 100, 104, 90, 95))
    src["records"] = 3
    src["rules"]["min_cost"] = "100"
    data = {SYMBOL: src}
    b = s._Book(DAY, set(), freshness="portfolio", tp_level="base", exit_cycle=policy)
    b.strategy = dict(
        step_pct="10", tp_pct="5", grid_depth_pct="50", exchange_tp_pct="3", global_tp_pct="2"
    )
    b.feed(phase(0, 100, (True, 100, 100)), data, OHLC)
    b.feed(signal(1000, scope), data, OHLC)
    return b, data


def test_global_restart_preserves_old_sell_and_excludes_its_later_rp(tmp_path: Path) -> None:
    b, data = cycle_book(tmp_path, "restart")
    b._settle_reviews(3600000, data, OHLC)
    assert not b.detached and b.cycles["total"].pending == {SYMBOL}
    b._settle_reviews(3601000, data, OHLC)
    assert b.detached == {SYMBOL: 1000} and b.spent == 100
    assert b.cycles["total"].spent == b.cycles["gate"].peak == 0
    with pytest.raises(ValueError, match="BUY on detached"):
        deepcopy(b).feed(phase(3602000, 170, (True, 70, 70)), data, OHLC)
    other = "gate:DEF/USDT"
    data[other] = deepcopy(data[SYMBOL])
    data[other]["rules"]["min_cost"] = "1"
    entry = phase(3602000, 170, (True, 70, 70))
    entry["fills"][0][0] = other
    b.feed(entry, data, OHLC)
    b.feed(signal(3603000, "gate"), data, OHLC)
    assert b.cycles["gate"].pending == {other}
    with pytest.raises(ValueError, match="does not match"):
        wrong = phase(3661000, 70, (False, 100, -100))
        wrong["audit"] = [["venue", "104", "1", "1", 0, 0]]
        deepcopy(b).feed(wrong, data, OHLC)
    sale = phase(3661000, 70, (False, 100, -100))
    sale["audit"] = [["global", "104", "1", "1", 0, 0]]
    b.feed(sale, data, OHLC)
    assert b.days["gate", 0].rp == F("-0.4") and b.spent == 70
    assert b.cycles["total"].rp == b.cycles["gate"].rp == 0
    assert not b.detached and b.closed_ms["gate"] == 366100000
    b.reported = [[SYMBOL, 3601000]]
    b.finish(data, OHLC)


def test_wait_or_venue_alone_never_detaches(tmp_path: Path) -> None:
    for policy, scope in (("wait", "total"), ("restart", "gate")):
        b, data = cycle_book(tmp_path, policy, scope)
        b.reported = []
        b.finish(data, OHLC)
        assert not b.detached and b.cycles[scope].pending == {SYMBOL}


def test_global_takeover_ages_from_fresh_post_not_venue_signal(tmp_path: Path) -> None:
    src = source(tmp_path)
    with Path(src["path"]).open("ab") as f:
        f.write(struct.pack("<qffff", 4200000, 80, 89, 70, 70))
        f.write(struct.pack("<qffff", 7800000, 75, 79, 69, 70))
    src["records"] = 3
    src["rules"]["min_cost"] = "100"
    data = {SYMBOL: src}
    b = s._Book(DAY, set(), freshness="portfolio", tp_level="base", exit_cycle="restart")
    b.strategy = dict(exchange_tp_pct="3", global_tp_pct="2")
    b.feed(phase(0, 100, (True, 100, 100)), data, OHLC)
    b.feed(signal(1000, "gate"), data, OHLC)
    b.cycles["total"].rp = F(103)
    b.feed(signal(60000, "total"), data, OHLC)
    b._settle_reviews(7799000, data, OHLC)
    assert not b.detached and b.cycles["gate"].pending == {SYMBOL}
    b.reported = [[SYMBOL, 7800000]]
    b.finish(data, OHLC)
    assert b.detached == {SYMBOL: 60000}
    assert not b.cycles["gate"].pending and not b.cycles["total"].pending


def test_review_observation_and_minimum_are_strict_after_tick(tmp_path: Path) -> None:
    b, data = cycle_book(tmp_path, "restart")
    src = data[SYMBOL]
    # H=90. The exact minimum 90 changes nothing, while 90.1 requires 91.
    assert s._minimum_review(src, OHLC, 1000, DAY, F("10/9")) is None
    assert s._minimum_review(src, OHLC, 1000, DAY, F("1000/901")) == (3601000, 1000)
    assert s._minimum_review(src, OHLC, 1000, 3601000, F(1)) is None
    b.reported = []
    with pytest.raises(ValueError, match="detachment ledger"):
        deepcopy(b).finish(data, OHLC)
    b.reported = [[SYMBOL, 3601000]]
    b.finish(data, OHLC)
    assert b.spent == 100 and b.detached == {SYMBOL: 1000}


def test_signal_takeover_rejects_an_unrelated_sell() -> None:
    b = s._Book(DAY, set())
    b.feed(phase(0, 100, (True, 100, 100)), {}, OHLC)
    b.feed(signal(0, "gate"), {}, OHLC)
    b.feed(signal(1000, "total"), {}, OHLC)
    ev = phase(2000, 0, (False, 80, -100))
    ev["audit"] = [["venue", "89", "1", "1", 0, 0]]
    with pytest.raises(ValueError, match="SELL does not match"):
        b.feed(ev, {}, OHLC)


def test_scope_tp_after_fee_and_cost_time() -> None:
    b = s._Book(DAY, set())
    b.feed(phase(0, 100, (True, 100, 100)), {}, OHLC)
    b.feed(signal(0, "gate"), {}, OHLC)
    with pytest.raises(ValueError, match="collision"):
        b.feed(signal(0, "total"), {}, OHLC)
    b.feed(phase(60000, 0, (False, 80, -100)), {}, OHLC)
    d = b.days["gate", 0]
    assert d.rp == F("-20.36") and d.shared_sells == 1 and d.signals == 1
    assert b.closed_ms["gate"] == 6000000 and b.spent == 0
    b.feed(phase(120000, 100, (True, 100, 100)), {}, OHLC)
    with pytest.raises(ValueError, match="prior scope"):
        b.feed(phase(180000, 0, (False, 80, -100)), {}, OHLC)


def test_weighted_copies_end_inventory_and_daily_tamper() -> None:
    left, right = s._Book(DAY, set()), s._Book(DAY, set())
    left.feed(phase(0, 100, (True, 100, 100)), {}, OHLC)
    left.feed(phase(DAY // 2, 0, (False, 110, -100)), {}, OHLC)
    right.feed(phase(0, 100, (True, 100, 100)), {}, OHLC)
    stats: s.Row = {k: dict(observed=1) for k in s.SCOPES}
    venues = {}
    daily = {}
    for k in s.SCOPES:
        active = int(k in ("total", "gate"))
        venues[k] = dict(
            buy=3 * active,
            sell=active,
            active=active,
            available=1,
            buy_months=[3 * active],
            sell_months=[active],
            days=1,
            sell_days=active,
        )
        balances = (
            ["9.18", "9.58", "-190.82", "-190.82", 0, 200, 0, 200, 200] if active else [0] * 9
        )
        daily[k] = [[0, [[x] * 4 for x in balances]]]
    r = s.Row(venues=venues, daily=daily, exact_holding="5/6")
    s._reconcile(r, stats, [(left, 1), (right, 2)])
    assert r["exact_holding"] == "5/6"
    assert stats["gate"]["open_days"] == "1" and stats["gate"]["closed_days"] == "1/2"
    assert stats["htx"]["holding"] is None
    assert stats["gate"]["executions"] == [[0, 3, 1, "300", "100", "479/50", 0, 0, 0]]
    r["daily"]["gate"][0][1][1][3] = "9.59"
    with pytest.raises(ValueError, match="daily trade"):
        s._reconcile(r, stats, [(left, 1), (right, 2)])


def test_calendar_excludes_unobserved_days_and_preserves_ties() -> None:
    first = DATES[12]
    observed = {v: {first, first + 2 * DAY} for v in VENUES}
    observed["gate"].add(first + DAY)
    bars = [
        [first + i * DAY, [["1", str(p), "0", "1"] for _ in METRICS]]
        for i, p in enumerate((2, 20, 2))
    ]
    row = dict(months=12, capital={k: "0" for k in s.SCOPES}, daily={k: bars for k in s.SCOPES})
    stats = s._extrema(row, observed)
    assert stats["xt"]["extremes"]["spent"]["high"] == ["2", [[0, 0], [2, 2]]]
    assert stats["total"]["extremes"]["spent"]["high"] == ["20", [[1, 1]]]
    bars.pop()
    with pytest.raises(ValueError, match="observed days"):
        s._extrema(row, observed)


def test_two_controls_verify_both_orders_and_joint_peak() -> None:
    rows = []
    venue = dict(buy=1, sell=1, active=1, days=2, sell_days=1, buy_months=[1], sell_months=[1])
    score = dict(rp="13", active=7, possible=7)
    old_a: dict[str, Any] = dict(
        scores={s.A: dict(orders={})}, monthly={s.A: {}}, evidence={s.A: {}}
    )
    old_bc: s.Row = dict(books=["B", "2*C"], orders={})
    for o in ORDERS:
        standard = dict(
            seats=True,
            delay=False,
            months=24,
            order=o,
            active=7,
            available=7,
            rp="13",
            peak="10",
            monthly_peak=["10"],
            monthly_rp=["13"],
            exact_holding="1",
            venues={v: venue for v in VENUES},
        )
        rows.append(dict(standard, family="A", cids=[s.A], weights=[1], trade_hash=o))
        rows.append(dict(standard, family="BC12", cids=["B", "C"], weights=[1, 2], peak_sum="20"))
        old_a["scores"][s.A]["orders"][o] = dict(
            score, peak="10", holding="1", venue_days={v: dict(sell_days=1) for v in VENUES}
        )
        old_a["monthly"][s.A][o] = [dict(rp="13", peak="10", buys=[1] * 7, sells=[1] * 7)]
        old_a["evidence"][s.A][o] = dict(trade_hash=o)
        old_bc["orders"][o] = dict(
            peaks=[["10"]],
            summary=dict(
                score,
                pooled_peak="10",
                venue_funding="20",
                holding_days="1",
                venues={
                    v: dict(buys=1, sells=1, active_months=1, observed_days=2, sell_days=1)
                    for v in VENUES
                },
            ),
        )
    s._controls(rows, old_a, old_bc)
    with pytest.raises(ValueError, match="missing control"):
        s._controls(rows[:-1], old_a, old_bc)
    with pytest.raises(ValueError, match="control differs"):
        s._controls([*rows[:-1], dict(rows[-1], peak="20")], old_a, old_bc)
    with pytest.raises(ValueError, match="fill hash"):
        s._controls([dict(rows[0], trade_hash="bad"), *rows[1:]], old_a, old_bc)


def test_addition_panel_keeps_c_fixed_and_one_book_per_b_policy() -> None:
    from scripts.run_stability import ADD_POLICIES
    from scripts.stability_tp import _check_panel

    rows = []
    for family in ("B", "C", "BC11", "BC12"):
        for rule in ADD_POLICIES:
            if family == "C" and rule != "control":
                continue
            for n in (12, 24):
                for order in ORDERS:
                    ids = (["B-" + rule] if family.startswith("B") else []) + (
                        ["C"] if "C" in family else []
                    )
                    rows.append(
                        s.Row(
                            id=f"{family}-seats-skip-portfolio-venue2-{rule}-restart",
                            family=family,
                            seats=True,
                            delay=True,
                            buy_policy="skip",
                            add_policy=rule,
                            tp_level="venue2",
                            exit_cycle="restart",
                            freshness="portfolio",
                            months=n,
                            order=order,
                            cids=ids,
                            weights=[1, int(family[-1])] if len(ids) == 2 else [1],
                        )
                    )
    s._validate_panel(rows)
    _check_panel(rows, "grid-stability-v7")
    with pytest.raises(ValueError, match="shared C"):
        s._validate_panel([*rows[:-1], dict(rows[-1], cids=["B-both", "C-copy"])])
    with pytest.raises(ValueError, match="addition comparison"):
        s._validate_panel([*rows[:-1], dict(rows[-1], add_policy="control")])
    with pytest.raises(ValueError, match="incomplete"):
        _check_panel(rows[:-1], "grid-stability-v7")


@pytest.mark.parametrize("change", ["ok", "quote", "posted", "depth", "missing"])
def test_lower_buys_audit_same_minute(tmp_path: Path, change: str) -> None:
    b, data = fresh_book(tmp_path, "skip")
    b.strategy["resting_grid_buys_v1"] = 2
    hit = phase(62000, 253, (True, 81, 81), (True, 72, 72))
    hit["audit"] = [
        ["grid", "35", "1/2", "2", 0, 0, 60000, "45", "153", 2],
        ["grid", "35", "1/2", "2", 0, 0, 60000, "45", "72", 1],
    ]
    if change == "ok":
        b.feed(hit, data, OHLC)
        assert b.placements == 2 and b.spent == 253
        return
    if change == "quote":
        hit["audit"][0][8] = "152"
    elif change == "posted":
        hit["audit"][1][6] = 62000
    elif change == "depth":
        hit["audit"][1][9] = 2
    elif change == "missing":
        hit["audit"][0][8:] = ["81", 1]
    with pytest.raises(ValueError):
        b.feed(hit, data, OHLC)


@pytest.mark.parametrize("policy", ["wait", "skip"])
def test_current_grid_audit_accepts_same_minute_buy(tmp_path: Path, policy: str) -> None:
    book, data = fresh_book(tmp_path, policy, archive=False)
    hit = phase(2000, 190, (True, 90, 90))
    hit["audit"] = [["grid", "35", "1/2", "2", 0, 0, 0, "50"]]
    book.feed(hit, data, OHLC)
    assert book.placements == 1 and book.confirmed == 2
    assert book.open[SYMBOL][:2] == (F(190), F(2))
