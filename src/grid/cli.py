"""Offline diagnostics, paper evidence audits and explicitly local mock controls."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import NoReturn

from grid.config import ConfigError, load_config
from grid.doctor import run_doctor


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        # argparse normally repeats arbitrary arguments, which may contain secrets.
        self.print_usage(sys.stderr)
        self.exit(2, "gridctl: error: invalid command or arguments; use --help.\n")


def main(argv: Sequence[str] | None = None) -> int:
    """Dispatch diagnostics or the separately scoped mock operator command tree."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] == "live":
        from grid.live.__main__ import main as live_main

        return live_main(arguments[1:])
    if arguments and arguments[0] == "native":
        from grid.native.__main__ import main as native_main

        return native_main(arguments[1:])
    if arguments and arguments[0] == "operator":
        from grid.operations.console import main as operator_main

        return operator_main(arguments[1:])
    research_commands = {"backtest": "replay", "bench-storage": "benchmark"}
    if arguments and arguments[0] in research_commands:
        from grid.research.__main__ import main as research_main

        return research_main(
            arguments[1:], operation=research_commands[arguments[0]], prog="gridctl " + arguments[0]
        )
    parser = _ArgumentParser(prog="gridctl", description="GRID I8 offline diagnostics")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("operator", help="local mock status and audited controls")
    commands.add_parser("native", help="C++ binary owner and bounded public CCXT collection")
    commands.add_parser("live", help="Python strategy and binary owner (exchange orders disabled)")
    commands.add_parser(
        "backtest", help="bounded offline OHLC replay from a reviewed research bundle"
    )
    commands.add_parser("bench-storage", help="bounded raw/Arrow/Parquet sample comparison")
    doctor = commands.add_parser("doctor", help="report offline live-readiness blockers")
    doctor.add_argument(
        "--config", type=Path, help="explicit YAML path; no automatic config search"
    )
    doctor.add_argument("--json", action="store_true", help="emit a structured report")
    doctor.add_argument("--check", action="store_true", help="exit nonzero while live is blocked")
    paper_audit = commands.add_parser("paper-audit", help="verify a finished paper journal offline")
    paper_audit.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "paper-audit":
        from grid.paper.audit import audit
        from grid.persistence.records import LedgerError

        try:
            result = audit(args.directory)
        except (OSError, ValueError, TypeError, KeyError, LedgerError):
            print(
                "gridctl: paper audit refused; active, incomplete or invalid evidence.",
                file=sys.stderr,
            )
            return 2
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        if args.json:
            print(
                json.dumps(
                    {"schema_version": 1, "live": "DISABLED", "ready": False, "error": str(exc)},
                    sort_keys=True,
                )
            )
        else:
            print(f"LIVE: DISABLED\nConfiguration error: {exc}", file=sys.stderr)
        return 2
    report = run_doctor(config)
    print(json.dumps(report.to_dict(), indent=2, sort_keys=True) if args.json else report.to_text())
    return 1 if args.check and not report.ready else 0
