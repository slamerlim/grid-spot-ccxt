"""Attach a pinned subset of historical LIMIT results, including verified TP starts."""

from __future__ import annotations

import argparse
import fcntl
import os
import shutil
import tempfile
import time
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.build_results_gallery import RUNS, finish, read_group
from scripts.publish_daily_balances import _checked
from scripts.research_accounting_output import financial_rows, require
from scripts.research_daily import publish
from scripts.research_sweep_binary import engine_results
from scripts.research_sweep_matrix import _digest
from scripts.results_accounting import verified
from scripts.results_daily import editions
from scripts.results_gallery import DEFAULT, Gallery, Writer, uid
from scripts.results_viewer_jobs import DetailCatalog
from scripts.run_daily_balances import LIMITS

Row = dict[str, Any]


def add_studies(writer: Writer, cases: dict[str, Row]) -> int:
    """Only import the selected, recoverable rows of the additional native studies."""
    groups: dict[tuple[str, str, str], dict[str, str]] = defaultdict(dict)
    for key, case in cases.items():
        if not case["extra"]:
            continue
        name = case["study"]
        cid = case["config"]["id"]
        require(key == uid(name, case["scenario"], cid), "wrong extra card ID")
        document = verified(RUNS / name / "publication.json", case["source"])
        require(run.read_json(document)["status"] == "VERIFIED", "unverified extra study")
        writer.source(name, document)
        groups[name, case["scenario"], case["receipt"]][cid] = case["observed"]["native"]
    return sum(
        read_group(writer, study, scenario, RUNS / study, sha, selected=selected)
        for (study, scenario, sha), selected in groups.items()
    )


def matches_plan(plan: Row, batch: Row) -> bool:
    """Allow only predeclared memory retries, keeping every scientific input pinned."""
    if "retry_rss" not in batch:
        return bool(_digest(plan) == batch["plan"])
    limits = plan["runtime_limits"]
    if limits["rss_bytes"] not in batch["retry_rss"] or type(plan["resume"]) is not bool:
        return False
    original = dict(
        plan,
        resume=batch["initial_resume"],
        runtime_limits=dict(limits, rss_bytes=batch["retry_rss"][0]),
    )
    return bool(_digest(original) == batch["plan"])


def attach_packet(folder: Path, batch: Row, selection: Row, manifest: str, root: Path) -> Path:
    start = time.monotonic()
    receipt = run.read_json(folder / "native-verified.json")
    require(
        receipt["status"] == "VERIFIED"
        and receipt["manifest"] == manifest
        and receipt["packet"] == int(folder.name)
        and receipt["count"] == len(batch["uids"]),
        "unverified replay packet",
    )
    execution = _checked(folder / "execution.json", receipt["execution"])
    plan = _checked(folder / "plan.json", execution["plan_sha256"])
    engine = folder / "engine"
    summary = _checked(engine / "summary.json", execution["summary_sha256"])
    desc = summary["daily_balance_series_v1"]
    require(
        execution["exit_code"] == 0
        and not execution["cancelled"]
        and not summary["duration_stopped"]
        and summary["audit"]["source_sha256_verified"]
        and execution["binary_sha256"] == batch["binary"] == summary["build_sha256"]
        and matches_plan(plan, batch)
        and _digest(plan["sources"]) == selection["source_sha256"]
        and summary["configuration_count"] == len(batch["uids"])
        and summary["balance_statistics"] == "daily"
        and desc["tp_starts"]
        and desc["workers"] == batch["slots"]
        and summary["execution_model"] == "limit_orders_v1",
        "changed roster, result, plan or executable",
    )
    bindings = {}
    for key, cfg in zip(batch["uids"], plan["configurations"], strict=True):
        c = selection["cases"][key]
        require(
            c["config"] == cfg
            and key == uid(c["study"], c["scenario"], cfg["id"])
            and c["template"] == batch["template"]
            and (c["win"] or c["worst"])
            and _digest(summary["audit"]) == c["audit"],
            "wrong configuration, source audit or selection",
        )
        verified(RUNS / c["study"] / "publication.json", c["source"])
        verified(RUNS / c["archive"] / "verified.json", c["receipt"])
        bindings[cfg["id"]] = dict(
            uid=key, source=c["source"], trade_hash=c["observed"]["trade_hash"]
        )
    identity = dict(
        study=manifest,
        packet=int(folder.name),
        execution=receipt["execution"],
        binary=batch["binary"],
        series=desc["sha256"],
        tp_starts=True,
    )
    series = verified(engine / "series.bin", desc["sha256"])
    require(series.stat().st_size == desc["bytes"], "altered daily series")
    last = 0.0

    def pulse() -> None:
        nonlocal last
        now = time.monotonic()
        if now - last >= 2:
            last = now
            state = run.resource_observation(folder.parents[1], os.getpid())
            state["artifact_bytes"] += run.resource_observation(root)["artifact_bytes"]
            run.check_resources(state, LIMITS)

    def checked_frames() -> Any:
        for key, frame in zip(batch["uids"], engine_results(engine, summary, pulse), strict=True):
            obs = selection["cases"][key]["observed"]
            require(
                obs["trade_hash"] == frame["trade_hash"]
                and obs["pairs"] == frame["pair_fingerprint"],
                "wrong trades or pair fingerprint",
            )
            if "native" in obs:
                require(_digest(frame) == obs["native"], "historical result differs")
            else:
                require(
                    _digest(financial_rows(frame)) == obs["financial"], "historical amounts differ"
                )
            yield frame

    root.mkdir(parents=True, exist_ok=True)
    with (root / ".writer").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # A crash between pointer installation and the receipt must not duplicate the packet.
        for token in editions(root):
            if _checked(root / token / "manifest.json", token)["identity"] == identity:
                dest = root / token
                break
        else:
            dest = publish(root, identity, checked_frames(), series, bindings, pulse)
        (root / "current.json").chmod(0o644)
    doc = _checked(dest / "manifest.json", dest.name)
    for name, sha in doc["files"].items():
        verified(dest / name, sha)
    run.write_json(
        folder / "daily-publication.json",
        dict(
            status="VERIFIED",
            token=dest.name,
            records=doc["records"],
            seconds=time.monotonic() - start,
            rows=len(bindings),
            bytes=sum(p.stat().st_size for p in dest.iterdir()),
        ),
    )
    return dest


def update_gallery(
    directory: Path, roster: Row, selection: Row, manifest: str, pointer: Path = DEFAULT
) -> Path:
    """Install a new edition only after every selected packet has a valid daily supplement."""
    dest = pointer.parent
    daily = dest.parent / "daily"
    tokens = set(editions(daily))
    cases = selection["cases"]
    ready: dict[str, Row] = {}
    for i, batch in enumerate(roster["schedule"]):
        receipt = run.read_json(directory / "raw" / f"{i:06d}" / "daily-publication.json")
        token = receipt["token"]
        require(token in tokens, "unpublished daily packet")
        folder = daily / token
        info = _checked(folder / "manifest.json", token)
        require(
            info["identity"]["study"] == manifest and info["identity"]["packet"] == i,
            "wrong daily edition",
        )
        for name, sha in info["files"].items():
            verified(folder / name, sha)
        with closing(DetailCatalog(folder)) as cat:
            for key in batch["uids"]:
                signals = next(cat.rows("tp", key))
                signals.pop("starts_utc")
                require(key not in ready, "duplicate daily card")
                ready[key] = signals
    with (
        (dest / ".extend.lock").open("a") as lock,
        tempfile.TemporaryDirectory(dir=dest, prefix=".days-") as temp,
    ):
        fcntl.flock(lock, fcntl.LOCK_EX)
        original = Gallery(pointer)
        require(original.directory.name == selection["original_edition"], "parent gallery changed")
        stage = Path(temp)
        shutil.copyfile(original.directory / "index.sqlite", stage / "index.sqlite")
        for i, pack in enumerate(original.parts):
            if pack.stat().st_size:
                os.link(pack, stage / f"cards-{i:06d}.bin")
        (stage / "cards.bin").touch()
        with closing(Writer(stage, append=True)) as writer:
            require(
                add_studies(writer, cases) == sum(c["extra"] for c in cases.values()),
                "missing extended rows",
            )
            for key, case in cases.items():
                found = writer.db.execute(
                    "select tp,sha from cases join sources using(study) where uid=?", (key,)
                ).fetchone()
                require(found is not None and found[1] == case["source"], "unbound gallery case")
                if case["reuse"]:
                    require(found[0] is not None and key not in ready, "unverified pilot")
                else:
                    blob = writer.blob(ready[key])
                    if found[0] is not None:
                        require(blob == found[0], "monthly TP differs from gallery")
                    else:
                        writer.db.execute("update cases set tp=? where uid=?", (blob, key))
        return finish(stage, None, dest)


def follow(directory: Path, manifest: str) -> None:
    roster = _checked(directory / "run.json", manifest)
    selection = _checked(directory / "selection.json", roster["selection_sha256"])
    todo = dict(enumerate(roster["schedule"]))
    root = DEFAULT.parents[1] / "daily"
    published = 0
    while True:
        status = run.read_json(directory / "status.json")
        require(status["manifest"] == manifest, "different active run")
        for i in status["packets"]:
            if i in todo:
                batch = todo.pop(i)
                folder = directory / "raw" / f"{i:06d}"
                dest = attach_packet(folder, batch, selection, manifest, root)
                published += len(batch["uids"])
                print("published", i, dest.name, published, flush=True)
                run.write_json(
                    directory / "publication-progress.json",
                    dict(status="PUBLISHING", manifest=manifest, verified=published),
                )
        if status["status"] == "NATIVE_VERIFIED":
            break
        require(status["status"] in ("QUEUED", "RUNNING"), "daily study interrupted")
        try:
            os.kill(status["pid"], 0)
        except ProcessLookupError:
            if run.read_json(directory / "status.json")["status"] != status["status"]:
                continue
            raise
        time.sleep(20)
    require(not todo and published + roster["reuse"] == roster["scenarios"], "incomplete study")
    new = update_gallery(directory, roster, selection, manifest)
    run.write_json(
        directory / "publication-progress.json",
        dict(
            status="VERIFIED",
            manifest=manifest,
            verified=published,
            reused=roster["reuse"],
            gallery=new.name,
        ),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("manifest")
    args = parser.parse_args()
    try:
        follow(args.directory, args.manifest)
    except Exception as exc:
        run.write_json(args.directory / "publication-error.json", dict(error=repr(exc)))
        raise
