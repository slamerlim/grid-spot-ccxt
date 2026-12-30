"""Exact opening-ladder arithmetic and serial funding after spawned pricing."""

from __future__ import annotations

import asyncio
import copy
import multiprocessing
from dataclasses import replace
from fractions import Fraction
from math import ceil
from pathlib import Path
from typing import Any, Never, cast

import pytest

from grid.live import engine
from grid.live.config import BuyLevel, PairPolicy, Rules, _render, full_grid, money, rounded
from grid.live.owner import Owner
from tests.live.test_engine import Run, context
from tests.live.test_fast_acknowledgements import financial
from tests.native.test_runtime import config, market, seed, start


def test_exact_rendering_never_rounds_or_caches_oversized_ratios() -> None:
    _render.cache_clear()
    for numerator in (-11, -1, 0, 1, 7, 19):
        for denominator in (1, 2, 7, 25, 40, 3**80, 10**96):
            value = Fraction(numerator, denominator)
            text = money(value)
            assert Fraction(text) == value
            assert money(value) == text
    assert money(Fraction(-1, 40)) == "-0.025"
    assert money(Fraction(-2, 6)) == "-1/3"
    assert _render.cache_info().hits > 0
    before = _render.cache_info()
    for ratio in (Fraction(-1, 10**120), Fraction(2**321, 3)):
        assert Fraction(money(ratio)) == ratio
    assert _render.cache_info() == before


@pytest.mark.parametrize("stride", [1, 3, 10])
@pytest.mark.parametrize("cost", ["0", "1.125", "1.125000000000000000000000000000001"])
@pytest.mark.parametrize("significant", [False, True])
def test_minimum_and_fits_match_fraction_rounding(
    stride: int, cost: str, significant: bool
) -> None:
    precision = (
        dict(price_mode="significant", price_digits=3, max_price_decimals=4)
        if significant
        else dict(price_mode="tick", price_tick="0.025")
    )
    rules = Rules(
        dict(
            precision,
            amount_tick="0.03",
            min_amount="0.031",
            max_amount="2.4",
            min_cost=cost,
            max_cost="3",
            min_price="0.5",
            max_price="12.5",
        )
    )
    rules.stride = stride
    unit = rules.amount_tick * stride
    for raw in ("0.475", "0.5", "1.25", "1.251", "12.5", "12.525"):
        price = Fraction(raw)
        # Independent baseline using the previous Fraction operations.
        smallest = max(rules.min_amount, rules.min_cost / price, rules.amount_tick)
        amount = ceil(smallest / unit) * unit
        assert rules.minimum(price) == amount
        for size in (amount - unit, amount, amount + unit / 2, Fraction("2.4"), Fraction("2.7")):
            for override in (None, Fraction(0), Fraction("0.9")):
                cap = rules.max_amount if override is None else override
                expected = (
                    rules.min_price <= price <= rules.max_price
                    and rules.round(price) == price
                    and size >= rules.min_amount
                    and rounded(size, unit) == size
                    and rules.min_cost <= price * size <= rules.max_cost
                    and (not cap or size <= cap)
                )
                assert rules.fits(price, size, max_amount=override) is expected
    for invalid in (Fraction(-1), Fraction(0)):
        with pytest.raises(ValueError, match="positive"):
            rules.minimum(invalid)
        assert not rules.fits(invalid, Fraction(1))
        assert not rules.fits(Fraction(1), invalid)


def test_priced_ladder_consumed_once_with_exact_fees(monkeypatch: pytest.MonkeyPatch) -> None:
    c = context()
    assert c.rules is not None
    expected = Run(start=False).event("start")
    quote = engine.price_grid(c.profile, c.rules, Fraction(100), c.buy_fee)
    assert quote is not None and len(quote.levels) == len(quote.fees) == 18
    c._priced_grid = quote

    def repeated(*args: Any, **kwargs: Any) -> Never:
        pytest.fail("owner recomputed an already priced ladder or fee")

    monkeypatch.setattr(engine, "full_grid", repeated)
    monkeypatch.setattr(engine.Fee, "estimate", repeated)
    assert Run(c, start=False).event("start") == expected


@pytest.mark.parametrize(
    "change",
    ["min_cost", "fee", "base_fee", "bid", "policy", "max_amount", "band", "cap", "funds"],
)
def test_prepricing_cannot_override_current_terms_or_funds(change: str) -> None:
    c = context()
    assert c.rules is not None and c.book is not None
    quote = engine.price_grid(c.profile, c.rules, Fraction(100), c.buy_fee)
    assert quote is not None
    cash = "10000"
    if change == "min_cost":
        c.rules.min_cost = Fraction(75)
    elif change == "fee":
        c.buy_fee = replace(c.buy_fee, rate=Fraction("0.005"))
    elif change == "base_fee":
        c.buy_fee = replace(c.buy_fee, currency="BASE")
    elif change == "bid":
        c.book.update(bid="105", ask="105.01")
    elif change == "policy":
        c.profile = PairPolicy({"step_pct": "10", "tp_pct": "8"})
    elif change == "max_amount":
        c.rules.max_amount = Fraction(2)
        assert engine.price_grid(c.profile, c.rules, Fraction(100), c.buy_fee) is None
    elif change == "band":
        c.buy_price_max_ratio, c.limit_reference = Fraction(1), Fraction(99)
    elif change == "cap":
        c.max_quote_committed = Fraction(2000)
    else:
        cash = "2095.994793"  # One quote quantum short with the ten-unit reserve.
    baseline = Run(copy.deepcopy(c), start=False, cash=cash).event("start")
    c._priced_grid = quote
    run = Run(c, start=False, cash=cash)
    assert run.event("start") == baseline
    if change in ("max_amount", "band", "cap", "funds"):
        assert baseline.notices and not baseline.commands
        assert not run.state["orders"] and run.state["next_id"] == 1
    else:
        assert len(baseline.commands) == (9 if change == "policy" else 18)
    if change == "funds":
        run.state["quote_cash"] = money(Fraction(cash) + c.quote_quantum)
        assert len(run.event("start").commands) == 18
        assert engine.available_quote(run.state, c) == 0


def test_spawned_prices_match_serial_admission_and_independent_funding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = config(tmp_path, venues=2)
    cfg["venues"][0]["allocated_usdt"] = "2500"
    cfg["venues"][1]["allocated_usdt"] = "4500"

    async def scenario(parallel: bool) -> dict[str, Any]:
        owner = Owner(tmp_path / ("spawn" if parallel else "inline"), cfg)
        runtime = owner._runtime
        workers = runtime._market_calculations
        try:
            for i in range(34):
                row = market(cfg, i % 2, f"ASSET{i:02}")
                row["rules"]["min_cost"] = str(85 + i)
                if i == 0:
                    row["rules"]["max_amount"] = "2"  # Last BUY fails. Never shorten it.
                await seed(cast(Any, owner), row)
            if parallel:
                workers._pool = multiprocessing.get_context("spawn").Pool(2)
            inline: list[Fraction] = []

            def counted(
                policy: PairPolicy, rules: Rules, *args: Any, **kwargs: Any
            ) -> list[BuyLevel]:
                inline.append(rules.min_cost)
                return full_grid(policy, rules, *args, **kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(engine, "full_grid", counted)
                await start(cast(Any, owner))
            # Failed worker pricing must preserve the owner's exact refusal.
            if parallel:
                assert inline == [85]
            else:
                assert len(inline) == 34
            assert all(a.context._priced_grid is None for a in runtime.allocations.values())
            commands = await owner.call({"type": "commands"})
            assert len(commands) == 54
            assert {c["market"] for c in commands} == {
                "v00:ASSET02/USDT",
                "v01:ASSET01/USDT",
                "v01:ASSET03/USDT",
            }
            return await financial(owner)
        finally:
            await owner.close()
            assert not workers.warm

    assert asyncio.run(scenario(False)) == asyncio.run(scenario(True))
