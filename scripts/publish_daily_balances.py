"""Attach a verified daily supplement to the exact original gallery scenarios."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import os
import time
from collections.abc import Iterable, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

from scripts import research_sweep as runner
from scripts.research_accounting_output import require
from scripts.research_daily import publish
from scripts.research_sweep_binary import engine_results
from scripts.research_sweep_matrix import _canonical
from scripts.results_accounting import verified
from scripts.results_gallery import DEFAULT, Gallery, uid
from scripts.run_daily_balances import LIMITS

Row = dict[str, Any]


def _checked(path: Path, expected: str) -> Row:
    return runner.read_json(verified(path, expected))


def _bindings(gallery: Gallery, plan: Row, references: list[Row]) -> dict[str, Row]:
    """Resolve original case UIDs. The same config ID can exist in different studies."""
    bindings: dict[str, Row] = {}
    with closing(gallery.connect()) as db:
        pubs = {
            Path(doc).parent: (name, doc, sha)
            for name, doc, sha in db.execute(
                "select study,doc,sha from sources where doc is not null and sha is not null"
            )
        }
        for ref in references:
            receipt = Path(ref["verified"])
            old = _checked(receipt, ref["verified_sha256"])
            upstream = _checked(Path(ref["plan"]), ref["plan_sha256"])
            require(
                upstream["sources"] == plan["sources"]
                and all(
                    upstream[k] == plan[k]
                    for k in ("start_ms", "end_ms", "execution_model", "intraminute_order_v1")
                ),
                "daily roster, rules or period changed",
            )
            parent = next(p for p in receipt.parents if p in pubs)
            study, doc, digest = pubs[parent]
            verified(Path(doc), digest)
            scenario = old["identity"]["scenario"]
            for cfg in upstream["configurations"]:
                cid = cfg["id"]
                require(
                    cid not in bindings and cfg == plan["configurations"][len(bindings)],
                    "daily input parameters or order changed",
                )
                token = uid(study, scenario, cid)
                rec = db.execute(
                    "select card,pairs,price_order from cases where uid=?", (token,)
                ).fetchone()
                require(
                    rec is not None
                    and rec["pairs"] == len(plan["sources"])
                    and rec["price_order"] == plan["intraminute_order_v1"].lower(),
                    "daily case not in original gallery",
                )
                card = gallery.blob(db, rec["card"])
                bindings[cid] = dict(uid=token, source=digest, trade_hash=card["trade_hash"])
    require(len(bindings) == len(plan["configurations"]), "daily bindings incomplete")
    return bindings


def _matched_frames(frames: Iterable[Row], summary: Row, references: list[Row]) -> Iterator[Row]:
    """Reproduce the original configuration digest of each merged input packet."""
    rows = iter(frames)
    for ref in references:
        original = _checked(Path(ref["verified"]), ref["verified_sha256"])["execution"]["summary"]
        require(
            original["configuration_count"] == ref["count"] > 0
            and all(
                original[k] == summary[k]
                for k in ("audit", "processed_records", "source_count", "intraminute_order_v1")
            ),
            "daily replay differs from original coverage or price order",
        )
        digest = hashlib.sha256(b"[")
        for index in range(ref["count"]):
            frame = next(rows, None)
            if frame is None:
                raise ValueError("daily replay missing configurations")
            if index:
                digest.update(b",")
            digest.update(_canonical(frame))
            yield frame
        digest.update(b"]")
        require(
            digest.hexdigest() == original["fingerprint"]["configurations_sha256"],
            "daily replay differs from original financial results",
        )
    # Exhaust the native reader so it checks the whole file and its canonical hash.
    require(next(rows, None) is None, "unexpected daily configurations")


def attach(preflight: Path, output: Path, gallery_path: Path = DEFAULT) -> Path:
    """Requires a native verification receipt bound to the original plan and raw reports."""
    start = time.monotonic()
    receipt = runner.read_json(output / "native-verified.json")
    require(receipt["status"] == "VERIFIED", "unverified daily replay")
    spec = _checked(preflight, receipt["preflight_sha256"])
    execution = _checked(output / "execution.json", receipt["execution_sha256"])
    plan = _checked(output / "plan.json", spec["input_sha256"])
    engine = output / "engine"
    summary = _checked(engine / "summary.json", execution["summary_sha256"])
    require(
        execution["binary_sha256"] == spec["binary"] == summary["build_sha256"]
        and execution["plan_sha256"] == spec["input_sha256"]
        and execution["exit_code"] == 0
        and not execution["cancelled"]
        and not summary["duration_stopped"]
        and summary["balance_statistics"] == "daily"
        and summary["audit"]["source_sha256_verified"]
        and summary["configuration_count"] == spec["configurations"] == len(plan["configurations"]),
        "invalid daily execution or build",
    )
    desc = summary["daily_balance_series_v1"]
    series = verified(engine / "series.bin", desc["sha256"])
    require(series.stat().st_size == desc["bytes"], "wrong daily series size")
    gallery = Gallery(gallery_path)
    bindings = _bindings(gallery, plan, spec["parents"])
    identity = dict(
        gallery=gallery.directory.name,
        preflight=receipt["preflight_sha256"],
        execution=receipt["execution_sha256"],
        binary=spec["binary"],
        plan=spec["input_sha256"],
        series=desc["sha256"],
        result=summary["fingerprint"]["configurations_sha256"],
    )
    root = gallery_path.parents[1] / "daily"
    root.mkdir(parents=True, exist_ok=True)
    last = 0.0
    rss = 0

    def pulse() -> None:
        nonlocal last, rss
        now = time.monotonic()
        if now - last < 1:
            return
        last = now
        state = runner.resource_observation(output.parent, os.getpid())
        state["artifact_bytes"] += runner.resource_observation(root)["artifact_bytes"]
        runner.check_resources(state, LIMITS)
        rss = max(rss, state["rss_bytes"])

    with (root / ".writer").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        frames = _matched_frames(engine_results(engine, summary, pulse), summary, spec["parents"])
        destination = publish(root, identity, frames, series, bindings, pulse)
    report = dict(
        status="VERIFIED",
        seconds=time.monotonic() - start,
        files_bytes=sum(p.stat().st_size for p in destination.iterdir()),
        data_bytes=(destination / "details.bin").stat().st_size,
        sampled_peak_rss_bytes=rss,
        records=runner.read_json(destination / "manifest.json")["records"],
        configurations=len(bindings),
        manifest=str(destination / "manifest.json"),
    )
    runner.write_json(output / "daily-publication.json", report)
    return destination


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("preflight", type=Path)
    parser.add_argument("output", type=Path)
    print(attach(**vars(parser.parse_args())))


if __name__ == "__main__":
    main()
