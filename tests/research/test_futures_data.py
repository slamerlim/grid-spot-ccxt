from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
import pytest_socket

from grid.exchange.ccxt_transport import WireReply
from scripts import futures_data as futures


@pytest.fixture(autouse=True)
def unix_event_loop_only() -> None:
    pytest_socket.enable_socket()
    pytest_socket.disable_socket(allow_unix_socket=True)


class FakeWire:
    def __init__(self, replies: list[WireReply | Exception]) -> None:
        self.replies = replies
        self.calls = 0
        self.closed = False

    async def get(self, url: str, limits: futures.ProbeLimits) -> WireReply:
        self.calls += 1
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize(
    ("venue", "url", "kind"),
    [
        ("okx", "https://www.okx.com/api/v5/public/instruments?instType=SWAP", "catalogue"),
        (
            "htx",
            "https://api.hbdm.com/linear-swap-api/v1/swap_contract_info?business_type=swap",
            "catalogue",
        ),
        ("gate", "https://api.gateio.ws/api/v4/futures/usdt/contracts", "catalogue"),
        ("xt", "https://fapi.xt.com/future/market/v1/public/symbol/list", "catalogue"),
        (
            "bingx",
            "https://open-api.bingx.com/openApi/swap/v2/quote/contracts?timestamp=1794787200000",
            "catalogue",
        ),
        ("kucoin", "https://api-futures.kucoin.com/api/v1/contracts/active", "catalogue"),
        ("bitfinex", "https://api-pub.bitfinex.com/v2/conf/pub:info:pair:futures", "catalogue"),
        (
            "bitfinex",
            "https://api-pub.bitfinex.com/v2/status/deriv?keys=tBTCF0:USTF0",
            "funding_quote",
        ),
    ],
)
def test_only_declared_public_routes(venue: str, url: str, kind: str) -> None:
    assert futures.check_endpoint(venue, url) == kind


@pytest.mark.parametrize(
    "url",
    [
        "https://www.okx.com/api/v5/account/balance",
        "http://www.okx.com/api/v5/public/instruments?instType=SWAP",
        "https://key:secret@www.okx.com/api/v5/public/instruments?instType=SWAP",
        "https://www.okx.com.evil.invalid/api/v5/public/instruments?instType=SWAP",
        "https://www.okx.com/api/v5/public/instruments?instType=SWAP&instType=SWAP",
        "https://www.okx.com/api/v5/public/instruments?instType=SWAP&signature=abc",
        "https://www.okx.com/api/v5/public/instruments?instType=SWAP#fragment",
        "https://www.okx.com/api/v5/public/instruments?instType=FUTURES",
    ],
)
def test_rejects_account_auth_host_and_query_expansion(url: str) -> None:
    with pytest.raises(futures.ProbeError):
        futures.check_endpoint("okx", url)


def test_rejects_methods_headers_and_large_sample_window() -> None:
    url = "https://www.okx.com/api/v5/public/instruments?instType=SWAP"
    for kwargs in ({"method": "POST"}, {"headers": {"Authorization": "invented"}}, {"body": "{}"}):
        with pytest.raises(futures.ProbeError):
            futures.check_endpoint("okx", url, **kwargs)
    with pytest.raises(futures.ProbeError):
        futures.check_endpoint(
            "kucoin",
            "https://api-futures.kucoin.com/api/v1/kline/query?symbol=XBTUSDTM&granularity=60&from=100000&to=99999999",
        )


def test_transport_retains_exact_numeric_bytes_and_does_not_follow_http_failure(
    tmp_path: Path,
) -> None:
    raw = b'{"price":1.0000000000000000001,"count":7}'
    wire = FakeWire([WireReply(200, raw), WireReply(302, b"redirect")])
    probe = futures.Probe(tmp_path, futures.ProbeLimits(), wire)

    async def exercise() -> None:
        url = "https://api.gateio.ws/api/v4/futures/usdt/contracts"
        response = await probe.fetch("gate", url)
        assert response == {"price": "1.0000000000000000001", "count": 7}
        assert (tmp_path / "response-001-gate.bin").read_bytes() == raw
        assert probe.events[0]["sha256"] == hashlib.sha256(raw).hexdigest()
        with pytest.raises(futures.ProbeError, match="HTTP_302"):
            await probe.fetch("gate", url)
        with pytest.raises(futures.ProbeError, match="VENUE_PROBE_STOPPED"):
            await probe.fetch("gate", url)

    asyncio.run(exercise())
    assert wire.calls == 2
    assert probe.events[1]["http_status"] == 302


def test_failure_consumes_request_and_conservative_byte_allowance(tmp_path: Path) -> None:
    wire = FakeWire([TimeoutError("do not persist private exception text")])
    limits = futures.ProbeLimits(requests=1, response_bytes=1024, total_bytes=1024)
    probe = futures.Probe(tmp_path, limits, wire)

    async def exercise() -> None:
        with pytest.raises(TimeoutError):
            await probe.fetch("gate", "https://api.gateio.ws/api/v4/futures/usdt/contracts")
        with pytest.raises(futures.ProbeError, match="PROBE_BUDGET_EXHAUSTED"):
            await probe.fetch("kucoin", "https://api-futures.kucoin.com/api/v1/contracts/active")

    asyncio.run(exercise())
    assert wire.calls == 1
    assert probe.byte_allowance_consumed == 1024
    assert probe.events[0]["reason"] == "TIMEOUT"
    assert "private exception" not in json.dumps(probe.events)


def test_sample_keeps_completed_candles_and_funding_is_not_settlement() -> None:
    rows = [[60_000, "10", "12", "9", "11", "1"], [120_000, "11", "13", "10", "12", "1"]]
    candles = futures.summarize_sample("execution_candles", rows, 150_000)
    assert candles["data"] == rows[:1]
    assert candles["last_ms"] == 60_000
    funding = futures.summarize_sample(
        "funding_quote", {"fundingRate": "-0.0001", "markPrice": "10"}, 150_000
    )
    assert funding["mark_observed"] is True
    assert funding["index_observed"] is False
    assert funding["settled_history_verified"] is False
    with pytest.raises(futures.ProbeError, match="INVALID_CANDLE_SAMPLE"):
        futures.summarize_sample("execution_candles", [rows[0], rows[0]], 150_000)


def test_catalogue_match_never_grants_replay_or_live_admission() -> None:
    market: dict[str, Any] = {
        "id": "BTC-USDT-SWAP",
        "symbol": "BTC/USDT:USDT",
        "base": "BTC",
        "quote": "USDT",
        "settle": "USDT",
        "swap": True,
        "linear": True,
        "active": True,
        "contractSize": "0.01",
    }
    item = futures.normalized_market(market, "okx")
    assert item["catalogue_match"] is True
    assert item["replay_admitted"] is item["live_admitted"] is False
    assert "HISTORICAL_RISK_TIER_VERSIONS_NOT_VERIFIED" in item["blockers"]
    market["contractSize"] = "NaN"
    market["active"] = None
    item = futures.normalized_market(market, "bitfinex")
    assert "CONTRACT_SIZE_UNKNOWN" in item["blockers"]
    assert "CONTRACT_INACTIVE_OR_UNKNOWN" in item["blockers"]
    assert "DERIVATIVE_COLLATERAL_MAPPING_NOT_VERIFIED" in item["blockers"]


def test_roster_requires_frozen_asset_count_and_usdt(tmp_path: Path) -> None:
    path = tmp_path / "roster.json"
    path.write_text(json.dumps({"sources": [{"symbol": "BTC/USDT"}, {"symbol": "ETH/USDT"}]}))
    assets, checksum = futures.read_roster(path, expected_assets=2)
    assert assets == ["BTC", "ETH"]
    assert checksum == hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(futures.ProbeError, match="ACCEPTED_ASSET_COUNT_MISMATCH"):
        futures.read_roster(path)
    path.write_text(json.dumps({"sources": [{"symbol": "牛来/USDT"}]}))
    assert futures.read_roster(path, expected_assets=1)[0] == ["牛来"]
    path.write_text(json.dumps({"sources": [{"symbol": "BTC/USDC"}]}))
    with pytest.raises(futures.ProbeError, match="ROSTER_REQUIRES_USDT_SPOT_SYMBOLS"):
        futures.read_roster(path, expected_assets=1)


def test_inventory_preserves_all_unknown_rows_on_catalogue_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Client:
        has: dict[str, Any] = {}

        def __init__(self) -> None:
            self.fetch: Any = None

        async def close(self) -> None:
            pass

    async def unavailable(client: Any, venue: str) -> list[dict[str, Any]]:
        raise futures.ProbeError("INVENTED_UNAVAILABLE")

    monkeypatch.setattr(futures, "fetch_catalogue", unavailable)
    roster = tmp_path / "roster.json"
    roster.write_text(json.dumps({"sources": [{"symbol": "BTC/USDT"}, {"symbol": "ETH/USDT"}]}))
    wire = FakeWire([])
    result = asyncio.run(
        futures.collect_inventory(
            tmp_path / "output",
            roster,
            wire=wire,
            client_factory=lambda _: Client(),
            expected_assets=2,
        )
    )
    assert len(result["venues"]) == 7
    assert result["requests_attempted"] == 0
    assert wire.closed
    for record in result["venues"].values():
        assert record["status"] == "NOT_VERIFIED"
        assert set(record["assets"]) == {"BTC", "ETH"}
        assert all(
            row["status"] == "UNKNOWN_CATALOGUE_UNAVAILABLE" for row in record["assets"].values()
        )
    assert (tmp_path / "output" / "inventory.json").is_file()
    with pytest.raises(FileExistsError):
        asyncio.run(
            futures.collect_inventory(
                tmp_path / "output",
                roster,
                wire=wire,
                client_factory=lambda _: Client(),
                expected_assets=2,
            )
        )


def test_all_pinned_public_clients_construct_without_network() -> None:
    async def exercise() -> None:
        for venue in futures.VENUES:
            client = futures.make_client(venue)
            try:
                assert not client.apiKey
                assert not client.secret
                if venue == "htx":
                    assert client.urls["hostnames"]["contract"] == "api.hbdm.com"
            finally:
                await client.close()

    asyncio.run(exercise())


def test_gate_decimal_header_and_kucoin_one_minute_units() -> None:
    gate = "https://api.gateio.ws/api/v4/futures/usdt/contracts"
    assert futures.check_endpoint("gate", gate, headers={"X-Gate-Size-Decimal": "1"}) == "catalogue"
    with pytest.raises(futures.ProbeError, match="PUBLIC_HEADERS_REFUSED"):
        futures.check_endpoint("gate", gate, headers={"X-Gate-Size-Decimal": "0"})
    kucoin = (
        "https://api-futures.kucoin.com/api/v1/kline/query?symbol=XBTUSDTM"
        "&granularity=1&from=1797364380000&to=1797364500000"
    )
    assert futures.check_endpoint("kucoin", kucoin) == "execution_candles"
    with pytest.raises(futures.ProbeError):
        futures.check_endpoint("kucoin", kucoin.replace("granularity=1", "granularity=60"))
