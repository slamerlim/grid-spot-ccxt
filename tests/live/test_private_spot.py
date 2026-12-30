"""Pinned CCXT private methods. No credentials, real signatures or IP sockets."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from urllib.parse import parse_qsl, urlencode

import aiohttp
import ccxt.pro as ccxt  # type: ignore[import-untyped]
import pytest

from grid.exchange import account_auth, spot
from grid.exchange.models import Failure, ReadError
from grid.exchange.order_audit import BINGX_OCO_PATH, HTX_PENDING_PATH, market
from grid.exchange.spot import AccountRead, CCXTSpotTransport, HistoryRead
from tests.live.test_live_connections import CID, fill, ok
from tests.live.test_spot_snapshot import BTC, MID, balance, order

type Row = dict[str, Any]
XT_CID = "g" + "2" * 21
COMMAND = dict(
    kind="PlaceLimit",
    client_id=CID,
    account="invented",
    venue="okx",
    order_type="limit",
    symbol=BTC,
    raw_id=MID,
    side="buy",
    amount="1",
    price="100",
)
CANCEL = dict(COMMAND, kind="Cancel", external_id="100001")
ACK = dict(ordId="100001", clOrdId=CID, sCode="0", sMsg="")
OKX_PENDING_QUERY = (
    "conditional,oco",
    "trigger",
    "move_order_stop",
    "iceberg",
    "twap",
    "smart_iceberg",
)
GATE_PENDING_QUERIES = {
    "price_orders": dict(account="normal", limit="1", offset="0", status="open"),
    "pov_orders": dict(limit="1", page="1", status="open"),
}
PENDING_REQUESTS = {
    "okx": len(OKX_PENDING_QUERY),
    "gate": len(GATE_PENDING_QUERIES),
    "htx": 1,
    "kucoin": 2,
    "bingx": 1,
}
BINGX_OCO_EMPTY = dict(code=0, msg="", data={})


def kucoin_empty_pending() -> dict[str, Any]:
    return dict(
        code="200000",
        data=dict(currentPage=1, pageSize=1, totalNum=0, totalPage=0, items=[]),
    )


async def _invent_pending_reply(
    transport: CCXTSpotTransport, request: Callable[[], Awaitable[None]], reply: Any
) -> None:
    replies = transport._replies
    if replies is None:
        await request()
        return
    replies.appendleft(reply)
    try:
        await request()
        assert not replies or replies[0] is not reply
    finally:
        if replies and replies[0] is reply:
            replies.popleft()


def provide_okx_algo_inventory(monkeypatch: pytest.MonkeyPatch) -> None:
    """Supply a separate empty inventory to finite ordinary account fixtures."""
    pending = CCXTSpotTransport._okx_pending

    async def check(transport: CCXTSpotTransport, kind: str) -> None:
        assert transport.venue == "okx" and kind in OKX_PENDING_QUERY
        await _invent_pending_reply(transport, lambda: pending(transport, kind), ok([]))

    monkeypatch.setattr(CCXTSpotTransport, "_okx_pending", check)


def provide_gate_price_inventory(monkeypatch: pytest.MonkeyPatch) -> None:
    pending = CCXTSpotTransport._gate_pending

    async def check(transport: CCXTSpotTransport, kind: str) -> None:
        assert transport.venue == "gate" and kind in GATE_PENDING_QUERIES
        await _invent_pending_reply(transport, lambda: pending(transport, kind), [])

    monkeypatch.setattr(CCXTSpotTransport, "_gate_pending", check)


def provide_htx_conditional_inventory(monkeypatch: pytest.MonkeyPatch) -> None:
    pending = CCXTSpotTransport._htx_pending

    async def check(transport: CCXTSpotTransport) -> None:
        assert transport.venue == "htx"
        await _invent_pending_reply(transport, lambda: pending(transport), dict(code=200, data=[]))

    monkeypatch.setattr(CCXTSpotTransport, "_htx_pending", check)


def provide_kucoin_conditional_inventory(monkeypatch: pytest.MonkeyPatch) -> None:
    pending = CCXTSpotTransport._kucoin_pending

    async def check(transport: CCXTSpotTransport, kind: str) -> None:
        assert transport.venue == "kucoin" and kind in ("stop-order", "oco/orders")
        await _invent_pending_reply(
            transport, lambda: pending(transport, kind), kucoin_empty_pending()
        )

    monkeypatch.setattr(CCXTSpotTransport, "_kucoin_pending", check)


def provide_bingx_oco_inventory(monkeypatch: pytest.MonkeyPatch) -> None:
    pending = CCXTSpotTransport._bingx_pending

    async def check(transport: CCXTSpotTransport) -> None:
        assert transport.venue == "bingx"
        await _invent_pending_reply(transport, lambda: pending(transport), BINGX_OCO_EMPTY)

    monkeypatch.setattr(CCXTSpotTransport, "_bingx_pending", check)


class Response:
    def __init__(self, reply: Any) -> None:
        self.status = 200
        self.headers = {"Retry-After": "120"}
        self.content = self
        self.body = reply if isinstance(reply, bytes) else json.dumps(reply).encode()

    async def __aenter__(self) -> Response:
        return self

    async def __aexit__(self, *args: Any) -> None:
        pass

    async def iter_chunked(self, chunk: int) -> AsyncIterator[bytes]:
        for i in range(0, len(self.body), chunk):
            yield self.body[i : i + chunk]


class Interceptor:
    """Stub both sides of the signing boundary, leaving real SDK parsing in place."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *replies: Any) -> None:
        self.replies = [Response(reply) for reply in replies]
        self.frames: list[Row] = []
        self.sent: list[str] = []
        self.http_sessions: set[aiohttp.ClientSession] = set()
        self.host: str | None = None
        self.okx_pending: dict[str, Any] | None = None
        self.gate_pending: list[Any] | None = None
        self.htx_pending: Row | None = None
        self.kucoin_pending: dict[str, Any] | None = None
        self.bingx_pending: Row | None = None

        async def send(session: Any, method: str, url: Any, **kwargs: Any) -> Response:
            assert session.trust_env is session._retry_connection is False
            token = any(url.path == route[2] for route in account_auth._TOKENS.values())
            assert session.connector.force_close is token
            if not token:
                assert session.connector.limit == 1
                self.http_sessions.add(session)
            assert isinstance(session.cookie_jar, aiohttp.DummyCookieJar)
            assert kwargs["ssl"] is True and kwargs["allow_redirects"] is False
            assert not kwargs.get("proxy") and url.scheme == "https"
            assert method == self.frames[-1]["method"]
            self.sent.append(url.path)
            if self.okx_pending is not None and url.path == "/api/v5/trade/orders-algo-pending":
                assert method == "GET"
                assert dict(url.query) == dict(
                    instType="SPOT", limit="1", ordType=url.query["ordType"]
                )
                return Response(self.okx_pending[url.query["ordType"]])
            path = self.frames[-1]["path"]
            if self.gate_pending is not None and path in GATE_PENDING_QUERIES:
                assert method == "GET" and url.path == f"/api/v4/spot/{path}"
                assert dict(url.query) == GATE_PENDING_QUERIES[path]
                return Response(self.gate_pending)
            if self.htx_pending is not None and path == HTX_PENDING_PATH:
                assert method == "GET" and url.path == "/" + HTX_PENDING_PATH
                assert dict(url.query) == dict(accountId="87654", limit="1")
                return Response(self.htx_pending)
            if self.kucoin_pending is not None and path in ("stop-order", "oco/orders"):
                version = "v3" if path == "oco/orders" else "v1"
                assert method == "GET" and url.path == f"/api/{version}/{path}"
                assert dict(url.query) == dict(currentPage="1", pageSize="1")
                return Response(self.kucoin_pending[path])
            if self.bingx_pending is not None and path == BINGX_OCO_PATH:
                assert method == "GET" and url.path == f"/openApi/spot/v1/{BINGX_OCO_PATH}"
                assert dict(url.query) == dict(
                    pageIndex="1", pageSize="1", timestamp="1234567890", signature="fixture"
                )
                return Response(self.bingx_pending)
            return self.replies.pop(0)

        monkeypatch.setattr(aiohttp.ClientSession, "_request", send)
        monkeypatch.setattr(spot, "_bind_account", self.bind)
        monkeypatch.setenv("HTTPS_PROXY", "http://must-never-use.invalid")

    def bind(self, venue: str, account: str, client: Any) -> None:
        assert account == "invented" and client.id == venue
        assert not client.apiKey and not client.secret
        row = dict(
            market(venue),
            symbol=BTC,
            id=MID,
            base="BTC",
            baseId="BTC",
            quote="USDT",
            quoteId="USDT",
        )
        client.set_markets([row])
        client.accounts = [dict(id="87654", type="spot", info={})]

        def sign(path: str, api: list[str], method: str, params: Row) -> Row:
            self.frames.append(dict(path=path, api=api, method=method, params=params))
            host, prefix = spot._PRIVATE_BASE[venue]
            if venue == "kucoin" and path == "oco/orders":
                prefix = f"/api/{params['version']}/"
            url = f"https://{self.host or host}{prefix}{client.implode_params(path, params)}"
            if venue == "okx" and path == "trade/orders-algo-pending":
                url += "?" + client.urlencode(params)
            if venue == "gate" and path in GATE_PENDING_QUERIES and method == "GET":
                url += "?" + client.urlencode(params, True)
            if venue == "htx" and path == HTX_PENDING_PATH:
                url += "?" + client.urlencode(params, True)
            if venue == "bingx" and path in ("trade/order", "trade/cancel", BINGX_OCO_PATH):
                assert method == ("GET" if path == BINGX_OCO_PATH else "POST")
                url += "?" + urlencode(dict(params, timestamp="1234567890", signature="fixture"))
            body = client.json(params) if venue == "bitfinex" else None
            if (
                venue == "htx"
                and method == "POST"
                and path in ("v1/order/orders/place", "v1/order/orders/{order-id}/submitcancel")
            ):
                url += "?" + client.urlencode(
                    dict(
                        AccessKeyId="fixture",
                        Signature="fixture",
                        SignatureMethod="HmacSHA256",
                        SignatureVersion="2",
                        Timestamp="2026-01-01T00:00:00",
                    ),
                    True,
                )
                body = client.json(client.omit(params, client.extract_params(path)))
            if venue == "kucoin":
                if path in ("stop-order", "oco/orders") and method == "GET":
                    url += "?" + client.rawencode(client.omit(params, "version"))
                elif path == "hf/orders" and method == "POST":
                    body = client.json(params)
                elif path == "hf/orders/{orderId}" and method == "DELETE":
                    url += "?" + client.rawencode(client.omit(params, "orderId"))
            if (
                venue == "okx"
                and method == "POST"
                and path in ("trade/order", "trade/cancel-order")
            ):
                body = client.json(params)
            if venue == "gate":
                if path == "orders" and method == "POST":
                    body = client.json(params)
                elif path == "orders/{order_id}" and method == "DELETE":
                    url += "?" + client.urlencode(client.omit(params, "order_id"), True)
            if venue == "xt":
                if path == "order" and method == "POST":
                    body = client.json(dict(params, media="CCXT"))
                else:
                    query = client.omit(params, client.extract_params(path))
                    if query:
                        url += "?" + client.urlencode(client.keysort(query))
            return dict(url=url, method=method, headers={}, body=body)

        client.sign = sign


def test_unauthorized_account_does_not_sign(monkeypatch: pytest.MonkeyPatch) -> None:
    def blocked(*args: Any, **kwargs: Any) -> None:
        pytest.fail("unexpected signer or private transport")

    monkeypatch.setattr(aiohttp.ClientSession, "_request", blocked)
    for venue in spot._PRIVATE_BASE:
        monkeypatch.setattr(getattr(ccxt, venue), "sign", blocked)
        with pytest.raises(PermissionError, match="disabled"):
            CCXTSpotTransport(venue, "invented")


@pytest.mark.parametrize(
    "venue,reply",
    [
        ("okx", ok([])),
        ("htx", {"status": "ok", "data": []}),
        ("gate", []),
        ("bitfinex", []),
        ("xt", {"rc": 0, "mc": "SUCCESS", "result": {"items": []}}),
        ("bingx", {"code": 0, "msg": "", "data": {"orders": [], "fills": []}}),
        ("kucoin", {"code": "200000", "data": {"items": [], "totalPage": 0, "currentPage": 1}}),
    ],
)
def test_read_only_sdk_sessions(monkeypatch: pytest.MonkeyPatch, venue: str, reply: Any) -> None:
    async def run() -> None:
        first = dict(reply, result=[]) if venue == "xt" else reply
        stub = Interceptor(monkeypatch, first, reply, reply)
        t = CCXTSpotTransport(venue, "invented")
        try:
            for stream in ("open", "closed", "trades"):
                assert await HistoryRead(t, stream, BTC, MID).advance(1) == []
            assert len(stub.frames) == len(stub.sent) == 3 and not stub.replies
            if venue == "htx":
                assert stub.frames[0]["params"]["account-id"] == "87654"
            for command in (COMMAND, CANCEL):
                if venue == "bitfinex":
                    command = dict(command, id="123", client_id="123")
                with pytest.raises(PermissionError):
                    await t.execute(dict(command, venue=venue))
            assert len(stub.frames) == len(stub.sent) == 3
        finally:
            await t.close()
        assert len(stub.http_sessions) == 1 and all(s.closed for s in stub.http_sessions)

    asyncio.run(run())


@pytest.mark.parametrize("changed", [True, False])
def test_reconnect_brackets_pages_without_claiming_completeness(
    monkeypatch: pytest.MonkeyPatch, changed: bool
) -> None:
    async def run() -> None:
        end = balance()
        if changed:
            end["data"][0]["details"][0].update(eq="101", availBal="98")
        stub = Interceptor(monkeypatch, balance(), ok([order(1)]), ok([]), ok([]), ok([]), end)
        t = CCXTSpotTransport("okx", "invented")
        try:
            read = AccountRead(t, {BTC: MID}, revision=lambda: 5)
            assert await read.advance(5) is None
            assert stub.frames[2]["params"]["after"] == "1"
            if changed:
                with pytest.raises(ValueError, match="account changed"):
                    await read.advance(1)
            else:
                result = await read.advance(1)
                assert result and not result["complete"] and result["source"] == "private_rest"
                assert result["open"][0]["id"] == "1"
            assert read.requests == len(stub.sent) == 6 and not stub.replies
        finally:
            await t.close()

    asyncio.run(run())


def test_single_attempt_scoped_limit_and_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        stub = Interceptor(monkeypatch, ok([ACK]), ok([ACK]), ok([order(1)]))
        approved: list[Row] = []

        def allow(venue: str, account: str, command: Row) -> None:
            assert (venue, account) == ("okx", "invented")
            assert len(approved) == len(stub.frames)
            approved.append(command)

        monkeypatch.setattr(spot, "_authorize_order", allow)
        t = CCXTSpotTransport("okx", "invented")
        try:
            with pytest.raises(PermissionError):
                await t.execute(dict(COMMAND, raw_id="wrong"))
            assert (await t.execute(COMMAND))["id"] == ACK["ordId"]
            assert (await t.execute(CANCEL))["id"] == ACK["ordId"]
            assert (await t.order(BTC, MID, "1"))["id"] == "1"
            assert approved == [COMMAND, CANCEL]
            assert [f["method"] for f in stub.frames] == ["POST", "POST", "GET"]
            assert stub.sent == [
                "/api/v5/trade/order",
                "/api/v5/trade/cancel-order",
                "/api/v5/trade/order",
            ]
        finally:
            await t.close()
        assert len(stub.http_sessions) == 1 and all(s.closed for s in stub.http_sessions)

    asyncio.run(run())


@pytest.mark.parametrize("venue", ["okx", "gate"])
@pytest.mark.parametrize("command", [COMMAND, CANCEL])
@pytest.mark.parametrize("fault", ["missing", "scope", "extra_carrier"])
def test_signed_mutation_preserves_preflight_terms(
    monkeypatch: pytest.MonkeyPatch, venue: str, command: Row, fault: str
) -> None:
    async def run() -> None:
        cancel = command["kind"] == "Cancel"
        reply = ok([ACK]) if venue == "okx" else gate_order()
        if venue == "gate" and cancel:
            reply = dict(reply, status="cancelled")
        stub = Interceptor(monkeypatch, reply, reply)
        monkeypatch.setattr(spot, "_authorize_order", lambda *args: None)
        t = CCXTSpotTransport(venue, "invented")
        try:
            intent = dict(command, venue=venue)
            assert (await t.execute(intent))["id"] == "100001"
            sign = t._client.sign

            def changed(path: str, api: list[str], method: str, params: Row) -> Row:
                request: Row = sign(path, api, method, params)
                if venue == "gate" and cancel:
                    if fault == "extra_carrier":
                        request["body"] = "{}"
                    else:
                        url = request["url"].partition("?")[0]
                        if fault == "scope":
                            query = dict(account="unified", currency_pair=params["currency_pair"])
                            url += "?" + t._client.urlencode(query, True)
                        request["url"] = url
                elif fault == "extra_carrier":
                    request["url"] += "?unexpected=1"
                elif fault == "missing":
                    request["body"] = None
                else:
                    field = "instId" if venue == "okx" else "account"
                    value = "OTHER-USDT" if venue == "okx" else "unified"
                    request["body"] = t._client.json(dict(params, **{field: value}))
                return request

            monkeypatch.setattr(t._client, "sign", changed)
            with pytest.raises(PermissionError):
                await t.execute(intent)
            assert len(stub.frames) == 2 and len(stub.sent) == len(stub.replies) == 1
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("venue", ["htx", "kucoin", "bingx", "bitfinex"])
@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("fault", ["missing", "scope", "extra_carrier"])
def test_signed_mutation_preserves_venue_carrier(
    monkeypatch: pytest.MonkeyPatch, venue: str, cancel: bool, fault: str
) -> None:
    async def run() -> None:
        replies: tuple[Any, ...]
        if venue in ("htx", "kucoin"):
            intent = dict(CANCEL if cancel else COMMAND, venue=venue)
            if not cancel:
                replies = placement_replies(venue)
            elif venue == "htx":
                replies = (dict(status="ok", data="100001"),)
            else:
                replies = (dict(code="200000", data=dict(orderId="100001")),)
        else:
            intent = exact_command(venue, "buy")
            if cancel:
                intent.update(kind="Cancel", external_id="100001")
            if venue == "bitfinex":
                replies = (bitfinex_notification("buy", cancel),)
            else:
                replies = (bingx_spot("buy", status="CANCELED" if cancel else "PENDING"),)
        stub = Interceptor(monkeypatch, *replies, *replies)
        monkeypatch.setattr(spot, "_authorize_order", lambda *args: None)
        t = CCXTSpotTransport(venue, "invented")
        try:
            assert (await t.execute(intent))["id"] == "100001"
            sign = t._client.sign

            def changed(path: str, api: list[str], method: str, params: Row) -> Row:
                request: Row = sign(path, api, method, params)
                query_carrier = venue == "bingx" or (venue == "kucoin" and cancel)
                if query_carrier:
                    if fault == "extra_carrier":
                        request["body"] = "{}"
                    else:
                        url, _, query = request["url"].partition("?")
                        fields = dict(parse_qsl(query))
                        if fault == "scope":
                            fields["symbol"] = "OTHER-USDT"
                        else:
                            fields.pop("symbol")
                        request["url"] = url + ("?" + urlencode(fields) if fields else "")
                elif fault == "extra_carrier":
                    request["url"] += ("&" if venue == "htx" else "?") + "unexpected=1"
                elif fault == "missing":
                    request["body"] = None
                else:
                    fields = json.loads(request["body"])
                    field = {"htx": "account-id", "kucoin": "symbol"}.get(venue, "id")
                    fields[field] = "OTHER-USDT" if venue == "kucoin" else 100002
                    request["body"] = t._client.json(fields)
                return request

            monkeypatch.setattr(t._client, "sign", changed)
            with pytest.raises(PermissionError):
                await t.execute(intent)
            assert len(stub.frames) == len(replies) + 1
            assert len(stub.sent) == len(stub.replies) == len(replies)
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("command", [COMMAND, CANCEL])
def test_send_check_follows_throttle_and_precedes_signing(
    monkeypatch: pytest.MonkeyPatch, command: Row
) -> None:
    async def run() -> None:
        stub = Interceptor(monkeypatch, ok([ACK]))
        monkeypatch.setattr(spot, "_authorize_order", lambda *args: None)
        t = CCXTSpotTransport("okx", "invented")
        events = []

        async def pace(cost: Any) -> None:
            await asyncio.sleep(0)
            events.append("paced")

        async def revoked() -> bool:
            assert t._preflight()["method"] == "POST"
            events.append("checked")
            return False

        t._client.throttle = pace
        try:
            with pytest.raises(spot.SendRevoked):
                await t.execute(command, send_check=revoked)
            assert events == ["paced", "checked"]
            assert not stub.frames and not stub.sent and len(stub.replies) == 1
        finally:
            await t.close()

    asyncio.run(run())


def test_mock_sent_cannot_run_on_bound_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        stub = Interceptor(monkeypatch, ok([ACK]))
        t = CCXTSpotTransport("okx", "invented")

        async def sent() -> None:
            pytest.fail("unexpected mock delivery")

        try:
            with pytest.raises(ValueError, match="mock session"):
                t._enable_mock_orders()
            with pytest.raises(PermissionError, match="mock delivery"):
                await t.execute(COMMAND, mock_sent=sent)
            assert t._sdk.recorder.frame is None and not stub.frames and not stub.sent
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("command", [COMMAND, CANCEL])
def test_mock_mutation_consumes_one_reply_before_delivery_even_if_malformed(command: Row) -> None:
    async def run() -> None:
        t = CCXTSpotTransport("okx", "invented", mock_responses=[ok([])])
        events = []

        async def check() -> bool:
            events.append("check")
            return len(events) > 1

        async def sent() -> None:
            assert not t._replies
            events.append("sent")

        try:
            with pytest.raises(spot.SendRevoked):
                await t.execute(command, send_check=check, mock_sent=sent)
            assert events == ["check"] and t._replies and len(t._replies) == 1
            with pytest.raises(ValueError):
                await t.execute(command, send_check=check, mock_sent=sent)
            assert events == ["check", "check", "sent"] and not t._replies
        finally:
            await t.close()

    asyncio.run(run())


def test_mutation_hooks_exclude_confirmation_and_other_reads() -> None:
    async def run() -> None:
        ack = bingx_spot("buy")
        del ack["data"]["clientOrderId"]
        t = CCXTSpotTransport(
            "bingx", "invented", mock_responses=[ack, bingx_spot("buy"), bingx_spot("buy")]
        )
        events = []

        async def check() -> bool:
            events.append("check")
            return True

        async def sent() -> None:
            events.append("sent")

        try:
            row = await t.execute(exact_command("bingx", "buy"), send_check=check, mock_sent=sent)
            assert row["clientOrderId"] == CID
            assert (await t.order(BTC, MID, "100001"))["clientOrderId"] == CID
            assert events == ["check", "sent"] and not t._replies
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("where", ["check", "sent", "http"])
def test_only_explicit_negative_check_can_prove_no_send(
    monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    async def run() -> None:
        stub = Interceptor(monkeypatch)
        monkeypatch.setattr(spot, "_authorize_order", lambda *args: None)
        attempted = []

        async def check() -> bool:
            if where == "check":
                raise spot.SendRevoked("sensitive")
            return True

        async def failed(*args: Any, **kwargs: Any) -> None:
            attempted.append(True)
            raise spot.SendRevoked("sensitive")

        monkeypatch.setattr(aiohttp.ClientSession, "_request", failed)
        t = CCXTSpotTransport(
            "okx", "invented", mock_responses=None if where == "http" else [ok([ACK])]
        )
        try:
            with pytest.raises(ValueError, match="private spot request or response refused"):
                await t.execute(
                    COMMAND, send_check=check, mock_sent=failed if where == "sent" else None
                )
            assert len(attempted) == int(where != "check")
            assert len(stub.frames) == int(where == "http")
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "failure", ["redirect", "rate", "oversize", "duplicate", "host", "proxy", "scope", "signer"]
)
def test_no_retries_redirects_proxy_or_account_leak(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    async def run() -> None:
        stub = Interceptor(monkeypatch, balance())
        response = stub.replies[0]
        t = CCXTSpotTransport("okx", "invented")
        try:
            if failure == "redirect":
                response.status = 307
                response.headers["Location"] = "https://elsewhere.invalid"
            elif failure == "rate":
                response.status = 429
            elif failure == "oversize":
                response.body = b" " * (spot._MAX_RESPONSE + 1)
            elif failure == "duplicate":
                response.body = b'{"code":"0","code":"0","data":[]}'
            elif failure == "host":
                stub.host = "attacker.invalid"
            elif failure == "proxy":

                async def taint(cost: float) -> None:
                    t._client.proxyUrl = "http://elsewhere.invalid"

                t._client.throttle = taint
            elif failure == "scope":
                t.account = "different"
            elif failure == "signer":

                def refused(*args: Any) -> None:
                    raise PermissionError("sensitive account information")

                t._client.sign = refused
            with pytest.raises((ReadError, PermissionError)) as exc:
                await t.balances()
            assert "sensitive" not in str(exc.value)
            if failure == "rate":
                with pytest.raises(ReadError) as retry:
                    await t.balances()
                assert retry.value.failure == Failure.RATE_LIMIT
            if failure in ("scope", "proxy", "signer", "host"):
                assert not stub.sent and len(stub.frames) == int(failure == "host")
            else:
                assert len(stub.frames) == len(stub.sent) == 1
        finally:
            await t.close()

    asyncio.run(run())


def test_okx_balance_envelope_vetoes_sdk_overwrites() -> None:
    async def run() -> None:
        row = balance()["data"][0]["details"][0]
        details = [row]
        cases = [
            ok([dict(details=[dict(row, eq="0"), row])]),
            ok([dict(details=details), dict(details=[dict(row, ccy="ETH")])]),
            ok([dict(details=[dict(row, liab="4.25")])]),
            ok([dict(details=[dict(row, availEq=row["availBal"], frozenBal="123456")])]),
            ok([dict(details=[dict(row, cashBal="99")])]),
            ok([dict(details=details, borrowFroz="1")]),
            dict(data=[dict(details=details)]),
        ]
        t = CCXTSpotTransport("okx", "invented", mock_responses=cases)
        try:
            for _ in cases:
                with pytest.raises((ValueError, ReadError)):
                    await t.balances()
            assert not t._replies
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("command", [COMMAND, CANCEL])
def test_okx_ambiguous_acks_never_bind(command: Row) -> None:
    async def run() -> None:
        cases = [
            ok([ACK, dict(ACK, ordId="111111", clOrdId="foreign")]),
            ok([dict(ACK, tdMode="cross")]),
            ok([dict(ACK, instType="SWAP")]),
            ok([dict(ACK, reduceOnly=True)]),
            ok([dict(ACK, sCode="50101")]),
            ok([dict(ACK, ordType="market")]),
            ok([dict(ACK, algoId="999888")]),
            ok([dict(ACK, ordId="999888", algoId=CANCEL["external_id"])]),
            ok([dict(ACK, attachAlgoOrds=[dict(tpTriggerPx="108", tpOrdPx="108")])]),
            ok([dict(ACK, clOrdId="foreign")]),
            ok([dict(ACK, sz="0.75")]),
            ok([dict(ACK, px="100.00000000000000001")]),
            dict(data=[ACK]),
        ]
        t = CCXTSpotTransport("okx", "invented", mock_responses=cases)
        try:
            for _ in cases:
                with pytest.raises((ValueError, ReadError)):
                    await t.execute(command)
            assert not t._replies
        finally:
            await t.close()

    asyncio.run(run())


def test_okx_limit_cannot_carry_native_exits_or_an_algo_identity() -> None:
    async def run() -> None:
        plain = dict(
            order(1),
            algoId="",
            algoClOrdId="",
            attachAlgoClOrdId="",
            attachAlgoOrds=[],
            linkedAlgoOrd={"algoId": ""},
            isTpLimit="false",
            slTriggerPx="",
            slOrdPx="",
            tpTriggerPx="",
            tpOrdPx="",
        )
        cases = [
            dict(plain, attachAlgoOrds=[dict(tpTriggerPx="108", tpOrdPx="108")]),
            dict(plain, linkedAlgoOrd={"algoId": "999"}),
            dict(plain, attachAlgoClOrdId="child"),
            dict(plain, slTriggerPx="90", slOrdPx="-1"),
            dict(plain, isTpLimit="true"),
            dict(plain, algoId="1"),
        ]
        t = CCXTSpotTransport(
            "okx",
            "invented",
            mock_responses=[ok([r]) for r in (*cases, plain, dict(fill(1), algoId="99"), plain)],
        )
        try:
            for _ in cases:
                with pytest.raises(ValueError):
                    await t.page("open", BTC, MID)
            (row,) = await t.page("open", BTC, MID)
            assert row["id"] == "1"
            with pytest.raises(ValueError):
                await t.page("trades", BTC, MID)
            assert (await t.order(BTC, MID, "1"))["id"] == "1"
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "venue,reply",
    [
        ("okx", balance()),
        (
            "htx",
            dict(
                status="ok",
                data=dict(
                    id=87654,
                    type="spot",
                    list=[
                        dict(currency="usdt", type="trade", balance="97"),
                        dict(currency="usdt", type="frozen", balance="3"),
                    ],
                ),
            ),
        ),
        ("gate", [dict(currency="USDT", available="97", locked="3")]),
        ("bitfinex", [["exchange", "UST", "100", "0", "97"]]),
        (
            "xt",
            dict(
                rc=0,
                mc="SUCCESS",
                result=dict(
                    assets=[
                        dict(
                            currency="usdt",
                            availableAmount="97",
                            frozenAmount="3",
                            totalAmount="100",
                        )
                    ]
                ),
            ),
        ),
        ("bingx", dict(code=0, data=dict(balances=[dict(asset="USDT", free="97", locked="3")]))),
        (
            "kucoin",
            dict(
                code="200000",
                data=[
                    dict(type="trade", currency="USDT", balance="100", available="97", holds="3")
                ],
            ),
        ),
    ],
)
def test_seven_balance_contracts_and_duplicate_currency(
    monkeypatch: pytest.MonkeyPatch, venue: str, reply: Any
) -> None:
    async def run() -> None:
        bad = json.loads(json.dumps(reply))
        rows = bad
        while isinstance(rows, dict):
            key = next(
                k for k in ("data", "result", "details", "assets", "list", "balances") if k in rows
            )
            rows = rows[key]
        if venue == "okx":
            rows = rows[0]["details"]
        rows.append(rows[0])
        stub = Interceptor(monkeypatch, reply, bad)
        t = CCXTSpotTransport(venue, "invented")
        try:
            assert await t.balances() == {"USDT": dict(free="97", used="3", total="100")}
            with pytest.raises((ValueError, ReadError)):
                await t.balances()
            assert len(stub.frames) == len(stub.sent) == 2
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("venue", "bad"),
    [
        ("bitfinex", {}),
        ("bitfinex", dict(id="0", client_id="0")),
        ("bitfinex", dict(id="12", client_id="13")),
        ("bitfinex", dict(id=str(1 << 44), client_id=str(1 << 44))),
        ("bingx", dict(price="100.000000001")),
        ("bingx", dict(amount="1.000000001")),
    ],
)
def test_unverified_placement_never_reaches_signer(
    monkeypatch: pytest.MonkeyPatch, venue: str, bad: Row
) -> None:
    async def run() -> None:
        stub = Interceptor(monkeypatch)
        monkeypatch.setattr(spot, "_authorize_order", lambda *args: None)
        t = CCXTSpotTransport(venue, "invented")
        try:
            with pytest.raises(ValueError):
                await t.execute(dict(COMMAND, venue=venue, **bad))
            assert not stub.frames
        finally:
            await t.close()

    asyncio.run(run())


def placement_replies(venue: str, side: str = "buy", *, account: str = "87654") -> tuple[Row, Row]:
    if venue == "htx":
        detail = {
            "id": 100001,
            "account-id": int(account),
            "source": "spot-api",
            "client-order-id": CID,
            "symbol": MID,
            "type": side + "-limit",
            "amount": "1",
            "price": "100",
            "field-amount": "0",
            "field-cash-amount": "0",
            "state": "submitted",
        }
        return dict(status="ok", data="100001"), dict(status="ok", data=detail)
    if venue == "xt":
        ack = dict(rc=0, mc="SUCCESS", ma=[], result=dict(orderId="100001"))
        detail = dict(
            orderId="100001",
            symbol=MID,
            clientOrderId=XT_CID,
            type="LIMIT",
            timeInForce="GTC",
            side=side.upper(),
            origQty="1",
            price="100",
            executedQty="0",
            leavingQty="1",
            closed=False,
            state="NEW",
            time=1000,
            updatedTime=1000,
        )
        return ack, dict(ack, result=detail)
    assert venue == "kucoin"
    detail = dict(
        id="100001",
        symbol=MID,
        clientOid=CID,
        type="limit",
        tradeType="TRADE",
        side=side,
        size="1",
        price="100",
        active=True,
        cancelExist=False,
        dealSize="0",
        dealFunds="0",
    )
    return dict(code="200000", data=dict(orderId="100001")), dict(code="200000", data=detail)


@pytest.mark.parametrize("venue", ["htx", "xt", "kucoin"])
def test_mock_order_packet_lost_before_lookup_leaves_next_command_intact(venue: str) -> None:
    async def run() -> None:
        t = CCXTSpotTransport(venue, "invented", mock_responses=[])
        queue = t._replies
        client = XT_CID if venue == "xt" else CID
        first = dict(COMMAND, venue=venue, id="1", client_id=client)
        second = dict(first, id="2", client_id=client[:-1] + "9")
        deliveries = []

        async def sent() -> None:
            deliveries.append(True)
            if len(deliveries) == 1:
                raise TimeoutError("accepted with lost response")

        async def revoke() -> bool:
            return False

        try:
            t._enable_mock_orders()
            t.stage_mock_order("1", list(placement_replies(venue, account="101")))
            ack, detail = placement_replies(venue, account="101")
            if venue == "xt":
                ack["result"]["orderId"] = "100002"
                detail["result"].update(orderId="100002", clientOrderId=second["client_id"])
            elif venue == "htx":
                ack["data"] = "100002"
                detail["data"].update({"id": 100002, "client-order-id": second["client_id"]})
            else:
                ack["data"]["orderId"] = "100002"
                detail["data"].update(id="100002", clientOid=second["client_id"])
            t.stage_mock_order("2", [ack, detail])
            detail.clear()
            with pytest.raises(spot.SendRevoked):
                await t.execute(first, send_check=revoke, mock_sent=sent)
            assert not deliveries and not queue and t._mock_orders and len(t._mock_orders) == 2
            with pytest.raises(ValueError, match="private spot request or response refused"):
                await t.execute(first, mock_sent=sent)
            assert not queue and set(t._mock_orders) == {"2"}
            row = await t.execute(second, mock_sent=sent)
            assert (row["id"], row["clientOrderId"]) == ("100002", second["client_id"])
            assert len(deliveries) == 2 and not t._mock_orders
            assert t._replies is queue and not queue
        finally:
            await t.close()

    asyncio.run(run())


def test_mock_order_packets_require_a_dedicated_bounded_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        monkeypatch.setattr(spot, "MAX_ORDERS", 2)
        reply = ok([ACK])
        t = CCXTSpotTransport("okx", "invented", mock_responses=[reply])
        delivered = []

        async def sent() -> None:
            delivered.append(True)

        try:
            with pytest.raises(ValueError):
                t._enable_mock_orders()
            with pytest.raises(ValueError):
                t.stage_mock_order("1", [reply])
            assert t._replies and t._replies.popleft() == reply
            async with t._lock:
                with pytest.raises(ValueError):
                    t._enable_mock_orders()
            t._enable_mock_orders()
            with pytest.raises(ValueError):
                t._enable_mock_orders()
            for values in ([], [reply] * 3):
                with pytest.raises(ValueError):
                    t.stage_mock_order("1", values)
            t.stage_mock_order("1", [reply, reply])
            with pytest.raises(ValueError):
                t.stage_mock_order("1", [reply])
            t.stage_mock_order("2", [reply])
            with pytest.raises(ValueError):
                t.stage_mock_order("3", [reply])
            cmd = dict(COMMAND, id="1")
            with pytest.raises(PermissionError):
                await t.execute(cmd)
            with pytest.raises(PermissionError):
                await t.execute(dict(cmd, id="3"), mock_sent=sent)
            assert not delivered
            with pytest.raises(ValueError, match="unused mock confirmation"):
                await t.execute(cmd, mock_sent=sent)
            assert len(delivered) == 1 and not t._replies and t._mock_orders
        finally:
            await t.close()
        assert not t._mock_orders
        with pytest.raises(PermissionError):
            t.stage_mock_order("4", [reply])

    asyncio.run(run())


@pytest.mark.parametrize("venue", ["htx", "xt", "kucoin"])
@pytest.mark.parametrize("side", ["buy", "sell"])
def test_id_only_placement_requires_one_scoped_lookup(
    monkeypatch: pytest.MonkeyPatch, venue: str, side: str
) -> None:
    async def run() -> None:
        stub = Interceptor(monkeypatch, *placement_replies(venue, side))
        client = XT_CID if venue == "xt" else CID
        if venue == "xt":
            # This fixture covers the reply contract with an invented market.
            monkeypatch.setattr(CCXTSpotTransport, "_check_xt_limit", lambda self, command: None)
        monkeypatch.setattr(spot, "_authorize_order", lambda *args: None)
        t = CCXTSpotTransport(venue, "invented")
        try:
            async with asyncio.timeout(5):
                row = await t.execute(dict(COMMAND, venue=venue, side=side, client_id=client))
            assert row["id"] == "100001" and row["clientOrderId"] == client
            assert row["status"] == "open" and row["filled"] == "0"
            assert row["symbol"] == BTC and row["side"] == side and row["type"] == "limit"
            assert [frame["method"] for frame in stub.frames] == ["POST", "GET"]
            field = {"htx": "client-order-id", "xt": "clientOrderId", "kucoin": "clientOid"}[venue]
            assert stub.frames[0]["params"][field] == client
            if venue == "htx":
                assert stub.frames[0]["params"]["account-id"] == "87654"
            if venue == "kucoin":
                assert [f["path"] for f in stub.frames] == ["hf/orders", "hf/orders/{orderId}"]
                assert stub.frames[1]["params"] == {"symbol": MID, "orderId": "100001"}
            assert stub.sent[1].endswith("/100001") and not stub.replies
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("venue", ["htx", "xt", "kucoin"])
@pytest.mark.parametrize(
    "fault",
    [
        "ack",
        "ack_alias",
        "order",
        "symbol",
        "client",
        "client_alias",
        "price",
        "fill",
        "scope",
        "type",
        "margin",
        "no_amount",
        "no_fill",
    ],
)
def test_unproven_placement_keeps_identity_unknown(venue: str, fault: str) -> None:
    async def run() -> None:
        ack, lookup = placement_replies(venue, account="101")
        raw = lookup["result" if venue == "xt" else "data"]
        if fault == "ack":
            if venue == "htx":
                ack["data"] = ["100001", "222222"]
            else:
                ack["result" if venue == "xt" else "data"]["id"] = "222222"
        elif fault == "ack_alias":
            ack["clientOrderId"] = "other"
        elif fault == "client_alias":
            raw["client_order_id"] = "other"
        elif fault == "margin":
            raw["marginMode"] = "cross"
        elif fault == "no_amount":
            del raw[{"htx": "amount", "xt": "origQty", "kucoin": "size"}[venue]]
        elif fault == "no_fill":
            del raw[{"htx": "field-amount", "xt": "executedQty", "kucoin": "dealSize"}[venue]]
        elif fault == "order":
            raw["orderId" if venue == "xt" else "id"] = "222222"
        elif fault == "symbol":
            del raw["symbol"]  # SDK fallback to the requested symbol cannot prove identity.
        elif fault == "client":
            key = {"htx": "client-order-id", "xt": "clientOrderId", "kucoin": "clientOid"}[venue]
            raw[key] = None
            if venue == "xt":
                raw["clientModifyId"] = XT_CID
        elif fault == "price":
            raw["price"] = "100.000000000000000001"
        elif fault == "fill":
            raw[{"htx": "field-amount", "xt": "executedQty", "kucoin": "dealSize"}[venue]] = "2"
        elif fault == "scope":
            raw.update(
                {
                    "htx": {"account-id": 87654},
                    "xt": {"bizType": "LEVER"},
                    "kucoin": {"tradeType": "MARGIN_TRADE"},
                }[venue]
            )
        else:
            raw["type"] = "market"
        t = CCXTSpotTransport(venue, "invented", mock_responses=[ack, lookup])
        try:
            with pytest.raises((ValueError, ReadError)):
                await t.execute(
                    dict(COMMAND, venue=venue, client_id=XT_CID if venue == "xt" else CID)
                )
            assert t._replies is not None and len(t._replies) == int(fault.startswith("ack"))
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("venue", ["htx", "xt", "kucoin"])
def test_id_only_lookup_failure_never_repeats_create(
    monkeypatch: pytest.MonkeyPatch, venue: str
) -> None:
    async def run() -> None:
        stub = Interceptor(monkeypatch, *placement_replies(venue))
        if venue == "xt":
            monkeypatch.setattr(CCXTSpotTransport, "_check_xt_limit", lambda self, command: None)
        stub.replies[1].status = 429
        monkeypatch.setattr(spot, "_authorize_order", lambda *args: None)
        t = CCXTSpotTransport(venue, "invented")
        try:
            with pytest.raises(ReadError) as failed:
                await t.execute(
                    dict(COMMAND, venue=venue, client_id=XT_CID if venue == "xt" else CID)
                )
            assert failed.value.failure == Failure.RATE_LIMIT
            with pytest.raises(ReadError) as blocked:
                await t.order(BTC, MID, "100001")
            assert blocked.value.failure == Failure.RATE_LIMIT
            assert [frame["method"] for frame in stub.frames] == ["POST", "GET"]
            assert len(stub.sent) == 2
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "venue,good,bad",
    [
        ("htx", dict(status="ok", data="100001"), dict(status="ok", data="222222")),
        (
            "kucoin",
            dict(code="200000", data=dict(orderId="100001")),
            dict(code="200000", data=dict(cancelledOrderIds=["100001", "222222"])),
        ),
    ],
)
def test_cancellation_requires_exact_single_external_identity(
    monkeypatch: pytest.MonkeyPatch, venue: str, good: Row, bad: Row
) -> None:
    async def run() -> None:
        stub = Interceptor(monkeypatch, good, bad)
        monkeypatch.setattr(spot, "_authorize_order", lambda *args: None)
        t = CCXTSpotTransport(venue, "invented")
        try:
            command = dict(CANCEL, venue=venue)
            assert (await t.execute(command))["id"] == "100001"
            with pytest.raises(ValueError):
                await t.execute(command)
            assert len(stub.frames) == len(stub.sent) == 2
        finally:
            await t.close()

    asyncio.run(run())


def gate_order() -> Row:
    return dict(
        id="100001",
        text="t-" + CID,
        currency_pair=MID,
        type="limit",
        account="spot",
        side="buy",
        price="100",
        amount="1",
        left="1",
        filled_amount="0",
        filled_total="0",
        status="open",
    )


def test_gate_direct_limit_and_cancel_use_scoped_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        row = gate_order()
        stub = Interceptor(
            monkeypatch, row, dict(row, status="cancelled"), dict(row, account="unified")
        )
        monkeypatch.setattr(spot, "_authorize_order", lambda *args: None)
        t = CCXTSpotTransport("gate", "invented")
        try:
            assert (await t.execute(dict(COMMAND, venue="gate")))["clientOrderId"] == "t-" + CID
            assert (await t.execute(dict(CANCEL, venue="gate")))["id"] == "100001"
            with pytest.raises(ValueError):
                await t.execute(dict(COMMAND, venue="gate"))
            assert [frame["method"] for frame in stub.frames] == ["POST", "DELETE", "POST"]
        finally:
            await t.close()

    asyncio.run(run())


def test_gate_rejects_contradictory_acknowledgements_and_preserves_fill_race() -> None:
    async def run() -> None:
        row = gate_order()
        place, cancel = dict(COMMAND, venue="gate"), dict(CANCEL, venue="gate")
        invalid = [
            (cancel, row),
            (cancel, dict(row, finish_as="cancelled")),
            (place, dict(row, status="closed")),
            (place, dict(row, left="-1")),
            (place, dict(row, filled_amount="0.5")),
            (place, dict(row, filled_total="50")),
            (place, dict(row, finish_as=[])),
            (place, dict(row, time_in_force="ioc")),
            (place, dict(row, time_in_force="gtc", tif="fok")),
            (place, dict(row, market="OTHER_USDT")),
        ]
        filled = dict(
            row,
            time_in_force="gtc",
            status="closed",
            finish_as="filled",
            left="0",
            filled_amount="1",
            filled_total="99",
            avg_deal_price="99",
        )
        t = CCXTSpotTransport(
            "gate", "invented", mock_responses=[*(reply for _, reply in invalid), filled]
        )
        try:
            for cmd, _ in invalid:
                with pytest.raises(ValueError):
                    await t.execute(cmd)
            observed = await t.execute(cancel)
            assert observed["status"] == "closed" and observed["filled"] == "1"
            assert observed["cost"] == "99" and not t._replies
        finally:
            await t.close()

    asyncio.run(run())


def test_gate_detail_and_history_validate_native_remainder_and_status() -> None:
    async def run() -> None:
        partial = dict(gate_order(), left="0.5", filled_amount="0.5", filled_total="50")
        canceled = dict(partial, status="canceled", finish_as="cancelled")
        t = CCXTSpotTransport(
            "gate",
            "invented",
            mock_responses=[
                dict(partial, left="-0.5"),
                partial,
                [dict(canceled, status="open")],
                [canceled],
            ],
        )
        try:
            with pytest.raises(ValueError, match="unexpected Gate"):
                await t.order(BTC, MID, "100001")
            assert (await t.order(BTC, MID, "100001"))["filled"] == "0.5"
            with pytest.raises(ValueError, match="unexpected Gate"):
                await t.page("closed", BTC, MID)
            (row,) = await t.page("closed", BTC, MID)
            assert row["status"] == "canceled" and row["filled"] == "0.5" and not t._replies
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "extra",
    [
        {"iceberg": "0.2"},
        {"stop_profit": {"trigger_price": "108", "order_price": "108"}},
        {"stop_loss": {"trigger_price": "88", "order_price": "88"}},
        {"trigger": {"price": "108", "rule": ">="}},
        {"put": {"type": "limit", "side": "sell", "price": "108", "amount": "2"}},
        {"initial": {"contract": "BTC_USDT", "text": "different-client"}},
    ],
)
def test_gate_rejects_non_plain_limits_at_every_observation(extra: Row) -> None:
    async def run() -> None:
        row = dict(gate_order(), **extra)
        canceled = dict(row, status="cancelled")
        t = CCXTSpotTransport("gate", "invented", mock_responses=[row, canceled, row, [canceled]])
        try:
            with pytest.raises(ValueError, match="private spot request or response refused"):
                await t.execute(dict(COMMAND, venue="gate"))
            with pytest.raises(ValueError, match="private spot request or response refused"):
                await t.execute(dict(CANCEL, venue="gate"))
            with pytest.raises(ValueError, match="unexpected Gate"):
                await t.order(BTC, MID, "100001")
            with pytest.raises(ValueError, match="unexpected Gate"):
                await t.page("closed", BTC, MID)
            assert not t._replies
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("nested", ["initial", "trigger"])
def test_gate_spot_placement_cannot_bind_client_id_from_nested_order(nested: str) -> None:
    async def run() -> None:
        plain = gate_order()
        malformed = plain.copy()
        malformed[nested] = {"text": malformed.pop("text")}
        t = CCXTSpotTransport("gate", "invented", mock_responses=[malformed, plain])
        try:
            command = dict(COMMAND, venue="gate")
            with pytest.raises(ValueError, match="private spot request or response refused"):
                await t.execute(command)
            confirmed = await t.execute(command)
            assert confirmed["clientOrderId"] == plain["text"] and not t._replies
        finally:
            await t.close()

    asyncio.run(run())


def test_gate_plain_limit_requires_exact_zero_iceberg_and_empty_attachments() -> None:
    async def run() -> None:
        valid = [
            dict(gate_order(), iceberg=value, stop_profit={}, stop_loss=None)
            for value in (None, "0", "0.00000000")
        ]
        invalid = [
            dict(gate_order(), iceberg=value)
            for value in ("", "0/1", "NaN", "Infinity", "1e-96", "-1", False, 0)
        ]
        invalid.extend([dict(gate_order(), stop_profit=[]), dict(gate_order(), stop_loss=False)])
        t = CCXTSpotTransport("gate", "invented", mock_responses=valid + invalid)
        try:
            for _ in valid:
                assert (await t.order(BTC, MID, "100001"))["status"] == "open"
            for _ in invalid:
                with pytest.raises(ValueError):
                    await t.order(BTC, MID, "100001")
            assert not t._replies
        finally:
            await t.close()

    asyncio.run(run())


def test_gate_order_allows_only_zero_extras_and_preserves_ordinary_fees() -> None:
    async def run() -> None:
        raw = dict(
            gate_order(),
            left="0",
            filled_amount="1",
            filled_total="100",
            status="closed",
            finish_as="filled",
            gt_fee="0",
            point_fee="0",
            rebated_fee="0",
            rebated_fee_currency="USDT",
        )
        charged = dict(raw, fee="0.200000000000000001", fee_currency="USDT")
        zero = dict(raw, fee="0", fee_currency="BTC")
        invalid = [
            [dict(charged, point_fee="0.4")],
            [dict(charged, point_fee=None)],
            [dict(charged, gt_fee="0.4")],
            [dict(charged, rebated_fee="0.1")],
        ]
        t = CCXTSpotTransport("gate", "invented", mock_responses=[*invalid, [charged], zero, raw])
        try:
            for _ in invalid:
                with pytest.raises(ValueError):
                    await t.page("closed", BTC, MID)
            (row,) = await t.page("closed", BTC, MID)
            assert (
                row["fees"]
                == [row["fee"]]
                == [{"currency": "USDT", "cost": "0.200000000000000001"}]
            )
            assert row["info"] == charged
            row = await t.order(BTC, MID, "100001")
            assert row["fees"] == [row["fee"]] == [{"currency": "BTC", "cost": "0"}]
            row = await t.order(BTC, MID, "100001")
            assert row["fee"] is None and row["fees"] == []
        finally:
            await t.close()

    asyncio.run(run())


def test_okx_order_history_refuses_unattributed_rebates() -> None:
    async def run() -> None:
        raw = dict(
            order(1),
            state="filled",
            accFillSz="1",
            avgPx="100",
            fee="-0.2",
            feeCcy="USDT",
            rebateCcy="USDT",
        )
        t = CCXTSpotTransport(
            "okx",
            "invented",
            mock_responses=[ok([dict(raw, rebate=v)]) for v in ("0.5", None, "0", "")],
        )
        try:
            for _ in range(2):
                with pytest.raises(ValueError):
                    await t.page("closed", BTC, MID)
            for _ in range(2):
                (row,) = await t.page("closed", BTC, MID)
                assert row["fee"] == {"currency": "USDT", "cost": "0.2"}
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("venue", ["gate", "okx"])
def test_execution_fees_cannot_be_merged_or_silently_dropped(venue: str) -> None:
    async def run() -> None:
        if venue == "gate":
            raw = dict(
                id="1",
                order_id="100001",
                currency_pair=MID,
                side="buy",
                create_time="1700000000",
                amount="1",
                price="100",
                fee="0.2",
                fee_currency="USDT",
            )
            replies: list[Any] = [
                [dict(raw, gt_fee="0.4", fee_currency="GT")],
                [dict(raw, point_fee="0.4")],
                [dict(raw, rebated_fee="0.4", rebated_fee_currency="USDT")],
                [dict(raw, gt_fee="0", point_fee="0")],
            ]
        else:
            replies = [
                ok([dict(fill(1), fillFee="-0.3")]),
                ok([dict(fill(1), fillFeeCcy="BTC")]),
                ok([dict(fill(1), rebate="0.1", rebateCcy="USDT")]),
                ok([dict(fill(1), fillFee="-0.20", fillFeeCcy="USDT")]),
            ]
        t = CCXTSpotTransport(venue, "invented", mock_responses=replies)
        try:
            for _ in replies[:-1]:
                with pytest.raises(ValueError):
                    await t.page("trades", BTC, MID)
            (row,) = await t.page("trades", BTC, MID)
            assert row["fees"] == [{"currency": "USDT", "cost": "0.2"}]
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("scope", [None, "account", "symbol"])
@pytest.mark.parametrize(
    "fields,valid",
    [
        ({}, True),
        ({"subType": "1", "tradeQuoteCcy": "USDT"}, True),
        ({"subType": "2", "tradeQuoteCcy": "USDT", "side": "sell"}, True),
        ({"tradeQuoteCcy": "USDC"}, False),
        ({"subType": "2"}, False),
        ({"subType": "102"}, False),
        ({"tradeId": "-1"}, False),
        ({"instType": "MARGIN"}, False),
    ],
)
def test_okx_fill_proves_native_spot_trade_type_and_quote(
    scope: str | None, fields: Row, valid: bool
) -> None:
    async def run() -> None:
        raw = dict(fill(1), **fields)
        closed = dict(order(100001), state="filled", accFillSz="1", avgPx="100", side=raw["side"])
        prefix = [balance()]
        if scope == "account":
            prefix.extend(ok([]) for _ in OKX_PENDING_QUERY)
        prefix.extend([ok([]), ok([closed]), ok([])])
        replies = [*prefix, ok([raw]), ok([])] if scope else [ok([raw])]
        t = CCXTSpotTransport("okx", "invented", mock_responses=replies)
        try:
            if scope:
                read = AccountRead(t, {BTC: MID}, revision=lambda: 1, native_scope=scope)
                assert await read.advance(len(prefix)) is None
                if not valid:
                    with pytest.raises(
                        ValueError, match="private spot request or response refused"
                    ):
                        await read.advance()
                    with pytest.raises(ValueError, match="finished"):
                        await read.advance()
                    return
                snapshot = await read.advance()
                assert snapshot and snapshot["complete"]
                rows = snapshot["trades"]
            elif not valid:
                with pytest.raises(ValueError, match="OKX"):
                    await t.page("trades", BTC, MID)
                return
            else:
                rows = await t.page("trades", BTC, MID)
            assert len(rows) == 1 and rows[0]["cost"] == "100"
            assert rows[0]["info"] == raw and not t._replies
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("scope", [None, "account", "symbol"])
@pytest.mark.parametrize(
    "fields,valid",
    [
        ({}, True),
        ({"deal": "100.000", "trade_quote": "USDT"}, True),
        ({"side": "sell", "deal": "100.000", "trade_quote": "USDT"}, True),
        ({"deal": "99.99999999999999999999"}, False),
        ({"trade_quote": "USDC"}, False),
        ({"amount": "-1"}, False),
        ({"side": "sell", "amount": "-1"}, False),
        ({"side": None}, False),
    ],
)
def test_gate_fill_checks_native_quantity_value_and_quote(
    scope: str | None, fields: Row, valid: bool
) -> None:
    async def run() -> None:
        raw = dict(
            id="1",
            order_id="100001",
            currency_pair=MID,
            side="buy",
            create_time="1700000000",
            amount="1",
            price="100",
            fee="0.2",
            fee_currency="USDT",
        )
        raw.update(fields)
        closed = dict(
            gate_order(), left="0", filled_amount="1", filled_total="100", status="closed"
        )
        if raw["side"] == "sell":
            closed["side"] = "sell"
        prefix: list[Any] = [[dict(currency="USDT", available="100", locked="0")]]
        if scope == "account":
            prefix.extend([[], []])  # No pending price or POV orders.
        prefix.extend([[], [closed], []])
        replies = [*prefix, [raw], []] if scope else [[raw]]
        t = CCXTSpotTransport("gate", "invented", mock_responses=replies)
        try:
            if scope:
                read = AccountRead(t, {BTC: MID}, revision=lambda: 1, native_scope=scope)
                assert await read.advance(len(prefix)) is None
                if not valid:
                    with pytest.raises(
                        ValueError, match="private spot request or response refused"
                    ):
                        await read.advance()
                    with pytest.raises(ValueError, match="finished"):
                        await read.advance()
                    assert t._replies and len(t._replies) == 1
                    return
                snapshot = await read.advance()
                assert snapshot and snapshot["complete"]
                rows = snapshot["trades"]
            elif not valid:
                with pytest.raises(ValueError, match="Gate execution"):
                    await t.page("trades", BTC, MID)
                return
            else:
                rows = await t.page("trades", BTC, MID)
            assert len(rows) == 1 and rows[0]["cost"] == "100"
            assert rows[0]["info"] == raw and not t._replies
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "venue,conflict",
    [
        ("htx", {"time-in-force": "IOC"}),
        ("kucoin", dict(timeInForce="IOC")),
        ("kucoin", dict(timeInForce="GTC", postOnly=True)),
    ],
)
def test_scoped_placement_rejects_changed_execution_policy(venue: str, conflict: Row) -> None:
    async def run() -> None:
        ack, detail = placement_replies(venue, account="101")
        detail["data"].update(conflict)
        t = CCXTSpotTransport(venue, "invented", mock_responses=[ack, detail])
        try:
            with pytest.raises(ValueError):
                await t.execute(dict(COMMAND, venue=venue))
            assert not t._replies
        finally:
            await t.close()

    asyncio.run(run())


def bitfinex_notification(side: str, cancel: bool = False) -> list[Any]:
    qty = 1 if side == "buy" else -1
    order = [
        100001,
        None,
        123,
        MID,
        1798508000000,
        1798508000001,
        qty,
        qty,
        "EXCHANGE LIMIT",
        None,
        None,
        None,
        0,
        "CANCELED" if cancel else "ACTIVE",
        None,
        None,
        "100",
        "0",
    ]
    return [
        1798508000002,
        "oc-req" if cancel else "on-req",
        None,
        None,
        order if cancel else [order],
        None,
        "SUCCESS",
        "",
    ]


def bingx_spot(side: str, **overrides: Any) -> Row:
    data = dict(
        symbol=MID,
        orderId=100001,
        transactTime=1798508000000,
        clientOrderId=CID,
        price="123456789.12345677",
        origQty="0.00123456",
        executedQty="0",
        cummulativeQuoteQty="0",
        status="PENDING",
        type="LIMIT",
        side=side.upper(),
    )
    return dict(code=0, msg="", data={**data, **overrides})


def exact_command(venue: str, side: str) -> Row:
    values = (
        dict(id="123", client_id="123")
        if venue == "bitfinex"
        else dict(price="123456789.12345677", amount="0.00123456")
    )
    return dict(COMMAND, venue=venue, side=side, **values)


@pytest.mark.parametrize("venue", ["bitfinex", "bingx"])
@pytest.mark.parametrize("side", ["buy", "sell"])
def test_bound_spot_terms(monkeypatch: pytest.MonkeyPatch, venue: str, side: str) -> None:
    async def run() -> None:
        replies: tuple[Any, ...] = (
            (bitfinex_notification(side), bitfinex_notification(side, True))
            if venue == "bitfinex"
            else (bingx_spot(side), bingx_spot(side, status="CANCELED"))
        )
        stub = Interceptor(monkeypatch, *replies)
        monkeypatch.setattr(spot, "_authorize_order", lambda *args: None)
        t = CCXTSpotTransport(venue, "invented")
        try:
            cmd = exact_command(venue, side)
            row = await t.execute(cmd)
            assert (row["clientOrderId"], row["id"], row["status"]) == (
                cmd["client_id"],
                "100001",
                "open",
            )
            cancel = await t.execute(dict(cmd, kind="Cancel", external_id="100001", id="124"))
            assert cancel["id"] == "100001" and cancel["status"] == "canceled"
            assert len(stub.sent) == 2
            payload = stub.frames[0]["params"]
            if venue == "bitfinex":
                assert type(payload["cid"]) is int and payload["cid"] == 123
                assert payload["type"] == "EXCHANGE LIMIT"
                assert payload["amount"] == ("1" if side == "buy" else "-1")
            else:
                assert (payload["price"], payload["quantity"]) == (cmd["price"], cmd["amount"])
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("echo", [CID, None, "unknown"])
def test_bingx_ack_needs_proven_ownership(
    monkeypatch: pytest.MonkeyPatch, echo: str | None
) -> None:
    async def run() -> None:
        ack = bingx_spot("buy")
        del ack["data"]["clientOrderId"]
        stub = Interceptor(monkeypatch, ack, bingx_spot("buy", clientOrderId=echo))
        monkeypatch.setattr(spot, "_authorize_order", lambda *args: None)
        t = CCXTSpotTransport("bingx", "invented")
        try:
            cmd = exact_command("bingx", "buy")
            if echo == CID:
                assert (await t.execute(cmd))["clientOrderId"] == CID
            else:
                with pytest.raises(ValueError):
                    await t.execute(cmd)
            assert [f["method"] for f in stub.frames] == ["POST", "GET"]
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("index", "bad"),
    [
        (0, 0),
        (2, "123"),
        (2, 122),
        (3, "other"),
        (6, -1),
        (7, 2),
        (8, "LIMIT"),
        (10, 1798508060000),
        (12, 1024),
        (13, "CANCELED"),
        (16, "99"),
    ],
)
def test_bitfinex_rejects_malformed_terms(index: int, bad: Any) -> None:
    async def run() -> None:
        reply = bitfinex_notification("buy")
        reply[4][0][index] = bad
        t = CCXTSpotTransport("bitfinex", "invented", mock_responses=[reply])
        try:
            with pytest.raises(ValueError):
                await t.execute(exact_command("bitfinex", "buy"))
            assert not t._replies
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "bad",
    [
        dict(clientOrderID="other"),
        dict(price="123456789.12345678"),
        dict(quantity="1"),
        dict(executedQty="9"),
        dict(status="PARTIALLY_FILLED", executedQty="0"),
        dict(status="NEW", executedQty="0.0001", cummulativeQuoteQty="12345.678912345677"),
        dict(positionSide="BOTH"),
        dict(type="MARKET"),
        dict(orderId=False),
        dict(status="FAILED"),
    ],
)
def test_bingx_rejects_malformed_terms(bad: Row) -> None:
    async def run() -> None:
        t = CCXTSpotTransport("bingx", "invented", mock_responses=[bingx_spot("buy", **bad)])
        try:
            with pytest.raises(ValueError):
                await t.execute(exact_command("bingx", "buy"))
            assert not t._replies
        finally:
            await t.close()

    asyncio.run(run())


def test_bingx_pending_partial_fills_survive_an_unsliced_open_list() -> None:
    async def run() -> None:
        partial = bingx_spot("buy", executedQty="0.0001", cummulativeQuoteQty="12345.678912345677")
        detail = partial["data"]
        rows = [dict(detail, orderId=i, clientOrderId=f"grid{i}") for i in range(1, 201)]
        t = CCXTSpotTransport(
            "bingx",
            "invented",
            mock_responses=[
                partial,
                dict(partial, data=dict(detail, status="NEW")),
                dict(partial, data=dict(orders=[dict(detail, status="NEW")])),
                dict(partial, data=dict(orders=rows)),
            ],
        )
        try:
            assert (await t.execute(exact_command("bingx", "buy")))["filled"] == "0.0001"
            with pytest.raises(ValueError, match="execution progress"):
                await t.order(BTC, MID, "100001")
            with pytest.raises(ValueError, match="execution progress"):
                await t.page("open", BTC, MID)
            seen = await HistoryRead(t, "open", BTC, MID).advance(1)
            assert seen and {r["id"] for r in seen} == {str(r["orderId"]) for r in rows}
            assert all(r["filled"] == "0.0001" for r in seen) and not t._replies
        finally:
            await t.close()

    asyncio.run(run())


@pytest.mark.parametrize("venue", ["bitfinex", "bingx"])
def test_changed_wire_terms_never_reach_http(monkeypatch: pytest.MonkeyPatch, venue: str) -> None:
    async def run() -> None:
        stub = Interceptor(monkeypatch)
        monkeypatch.setattr(spot, "_authorize_order", lambda *args: None)
        t = CCXTSpotTransport(venue, "invented")
        original = t._client.sign

        def change(path: str, api: list[str], method: str, params: Row) -> Row:
            request: Row = original(path, api, method, params)
            if venue == "bingx":
                request["url"] = request["url"].replace("123456789.12345677", "123456789.12345678")
            else:
                request["body"] = t._client.json(dict(params, cid="123"))
            return request

        try:
            t._client.sign = change
            with pytest.raises(PermissionError):
                await t.execute(exact_command(venue, "buy"))
            assert len(stub.frames) == 1 and not stub.sent
        finally:
            await t.close()

    asyncio.run(run())
