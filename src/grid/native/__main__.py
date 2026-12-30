"""Finite native-runtime operations and bounded, public-only CCXT collection."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from grid.exchange.ccxt_transport import HTTPWire
from grid.exchange.models import ReadError
from grid.instruments import instrument_exclusion
from grid.native.connection import (
    Budget,
    PublicBoundary,
    PublicClient,
    RuntimeOwner,
    market_observation,
)
from grid.native.owner import NativeError, Owner, load_configuration


async def collect(
    owner: RuntimeOwner,
    history_pages: int,
    requests: int,
    *,
    stream_proxies: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Discover complete catalogues; backfill is bounded and never fabricates readiness."""
    if not 0 <= history_pages <= 100 or not 1 <= requests <= 256:
        raise NativeError("public collection bounds exceeded")
    deadline = time.monotonic() + 900
    managed = {m["market"] for m in (await owner.call({"type": "status"}))["markets"]}

    async def venue(row: dict[str, Any]) -> dict[str, Any]:
        transport = {"wire": HTTPWire(stream_proxies)} if stream_proxies else {}
        client = PublicClient(row["id"], owner.call, Budget(requests=requests), **transport)
        stream = None
        counts: Counter[str] = Counter()
        result: dict[str, Any] = {"venue": row["id"], "complete_catalogue": False}
        try:
            async with asyncio.timeout(max(0, deadline - time.monotonic())):
                catalogue = await client.markets()
                counts["catalogue"] = len(catalogue)
                ready: list[dict[str, Any]] = []
                at = time.time_ns() // 1_000_000
                for symbol in sorted(catalogue):
                    try:
                        market = market_observation(
                            row["id"],
                            row["account"],
                            catalogue[symbol],
                            client.client.precisionMode,
                            at,
                        )
                    except (ReadError, ValueError, ArithmeticError) as error:
                        reason = (
                            error.failure.value
                            if isinstance(error, ReadError)
                            else type(error).__name__
                        )
                        counts["rejected_" + reason] += 1
                        await owner.call(
                            {
                                "type": "audit",
                                "kind": "catalogue_row_refused",
                                "venue": row["id"],
                                "symbol": symbol,
                                "reason": reason,
                                "observation": catalogue[symbol],
                            }
                        )
                        continue
                    if market is None:
                        # A newly flagged product can already own orders or inventory.
                        # Revoke its BUY selection without refreshing executable rules.
                        raw = catalogue[symbol]
                        key = f"{row['id']}:{symbol}"
                        base = raw.get("base")
                        if (
                            key in managed
                            and raw.get("spot") is True
                            and raw.get("contract") is not True
                            and raw.get("quote") == "USDT"
                            and isinstance(base, str)
                            and symbol == raw.get("symbol") == f"{base}/USDT"
                            and instrument_exclusion(row["id"], base, raw)
                        ):
                            await owner.call(
                                {
                                    "type": "market",
                                    "market": {
                                        "id": key,
                                        "venue": row["id"],
                                        "account": row["account"],
                                        "symbol": symbol,
                                        "base": base,
                                        "asset": base,
                                        "quote": "USDT",
                                        "spot": True,
                                        "leveraged": True,
                                        "eligible": False,
                                        "observed_ms": at,
                                    },
                                }
                            )
                        counts["filtered"] += 1
                        continue
                    admission = await owner.call({"type": "market", "market": market})
                    if admission["accepted"] is not True:
                        counts["filtered"] += 1
                        continue
                    counts["active_spot_usdt_candidates"] += 1
                    counts[market["readiness"]] += 1
                    if market["eligible"]:
                        ready.append(market)
                result["complete_catalogue"] = True
                if stream_proxies is not None and ready and history_pages:
                    from grid.exchange.market_stream import PublicMarketStream
                    from grid.exchange.models import map_market

                    def meter(attempts: int, size: int) -> None:
                        if (
                            client.requests + attempts > client.budget.requests
                            or client.bytes + size > client.budget.bytes
                            or time.monotonic() >= deadline
                        ):
                            raise PublicBoundary("public collection budget exhausted")
                        client.requests += attempts
                        client.bytes += size

                    stream = PublicMarketStream(
                        row["id"],
                        {
                            m["symbol"]: map_market(
                                catalogue[m["symbol"]],
                                row["id"],
                                client.client.precisionMode,
                                1,
                                time.monotonic_ns(),
                            )
                            for m in ready[:history_pages]
                        },
                        proxies=stream_proxies,
                        meter=meter,
                        max_age_ms=owner.configuration["book_age_ms"],
                    )
                # Warmup selection is alphabetical, never based on future PnL.
                # Remaining markets stay explicitly without ranking history.
                for market in ready[:history_pages]:
                    at = time.time_ns() // 1_000_000
                    if stream is not None:
                        from grid.live.feed import book_event

                        symbol = market["symbol"]
                        hour = 3600000
                        end = at // hour * hour
                        page = await stream.bars(symbol, end - 100 * hour)
                        await owner.call(
                            dict(type="ohlcv", market=market["id"], observed_ms=at, rows=page)
                        )
                        counts["history_pages"] += 1
                        book = await stream.book(symbol)
                        await owner.call(
                            book_event(
                                stream.markets[symbol], book, time.time_ns() // 1000000, stream.age
                            )
                        )
                        counts["books"] += 1
                        continue
                    bars = await client.bars(market["symbol"], at - 30 * 86400000)
                    await owner.call(
                        {"type": "ohlcv", "market": market["id"], "observed_ms": at, "rows": bars}
                    )
                    counts["history_pages"] += 1
                    book = await client.book(market["symbol"])
                    bids, asks = book.get("bids") or [], book.get("asks") or []
                    if bids and asks:
                        await owner.call(
                            {
                                "type": "book",
                                "market": market["id"],
                                "bid": str(bids[0][0]),
                                "ask": str(asks[0][0]),
                                "observed_ms": time.time_ns() // 1_000_000,
                            }
                        )
                        counts["books"] += 1
        except (PublicBoundary, TimeoutError, Exception) as error:
            result["failure"] = type(error).__name__
            await owner.call(
                {
                    "type": "audit",
                    "kind": "collection_refused",
                    "venue": row["id"],
                    "error": type(error).__name__,
                }
            )
        finally:
            try:
                if stream is not None:
                    counts.update(stream.calls)
                    await stream.close()
            finally:
                await client.close()
        result.update(
            counts=dict(counts), http_attempts=client.requests, response_bytes=client.bytes
        )
        return result

    # One client per venue, one financial writer. SDK calls within a venue serialize.
    venues = await asyncio.gather(*(venue(row) for row in owner.configuration["venues"]))
    status = await owner.call({"type": "rank", "now_ms": time.time_ns() // 1_000_000})
    return {
        "schema": "grid-native-public-report-v1",
        "live_enabled": False,
        "venues": venues,
        "market_count": status["market_count"],
        "selected_count": status["selected_count"],
        "history_waiting": status["history_waiting"],
        "sequence": status["sequence"],
        "running": status["running"],
        "recovery_hold": status["recovery_hold"],
    }


async def run(args: argparse.Namespace) -> Any:
    owner = Owner(
        args.library.resolve(), args.state.resolve(), load_configuration(args.config.resolve())
    )
    try:
        if args.operation == "collect":
            return await collect(owner, args.history_pages_per_venue, args.requests_per_venue)
        if args.operation in {"backup", "verify-backup"}:
            return await owner.call(
                {
                    "type": args.operation.replace("-", "_"),
                    "directory": str(args.destination.resolve()),
                }
            )
        if args.operation == "import-history":
            return await owner.call(
                {
                    "type": "import_history",
                    "market": args.market,
                    "path": str(args.source.resolve()),
                    "sha256": args.sha256,
                    "begin_ms": args.begin_ms,
                    "end_ms": args.end_ms,
                    "observed_ms": time.time_ns() // 1_000_000,
                }
            )
        if args.operation == "pause":
            status = await owner.call({"type": "status"})
            return await owner.call(
                {
                    "type": "pause",
                    "actor": args.actor,
                    "reason": args.reason,
                    "expected_sequence": status["sequence"],
                }
            )
        return await owner.call({"type": args.operation})
    finally:
        await owner.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gridctl native")
    parser.add_argument("--library", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    commands = parser.add_subparsers(dest="operation", required=True)
    commands.add_parser("status")
    commands.add_parser("checkpoint")
    pause = commands.add_parser("pause")
    pause.add_argument("--actor", required=True)
    pause.add_argument("--reason", required=True)
    for name in ("backup", "verify-backup"):
        commands.add_parser(name).add_argument("destination", type=Path)
    history = commands.add_parser("import-history")
    history.add_argument("--market", required=True)
    history.add_argument("--source", type=Path, required=True)
    history.add_argument("--sha256", required=True)
    history.add_argument("--begin-ms", type=int, required=True)
    history.add_argument("--end-ms", type=int, required=True)
    public = commands.add_parser(
        "collect", help="bounded public requests; never account access or orders"
    )
    public.add_argument("--history-pages-per-venue", type=int, default=1)
    public.add_argument("--requests-per-venue", type=int, default=256)
    try:
        result = asyncio.run(run(parser.parse_args(argv)))
        print(json.dumps(result, indent=2, allow_nan=False))
        if isinstance(result, dict) and result.get("schema") == "grid-native-public-report-v1":
            return (
                0
                if all(
                    row["complete_catalogue"] and "failure" not in row for row in result["venues"]
                )
                else 1
            )
        return 0
    except (NativeError, PublicBoundary, Exception) as error:
        print(
            f"native operation failed: {type(error).__name__}; retained binary state",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
