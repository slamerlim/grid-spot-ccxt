"""Guard Gate and classic KuCoin routing before CCXT drops private scope fields.

Gate dispatches by channel suffix. KuCoin shares a single private order topic
across orders and executions, and routes several kinds of balances to trade.
Only the pinned SDK decodes financial values, which remain hints for REST.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from grid.exchange.account_auth import CACHE_LIMIT
from grid.exchange.models import Failure, ReadError, mapping, token

# Native channel -> (pinned SDK subscription key, logical streams).
_GATE = {
    "spot.orders": ("orders", ("orders",)),
    "spot.usertrades": ("myTrades", ("trades",)),
    "spot.balances": ("spot.balance", ("balance",)),
    "spot.priceorders": ("triggerOrders", ("triggerOrders",)),
}
_ORDERS = "/spotMarket/tradeOrders"
_BALANCE = "/account/balance"
_STOPS = "/spotMarket/advancedOrders"
_KUCOIN = {
    _ORDERS: (_ORDERS, ("orders", "trades")),
    _BALANCE: ("trade", ("balance",)),
    _STOPS: (_STOPS, ("triggerOrders",)),
}


def _identifier(value: object) -> str:
    return str(value) if type(value) is int and 0 < value < 2**64 else token(value)


def _subscription(peer: Any, value: object) -> str:
    # The SDK also stores channel names in this table. They are never ACK IDs.
    key = _identifier(value)
    if not key.isdecimal():
        raise ReadError(Failure.AUTH)
    return token(peer.subscriptions[key])


def install(
    client: Any,
    invalidate: Callable[[], None],
    acknowledge: Callable[[str], None],
    missed: Callable[[], None],
) -> None:
    if client.id not in ("gate", "kucoin") or client.clients:
        raise ReadError(Failure.POLICY)
    gate = client.id == "gate"
    dispatch = client.handle_message
    user = _identifier(client.uid) if client.uid else None
    failed = False

    def check_user(value: object) -> None:
        nonlocal user
        uid = _identifier(value)
        if user is not None and uid != user:
            raise ReadError(Failure.POLICY)
        user = uid

    def gate_event(peer: Any, msg: dict[str, Any]) -> tuple[str, ...]:
        # Private subscriptions use result. CCXT checks data.errs first
        # and can otherwise swallow an update before waking its watcher.
        if "data" in msg:
            raise ReadError(Failure.MALFORMED)
        channel = msg["channel"]
        key, streams = _GATE[channel]
        if key not in peer.subscriptions:
            raise ReadError(Failure.INCOMPLETE)
        if msg["event"] == "subscribe":
            if (
                _subscription(peer, msg["id"]) != key
                or mapping(msg["result"]).get("status") != "success"
                or channel == "spot.priceorders"
                and msg.get("payload", ["!all"]) != ["!all"]
            ):
                raise ReadError(Failure.AUTH)
            return streams
        rows = msg["result"]
        if channel == "spot.priceorders":
            # Gate sends one object. CCXT 4.5.91 handle_order reads a list,
            # so intercept before it can silently lose the notification.
            # https://www.gate.com/docs/developers/apiv4/ws/en/#priceorders-channel
            row = mapping(rows)
            uid = _identifier(row["uid"])
            oid = _identifier(row["id"])
            if (
                msg["event"] != "update"
                or row["engine_type"] != "normal"
                or not token(row["market"])
                or any(not key.isdecimal() or key.startswith("0") for key in (uid, oid))
            ):
                raise ReadError(Failure.MALFORMED)
            check_user(uid)
            missed()  # Even a foreign market forces a fresh account-wide audit.
            return ()
        if (
            msg["event"] != "update"
            or not isinstance(rows, list)
            or not 0 < len(rows) < CACHE_LIMIT
        ):
            raise ReadError(Failure.MALFORMED)
        for row in rows:
            check_user(row["user_id"] if channel == "spot.usertrades" else row["user"])
            if row.get("account", "spot") != "spot" or row.get("contract"):
                raise ReadError(Failure.POLICY)
            if channel == "spot.balances":
                token(row["currency"])
                continue
            _identifier(row["id"])
            if row["currency_pair"] not in client.markets_by_id:
                raise ReadError(Failure.MALFORMED)
            if channel == "spot.usertrades":
                _identifier(row["order_id"])
            elif (
                row["type"] != "limit"
                or row["account"] != "spot"
                or row["event"] not in ("put", "update", "finish")
            ):
                raise ReadError(Failure.POLICY)
        return streams

    def kucoin_event(peer: Any, msg: dict[str, Any]) -> tuple[str, ...]:
        kind = msg["type"]
        if kind in ("welcome", "pong"):
            if "topic" in msg or "data" in msg:
                raise ReadError(Failure.MALFORMED)
            return ()
        if kind == "ack":
            topic = _subscription(peer, msg["id"])
            if (
                msg.get("result", True) is not True
                or msg.get("topic", topic) != topic
                or "data" in msg
            ):
                raise ReadError(Failure.AUTH)
        elif kind == "message" and msg["channelType"] == "private":
            check_user(msg["userId"])
            topic = msg["topic"]
            data = mapping(msg["data"])
            if topic == _ORDERS and msg["subject"] == "orderChange":
                token(data["orderId"])
                if (
                    data["symbol"] not in client.markets_by_id
                    or data.get("tradeType", "TRADE") != "TRADE"
                    or data["orderType"] != "limit"
                    or data["type"] not in ("open", "match", "update", "filled", "canceled")
                ):
                    raise ReadError(Failure.POLICY)
                if data["type"] == "match":
                    token(data["tradeId"])
            elif topic == _BALANCE and msg["subject"] == "account.balance":
                token(data["currency"])
                if token(data["relationEvent"]).partition(".")[0] != "trade":
                    raise ReadError(Failure.POLICY)
            elif topic == _STOPS and msg["subject"] == "stopOrder":
                if (
                    _STOPS not in peer.subscriptions
                    or data["tradeType"] != "TRADE"
                    or data["orderType"] != "stop"
                ):
                    raise ReadError(Failure.POLICY)
                for field in ("orderId", "symbol", "type"):
                    token(data[field])
                # A change on any spot symbol invalidates the wallet and
                # order proof. Keep the order out of SDK settlement caches.
                missed()
                return ()
            else:
                raise ReadError(Failure.POLICY)
        else:
            raise ReadError(Failure.AUTH)
        key, streams = _KUCOIN[topic]
        if key not in peer.subscriptions:
            raise ReadError(Failure.INCOMPLETE)
        if topic == _BALANCE:
            # CCXT 4.5.91 subscribes under "trade" but tests the topic name
            # before allocating each request ID. Preserve both keys to stop
            # accumulating one unsent ID per balance update on this session.
            peer.subscriptions[_BALANCE] = True
        return streams

    def receive(peer: Any, message: Any) -> None:
        nonlocal failed
        if failed:
            return
        try:
            if message.get("error") is not None or "code" in message:
                raise ReadError(Failure.AUTH)
            streams = gate_event(peer, message) if gate else kucoin_event(peer, message)
            if not streams and (gate or message.get("topic") == _STOPS):
                return
            dispatch(peer, message)
            for name in streams:
                acknowledge(name)
        except Exception:
            # Never forward a private server message to asyncio's error log.
            failed = True
            invalidate()

    client.handle_message = receive
