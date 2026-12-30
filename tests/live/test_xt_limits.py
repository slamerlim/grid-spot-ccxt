"""XT spot catalogue shapes through the pinned CCXT parser, without network access."""

import asyncio
from pathlib import Path
from typing import Any, cast

import ccxt.pro as ccxt  # type: ignore[import-untyped]
import pytest

from grid.live.config import Rules, money, number
from grid.live.engine import Context, EngineError, make_context
from grid.live.feed import market_row
from grid.live.owner import LiveError, Owner
from tests.live.test_engine import Run
from tests.live.test_readiness import unified
from tests.native.test_runtime import NOW, config, fill, observation, seed, start


@pytest.fixture
def market() -> dict[str, Any]:
    sdk = ccxt.xt()
    sdk.number = str
    # PEPE's captured numeric shape with invented LIMIT/GTC permissions.
    # The actual blank permissions are exercised separately below.
    info = dict(
        symbol="pepe_usdt",
        type="normal",
        plates=[],
        tags=[],
        baseCurrency="pepe",
        quoteCurrency="usdt",
        pricePrecision=8,
        quantityPrecision=0,
        state="ONLINE",
        tradingEnabled=True,
        openapiEnabled=True,
        orderTypes=["LIMIT", "MARKET"],
        timeInForces=["GTC", "IOC"],
        filters=[
            dict(filter="QUANTITY", min="10", tickSize="10", max="1000000000000000000000000000000"),
            dict(filter="QUOTE_QTY", min="5"),
            dict(
                filter="PROTECTION_LIMIT",
                buyMaxDeviation="0.8",
                buyPriceLimitCoefficient="4",
                sellMaxDeviation="4",
                sellPriceLimitCoefficient="0.8",
            ),
            dict(filter="PROTECTION_ONLINE", durationSeconds="300", maxPriceMultiple="5"),
        ],
    )
    return dict(sdk.parse_market(info))


def row(market: dict[str, Any], *, invented: bool = True) -> dict[str, Any]:
    proof = dict(
        venue="xt",
        raw_id="pepe_usdt",
        symbol="PEPE/USDT",
        observed_ms=1000,
        invented=True,
        online_restrictions_clear=True,
        buy_price_max_ratio="1.1",
        sell_price_min_ratio="0.9",
    )
    result = market_row("xt", "paper", market, 4, 1000, set(), proof if invented else None)
    assert result is not None
    assert not result[0]["product_verified"]
    return result[0]


def test_precision_verifies_tick_only_and_public_protection_stays_unresolved(
    market: dict[str, Any],
) -> None:
    public = row(market, invented=False)
    assert not public["eligible"] and public["rules"] is None
    assert public["readiness"] == "unverified XT opening restrictions"
    paper = row(market)
    assert paper["eligible"] and paper["reference_kind"] == "xt_limit_reference"
    assert (paper["buy_price_max_ratio"], paper["sell_price_min_ratio"]) == ("1.1", "0.9")
    assert (paper["buy_price_min_ratio"], paper["sell_price_max_ratio"]) == ("0.2", "5")
    rules = Rules(paper["rules"])
    assert rules.price_tick == number("1e-8")
    assert rules.amount_tick == rules.min_amount == 10 and rules.min_cost == 5
    assert rules.max_amount == 10**30
    assert rules.minimum(number("0.000003")) == 1666670


def test_captured_caw_numeric_rules_require_a_fresh_reference(
    tmp_path: Path, market: dict[str, Any]
) -> None:
    sdk = ccxt.xt()
    sdk.number = str
    info = market["info"]
    info.update(symbol="caw_usdt", baseCurrency="caw", pricePrecision=11)
    info["filters"] = [
        info["filters"][2],
        dict(filter="PROTECTION_MARKET", maxDeviation="0.02"),
        dict(filter="QUANTITY", min="1000", max="100000000000000000000000000", tickSize="1000"),
        dict(filter="QUOTE_QTY", min="5", avgPriceMins="5"),
    ]
    parsed = market_row("xt", "paper", sdk.parse_market(info), 4, NOW, set())
    assert parsed is not None
    public = parsed[0]
    assert public["eligible"] and not public["product_verified"]
    assert "paper_min_amount_assumption" not in public
    assert public["reference_kind"] == "xt_limit_reference"
    ctx = make_context(public, config(tmp_path))
    assert ctx.rules is not None
    assert ctx.rules.price_tick == number("1e-11")
    assert ctx.rules.amount_tick == ctx.rules.min_amount == 1000
    assert ctx.rules.minimum(number("0.00000004")) == 125000000
    assert (ctx.buy_price_min_ratio, ctx.buy_price_max_ratio) == (number("0.2"), number(5))
    assert (ctx.sell_price_min_ratio, ctx.sell_price_max_ratio) == (number("0.2"), number(5))
    ctx.now_ms = NOW
    with pytest.raises(EngineError, match="reference unavailable"):
        ctx.validate_limit(number("0.00000004"), number(125000000), True)


def test_btc_quote_only_sizes_every_price_and_preserves_stricter_mock(
    market: dict[str, Any],
) -> None:
    sdk = ccxt.xt()
    sdk.number = str
    info = market["info"]
    info.update(symbol="btc_usdt", baseCurrency="btc", pricePrecision=2, quantityPrecision=5)
    info["filters"] = [
        info["filters"][2],
        dict(filter="PROTECTION_MARKET", maxDeviation="0.02"),
        dict(filter="QUOTE_QTY", min="1", avgPriceMins="5"),
    ]
    raw = sdk.parse_market(info)
    proof = dict(venue="xt", symbol="BTC/USDT", raw_id="btc_usdt", observed_ms=NOW, invented=True)

    def check(evidence: dict[str, Any] | None = None) -> dict[str, Any]:
        parsed = market_row("xt", "paper", raw, 4, NOW, set(), evidence)
        assert parsed is not None and not parsed[0]["product_verified"]
        return parsed[0]

    public = check()
    assert public["eligible"] and public["missing_limits"] == ["min_amount"]
    assert "paper_min_amount_assumption" not in public
    assert raw["limits"]["amount"]["min"] is None
    rules = Rules(public["rules"])
    assert rules.min_amount == 0 and rules.min_cost == 1
    assert rules.amount_tick == number("0.00001")
    for price, lots in (("100001", 1), ("100000", 1), ("99999.99", 2), ("90000", 2), ("25000", 4)):
        quantity = rules.minimum(number(price))
        assert quantity == lots * rules.amount_tick
        assert rules.fits(number(price), quantity)
        assert not rules.fits(number(price), quantity - rules.amount_tick)
    for invalid in ("0", "-1", "0.000011"):
        assert not check(dict(proof, min_amount=invalid))["eligible"]
    invented = dict(proof, min_amount="0.00003")
    paper = check(invented)
    assert paper["eligible"] and paper["paper_min_amount_assumption"] == "xt_invented"
    rules = Rules(paper["rules"])
    assert rules.minimum(number(90000)) == number("0.00003")
    assert rules.minimum(number(25000)) == number("0.00004")
    assert check() == public
    raw["precision"]["amount"] = "0.0001"
    assert not check(invented)["eligible"]
    raw["precision"]["amount"] = "0.00001"
    info["orderTypes"] = ["MARKET"]
    assert not check(invented)["eligible"]


def test_only_explicit_null_quote_minimum_is_unrestricted(market: dict[str, Any]) -> None:
    filters = market["info"]["filters"]
    filters.pop()  # No opening restriction on this fixture.
    market["limits"]["cost"]["min"] = None
    del filters[1]["min"]
    assert row(market, invented=False)["readiness"] == "missing min_cost"
    filters[1]["min"] = None
    assert row(market, invented=False)["rules"]["min_cost"] == "0"
    filters[1]["max"] = "200"
    assert row(market, invented=False)["rules"]["max_cost"] == "200"
    filters[1]["tickSize"] = "1"
    assert not row(market, invented=False)["eligible"]


def test_native_price_step_tightens_unified_precision_with_a_verified_origin(
    market: dict[str, Any],
) -> None:
    sdk = ccxt.xt()
    sdk.number = str
    info = market["info"]
    info["pricePrecision"] = 2
    step: dict[str, Any] = dict(filter="PRICE", min="0.10", max="5000", tickSize="0.05")
    info["filters"][-1] = step
    parsed = sdk.parse_market(info)
    assert number(parsed["precision"]["price"]) == number("0.01")
    limits = Rules(row(parsed, invented=False)["rules"])
    assert limits.price_tick == number("0.05") and limits.min_price == number("0.1")
    for minimum, tick in (("0.01", "0.05"), (None, "0.05"), ("0.10", "0.025")):
        step.update(min=minimum, tickSize=tick)
        assert not row(sdk.parse_market(info), invented=False)["eligible"]


def test_native_empty_permissions_hold_even_in_paper_mode(market: dict[str, Any]) -> None:
    market["info"].update(orderTypes=[], timeInForces=[])
    parsed = market_row("xt", "sample", market, 4, NOW, set(), paper=True)
    assert parsed is not None and not parsed[0]["eligible"]
    assert parsed[0]["readiness"] == "unverified XT LIMIT permission"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("orderTypes", []),
        ("orderTypes", ["MARKET"]),
        ("orderTypes", "LIMIT"),
        ("orderTypes", None),
        ("timeInForces", []),
        ("timeInForces", ["IOC", "FOK"]),
        ("timeInForces", ["GTC", None]),
        ("baseCurrency", "btc"),
        ("quoteCurrency", "usd"),
        ("type", "etf"),
        ("nextState", "OFFLINE"),
        ("nextStateTime", NOW),
        ("quantityPrecision", False),
        ("quantityPrecision", 1000),
    ],
)
def test_unsupported_xt_market_is_not_revived_by_proof(
    market: dict[str, Any], field: str, value: object
) -> None:
    market["info"][field] = value
    assert not row(market)["eligible"]


@pytest.mark.parametrize(
    "change", [dict(durationSeconds="2.5"), dict(maxPriceMultiple="-1"), dict(durationSeconds=None)]
)
def test_invalid_online_limits_remain_blocked(
    market: dict[str, Any], change: dict[str, Any]
) -> None:
    market["info"]["filters"][-1].update(change)
    assert not row(market)["eligible"]


@pytest.mark.parametrize(("index", "kind"), [(0, "amount"), (1, "cost")])
def test_one_complete_filter_suffices_but_opening_clearance_is_independent(
    market: dict[str, Any], index: int, kind: str
) -> None:
    sdk = ccxt.xt()
    sdk.number = str
    info = market["info"]
    del info["filters"][index]
    assert (
        row(sdk.parse_market(info), invented=False)["readiness"]
        == "unverified XT opening restrictions"
    )
    info["filters"].pop()
    result = row(sdk.parse_market(info), invented=False)
    assert result["eligible"] and result["missing_limits"] == ["min_" + kind]
    rules = Rules(result["rules"])
    assert rules.minimum(number("0.3")) == (17 if kind == "amount" else 10)
    assert result["reference_kind"] == "xt_limit_reference"


@pytest.mark.parametrize("quote", [None, "0", "-1", ""])
def test_precision_alone_is_never_a_minimum(market: dict[str, Any], quote: str | None) -> None:
    info = market["info"]
    info["filters"] = [info["filters"][2], dict(filter="QUOTE_QTY", min=quote)]
    market["precision"]["amount"] = "1"
    market["limits"] = {}
    assert not row(market, invented=False)["eligible"]
    info["filters"].pop()
    assert not row(market, invented=False)["eligible"]


def test_present_but_incomplete_filter_is_not_omitted(market: dict[str, Any]) -> None:
    market["info"]["filters"].pop()
    del market["info"]["filters"][0]["min"]
    assert row(market, invented=False)["readiness"] == "missing min_amount"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("pricePrecision", None),
        ("pricePrecision", True),
        ("pricePrecision", 9),
        ("pricePrecision", 9999999),
        ("symbol", "btc_usdt"),
        ("openapiEnabled", False),
        ("tradingEnabled", False),
        ("state", "OFFLINE"),
    ],
)
def test_unified_active_cannot_override_invalid_spot_metadata(
    market: dict[str, Any], field: str, value: object
) -> None:
    market["info"][field] = value
    assert not row(market)["eligible"]


@pytest.mark.parametrize(
    "bad",
    [
        dict(tickSize="1"),
        dict(tickSize=None),
        dict(offset="1"),
        dict(min="20"),
        dict(min=10.0),
        dict(max="1000"),
    ],
)
def test_reject_quantity_conflicts(market: dict[str, Any], bad: dict[str, Any]) -> None:
    market["info"]["filters"][0].update(bad)
    assert not row(market)["eligible"]


@pytest.mark.parametrize("bad", [None, {}, 3, dict(filter=[]), dict(filter="UNKNOWN")])
def test_invalid_or_duplicate_filter_stays_ineligible(market: dict[str, Any], bad: object) -> None:
    filters = market["info"]["filters"]
    filters.append(filters[0] if bad is None else bad)
    assert not row(market)["eligible"]


def test_missing_protection_filter_refuses_invented_evidence(market: dict[str, Any]) -> None:
    del market["info"]["filters"][2]
    assert row(market)["readiness"] == "missing XT limit protection"


@pytest.mark.parametrize(
    "change",
    [
        {"buyMaxDeviation": "1"},
        {"buyPriceLimitCoefficient": -1},
        {"sellMaxDeviation": 4.0},
        {"sellPriceLimitCoefficient": None},
        {"unknown": "0.1"},
    ],
)
def test_malformed_protection_is_not_overridden_by_proof(
    market: dict[str, Any], change: dict[str, Any]
) -> None:
    market["info"]["filters"][2].update(change)
    assert not row(market)["eligible"]


def test_all_four_bounds_are_inclusive_and_independent(
    tmp_path: Path, market: dict[str, Any]
) -> None:
    market["info"]["filters"][2].update(
        buyMaxDeviation="0.25",
        buyPriceLimitCoefficient="0.02",
        sellPriceLimitCoefficient="0.04",
        sellMaxDeviation="0.5",
    )
    ctx = make_context(row(market), config(tmp_path))
    ctx.now_ms = NOW
    ctx.set_book(quote("100"))
    for buy, lower, upper in ((True, 75, 102), (False, 96, 150)):
        for price in (lower, upper):
            ctx.validate_limit(number(price), number(10), buy)
        for outside in (number(lower) - number("1e-8"), number(upper) + number("1e-8")):
            with pytest.raises(EngineError, match="price protection"):
                ctx.validate_limit(outside, number(10), buy)


def xt_configuration(tmp_path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    cfg = config(tmp_path)
    cfg["venues"][0]["id"] = "xt"
    cat = unified("xt")["catalogue"]
    raw = cat["markets"][0]
    result = market_row(
        "xt",
        cfg["venues"][0]["account"],
        raw,
        cat["precision_mode"],
        NOW,
        set(cat["verified_spot_ids"]),
        cat["rule_evidence"][raw["id"]],
    )
    assert result is not None and result[0]["eligible"]
    return cfg, result[0]


def quote(reference: str) -> dict[str, Any]:
    return dict(
        bid="100",
        ask="100.01",
        observed_ms=NOW,
        reference=dict(kind="xt_limit_reference", timestamp=NOW, price=reference),
    )


@pytest.fixture
def context(tmp_path: Path) -> Context:
    cfg, paper = xt_configuration(tmp_path)
    ctx = make_context(paper, cfg)
    ctx.now_ms = NOW
    ctx.set_book(quote("100"))
    return ctx


def test_lower_band_blocks_the_whole_buy_grid(context: Context) -> None:
    # Only the last BUY (41.81) is below the floor of 42.
    context.set_book(quote("210"))
    run = Run(context, start=False)
    result = run.event("start")
    assert not result.commands and not result.state["orders"]
    assert "LIMIT price violates exchange price protection" in result.notices


def test_unverified_or_stale_reference_blocks_order(context: Context) -> None:
    for ref in ({}, {"kind": "last"}, {"timestamp": NOW - context.max_source_age_ms - 1}):
        book = quote("100")
        if ref:
            book["reference"].update(ref)
        else:
            del book["reference"]
        context.set_book(book)
        with pytest.raises(EngineError, match="reference unavailable or stale"):
            context.validate_limit(number(100), number(1), True)


def test_legacy_two_bound_context_cannot_place_new_orders(tmp_path: Path) -> None:
    cfg, paper = xt_configuration(tmp_path)
    del paper["buy_price_min_ratio"], paper["sell_price_max_ratio"]
    ctx = make_context(paper, cfg)
    ctx.now_ms = NOW
    ctx.set_book(quote("100"))
    for buy in (True, False):
        with pytest.raises(EngineError, match="incomplete XT"):
            ctx.validate_limit(number(100), number(1), buy)


def test_sell_ceiling_cannot_strand_position_during_tp_replacement(context: Context) -> None:
    run = Run(context)
    run.acknowledge_buys()
    context.set_book(quote("20"))
    blocked = run.fill(1, "trade-1")
    assert not blocked.commands and not run.sells()
    context.set_book(quote("100"))
    run.reconcile()
    previous = run.sells()[0]["id"]
    run.report(previous)
    context.set_book(quote("20"))
    replacement = run.fill(2, "trade-2")
    assert not replacement.commands and not run.order(previous)["cancel_requested"]
    context.set_book(quote("100"))
    resumed = run.reconcile()
    assert [cmd["type"] for cmd in resumed.commands] == ["Cancel"]
    assert run.order(previous)["cancel_requested"]


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("attempted", [True, False])
def test_buy_and_sell_revalidate_new_reference_before_attempt_and_send(
    tmp_path: Path, side: str, attempted: bool
) -> None:
    async def run() -> None:
        cfg, paper = xt_configuration(tmp_path)
        owner = Owner(tmp_path / "state", cfg)
        stamps = iter((NOW - 2, NOW - 1, NOW))

        async def update(reference: str) -> None:
            update_book = quote(reference)
            update_book["reference"]["timestamp"] = next(stamps)
            await owner.call(dict(type="book", market=paper["id"], **update_book))

        try:
            await seed(cast(Any, owner), paper)
            await update("100")
            await start(cast(Any, owner))
            if side == "sell":
                buy = (await owner.call(dict(type="commands")))[0]
                await owner.call(dict(type="attempt", id=buy["id"]))
                await owner.call(
                    observation(
                        buy, status="closed", filled=buy["amount"], trades=[fill(buy, "exec", NOW)]
                    )
                )
            cmd = next(c for c in await owner.call(dict(type="commands")) if c["side"] == side)
            if attempted:
                await owner.call(dict(type="attempt", id=cmd["id"]))
            await update("501" if side == "buy" else "20")
            if attempted:
                assert not (await owner.call(dict(type="send_check", id=cmd["id"])))["allowed"]
                await update("100")
                assert (await owner.call(dict(type="send_check", id=cmd["id"])))["allowed"]
            else:
                with pytest.raises(LiveError, match="price protection"):
                    await owner.call(dict(type="attempt", id=cmd["id"]))
        finally:
            await owner.close()

    asyncio.run(run())


@pytest.mark.parametrize("capped", [True, False])
def test_quote_only_full_grid_funding_and_aggregate_sell(
    tmp_path: Path, market: dict[str, Any], capped: bool
) -> None:
    from grid.live.engine import reserved

    sdk = ccxt.xt()
    sdk.number = str
    info = market["info"]
    info.update(symbol="btc_usdt", baseCurrency="btc", pricePrecision=2, quantityPrecision=5)
    cost = dict(filter="QUOTE_QTY", min="1")
    if capped:
        cost["max"] = "2"
    info["filters"] = [info["filters"][2], cost]
    parsed = market_row("xt", "invented", sdk.parse_market(info), 4, NOW, set())
    assert parsed and parsed[0]["eligible"]
    ctx = make_context(parsed[0], config(tmp_path))
    ctx.now_ms = NOW
    ctx.set_book(quote("100"))
    run = Run(ctx)
    assert ctx.rules is not None
    for order in run.state["orders"]:
        price, amount = number(order["price"]), number(order["amount"])
        assert ctx.rules.fits(price, amount)
        assert not ctx.rules.fits(price, amount - ctx.rules.amount_tick)
    assert run.order(1)["amount"] == "0.01"
    assert run.order(2)["amount"] == "0.01053"
    cash = reserved(run.state, ctx, "QUOTE")
    low = Run(ctx, cash=money(cash - number("0.00000001")), start=False)
    assert not low.event("start").commands and not low.state["orders"]
    run.acknowledge_buys()
    run.fill(1, "trade-1")
    first = run.sells()[0]["id"]
    run.report(first)
    result = run.fill(2, "trade-2")
    if capped:
        # Both BUYs fit. The aggregate TP would exceed the published quote cap.
        assert not result.commands and not run.order(first)["cancel_requested"]
    else:
        assert [x["type"] for x in result.commands] == ["Cancel"]
        assert len(run.sells()) == 1
        run.report(first, status="canceled")
        run.reconcile()
        assert len(run.sells()) == 1 and run.sells()[0]["amount"] == "0.02053"


def test_xt_guard_requires_proven_trading_in_same_state(market: dict[str, Any]) -> None:
    at = 1_800_000_000_000
    close = at - 300_000
    market["info"]["stateTime"] = close - 60_000

    def eligible(stamp: int | None) -> bool:
        parsed = market_row("xt", "paper", market, 4, at, set(), paper=True, activity_ms=stamp)
        assert parsed is not None and not parsed[0]["product_verified"]
        return bool(parsed[0]["eligible"])

    assert eligible(close)
    for bad in (None, True, close + 60_000, close - 60_000, close - 1, at):
        assert not eligible(bad)
    market["info"]["stateTime"] += 1
    assert not eligible(close)
    market["info"]["stateTime"] = at - 86_400_000
    assert not eligible(close - 100 * 60_000)
    for field, value in (
        ("plates", [284]),
        ("tags", ["STOCKS"]),
        ("orderTypes", []),
        ("timeInForces", []),
        ("nextState", "OFFLINE"),
        ("stateTime", None),
        ("openapiEnabled", False),
    ):
        before = market["info"].copy()
        market["info"][field] = value
        assert not eligible(close)
        market["info"] = before


def test_paper_gtc_only_models_matching_blank_arrays(market: dict[str, Any]) -> None:
    info = market["info"]
    info["filters"].pop()
    info.update(orderTypes=[], timeInForces=[])

    def parse(paper: bool = True) -> dict[str, Any]:
        parsed = market_row(
            "xt", "paper", market, 4, NOW, set(), paper=paper, paper_assume_limit_gtc=True
        )
        assert parsed is not None
        return parsed[0]

    assumed = parse()
    assert assumed["eligible"] and not assumed["product_verified"]
    assert assumed["paper_order_assumption"] == "xt_limit_gtc"
    assert Rules(assumed["rules"]).minimum(number("0.000003")) == 1666670
    assert not parse(False)["eligible"]
    assert info["orderTypes"] == info["timeInForces"] == []
    for field, value in (
        ("orderTypes", ["LIMIT"]),
        ("orderTypes", ["MARKET"]),
        ("orderTypes", None),
        ("timeInForces", ["GTC"]),
        ("timeInForces", ["IOC"]),
        ("timeInForces", ""),
        ("state", "OFFLINE"),
        ("openapiEnabled", False),
        ("tradingEnabled", False),
        ("plates", [284]),
        ("pricePrecision", 7),
        ("symbol", "wrong_usdt"),
        ("filters", info["filters"][2:]),
        ("filters", info["filters"][:2]),
    ):
        saved = info.copy()
        info[field] = value
        assert not parse()["eligible"], field
        info.clear()
        info.update(saved)
    for field in ("type", "plates", "tags", "orderTypes", "timeInForces"):
        value = info.pop(field)
        assert not parse()["eligible"]
        info[field] = value


def test_xt_paper_window_requires_independent_activity(market: dict[str, Any]) -> None:
    from grid.exchange.market_stream import PublicMarketStream
    from grid.live.listings import resolve_windows, shape_catalogue

    async def run() -> None:
        market["info"].update(orderTypes=[], timeInForces=[], stateTime=NOW - 360_000)
        symbol = "PEPE/USDT"
        for age in (0, 300_000, 360_000):
            cat = shape_catalogue(
                "xt", "paper", set(), {symbol: market}, 4, NOW, paper_assume_limit_gtc=True
            )
            key = "xt:" + symbol
            assert not cat.markets[key]["eligible"] and symbol in cat.pending

            class Minutes:
                venue = "xt"
                markets = cat.observations
                stamp = NOW - age

                async def activity_minute(self, sym: str, cutoff: int) -> int:
                    assert sym == symbol and cutoff == NOW - 300_000
                    return self.stamp

            await resolve_windows(cat, cast(PublicMarketStream, Minutes()))
            row = cat.markets[key]
            assert row["eligible"] == (age == 300_000)
            assert row["paper_order_assumption"] == "xt_limit_gtc"
            assert not row["product_verified"]

    asyncio.run(run())


def test_xt_opt_in_status_refresh_and_restart(tmp_path: Path, market: dict[str, Any]) -> None:
    from grid.live.config import ConfigurationError, validate_configuration
    from tests.live.test_supervision import service, settings

    async def run() -> None:
        cfg = settings(tmp_path, ("xt",))
        v = cfg["venues"][0]
        v["paper_assume_limit_gtc"] = True
        with pytest.raises(ConfigurationError):
            validate_configuration(cfg)
        cfg["schema"] = "grid-python-runtime-v1"
        for changes in ({"id": "okx"}, {"paper_assume_limit_gtc": 1}):
            with pytest.raises(ConfigurationError):
                validate_configuration(dict(cfg, venues=[dict(v, **changes)]))
        with pytest.raises(ConfigurationError):
            validate_configuration(dict(cfg, live_enabled=True))
        info = market["info"]
        info.update(orderTypes=[], timeInForces=[])
        info["filters"].pop()
        feed = dict(
            venue="xt",
            complete=True,
            markets=[market],
            observed_ms=NOW,
            precision_mode=4,
            verified_spot_ids=[market["id"]],
        )
        s = await service(tmp_path, cfg)
        try:
            assert await s.catalogue(feed) == {"xt:PEPE/USDT"}
            status = await s.step()
            assert status["markets"][0]["paper_order_assumption"] == "xt_limit_gtc"
            assert s.alerts["xt_limit_gtc_assumed"] == 1
        finally:
            await s.close()
        s = await service(tmp_path, cfg)
        try:
            assert s.status["markets"][0]["paper_order_assumption"] == "xt_limit_gtc"
            info.update(orderTypes=["LIMIT"], timeInForces=["GTC"])
            assert await s.catalogue(feed) == {"xt:PEPE/USDT"}
            row = (await s.step())["markets"][0]
            assert row["eligible"] and not row["retired"] and "paper_order_assumption" not in row
            info.update(orderTypes=["MARKET"])
            assert not await s.catalogue(feed)
            row = (await s.step())["markets"][0]
            assert not row["eligible"] and not row["retired"]
            assert not s.accounts["xt"].calls["place"]
        finally:
            await s.close()

    asyncio.run(run())
