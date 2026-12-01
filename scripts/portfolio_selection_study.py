"""Own the isolated 148-trajectory GRID portfolio-selection research study.

Python freezes inputs, supervises one C++ child and verifies/exports its exact
results. Ranking, feature arithmetic and all simulated money remain in C++.
"""

from __future__ import annotations

import argparse
import copy
import csv
import hashlib
import json
import os
import signal
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from fractions import Fraction
from pathlib import Path
from typing import Any, BinaryIO

import msgpack  # type: ignore[import-untyped]

from scripts import research_sweep as runner
from scripts import research_sweep_matrix as matrix
from scripts.research_accounting_output import financial_rows
from scripts.results_accounting import Publication, verified
from scripts.run_accounting_study import RECORDS, WINDOWS, execute

SCHEMA = "grid-portfolio-selection-study-v1"
DEFAULT_PARENT = Path("/opt/grid-runs/grid-rp-accounting-limit-20261130-Dj662h82/publication.json")
DEFAULT_CLOSURE = Path("/opt/grid-runs/grid-closure-profit-20261130-61YBrYMQ/progress.json")
TOP_K = (5, 10, 20, 40, 80, 92)
VENUES = frozenset(("bingx", "bitfinex", "gate", "htx", "kucoin", "okx", "xt"))
HOUR = 3_600_000
PARITY_FIELDS = (
    "total_pnl",
    "spent",
    "spent_max",
    "fees",
    "realized_gross",
    "unrealized_gross",
    "buy_count",
    "sell_count",
    "rp",
    "base_cost_total",
    "open_positions",
    "exit_pending",
)


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def digest(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def signature(path: Path) -> list[int]:
    s = path.stat()
    return [s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns]


def configurations(control: dict[str, Any]) -> list[dict[str, Any]]:
    """The unchanged control ID is essential to the existing trade-hash check."""
    rows = [copy.deepcopy(control)]
    for k in TOP_K:
        for score in ("sigma", "protected"):
            for weight in ("fixed", "raw", "sqrt"):
                row = copy.deepcopy(control)
                row["id"] = f"ps-k{k}-{score}-{weight}"
                row["portfolio_selection_v1"] = dict(top_k=k, score=score, weight=weight)
                rows.append(row)
    require(len(rows) == len({r["id"] for r in rows}) == 37, "invalid selection matrix")
    return rows


def inventory(archive: Path, trade_sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Freeze a filename-based observation roster without scanning candle bytes."""
    trade = {s["id"]: s for s in trade_sources}
    bases = {s["symbol"].split("/")[0] for s in trade_sources}
    rows: dict[str, dict[str, Any]] = {}
    with os.scandir(archive) as entries:
        for entry in entries:
            if not entry.name.endswith(".bin") or not entry.is_file(follow_symlinks=False):
                continue
            pieces = entry.name[:-4].split("_", 2)
            if len(pieces) != 3:
                continue
            venue, quote, base = pieces
            if venue not in VENUES or (base not in bases and quote not in bases):
                continue
            path = Path(entry.path).resolve()
            stat = signature(path)
            require(stat[2] > 0 and stat[2] % 24 == 0, f"invalid archive length: {entry.name}")
            key = f"{venue}:{base}/{quote}"
            require(key not in rows, f"duplicate observed market: {key}")
            original = trade.get(key)
            if original:
                require(path == Path(original["path"]).resolve(), "trading source path differs")
                require(stat[2] == original["bytes"], "trading source size changed")
            rows[key] = dict(
                id=key,
                venue=venue,
                base=base,
                quote=quote,
                path=str(path),
                sha256=original["sha256"] if original else None,
                records=stat[2] // 24,
                trade=original is not None,
                topology=True,
                stat=stat,
            )
    require(set(trade) <= rows.keys(), "observational roster lost a trading source")
    require(0 < len(rows) <= 2048, "observational roster exceeds the feature bound")
    return [rows[k] for k in sorted(rows)]


def prepare(
    output: Path, binary: Path, parent: Path, archive: Path, closure: Path, threads: int
) -> dict[str, Any]:
    require(1 <= threads <= 32, "threads must be within 1..32")
    output, binary, archive = output.resolve(), binary.resolve(), archive.resolve()
    require(not output.exists(), "study output must be a new directory")
    require(not output.is_relative_to(archive), "study output cannot be in the source archive")
    require(binary.is_file() and os.access(binary, os.X_OK), "research executable unavailable")
    pub = Publication(parent)
    require(pub.manifest.get("execution_model") == "limit_orders_v1", "expected LIMIT parent")
    template = runner.read_json(
        verified(pub.root / "matrix-template.json", pub.manifest["matrix_template_sha256"])
    )
    params = msgpack.unpackb(
        verified(
            pub.root / "shortlist-parameters.bin", pub.manifest["shortlist_parameters_sha256"]
        ).read_bytes(),
        raw=False,
    )
    matches = [p for p in params if p["id"] == pub.manifest["control_id"]]
    require(len(matches) == 1, "published control is not unique")
    sources = template["sources"]
    require(
        len(sources) == 109 and len({s["symbol"].split("/")[0] for s in sources}) == 92,
        "expected the accepted 109-source / 92-asset roster",
    )
    require(all(s["symbol"].endswith("/USDT") for s in sources), "trading is USDT only")
    require(pub.manifest["window_utc_ms"] == WINDOWS, "published windows changed")
    observational = inventory(archive, sources)
    template = copy.deepcopy(template)
    template.update(
        selection_control_v1=True,
        threads=threads,
        audit_threads=min(threads, 4),
        chart_mode="on_demand",
        balance_statistics="summary",
        keep_results=False,
        keep_charts=False,
        trace=False,
        resume=False,
        statistics_mode="monthly_v1",
    )
    for key in ("entry_rules_v1", "detail_mode", "chart_bins", "output_dir"):
        template.pop(key, None)
    study = dict(
        schema=SCHEMA,
        parent_publication=str(pub.path),
        parent_sha256=pub.sha256,
        binary=str(binary),
        binary_sha256=runner.sha256(binary),
        closure_progress=str(closure.resolve()),
        archive=str(archive),
        expected_trajectories=148,
        windows=WINDOWS,
        records=RECORDS,
        configurations=configurations(matches[0]),
        template=template,
        feature_sources=observational,
        topology_policy="filename_presence_30d_unverified_spot_identity",
        financial_model="unfunded_minimum_orders_relative_capacity_not_a_fixed_deposit",
    )
    output.mkdir(parents=True)
    runner.write_json(output / "study.json", study)
    runner.write_json(
        output / "prepared.json",
        dict(
            status="PREPARED",
            study_sha256=runner.sha256(output / "study.json"),
            expected_trajectories=148,
            topology_sources=len(observational),
            trading_sources=109,
            historical_execution="NOT_RUN",
        ),
    )
    return runner.read_json(output / "prepared.json")


def read_study(root: Path) -> dict[str, Any]:
    prepared = runner.read_json(root / "prepared.json")
    study = runner.read_json(verified(root / "study.json", prepared["study_sha256"]))
    require(study.get("schema") == SCHEMA, "unknown selection study")
    verified(Path(study["binary"]), study["binary_sha256"])
    verified(Path(study["parent_publication"]), study["parent_sha256"])
    return study


def closure_finished(path: Path) -> None:
    require(path.is_file(), "current closure job status is unavailable")
    status = runner.read_json(path).get("status")
    require(status == "VERIFIED", f"current closure job must finish first (status={status})")


@contextmanager
def owned(root: Path, study: dict[str, Any]) -> Iterator[BinaryIO]:
    closure_finished(Path(study["closure_progress"]))
    with owned_worker(root) as lock:
        closure_finished(Path(study["closure_progress"]))
        yield lock


@contextmanager
def owned_worker(root: Path) -> Iterator[BinaryIO]:
    """Own the shared heavy worker while the caller verifies its study-specific admission."""
    with runner.HeavyJobLock() as lock:
        previous = runner._ACTIVE_JOB_ROOT
        runner._ACTIVE_JOB_ROOT = root
        try:
            runner.check_resources(runner.resource_observation(root), runner.LIMITS)
            yield lock
        finally:
            runner._ACTIVE_JOB_ROOT = previous


def feature_child(root: Path, study: dict[str, Any], lock: BinaryIO, plan_path: Path) -> None:
    """One supervised preparation child; its inherited lock survives owner failure."""
    command = [study["binary"], "selection-features", str(plan_path)]
    with (
        (root / "feature-stdout.log").open("xb") as stdout,
        (root / "feature-stderr.log").open("xb") as stderr,
    ):
        child = subprocess.Popen(command, stdout=stdout, stderr=stderr, pass_fds=(lock.fileno(),))
        previous: dict[int, Any] = {}

        def stop(signum: int, _frame: Any) -> None:
            if child.poll() is None:
                child.send_signal(signum)
            raise KeyboardInterrupt("feature preparation interrupted")

        started = time.monotonic()
        try:
            for signum in (signal.SIGINT, signal.SIGTERM):
                previous[signum] = signal.signal(signum, stop)
            while child.poll() is None:
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    runner.check_resources(
                        runner.resource_observation(root, child.pid), runner.LIMITS
                    )
            require(child.returncode == 0, "C++ feature preparation failed; logs retained")
        finally:
            for prior_signal, handler in previous.items():
                signal.signal(prior_signal, handler)
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
            runner.write_json(
                root / "feature-execution.json",
                dict(
                    command=command,
                    exit_code=child.returncode,
                    wall_seconds=time.monotonic() - started,
                    binary_sha256=study["binary_sha256"],
                    plan_sha256=runner.sha256(plan_path),
                ),
            )


def features(root: Path, study: dict[str, Any], lock: BinaryIO) -> dict[str, Any]:
    receipt_path = root / "feature-receipt.json"
    if receipt_path.exists():
        receipt = runner.read_json(receipt_path)
        validate_feature_receipt(root, study, receipt)
        return receipt
    require(
        not (root / "feature-plan.json").exists(),
        "incomplete feature preparation retained; use a new study directory",
    )
    rows = copy.deepcopy(study["feature_sources"])
    for index, row in enumerate(rows):
        path = Path(row["path"])
        require(signature(path) == row["stat"], f"source changed since preparation: {row['id']}")
        observed = runner.sha256(path)
        require(
            row["sha256"] is None or row["sha256"] == observed, f"source hash differs: {row['id']}"
        )
        require(signature(path) == row.pop("stat"), f"source changed during read: {row['id']}")
        row["sha256"] = observed
        runner.check_resources(runner.resource_observation(root), runner.LIMITS)
        runner.write_json(
            root / "progress.json",
            dict(status="HASHING_FEATURE_INPUTS", completed=index + 1, total=len(rows)),
            durable=False,
        )
    start, end = WINDOWS["history"]
    plan = dict(
        schema="grid-portfolio-selection-features-v1",
        sources=rows,
        source_manifest_sha256=digest(rows),
        start_ms=start // HOUR * HOUR,
        end_ms=(end + HOUR - 1) // HOUR * HOUR,
        output_file=str(root / "features.bin"),
    )
    plan_path = root / "feature-plan.json"
    runner.write_json(plan_path, plan)
    feature_child(root, study, lock, plan_path)
    receipt = runner.read_json(root / "feature-stdout.log")
    validate_feature_receipt(root, study, receipt)
    verified(Path(study["binary"]), study["binary_sha256"])
    runner.write_json(receipt_path, receipt)
    return receipt


def validate_feature_receipt(root: Path, study: dict[str, Any], receipt: dict[str, Any]) -> None:
    plan = runner.read_json(root / "feature-plan.json")
    require(len(plan["sources"]) == len(study["feature_sources"]), "feature source roster changed")
    for row, frozen in zip(plan["sources"], study["feature_sources"], strict=True):
        expected = {k: v for k, v in frozen.items() if k not in ("stat", "sha256")}
        require(
            {k: v for k, v in row.items() if k != "sha256"} == expected,
            "feature source metadata differs from the study",
        )
        require(
            frozen["sha256"] is None or row["sha256"] == frozen["sha256"],
            "feature trading source hash differs from the study",
        )
    start, end = WINDOWS["history"]
    expected_plan = dict(
        schema="grid-portfolio-selection-features-v1",
        sources=plan["sources"],
        source_manifest_sha256=digest(plan["sources"]),
        start_ms=start // HOUR * HOUR,
        end_ms=(end + HOUR - 1) // HOUR * HOUR,
        output_file=str(root / "features.bin"),
    )
    require(plan == expected_plan, "feature plan differs from the study contract")
    require(
        receipt["plan_sha256"] == digest({k: v for k, v in plan.items() if k != "output_file"})
        and receipt["source_manifest_sha256"] == plan["source_manifest_sha256"],
        "feature receipt does not bind the frozen inputs",
    )
    require(Path(receipt["path"]) == root / "features.bin", "unexpected feature cache location")
    verified(Path(receipt["path"]), receipt["sha256"])


def scenario_plan(
    study: dict[str, Any], period: str, order: str, control: bool, receipt: dict[str, Any]
) -> dict[str, Any]:
    start, end = study["windows"][period]
    plan: dict[str, Any] = copy.deepcopy(study["template"])
    plan.update(
        start_ms=start,
        end_ms=end,
        intraminute_order_v1=order.upper(),
        configurations=study["configurations"][:1] if control else study["configurations"][1:],
        selection_control_v1=True,
    )
    if not control:
        plan["selection_features"] = {k: receipt[k] for k in ("path", "sha256", "plan_sha256")}
    return plan


def check_control(pub: Publication, frame: dict[str, Any], period: str, order: str) -> None:
    rows, _months = financial_rows(frame)
    for scope, row in rows.items():
        old = pub.row("shortlist", period, order, scope, frame["id"])
        require(row["trade_hash"] == old["trade_hash"], "frozen control trade hash changed")
        for key in PARITY_FIELDS:
            if key not in old:
                continue
            require(key in row, f"new control omitted {key}")
            actual, expected = row[key], old[key]
            equal = actual == expected
            if isinstance(actual, str) and isinstance(expected, str):
                equal = Fraction(actual) == Fraction(expected)
            require(equal, f"frozen control differs: {period}/{order}/{scope}/{key}")


def completed_frames(
    root: Path, descriptor: dict[str, Any], study: dict[str, Any]
) -> list[dict[str, Any]]:
    directory = (root / descriptor["directory"]).resolve()
    require(directory.is_relative_to(root.resolve()), "result directory escaped the study")
    plan = runner.read_json(verified(directory / "plan.json", descriptor["plan_sha256"]))
    receipt = runner.read_json(root / "feature-receipt.json")
    expected = scenario_plan(
        study, descriptor["period"], descriptor["order"], descriptor["control"], receipt
    )
    require(
        plan == dict(expected, output_dir=str(directory / "engine")),
        "saved replay plan differs from the frozen study",
    )
    summary = runner.read_json(
        verified(directory / "engine/summary.json", descriptor["summary_sha256"])
    )
    return list(
        matrix._verified_results(
            summary,
            plan["configurations"],
            plan["sources"],
            full_history=False,
            expected_records=study["records"][descriptor["period"]],
            binary_sha256=study["binary_sha256"],
            statistics_required=True,
            result_dir=directory / "engine",
        )
    )


def run(root: Path, resume: bool = False) -> dict[str, Any]:
    root = root.resolve()
    study = read_study(root)
    if (root / "publication.json").exists():
        raise ValueError("study is already published; use export to inspect it")
    if (root / "runs").exists() and not resume:
        raise ValueError("existing runs retained; --resume is required to continue")
    with owned(root, study) as lock:
        receipt = features(root, study, lock)
        pub = Publication(Path(study["parent_publication"]))
        descriptors = []
        # Prove all four unchanged controls before spending time on the selection matrix.
        for control in (True, False):
            for period in ("overall", "history"):
                for order in ("ohlc", "olhc"):
                    name = f"{'control' if control else 'selection'}/{period}/{order}"
                    folder = root / "runs" / name
                    marker = folder / "verified.json"
                    if marker.exists():
                        descriptor = runner.read_json(marker)
                        frames = completed_frames(root, descriptor, study)
                    else:
                        folder.mkdir(parents=True, exist_ok=True)
                        number = 0
                        while (folder / f"attempt-{number:03d}").exists():
                            number += 1
                        work = folder / f"attempt-{number:03d}"
                        plan = scenario_plan(study, period, order, control, receipt)
                        runner.write_json(
                            root / "progress.json",
                            dict(status="REPLAYING", scenario=name, attempt=number),
                        )
                        frames = list(
                            execute(Path(study["binary"]), plan, work, study["records"][period])
                        )
                        descriptor = dict(
                            directory=str(work.relative_to(root)),
                            period=period,
                            order=order,
                            control=control,
                            configurations=len(frames),
                            plan_sha256=runner.sha256(work / "plan.json"),
                            summary_sha256=runner.sha256(work / "engine/summary.json"),
                        )
                    if control:
                        require(len(frames) == 1, "control scenario has extra configurations")
                        check_control(pub, frames[0], period, order)
                    else:
                        require(len(frames) == 36, "selection scenario is incomplete")
                        for frame in frames:
                            require(
                                isinstance(frame.get("portfolio_selection"), dict),
                                "engine omitted portfolio selection evidence",
                            )
                    if not marker.exists():
                        runner.write_json(marker, descriptor)
                    descriptors.append(descriptor)
        require(sum(r["configurations"] for r in descriptors) == 148, "incomplete study")
        publication = dict(
            schema=SCHEMA,
            status="VERIFIED",
            study_sha256=runner.sha256(root / "study.json"),
            feature_receipt_sha256=runner.sha256(root / "feature-receipt.json"),
            trajectories=148,
            scenarios=descriptors,
            verification="binary/source/accounting checks and four original-control comparisons",
            financial_model=study["financial_model"],
        )
        runner.write_json(root / "publication.json", publication)
        runner.write_json(root / "progress.json", dict(status="VERIFIED", trajectories=148))
        return publication


def _flat(value: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, item in value.items():
        name = f"{prefix}{key}"
        if isinstance(item, dict):
            result.update(_flat(item, name + "."))
        elif isinstance(item, list):
            result[name] = json.dumps(item, separators=(",", ":"), ensure_ascii=False)
        else:
            result[name] = item
    return result


def export(root: Path, output: Path) -> dict[str, Any]:
    root, output = root.resolve(), output.resolve()
    require(not output.exists(), "export output must be a new directory")
    study = read_study(root)
    publication = runner.read_json(root / "publication.json")
    require(
        publication.get("status") == "VERIFIED"
        and publication["study_sha256"] == runner.sha256(root / "study.json"),
        "study has no matching complete publication",
    )
    receipt = runner.read_json(
        verified(root / "feature-receipt.json", publication["feature_receipt_sha256"])
    )
    validate_feature_receipt(root, study, receipt)
    summaries: list[dict[str, Any]] = []
    months: list[dict[str, Any]] = []
    for descriptor in publication["scenarios"]:
        for frame in completed_frames(root, descriptor, study):
            rows, _ = financial_rows(frame)
            common = dict(
                period=descriptor["period"],
                order=descriptor["order"],
                control=descriptor["control"],
                config_id=frame["id"],
            )
            options = next(c for c in study["configurations"] if c["id"] == frame["id"])
            selection = options.get("portfolio_selection_v1", {})
            for scope, row in rows.items():
                summaries.append(
                    {
                        **common,
                        **selection,
                        "scope": scope,
                        **row,
                        **_flat(frame.get("portfolio_selection", {}), "selection."),
                    }
                )
            for scope, performance in [
                ("total", frame["performance"]["total"]),
                *((v["venue"], v) for v in frame["performance"]["venues"]),
            ]:
                months.extend(
                    {**common, **selection, "scope": scope, **m} for m in performance["monthly"]
                )
    require(len(summaries) == 148 * 6, "export scope count mismatch")
    output.mkdir(parents=True)
    receipts = {}
    for name, records in (
        ("summary.csv", summaries),
        ("monthly.csv", months),
        ("capacity-curve.csv", [r for r in summaries if r["scope"] == "total"]),
    ):
        fields = list(dict.fromkeys(k for row in records for k in row))
        path = output / name
        with path.open("x", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            writer.writerows(records)
            stream.flush()
            os.fsync(stream.fileno())
        receipts[name] = dict(rows=len(records), sha256=runner.sha256(path))
    result = dict(
        status="EXPORTED",
        publication_sha256=runner.sha256(root / "publication.json"),
        files=receipts,
        numbers="exact engine strings; no display rounding",
    )
    runner.write_json(output / "receipt.json", result)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    prep = sub.add_parser("prepare", help="freeze metadata only; do not read full histories")
    prep.add_argument("--output", type=Path, required=True)
    prep.add_argument("--binary", type=Path, required=True)
    prep.add_argument("--parent-publication", type=Path, default=DEFAULT_PARENT)
    prep.add_argument("--archive", type=Path, default=Path("/opt/datasets/crypto_1m"))
    prep.add_argument("--closure-progress", type=Path, default=DEFAULT_CLOSURE)
    prep.add_argument("--threads", type=int, default=8)
    feature = sub.add_parser(
        "features", help="build the immutable C++ feature cache under the lock"
    )
    feature.add_argument("--directory", type=Path, required=True)
    replay = sub.add_parser("run", help="verify four controls, then run 144 selection trajectories")
    replay.add_argument("--directory", type=Path, required=True)
    replay.add_argument(
        "--resume",
        action="store_true",
        help="reuse verified stages; restart interrupted stages in new directories",
    )
    report = sub.add_parser("export", help="export exact CSV summaries and capacity curves")
    report.add_argument("--directory", type=Path, required=True)
    report.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "prepare":
            result = prepare(
                args.output,
                args.binary,
                args.parent_publication,
                args.archive,
                args.closure_progress,
                args.threads,
            )
        elif args.command == "features":
            root = args.directory.resolve()
            study = read_study(root)
            with owned(root, study) as lock:
                result = features(root, study, lock)
        elif args.command == "run":
            result = run(args.directory, args.resume)
        else:
            result = export(args.directory, args.output)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(2, f"portfolio-selection: {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
