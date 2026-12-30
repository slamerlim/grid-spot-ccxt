"""Archive independent results alongside a running delisting study. No trading or replay."""

from __future__ import annotations

import argparse
import fcntl
import time
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.delist_storage import (
    CHECKPOINTS,
    check_packet,
    export_packet,
    pack_packet,
    remove_checkpoints,
)
from scripts.delist_storage_gate import eligible
from scripts.research_accounting_output import require

ROOT = Path("/opt/grid-runs/delist-20261218")


def _status(root: Path, state: str, **data: Any) -> None:
    run.write_json(root / "storage/status.json", dict(status=state, updated=time.time(), **data))


def compact(root: Path, *, final: bool) -> None:
    """For final cleanup the caller also holds the exclusive study run lock."""
    packets = eligible(root, final=final)
    if not packets:
        return
    totals = dict(packets=0, original_bytes=0, packed_bytes=0, checkpoint_bytes=0)
    for name, expected in packets.items():
        folder = root / "runs" / name
        _status(root, "PACKING", active=name, **totals)
        table = pack_packet(folder, expected)
        totals["packets"] += 1
        for k, info in table.items():
            totals["original_bytes"] += info["bytes"]
            if (folder / "packed" / (k + ".zst")).is_file():
                totals["packed_bytes"] += info["packed_bytes"]
                if k in CHECKPOINTS:
                    totals["checkpoint_bytes"] += info["packed_bytes"]
    if final:
        # Complete both passes in order. A bad archive in the last packet
        # must prevent removal of even the first checkpoint.
        for name, expected in packets.items():
            _status(root, "VERIFYING_ALL", active=name, **totals)
            check_packet(root / "runs" / name, expected)
        require(eligible(root, final=True) == packets, "study changed during verification")
        _status(root, "REMOVING_CHECKPOINTS", **totals)
        for name, expected in packets.items():
            remove_checkpoints(root / "runs" / name, expected)
        totals["packed_bytes"] -= totals["checkpoint_bytes"]
        totals["checkpoint_bytes"] = 0
    _status(root, "COMPLETE" if final else "WAITING_FOR_AUDIT", **totals)
    print(time.ctime(), "final" if final else "audited", totals, flush=True)


def watch(root: Path) -> None:
    storage = root / "storage"
    storage.mkdir(exist_ok=True)
    require(not storage.is_symlink(), "linked storage directory")
    with (storage / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        previous = None
        try:
            while True:
                status = run.read_json(root / "status.json")
                if status["status"] == "COMPLETE":
                    # Even after COMPLETE the replay process may be finishing its writes.
                    with (root / "run.lock").open("r") as study:
                        fcntl.flock(study, fcntl.LOCK_EX)
                        compact(root, final=True)
                    return
                if status["status"] == "STOPPED":
                    _status(root, "STUDY_STOPPED")
                    return
                published = root / "results.json"
                key = (
                    status["audited"],
                    published.stat().st_mtime_ns if published.exists() else None,
                )
                if key != previous:
                    compact(root, final=False)
                    previous = key
                time.sleep(30)
        except Exception as exc:
            _status(root, "ERROR", error=str(exc))
            raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("watch")
    export = actions.add_parser("unpack")
    export.add_argument("packet")
    export.add_argument("destination", type=Path)
    args = parser.parse_args()
    if args.action == "watch":
        watch(ROOT)
    else:
        require(args.packet in eligible(ROOT), "unknown or unaudited packet")
        dest = args.destination.resolve()
        require(
            not dest.is_relative_to(ROOT) and not dest.is_relative_to("/opt/datasets"),
            "use a new directory outside the study and datasets",
        )
        export_packet(ROOT / "runs" / args.packet, dest)


if __name__ == "__main__":
    main()
