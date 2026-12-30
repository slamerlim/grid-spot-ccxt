"""Independent audit of the research split SELL ladder and its exact cost basis."""

from fractions import Fraction as F
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
import streamlit as st

from scripts import mr_listing_study, results_gallery_view
from scripts.asset_minutes import _position
from scripts.market_rules_audit import RuleLedger, Terms

from .test_market_rules_audit import Amounts
from .test_mr_listing_study import _base

KEY = "gate:TEST/USDT"
S = Amounts.S


def _ledger(av: int | None = -1, increment: int = 10) -> tuple[RuleLedger, SimpleNamespace]:
    rules = dict(
        price_mode="tick", price_tick="0.01", amount_tick="0.001", min_amount="0.1", min_cost="0.5"
    )
    row = dict(id=KEY, at_ms=0, rules=rules, assumed=[], block_buy=False, cancel=False)
    meta = SimpleNamespace(start=0, tick={KEY: 0}, sequence=[])
    terms = Terms(dict(policy="B1", events=[row]), Amounts)
    split = None if av is None else dict(buy_increment=increment, av_tenths=av, venue_seats=1)
    return terms.ledger(meta, split=split), meta


def _buys(second: int) -> dict[str, Any]:
    return dict(
        at=1000,
        fills=[[KEY, True, "100", "10"], [KEY, True, "90", str(F(90 * second, 1000))]],
        audit=[
            ["grid", "0.06", "0.001", str(n), 0, 0, 0, "0.11", "30", 9 - i, 0, 10, "10", i]
            for i, n in enumerate([100, second], 1)
        ],
    )


@pytest.mark.parametrize("av,lots", [(-1, 100), (0, 112), (1, 113), (2, 114)])
def test_grid_order_size_is_checked_by_level(av: int, lots: int) -> None:
    ledger, meta = _ledger(av)
    ledger.check(meta, _buys(lots))
    for change in (-1, 1):
        ledger, meta = _ledger(av)
        with pytest.raises(ValueError, match="BUY size|exchange minimum"):
            ledger.check(meta, _buys(lots + change))
    ledger, meta = _ledger(av)
    edited = _buys(lots)
    edited["audit"][1][12] = "10.001"
    with pytest.raises(ValueError, match="inconsistent BUY ladder"):
        ledger.check(meta, edited)


def test_reject_missing_and_unexpected_split_fields() -> None:
    legacy, old_meta = _ledger(None)
    split, meta = _ledger(1)
    phase = _buys(113)
    with pytest.raises(ValueError, match="acceptance time"):
        legacy.check(old_meta, phase)
    phase["audit"] = [obs[:11] for obs in phase["audit"]]
    with pytest.raises(ValueError, match="acceptance time"):
        split.check(meta, phase)
    with pytest.raises(ValueError, match="smallest BUY"):
        legacy.check(old_meta, phase)


@pytest.mark.parametrize(
    "curve,step",
    [("log", 33), ("rank", 19), ("rank2", 8), ("rank3", 5), ("rank4", 4), ("rank5", 3)],
)
def test_top_buy_requires_matching_basis_and_curve(curve: str, step: int) -> None:
    ledger, meta = _ledger(increment=1)
    ledger.top_curve, ledger.top_limit = curve, 4
    phase = _buys(100)
    phase["fills"] = phase["fills"][:1]
    obs = phase["audit"][0]
    phase["audit"] = [obs]
    obs[11] = step
    with pytest.raises(ValueError, match="acceptance time"):
        ledger.check(meta, phase)
    obs.append([3, 1, 20, 2, 1])
    legacy, old_meta = _ledger(increment=1)
    with pytest.raises(ValueError, match="acceptance time"):
        legacy.check(old_meta, phase)
    ledger.check(meta, phase)
    obs[11] += 1
    with pytest.raises(ValueError, match="incorrect BUY top"):
        ledger.check(meta, phase)


@pytest.mark.parametrize(
    "basis",
    [
        [3, 1, 20, 2],
        [3, 1, 20, 2, True],
        [3, 1, 20, 3, 1],
        [3, 1, 20, 0, 1],
        [3, 1, 20, 2, 0],
        [3, 1, 20, -1, 1],
        [3, 4, 20, 2, 1],
        [3, 1, 2, 2, 1],
        [3, 0, 20, 2, 1],
        [3, 1, 10001, 2, 1],
    ],
)
def test_top_buy_rejects_malformed_or_impossible_basis(basis: list[int]) -> None:
    ledger, meta = _ledger(increment=1)
    ledger.top_curve, ledger.top_limit = "log", 4
    phase = _buys(100)
    phase["audit"][0][11] = 33
    phase["audit"][0].append(basis)
    with pytest.raises(ValueError, match="BUY top|top listing basis"):
        ledger.check(meta, phase)


def test_top_basis_is_frozen_across_levels_of_one_grid() -> None:
    ledger, meta = _ledger(increment=1)
    ledger.top_curve, ledger.top_limit = "rank", 4
    phase = _buys(100)
    for obs, q in zip(phase["audit"], [3, 4], strict=True):
        obs[11] = 19
        obs.append([q, 1, 20, 2, 1])
    with pytest.raises(ValueError, match="inconsistent BUY ladder"):
        ledger.check(meta, phase)


def _sell(price: str, basis: int, kind: str = "individual") -> tuple[list[Any], list[Any]]:
    return (
        [KEY, False, price, str(F(-basis, S))],
        [kind, "0.01", "0.001", "1000", 0, 0, -1, "0", "0", 0, 0],
    )


def test_multiple_complete_limits_one_tick_then_last_exit_with_old_dust() -> None:
    ledger, meta = _ledger()
    dust = (S // 10000, S // 5000)
    book = SimpleNamespace(
        meta=meta,
        qty={KEY: 3 * S + dust[0]},
        basis={KEY: 10 * S + dust[1]},
        dust={KEY: dust},
        layers={KEY: [(2 * S, 8 * S), (S, 2 * S)]},
    )
    quantum = S // 10**24
    first = 10 * S // (3 * quantum) * quantum
    second = (10 * S - first) // (2 * quantum) * quantum
    last = 10 * S - first - second
    exits = [_sell("4", first), _sell("5", second), _sell("6", last)]
    for at, orders in [(1000, exits[:2]), (2000, exits[2:])]:
        fills, audit = zip(*orders, strict=True)
        phase = dict(at=at, fills=fills, audit=audit)
        ledger.check(meta, phase, book)
        for key, _, _, delta in ledger.split_fills(book, phase):
            # The immutable verifier checks the complete order and applies its exact delta.
            q, cost = book.dust.get(key, (0, 0))
            assert book.qty[key] - q == S
            assert book.basis[key] + Amounts.amount(delta) == cost
            book.qty[key], book.basis[key] = q, cost
            book.layers[key].clear()
        assert book.dust[KEY] == dust
        if at == 1000:
            assert book.layers[KEY] == [(S, last)]
            assert (book.qty[KEY], book.basis[KEY]) == (S + dust[0], last + dust[1])
    assert (book.qty[KEY], book.basis[KEY]) == dust
    assert ledger.finish(dict(buy_count=0, sell_count=3))["split_exits"] == 2


@pytest.mark.parametrize("kind", ["venue", "global", "delisting"])
def test_scope_exit_cannot_sell_only_one_level(kind: str) -> None:
    ledger, meta = _ledger()
    fill, obs = _sell("4", 2 * S, kind)
    phase = dict(at=1000, fills=[fill], audit=[obs])
    book = SimpleNamespace(meta=meta, qty={KEY: 2 * S}, dust={})
    ledger.check(meta, phase, book)
    with pytest.raises(ValueError, match="wrong SELL quantity"):
        list(ledger.split_fills(book, phase))


def test_consolidation_after_pooled_exit_keeps_24_place_basis() -> None:
    ledger, meta = _ledger()
    meta.sequence = [(1000, KEY, dict(old_units=2000, new_units=1))]
    book = SimpleNamespace(qty={KEY: 3 * S}, dust={}, layers={KEY: [(3 * S, 10 * S)]})
    ledger.convert(meta, 0, 1000, book)
    whole = (20 * 10**24 // 3) * (S // 10**24)
    assert book.layers[KEY] == [(2 * S, whole), (S, 10 * S - whole)]


def test_asset_minutes_keep_unsold_lots_and_distinct_profits() -> None:
    receipts = [
        [0, True, "3", "1", "3", "9"],
        [1000, False, "4", "1", "1", "-3"],
        [1000, False, "5", "1", "1", "-3"],
    ]
    market = _position(iter(receipts), 0, 60000)
    gain = F(499 * 9 - 501 * 6, 500)
    assert market["points"][-1] == (59999, 1, 3, gain, gain)
    assert len(market["fills"]) == 3


def test_card_shows_effective_sell_step_and_averaging() -> None:
    cfg = _base()["configurations"][0]
    policy = next(
        p
        for p in mr_listing_study.settings(5).values()
        if p["split_v1"] == dict(buy_increment=10, av_tenths=1, venue_seats=20)
    )
    cfg["mr_v1"]["listing_study_v1"] = policy
    with (
        patch.object(st, "expander"),
        patch.object(st, "write") as output,
        patch.object(st, "json"),
        patch.object(st, "caption"),
    ):
        results_gallery_view.rules({"parameters": dict(cfg, all_quote_listings_v1=True)})
    shown = " ".join(call.args[0] for call in output.call_args_list)
    assert "Шаг SELL 3–9%" in shown and "Базовый TP монеты 8%" not in shown
    assert "до 20 мест" in shown and "av = 0,1" in shown
