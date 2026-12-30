"""BingX LIMIT size follows the research notional rule and exact CCXT spot facts."""

from pathlib import Path
from typing import Any

import ccxt.pro as ccxt  # type: ignore[import-untyped]
import pytest

from grid.live.config import Rules, number
from grid.live.feed import market_row


@pytest.fixture
def market() -> dict[str, Any]:
    sdk = ccxt.bingx()
    sdk.number = str
    info = dict(
        symbol="BTC-USDT",
        status=1,
        apiStateBuy=True,
        apiStateSell=True,
        stepSize="0.000001",
        tickSize="0.01",
        minNotional="0.5",
        maxNotional="7588825.16352942",
        minQty="0.0001826",
        maxQty="18.2663756",
        maxMarketNotional=-1,
    )
    return dict(sdk.parse_market(info))


def row(market: dict[str, Any]) -> dict[str, Any]:
    result = market_row("bingx", "paper", market, 4, 1000, set())
    assert result is not None
    assert not result[0]["product_verified"]
    return result[0]


def test_spot_limits_ignore_deprecated_quantities_and_market_cap(market: dict[str, Any]) -> None:
    assert market["limits"]["amount"] == {"min": None, "max": None}
    paper = row(market)
    assert paper["eligible"]
    rules = Rules(paper["rules"])
    assert rules.max_cost == number("7588825.16352942")
    assert rules.minimum(number("100000")) == number("0.000005")
    assert rules.minimum(number("90000")) == number("0.000006")
    assert rules.fits(number("100000"), number("70"))
    assert not rules.fits(number("100000"), number("76"))
    for key in ("minQty", "maxQty", "maxMarketNotional"):
        del market["info"][key]
    assert row(market)["rules"] == paper["rules"]


def test_preserves_independent_unified_amount_bounds(market: dict[str, Any]) -> None:
    market["limits"]["amount"].update(min="0.0001826", max="2")
    rules = Rules(row(market)["rules"])
    assert rules.minimum(number("100000")) == number("0.000183")
    assert not rules.fits(number("100000"), number("3"))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("apiStateBuy", False),
        ("apiStateSell", False),
        ("apiStateBuy", 1),
        ("status", True),
        ("status", 0),
        ("symbol", "ETH-USDT"),
        ("stepSize", "0.00001"),
        ("tickSize", "1"),
        ("minNotional", "1"),
        ("minNotional", 0.5),
        ("maxNotional", "7588825.16352943"),
        ("maxNotional", "0"),
    ],
)
def test_rejects_incomplete_or_conflicting_metadata(
    market: dict[str, Any], field: str, value: object
) -> None:
    market["info"][field] = value
    paper = row(market)
    assert not paper["eligible"] and paper["rules"] is None


@pytest.mark.parametrize(
    "changes",
    [
        {"timeOnline": 1001},
        {"timeOnline": 900, "offTime": 900},
        {"timeOnline": 0, "offTime": 999},
        {"offTime": 2000},
        {"maintainTime": 2000},
        {"timeOnline": True},
        {"offTime": "0"},
    ],
)
def test_conflicting_or_pending_status_is_held(
    market: dict[str, Any], changes: dict[str, Any]
) -> None:
    market["info"].update(changes)
    assert not row(market)["eligible"]


def test_later_listing_supersedes_old_suspension(market: dict[str, Any]) -> None:
    market["info"].update(timeOnline=900, offTime=800, maintainTime=800)
    assert row(market)["eligible"]
    market["baseId"] = "OTHER"
    assert not row(market)["eligible"]


def test_amount_increment_does_not_replace_notional_and_caps_are_optional(
    market: dict[str, Any],
) -> None:
    del market["info"]["maxNotional"]
    assert Rules(row(market)["rules"]).max_cost == number("7588825.16352942")
    del market["limits"]["cost"]["max"]
    result = row(market)
    assert result["missing_limits"] == ["min_amount"] and result["eligible"]
    assert "max_cost" not in result["rules"]
    assert Rules(result["rules"]).minimum(number("40000")) == number("0.000013")
    market["info"]["maxNotional"] = "2"
    assert Rules(row(market)["rules"]).max_cost == 2
    del market["info"]["minNotional"], market["limits"]["cost"]["min"]
    assert not row(market)["eligible"]


def test_public_window_checks_do_not_inherit_pre_stop_history(market: dict[str, Any]) -> None:
    import asyncio

    from grid.exchange.market_stream import PublicMarketStream
    from grid.exchange.models import Failure, ReadError
    from grid.live import listings

    async def run() -> None:
        at = 1_800_000_000_000
        stop = at - 86_400_000
        market["info"].update(timeOnline=0, offTime=stop, maintainTime=0)
        rows = {"BTC/USDT": market}
        for base in ("ETH", "LTC"):
            rows[base + "/USDT"] = dict(
                market,
                id=base + "-USDT",
                base=base,
                baseId=base,
                symbol=base + "/USDT",
                info=dict(market["info"], symbol=base + "-USDT"),
            )
        cat = listings.shape_catalogue("bingx", "paper", set(), rows, 4, at)
        assert set(cat.epoch_starts.values()) == {stop}
        assert len(cat.pending) == 3
        stream = PublicMarketStream("bingx", cat.observations, clock=lambda: at)
        calls = []

        async def activity(symbol: str, before_ms: int) -> int:
            calls.append(symbol)
            assert before_ms == at
            if symbol == "LTC/USDT":
                raise ReadError(Failure.UNAVAILABLE)
            return at - 450 * 60_000

        try:
            stream.activity_minute = activity  # type: ignore[method-assign]
            rows["ETH/USDT"]["id"] = "BTC-USDT"
            await listings.resolve_windows(cat, stream)
        finally:
            await stream.close()
        assert not cat.pending and set(calls) == {"BTC/USDT", "LTC/USDT"}
        assert not any(m["product_verified"] for m in cat.markets.values())
        assert [m["symbol"] for m in cat.markets.values() if m["eligible"]] == ["BTC/USDT"]
        assert cat.markets["bingx:BTC/USDT"]["window_activity_ms"] == at - 450 * 60_000
        for changes, stamp in (
            ({"offTime": at - 1}, at),
            ({"offTime": at + 1}, at),
            ({"maintainTime": at + 1}, at),
            ({"apiStateSell": False}, at),
            ({"timeOnline": stop}, at),
            ({}, at - 1000 * 60_000),
            ({}, at + 60_000),
            ({}, at - 1),
        ):
            altered = dict(market, info={**market["info"], **changes})
            parsed = market_row(
                "bingx", "paper", altered, 4, at, set(), paper=True, activity_ms=stamp
            )
            assert parsed is not None and not parsed[0]["eligible"]

    asyncio.run(run())


def test_p12_holds_missing_evidence_and_does_not_reuse_prior_history(
    market: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from grid.exchange.market_stream import PublicMarketStream
    from grid.live.runtime import HOUR
    from tests.live.test_supervision import facts, service, settings
    from tests.native.test_runtime import NOW

    async def run() -> None:
        cfg = settings(tmp_path, ("bingx",))
        worker = await service(tmp_path, cfg)
        market["info"].update(timeOnline=0, offTime=HOUR + 1, maintainTime=0)
        packet = dict(
            venue="bingx",
            complete=True,
            markets=[market],
            observed_ms=NOW,
            precision_mode=4,
            verified_spot_ids=["BTC-USDT"],
        )
        key = "bingx:BTC/USDT"
        close = NOW

        async def activity(source: PublicMarketStream, symbol: str, before_ms: int) -> int | None:
            assert symbol == "BTC/USDT" and before_ms == NOW
            return close or None

        monkeypatch.setattr(PublicMarketStream, "activity_minute", activity)
        monkeypatch.setattr(worker, "_subscribe", lambda *args: None)
        try:
            assert not await worker.catalogue(packet)
            worker.stream_proxies = ()
            assert await worker.catalogue(packet) == {key}
            await worker.owner.call(facts(cfg, asset="BTC")[1])

            async def status() -> dict[str, Any]:
                state: dict[str, Any] = await worker.owner.call({"type": "status"})
                return dict(state["markets"][0])

            assert (await status())["history_hours"] == 1
            close = 0
            assert not await worker.catalogue(packet)
            held = await status()
            assert not held["retired"] and not held["eligible"]
            close = NOW - 60_000
            assert await worker.catalogue(packet) == {key}
            assert (await status())["window_activity_ms"] == close
            market["info"]["offTime"] += 1
            assert not await worker.catalogue(packet)
            assert (await status())["retired"]
        finally:
            await worker.close()

    asyncio.run(run())
