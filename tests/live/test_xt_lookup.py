"""Read-only XT client-ID recovery with invented inputs and intercepted transport."""

import asyncio
from typing import Any

import pytest

from grid.exchange.models import ReadError
from grid.exchange.spot import CCXTSpotTransport
from tests.live.test_private_spot import COMMAND, XT_CID, Interceptor
from tests.live.test_xt_orders import MID, partial, xt_order, xt_reply

type Row = dict[str, Any]
ATTEMPT = dict(COMMAND, venue="xt", raw_id=MID, client_id=XT_CID)
QUERY = f"clientOrderId={XT_CID}&media=CCXT"


def test_xt_client_lookup_matches_pinned_signer_without_signing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        stub = Interceptor(monkeypatch, xt_reply(xt_order(ip="192.0.2.1")))
        t = CCXTSpotTransport("xt", "invented")
        try:
            client = t._client
            client.set_markets([dict(client.market(ATTEMPT["symbol"]), id=MID)])
            # Exercise CCXT's real URL builder, replacing the signing primitive.
            # The stub never has credentials, generates no signature and sends nothing.
            client.apiKey = client.secret = ""
            client.check_required_credentials = lambda: True
            inputs: list[str] = []

            def capture(message: bytes, key: bytes, *args: Any) -> str:
                assert key == b""
                inputs.append(message.decode().split("#GET#/v4/order#")[1])
                return "stub"

            client.hmac = capture
            sdk_sign = type(client).sign
            original = sdk_sign(
                client, "order", ["private", "spot"], "GET", {"clientOrderId": XT_CID}
            )
            # 4.5.91 appends media to the signing input after encoding the URL.
            assert original["url"].endswith(f"?clientOrderId={XT_CID}")
            assert inputs == [QUERY]

            def sign(path: str, api: list[str], method: str, params: Row) -> Row:
                stub.frames.append(dict(path=path, api=api, method=method, params=params))
                request = sdk_sign(client, path, api, method, params)
                assert request["url"] == f"https://sapi.xt.com/v4/order?{QUERY}"
                assert request["body"] is None and request["method"] == "GET"
                return dict(request)

            client.sign = sign
            row = await t.lookup_xt_placement(ATTEMPT)
            assert inputs == [QUERY, QUERY]
            assert stub.sent == ["/v4/order"] and not stub.replies
            assert stub.frames == [
                dict(
                    path="order",
                    api=["private", "spot"],
                    method="GET",
                    params=dict(clientOrderId=XT_CID, media="CCXT"),
                )
            ]
            assert row["clientOrderId"] == XT_CID and row["id"] == "100001"
            assert "ip" not in row["info"]
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "change",
    [
        dict(method="POST"),
        dict(url=f"https://sapi.xt.com/v4/order/123?{QUERY}"),
        dict(url=f"https://sapi.xt.com/v4/order?{QUERY}&orderId=123"),
        dict(body="{}"),
    ],
)
def test_xt_client_lookup_rejects_changed_request_before_send(
    monkeypatch: pytest.MonkeyPatch, change: Row
) -> None:
    async def run() -> None:
        stub = Interceptor(monkeypatch, xt_reply(xt_order()))
        t = CCXTSpotTransport("xt", "invented")
        try:
            client = t._client
            client.set_markets([dict(client.market(ATTEMPT["symbol"]), id=MID)])
            fake = client.sign
            client.sign = lambda *args: dict(fake(*args), **change)
            with pytest.raises(PermissionError):
                await t.lookup_xt_placement(ATTEMPT)
            assert len(stub.frames) == 1 and not stub.sent
        finally:
            await t.close()

    asyncio.run(run())


def test_xt_client_lookup_keeps_terminal_fill_evidence() -> None:
    async def run() -> None:
        t = CCXTSpotTransport("xt", "invented", mock_responses=[xt_reply(partial())])
        try:
            row = await t.lookup_xt_placement(ATTEMPT)
            assert row["status"] == "canceled"
            assert row["filled"] == row["remaining"] == "0.5" and row["cost"] == "49"
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "reply",
    [
        dict(rc=1, mc="ORDER_005", result=None),
        xt_reply(None),
        xt_reply([xt_order()]),
        xt_reply(xt_order(clientOrderId=None)),
        xt_reply(xt_order(clientOrderId="g" + "3" * 21)),
        xt_reply(xt_order(symbol="ETH_USDT")),
        xt_reply(xt_order(timeInForce="IOC")),
        xt_reply(xt_order(side="SELL")),
        xt_reply(xt_order(price="101", origQuoteQty="101")),
        xt_reply(xt_order(origQty="2", origQuoteQty="200", leavingQty="2")),
    ],
)
def test_unproven_xt_lookup_never_retries_or_places(reply: Row) -> None:
    async def run() -> None:
        t = CCXTSpotTransport("xt", "invented", mock_responses=[reply, xt_reply(xt_order())])
        try:
            with pytest.raises((ValueError, ReadError)):
                await t.lookup_xt_placement(ATTEMPT)
            assert t._replies and len(t._replies) == 1
            assert t._sdk.recorder.frame and t._sdk.recorder.frame["method"] == "GET"
        finally:
            await t.close()

    asyncio.run(run())


def test_xt_lookup_refuses_invalid_scope_before_request() -> None:
    async def run() -> None:
        t = CCXTSpotTransport("xt", "invented", mock_responses=[xt_reply(xt_order())])
        try:
            for change in (
                dict(account="other"),
                dict(venue="other"),
                dict(kind="Cancel"),
                dict(order_type="market"),
                dict(external_id="100001"),
                dict(client_id="g" + "X" * 22),
                dict(client_id="g" + "X" * 20 + "&"),
            ):
                with pytest.raises(ValueError):
                    await t.lookup_xt_placement(dict(ATTEMPT, **change))
            assert t._sdk.recorder.frame is None and t._replies
        finally:
            await t.close()

    asyncio.run(run())
