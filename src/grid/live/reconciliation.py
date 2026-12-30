"""Check account evidence on the financial writer. Only invented accounts may settle."""

from __future__ import annotations

import re
from collections import defaultdict
from fractions import Fraction
from functools import lru_cache
from typing import Any

from grid.exchange import bingx_history, kucoin_history, private
from grid.exchange.spot import PENDING_INVENTORY_FIELDS, SCOPED_INVENTORY_VENUES
from grid.live import engine
from grid.live.config import money
from grid.live.paper import wire_id
from grid.live.runtime import (
    Allocation,
    FillTime,
    Runtime,
    fill_sort_key,
    fill_time,
    follows_fill,
    integer,
    number,
    pool,
    require,
)
from grid.live.store import identity


# A funded C02 book can exceed 4,000 distinct amount/limit pairs.
@lru_cache(maxsize=8192)
def _lock_ratio(amount: str, price: str) -> tuple[int, int]:
    """Exact product of two bounded literals, independent of order or account state."""
    qty, limit = number(amount), number(price)
    return qty.numerator * limit.numerator, qty.denominator * limit.denominator


def _fees(raw: dict[str, Any]) -> list[dict[str, str]]:
    def fee(row: dict[str, Any]) -> dict[str, str]:
        # Preserve the exact immutable fee receipt, including its source precision.
        require(number(row["cost"]) >= 0 and bool(row["currency"]), "invalid fee")
        return dict(currency=row["currency"], cost=str(row["cost"]))

    entries = raw.get("fees")
    single = raw.get("fee")
    if entries is None or entries == []:
        entries = [] if single is None else [single]
    require(isinstance(entries, list) and 0 < len(entries) <= 16, "missing settlement fees")
    fees = [fee(f) for f in entries]
    if single is not None:
        require(fees == [fee(single)], "contradictory settlement fees")
    fees.sort(key=lambda f: (f["currency"], f["cost"]))
    return fees


def _okx_evidence(
    row: dict[str, Any], market: dict[str, Any], client: str, side: str, external: str
) -> None:
    # CCXT 4.5.91 does not promote clOrdId or ordType on OKX executions.
    # Raw fields can veto a match, never create an order binding.
    info = row.get("info")
    if info is None:
        return
    require(
        isinstance(info, dict)
        and info.get("instType", "SPOT") == "SPOT"
        and info.get("tdMode", "cash") == "cash"
        and info.get("clOrdId") in (None, "", client)
        and info.get("ordId", external) == external
        and info.get("side", side) == side
        and info.get("ordType", "limit") == "limit"
        and (not market.get("raw_id") or info.get("instId", market["raw_id"]) == market["raw_id"]),
        "contradictory OKX ownership or spot terms",
    )


def _okx_execution(row: dict[str, Any], now: int) -> dict[str, Any]:
    # The SDK timestamp (ts) is the fill record generation time. Order by
    # actual execution time without changing the SDK's pagination cursor.
    info = row["info"]
    recorded = integer(row["timestamp"])
    require(
        isinstance(info, dict)
        and info.get("tradeId", row["id"]) == row["id"]
        and info.get("ts", str(recorded)) in (str(recorded), recorded)
        and recorded <= now,
        "contradictory OKX fill evidence",
    )
    stamp = info.get("fillTime")
    if isinstance(stamp, str) and stamp.isascii() and stamp.isdecimal() and len(stamp) <= 15:
        stamp = int(stamp)
    require(type(stamp) is int and 0 < stamp <= recorded, "unproven OKX execution time")
    return row if stamp == recorded else dict(row, timestamp=stamp)


_GATE_EXECUTION_TIME = re.compile(r"([1-9][0-9]{0,18})(?:\.([0-9]{1,9}))?")


def _gate_execution(row: dict[str, Any]) -> dict[str, Any]:
    """Gate may supply a fractional millisecond which CCXT truncates."""
    info = row.get("info")
    if not isinstance(info, dict) or "create_time_ms" not in info:
        return row
    native = info["create_time_ms"]
    stamp = _GATE_EXECUTION_TIME.fullmatch(str(native)) if type(native) in (str, int) else None
    require(
        stamp is not None
        and str(info.get("id")) == row["id"]
        and str(info.get("order_id")) == row["order"],
        "invalid Gate execution time or identity",
    )
    assert stamp is not None
    ms = integer(row["timestamp"])
    fraction = stamp[2] or ""
    require(int(stamp[1]) == ms and len(fraction) <= 6, "contradictory Gate execution time")
    ns = int(fraction.ljust(6, "0"))
    if "create_time" in info:
        seconds = info["create_time"]
        other = (
            _GATE_EXECUTION_TIME.fullmatch(str(seconds)) if type(seconds) in (str, int) else None
        )
        require(other is not None, "invalid Gate execution seconds")
        assert other is not None
        fraction_seconds = other[2] or ""
        start = int(other[1]) * 10**9 + int(fraction_seconds.ljust(9, "0"))
        precision = 10 ** (9 - len(fraction_seconds))
        native_start = ms * 1_000_000 + ns
        native_end = native_start if fraction else native_start + 999_999
        require(
            native_start < start + precision and native_end >= start,
            "contradictory Gate execution seconds",
        )
    return dict(row, sub_ms_ns=ns) if fraction else row


def canonical_trade(raw: dict[str, Any], side: str, client: str) -> dict[str, Any]:
    """Keep the financial identity independent of optional CCXT envelope data."""
    require(
        raw.get("clientOrderId") in (None, client)
        and raw.get("client_id") in (None, client)
        and raw.get("order_id") in (None, raw["order"])
        and raw.get("trade_id") in (None, raw["id"])
        and raw.get("side") in (None, side)
        and raw.get("type") in (None, "limit")
        and raw.get("order_type") in (None, "limit"),
        "trade identity or terms conflict",
    )
    return dict(
        id=raw["id"],
        order=raw["order"],
        symbol=raw["symbol"],
        type="limit",
        side=side,
        timestamp=integer(raw["timestamp"]),
        **({"sub_ms_ns": integer(raw["sub_ms_ns"], 999_999)} if "sub_ms_ns" in raw else {}),
        amount=money(number(raw["amount"])),
        price=money(number(raw["price"])),
        cost=money(number(raw["cost"])),
        fees=_fees(raw),
    )


def _verify_archived(
    runtime: Runtime,
    key: str,
    order: dict[str, Any],
    client: str,
    trades: dict[str, list[dict[str, Any]]],
    now: int,
) -> None:
    """Age out only confirmed finals and match returned executions to durable receipts."""
    a = runtime.allocations[key]
    oid = order["id"]
    binding = a.bindings[oid]
    external = binding["external_id"]
    venue = a.market["venue"]
    bitfinex = venue == "bitfinex"
    posted, gross = number(order["filled"]), number(order["gross_cost"])
    require(
        runtime._past_order_history(a, oid, now)
        and runtime._external_owner(a, external) == (key, oid)
        and order["acknowledged"] is True
        and not order["unknown"]
        and engine.terminal(order)
        and (
            bitfinex
            or order["terminal_proven"] is True
            or venue == "kucoin"
            and binding.get("final_status") == "closed"
            and posted == number(order["amount"])
        ),
        "missing live or unconfirmed order",
    )
    amount = cost = engine.ZERO
    limit = number(order["price"])
    for raw in trades.pop(external, ()):
        trade = canonical_trade(raw, order["side"], client)
        if bitfinex:
            info = raw["info"]
            cid = info[11] if len(info) > 11 else None
            require(
                info[6] == "EXCHANGE LIMIT"
                and number(info[7]) == limit
                and (cid is None or (type(cid) is int and str(cid) == client)),
                "unproven historical Bitfinex execution",
            )
        else:
            price = number(trade["price"])
            require(
                raw["side"] == order["side"]
                and (price <= limit if order["side"] == "buy" else price >= limit),
                "changed historical execution terms",
            )
        require(
            trade["symbol"] == a.market["symbol"]
            and trade["order"] == external
            and trade["timestamp"] <= binding["final_ms"]
            and runtime.store.trade_digest(runtime._trade_key(a.market, trade["id"]))
            == identity(trade),
            "unproven historical execution",
        )
        amount += number(trade["amount"])
        cost += number(trade["cost"])
    if bitfinex:
        require(amount == posted and cost == gross, "incomplete historical Bitfinex executions")
    else:
        # A rolling match window can omit older executions of a proven
        # final order. Their durable cumulative stays intact.
        require(amount <= posted and cost <= gross, "excess historical executions")


def _retained_fills(
    runtime: Runtime,
    a: Allocation,
    order: dict[str, Any],
    external: str,
    rows: list[dict[str, Any]],
    created_ms: int,
    cutoff: int,
) -> list[dict[str, Any]]:
    """Read omitted executions only from the verified local journal."""
    key, oid = a.market["id"], order["id"]
    require(
        a.bindings[oid]["external_id"] == external
        and runtime._external_owner(a, external) == (key, oid),
        "unbound historical execution prefix",
    )
    visible = {trade["id"] for trade in rows}
    retained = list(rows)
    for fill in a.state["fills"]:
        tid = fill["trade_id"]
        if fill["order_id"] != oid or tid in visible:
            continue
        record = runtime.store.lookup(runtime._trade_key(a.market, tid))
        if record is None or record["input"]["type"] != "fill":
            raise ValueError("missing fill receipt")
        receipt = record["input"]
        trade = receipt["trade"]
        require(
            receipt["market"] == key
            and trade["id"] == tid
            and trade["order"] == external
            and created_ms <= integer(trade["timestamp"]) < cutoff,
            "missing execution inside retention",
        )
        retained.append(trade)
    return retained


def _kucoin_retained_fills(
    runtime: Runtime,
    a: Allocation,
    order: dict[str, Any],
    row: dict[str, Any],
    rows: list[dict[str, Any]],
    now: int,
) -> list[dict[str, Any]]:
    info = row.get("info")
    cutoff = now - kucoin_history.FILL_RETENTION_MS
    if (
        not isinstance(info, dict)
        or type(created := info.get("createdAt")) is not int
        or not 0 < created < cutoff
        or sum((number(t["amount"]) for t in rows), engine.ZERO) >= number(row["filled"])
    ):
        return rows
    kucoin_history.validate_order(row, a.market["raw_id"])
    kucoin_history.derived_average(row)
    fees = _fees(row)
    require(
        len(fees) == 1
        and fees[0]["currency"] == info.get("feeCurrency")
        and number(fees[0]["cost"]) == number(info.get("fee")),
        "missing or contradictory KuCoin cumulative fee",
    )
    return _retained_fills(runtime, a, order, row["id"], rows, created, cutoff)


def _bingx_retained_fills(
    runtime: Runtime,
    a: Allocation,
    order: dict[str, Any],
    row: dict[str, Any],
    rows: list[dict[str, Any]],
    observed_ms: int,
) -> list[dict[str, Any]]:
    # For scoped reads observed_ms can predate the actual request. Reusing
    # that earlier cutoff only makes the permitted prefix more conservative.
    cutoff = observed_ms - bingx_history.LOOKBACK_MS + 1
    info = row.get("info")
    created = row.get("timestamp")
    if (
        not isinstance(info, dict)
        or type(created) is not int
        or not 0 < created < cutoff
        or sum((number(t["amount"]) for t in rows), engine.ZERO) >= number(row["filled"])
    ):
        return rows
    require(
        str(info.get("time")) == str(created)
        and info.get("symbol") == a.market["raw_id"]
        and str(info.get("orderId")) == row["id"]
        and number(info.get("executedQty")) == number(row["filled"])
        and number(info.get("cummulativeQuoteQty", info.get("Z"))) == number(row.get("cost")),
        "missing or contradictory BingX cumulative evidence",
    )
    return _retained_fills(runtime, a, order, row["id"], rows, created, cutoff)


def plan(
    runtime: Runtime, snapshot: dict[str, Any], allocations: list[tuple[str, Allocation]]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Only a complete invented snapshot can produce a settlement plan."""
    require(
        snapshot.get("source") != "private_rest" and snapshot["complete"] is True,
        "missing complete account",
    )
    reports, actual, open_clients, _ = _check(runtime, snapshot, allocations, runtime.now)
    scope = pool(snapshot)
    proof = {
        "type": "reconcile",
        "source": "synthetic_account",
        "complete": True,
        "quote_balances": {scope: money(actual[scope])},
        "base_balances": {k: money(v) for k, v in actual.items() if k not in runtime.funds},
        "open_clients": open_clients,
        "unowned_orders": [],
    }
    return reports, proof


def inspect_private(
    runtime: Runtime,
    snapshot: dict[str, Any],
    allocations: list[tuple[str, Allocation]],
    now: int,
    read_scope: tuple[int, tuple[str, ...]] | None,
) -> dict[str, Any]:
    """An incomplete account observation can only describe consistency at this sequence."""
    require(
        snapshot.get("source") == "private_rest"
        and snapshot.get("complete") is False
        and snapshot.get("stream_degraded") is False
        and integer(snapshot["stream_epoch"]) > 0
        and "ccxt_fixture" not in snapshot,
        "expected private observation",
    )
    if read_scope is None:
        require(
            not {"since", "read_symbols"}.intersection(snapshot),
            "expected full private observation",
        )
    else:
        since, symbols = read_scope
        require(
            integer(snapshot["since"]) == since < integer(snapshot["revision"])
            and snapshot["read_symbols"] == list(symbols),
            "changed private inspection scope",
        )
    reports, _, _, stable = _check(runtime, snapshot, allocations, now, inspecting=True)
    fills = [trade for report in reports for trade in report["trades"]]
    return {
        "venue": snapshot["venue"],
        "sequence": runtime.store.sequence,
        "epoch": snapshot["stream_epoch"],
        "revision": snapshot["revision"],
        "complete": False,
        "read_symbols": snapshot.get("read_symbols"),
        "open_orders": len(snapshot["open"]),
        "closed_orders": len(snapshot["closed"]),
        "executions": len(snapshot["trades"]),
        "new_executions": len(fills),
        "execution_digest": identity(fills),
        **{field: True for field in PENDING_INVENTORY_FIELDS.values() if field in snapshot},
        "unchanged": stable and not reports,
    }


def _check(
    runtime: Runtime,
    snapshot: dict[str, Any],
    allocations: list[tuple[str, Allocation]],
    now: int,
    *,
    inspecting: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Fraction], list[str], bool]:
    """Check the same balances, ownership, locks and executions for both paths."""
    scope = pool(snapshot)
    revision = integer(snapshot["revision"])
    delta = "since" in snapshot
    inventory = PENDING_INVENTORY_FIELDS.get(snapshot["venue"])
    pending_proofs = snapshot.keys() & PENDING_INVENTORY_FIELDS.values()
    scans_orders = not delta or (
        snapshot["venue"] in SCOPED_INVENTORY_VENUES and "read_symbols" in snapshot
    )
    if inventory is not None and scans_orders and (pending_proofs or "stream_epoch" in snapshot):
        require(
            pending_proofs == {inventory} and snapshot[inventory] is True,
            "missing or conflicting conditional inventory proof",
        )
    else:
        require(not pending_proofs, "unexpected conditional inventory proof")
    if delta and not inspecting:
        since = integer(snapshot["since"])
        require(
            since == runtime.account_revisions.get(scope) and since <= revision,
            "account revision gap",
        )
    # A private hint identifies which markets to re-read, never which
    # individual orders or trades can be omitted. Re-prove the complete
    # history of those symbols, including the committed fill prefix.
    covered: set[str] | None = None
    if "read_symbols" in snapshot:
        symbols = snapshot["read_symbols"]
        require(
            delta
            and (inspecting or snapshot.get("ccxt_fixture") is True)
            and type(symbols) is list
            and 0 < len(symbols) <= 20_000
            and all(type(s) is str and s.endswith("/USDT") for s in symbols)
            and symbols == sorted(set(symbols)),
            "invalid private account scope",
        )
        covered = set(symbols)
        require(
            all(
                o["symbol"] in covered
                for group in ("open", "closed", "trades")
                for o in snapshot[group]
            ),
            "private account scope mismatch",
        )
    expected = {scope: runtime.funds[scope]}
    actual: dict[str, Fraction] = {}
    new: list[tuple[FillTime, dict[str, Any], str, Fraction, Fraction]] = []
    final: list[dict[str, Any]] = []
    open_clients: list[str] = []
    name = scope
    balances = snapshot["balances"]
    require("USDT" in balances, "missing allocated quote balance")
    frozen: dict[str, Fraction] = {}
    currencies = tuple(balances)
    for start in range(0, len(currencies), 32):
        private.balances(balances, currencies[start : start + 32])
    for currency, observation in balances.items():
        total = number(observation["total"])
        used = number(observation["used"])
        free = number(observation["free"])
        require(used >= 0 and free >= 0 and total == used + free, "contradictory account balance")
        if used:
            frozen[currency] = used
        if currency == "USDT" or total:
            actual[name if currency == "USDT" else name + ":" + currency] = total

    # Resolve only the reported rows. For an uninterrupted delta we can
    # prove every omitted order and its lock in the same pass over bindings.
    reported: set[str] = set()
    lookup_ids: set[str] = set()
    for group in ("open", "closed"):
        for row in snapshot[group]:
            client_id = row.get("clientOrderId")
            if client_id is None:
                lookup_ids.add(row["id"])
            elif delta and covered is None:
                reported.add(client_id)
    reported_orders = covered is None and bool(reported or lookup_ids)
    owned: dict[str, tuple[str, dict[str, Any]]] = {}
    by_exchange: dict[str, str] = {}
    known_clients: set[str] = set()
    unchanged: list[str] = []
    unfilled: dict[tuple[str, str], int] = {}
    stable = True
    for key, a in allocations:
        market, state, bindings = a.market, a.state, a.bindings
        require(pool(market) == scope, "allocation belongs to another account")
        quote_cash = state["quote_cash"]
        if quote_cash != "0":
            expected[scope] += number(quote_cash)
        held = engine.owned_base(state)
        if held:
            expected[scope + ":" + market["base"]] = held
        whole_market = not delta or (covered is not None and market["symbol"] in covered)
        venue = market["venue"]
        for order in state["orders"]:
            b = bindings[order["id"]]
            if not b["attempted"]:
                continue
            if inspecting and (
                b["external_id"] is None
                or b["cancel_attempted"]
                or not order["acknowledged"]
                or order["unknown"]
                or order["terminal_amount"] is not None
                and not engine.terminal(order)
            ):
                stable = False
            client_id = b["client_id"]
            scoped = wire_id(venue, client_id)
            if scoped in known_clients:
                raise ValueError("duplicate scoped client identity")
            known_clients.add(scoped)
            if lookup_ids and b["external_id"] is not None:
                require(b["external_id"] not in by_exchange, "duplicate external order")
                by_exchange[b["external_id"]] = scoped
            if whole_market or (
                reported_orders
                and (scoped in reported or (lookup_ids and b["external_id"] in lookup_ids))
            ):
                owned[scoped] = (key, order)
                continue
            if not (
                b["external_id"] is not None
                and order["acknowledged"]
                and not order["unknown"]
                and not b["cancel_attempted"]
            ):
                raise ValueError("missing response to an attempted order")
            if order["side"] == "buy" and order["filled"] == "0" and not order["terminal_proven"]:
                # The same unfilled amount and absent terminal proof give the
                # same terminal decision. Check the first row of each group.
                terms = order["amount"], order["price"]
                count = unfilled.get(terms, 0)
                if not count and engine.terminal(order):
                    continue
                unfilled[terms] = count + 1
                unchanged.append(client_id)
            elif not engine.terminal(order):
                unchanged.append(client_id)
                remaining = number(order["amount"])
                if order["filled"] != "0":
                    remaining -= number(order["filled"])
                if order["side"] == "buy":
                    frozen["USDT"] -= remaining * number(order["price"])
                else:
                    frozen[market["base"]] -= remaining

    delta = delta and covered is None
    trades: dict[str, list[dict[str, Any]]] = defaultdict(list)
    ids: set[tuple[str, str]] = set()
    for trade in snapshot["trades"]:
        require("sub_ms_ns" not in trade, "unexpected supplied fractional fill time")
        parsed = private.trades([trade], trade["symbol"], 1)[0]
        require(
            parsed.order_id is not None and (parsed.symbol, parsed.trade_id) not in ids,
            "duplicate or unowned trade",
        )
        ids.add((parsed.symbol, parsed.trade_id))
        if snapshot["venue"] == "okx" and trade.get("info") is not None:
            trade = _okx_execution(trade, now)
        elif snapshot["venue"] == "gate" and (inspecting or snapshot.get("ccxt_fixture") is True):
            trade = _gate_execution(trade)
        trades[trade["order"]].append(trade)
    seen: set[str] = set()
    for group in ("open", "closed"):
        for row in snapshot[group]:
            parsed_order = private.orders([row], row["symbol"], 1)[0]
            external = parsed_order.order_id
            require(
                external not in seen
                and parsed_order.status is not None
                and (parsed_order.status == "open") == (group == "open"),
                "invalid order coverage",
            )
            seen.add(external)
            if parsed_order.client_id is None:
                require(external in by_exchange, "missing first client identity")
                client = by_exchange[external]
            else:
                client = parsed_order.client_id
            matched = owned.pop(client, None)
            if matched is None:
                raise ValueError("unknown or duplicate account order")
            key, order = matched
            a = runtime.allocations[key]
            b = a.bindings[order["id"]]
            if snapshot["venue"] == "okx" and row.get("info") is not None:
                _okx_evidence(row, a.market, client, order["side"], external)
            require(
                b["external_id"] in (None, external)
                and runtime._external_owner(a, external) in (None, (key, order["id"])),
                "exchange identity changed",
            )
            amount, limit = number(order["amount"]), number(order["price"])
            require(
                row["symbol"] == a.market["symbol"]
                and row.get("client_id") in (None, client)
                and row.get("order_type") in (None, "limit")
                and row["side"] == order["side"]
                and row["type"] == "limit"
                and (row["price"] == order["price"] or number(row["price"]) == limit)
                and (row["amount"] == order["amount"] or number(row["amount"]) == amount),
                "changed order terms",
            )
            # Both inputs are validated. Reuse identical literals, retaining
            # exact comparisons for different scales and changed quantities.
            filled = posted = number(order["filled"])
            if row["filled"] != order["filled"]:
                filled = number(row["filled"])
                require(posted <= filled, "invalid account cumulative")
            if parsed_order.remaining is not None:
                require(
                    (not filled and row["remaining"] == order["amount"])
                    or number(row["remaining"]) == amount - filled,
                    "contradictory order remainder",
                )
            terminal = engine.terminal(order)
            if terminal and snapshot["venue"] == "kucoin" and "final_status" in b:
                require(row["status"] == b["final_status"], "changed KuCoin final status")
            if group == "open":
                require(
                    not terminal and filled < amount,
                    "open contradicts terminal",
                )
                open_clients.append(b["client_id"])
                buying = order["side"] == "buy"
                if buying and not filled:
                    terms = order["amount"], order["price"]
                    unfilled[terms] = unfilled.get(terms, 0) + 1
                else:
                    asset = "USDT" if buying else a.market["base"]
                    outstanding = amount - filled if filled else amount
                    frozen[asset] -= outstanding * limit if buying else outstanding
            else:
                require(filled <= amount, "invalid account cumulative")
            if row["status"] == "closed":
                require(filled == amount, "incomplete closed order")
            if row["status"] == "rejected":
                require(filled == 0, "rejected order with execution")
            rows = trades.pop(external, [])
            if posted and "stream_epoch" in snapshot and not delta:
                if snapshot["venue"] == "kucoin" and group == "closed":
                    rows = _kucoin_retained_fills(runtime, a, order, row, rows, now)
                elif snapshot["venue"] == "bingx":
                    rows = _bingx_retained_fills(
                        runtime, a, order, row, rows, integer(snapshot["stream_observed_ms"])
                    )
            if row.get("fee") is not None or row.get("fees") not in (None, []):
                # Compare a supplied cumulative fee against each settled
                # currency, including the durable prefix of an incremental read.
                charges: dict[str, Fraction] = defaultdict(Fraction)
                if delta and posted:
                    codes = {"BASE": a.market["base"], "QUOTE": "USDT"}
                    for fill in a.state["fills"]:
                        if fill["order_id"] == order["id"]:
                            for f in fill["fees"]:
                                charges[codes[f["currency"]]] += number(f["amount"])
                for execution in rows or ():
                    for f in _fees(execution):
                        charges[f["currency"]] += number(f["cost"])
                for f in _fees(row):
                    require(f["currency"] in ("USDT", a.market["base"]), "unsupported order fee")
                    charges[f["currency"]] -= number(f["cost"])
                require(not any(charges.values()), "order fee conflict")
            if row.get("cost") is not None or row.get("average") is not None:
                cost = number(order["gross_cost"]) if delta else engine.ZERO
                if rows:
                    cost += sum((number(t["cost"]) for t in rows), engine.ZERO)
                require(
                    row.get("cost") is None or number(row["cost"]) == cost, "order cost conflict"
                )
                require(
                    row.get("average") is None or number(row["average"]) * filled == cost,
                    "order average conflict",
                )
            needs_report = (
                (key, order["id"]) in runtime._by_order
                or (
                    snapshot["complete"]
                    and group == "closed"
                    and snapshot["venue"] in ("bitfinex", "kucoin")
                    and "final_ms" not in b
                )
                if terminal
                else group == "closed" or not order["acknowledged"] or order["unknown"]
            )
            # Coverage, binding, terms and locks have all been checked. There
            # is no execution history to reconcile for an untouched order.
            if not rows and not filled and not posted and not needs_report:
                continue
            report = {
                "type": "observation",
                "response": "receipt",
                "market": key,
                "client_id": b["client_id"],
                "order_id": order["id"],
                "external_id": external,
                "complete": snapshot["complete"],
                "status": row["status"],
                "filled": money(filled),
                "trades": [],
            }
            # The committed cumulative is the exact prefix for an uninterrupted
            # delta. Full recovery must independently re-prove that prefix.
            cumulative = known = posted if delta else engine.ZERO
            for raw in sorted(rows or (), key=lambda t: fill_sort_key(fill_time(t))):
                side = order["side"]
                if snapshot["venue"] == "okx" and raw.get("info") is not None:
                    _okx_evidence(raw, a.market, client, side, external)
                trade = canonical_trade(raw, side, client)
                qty = number(trade["amount"])
                price = number(trade["price"])
                gross = qty * price
                require(
                    trade["symbol"] == row["symbol"] and number(trade["cost"]) == gross,
                    "invalid settlement terms",
                )
                require(
                    price <= limit if side == "buy" else price >= limit,
                    "execution outside limit",
                )
                cumulative += qty
                saved = runtime.store.trade_digest(runtime._trade_key(a.market, trade["id"]))
                if saved is not None:
                    require(
                        not delta and saved == identity(trade),
                        "repeated or changed committed trade",
                    )
                    known += qty
                    continue
                position = fill_time(trade)
                require(
                    not terminal
                    and position[0] <= now
                    and follows_fill(position, (a.last_fill_ms, a.last_fill_sub_ms_ns)),
                    "unproven fill ordering",
                )
                buying = side == "buy"
                base_asset = a.market["base"]
                base = name + ":" + base_asset
                base_change = qty if buying else -qty
                quote_fee = engine.ZERO
                for fee in trade["fees"]:
                    charge = number(fee["cost"])
                    require(
                        charge >= 0 and fee["currency"] in ("USDT", base_asset),
                        "unsupported settlement currency",
                    )
                    if fee["currency"] == "USDT":
                        quote_fee += charge
                    else:
                        base_change -= charge
                # Reject impossible ledger amounts within this venue's preflight.
                # Matching aggregate balances do not prove each fill is valid.
                require(not buying or base_change > 0, "nonpositive net BUY quantity")
                engine._exact(qty, a.context.base_quantum)
                engine._exact(base_change, a.context.base_quantum)
                engine._exact(gross, a.context.quote_quantum)
                engine._exact(quote_fee, a.context.quote_quantum)
                new.append(
                    (
                        position,
                        {
                            **report,
                            "status": "open" if cumulative < filled else row["status"],
                            "filled": money(cumulative),
                            "trades": [trade],
                        },
                        base,
                        base_change,
                        -gross - quote_fee if buying else gross - quote_fee,
                    )
                )
            require(known == posted and cumulative == filled, "incomplete account trade history")
            if terminal:
                require(group == "closed" and posted == filled, "changed terminal execution")
            # Recovery may find a durable final fill just before its report commit.
            if posted == filled and needs_report:
                final.append(report)

    if (
        owned
        and snapshot["venue"] in ("bitfinex", "htx", "kucoin")
        and "stream_epoch" in snapshot
        and not delta
    ):
        # Only the writer may discharge these obligations. A scoped hint
        # or an empty venue response is never itself a terminal report.
        for client, (key, order) in owned.items():
            _verify_archived(runtime, key, order, client, trades, now)
    else:
        require(not owned, "unresolved attempted order")
    # Preserve reported rows first and allocation order for the omitted suffix.
    open_clients.extend(unchanged)
    # Rebuild the current lock from this account's proven orders. Only reduce
    # a Fraction once per shared denominator, including nondecimal scales.
    totals: dict[int, int] = {}
    for (amount_text, limit_text), count in unfilled.items():
        if (
            type(amount_text) is type(limit_text) is str
            and len(amount_text) <= 128
            and len(limit_text) <= 128
        ):
            numerator, scale = _lock_ratio(amount_text, limit_text)
        else:
            numerator, scale = _lock_ratio.__wrapped__(amount_text, limit_text)
        totals[scale] = totals.get(scale, 0) + numerator * count
    for scale, numerator in totals.items():
        frozen["USDT"] -= Fraction(numerator, scale)
    require(not any(frozen.values()), "unexplained account locks")
    require(not trades, "unattributed account trades")
    reports = []
    latest: dict[str, FillTime] = {}
    for position, row, base, base_change, quote_change in sorted(
        new, key=lambda item: fill_sort_key(item[0])
    ):
        key = row["market"]
        previous = latest.get(key)
        require(previous is None or follows_fill(position, previous), "unproven fill ordering")
        # A later execution cannot fund an earlier fill or its fees. Check
        # the same chronological prefixes that the owner will commit.
        base_balance = expected.get(base, engine.ZERO) + base_change
        quote_balance = expected[name] + quote_change
        require(base_balance >= 0 and quote_balance >= 0, "execution overdraws allocated balance")
        expected[base], expected[name] = base_balance, quote_balance
        latest[key] = position
        reports.append(row)
    require(
        {k: v for k, v in expected.items() if v or k in runtime.funds} == actual,
        "allocated account balance drift",
    )
    return reports + final, actual, open_clients, stable
