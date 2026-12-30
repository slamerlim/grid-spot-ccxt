"""MR discovery through official CCXT parsers with synthetic, socket-denied input."""

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from grid.config import VENUE_IDS
from grid.exchange.ccxt_transport import WireReply
from grid.live import listings
from grid.live.mr import HOUR, listing_counts
from grid.live.store import decode, encode
from tests.exchange.test_ccxt import FakeWire, payloads

AT = 1_795_939_200_000
BITFINEX_PATH = "/v2/conf/pub:info:pair,pub:list:pair:exchange,pub:list:pair:securities"


def bitfinex_pair(native_id: str) -> list[Any]:
    return [native_id, [1552298737974, None, None, "0.00004", "2000"] + [None] * 7]


def spot(symbol: str, **changes: Any) -> dict[str, Any]:
    base, quote = symbol.split("/")
    return {
        "symbol": symbol,
        "base": base,
        "baseId": base,
        "quote": quote,
        "quoteId": quote,
        "id": base + "-" + quote,
        "active": True,
        "type": "spot",
        "spot": True,
        "contract": False,
        "precision": {"price": "0.01", "amount": "0.001"},
        "limits": {"amount": {"min": "0.001"}, "cost": {"min": "5"}},
        **changes,
    }


@pytest.mark.parametrize("venue", VENUE_IDS)
def test_bounded_catalogue_using_official_parsers(venue: str) -> None:
    raw = payloads(venue)[0]
    if venue == "bitfinex":
        raw = [[bitfinex_pair("BTCUST")], ["BTCUST"], ["CREST:UST"]]
    body = json.dumps([raw] if venue == "gate" else raw).encode()
    wire = FakeWire([WireReply(200, body)])
    receipts = []

    async def audit(row: dict[str, Any]) -> None:
        receipts.append(row)

    result = asyncio.run(
        listings.read_catalogue(venue, "invented", clock=lambda: AT, audit=audit, wire=wire)
    )
    assert wire.closed and len(wire.urls) == len(receipts) == 1
    assert receipts[0]["venue"] == result.venue == venue
    assert result.observed_ms == AT
    market = result.markets[f"{venue}:BTC/USDT"]
    assert market["raw_id"] == result.observations["BTC/USDT"].raw_id
    assert result.assets == {"BTC/USDT": ("BTC", "USDT")}
    assert result.epoch_starts == {"BTC/USDT": 0}
    assert not market["product_verified"]
    assert market["eligible"] == (venue in {"gate", "htx", "kucoin", "bingx", "bitfinex"})
    if venue == "bingx":
        assert market["missing_limits"] == ["min_amount"]
        assert market["rules"]["min_cost"] == "5" and "max_cost" not in market["rules"]
    if venue == "bitfinex":
        assert wire.urls == ["https://api-pub.bitfinex.com" + BITFINEX_PATH]
        assert receipts[0]["path"] == BITFINEX_PATH
        assert market["missing_limits"] == ["min_cost"]
        assert result.observations["BTC/USDT"].costs.minimum is None


def read_bitfinex(response: object) -> listings.Catalogue:
    wire = FakeWire([WireReply(200, json.dumps(response).encode())])
    receipts = []

    async def audit(row: dict[str, Any]) -> None:
        receipts.append(row)

    try:
        return asyncio.run(
            listings.read_catalogue(
                "bitfinex", "invented", clock=lambda: AT, audit=audit, wire=wire
            )
        )
    finally:
        assert wire.closed and len(receipts) == 1
        assert wire.urls == ["https://api-pub.bitfinex.com" + BITFINEX_PATH]


def test_bitfinex_exchange_intersection_precedes_sdk_alias_mapping() -> None:
    # The SDK maps UDC and USDC to the same base name. The unsupported ID
    # must not overwrite the listed one in CCXT's symbol-indexed dictionary.
    rows = [bitfinex_pair(i) for i in ("UDCUST", "AAVE:UST", "BTCUST", "USDC:UST")]
    result = read_bitfinex([rows, ["AAVE:UST", "UDCUST", "ETHUST"], ["CREST:UST"]])
    assert set(result.markets) == {"bitfinex:AAVE/USDT", "bitfinex:USDC/USDT"}
    assert result.observations["USDC/USDT"].raw_id == "tUDCUST"
    assert result.observations["AAVE/USDT"].raw_id == "tAAVE:UST"
    assert all(m["eligible"] and not m["product_verified"] for m in result.markets.values())
    # A second disposable client has its own listing, never the previous union.
    assert set(read_bitfinex([rows, ["BTCUST"], ["CREST:UST"]]).observations) == {"BTC/USDT"}


def test_confirmed_bitfinex_exchange_pair_can_also_be_a_security() -> None:
    pairs = [bitfinex_pair("BTCUST"), bitfinex_pair("CREST:UST")]
    cat = read_bitfinex([pairs, ["CREST:UST", "BTCUST"], ["CREST:UST"]])
    assert cat.markets["bitfinex:BTC/USDT"]["eligible"]
    security = cat.markets["bitfinex:CREST/USDT"]
    assert security["rules"] is None and not security["eligible"]
    assert "security" in security["readiness"]


@pytest.mark.parametrize(
    "response",
    [
        [[bitfinex_pair("BTCUST")]],
        [[bitfinex_pair("BTCUST")], ["BTCUST"]],
        [[bitfinex_pair("BTCUST")], ["BTCUST"], []],
        [[bitfinex_pair("BTCUST")], ["BTCUST"], ["CREST:UST", "CREST:UST"]],
        [[bitfinex_pair("BTCUST")], ["BTCUST"], [None]],
        [[bitfinex_pair("BTCUST")], [], ["CREST:UST"]],
        [[bitfinex_pair("BTCUST")], "BTCUST", ["CREST:UST"]],
        [[bitfinex_pair("BTCUST")], ["BTCUST", 1], ["CREST:UST"]],
        [[bitfinex_pair("BTCUST")], ["BTCUST", "BTCUST"], ["CREST:UST"]],
        [[bitfinex_pair("BTCUST")], ["btcUst"], ["CREST:UST"]],
        [[bitfinex_pair("BTCUST")], ["BTC:UST"], ["CREST:UST"]],
        [[bitfinex_pair("BTCUST")], ["BTCUST"] * 10_001, ["CREST:UST"]],
        [[bitfinex_pair("BTCUST"), bitfinex_pair("BTCUST")], ["BTCUST"], ["CREST:UST"]],
        [[["BTCUST", {}]], ["BTCUST"], ["CREST:UST"]],
        [[bitfinex_pair("BTCUST"), bitfinex_pair("tBTCUST")], ["BTCUST"], ["CREST:UST"]],
        [
            [bitfinex_pair("UDCUST"), bitfinex_pair("USDC:UST")],
            ["UDCUST", "USDC:UST"],
            ["CREST:UST"],
        ],
    ],
)
def test_bitfinex_rejects_missing_ambiguous_or_corrupt_membership(response: object) -> None:
    with pytest.raises(ValueError, match="public catalogue read refused"):
        read_bitfinex(response)


def test_catalogue_keeps_okx_normalized_floors_separate_from_observed_rules() -> None:
    raw = spot(
        "BTC/USDT",
        info=dict(
            instType="SPOT",
            instId="BTC-USDT",
            baseCcy="BTC",
            quoteCcy="USDT",
            state="live",
            ruleType="normal",
            instCategory="1",
            tradeQuoteCcyList=["USDT"],
            expTime="",
            upcChg=[],
            lotSz="0.001",
            tickSz="0.01",
            minSz="0.001",
            maxLmtSz="200",
            maxLmtAmt="100000",
        ),
        limits=dict(amount=dict(min="0.001", max="200"), cost=dict(min=None, max=None)),
    )
    result = listings.shape_catalogue("okx", "paper", set(), {"BTC/USDT": raw}, 4, AT)
    market = result.markets["okx:BTC/USDT"]
    assert market["eligible"] and not market["product_verified"]
    assert market["missing_limits"] == ["min_cost"]
    assert "paper_max_cost_assumption" not in market
    assert market["max_cost_usd"] == "100000" and "max_cost" not in market["rules"]
    assert market["reference_kind"] == "okx_spot_limits"
    assert result.observations["BTC/USDT"].costs.minimum is None


def test_only_active_spot_usdt_is_observed_and_missing_rules_prevent_orders() -> None:
    rows = [
        spot("AAA/USDT"),
        spot("BBB/USDT", limits={}),
        spot("AAA/BBB"),
        spot("AAA/CCC3L"),
        spot("AAA3S/USDT"),
        spot("DDD/USDT", info={"isETP": True}),
        spot("EEE/USDT", active=None),
        spot("FFF/USDT", active=False),
        spot("GGG/USDT", contract=True),
        spot("HHH/USDT", precision={"price": "invalid"}),
        spot("III/USDT", id="ambiguous"),
        spot("JJJ/USDT", id="ambiguous"),
    ]
    raw = {row["symbol"]: row for row in rows}
    raw["ABC/USDT"] = spot("XYZ/USDT")
    result = listings.shape_catalogue(
        "gate", "invented", {"AAA-USDT", "BBB-USDT", "ambiguous"}, raw, 4, AT
    )
    assert set(result.observations) == {"AAA/USDT", "BBB/USDT"}
    assert set(result.markets) == {"gate:AAA/USDT", "gate:BBB/USDT"}
    verified = result.markets["gate:AAA/USDT"]
    assert verified["product_verified"] and verified["eligible"]
    unknown = result.markets["gate:BBB/USDT"]
    assert unknown["product_verified"] and not unknown["eligible"] and unknown["rules"] is None
    frame = AT // HOUR * HOUR
    event = {
        "type": "mr_listings",
        "as_of_ms": frame,
        "rows": [["gate", symbol, *ids, frame] for symbol, ids in result.assets.items()],
    }
    assert listing_counts(event, ["gate"]) == {"AAA": 1, "BBB": 1, "USDT": 2}


def test_project_changes_apply_only_at_the_next_hour() -> None:
    # This reviewed event occurred four minutes into the hour.
    change = 1_751_551_440_000
    raw = {"FUN/USDT": spot("FUN/USDT")}
    early = listings.shape_catalogue("htx", "invented", set(), raw, 4, change + 1)
    assert early.assets["FUN/USDT"] == ("FUN", "USDT")
    assert early.markets["htx:FUN/USDT"]["asset"] == "FUN"
    assert early.epoch_starts == dict.fromkeys(raw, 0)
    frame = change // HOUR * HOUR + HOUR
    result = listings.shape_catalogue("htx", "invented", set(), raw, 4, frame)
    assert result.assets["FUN/USDT"] == ("FUN:funtoken", "USDT")
    assert result.markets["htx:FUN/USDT"]["asset"] == "FUN:funtoken"
    assert result.markets["htx:FUN/USDT"]["base"] == "FUN"
    assert result.epoch_starts == dict.fromkeys(raw, change)
    other = listings.shape_catalogue("gate", "invented", set(), raw, 4, frame)
    assert other.assets["FUN/USDT"] == ("FUN", "USDT")


def test_all_quote_catalogue_counts_both_reviewed_assets_without_trading_crosses() -> None:
    change = 1_751_551_440_000  # Reviewed HTX FUN identity epoch.
    frame = change // HOUR * HOUR + HOUR
    raw = {
        row["symbol"]: row
        for row in [
            spot("BTC/USDT"),
            spot("BTC/FUN", limits={}, precision={}),
            spot("FUN/ETH"),
            spot("ETH/BTC", active=False),
            spot("BTC/ABC3L"),
            spot("ABC/BTC", security_listed=True),
            spot("BTC/EUR", contract=True),
        ]
    }
    cat = listings.shape_catalogue("htx", "paper", set(), raw, 4, frame, all_quote_listings=True)
    assert set(cat.observations) == {"BTC/USDT"}
    assert set(cat.markets) == {"htx:BTC/USDT"}
    assert set(cat.listing_observations) == {"BTC/USDT", "BTC/FUN", "FUN/ETH"}
    assert cat.assets["BTC/FUN"] == ("BTC", "FUN:funtoken")
    assert cat.assets["FUN/ETH"] == ("FUN:funtoken", "ETH")
    assert cat.epoch_starts["BTC/FUN"] == cat.epoch_starts["FUN/ETH"] == change

    raw["ETH/FUN"] = spot("ETH/FUN", id="BTC-FUN")
    with pytest.raises(ValueError, match="ambiguous all-quote spot route"):
        listings.shape_catalogue("htx", "paper", set(), raw, 4, frame, all_quote_listings=True)


def test_unavailable_or_changed_registry_is_not_a_ticker_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "registry.json"
    monkeypatch.setattr(listings, "_REGISTRY", path)
    raw = {"AAA/USDT": spot("AAA/USDT")}
    with pytest.raises(ValueError, match="registry unavailable"):
        listings.shape_catalogue("gate", "invented", set(), raw, 4, AT)
    path.write_bytes(b'{"events":[]}')
    with pytest.raises(ValueError, match="unreviewed"):
        listings.shape_catalogue("gate", "invented", set(), raw, 4, AT)


def test_unusable_or_oversize_catalogue_fails_instead_of_returning_a_truncated_roster() -> None:
    raw: dict[str, Any]
    for raw in (
        {},
        {"A/USDT": spot("A/USDT", active=None)},
        {"A/BTC": spot("A/BTC")},
        {str(i): {} for i in range(10_001)},
    ):
        with pytest.raises(ValueError):
            listings.shape_catalogue("gate", "invented", set(), raw, 4, AT)


def test_hourly_snapshot_keeps_each_venue_catalogue_bound_through_binary_storage() -> None:
    first = [["gate", f"COIN{i}/USDT", f"COIN{i}", "USDT", AT] for i in range(10_000)]
    last = ["bingx", "COIN10000/USDT", "COIN10000", "USDT", AT]
    event = {"type": "mr_listings", "as_of_ms": AT, "rows": [*first, last]}
    assert listing_counts(decode(encode(event)), ("gate", "bingx"))["USDT"] == 10_001

    event["rows"][-1] = ["gate", *last[1:]]
    with pytest.raises(ValueError, match="exceeds the venue bound"):
        listing_counts(event, ("gate", "bingx"))


def test_refusal_terminates_without_direct_retry_and_closes_transport() -> None:
    wire = FakeWire([WireReply(429, b"")])

    async def audit(row: dict[str, Any]) -> None:
        assert row["failed"]

    with pytest.raises(ValueError, match="refused"):
        asyncio.run(
            listings.read_catalogue("okx", "invented", clock=lambda: AT, audit=audit, wire=wire)
        )
    assert wire.closed and len(wire.urls) == 1
