"""Guard private account notifications before the pinned SDK drops native routing fields."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from grid.exchange.ccxt_transport import decode_json
from grid.exchange.models import Failure, ReadError, integer, token
from grid.exchange.spot import _bitfinex_no_expiry


def _id(value: Any) -> str:
    text = str(value)
    if not 1 <= len(text) <= 20 or not text.isascii() or not text.isdecimal() or text[0] == "0":
        raise ReadError(Failure.MALFORMED)
    return text


def _bingx_ack(peer: Any, message: dict[str, Any]) -> tuple[str, ...]:
    # watch_orders and watch_my_trades share a single spot.executionReport
    # subscription. Only the ID stored for the request actually sent counts.
    if (
        str(message["code"]) != "0"
        or message.get("msg", "") not in ("", "SUCCESS")
        or message.get("data") is not None
        or message.get("dataType", "") != ""
        or "e" in message
    ):
        raise ReadError(Failure.MALFORMED)
    request = token(message["id"])
    for key, channels in (("spot:private", ("orders", "trades")), ("spot:balance", ("balance",))):
        subscription = peer.subscriptions.get(key)
        if isinstance(subscription, dict) and subscription.get("id") == request:
            return channels
    raise ReadError(Failure.MALFORMED)


def _bitfinex_auth(peer: Any, message: dict[str, Any]) -> str:
    # https://docs.bitfinex.com/reference/ws-auth-account-info
    if "authenticated" not in peer.subscriptions or message["status"] != "OK" or "code" in message:
        raise ReadError(Failure.AUTH)
    integer(message["chanId"], 0, 0)
    caps = message.get("caps")
    if isinstance(caps, str):
        caps = decode_json(caps.encode(), 8192)
    if caps is not None:
        for topic in ("orders", "wallets"):
            integer(caps[topic]["read"], 1, 1)
        if "withdraw" in caps:
            integer(caps["withdraw"]["write"], 0, 0)
    return _id(message["userId"])


def install(
    client: Any,
    invalidate: Callable[[], None],
    acknowledge: Callable[[str], None],
    missed: Callable[[], None],
) -> None:
    """Install only on a new, dedicated, private-only CCXT Pro instance."""
    venue = client.id
    if venue not in ("bingx", "bitfinex") or client.clients:
        raise ReadError(Failure.POLICY)
    bound_uid = client.uid
    expected_uid = None if bound_uid in (None, "") else _id(bound_uid)
    dispatch = client.handle_message
    failed = False
    # BingX reports the owner on execution updates. Bitfinex still needs AUTH.
    owner = expected_uid if venue == "bingx" else None

    def bingx(peer: Any, message: Any) -> None:
        nonlocal owner
        if message == "Ping":
            dispatch(peer, message)
            return
        if not isinstance(message, dict) or str(message.get("code", 0)) != "0":
            raise ReadError(Failure.MALFORMED)
        if "ping" in message:
            if not message.keys() <= {"ping", "time"}:
                raise ReadError(Failure.MALFORMED)
            dispatch(peer, message)
            return
        if message.get("dataType") == "spot.executionReport":
            data = message["data"]
            if (
                data["e"] != "executionReport"
                or "spot:private" not in peer.subscriptions
                or data["o"] != "LIMIT"
                or data["S"] not in ("BUY", "SELL")
                or data["s"] not in client.markets_by_id
                or "e" in message
                or not {
                    "ps",
                    "positionSide",
                    "symbol",
                    "orderId",
                    "newOrderResponse",
                    "orderOpenResponse",
                }.isdisjoint(data)
            ):
                raise ReadError(Failure.MALFORMED)
            _id(data["i"])
            if data["x"] == "TRADE":
                _id(data["t"])
            # u is the order owner. mu, if present, can be a different parent account.
            if "u" in data:
                incoming = _id(data["u"])
                if owner is not None and owner != incoming:
                    raise ReadError(Failure.AUTH)
                owner = incoming
            dispatch(peer, message)
            acknowledge("orders")
            acknowledge("trades")
        elif message.get("e") == "ACCOUNT_UPDATE" and "dataType" not in message:
            account = message["a"]
            # The SDK selects spot by URL even on an unexpected swap payload.
            rows = account["B"]
            if (
                "spot:balance" not in peer.subscriptions
                or "P" in account
                or not isinstance(rows, list)
                or not rows
            ):
                raise ReadError(Failure.MALFORMED)
            for row in rows:
                token(row["a"])
                if row["wb"] is None:
                    raise ReadError(Failure.MALFORMED)
            dispatch(peer, message)
            acknowledge("balance")
        else:
            for channel in _bingx_ack(peer, message):
                acknowledge(channel)

    def bitfinex(peer: Any, message: Any) -> None:
        nonlocal owner
        if isinstance(message, dict):
            if message["event"] == "info":
                # Maintenance and server restarts end this generation.
                if "code" in message:
                    raise ReadError(Failure.INCOMPLETE)
                integer(message["platform"]["status"], 1, 1)
                return
            if message["event"] != "auth" or owner is not None:
                raise ReadError(Failure.AUTH)
            incoming = _bitfinex_auth(peer, message)
            if expected_uid is not None and incoming != expected_uid:
                raise ReadError(Failure.AUTH)
            owner = incoming
            dispatch(peer, message)
            for channel in ("orders", "trades", "balance"):
                acknowledge(channel)
            return
        if not isinstance(message, list) or owner is None:
            raise ReadError(Failure.AUTH)
        integer(message[0], 0, 0)
        topic = message[1]
        if topic == "hb":
            return
        data = message[2]
        if topic in ("os", "ws") and data == []:
            # CCXT resolves no watcher for an empty order or wallet snapshot.
            # Recheck the entire account without inferring any removals.
            missed()
            return
        if topic in ("os", "on", "ou", "oc"):
            # The SDK normalizes both margin LIMIT and EXCHANGE LIMIT to limit.
            if not isinstance(data, list) or (
                topic == "os" and len(data) >= client.options["ordersLimit"]
            ):
                raise ReadError(Failure.MALFORMED)
            for row in data if topic == "os" else [data]:
                if row[8] != "EXCHANGE LIMIT" or row[3] not in client.markets_by_id:
                    raise ReadError(Failure.MALFORMED)
                _id(row[0])
                _bitfinex_no_expiry(row)
        elif topic in ("te", "tu"):
            if data[6] != "EXCHANGE LIMIT" or data[1] not in client.markets_by_id:
                raise ReadError(Failure.MALFORMED)
            _id(data[0])
            _id(data[3])
            # CCXT 4.5.91 omits the immediate execution from its dispatch table.
            # Route both phases to its private parser. Neither can post money.
            if topic == "te":
                client.handle_my_trade(peer, message)
                return
        elif topic in ("ws", "wu"):
            if not isinstance(data, list):
                raise ReadError(Failure.MALFORMED)
            for row in data if topic == "ws" else [data]:
                if row[0] != "exchange" or row[2] is None:
                    raise ReadError(Failure.MALFORMED)
                token(row[1])
        elif topic in ("ps", "fos", "fcs", "fls") and data == []:
            return
        elif topic in ("bu", "miu", "fiu"):
            # Ancillary margin/funding calculation notifications.
            return
        elif topic == "n" and data[6] == "SUCCESS":
            return
        else:
            raise ReadError(Failure.MALFORMED)
        dispatch(peer, message)

    route = bingx if venue == "bingx" else bitfinex

    def receive(peer: Any, message: Any) -> None:
        nonlocal failed
        if failed:
            return
        try:
            route(peer, message)
        except Exception:
            # The remote payload and auth error may include account information.
            failed = True
            invalidate()

    client.handle_message = receive
