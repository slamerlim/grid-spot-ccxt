"""Local Python trading-engine operations; exchange orders remain disabled."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from grid.live.minute_history import DEFAULT_ROOT
from grid.live.owner import LiveError, Owner, load_configuration
from grid.live.store import RECORD_LIMIT, Store, decode

if TYPE_CHECKING:
    from grid.live.supervisor import AccountAttachment


async def run(args: argparse.Namespace, *, attach_accounts: AccountAttachment | None = None) -> Any:
    if attach_accounts is not None and args.operation != "supervise":
        raise LiveError("account attachment requires the supervised paper command")
    if args.operation == "verify-backup":
        return Store.verify(args.destination.resolve(), True)
    directory = args.state.resolve()
    if args.operation == "restore":
        from grid.live.store import restore

        return restore(args.source.resolve(), directory)
    if (
        args.operation == "supervise"
        and args.resume_after_reboot
        and (
            not (directory / "transactions.bin").is_file()
            or not (args.workspace / "venue.bin").is_file()
        )
    ):
        raise LiveError("automatic reboot recovery requires existing journal and workspace")
    events = None
    if args.operation == "replay":
        if directory.exists() and any(directory.iterdir()):
            raise LiveError("replay requires a fresh exclusive state directory")
        if args.events.stat().st_size > RECORD_LIMIT:
            raise LiveError("binary replay input exceeds bound")
        events = decode(args.events.read_bytes())
        if not isinstance(events, list) or len(events) > 100000:
            raise LiveError("bounded binary event array required")
        allowed = {
            "market",
            "mr_minutes",
            "mr_listings",
            "bars",
            "ohlcv",
            "book",
            "tick",
            "rank",
            "attempt",
            "attempt_batch",
            "observation",
            "unknown",
            "reconcile",
            "resume",
            "pause",
            "audit",
        }
        if any(not isinstance(event, dict) or event.get("type") not in allowed for event in events):
            raise LiveError("unsupported replay event")
    owner = Owner(directory, load_configuration(args.config.resolve()))
    try:
        if args.operation == "roll-paper-history":
            return await owner.call(
                dict(
                    type="roll_paper_history",
                    workspace=str(args.workspace.absolute()),
                    venue=args.venue,
                    actor=args.actor,
                    reason=args.reason,
                    confirmed=args.confirm,
                )
            )
        if args.operation == "supervise":
            from grid.live.supervisor import supervise

            if args.public_proxy and not args.public_stream:
                raise ValueError("public proxies require streaming")
            products = None
            if args.paper_products:
                if args.paper_products.stat().st_size > RECORD_LIMIT:
                    raise ValueError("paper product review exceeds bound")
                products = json.loads(args.paper_products.read_bytes())
                if not isinstance(products, dict) or not all(
                    isinstance(pair, list)
                    and len(pair) == 2
                    and all(isinstance(x, str) and x for x in pair)
                    for pair in products.values()
                ):
                    raise ValueError("invalid reviewed paper product identities")
            return await supervise(
                owner,
                args.workspace.resolve(),
                args.interval_ms,
                args.cycles,
                stream_proxies=tuple(args.public_proxy) if args.public_stream else None,
                minute_root=args.minute_root.resolve(),
                minute_sources=args.minute_sources,
                paper_products=products,
                resume_after_reboot=args.resume_after_reboot,
                attach_accounts=attach_accounts,
            )
        if events is not None:
            for event in events:
                await owner.call(event)
            return await owner.call({"type": "status"})
        if args.operation == "collect":
            if "mr_v1" in owner.configuration["profile"]["configuration"]:
                raise LiveError("MR requires final minute observations and listing snapshots")
            from grid.exchange.market_stream import public_proxies
            from grid.native.__main__ import collect

            result = await collect(
                owner,
                args.history_pages_per_venue,
                args.requests_per_venue,
                stream_proxies=public_proxies(args.public_proxy),
            )
            result["schema"] = "grid-python-public-report-v1"
            return result
        if args.operation == "backup":
            return await owner.call(
                {"type": "backup", "directory": str(args.destination.resolve())}
            )
        if args.operation == "import-history":
            return (
                await owner.import_histories(
                    [
                        {
                            "type": "import_history",
                            "market": args.market,
                            **({"source_market": args.source_market} if args.source_market else {}),
                            "path": str(args.source.resolve()),
                            "sha256": args.sha256,
                            "begin_ms": args.begin_ms,
                            "end_ms": args.end_ms,
                            "observed_ms": time.time_ns() // 1_000_000,
                        }
                    ],
                    workers=1,
                )
            )[0]
        if args.operation == "import-history-batch":
            if args.jobs.stat().st_size > RECORD_LIMIT:
                raise LiveError("binary history batch input exceeds bound")
            return await owner.import_histories(
                decode(args.jobs.read_bytes()), workers=args.workers, timeout=args.timeout_seconds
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


def main(
    argv: Sequence[str] | None = None, *, attach_accounts: AccountAttachment | None = None
) -> int:
    parser = argparse.ArgumentParser(prog="gridctl live")
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    commands = parser.add_subparsers(dest="operation", required=True)
    commands.add_parser("status")
    commands.add_parser(
        "restore", help="verify backup and copy to a fresh state directory"
    ).add_argument("source", type=Path)
    supervisor = commands.add_parser(
        "supervise", help="invented accounts, binary input and optional public market streams"
    )
    supervisor.add_argument("--workspace", type=Path, required=True)
    supervisor.add_argument("--interval-ms", type=int, default=1000)
    supervisor.add_argument("--cycles", type=int, default=0)
    supervisor.add_argument(
        "--resume-after-reboot",
        action="store_true",
        help="continue a previously armed paper run after complete startup reconciliation",
    )
    supervisor.add_argument(
        "--public-stream",
        action="store_true",
        help="public data only. MR discovers USDT markets and reads 1m. Other profiles keep 1h.",
    )
    supervisor.add_argument(
        "--minute-root",
        type=Path,
        default=DEFAULT_ROOT,
        help="read-only local binary minute history for MR public observations",
    )
    supervisor.add_argument(
        "--minute-sources",
        type=Path,
        help="binary grid-minute-sources-v1 manifest pinning individual MR files by SHA-256",
    )
    supervisor.add_argument(
        "--paper-products",
        type=Path,
        help="reviewed paper market IDs mapped to [raw ID, asset identity]. Defaults to none.",
    )
    supervisor.add_argument(
        "--public-proxy",
        action="append",
        default=[],
        help="credential-free HTTP(S) host:port URL for public fallback only",
    )
    commands.add_parser("checkpoint")
    roll = commands.add_parser(
        "roll-paper-history", help="archive settled paper rounds with the supervisor stopped"
    )
    roll.add_argument("--workspace", type=Path, required=True)
    roll.add_argument("--venue", required=True)
    roll.add_argument("--actor", required=True)
    roll.add_argument("--reason", required=True)
    roll.add_argument("--confirm", action="store_true", required=True)
    pause = commands.add_parser("pause")
    pause.add_argument("--actor", required=True)
    pause.add_argument("--reason", required=True)
    for name in ("backup", "verify-backup"):
        commands.add_parser(name).add_argument("destination", type=Path)
    replay = commands.add_parser(
        "replay", help="bounded binary observations into a fresh paper owner"
    )
    replay.add_argument("events", type=Path)
    history = commands.add_parser("import-history")
    history.add_argument("--market", required=True)
    history.add_argument("--source", type=Path, required=True)
    history.add_argument("--source-market", help="explicit market binding for a custom filename")
    history.add_argument("--sha256", required=True)
    history.add_argument("--begin-ms", type=int, required=True)
    history.add_argument("--end-ms", type=int, required=True)
    batch = commands.add_parser(
        "import-history-batch", help="bounded raw-binary history jobs with spawned CPU workers"
    )
    batch.add_argument("jobs", type=Path)
    batch.add_argument("--workers", type=int, default=2)
    batch.add_argument("--timeout-seconds", type=float, default=120)
    public = commands.add_parser(
        "collect", help="bounded public requests; never account access or orders"
    )
    public.add_argument("--history-pages-per-venue", type=int, default=1)
    public.add_argument("--requests-per-venue", type=int, default=256)
    public.add_argument(
        "--public-proxy",
        action="append",
        default=[],
        help="credential-free HTTP(S) host:port URL for public fallback only",
    )
    try:
        result = asyncio.run(run(parser.parse_args(argv), attach_accounts=attach_accounts))
        print(json.dumps(result, indent=2, allow_nan=False))
        if isinstance(result, dict) and result.get("schema") == "grid-python-public-report-v1":
            return (
                0
                if all(
                    row["complete_catalogue"] and "failure" not in row for row in result["venues"]
                )
                else 1
            )
        return 0
    except Exception as error:
        print(
            f"Python engine operation failed: {type(error).__name__}; retained binary state",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
