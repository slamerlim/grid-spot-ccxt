"""An instrument must pass the same product check at every spot entry point."""

import pytest

from grid.exchange.models import ReadError, map_market
from grid.instruments import instrument_exclusion
from grid.native.connection import market_observation
from scripts.research_sweep_sources import normalize_rules


@pytest.mark.parametrize(
    "venue,base",
    [
        ("gate", "SOXL5S"),
        ("gateio", "INTWG"),
        ("htx", "BTC1S"),
        ("huobipro", "TQQQ"),
        ("xt", "ETH5L"),
        ("kucoin", "BTC3S"),
        ("okx", "XUVXY"),
        ("bingx", "KORUB"),
        ("bitfinex", "ALT10LONG"),
        ("gate", "fuel3xshort"),
        ("gate", "btcup"),
    ],
)
def test_spot_and_false_ccxt_flag_cannot_admit_leverage(
    venue: str, base: str, raw_market: dict[str, object]
) -> None:
    symbol = f"{base}/USDT"
    raw = dict(raw_market, base=base, symbol=symbol, leveraged=False)
    assert instrument_exclusion(venue, base)
    assert market_observation(venue, "paper", raw, 4, 100) is None
    with pytest.raises(ReadError):
        map_market(raw, venue, 4, 1, 1)
    with pytest.raises(ValueError, match="leveraged"):
        normalize_rules(venue, symbol, raw, 4)


@pytest.mark.parametrize(
    "info",
    [
        {"isLeveragedToken": True},
        {"base_name": "BTC3xLong"},
        {"base_name": "Token三倍空"},
        {"name": "Daily Bull 3X"},
        {"productType": "LEVERAGED_TOKEN"},
    ],
)
def test_product_evidence_overrides_even_reviewed_tickers(
    info: dict[str, object], raw_market: dict[str, object]
) -> None:
    raw = dict(raw_market, base="JUP", symbol="JUP/USDT", info=info)
    assert market_observation("gate", "paper", raw, 4, 100) is None
    with pytest.raises(ValueError, match="leveraged"):
        normalize_rules("gate", "JUP/USDT", raw, 4)


@pytest.mark.parametrize(
    "venue,base",
    [
        ("gate", "JUP"),
        ("kucoin", "SYRUP"),
        ("bingx", "BULL"),
        ("htx", "UP"),
        ("xt", "JUP"),
        ("bitfinex", "ETH2X"),
        ("gate", "BELONG"),
        ("okx", "BTC"),
    ],
)
def test_margin_availability_is_independent_of_embedded_leverage(
    venue: str, base: str, raw_market: dict[str, object]
) -> None:
    raw = dict(
        raw_market,
        base=base,
        symbol=f"{base}/USDT",
        margin=True,
        limits={"leverage": {"max": 10}},
        info={"lever": "10"},
    )
    if venue == "bitfinex":
        raw["precision"] = {"price": "0.01", "amount": 8}
    assert not instrument_exclusion(venue, base, raw)
    assert market_observation(venue, "paper", raw, 4, 100) is not None
