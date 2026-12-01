"""Reproduce missing positive-closure statistics for selected published accounting shards."""

from __future__ import annotations

import argparse
import os
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, nullcontext
from pathlib import Path
from typing import Any, BinaryIO

import msgpack  # type: ignore[import-untyped]

from scripts import research_sweep as runner
from scripts import run_accounting_study as study
from scripts.research_accounting_output import require
from scripts.results_accounting import PROFIT_FIELDS, Publication, _blocks, _shard, verified
from scripts.results_accounting_profit import DEFAULT_ROOT, _identity, _read, write_profit_shard
from scripts.results_shortlist import load
from scripts.results_viewer_jobs import DetailCatalog


def replay(
    pub: Publication,
    group: str,
    order: str,
    periods: Sequence[str],
    root: Path,
    first: int = 0,
    batches: int | None = None,
    on_shard: Callable[[str, int, int, str], None] | None = None,
    *,
    owned_lock: BinaryIO | None = None,
) -> int:
    """Return the number of newly written shards. Published archives are read-only."""
    require(group in {"shortlist", "matrix"} and order in {"olhc", "ohlc"}, "unknown scenario")
    require(bool(periods) and set(periods) <= {"overall", "history"}, "unknown period")
    require(first >= 0 and (batches is None or batches > 0), "invalid batch selection")
    require(not root.resolve().is_relative_to(pub.root.resolve()), "output inside source archive")
    meta = pub.manifest
    tmpl = runner.read_json(
        verified(pub.root / "matrix-template.json", meta["matrix_template_sha256"])
    )
    model = meta.get("execution_model")
    require(
        model in (None, study.LIMIT_MODEL) and tmpl.get("execution_model") == model,
        "unsupported or inconsistent execution model",
    )
    inputs: dict[str, Any] = {"template": tmpl}
    configs = []
    if group == "matrix":
        configs = msgpack.unpackb(
            verified(pub.root / "matrix-parameters.bin", meta["parameters_sha256"]).read_bytes()
        )
        require(
            [c["id"] for c in configs] == list(pub.ordinals[group]), "matrix parameters misaligned"
        )
    else:
        history = load(study.VIEW / "continuous-history-v1.bin", meta["history_sha256"])
        shortlist = load(study.VIEW / "monthly-target.bin", meta["shortlist_sha256"])
        require(
            [r["id"] for r in shortlist["rows"]] == list(pub.ordinals[group]),
            "shortlist roster differs",
        )
        inputs.update(
            shortlist=shortlist,
            history=history,
            publication=runner.read_json(
                verified(study.TOP / "publication.json", history["history_publication_sha256"])
            ),
            builds=runner.read_json(
                verified(pub.root / "builds/builds.json", meta["builds_sha256"])
            ),
        )

    total_written = 0
    if owned_lock is not None:
        require(owned_lock.fileno() == runner._ACTIVE_LOCK_FD, "replay requires the owned worker")
    with runner.HeavyJobLock() if owned_lock is None else nullcontext(owned_lock):
        root.mkdir(parents=True, exist_ok=True)
        previous, runner._ACTIVE_JOB_ROOT = runner._ACTIVE_JOB_ROOT, root
        try:
            for period in dict.fromkeys(periods):
                parts = [p for p in pub._parts(group, period, order) if p["first"] >= first]
                require(
                    bool(parts) and parts[0]["first"] == first,
                    "first ordinal must start a published shard",
                )
                for part in parts[:batches]:
                    start, end = part["first"], part["end"]
                    address = root / pub.sha256 / group / period / order / f"{start:06}.bin"
                    if address.exists():
                        _read(address, _identity(pub, group, period, order, part))
                        if on_shard:
                            on_shard(period, start, end, "VERIFIED_SUPPLEMENT")
                        continue
                    directory = _shard(pub.root, part)
                    runner.check_resources(
                        runner.resource_observation(root, os.getpid()), runner.LIMITS
                    )
                    with closing(DetailCatalog(directory)) as catalog:
                        # New tables already carry all five fields.
                        scopes = ["total", *meta["venues"]]
                        if all(
                            sum(
                                len(page["rows"])
                                for page in _blocks(catalog, "table", scope, start, end)
                                if set(PROFIT_FIELDS) <= set(page["fields"])
                            )
                            == end - start
                            for scope in scopes
                        ):
                            if on_shard:
                                on_shard(period, start, end, "VERIFIED_NATIVE")
                            continue
                        if group == "shortlist":
                            require(
                                end == start + 1, "shortlist shard must contain one configuration"
                            )
                            plan, build_key, _ = study._input_short(inputs, start, period, order)
                            build = inputs["builds"][build_key]
                            if model:
                                plan["execution_model"] = model
                        else:
                            plan = study.matrix_plan(tmpl, configs[start:end], period, order, False)
                            build = meta["matrix_binary"]
                        require(
                            [plan.get("start_ms"), plan.get("end_ms")]
                            == meta["window_utc_ms"][period]
                            and plan["intraminute_order_v1"] == order.upper()
                            and plan.get("execution_model") == model,
                            "replay period, order or model differs",
                        )
                        binary = verified(Path(build["binary"]), build["binary_sha256"])
                        plan.update(
                            balance_statistics="none",
                            resume=False,
                            trace=False,
                            chart_mode="on_demand",
                            keep_charts=False,
                            keep_results=False,
                            threads=1 if group == "shortlist" else 32,
                        )
                        plan.pop("detail_mode", None)
                        plan.pop("chart_pair_source_id", None)
                        with tempfile.TemporaryDirectory(dir=root, prefix=".replay-") as scratch:
                            if on_shard:
                                on_shard(period, start, end, "REPLAYING")
                            frames = study.execute(
                                binary, plan, Path(scratch), meta["historical_records"][period]
                            )
                            bindings = _blocks(catalog, "binding", "total", start, end)
                            checked = _check_bindings(frames, bindings, root)
                            print(f"{group}/{period}/{order} [{start}, {end})", flush=True)
                            write_profit_shard(pub, group, period, order, start, checked, root=root)
                            if on_shard:
                                on_shard(period, start, end, "VERIFIED_REPLAY")
                        total_written += 1
        finally:
            runner._ACTIVE_JOB_ROOT = previous
    return total_written


def _check_bindings(
    frames: Iterator[dict[str, Any]], bindings: Iterator[dict[str, Any]], root: Path
) -> Iterator[dict[str, Any]]:
    last = 0.0
    for frame, saved in zip(frames, bindings, strict=True):
        require(
            frame["id"] == saved["config_id"]
            and frame["trade_hash"] == saved["trade_hash"]
            and frame["pair_fingerprint"] == saved["pairs"],
            "replay trade or pair fingerprint mismatch",
        )
        now = time.monotonic()
        if now - last >= 1:
            runner.check_resources(runner.resource_observation(root, os.getpid()), runner.LIMITS)
            last = now
        yield frame


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("publication", type=Path)
    parser.add_argument("--publication-sha256", required=True)
    parser.add_argument("--group", required=True, choices=["shortlist", "matrix"])
    parser.add_argument("--order", required=True, choices=["olhc", "ohlc"])
    parser.add_argument("--period", action="append", choices=["overall", "history"])
    parser.add_argument("--output", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--first-ordinal", type=int, default=0)
    parser.add_argument(
        "--batches", type=int, help="Maximum number of consecutive shards per period"
    )
    args = parser.parse_args()
    publication = Publication(verified(args.publication, args.publication_sha256))
    print(
        replay(
            publication,
            args.group,
            args.order,
            args.period or ["overall", "history"],
            args.output,
            args.first_ordinal,
            args.batches,
        ),
        "new verified shards",
    )
