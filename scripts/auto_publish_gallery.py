"""Publish completed local backtests, or retry a failed handoff without replaying trades."""

from __future__ import annotations

import argparse
import fcntl
import os
import time
from contextlib import closing
from pathlib import Path

from scripts import equity_gallery
from scripts import research_sweep as run
from scripts.delist_gallery import SCHEMAS
from scripts.publish_stability_gallery import (
    LEADER_SCHEMA,
    PANEL_SCHEMA,
    SEARCH_SCHEMA,
    STUDIES,
    publish,
)
from scripts.results_gallery import DEFAULT, Gallery

HISTORY = "grid-top100-history-v1"
SUPPORTED = {HISTORY, *SCHEMAS, *STUDIES, SEARCH_SCHEMA, LEADER_SCHEMA, PANEL_SCHEMA}


def _needs_markets(root: Path, pointer: Path) -> bool:
    """An older frozen runner may have marked a study published without its markets."""
    if not (root / "results.json").is_file() or not (root / "study.json").is_file():
        return False
    if run.read_json(root / "study.json")["schema"] != equity_gallery.MR:
        return False
    from scripts import market_overview

    digest = run.read_json(root / "status.json")["results_sha256"]
    folder = market_overview.directory(root, digest, viewer=pointer.parent.parent)
    if (folder / market_overview.INDEX).is_file():
        return False
    # Never re-add an intentionally retired study.
    with closing(Gallery(pointer).connect()) as db:
        return (
            db.execute(
                "select 1 from sources where doc=? and sha=?", (str(root / "results.json"), digest)
            ).fetchone()
            is not None
        )


def publish_completed(
    root: Path, *, pointer: Path = DEFAULT, pending: bool = False, reuse: bool = False
) -> str:
    folder = root / "publication"
    folder.mkdir(exist_ok=True)
    status = folder / "status.json"
    with (folder / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (fcntl.LOCK_NB if pending else 0))
        except BlockingIOError:
            return ""
        if (pending or reuse) and status.exists():
            previous = run.read_json(status)
            if previous["status"] == "PUBLISHED" and not _needs_markets(root, pointer):
                return previous["edition"] if reuse else ""
            if (
                pending
                and previous["status"] == "FAILED"
                and time.time() - previous["updated"] < 600
            ):
                return ""
        started = time.time()
        run.write_json(status, dict(status="PUBLISHING", started=started))
        try:
            study = root / "study.json"
            if study.exists() and run.read_json(study)["schema"] == HISTORY:
                from scripts import top100_gallery

                edition = top100_gallery.publish(root, commit=True, pointer=pointer)
            else:
                edition = publish(root, commit=True, pointer=pointer)
        except Exception as error:
            run.write_json(
                status,
                dict(status="FAILED", started=started, updated=time.time(), error=repr(error)),
            )
            raise
        run.write_json(
            status, dict(status="PUBLISHED", started=started, updated=time.time(), edition=edition)
        )
        print("Published", root.name, edition, flush=True)
        return edition


def publish_pending(base: Path, *, pointer: Path = DEFAULT) -> int:
    """Catch missed handoffs from frozen runners, interrupted uploads and failed attempts."""
    failed = 0
    # Experimental workers may write large scratch tapes in RAM. Only import
    # explicitly registered studies, never enumerate arbitrary temp directories.
    for ticket in base.glob("*/experiment.json"):
        root = ticket.parent
        if (root / "status.json").exists():
            continue
        try:
            if (
                root.is_symlink()
                or ticket.is_symlink()
                or root.stat().st_uid != os.geteuid()
                or ticket.stat().st_uid != os.geteuid()
            ):
                continue
            from scripts.mr_experiment import prepare

            prepare(root)
        except Exception as error:
            failed += 1
            print("Experiment import failed", root.name, repr(error), flush=True)
    for path in sorted(base.glob("*/status.json")):
        root = path.parent
        study = root / "study.json"
        try:
            if root.is_symlink() or path.is_symlink() or not study.is_file() or study.is_symlink():
                continue
            if root.stat().st_uid != os.geteuid() or (root / "publication").is_symlink():
                continue
            state = run.read_json(path).get("status")
            if state not in ("COMPLETE", "REPLAY_COMPLETE"):
                continue
            schema = run.read_json(study).get("schema")
            if schema not in SUPPORTED:
                continue
            if state == "REPLAY_COMPLETE":
                if schema == LEADER_SCHEMA and not (root / "verified/verified.json").is_file():
                    continue
                if schema == PANEL_SCHEMA and not (root / "reports/series-05/cases.json").is_file():
                    continue
                if schema not in (LEADER_SCHEMA, PANEL_SCHEMA):
                    continue
            publish_completed(root, pointer=pointer, pending=True)
        except Exception as error:
            failed += 1
            print("Gallery failed", root.name, repr(error), flush=True)
    return failed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, nargs="?")
    parser.add_argument("--pending", action="store_true")
    args = parser.parse_args()
    if args.pending == (args.root is not None):
        parser.error("specify one study directory or --pending")
    if args.pending:
        raise SystemExit(int(publish_pending(Path("/opt/grid-runs")) > 0))
    publish_completed(args.root.resolve())
