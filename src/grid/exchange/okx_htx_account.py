"""Private account routing around the pinned CCXT Pro spot watchers.

https://huobiapi.github.io/docs/spot/v1/en/#subscribe-order-updates
https://www.okx.com/docs-v5/en/#order-book-trading-trade-ws-order-channel
https://www.okx.com/docs-v5/en/#order-book-trading-algo-trading-ws-algo-orders-channel
https://www.okx.com/docs-v5/en/#order-book-trading-algo-trading-ws-advance-algo-orders-channel
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from grid.exchange.models import Failure, ReadError, integer, mapping, money, token
from grid.exchange.spot import _htx_account, _okx_spot

_HTX = {"orders#*": "orders", "trade.clearing#*#0": "trades", "accounts.update#2": "balance"}
BUSINESS_URL = "wss://ws.okx.com:443/ws/v5/business"
ALGO_CHANNELS = ("orders-algo", "algo-advance")
ALGO_WATCH = "spot:algos"


async def watch_algos(client: Any) -> None:
    """Use the SDK's dedicated login and socket with an exact native subscription."""
    if client.id != "okx" or client.get_url("users", "business") != BUSINESS_URL:
        raise ReadError(Failure.POLICY)
    await client.authenticate({"access": "business"})
    args = [dict(channel=name, instType="SPOT") for name in ALGO_CHANNELS]
    # The callback consumes these hints synchronously. Keep the SDK waiter
    # armed until shutdown so a rejected subscription also stops the stream.
    await client.watch(BUSINESS_URL, ALGO_WATCH, dict(op="subscribe", args=args), ALGO_WATCH)


def _algo_message(
    peer: Any, msg: dict[str, Any], acknowledge: Callable[[str], None], missed: Callable[[], None]
) -> None:
    arg = mapping(msg["arg"])
    channel = token(arg["channel"])
    if (
        ALGO_WATCH not in peer.subscriptions
        or channel not in ALGO_CHANNELS
        or arg.get("instType") != "SPOT"
        or arg.keys() - {"channel", "instType", "uid", "instFamily", "instId"}
        or arg.get("instFamily")
    ):
        raise ReadError(Failure.INCOMPLETE)
    if msg.get("event") == "subscribe":
        if arg.get("instId") or not msg.get("connId"):
            raise ReadError(Failure.INCOMPLETE)
        acknowledge(channel)
        return
    rows = msg["data"]
    if "event" in msg or not isinstance(rows, list):
        raise ReadError(Failure.MALFORMED)
    if not rows and channel == "algo-advance":
        return  # An empty initial snapshot cannot confirm coverage.
    if not rows or any(
        row.get("instType") != "SPOT"
        or row.get("tdMode", "cash") != "cash"
        or not token(row["algoId"]).isdigit()
        or not token(row["instId"])
        or arg.get("instId")
        and arg["instId"] != row["instId"]
        for row in rows
    ):
        raise ReadError(Failure.INCOMPLETE)
    # Conditional activity can affect ordinary orders and locks on any
    # market. Never turn a trigger notification into a normal order or fill.
    missed()


def _htx_push(client: Any, peer: Any, message: dict[str, Any], account: str) -> str | None:
    data = mapping(message["data"])
    channel = message["ch"]
    if channel == "accounts.update#2":
        if (
            str(data["accountId"]) != account
            or data.get("accountType") != "trade"
            or channel not in peer.subscriptions
        ):
            raise ReadError(Failure.INCOMPLETE)
        # CCXT 4.5.91 handle_balance calls safe_list on the spot object,
        # silently discarding the update. Give its waiter one currency hint.
        code = client.safe_currency_code(token(data["currency"]))
        available = money(data["available"])
        total = money(data["balance"])
        if not code or available > total:
            raise ReadError(Failure.MALFORMED)
        peer.resolve(
            client.safe_balance({code: dict(free=str(available), total=str(total))}), channel
        )
        return "balance"
    symbol = token(data["symbol"])
    trade = channel in ("trade.clearing#*#0", f"trade.clearing#{symbol}#0")
    topic = "trade.clearing#*#0" if trade else "orders#*"
    event = data["eventType"]
    if event in ("trigger", "deletion"):
        status = "rejected" if event == "trigger" else "canceled"
        if (
            channel not in ("orders#*", f"orders#{symbol}")
            or "orders#*" not in peer.subscriptions
            or data["orderStatus"] != status
            or data["orderSide"] not in ("buy", "sell")
            or any(str(data[key]) != account for key in ("accountId", "accountld") if key in data)
        ):
            raise ReadError(Failure.INCOMPLETE)
        token(data["clientOrderId"])
        integer(data["lastActTime"], 1, 2**63 - 1)
        return None  # Renew the account-wide inventory, including unlisted markets.
    if (
        (not trade and channel not in (topic, f"orders#{symbol}"))
        or topic not in peer.subscriptions
        or symbol not in client.markets_by_id
        or not str(data["orderId"]).isdigit()
        or data.get("source" if trade else "orderSource") != "spot-api"
        or (trade and (data["eventType"] != "trade" or not str(data["tradeId"]).isdigit()))
        or (not trade and data["eventType"] not in ("creation", "trade", "cancellation"))
        or any(str(data[key]) != account for key in ("accountId", "accountld") if key in data)
        or (trade and "accountId" not in data)
    ):
        raise ReadError(Failure.INCOMPLETE)
    # The watcher waits on the wildcard subscription. A symbol-specific
    # push would otherwise resolve an unwatched per-symbol SDK future.
    if trade:
        client.handle_my_trade(peer, dict(message, ch=topic))
    else:
        client.handle_order(peer, dict(message, ch=topic))
    return _HTX[topic]


def _okx_channel(peer: Any, msg: dict[str, Any]) -> str:
    arg = mapping(msg["arg"])
    channel = token(arg["channel"])
    if (
        channel not in ("account", "orders")
        or channel not in peer.subscriptions
        or (channel == "orders" and arg.get("instType") != "SPOT")
        or (channel == "account" and (arg.get("ccy") or arg.get("instType")))
    ):
        raise ReadError(Failure.INCOMPLETE)
    if msg.get("event") == "subscribe":
        if arg.get("instId") or arg.get("instFamily"):
            raise ReadError(Failure.INCOMPLETE)
        return channel
    rows = msg["data"]
    if not isinstance(rows, list) or not rows:
        raise ReadError(Failure.MALFORMED)
    for row in rows:
        if channel == "orders":
            _okx_spot(row)
            if (
                row["instType"] != "SPOT"
                or row["tdMode"] != "cash"
                or row["ordType"] != "limit"
                or not token(row["ordId"]).isdigit()
                or arg.get("instId")
                and arg["instId"] != row["instId"]
            ):
                raise ReadError(Failure.INCOMPLETE)
        elif not isinstance(row["details"], list) or not row["details"]:
            raise ReadError(Failure.MALFORMED)
    return channel


def install(
    client: Any,
    invalidate: Callable[[], None],
    acknowledge: Callable[[str], None],
    missed: Callable[[], None],
) -> None:
    """Install on one dedicated SDK client before it has connected."""
    if client.clients or client.id not in ("okx", "htx"):
        raise ReadError(Failure.POLICY)
    htx = _htx_account(client) if client.id == "htx" else None
    # Pin the provisioned OKX identity for both sockets before their first ACK.
    bound_uid = getattr(client, "uid", None) if htx is None else None
    uid = None if bound_uid in (None, "") else token(bound_uid)
    dispatch = client.handle_message
    if htx is None:
        watch = client.watch

        def shared_orders(
            url: str,
            name: str,
            message: Any = None,
            subscription: str | None = None,
            metadata: Any = None,
        ) -> Any:
            # Both OKX watchers send an identical SPOT orders subscription.
            # Share the SDK subscription key while keeping distinct futures.
            if name == "orders::myTrades" and subscription == name:
                subscription = "orders"
            return watch(url, name, message, subscription, metadata)

        client.watch = shared_orders
    connections: dict[str, str] = {}
    failed = False

    def receive(peer: Any, msg: Any) -> None:
        nonlocal uid, failed
        if failed:
            return
        try:
            if htx is not None:
                action = msg.get("action")
                if action == "ping":
                    # HTX's ping handler takes precedence over channel data.
                    if msg.keys() != {"action", "data"} or mapping(msg["data"]).keys() != {"ts"}:
                        raise ReadError(Failure.MALFORMED)
                    integer(msg["data"]["ts"], 1, 2**63 - 1)
                    dispatch(peer, msg)
                    return
                if action in ("req", "sub"):
                    if msg["code"] != 200 or msg.get("data"):
                        raise ReadError(Failure.INCOMPLETE)
                    if action == "req" and msg["ch"] == "auth":
                        dispatch(peer, msg)
                        return
                    if action != "sub" or msg["ch"] not in peer.subscriptions:
                        raise ReadError(Failure.INCOMPLETE)
                    acknowledge(_HTX[msg["ch"]])
                    return
                if action not in (None, "push") or "code" in msg:
                    raise ReadError(Failure.MALFORMED)
                stream = _htx_push(client, peer, msg, htx)
                if stream is None:
                    missed()
                else:
                    acknowledge(stream)
                return
            if client.clients.get(peer.url) is not peer:
                raise ReadError(Failure.POLICY)
            business = peer.url == BUSINESS_URL
            if msg == "pong":
                dispatch(peer, msg)
                return
            # CCXT routes event/op before arg.channel. A mixed frame would
            # silently swallow an account update on this read-only socket.
            if "op" in msg or ("event" in msg and "data" in msg):
                raise ReadError(Failure.MALFORMED)
            if msg.get("code", "0") != "0":
                raise ReadError(Failure.INCOMPLETE)
            if "connId" in msg:
                current = token(msg["connId"])
                if connections.setdefault(peer.url, current) != current:
                    raise ReadError(Failure.INCOMPLETE)
            event = msg.get("event")
            if event == "login" and msg["code"] == "0":
                dispatch(peer, msg)
                return
            if event == "channel-conn-count":
                if msg.get("channel") not in (ALGO_CHANNELS if business else ("orders", "account")):
                    raise ReadError(Failure.INCOMPLETE)
                return
            if "uid" in msg["arg"]:
                observed = token(msg["arg"]["uid"])
                if uid is not None and uid != observed:
                    raise ReadError(Failure.INCOMPLETE)
                uid = observed
            if business:
                _algo_message(peer, msg, acknowledge, missed)
                return
            channel = _okx_channel(peer, msg)
            dispatch(peer, msg)
            if channel == "orders":
                acknowledge("orders")
                acknowledge("trades")
            else:
                acknowledge("balance")
        except Exception:
            failed = True
            invalidate()
            peer.reject(ReadError(Failure.INCOMPLETE))

    client.handle_message = receive
