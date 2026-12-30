"""Exact LIMIT constraints. Exchange snapshots and all observations are invented."""

from typing import Any

import pytest

from grid.exchange.models import MarketObservation, map_market
from grid.live.config import Rules, number
from grid.live.engine import EngineError, make_context
from grid.live.feed import market_row
from grid.live.venue_limits import validate_public_limits
from tests.exchange.test_ccxt import payloads
from tests.live.test_listing_feed import AT, spot
from tests.live.test_mr_inputs import supervised

type Row = dict[str, Any]


def sample(venue: str) -> tuple[MarketObservation, Row, Row]:
    data = payloads(venue)[0]
    assert isinstance(data, dict)
    info: Row = data if venue == "gate" else data["data"][0]
    if venue == "gate":
        info.update(
            type="normal",
            sell_start=0,
            buy_start=AT // 1000,
            max_base_amount="99",
            max_quote_amount="1000",
            market_order_max_stock="1",
            market_order_max_money="1",
            up_rate="0.08",
            down_rate="0.1",
        )
    elif venue == "htx":
        info.update(
            {
                "limit-order-max-order-amt": 100,
                "limit-order-max-buy-amt": 110,
                "limit-order-max-sell-amt": "80.25",
                "max-order-value": 50000,
                "buy-market-max-order-value": 100,
                "sell-market-max-order-amt": 1,
                "buy-limit-must-less-than": "1.1",
                "sell-limit-must-greater-than": "0.95",
            }
        )
    else:
        info.update(
            minFunds="0.1",
            quoteMinSize="0.00000001",
            callauctionIsEnabled=False,
            tradingStartTime=None,
            priceLimitRate="0.01",
        )
    raw = spot(
        "BTC/USDT",
        id=info.get("id", info.get("symbol")),
        baseId="btc" if venue == "htx" else "BTC",
        quoteId="usdt" if venue == "htx" else "USDT",
        precision=dict(price="0.01", amount="0.000001"),
        info=info,
    )
    return (
        map_market(raw, venue, 4, 1, 1),
        info,
        dict(price_mode="tick", price_tick="0.01", amount_tick="0.000001"),
    )


@pytest.mark.parametrize(
    ("venue", "field", "bad"),
    [
        ("gate", "trade_status", "buyable"),
        ("gate", "trade_status", "sellable"),
        ("gate", "buy_start", AT // 1000 + 1),
        ("gate", "sell_start", True),
        ("gate", "type", "premarket"),
        ("gate", "trade_bases", ["A", "B"]),
        ("gate", "trade_quotes", ["USDC", "USDT"]),
        ("gate", "delisting_time", AT // 1000 + 50),
        ("gate", "amount_precision", 7),
        ("gate", "id", "ETH_USDT"),
        ("gate", "down_rate", "1"),
        ("gate", "up_rate", None),
        ("gate", "max_quote_amount", "0"),
        ("htx", "state", "suspend"),
        ("htx", "castate", "ca_2"),
        ("htx", "api-trading", "disabled"),
        ("htx", "quote-currency", "usd"),
        ("htx", "price-precision", 1),
        ("htx", "sell-limit-must-greater-than", "1.1"),
        ("htx", "limit-order-max-sell-amt", "0.000001"),
        ("kucoin", "baseCurrency", "ETH"),
        ("kucoin", "enableTrading", 1),
        ("kucoin", "tradingStartTime", AT + 1),
        ("kucoin", "callauctionIsEnabled", True),
        ("kucoin", "minFunds", 0.1),
        ("kucoin", "minFunds", "1/10"),
        ("kucoin", "priceLimitRate", "1"),
        ("kucoin", "priceIncrement", "0.1"),
        ("kucoin", "baseIncrement", "0.01"),
        ("kucoin", "quoteIncrement", "0"),
    ],
)
def test_inconsistent_or_restricted_pair(venue: str, field: str, bad: Any) -> None:
    obs, info, rules = sample(venue)
    info[field] = bad
    with pytest.raises(ValueError):
        validate_public_limits(obs, info, rules, AT)


def test_gate_spot_caps_and_unknown_are_distinct_from_explicit_null() -> None:
    obs, info, rules = sample("gate")
    assert validate_public_limits(obs, info, rules, AT) == {}
    assert Rules(rules).max_amount == 99 and Rules(rules).max_cost == 1000
    del info["max_base_amount"]
    del rules["max_amount"]
    assert validate_public_limits(obs, info, rules, AT) == {"missing_limits": ["max_amount"]}
    assert "max_amount" not in rules
    info["max_base_amount"] = None
    assert validate_public_limits(obs, info, rules, AT) == {}
    assert "max_amount" not in rules


def test_htx_general_and_side_caps_ignore_market_only_fields() -> None:
    obs, info, rules = sample("htx")
    extra = validate_public_limits(obs, info, rules, AT)
    assert extra == {"sell_max_amount": "80.25"}
    limits = Rules(rules)
    assert limits.max_amount == 100 and limits.max_cost == 50000
    assert limits.fits(number("2"), number("80.26"))
    assert not limits.fits(number("2"), number("80.26"), max_amount=number("80.25"))
    rules["max_amount"] = "10"
    assert validate_public_limits(obs, info, rules, AT)["sell_max_amount"] == "10"


def test_kucoin_limit_notional_depth_protection_and_existing_tighter_policy() -> None:
    obs, info, rules = sample("kucoin")
    rules.update(max_amount="50", min_amount="0.001")
    extra = validate_public_limits(obs, info, rules, AT)
    assert extra == {"reference_kind": "kucoin_spot_limits", "price_limit_rate": "0.01"}
    limits = Rules(rules)
    assert limits.min_cost == number("0.1") and limits.max_cost == 1000000
    assert limits.minimum(number("0.01")) == 10
    assert limits.max_amount == 50 and limits.min_amount == number("0.001")
    rules["min_cost"] = "3"
    validate_public_limits(obs, info, rules, AT)
    assert Rules(rules).min_cost == 3
    del info["minFunds"]
    validate_public_limits(obs, info, rules, AT)
    assert Rules(rules).min_cost == 3


@pytest.mark.parametrize(
    ("venue", "kind", "buy", "sell"),
    [
        ("gate", "gate_2m_trade_average", "108", "90"),
        ("htx", "htx_limit_reference", "110", "95"),
        ("kucoin", "kucoin_spot_limits", "109", "91"),
    ],
)
def test_catalogue_protection_reaches_limit_guard(
    venue: str, kind: str, buy: str, sell: str
) -> None:
    obs, info, _ = sample(venue)
    raw = spot(
        obs.symbol,
        id=obs.raw_id,
        baseId=obs.base_id,
        quoteId=obs.quote_id,
        precision=dict(price="0.01", amount="0.000001"),
        info=info,
    )
    result = market_row(venue, "invented", raw, 4, AT, set())
    assert result is not None
    market = result[0]
    assert market["eligible"] and not market["product_verified"]
    ctx = make_context(market, supervised())
    assert ctx.reference_kind == kind
    ctx.now_ms = AT
    ref: Row = dict(kind=kind, timestamp=AT)
    if venue == "kucoin":
        ref.update(buy_max=buy, sell_min=sell)
        assert ctx.price_limit_rate == number("0.01")
    else:
        ref.update(price="100")
    for side in (True, False):
        with pytest.raises(EngineError, match="reference"):
            ctx.validate_protection(number("100"), side)
    ctx.set_book(dict(reference=ref))
    ctx.validate_protection(number(buy), True)
    ctx.validate_protection(number(sell), False)
    with pytest.raises(EngineError, match="protection"):
        ctx.validate_protection(number(buy) + number("0.01"), True)
    with pytest.raises(EngineError, match="protection"):
        ctx.validate_protection(number(sell) - number("0.01"), False)
    ctx.now_ms += ctx.max_source_age_ms + 1
    with pytest.raises(EngineError, match="reference"):
        ctx.validate_protection(number("100"), True)


def from_native(venue: str, info: Row) -> Row:
    obs, _, _ = sample(venue)
    raw = spot(
        obs.symbol,
        id=obs.raw_id,
        baseId=obs.base_id,
        quoteId=obs.quote_id,
        precision=dict(price="0.01", amount="0.000001"),
        limits={},
        info=info,
    )
    result = market_row(venue, "invented", raw, 4, AT, set())
    assert result is not None
    return result[0]


@pytest.mark.parametrize(
    "venue,base,quotes,caps",
    [
        ("gate", "min_base_amount", ["min_quote_amount"], ["max_base_amount", "max_quote_amount"]),
        (
            "htx",
            "limit-order-min-order-amt",
            ["min-order-value"],
            [
                "limit-order-max-order-amt",
                "limit-order-max-buy-amt",
                "limit-order-max-sell-amt",
                "max-order-value",
            ],
        ),
        ("kucoin", "baseMinSize", ["minFunds", "quoteMinSize"], ["baseMaxSize", "quoteMaxSize"]),
    ],
)
def test_each_positive_minimum_works_without_ceilings(
    venue: str, base: str, quotes: list[str], caps: list[str]
) -> None:
    _, info, _ = sample(venue)
    for key in caps:
        del info[key]
    for missing, fields in (("min_amount", [base]), ("min_cost", quotes)):
        row = from_native(venue, {k: v for k, v in info.items() if k not in fields})
        assert row["eligible"] and not row["product_verified"]
        assert missing in row["missing_limits"] and row["rules"][missing] == "0"
        assert "max_amount" not in row["rules"] and "max_cost" not in row["rules"]
        rules = Rules(row["rules"])
        for price in (number("0.23"), number("73214.19")):
            size = rules.minimum(price)
            assert rules.fits(price, size) and not rules.fits(price, size - rules.amount_tick)
    neither = from_native(venue, {k: v for k, v in info.items() if k not in [base, *quotes]})
    assert not neither["eligible"] and neither["rules"] is None


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_htx_side_ceiling_survives_without_a_common_maximum(side: str) -> None:
    _, info, _ = sample("htx")
    del info["limit-order-max-order-amt"]
    other = "sell" if side == "buy" else "buy"
    del info[f"limit-order-max-{other}-amt"]
    row = from_native("htx", info)
    assert row["eligible"]
    ctx = make_context(row, supervised())
    assert ctx.rules is not None
    for buy in (True, False):
        cap = None if buy else ctx.sell_max_amount
        assert ctx.rules.fits(number(1), number(111), max_amount=cap) == (buy != (side == "buy"))
