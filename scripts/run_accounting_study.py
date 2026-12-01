"""Replay the two published GRID periods with exact close-profit and spot-balance observations."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import closing
from fractions import Fraction
from pathlib import Path
from typing import Any

import msgpack  # type: ignore[import-untyped]

from scripts import research_sweep as runner
from scripts import research_sweep_matrix as matrix
from scripts.research_accounting_output import archive_match, financial_rows, require, write_shard
from scripts.research_sweep_binary import engine_results
from scripts.results_accounting import (
    PROFIT_FIELDS,
    Publication,
    _blocks,
    shard_descriptor,
    verified,
)
from scripts.results_shortlist import load
from scripts.results_viewer_jobs import DetailCatalog

ARCHIVE = Path("/opt/grid-runs")
ORIGINAL = ARCHIVE / "depth-matrix-20261122-nc93lrj3/full"
FRESH = ARCHIVE / "window-review-nov25-oct26-h0qZJUmR/fresh"
TOP = ARCHIVE / "grid-ten-history-range-20261127-iRwpza9w"
VIEW = ARCHIVE / "results-viewer-ssh/top10"
# SHA-256 pins for the results archives and source selection manifest.
SHORT_SHA = (
    "c2c893056eb1556d1dac64aa27cf89e7809974170a7ede79cf14aab7313da99b"  # pragma: allowlist secret
)
HIST_SHA = (
    "3c86cba33ee508cd0cbec6d510f961f525b2b219bf7e2724fc785a2fbbd95a34"  # pragma: allowlist secret
)
SOURCE_SHA = (
    "0ca427a5410fb2a71819a9c8a84e223d0dd58ca8f75d1ffafcea4fd444c20753"  # pragma: allowlist secret
)
WINDOWS = {"overall": [1761955200000, 1793491200000], "history": [1656936300000, 1794841500000]}
RECORDS = {"overall": 35363567, "history": 70628589}
LIMIT_MODEL = "limit_orders_v1"
BASE_PUBLICATION = ARCHIVE / "grid-rp-accounting-20261129-xF0UzUzG/publication.json"
BASE_PUBLICATION_SHA = (
    "eda5ffb497db4e9140442cdf8b451001b7818d858663916a4b73a0d09b840b50"  # pragma: allowlist secret
)


def _inputs(
    root: Path, limit_orders: bool = False
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    history = load(VIEW / "continuous-history-v1.bin", HIST_SHA)
    yearly = load(VIEW / "monthly-target.bin", SHORT_SHA)
    require(history["ranking_publication_sha256"] == SHORT_SHA, "top ten history ranks changed")
    top = runner.read_json(
        verified(TOP / "publication.json", history["history_publication_sha256"])
    )
    require(top["status"] == "VERIFIED", "full-history top ten unverified")
    study = runner.read_json(ORIGINAL / "matrix-study.json")
    parent = runner.read_json(
        ARCHIVE / "results-viewer-ssh/depth-matrix-20261122-nc93lrj3/final-publication.json"
    )
    require(
        parent["status"] == "COMPLETE"
        and parent["selection_manifest_sha256"] == SOURCE_SHA
        and matrix._digest(study["identity"]) == study["study_sha256"] == parent["study_sha256"],
        "matrix plan mismatch",
    )
    fresh = runner.read_json(FRESH.parent / "fresh-analysis/receipt.json")
    before = {}
    for period, folder, proof in (("overall", FRESH, fresh), ("history", ORIGINAL, parent)):
        for name, key in (("results.bin", "binary_sha256"), ("results.sqlite", "index_sha256")):
            verified(folder / name, proof[key])
        receipt = runner.read_json(
            verified(
                folder / "receipt.json",
                proof["full_receipt_sha256" if period == "history" else "source_receipt_sha256"],
            )
        )
        require(
            receipt["status"] == "COMPLETE"
            and receipt["configuration_count"] == 59367
            and receipt["processed_records_per_configuration"] == RECORDS[period]
            and receipt["study_sha256"] == study["study_sha256"],
            "source period receipt mismatch",
        )
        before[period] = proof["binary_sha256"]
    input_manifest = runner.read_json(verified(Path(study["preparation_path"]), SOURCE_SHA))
    sources = runner._engine_sources(input_manifest)
    configs = study["matrix"]["configurations"]
    require(
        matrix._digest(study["matrix"]) == matrix._digest(study["identity"]["matrix"]),
        "configuration list mismatch",
    )
    require(
        len(configs) == len({c["id"] for c in configs}) == 59367 and len(sources) == 109,
        "invalid matrix roster",
    )
    require(
        Counter(s["venue"] for s in sources)
        == {"bingx": 15, "gate": 5, "htx": 11, "kucoin": 26, "okx": 52},
        "venue selection differs",
    )
    builds = runner.read_json(root / "builds/builds.json")
    for record in builds.values():
        verified(Path(record["binary"]), record["binary_sha256"])
    template = matrix._batch_plan(study, sources, [configs[0]], root, diagnostic=True)
    template.pop("configurations")
    template.pop("output_dir")
    if limit_orders:
        template["execution_model"] = LIMIT_MODEL
    template_path = root / "matrix-template.json"
    if template_path.exists():
        require(runner.read_json(template_path) == template, "archived input template changed")
    else:
        runner.write_json(template_path, template)
    for group, items in (
        ("matrix", configs),
        ("shortlist", [r["parameters"] for r in yearly["rows"]]),
    ):
        target = root / f"{group}-parameters.bin"
        raw = msgpack.packb(items, use_bin_type=True)
        if target.exists():
            require(target.read_bytes() == raw, "parameter file changed")
        else:
            target.write_bytes(raw)
    ids = msgpack.packb(
        {"shortlist": [r["id"] for r in yearly["rows"]], "matrix": [c["id"] for c in configs]},
        use_bin_type=True,
    )
    target = root / "configuration-ids.bin"
    if target.exists():
        require(target.read_bytes() == ids, "configuration identity differs")
    else:
        target.write_bytes(ids)
    metadata = dict(
        schema="grid-rp-publication-v1",
        shortlist_sha256=SHORT_SHA,
        history_sha256=HIST_SHA,
        window_utc_ms=WINDOWS,
        archives_sha256=before,
        selection_sha256=SOURCE_SHA,
        selection=(
            "gap_free_own_span; reviewed prices, current CCXT rules; "
            "fewer than 60 consecutive identical flat minute records"
        ),
        venues=sorted({s["venue"] for s in sources}),
        roster=[
            {k: s[k] for k in ("id", "venue", "symbol", "first_ms", "last_ms")} for s in sources
        ],
        configuration_ranges={
            k: sorted({c[k] for c in configs}, key=Fraction)
            for k in ("step_pct", "tp_pct", "exchange_tp_pct", "global_tp_pct", "grid_depth_pct")
        },
        matrix_template_sha256=runner.sha256(root / "matrix-template.json"),
        parameters_sha256=runner.sha256(root / "matrix-parameters.bin"),
        builds_sha256=runner.sha256(root / "builds/builds.json"),
        ids_sha256=runner.sha256(target),
        matrix_binary=builds["matrix"],
        expected_configurations={"shortlist": 10, "matrix": 59367},
        historical_records=RECORDS,
    )
    if limit_orders:
        parent_pub = Publication(verified(BASE_PUBLICATION, BASE_PUBLICATION_SHA))
        for key in (
            "selection_sha256",
            "parameters_sha256",
            "ids_sha256",
            "window_utc_ms",
            "historical_records",
            "venues",
            "roster",
            "shortlist_sha256",
            "history_sha256",
        ):
            require(
                metadata[key] == parent_pub.manifest[key], f"comparison parent differs in {key}"
            )
        repo = Path(__file__).resolve().parents[1]
        model_sources = (
            "cpp/backtest/sweep.cpp",
            "cpp/backtest/sweep_limit_orders.inc",
            "cpp/backtest/sweep_pinned_orders.inc",
            "cpp/backtest/sweep_balance_observer.inc",
            "cpp/backtest/sweep_balance_scope.inc",
            "scripts/build_accounting_profiles.py",
            "scripts/research_accounting_output.py",
            "scripts/run_accounting_study.py",
        )
        includes = {p.name: runner.sha256(p) for p in (repo / "cpp/backtest").glob("sweep_*.inc")}
        for key, record in builds.items():
            if key != "matrix":
                require(
                    LIMIT_MODEL in record["execution_models"]
                    and record["include_sha256"] == includes,
                    "pinned profile was compiled against different order or balance logic",
                )
        metadata.update(
            execution_model=LIMIT_MODEL,
            comparison_parent=str(BASE_PUBLICATION),
            comparison_parent_sha256=parent_pub.sha256,
            shortlist_parameters_sha256=runner.sha256(root / "shortlist-parameters.bin"),
            control_id=yearly["control_id"],
            execution_sources_sha256={name: runner.sha256(repo / name) for name in model_sources},
        )
    return (
        metadata,
        configs,
        {
            "shortlist": yearly,
            "history": history,
            "publication": top,
            "template": template,
            "builds": builds,
        },
    )


def _input_short(
    inputs: dict[str, Any], rank: int, period: str, order: str
) -> tuple[dict[str, Any], str, dict[str, Any]]:
    row = inputs["shortlist"]["rows"][rank]
    key = f"runs/full-{order}/rank{rank + 1:02}"
    historical = inputs["publication"]["runs"][key]
    if period == "history":
        origin = TOP / key
        binding = inputs["history"]["rows"][rank]["bindings"][order]
    else:
        proof = runner.read_json(
            verified(ARCHIVE / row["study"] / "publication.json", row["publication_sha256"])
        )
        binding = row["bindings"][order]
        origin = next(
            ARCHIVE / row["study"] / stage
            for stage, ev in proof["runs"].items()
            if f"fresh-{order}" in Path(stage).parts
            and ev["sha256"].get(str(ARCHIVE / row["study"] / stage / "plan.json"))
            == binding["plan_sha256"]
        )
    plan = runner.read_json(verified(origin / "plan.json", binding["plan_sha256"]))
    summary = runner.read_json(verified(origin / "engine/summary.json", binding["summary_sha256"]))
    verified(origin / "engine/configurations.bin", binding["frames_sha256"])
    (archive,) = [f for f in engine_results(origin / "engine", summary) if f["id"] == row["id"]]
    require(
        archive["trade_hash"] == binding["trade_hash"]
        and row["parameters"] in plan["configurations"]
        and plan["sources"] == inputs["template"]["sources"]
        and plan["intraminute_order_v1"] == order.upper(),
        "published top-ten binding mismatch",
    )
    return dict(plan, configurations=[row["parameters"]]), historical["binary_sha256"], archive


def _matrix_parent(period: str, first: int, end: int) -> Iterator[dict[str, Any]]:
    directory = FRESH if period == "overall" else ORIGINAL
    with (
        closing(matrix._readonly(directory / "results.sqlite")) as con,
        (directory / "results.bin").open("rb") as handle,
    ):
        for offset, size, checksum in con.execute(
            "SELECT offset,size,sha256 FROM configurations "
            "WHERE ordinal>=? AND ordinal<? ORDER BY ordinal",
            (first, end),
        ):
            yield matrix.decode_result(
                matrix._read_payload(handle, offset, size, checksum), checksum
            )


def execute(
    binary: Path, plan: dict[str, Any], work: Path, expected: int
) -> Iterator[dict[str, Any]]:
    plan = dict(plan, output_dir=str(work / "engine"))
    work.mkdir(parents=True, exist_ok=True)
    if (work / "execution.json").is_file():
        event = runner.read_json(work / "execution.json")
        require(
            event["exit_code"] == 0
            and not event["cancelled"]
            and not event["resource_error"]
            and event["binary_sha256"] == runner.sha256(binary)
            and runner.read_json(work / "plan.json") == plan
            and runner.sha256(work / "plan.json") == event["plan_sha256"],
            "incompatible existing execution",
        )
    else:
        event = runner.engine_run(
            binary, plan, work, work / "progress.json", checkpoint_grace_seconds=None
        )
    summary = runner.read_json(verified(work / "engine/summary.json", event["summary_sha256"]))
    require(
        summary.get("execution_model", "legacy") == plan.get("execution_model", "legacy"),
        "executable did not apply the requested execution model",
    )
    require(
        event["exit_code"] == 0 and not event["resource_error"] and not event["cancelled"],
        "accounting replay incomplete",
    )
    if plan.get("balance_statistics") == "hourly":
        require(
            summary["configuration_count"] == len(plan["configurations"]) == 1,
            "hourly series requires exactly one configuration",
        )
        series = work / "engine/series.bin"
        checksum = runner.sha256(series)
        binding = {
            "config_id": plan["configurations"][0]["id"],
            "build_sha256": event["binary_sha256"],
            "plan_sha256": event["plan_sha256"],
            "configuration_sha256": summary["fingerprint"]["configurations_sha256"],
            "series_sha256": checksum,
            "series_bytes": series.stat().st_size,
        }
        receipt = work / "series-binding.json"
        if receipt.exists():
            require(binding == runner.read_json(receipt), "native hourly series binding changed")
        else:
            runner.write_json(receipt, binding)
    yield from matrix._verified_results(
        summary,
        plan["configurations"],
        plan["sources"],
        full_history=False,
        expected_records=expected,
        binary_sha256=event["binary_sha256"],
        statistics_required=True,
        result_dir=work / "engine",
    )


def matrix_plan(
    template: dict[str, Any], configs: list[dict[str, Any]], period: str, order: str, hourly: bool
) -> dict[str, Any]:
    start, end = WINDOWS[period]
    return dict(
        template,
        configurations=configs,
        start_ms=start,
        end_ms=end,
        intraminute_order_v1=order.upper(),
        balance_statistics="hourly" if hourly else "summary",
        trace=False,
        keep_results=False,
        resume=False,
        threads=1 if hourly else 32,
    )


def run_detail(
    pub: Publication, period: str, order: str, config_id: str, workdir: Path
) -> dict[str, Any]:
    template = runner.read_json(
        verified(pub.root / "matrix-template.json", pub.manifest["matrix_template_sha256"])
    )
    parameters = msgpack.unpackb(
        verified(
            pub.root / "matrix-parameters.bin", pub.manifest["parameters_sha256"]
        ).read_bytes(),
        raw=False,
    )
    ordinal = pub.ordinals["matrix"][config_id]
    cfg = parameters[ordinal]
    require(cfg["id"] == config_id, "detail roster does not match")
    build = pub.manifest["matrix_binary"]
    binary = verified(Path(build["binary"]), build["binary_sha256"])
    plan = matrix_plan(template, [cfg], period, order, True)
    require(
        plan.get("execution_model") == pub.manifest.get("execution_model"),
        "detail replay execution model mismatch",
    )
    directory, _ = pub._locate("matrix", period, order, config_id)
    with closing(DetailCatalog(directory)) as cat:
        (expected,) = _blocks(cat, "binding", "total", ordinal, ordinal + 1)

    def compare(frame: dict[str, Any]) -> None:
        require(
            frame["trade_hash"] == expected["trade_hash"]
            and frame["pair_fingerprint"] == expected["pairs"],
            "detail trade or position fingerprint differs",
        )
        rows, months = financial_rows(frame)
        for scope, row in rows.items():
            saved = pub.row("matrix", period, order, scope, config_id)
            # Earlier publications recorded signed RP only. Require every field they published.
            if saved.keys().isdisjoint(PROFIT_FIELDS):
                row = {k: v for k, v in row.items() if k not in PROFIT_FIELDS}
            require(
                row == saved,
                "replay financial mismatch",
            )
            published = list(pub.months("matrix", period, order, scope, config_id))
            from scripts.results_accounting import MONTH_FIELDS

            require(
                [[m[k] for k in MONTH_FIELDS] for m in published] == months[scope],
                "replay monthly mismatch",
            )

    workdir.mkdir(parents=True, exist_ok=True)
    write_shard(
        workdir / "catalog",
        execute(binary, plan, workdir, RECORDS[period]),
        ordinal,
        {"parent": pub.sha256, "config_id": config_id, "period": period, "order": order},
        workdir / "engine/series.bin",
        compare,
        runner._ACTIVE_JOB_ROOT or workdir,
    )
    return shard_descriptor(workdir / "catalog", workdir, ordinal, ordinal + 1)


def calibration(
    root: Path, configs: list[dict[str, Any]], template: dict[str, Any], binary: Path
) -> None:
    folder = root / "calibration"
    old = Path("/opt/grid-builds/depth-matrix-test/grid_backtest")
    # A fixed real day includes simultaneous markets and crosses the UTC hour boundary.
    samples = [configs[i * (len(configs) - 1) // 31] for i in range(32)]
    start = WINDOWS["overall"][0]
    stop = start + 86_400_000
    expected = matrix._window_records(template["sources"], (start, stop))
    native = dict(template, configurations=samples, start_ms=start, end_ms=stop, threads=32)
    limit_orders = template.get("execution_model") == LIMIT_MODEL
    if not limit_orders:
        verified(old, runner.read_json(ORIGINAL / "receipt.json")["binary_sha256"])
    old_rows = (
        [] if limit_orders else list(execute(old, native, folder / "published-ohlc", expected))
    )
    timings = {}
    for order in ("ohlc", "olhc"):
        previous = None
        for threads in (32,) if order == "ohlc" and not limit_orders else (1, 32):
            name = f"{order}-{threads}"
            plan = dict(
                native,
                balance_statistics="summary",
                intraminute_order_v1=order.upper(),
                threads=threads,
            )
            rows = list(execute(binary, plan, folder / name, expected))
            for i, row in enumerate(rows):
                financial_rows(row)
                if order == "ohlc" and not limit_orders:
                    archive_match(row, old_rows[i])
            if previous is not None:
                require(previous == rows, f"{order} results differ between one and 32 threads")
            previous = rows
            timings[name] = runner.read_json(folder / name / "execution.json")["wall_seconds"]
        if limit_orders:
            hourly = dict(
                native,
                configurations=samples[:1],
                threads=1,
                balance_statistics="hourly",
                intraminute_order_v1=order.upper(),
            )
            directory = folder / f"{order}-hourly"
            # Exercise the same binary writer and financial reconstruction used by a detail request.
            sample = list(execute(binary, hourly, directory, expected))
            require(
                previous is not None and sample == previous[:1],
                "hourly accounting and summary produce different results",
            )
            with tempfile.TemporaryDirectory(dir=directory) as temporary:
                write_shard(
                    Path(temporary) / "catalog",
                    sample,
                    0,
                    {"execution_model": LIMIT_MODEL, "order": order},
                    directory / "engine/series.bin",
                    resource_root=root,
                )
    runner.write_json(
        folder / "verified.json",
        dict(
            status="VERIFIED",
            window=[start, stop],
            records=expected,
            configurations=len(samples),
            seconds=timings,
            binary_sha256=runner.sha256(binary),
        ),
    )


def _interrupted_plan(
    active: dict[str, Any],
    identity: dict[str, Any],
    plan: dict[str, Any],
    binary: Path,
    work: Path,
) -> tuple[dict[str, Any], Path | None]:
    if (active.get("scenario"), active.get("first")) != (identity["scenario"], identity["first"]):
        return plan, None
    require(active.get("identity", identity) == identity, "interrupted batch identity changed")

    def scratch(key: str) -> Path:
        path = Path(active[key])
        require(
            path.is_dir()
            and path.resolve() == path
            and path.parent == work.parent.resolve()
            and path.name.startswith(f".{identity['first']:06d}-")
            and not (path / "engine").is_symlink(),
            "invalid interrupted batch scratch directory",
        )
        return path

    previous = scratch("workdir")
    # A second interruption can happen after copying and before engine_run binds the new plan.
    if not (previous / "execution-start.json").exists() and active.get("checkpoint_workdir"):
        previous = scratch("checkpoint_workdir")
    engine = previous / "engine"
    saved_path = previous / "plan.json"
    start_path = previous / "execution-start.json"
    has_checkpoint = any(
        (engine / f"checkpoint.{name}.json").exists() for name in ("latest", "previous")
    )
    if saved_path.exists():
        saved = runner.read_json(saved_path)
        require(
            Path(saved["output_dir"]) == engine
            and isinstance(saved.get("resume", False), bool)
            and saved == dict(plan, output_dir=str(engine), resume=saved.get("resume", False)),
            "interrupted batch plan differs from requested scenario, parameters or sources",
        )
    if start_path.exists():
        start = runner.read_json(start_path)
        require(
            saved_path.is_file()
            and start["plan_sha256"] == runner.sha256(saved_path)
            and start["binary_sha256"] == runner.sha256(binary),
            "interrupted batch plan or executable binding changed",
        )
    if not has_checkpoint:
        return plan, None
    require(start_path.is_file() and saved_path.is_file(), "missing interrupted checkpoint binding")
    return runner.copy_checkpoint(binary, previous, work), previous


def run(root: Path, batch_size: int, resume: bool, limit_orders: bool = False) -> None:
    started = time.monotonic()
    runner._ACTIVE_JOB_ROOT = root
    metadata, configs, items = _inputs(root, limit_orders)
    identity = matrix._digest(metadata)
    studyfile = root / "study.json"
    if studyfile.exists():
        require(
            resume and runner.read_json(studyfile) == metadata,
            "explicit resume with identical study required",
        )
    else:
        runner.write_json(studyfile, metadata)
    parts: dict[str, list[Any]] = {}
    completed = 0
    with runner.HeavyJobLock():
        active_file = root / "active.json"
        interrupted = runner.read_json(active_file) if resume and active_file.exists() else {}
        calibration(root, configs, items["template"], Path(items["builds"]["matrix"]["binary"]))
        for group, period, order in (
            (g, p, o)
            for g in ("shortlist", "matrix")
            for p in ("overall", "history")
            for o in ("ohlc", "olhc")
        ):
            scenario = f"{group}/{period}/{order}"
            total = 10 if group == "shortlist" else len(configs)
            stride = 1 if group == "shortlist" else batch_size
            parts[scenario] = []
            for first in range(0, total, stride):
                end = min(total, first + stride)
                final = root / "catalog" / scenario / f"{first:06d}"
                marker = final / "verified.json"
                batch_identity = {
                    "study": identity,
                    "scenario": scenario,
                    "first": first,
                    "end": end,
                }
                runner.write_json(
                    root / "progress.json",
                    dict(
                        status="RUNNING",
                        scenario=scenario,
                        first=first,
                        end=end,
                        verified_trajectories=completed,
                        total=237508,
                        wall_seconds=time.monotonic() - started,
                    ),
                )
                if not marker.is_file():
                    require(not final.exists(), "incomplete published directory")
                    if group == "shortlist":
                        plan, build_key, parent = _input_short(items, first, period, order)
                        # Preserve eager/detailed drawdown tracking only for inputs that used it.
                        plan.update(
                            balance_statistics="hourly", trace=False, resume=False, threads=1
                        )
                        if limit_orders:
                            plan["execution_model"] = LIMIT_MODEL
                        references = iter(()) if limit_orders else iter([parent])
                    else:
                        plan = matrix_plan(
                            items["template"], configs[first:end], period, order, False
                        )
                        build_key = "matrix"
                        references = (
                            _matrix_parent(period, first, end)
                            if order == "ohlc" and not limit_orders
                            else iter(())
                        )
                    build = items["builds"][build_key]
                    binary = verified(Path(build["binary"]), build["binary_sha256"])
                    original = not limit_orders and (group == "shortlist" or order == "ohlc")

                    def compare(
                        row: dict[str, Any],
                        original: bool = original,
                        references: Iterator[dict[str, Any]] = references,
                    ) -> None:
                        if original:
                            archive_match(row, next(references))

                    final.parent.mkdir(parents=True, exist_ok=True)
                    # Each final shard is immutable. Abandoned workdirs are retained on failure.
                    work = Path(tempfile.mkdtemp(prefix=f".{first:06d}-", dir=final.parent))
                    plan, copied_from = _interrupted_plan(
                        interrupted, batch_identity, plan, binary, work
                    )
                    runner.write_json(
                        active_file,
                        {
                            "workdir": str(work),
                            "scenario": scenario,
                            "first": first,
                            "identity": batch_identity,
                            "checkpoint_workdir": str(copied_from) if copied_from else None,
                        },
                    )
                    frames = execute(binary, plan, work, RECORDS[period])
                    count = write_shard(
                        work / "catalog",
                        frames,
                        first,
                        batch_identity,
                        work / "engine/series.bin" if group == "shortlist" else None,
                        compare,
                        root,
                    )
                    require(
                        count == end - first and next(references, None) is None,
                        "batch coverage mismatch",
                    )
                    runner.write_json(
                        work / "catalog/verified.json",
                        {
                            "identity": batch_identity,
                            "execution_seconds": runner.read_json(work / "execution.json")[
                                "wall_seconds"
                            ],
                            "records": RECORDS[period],
                            "reference_compared": original,
                            **({"execution_model": LIMIT_MODEL} if limit_orders else {}),
                            "binary_sha256": build["binary_sha256"],
                            "plan_sha256": runner.sha256(work / "plan.json"),
                            "native_summary_sha256": runner.sha256(work / "engine/summary.json"),
                            "data_sha256": runner.sha256(work / "catalog/details.bin"),
                            "index_sha256": runner.sha256(work / "catalog/details.sqlite"),
                        },
                    )
                    os.replace(work / "catalog", final)
                    shutil.rmtree(work)
                proof = runner.read_json(marker)
                require(proof["identity"] == batch_identity, "batch belongs to another run")
                descriptor = shard_descriptor(final, root, first, end)
                require(
                    all(proof[k] == descriptor[k] for k in ("data_sha256", "index_sha256")),
                    "corrupt staged accounting shard",
                )
                parts[scenario].append(descriptor)
                completed += end - first
        require(completed == 237508, "incomplete study")
        for s in items["template"]["sources"]:
            verified(Path(s["path"]), s["sha256"])
        runner.write_json(
            root / "publication.json",
            {
                **metadata,
                "status": "VERIFIED",
                "wall_seconds": time.monotonic() - started,
                "scenarios": parts,
                "verified_trajectories": completed,
            },
        )
        runner.write_json(
            root / "progress.json",
            {
                "status": "VERIFIED",
                "verified_trajectories": completed,
                "publication_sha256": runner.sha256(root / "publication.json"),
            },
        )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--batch-size", type=int, default=1024, choices=(128, 256, 512, 1024))
    parser.add_argument("--resume", action="store_true")
    parser.add_argument(
        "--activate-after-audit",
        action="store_true",
        help="Verify the finished catalogue and switch the results viewer",
    )
    parser.add_argument(
        "--limit-orders", action="store_true", help="Use event-based LIMIT orders for the new study"
    )
    args = parser.parse_args(argv)
    root = args.root.resolve()
    try:
        run(root, args.batch_size, args.resume, args.limit_orders)
        if args.activate_after_audit:
            # The research worker can outlive a viewer update. Import the publisher
            # and its readers together in a fresh interpreter after the study commits.
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "scripts.publish_accounting_study",
                    str(root / "publication.json"),
                    "--activate",
                ],
                cwd=Path(__file__).resolve().parents[1],
                check=True,
                stderr=subprocess.PIPE,
                text=True,
            )
    except Exception as error:
        message = f"{type(error).__name__}: {error}"
        if isinstance(error, subprocess.CalledProcessError) and isinstance(error.stderr, str):
            sys.stderr.write(error.stderr)
            if detail := error.stderr.strip():
                message += "\n" + detail.splitlines()[-1]
        runner.write_json(root / "failure.json", {"status": "FAILED", "error": message})
        raise


if __name__ == "__main__":
    main()
