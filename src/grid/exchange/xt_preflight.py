"""XT spot checks between verified account binding and execution authority.

No caller-supplied approvals, paper assumptions or order probes. Reviews live
only in the private session. History can corroborate an omitted order mode,
never establish current product access, fees, funding or send permission.
"""

from __future__ import annotations

import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from grid.exchange.models import map_market
from grid.live.config import Rules, number
from grid.live.feed import _limits, activity_confirmed
from grid.live.store import identity

type Row = dict[str, Any]


def paper_command(command: Row) -> bool:
    return any(key.startswith(("paper_", "invented_")) for key in command)


@dataclass(frozen=True, slots=True)
class XTProduct:
    """From the trusted account binder only, scoped to one approved spot product."""

    account: str
    market_digest: str
    observed_ms: int
    rules_age_ms: int
    activity_ms: int | None = None


@dataclass(frozen=True, slots=True)
class Review:
    product: XTProduct
    tag: str
    rules: Rules
    reviewed_ms: int
    expires_ms: int
    deadline_ns: int

    def check(self, account: str, market: Row, command: Row) -> None:
        now = time.time_ns() // 1_000_000
        if (
            self.product.account != account
            or command.get("xt_review") != self.tag
            or command.get("raw_id") != market.get("id")
            or command.get("symbol") != market.get("symbol")
            or paper_command(command)
            or not self.reviewed_ms <= now < self.expires_ms
            or time.monotonic_ns() >= self.deadline_ns
            or identity(market) != self.product.market_digest
        ):
            raise PermissionError("stale or misbound XT market review")
        price, amount = number(command["price"]), number(command["amount"])
        if (
            command.get("side") not in ("buy", "sell")
            or not self.rules.fits(price, amount)
            or command["side"] == "buy"
            and self.rules.minimum(price) != amount
        ):
            raise PermissionError("unverified XT LIMIT size or price")


def _history_time(rows: list[Row], state: int, now: int) -> int:
    # The scoped private page has already passed the raw XT and unified
    # order checks, including exact symbol, LIMIT/GTC, side and quantities.
    latest: dict[str, int] = {}
    seen: set[str] = set()
    clients: set[str] = set()
    for row in rows:
        info = row["info"]
        client = row.get("clientOrderId")
        stamp = info.get("time")
        updated = info.get("updatedTime", stamp)
        if (
            row["id"] in seen
            or (client and client in clients)
            or info["state"] != "FILLED"
            or type(stamp) is not int
            or type(updated) is not int
            or not 0 < stamp <= updated <= now
            or row.get("timestamp") != stamp
        ):
            raise ValueError("contradictory XT spot history")
        seen.add(row["id"])
        if client:
            clients.add(client)
        if stamp >= state:
            side = row["side"]
            latest[side] = max(latest.get(side, 0), stamp)
    if latest.keys() != {"buy", "sell"}:
        raise PermissionError("unconfirmed XT LIMIT/GTC on both sides")
    return min(latest.values())


async def review(
    product: XTProduct,
    account: str,
    market: Row,
    mode: int,
    history: Callable[[], Awaitable[list[Row]]],
) -> tuple[Review, Row]:
    start_ns = time.monotonic_ns()
    now = time.time_ns() // 1_000_000
    at, age = product.observed_ms, product.rules_age_ms
    info = market["info"]
    if (
        product.account != account
        or type(at) is not int
        or type(age) is not int
        or not 0 <= now - at < age
        or product.market_digest != identity(market)
        or any(
            type(info.get(k)) is not int or info[k] <= 0
            for k in ("id", "baseCurrencyId", "quoteCurrencyId", "stateTime")
        )
        or info["baseCurrencyId"] == info["quoteCurrencyId"]
        or info["stateTime"] > at
    ):
        raise PermissionError("unverified XT account product or catalogue")
    obs = map_market(market, "xt", mode, 1, start_ns)
    if (
        info.get("type") != "normal"
        or "plates" not in info
        or "tags" not in info
        or obs.base_id.upper() != obs.base
    ):
        raise PermissionError("unverified XT product classifiers")
    rules, extra = _limits(obs, market, {}, at, paper=False, defer_xt_permissions=True)
    if "window_start_ms" in extra:
        if not activity_confirmed(
            "xt", at, extra["window_start_ms"], extra["window_delay_ms"], product.activity_ms
        ):
            raise PermissionError("unverified XT opening restrictions")
        extra["window_activity_ms"] = product.activity_ms
    source, expires = "catalogue", at + age
    if extra.pop("xt_permissions_pending", False):
        rows = await history()
        stamp = _history_time(rows, info["stateTime"], time.time_ns() // 1_000_000)
        expires = min(expires, stamp + age)
        source = "account_spot_history"
    deadline = start_ns + (expires - now) * 1_000_000
    reviewed = time.time_ns() // 1_000_000
    if (
        not now <= reviewed < expires
        or time.monotonic_ns() >= deadline
        or identity(market) != product.market_digest
    ):
        raise PermissionError("expired or changed XT evidence")
    result = Review(product, secrets.token_hex(16), Rules(rules), reviewed, expires, deadline)
    # No account history, raw reply or mutable reference to internal rules.
    return result, dict(
        venue="xt",
        account=account,
        symbol=obs.symbol,
        raw_id=obs.raw_id,
        observed_ms=at,
        expires_ms=expires,
        xt_review=result.tag,
        permission_source=source,
        rules=rules,
        **extra,
    )
