"""Ordinary spot LIMITs through pinned CCXT parsers, with all sockets disabled."""

import asyncio
from typing import Any

import ccxt.pro as ccxt  # type: ignore[import-untyped]
import pytest

from grid.live.config import Rules, number
from grid.live.feed import market_row


@pytest.fixture
def okx() -> dict[str, Any]:
    sdk = ccxt.okx()
    sdk.number = str
    return dict(
        sdk.parse_market(
            dict(
                instType="SPOT",
                instId="BTC-USDT",
                baseCcy="BTC",
                quoteCcy="USDT",
                state="live",
                instCategory="1",
                ruleType="normal",
                tradeQuoteCcyList=["USDT"],
                expTime="",
                upcChg=[],
                lotSz="0.00000001",
                tickSz="0.1",
                minSz="0.00001",
                maxLmtSz="9999999999",
                maxLmtAmt="20000000",
                maxMktSz="1000000",
            )
        )
    )


@pytest.fixture
def bitfinex() -> dict[str, Any]:
    async def load() -> dict[str, Any]:
        sdk = ccxt.bitfinex()
        sdk.number = str

        async def pairs(params: dict[str, str]) -> list[Any]:
            assert params == {"config": "pub:info:pair"}
            data = [1552298737974, None, None, "0.00004", "2000.0"] + [None] * 7
            return [[["BTCUST", data]]]

        sdk.publicGetConfConfig = pairs
        try:
            raw = await sdk.fetch_markets({"config": "pub:info:pair"})
            return dict(raw[0], exchange_listed=True, security_listed=False)
        finally:
            await sdk.close()

    return asyncio.run(load())


def row(venue: str, raw: dict[str, Any], *, paper: bool = True, at: int = 1000) -> dict[str, Any]:
    result = market_row(venue, "paper", raw, 4 if venue == "okx" else 3, at, set(), paper=paper)
    assert result is not None
    market, observation = result
    assert not market["product_verified"] and not observation.product_verified
    assert observation.costs.minimum is None or "paper_min_cost_assumption" not in market
    return market


def test_base_only_in_both_modes_without_product_approval(
    okx: dict[str, Any], bitfinex: dict[str, Any]
) -> None:
    for venue, raw in (("okx", okx), ("bitfinex", bitfinex)):
        assert raw["limits"]["cost"]["min"] is None
        measured = row(venue, raw, paper=False)
        assert measured["eligible"] and measured["missing_limits"] == ["min_cost"]
        assert "paper_min_cost_assumption" not in measured
        paper = row(venue, raw)
        assert paper == measured and paper["rules"]["min_cost"] == "0"
        assert paper["minimum_size_source"] == (
            "okx_spot_minSz" if venue == "okx" else "bitfinex_pair_min_order_size"
        )
        assert raw["limits"]["cost"]["min"] is None


def test_okx_exact_sizing_and_separate_dynamic_bands(okx: dict[str, Any]) -> None:
    paper = row("okx", okx)
    assert paper["reference_kind"] == "okx_spot_limits"
    assert "paper_max_cost_assumption" not in paper
    assert paper["max_cost_usd"] == "20000000"
    rules = Rules(paper["rules"])
    assert rules.amount_tick == number("1e-8") and rules.price_tick == number("0.1")
    assert rules.minimum(number("100000")) == number("0.00001")
    assert rules.max_amount == 9999999999 and rules.max_cost == 1000000
    assert rules.fits(number("100000"), number("10"))
    assert not rules.fits(number("100000"), number("10.00000001"))
    assert not rules.fits(number("100000.01"), number("1"))
    okx["info"]["maxLmtAmt"] = "10000.00000000000000001"
    market = row("okx", okx)
    assert market["max_cost_usd"] == "10000.00000000000000001"
    assert Rules(market["rules"]).max_cost == 1000000
    okx["limits"]["cost"]["max"] = "1234"
    assert Rules(row("okx", okx)["rules"]).max_cost == 1234


def test_stricter_unified_minimum_survives(okx: dict[str, Any], bitfinex: dict[str, Any]) -> None:
    for venue, raw in (("okx", okx), ("bitfinex", bitfinex)):
        raw["limits"]["cost"]["min"] = "8.51"
        market = row(venue, raw)
        rules = Rules(market["rules"])
        assert rules.min_cost == number("8.51")
        assert rules.minimum(number("100000")) == number("0.00008510")
        measured = row(venue, raw, paper=False)
        assert measured["rules"] == market["rules"]
        assert "paper_min_cost_assumption" not in measured


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("instId", "ETH-USDT"),
        ("instType", "MARGIN"),
        ("instCategory", "3"),
        ("instCategory", "4"),
        ("ruleType", "pre_market"),
        ("state", "post_only"),
        ("expTime", "1799308800000"),
        ("baseCcy", "ETH"),
        ("quoteCcy", "USD"),
        ("tradeQuoteCcyList", ["USDC"]),
        ("tradeQuoteCcyList", "USDT"),
        ("tickSz", "0.01"),
        ("lotSz", "0.0000001"),
        ("minSz", "0.001"),
        ("minSz", 0.00001),
        ("minLmtAmt", "5"),
        ("maxLmtSz", "9"),
        ("maxLmtAmt", "1/2"),
        ("maxLmtAmt", "0"),
        ("maxLmtAmt", True),
        ("upcChg", None),
        ("upcChg", [{"param": "tickSz"}]),
        ("upcChg", [{"param": "minSz"}]),
        ("upcChg", [{"param": "unknown"}]),
    ],
)
def test_okx_native_veto(okx: dict[str, Any], field: str, bad: object) -> None:
    okx["info"][field] = bad
    assert not row("okx", okx)["eligible"]


@pytest.mark.parametrize("base", ["PAXG", "XAUT"])
def test_okx_only_reviewed_gold_spot_pairs(okx: dict[str, Any], base: str) -> None:
    sdk = ccxt.okx()
    sdk.number = str
    info = dict(
        okx["info"],
        instId=base + "-USDT",
        baseCcy=base,
        instCategory="4",
        lever="10",  # Margin availability does not imply a leveraged token.
        minSz="0.001",
        lotSz="0.000001",
        tickSz="0.1",
    )
    market = sdk.parse_market(info)
    admitted = row("okx", market)
    assert admitted["eligible"] and admitted["symbol"] == f"{base}/USDT"
    assert not admitted["product_verified"] and admitted["reference_kind"] == "okx_spot_limits"
    assert Rules(admitted["rules"]).minimum(number("4500")) == number("0.001")
    for field, bad in (
        ("instCategory", "3"),
        ("instCategory", "1"),
        ("state", "preopen"),
        ("ruleType", "pre_market"),
        ("expTime", "1799308800000"),
        ("instType", "MARGIN"),
    ):
        assert not row("okx", dict(market, info=dict(info, **{field: bad})))["eligible"]
    assert not row("okx", dict(market, base="OTHER", symbol="OTHER/USDT"))["eligible"]
    assert not row("okx", dict(okx, base=base, symbol=f"{base}/USDT"))["eligible"]
    assert market_row("okx", "paper", dict(market, leveraged=True), 4, 1000, set()) is None
    other = sdk.parse_market(dict(info, instId="GOLD-USDT", baseCcy="GOLD"))
    assert not row("okx", other)["eligible"]


CHANGE = 1_798_683_720_000


def change(key: str, value: Any, at: int = CHANGE) -> dict[str, Any]:
    return dict(param=key, newValue=value, effTime=str(at))


def test_okx_earliest_limit_rule_change_is_atomic_and_never_applied_early(
    okx: dict[str, Any],
) -> None:
    original = row("okx", okx)
    okx["info"]["upcChg"] = [
        change("tickSz", "0.001", CHANGE + 1),
        change("minSz", "0.0000200"),
        change("maxMktSz", "1000", CHANGE - 10),
        change("tickSz", "0.0001000"),
    ]
    before = row("okx", okx, at=CHANGE - 100)
    assert before["rules"] == original["rules"]
    assert before["rules_change_ms"] == CHANGE
    assert before["rules_change"] == {"minSz": "0.00002", "tickSz": "0.0001"}
    okx["info"]["upcChg"] = [change("tickSz", "0.0001")]
    assert row("okx", okx, at=CHANGE - 1)["rules_change"] == {"tickSz": "0.0001"}
    for at in (CHANGE, CHANGE + 1):
        expired = row("okx", okx, at=at)
        assert not expired["eligible"] and expired["rules"] is None
    okx["info"]["upcChg"] = [change("maxMktSz", "1000")]
    assert row("okx", okx) == original


@pytest.mark.parametrize(
    "bad",
    [
        change("lotSz", "1"),
        change("tickSz", 1),
        change("minSz", True),
        change("tickSz", "0"),
        change("minSz", "10000000000"),
        change("minSz", "-1"),
        change("maxMktSz", "NaN"),
        dict(change("minSz", "1"), effTime=CHANGE),
        dict(change("tickSz", "1"), effTime="1798683720"),
        dict(change("tickSz", "1"), effTime="179868372000x"),
        dict(change("tickSz", "1"), unsupported="1"),
        change("tickSz", "0.001"),
        change("tickSz", "0.002"),
    ],
)
def test_okx_bad_future_rule_invalidates_the_whole_schedule(
    okx: dict[str, Any], bad: dict[str, Any]
) -> None:
    okx["info"]["upcChg"] = [change("tickSz", "0.001"), bad]
    assert not row("okx", okx, at=CHANGE - 1)["eligible"]


def test_bitfinex_significant_price_and_8_decimal_floor(bitfinex: dict[str, Any]) -> None:
    rules = Rules(row("bitfinex", bitfinex)["rules"])
    assert rules.minimum(number("100000")) == number("0.00004")
    assert rules.round(number("12345.6")) == 12345
    assert rules.round(number("0.000123459")) == number("0.00012345")
    assert rules.fits(number("0.001"), number("2000"))
    assert not rules.fits(number("0.001"), number("2000.00000001"))
    assert not rules.fits(number("0.001"), number("1.000000001"))


@pytest.mark.parametrize("listed", [None, False, 1, "true"])
def test_bitfinex_requires_exchange_membership(bitfinex: dict[str, Any], listed: object) -> None:
    bitfinex["exchange_listed"] = listed
    assert not row("bitfinex", bitfinex)["eligible"]


@pytest.mark.parametrize("security", [None, True, 0, "false"])
def test_bitfinex_requires_security_screen(bitfinex: dict[str, Any], security: object) -> None:
    bitfinex["security_listed"] = security
    bitfinex["limits"]["cost"]["min"] = "5"
    assert not row("bitfinex", bitfinex, paper=False)["eligible"]


@pytest.mark.parametrize("margin", [False, True])
def test_bitfinex_margin_support_is_independent_of_exchange_size(
    bitfinex: dict[str, Any], margin: bool
) -> None:
    # V1 symbols_details lists both margin-enabled and cash-only exchange pairs.
    bitfinex["margin"] = margin
    if margin:
        bitfinex["info"][8:10] = ["0.1", "0.05"]
    market = row("bitfinex", bitfinex)
    assert market["eligible"] and market["rules"]["min_amount"] == "0.00004"
    assert market["rules"]["max_amount"] == "2000.0"
    assert row("bitfinex", bitfinex, paper=False) == market


@pytest.mark.parametrize(("index", "bad"), [(3, "0"), (3, "1"), (4, "2001"), (4, "0"), (5, 1)])
def test_bitfinex_rejects_conflicting_pair_rules(
    bitfinex: dict[str, Any], index: int, bad: object
) -> None:
    bitfinex["info"][index] = bad
    assert not row("bitfinex", bitfinex)["eligible"]


@pytest.mark.parametrize("key", ["price", "amount"])
def test_bitfinex_rejects_changed_precision(bitfinex: dict[str, Any], key: str) -> None:
    bitfinex["precision"][key] += 1
    assert not row("bitfinex", bitfinex)["eligible"]


def test_missing_metadata_cannot_become_paper_rules(
    okx: dict[str, Any], bitfinex: dict[str, Any]
) -> None:
    for venue, raw in (("okx", okx), ("bitfinex", bitfinex)):
        raw["limits"]["cost"]["min"] = "5"
        del raw["info"]
        assert not row(venue, raw)["eligible"]
        raw["info"] = [None, None, None]
        assert not row(venue, raw)["eligible"]


def test_omitted_maxima_leave_other_guards_intact(
    okx: dict[str, Any], bitfinex: dict[str, Any]
) -> None:
    del okx["info"]["maxLmtSz"], okx["info"]["maxLmtAmt"], okx["info"]["maxMktSz"]
    bitfinex["info"][4] = None
    for venue, raw in (("okx", okx), ("bitfinex", bitfinex)):
        assert Rules(row(venue, raw)["rules"]).max_amount > 0
        del raw["limits"]["amount"]["max"], raw["limits"]["cost"]
        measured = row(venue, raw, paper=False)
        assert measured["eligible"] and "max_amount" not in measured["rules"]
        assert "max_cost" not in measured["rules"] and "max_cost_usd" not in measured
        if venue == "okx":
            assert measured["reference_kind"] == "okx_spot_limits"
        raw["limits"]["amount"]["min"] = None
        assert not row(venue, raw)["eligible"]


def test_native_cap_survives_missing_unified_ceiling(okx: dict[str, Any]) -> None:
    del okx["limits"]["amount"]["max"]
    okx["info"]["maxLmtSz"] = "0.5"
    rules = Rules(row("okx", okx)["rules"])
    assert rules.fits(number("100"), number("0.5"))
    assert not rules.fits(number("100"), number("0.50000001"))


def test_scoped_stricter_mock_adds_no_paper_minimum(okx: dict[str, Any]) -> None:
    proof = dict(
        venue="okx",
        symbol="BTC/USDT",
        raw_id="BTC-USDT",
        observed_ms=1000,
        invented=True,
        min_amount="0.00002",
        min_cost="4.5",
    )
    result = market_row("okx", "paper", okx, 4, 1000, set(), proof, paper=True)
    assert result is not None
    market = result[0]
    assert market["invented_rule_evidence"] and "paper_min_cost_assumption" not in market
    assert market["rules"]["min_cost"] == "4.5" and market["rules"]["min_amount"] == "0.00002"
    assert not market["product_verified"]


def test_bitfinex_literal_native_id_binding(bitfinex: dict[str, Any]) -> None:
    bitfinex.update(baseId="AAVE", id="tAAVE:UST", base="AAVE", symbol="AAVE/USDT")
    assert row("bitfinex", bitfinex)["eligible"]
    bitfinex["id"] = "tAAVEUST"
    assert not row("bitfinex", bitfinex)["eligible"]
