from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from typing import Any

import pytest

from grid.exchange.ccxt_transport import WireReply
from grid.native.connection import Budget, PublicBoundary, PublicClient, market_observation
from tests.exchange.test_ccxt import FakeWire, payloads


class Wire:
    def __init__(self, body: bytes = b'{"result": "ok"}', status: int = 200) -> None:
        self.body, self.status, self.calls = body, status, 0

    async def get(self, url: str, limits: Any) -> WireReply:
        self.calls += 1
        assert url.startswith("https://")
        return WireReply(self.status, self.body)

    async def close(self) -> None:
        pass


@pytest.mark.parametrize("venue", ["okx", "htx", "gate", "xt", "bingx", "kucoin", "bitfinex"])
def test_official_clients_refuse_private_requests_before_transport(venue: str) -> None:
    async def scenario() -> None:
        records: list[dict[str, Any]] = []

        async def audit(row: dict[str, Any]) -> None:
            records.append(row)

        wire = Wire()
        client = PublicClient(venue, audit, Budget(requests=1), wire=wire)
        try:
            assert client.client.number is str and not client.client.apiKey
            with pytest.raises(PublicBoundary, match="before signing"):
                await client.client.request("orders", "private", "POST", {})
            assert wire.calls == 0
            with pytest.raises(PublicBoundary):
                await client._fetch("https://unrelated.example/public")
            assert wire.calls == 0
            host = sorted(client._hosts)[0]
            client.client.handle_errors = lambda *args: None
            assert await client._fetch(f"https://{host}/public") == {"result": "ok"}
            with pytest.raises(PublicBoundary, match="budget"):
                await client._fetch(f"https://{host}/public")
            assert wire.calls == 1 and len(records) == 1 and records[0]["status"] == 200
            assert "sha256" in records[0]
            level = client.client.parse_order_book_bid_ask(
                ["100000000000000000000.0001", "0.000000000000001"]
            )
            assert level[:2] == [
                Decimal("100000000000000000000.0001"),
                Decimal("0.000000000000001"),
            ]
        finally:
            await client.close()

    asyncio.run(scenario())


def test_rate_limit_halts_without_sdk_retry() -> None:
    async def scenario() -> None:
        records: list[dict[str, Any]] = []

        async def audit(row: dict[str, Any]) -> None:
            records.append(row)

        wire = Wire(status=429)
        client = PublicClient("okx", audit, wire=wire)
        try:
            with pytest.raises(PublicBoundary):
                await client._fetch("https://www.okx.com/api/v5/public/instruments")
            with pytest.raises(PublicBoundary):
                await client._fetch("https://www.okx.com/api/v5/public/instruments")
            assert wire.calls == 1 and records[0]["failed"] and records[0]["status"] == 429
        finally:
            await client.close()

    asyncio.run(scenario())


def test_unified_market_rules_and_unknown_minimum() -> None:
    raw = {
        "id": "A-USDT",
        "symbol": "A/USDT",
        "base": "A",
        "quote": "USDT",
        "baseId": "A",
        "quoteId": "USDT",
        "spot": True,
        "type": "spot",
        "contract": False,
        "active": True,
        "precision": {"price": "0.01", "amount": "0.0001"},
        "limits": {"amount": {"min": "0.001"}, "cost": {"min": "5"}},
    }
    row = market_observation("okx", "fake", raw, 4, 1000)
    assert row is not None and row["rules"]["amount_tick"] == "0.0001"
    assert row["product_verified"] is False
    raw["limits"] = {"amount": {"min": "0.001"}, "cost": {}}
    row = market_observation("okx", "fake", raw, 4, 1000)
    assert row is not None and not row["eligible"] and row["rules"] is None
    raw["quote"] = "USD"
    assert market_observation("okx", "fake", raw, 4, 1000) is None


@pytest.mark.parametrize("venue", ["okx", "htx", "gate", "xt", "bingx", "kucoin", "bitfinex"])
def test_sdk_catalogue_and_book_use_the_bounded_native_transport(venue: str) -> None:
    async def scenario() -> None:
        first, second = payloads(venue)
        if venue == "gate":
            first = [first]
        wire = FakeWire([WireReply(200, json.dumps(row).encode()) for row in (first, second)])
        records: list[dict[str, Any]] = []

        async def audit(row: dict[str, Any]) -> None:
            records.append(row)

        client = PublicClient(venue, audit, Budget(requests=2), wire=wire)
        try:
            markets = await client.markets()
            assert "BTC/USDT" in markets
            client.last_request = 0
            book = await client.book("BTC/USDT")
            assert book["bids"][0][0] == Decimal("100.123456789012345678901")
            assert book["asks"][0][0] == Decimal("101.1")
            assert len(wire.urls) == len(records) == 2
            assert all(row["status"] == 200 for row in records)
        finally:
            await client.close()

    asyncio.run(scenario())
