"""Replay sealed public futures datasets and resume at verified contract boundaries."""

from __future__ import annotations

import argparse
import csv
import json
import os
import subprocess
import sys
from itertools import product
from pathlib import Path
from time import time_ns
from typing import Any, cast

from scripts.research_sweep import (
    DEFAULT_HEAVY_LOCK,
    acquire_heavy_lock,
    read_json,
    release_heavy_lock,
    sha256,
    write_json,
)

SCHEMA = "grid-futures-study-v1"
RESULT_SCHEMA = "grid-futures-replay-v1"
PROTECTED = (Path("/opt/datasets"), Path("/opt/module1_n"), Path("/opt/module_1_multi"))
PRIMARY_WINDOW = (1761955200000, 1793491200000)
DIMENSIONS = ("side", "profile", "leverage", "exposure", "trade_path", "precedence")
SCENARIOS = set(
    product(
        ("long", "short"),
        ("basic", "full"),
        (1, 2, 3, 5),
        ("fixed_notional", "fixed_collateral"),
        ("OHLC", "OLHC"),
        ("mark_funding_before_trade", "trade_before_mark_funding"),
    )
)


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def study_identity(binary: Path, datasets: list[Path]) -> dict[str, Any]:
    require(binary.is_file() and os.access(binary, os.X_OK), "futures executable unavailable")
    require(
        0 < len(datasets) <= 2048 and len(set(datasets)) == len(datasets), "invalid dataset list"
    )
    identities = []
    keys = set()
    for dataset in datasets:
        require(dataset.is_file() and dataset.stat().st_size <= 1024**2, "invalid dataset manifest")
        digest = sha256(dataset)
        manifest = read_json(dataset)
        require(
            manifest.get("schema") == "grid-futures-dataset-v1", "invalid futures dataset schema"
        )
        key = tuple(manifest[k] for k in ("venue", "symbol", "start_ms", "end_ms"))
        require(key not in keys, "duplicate contract/window in study")
        keys.add(key)
        require(sha256(dataset) == digest, "dataset manifest changed while reading")
        identities.append(
            dict(
                path=str(dataset),
                sha256=digest,
                venue=key[0],
                symbol=key[1],
                start_ms=key[2],
                end_ms=key[3],
            )
        )
    return {
        "schema": SCHEMA,
        "binary": str(binary),
        "binary_sha256": sha256(binary),
        "datasets": identities,
    }


def read_result(path: Path, expected: dict[str, Any]) -> dict[str, Any]:
    require(path.stat().st_size <= 2 * 1024**2, "futures replay report exceeded the size limit")
    result = read_json(path)
    require(
        result.get("schema") == RESULT_SCHEMA
        and result.get("manifest_sha256") == expected["sha256"]
        and all(result.get(k) == expected[k] for k in ("venue", "symbol", "start_ms", "end_ms")),
        "futures replay report differs from its dataset",
    )
    rows = result.get("scenarios", [])
    require(len(rows) == len(SCENARIOS), "incomplete futures scenario matrix")
    require(
        {tuple(row[k] for k in DIMENSIONS) for row in rows} == SCENARIOS,
        "unexpected or duplicate futures scenario",
    )
    return result


def run_dataset(
    directory: Path,
    index: int,
    dataset: dict[str, Any],
    identity: dict[str, Any],
    timeout: int,
    lock_fd: int,
) -> tuple[dict[str, Any], dict[str, Any]]:
    cell = directory / "contracts" / f"{index:04d}"
    cell.mkdir(parents=True, exist_ok=True)
    receipt_file = cell / "verified.json"
    if receipt_file.is_file():
        receipt = read_json(receipt_file)
        result_path = (cell / receipt["result"]).resolve()
        require(
            result_path.is_relative_to(cell.resolve())
            and receipt["dataset_sha256"] == dataset["sha256"]
            and receipt["binary_sha256"] == identity["binary_sha256"]
            and sha256(result_path) == receipt["result_sha256"],
            "existing futures checkpoint no longer matches its receipt",
        )
        manifest_path = Path(dataset["path"])
        manifest = read_json(manifest_path)
        for field in ("trade", "mark", "funding"):
            tape = (manifest_path.parent / manifest[field]["path"]).resolve()
            require(
                tape.is_relative_to(manifest_path.parent)
                and sha256(tape) == manifest[field]["sha256"],
                "futures tape changed after the checkpoint",
            )
        require(sha256(manifest_path) == dataset["sha256"], "futures manifest changed on resume")
        return read_result(result_path, dataset), receipt

    attempt = 0
    while (cell / f"attempt-{attempt:03d}").exists():
        attempt += 1
    work = cell / f"attempt-{attempt:03d}"
    work.mkdir()
    result_path = work / "result.json"
    with result_path.open("xb") as output, (work / "stderr.log").open("xb") as errors:
        replay = subprocess.run(
            [identity["binary"], "futures-replay", dataset["path"]],
            stdout=output,
            stderr=errors,
            timeout=timeout,
            pass_fds=(lock_fd,),
            check=False,
        )
        output.flush()
        os.fsync(output.fileno())
    require(replay.returncode == 0, f"futures replay failed. See {work / 'stderr.log'}")
    result = read_result(result_path, dataset)
    require(
        sha256(Path(dataset["path"])) == dataset["sha256"]
        and sha256(Path(identity["binary"])) == identity["binary_sha256"],
        "dataset or executable changed during replay",
    )
    receipt = {
        "result": str(result_path.relative_to(cell)),
        "result_sha256": sha256(result_path),
        "dataset_sha256": dataset["sha256"],
        "binary_sha256": identity["binary_sha256"],
    }
    write_json(receipt_file, receipt)
    return result, receipt


def run(
    binary: Path, datasets: list[Path], output: Path, *, resume: bool, timeout: int
) -> dict[str, Any]:
    require(1 <= timeout <= 86400, "per-contract timeout must be within 1..86400 seconds")
    binary, output = binary.resolve(), output.resolve()
    require(
        not any(output.is_relative_to(root) for root in PROTECTED),
        "futures output cannot be inside protected input trees",
    )
    identity = study_identity(binary, sorted(path.resolve() for path in datasets))
    lock = acquire_heavy_lock(DEFAULT_HEAVY_LOCK)
    try:
        prepared = output / "study.json"
        publication_path = output / "publication.json"
        require(not publication_path.exists(), "futures study is already published")
        if resume:
            require(read_json(prepared) == identity, "futures study identity changed before resume")
        else:
            output.mkdir(parents=True)
            write_json(prepared, identity)
        receipts = []
        row_count = 0
        temporary = output / f"comparison-{time_ns()}.csv.partial"
        csv_path = output / "comparison.csv"
        with temporary.open("x", newline="", encoding="utf-8") as handle:
            writer: csv.DictWriter[str] | None = None
            for index, dataset in enumerate(identity["datasets"]):
                write_json(
                    output / "progress.json",
                    dict(status="REPLAYING", index=index, contracts=len(datasets), dataset=dataset),
                )
                result, receipt = run_dataset(
                    output, index, dataset, identity, timeout, lock.fileno()
                )
                receipts.append({"index": index, **receipt})
                labels = {
                    k: result[k]
                    for k in (
                        "venue",
                        "symbol",
                        "base",
                        "settlement",
                        "rule_basis",
                        "start_ms",
                        "end_ms",
                    )
                }
                labels["primary_window"] = (result["start_ms"], result["end_ms"]) == PRIMARY_WINDOW
                for scenario in result["scenarios"]:
                    row = {**labels, **scenario}
                    row["rejections"] = json.dumps(row["rejections"], sort_keys=True)
                    if writer is None:
                        writer = csv.DictWriter(handle, fieldnames=list(row))
                        writer.writeheader()
                    writer.writerow(row)
                    row_count += 1
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(csv_path)
        publication = {
            "schema": SCHEMA,
            "status": "VERIFIED",
            "study_sha256": sha256(prepared),
            "comparison_sha256": sha256(csv_path),
            "contracts": len(receipts),
            "trajectories": row_count,
            "receipts": receipts,
        }
        write_json(publication_path, publication)
        write_json(output / "progress.json", publication)
        return publication
    finally:
        release_heavy_lock(lock)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--timeout", type=int, default=7200)
    parser.add_argument("datasets", nargs="+", type=Path)
    options = parser.parse_args()
    try:
        result = run(
            options.binary,
            cast(list[Path], options.datasets),
            options.output,
            resume=options.resume,
            timeout=options.timeout,
        )
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
