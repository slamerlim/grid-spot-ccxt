"""Run the paired GRID matrix and the full policy comparison for its three leaders."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import shutil
import statistics
import tempfile
import time
import zlib
from contextlib import ExitStack, closing, nullcontext
from fractions import Fraction
from pathlib import Path
from typing import Any, cast

import msgpack  # type: ignore[import-untyped]

from scripts import portfolio_risk_admission as admission
from scripts import portfolio_risk_output as output
from scripts import portfolio_risk_profile as profiling
from scripts import portfolio_selection_study as selection
from scripts import (
    replay_accounting_profit,
    research_sweep_binary,
    research_sweep_matrix,
    restore_accounting_profit,
    results_accounting,
    results_accounting_profit,
    results_viewer_jobs,
)
from scripts import research_sweep as runner
from scripts.research_accounting_output import require, write_shard
from scripts.results_accounting import (
    PROFIT_FIELDS,
    Publication,
    _blocks,
    shard_descriptor,
    verified,
)
from scripts.results_accounting_profit import ProfitArchive
from scripts.results_viewer_jobs import DetailCatalog
from scripts.run_accounting_study import _interrupted_plan, execute

SCHEMA = "grid-portfolio-risk-matrix-v1"
MODES = ("baseline", "risk")
PERIODS = ("overall", "history")
ORDERS = ("olhc", "ohlc")
GROUPS = ("matrix", "shortlist")
MINUTE = 60_000
PAIR_FILES = ("details.bin", "details.sqlite")
PROFILE_WINDOW = (1790812800000, 1791417600000)  # Oct 1–8, 2026 UTC.
PROFILE_POLICY = {"top_k": 20, "score": "protected", "weight": "sqrt"}
CODE = (
    __file__,
    output.__file__,
    profiling.__file__,
    admission.__file__,
    replay_accounting_profit.__file__,
    restore_accounting_profit.__file__,
    selection.__file__,
    runner.__file__,
    research_sweep_binary.__file__,
    research_sweep_matrix.__file__,
    results_accounting.__file__,
    results_accounting_profit.__file__,
    results_viewer_jobs.__file__,
    str(Path(write_shard.__code__.co_filename)),
    str(Path(execute.__code__.co_filename)),
)


def _code_hashes() -> dict[str, str]:
    return {str(Path(p).resolve()): runner.sha256(Path(p)) for p in CODE if p is not None}


def _inputs(pub: Publication) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]]]:
    meta = pub.manifest
    template = runner.read_json(
        verified(pub.root / "matrix-template.json", meta["matrix_template_sha256"])
    )
    configs = {}
    for group, key in (
        ("matrix", "parameters_sha256"),
        ("shortlist", "shortlist_parameters_sha256"),
    ):
        rows = msgpack.unpackb(
            verified(pub.root / f"{group}-parameters.bin", meta[key]).read_bytes(), raw=False
        )
        require([r["id"] for r in rows] == list(pub.ordinals[group]), "parameter roster changed")
        configs[group] = rows
    return template, configs


def prepare(root: Path, binary: Path, parent: Path, archive: Path, closure: Path) -> dict[str, Any]:
    require(not root.exists(), "choose a new study directory")
    require(not root.is_relative_to(archive), "output must be outside the archive")
    pub = Publication(parent)
    require(pub.manifest["execution_model"] == "limit_orders_v1", "a LIMIT publication is required")
    tmpl, configs = _inputs(pub)
    require([len(configs[g]) for g in GROUPS] == [59_367, 10], "unexpected matrix roster")
    require(len(tmpl["sources"]) == 109, "unexpected trading source count")
    require(binary.is_file() and os.access(binary, os.X_OK), "compiled executable is unavailable")
    root.mkdir(parents=True)
    retained = root / "grid_backtest"
    shutil.copy2(binary, retained)
    require(runner.sha256(binary) == runner.sha256(retained), "executable changed during freeze")
    identity = {
        "schema": SCHEMA,
        "parent_publication": str(pub.path),
        "parent_sha256": pub.sha256,
        "binary": str(retained),
        "binary_sha256": runner.sha256(retained),
        "closure_progress": str(closure),
        "code": _code_hashes(),
        "windows": pub.manifest["window_utc_ms"],
        "records": pub.manifest["historical_records"],
        "feature_sources": selection.inventory(archive, tmpl["sources"]),
        "configuration_counts": pub.manifest["expected_configurations"],
        "matrix_trajectories": 475_016,
        "ranking": (
            "common complete UTC months, positive, above 10% of month's peak spent, worst USDT, ID"
        ),
    }
    runner.write_json(root / "study.json", identity)
    runner.write_json(root / "prepared.json", {"study_sha256": runner.sha256(root / "study.json")})
    return identity


def _check_closure(study: dict[str, Any]) -> dict[str, Any] | None:
    path = Path(study["closure_progress"])
    progress = runner.read_json(path)
    status = progress["status"]
    if status != "VERIFIED":
        require(
            status not in ("FAILED", "BLOCKED", "CANCELLED"), f"preceding restoration: {status}"
        )
        return None
    receipt = runner.read_json(verified(path.parent / "receipt.json", progress["receipt_sha256"]))
    require(
        receipt["status"] == "VERIFIED" and receipt["limit_publication"] == study["parent_sha256"],
        "preceding restoration belongs to another publication",
    )
    return receipt


def _record_count(sources: list[dict[str, Any]], window: tuple[int, int]) -> int:
    return sum(
        max(0, min(window[1], r["last_ms"] + MINUTE) - max(window[0], r["first_ms"])) // MINUTE
        for r in sources
    )


def _policy_key(policy: dict[str, Any]) -> str:
    return f"k{policy['top_k']:02}-{policy['score'][0]}{policy['weight'][0]}"


def _with_policy(
    cfg: dict[str, Any], policy: dict[str, Any], *, suffix: bool = False
) -> dict[str, Any]:
    # The two matrix arms use the original IDs. Only multiple variants of one
    # strategy within a single engine batch need distinct native IDs.
    return {
        **cfg,
        "id": cfg["id"] + ("+" + _policy_key(policy) if suffix else ""),
        "portfolio_selection_v1": policy,
    }


def _finite_equal(a: Any, b: Any) -> bool:
    if a == b:
        return True
    if isinstance(a, str) and isinstance(b, str):
        try:
            return Fraction(a) == Fraction(b)
        except (ZeroDivisionError, ValueError):
            return False
    return False


class MatrixRun:
    def __init__(self, root: Path):
        self.root = root
        self.study = self._read()
        self.binary = Path(self.study["binary"])
        self.pub = Publication(Path(self.study["parent_publication"]))
        self.template, self.configs = _inputs(self.pub)
        self.sources = self.template["sources"]
        require(
            [s["id"] for s in self.sources] == sorted(s["id"] for s in self.sources),
            "source order differs from the engine's pair ordinal order",
        )
        self.scopes = ("total", *self.pub.manifest["venues"])
        self.ids = {cfg["id"]: (group, cfg) for group in GROUPS for cfg in self.configs[group]}
        require(len(self.ids) == 59_377, "configuration identities overlap")
        self.started = time.monotonic()
        self.verified = 0
        self.period_progress: dict[str, Any] = {}
        self.active: dict[str, Any] = {}
        self.feature: dict[str, str] = {}
        self.tmpfs_frames = False
        self.restoration: dict[str, Any] = {}

    def _read(self) -> dict[str, Any]:
        marker = runner.read_json(self.root / "prepared.json")
        study = runner.read_json(verified(self.root / "study.json", marker["study_sha256"]))
        require(
            study["schema"] == SCHEMA and study["code"] == _code_hashes(),
            "study implementation changed",
        )
        verified(Path(study["binary"]), study["binary_sha256"])
        verified(Path(study["parent_publication"]), study["parent_sha256"])
        return study

    def progress(self, status: str, **context: Any) -> None:
        runner.write_json(
            self.root / "progress.json",
            {
                "status": status,
                "verified_trajectories": self.verified,
                "expected_matrix_trajectories": self.study["matrix_trajectories"],
                "elapsed_seconds": time.monotonic() - self.started,
                **getattr(self, "period_progress", {}),
                **context,
            },
        )

    def plan(
        self,
        cfgs: list[dict[str, Any]],
        group: str,
        period: str,
        order: str,
        *,
        window: tuple[int, int] | None = None,
        threads: int = 32,
        optimized: bool = True,
        trace: bool = False,
    ) -> dict[str, Any]:
        plan = dict(self.template)
        for key in ("entry_rules_v1", "detail_mode", "chart_bins", "output_dir"):
            plan.pop(key, None)
        start, end = window or self.study["windows"][period]
        selected = any("portfolio_selection_v1" in cfg for cfg in cfgs)
        plan.update(
            configurations=cfgs,
            start_ms=start,
            end_ms=end,
            threads=threads,
            intraminute_order_v1=order.upper(),
            selection_control_v1=group == "shortlist",
            balance_statistics="summary",
            statistics_mode="monthly_v1",
            pair_monthly_v1=True,
            result_output="framed_msgpack_v1",
            chart_mode="on_demand",
            keep_results=False,
            keep_charts=False,
            trace=False,
            resume=False,
            summary_stdout=False,
        )
        if trace:
            plan.update(
                trade_trace_v1=True, max_timestamp_groups=min(plan["max_timestamp_groups"], 128)
            )
        if selected:
            plan["selection_features"] = self.feature
            plan["selection_optimizations"] = optimized
            if trace:
                plan["selection_decision_trace"] = True
        return plan

    def _parent_check(
        self,
        frame: dict[str, Any],
        sums: dict[str, Any],
        months: dict[str, Any],
        saved: tuple[dict[str, Any], ...],
        archive: ProfitArchive,
    ) -> None:
        binding, previous_months, *previous = saved
        require(
            frame["id"] == binding["config_id"]
            and frame["trade_hash"] == binding["trade_hash"]
            and frame["pair_fingerprint"] == binding["pairs"],
            f"baseline trade or pair fingerprint differs: {frame['id']}",
        )
        for scope, row in zip(self.scopes, previous, strict=True):
            old = archive.enrich(row, scope)
            require(all(field in old for field in PROFIT_FIELDS), "preceding restoration lacks P")
            new = sums[scope]
            for key, value in old.items():
                # Only the hourly UI's optional first replacement witness is outside this summary.
                if key == "first_buy_replacement_ms":
                    continue
                require(
                    _finite_equal(new.get(key), value),
                    f"baseline {frame['id']}/{scope}/{key} differs",
                )
            expected = previous_months["scopes"][scope]
            require(
                len(expected) == len(months[scope])
                and all(
                    _finite_equal(old_value, new_value)
                    for old_month, new_month in zip(expected, months[scope], strict=True)
                    for old_value, new_value in zip(old_month, new_month, strict=True)
                ),
                f"baseline {frame['id']}/{scope} monthly totals differ",
            )

    def _descriptor(self, dest: Path, identity: dict[str, Any]) -> dict[str, Any]:
        proof = runner.read_json(dest / "verified.json")
        require(proof["identity"] == identity, "saved batch identity changed")
        desc = shard_descriptor(dest, self.root, identity["first"], identity["end"])
        require(
            all(proof[k] == desc[k] for k in ("index_sha256", "data_sha256")), "saved batch changed"
        )
        if identity["trace"]:
            for name, checksum in proof["trace_sha256"].items():
                verified(dest / name, checksum)
        return {**desc, "measurements": proof["measurements"]}

    def batch(
        self,
        name: str,
        group: str,
        period: str,
        order: str,
        cfgs: list[dict[str, Any]],
        first: int = 0,
        *,
        parent: bool = False,
        window: tuple[int, int] | None = None,
        threads: int = 32,
        optimized: bool = True,
        trace: bool = False,
    ) -> dict[str, Any]:
        dest = self.root / "catalog" / name / period / order / group / f"{first:06d}"
        plan = self.plan(
            cfgs,
            group,
            period,
            order,
            window=window,
            threads=threads,
            optimized=optimized,
            trace=trace,
        )
        if name.startswith("profile/"):
            plan["selection_profile"] = True
        if name.startswith("profile/tmpfs-") or (
            self.tmpfs_frames and group == "matrix" and name in MODES
        ):
            plan["tmpfs_frame_staging_v1"] = True
        end = first + len(cfgs)
        identity = {
            "study": runner.sha256(self.root / "study.json"),
            "scenario": f"{name}/{period}/{order}/{group}",
            "first": first,
            "end": end,
            "plan": selection.digest(plan),
            "trace": trace,
        }
        if dest.exists():
            return self._descriptor(dest, identity)
        dest.parent.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix=f".{first:06d}-", dir=dest.parent))
        plan, copied = _interrupted_plan(self.active, identity, plan, self.binary, work)
        active = {
            "identity": identity,
            "scenario": identity["scenario"],
            "first": first,
            "workdir": str(work),
            "checkpoint_workdir": str(copied) if copied else None,
        }
        runner.write_json(self.root / "active.json", active)
        self.progress("REPLAYING", **active, end=end)
        expected_records = _record_count(self.sources, (plan["start_ms"], plan["end_ms"]))
        if window is None:
            require(expected_records == self.study["records"][period], "published calendar changed")
        start = time.monotonic()
        comparisons = (
            iter(output.baseline_rows(self.pub, group, period, order, first, end))
            if parent
            else iter(())
        )
        closure_output = Path(self.restoration["output"])
        context = (
            ProfitArchive(self.pub, group, period, order, root=closure_output)
            if parent
            else nullcontext()
        )
        expected_policies = {cfg["id"]: cfg.get("portfolio_selection_v1") for cfg in cfgs}
        with context as archive:

            def extra(
                cat: DetailCatalog,
                ordinal: int,
                frame: dict[str, Any],
                sums: dict[str, Any],
                months: dict[str, Any],
            ) -> None:
                if archive is not None:
                    self._parent_check(frame, sums, months, next(comparisons), archive)
                settings = expected_policies[frame["id"]]
                observed = frame.get("portfolio_selection")
                require((settings is None) == (observed is None), "selection mode differs")
                if settings is not None:
                    require(
                        isinstance(observed, dict)
                        and all(observed.get(k) == value for k, value in settings.items()),
                        "published policy differs from its plan",
                    )
                output.write_extra(cat, ordinal, frame, self.sources)

            count = write_shard(
                work / "catalog",
                execute(self.binary, plan, work, expected_records),
                first,
                identity,
                None,
                resource_root=self.root,
                extra=extra,
            )
        require(
            count == len(cfgs) and next(comparisons, None) is None, "batch completeness mismatch"
        )
        execution = runner.read_json(work / "execution.json")
        native = execution["summary"]
        catalog = work / "catalog"
        trace_sha256 = self._trace_files(work, catalog, plan) if trace else {}
        proof = {
            "identity": identity,
            "records": expected_records,
            "data_sha256": runner.sha256(catalog / PAIR_FILES[0]),
            "index_sha256": runner.sha256(catalog / PAIR_FILES[1]),
            "trace_sha256": trace_sha256,
            "measurements": {
                "wall_seconds": time.monotonic() - start,
                "engine_seconds": execution["wall_seconds"],
                "rss_bytes": execution["observed_peak_rss_bytes"],
                "records": expected_records,
                "native_bytes": native["binary_configurations"]["bytes"],
                "tmpfs_frame_bytes": native.get("tmpfs_staged_frame_bytes", 0),
                "catalog_bytes": sum((catalog / f).stat().st_size for f in PAIR_FILES),
                "metrics": native.get("timings", {}),
                "selection_profile": native.get("selection_profile"),
            },
        }
        runner.write_json(catalog / "verified.json", proof)
        os.rename(catalog, dest)
        _sync(dest.parent)
        runner.write_json(self.root / "active.json", {})
        self.active = {}
        shutil.rmtree(work)
        if copied is not None:
            shutil.rmtree(copied)
        return {
            "directory": str(dest.relative_to(self.root)),
            "first": first,
            "end": end,
            "bytes": (dest / PAIR_FILES[0]).stat().st_size,
            "data_sha256": proof["data_sha256"],
            "index_sha256": proof["index_sha256"],
            "measurements": proof["measurements"],
        }

    @staticmethod
    def _trace_files(work: Path, dest: Path, plan: dict[str, Any]) -> dict[str, str]:
        from scripts.results_viewer_jobs import _raw_frames

        files = {}
        binding = _case_row(dest, 0, "binding")
        digest = bytes(32)
        counts = {"trade": 0, "decision": 0}
        buffers: dict[str, list[dict[str, Any]]] = {kind: [] for kind in counts}
        # Stream into the same bounded, verified frame layout as financial rows.
        trace_dir = dest / "trace"
        trace_dir.mkdir()
        with closing(DetailCatalog(trace_dir, create=True)) as cat:

            def flush(kind: str) -> None:
                rows = buffers[kind]
                if rows:
                    cat.put(kind, "total", counts[kind] - len(rows), {"rows": rows})
                    rows.clear()

            for row in _raw_frames(work / "engine/series.bin"):
                if row["kind"] == "trade_v1":
                    value = row["trade"]
                    canonical = json.dumps(
                        value,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode()
                    digest = hashlib.sha256(digest + canonical).digest()
                    kind = "trade"
                elif row["kind"] == "selection_decision_v1":
                    value = row
                    kind = "decision"
                else:
                    continue
                buffers[kind].append(value)
                counts[kind] += 1
                if len(buffers[kind]) == 1024:
                    flush(kind)
            for kind in counts:
                flush(kind)
            require(digest.hex() == binding["trade_hash"], "trace trade chain differs")
            cat.commit(
                {"id": plan["configurations"][0]["id"], "records": counts},
                complete=True,
            )
        for name in PAIR_FILES:
            path = trace_dir / name
            files[str(path.relative_to(dest))] = runner.sha256(path)
        _sync(trace_dir)
        return files

    def by_rank(
        self, catalog: dict[str, list[dict[str, Any]]], period: str
    ) -> dict[str, list[dict[str, Any]]]:
        arms = {}
        for order in ORDERS:
            arm = {}
            for part in catalog[f"{period}/{order}"]:
                path = self.root / part["directory"]
                with closing(DetailCatalog(path)) as cat:
                    for row in cat.rows("risk", "total"):
                        require(row["id"] not in arm, "duplicate ranking ID")
                        arm[row["id"]] = row["scores"]
            arms[order] = arm
        return output.rankings(arms["olhc"], arms["ohlc"])


def _sync(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _save_binary(path: Path, value: Any) -> str:
    packed = msgpack.packb(value, use_bin_type=True)
    data = zlib.compress(packed, level=3)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(temporary, path)
            _sync(path.parent)
        finally:
            temporary.unlink(missing_ok=True)
    return hashlib.sha256(data).hexdigest()


def _policies(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    return [r["portfolio_selection_v1"] for r in selection.configurations(cfg)[1:]]


def _calibrate(job: MatrixRun, control: dict[str, Any]) -> dict[str, Any]:
    window = (job.study["windows"]["history"][0], job.study["windows"]["overall"][0])
    configs = [control] + [_with_policy(control, p, suffix=True) for p in _policies(control)]
    parts = {}
    for order in ORDERS:
        part = job.batch("calibration", "shortlist", "history", order, configs, window=window)
        parts[f"history/{order}"] = [part]
    results = job.by_rank(parts, "history")
    by_id = {cfg["id"]: cfg["portfolio_selection_v1"] for cfg in configs[1:]}
    winner = next(r for r in results["total_pnl"] if r["id"] in by_id)
    selected = cast(dict[str, Any], by_id[winner["id"]])
    runner.write_json(
        job.root / "calibration.json",
        {
            "window": list(window),
            "policy": selected,
            "winner": winner,
            "rankings": results,
            "catalog": parts,
        },
    )
    return selected


def _sample(rows: list[dict[str, Any]], count: int) -> list[dict[str, Any]]:
    return [rows[i * len(rows) // count] for i in range(count)]


def _profile(job: MatrixRun, policy: dict[str, Any]) -> dict[str, Any]:
    group = "matrix"
    window = PROFILE_WINDOW
    source = job.configs[group]
    before_rows = [_with_policy(c, PROFILE_POLICY) for c in _sample(source, 128)]
    proof = []
    for repeat in range(3):
        switches = (False, True) if repeat % 2 == 0 else (True, False)
        for optimized in switches:
            desc = job.batch(
                f"profile/cache-{repeat}-{int(optimized)}",
                group,
                "overall",
                "olhc",
                before_rows,
                window=window,
                optimized=optimized,
            )
            proof.append({**desc, "optimized": optimized, "repeat": repeat})
    reference = proof[0]["data_sha256"]
    require(all(p["data_sha256"] == reference for p in proof), "optimized results differ")
    cache_times = {
        flag: statistics.median(
            d["measurements"]["wall_seconds"] for d in proof if d["optimized"] == flag
        )
        for flag in (False, True)
    }
    optimized = cache_times[True] < 0.95 * cache_times[False]
    decisions = []
    for flag in (False, True):
        part = job.batch(
            f"profile/decisions-{int(flag)}",
            group,
            "overall",
            "olhc",
            before_rows[:1],
            window=window,
            optimized=flag,
            trace=True,
        )
        proof_file = runner.read_json(job.root / part["directory"] / "verified.json")
        decisions.append((part["data_sha256"], proof_file["trace_sha256"]["trace/details.bin"]))
    require(decisions[0] == decisions[1], "optimized trade or risk decision sequence differs")
    serial = job.batch(
        "profile/serial",
        group,
        "overall",
        "olhc",
        before_rows,
        window=window,
        threads=1,
        optimized=optimized,
    )
    require(serial["data_sha256"] == reference, "32-thread and serial results differ")
    sizes = (128, 512, 1024)
    samples: list[dict[str, Any]] = []
    spools: list[dict[str, Any]] = []
    for i in range(3):
        for size in sizes[i:] + sizes[:i]:
            for mode in MODES if i % 2 == 0 else MODES[::-1]:
                configs = _sample(source, size)
                if mode == "risk":
                    configs = [_with_policy(row, policy) for row in configs]
                stages = ["disk", "tmpfs"] if mode == "risk" and size == 128 else ["disk"]
                for stage in stages if i % 2 == 0 else reversed(stages):
                    label = f"{mode}-{size}-{i}" if stage == "disk" else f"tmpfs-{size}-{i}"
                    desc = job.batch(
                        f"profile/{label}",
                        group,
                        "overall",
                        "olhc",
                        configs,
                        window=window,
                        optimized=optimized,
                    )
                    if len(stages) == 2:
                        spools.append({**desc, "stage": stage})
                    if stage == "disk":
                        samples.append({**desc, "size": size, "mode": mode})
    for size in sizes:
        for mode in MODES:
            hashes = {d["data_sha256"] for d in samples if d["size"] == size and d["mode"] == mode}
            require(len(hashes) == 1, "profiling repeats differ")
    rates = {
        size: sum(
            statistics.median(
                d["measurements"]["wall_seconds"]
                for d in samples
                if d["size"] == size and d["mode"] == mode
            )
            / size
            for mode in MODES
        )
        for size in sizes
    }
    stride = min(k for k, speed in rates.items() if speed <= 1.05 * min(rates.values()))
    result = {
        "window": list(window),
        "cache_equivalence": proof,
        "decision_parity": decisions,
        "serial": serial,
        "samples": samples,
        "selection_optimizations": optimized,
        "median_per_config_seconds": rates,
        "cache_median_seconds": {"old": cache_times[False], "new": cache_times[True]},
        "batch_size": stride,
        "cache_conditions": "OS page cache retained; rotating warm repetitions",
        "frame_staging": profiling.choose_staging(spools),
        "functions": profiling.profile_paths(job, policy, optimized, window, _sample(source, 24)),
    }
    job.tmpfs_frames = result["frame_staging"]["selected"] == "tmpfs"
    runner.write_json(job.root / "profile.json", result)
    return result


def _storage_pilot(
    job: MatrixRun, policy: dict[str, Any], optimized: bool, period: str
) -> dict[str, Any]:
    sample = _sample(job.configs["matrix"], 128)
    projected = 0
    remaining_bytes = 0
    study_hash = runner.sha256(job.root / "study.json")
    samples = []
    largest_native = 0
    for mode in MODES:
        cfgs = sample if mode == "baseline" else [_with_policy(cfg, policy) for cfg in sample]
        for order in ORDERS:
            part = job.batch(f"storage/{mode}", "matrix", period, order, cfgs, optimized=optimized)
            stats = part["measurements"]
            bytes_per_config = -(-stats["catalog_bytes"] // len(sample))
            projected += bytes_per_config * len(job.ids)
            completed = 0
            directory = job.root / "catalog" / mode / period / order
            for marker in directory.glob("*/*/verified.json"):
                identity = runner.read_json(marker)["identity"]
                require(
                    identity["study"] == study_hash
                    and identity["scenario"].startswith(f"{mode}/{period}/{order}/")
                    and 0 <= identity["first"] < identity["end"],
                    "published size estimate includes an incompatible batch",
                )
                completed += identity["end"] - identity["first"]
            require(completed <= len(job.ids), "size estimate exceeds configuration roster")
            remaining_bytes += bytes_per_config * (len(job.ids) - completed)
            largest_native = max(largest_native, stats["native_bytes"])
            samples.append({"mode": mode, "period": period, "order": order, **part})
    # Finished data, a 1,024-result native spool, index/checkpoint/trace headroom.
    existing = runner.resource_observation(job.root)["artifact_bytes"]
    required = existing + remaining_bytes + 8 * largest_native + 4 * 1024**3
    limits = job.template["runtime_limits"]
    free = shutil.disk_usage(job.root).free
    result = {
        "samples": samples,
        "projected_catalog_bytes": projected,
        "remaining_catalog_bytes": remaining_bytes,
        "required_artifact_bytes": required,
        "free_disk_bytes": free,
        "limit_bytes": limits["max_output_bytes"],
    }
    runner.write_json(job.root / f"storage-{period}.json", result)
    require(
        required < limits["max_output_bytes"], "measured output exceeds the study artifact limit"
    )
    require(
        free - (required - existing) >= limits["min_free_disk_bytes"],
        "insufficient disk for measured output",
    )
    return result


def _paired_period(
    job: MatrixRun, period: str, policy: dict[str, Any], profile: dict[str, Any]
) -> dict[str, Any]:
    reports: dict[str, Any] = {
        mode: {"parts": {f"{period}/{order}": [] for order in ORDERS}} for mode in MODES
    }
    size = profile["batch_size"]
    # Only completed production matrix batches contribute to the ETA. Shortlist
    # profiles have different costs, and a restart reuses the original measurements.
    recent: dict[tuple[str, str], list[float]] = {}
    counts = {(mode, order): 0 for mode in MODES for order in ORDERS}
    roster_size = len(job.configs["matrix"])
    expected = 4 * len(job.ids)
    processed = 0
    job.period_progress = {"period": period, "period_expected_trajectories": expected}
    for group in ("shortlist", "matrix"):
        source = job.configs[group]
        stride = size if group == "matrix" else len(source)
        for first in range(0, len(source), stride):
            same = source[first : first + stride]
            selected = [_with_policy(cfg, policy) for cfg in same]
            for order in ORDERS:
                for mode in MODES:
                    part = job.batch(
                        mode,
                        group,
                        period,
                        order,
                        same if mode == "baseline" else selected,
                        first,
                        parent=mode == "baseline",
                        optimized=profile["selection_optimizations"],
                    )
                    require(
                        (part["first"], part["end"]) == (first, first + len(same)),
                        "paired batch ordinals differ",
                    )
                    reports[mode]["parts"][f"{period}/{order}"].append(part)
                    processed += len(same)
                    job.verified += len(same)
                    job.period_progress["period_verified_trajectories"] = processed
                    if group == "matrix":
                        key = (mode, order)
                        counts[key] += len(same)
                        seconds = part["measurements"]["wall_seconds"]
                        recent[key] = (recent.get(key, []) + [seconds / len(same)])[-8:]
                        if len(recent) == len(counts):
                            job.period_progress["estimated_remaining_matrix_seconds"] = round(
                                sum(
                                    (roster_size - counts[k]) * statistics.median(recent[k])
                                    for k in counts
                                )
                            )
                    job.progress(
                        "VERIFIED_BATCH",
                        mode=mode,
                        order=order,
                        group=group,
                        first=first,
                        end=part["end"],
                    )
    require(processed == expected, "paired period coverage differs")
    for mode, report in reports.items():
        rankings = job.by_rank(report["parts"], period)
        require(
            all({r["id"] for r in rows} == job.ids.keys() for rows in rankings.values()),
            "ranking differs from configuration roster",
        )
        path = job.root / f"rank-{mode}-{period}.bin"
        report["rankings"] = {period: {"path": path.name, "sha256": _save_binary(path, rankings)}}
        report["leaders"] = {period: {metric: rows[0] for metric, rows in rankings.items()}}
    return reports


def _case_part(
    job: MatrixRun, catalog: dict[str, Any], base_id: str, period: str, order: str
) -> tuple[Path, int]:
    group, _ = job.ids[base_id]
    ordinal = job.pub.ordinals[group][base_id]
    for part in catalog["parts"][f"{period}/{order}"]:
        path = job.root / part["directory"]
        if path.parent.name == group and part["first"] <= ordinal < part["end"]:
            return path, ordinal
    raise ValueError("configuration absent from published catalog")


def _case_row(path: Path, ordinal: int, kind: str = "risk", scope: str = "total") -> dict[str, Any]:
    with closing(DetailCatalog(path)) as cat:
        (row,) = _blocks(cat, kind, scope, ordinal, ordinal + 1)
    return cast(dict[str, Any], row)


def _audit_part(root: Path, part: dict[str, Any]) -> Path:
    path = root / str(part["directory"])
    require(path.resolve().is_relative_to(root), "catalog escaped its study")
    verified(path / "details.bin", part["data_sha256"])
    verified(path / "details.sqlite", part["index_sha256"])
    with closing(DetailCatalog(path)) as cat:
        require(
            cat.metadata("complete") is True
            and cat.metadata("committed_bytes") == (path / "details.bin").stat().st_size,
            "batch has an uncommitted tail",
        )
        count = part["end"] - part["first"]
        rows = dict(
            cat.connection.execute(
                "SELECT kind,COUNT(*) FROM records WHERE scope='total' GROUP BY kind"
            )
        )
        require(
            all(rows.get(kind) == count for kind in ("binding", "months", "pair_months", "risk")),
            "catalog lacks complete financial/pair evidence",
        )
    return path


def _audit(
    job: MatrixRun,
    arms: tuple[dict[str, Any], ...],
    extra: dict[str, Any],
    traces: list[dict[str, Any]],
) -> None:
    for mode, arm in zip(MODES, arms, strict=True):
        for period, ranking in arm["rankings"].items():
            require(ranking["path"] == f"rank-{mode}-{period}.bin", "rank file identity changed")
            verified(job.root / ranking["path"], ranking["sha256"])
        for key, parts in arm["parts"].items():
            covered = dict.fromkeys(GROUPS, 0)
            for part in parts:
                group = Path(part["directory"]).parent.name
                require(part["first"] == covered[group], f"gap in {mode}/{key}/{group}")
                _audit_part(job.root, part)
                covered[group] = part["end"]
            require(covered == job.study["configuration_counts"], "final coverage differs")
    for item in extra.values():
        for part in item["parts"].values():
            require(part["end"] - part["first"] == 35, "incomplete leader sweep")
            _audit_part(job.root, part)
    for part in traces:
        path = _audit_part(job.root, part)
        proof = runner.read_json(path / "verified.json")
        require(len(proof["trace_sha256"]) == 2, "missing verified trace")
        for name, checksum in proof["trace_sha256"].items():
            verified(path / name, checksum)


def _select_leaders(
    job: MatrixRun,
    baseline: dict[str, Any],
    risk: dict[str, Any],
    common: dict[str, Any],
    optimized: bool,
) -> dict[str, Any]:
    extra = {}
    baseline_ids = sorted({r["id"] for r in baseline["leaders"]["overall"].values()})
    for i, cid in enumerate(baseline_ids):
        group, cfg = job.ids[cid]
        remaining = [p for p in _policies(cfg) if p != common]
        require(len(remaining) == 35, "common policy is outside the comparison roster")
        configs = [_with_policy(cfg, p, suffix=True) for p in remaining]
        parts, winners, descriptors = {}, {}, {}
        for period in PERIODS:
            arms = {}
            for order in ORDERS:
                part = job.batch(f"leaders/{i}", group, period, order, configs, optimized=optimized)
                parts[f"{period}/{order}"] = part
                with closing(DetailCatalog(job.root / part["directory"])) as cat:
                    arm = {r["id"]: r["scores"] for r in cat.rows("risk", "total")}
                for name, catalog in (("baseline", baseline), (_policy_key(common), risk)):
                    source, ordinal = _case_part(job, catalog, cid, period, order)
                    arm[name] = _case_row(source, ordinal)["scores"]
                arms[order] = arm
            ranks = output.rankings(arms["olhc"], arms["ohlc"])
            require(all(len(rows) == 37 for rows in ranks.values()), "leader sweep is incomplete")
            descriptors[period] = ranks
            winners[period] = {metric: rows[0] for metric, rows in ranks.items()}
        extra[cid] = {"parts": parts, "rankings": descriptors, "leaders": winners}
    return extra


def _trace_leaders(
    job: MatrixRun,
    baseline: dict[str, Any],
    risk: dict[str, Any],
    special: dict[str, Any],
    common: dict[str, Any],
    optimized: bool,
) -> list[dict[str, Any]]:
    chosen: dict[tuple[str, str, str], tuple[dict[str, Any], Path, int]] = {}
    control = job.pub.manifest["control_id"]
    for mode, catalog in (("baseline", baseline), ("risk", risk)):
        for period in PERIODS:
            ids = {r["id"] for r in catalog["leaders"][period].values()} | {control}
            for cid in ids:
                cfg = job.ids[cid][1]
                if mode == "risk":
                    cfg = _with_policy(cfg, common)
                for order in ORDERS:
                    path, ordinal = _case_part(job, catalog, cid, period, order)
                    chosen[f"{mode}/{cid}", period, order] = (cfg, path, ordinal)
    for cid, report in special.items():
        cfg = job.ids[cid][1]
        lookup = {_with_policy(cfg, p, suffix=True)["id"]: p for p in _policies(cfg) if p != common}
        for period in PERIODS:
            for winner in {r["id"] for r in report["leaders"][period].values()}:
                if winner not in lookup:
                    mode = "baseline" if winner == "baseline" else "risk"
                    catalog = baseline if mode == "baseline" else risk
                    candidate = cfg if mode == "baseline" else _with_policy(cfg, common)
                    for order in ORDERS:
                        path, ordinal = _case_part(job, catalog, cid, period, order)
                        chosen[f"{mode}/{cid}", period, order] = (candidate, path, ordinal)
                    continue
                selected = _with_policy(cfg, lookup[winner], suffix=True)
                for order in ORDERS:
                    part = report["parts"][f"{period}/{order}"]
                    peers = [p for p in _policies(cfg) if p != common]
                    ordinal = next(i for i, p in enumerate(peers) if p == lookup[winner])
                    chosen[winner, period, order] = (
                        selected,
                        job.root / part["directory"],
                        ordinal,
                    )
    traces = []
    for index, ((label, period, order), (cfg, source, ordinal)) in enumerate(
        sorted(chosen.items())
    ):
        cid = cfg["id"].split("+", 1)[0]
        group = job.ids[cid][0]
        desc = job.batch(
            f"trace/{index:03d}", group, period, order, [cfg], optimized=optimized, trace=True
        )
        copied = job.root / desc["directory"]
        require(
            _case_row(source, ordinal, "binding") == _case_row(copied, 0, "binding"),
            "trace trade hash changed",
        )
        for kind in ("pair_months", "months", "risk"):
            require(
                _case_row(source, ordinal, kind) == _case_row(copied, 0, kind),
                "trace financial evidence changed",
            )
        traces.append({"id": label, "period": period, "order": order, **desc})
    return traces


def run(root: Path, *, resume: bool = False, wait: bool = False) -> dict[str, Any]:
    job = MatrixRun(root)
    published = root / "publication.json"
    require(not published.exists(), "study is already published")
    active = root / "active.json"
    require(resume or not (root / "catalog").exists(), "explicit --resume is required")
    if active.is_file():
        job.active = runner.read_json(active)
    with ExitStack() as ownership:
        while True:
            try:
                lock = ownership.enter_context(selection.owned_worker(root))
                break
            except BlockingIOError:
                if not wait:
                    raise
                job.progress("WAITING_FOR_HEAVY_WORKER")
                time.sleep(30)
        dependency_wait = time.monotonic() - job.started
        job.started = time.monotonic()
        require(job.study["code"] == _code_hashes(), "implementation changed while waiting")
        closure = Path(job.study["closure_progress"])
        job.progress("VERIFYING_ANNUAL_LIMIT_P")
        job.restoration = admission.verify_period(root, job.pub, closure, "overall", lock=lock)
        admission_hashes = {"overall": runner.sha256(root / "p-admission-overall.json")}
        for order in ORDERS:
            job.batch(
                "baseline", "shortlist", "overall", order, job.configs["shortlist"], parent=True
            )
        if resume and not (root / "feature-receipt.json").exists():
            partial = sorted(root.glob("feature-*.json")) + sorted(root.glob("feature-*.log"))
            partial += list(root.glob("features.bin*"))
            if partial:
                retained = Path(tempfile.mkdtemp(prefix="feature-attempt-", dir=root))
                for path in partial:
                    os.rename(path, retained / path.name)
        feature = selection.features(root, job.study, lock)
        job.feature = {k: feature[k] for k in ("path", "sha256", "plan_sha256")}
        control = job.ids[job.pub.manifest["control_id"]][1]
        policy = _calibrate(job, control)
        profile = _profile(job, policy)
        optimized = profile["selection_optimizations"]
        full: dict[str, Any] = {
            mode: {"parts": {}, "rankings": {}, "leaders": {}} for mode in MODES
        }
        projected_bytes = 0
        for period in PERIODS:
            job.period_progress = {}
            if period == "history":
                job.progress("RESTORING_HISTORY_LIMIT_P")
                job.restoration = admission.verify_period(
                    root, job.pub, closure, period, lock=lock, restore_missing=True
                )
                admission_hashes[period] = runner.sha256(root / f"p-admission-{period}.json")
            storage = _storage_pilot(job, policy, optimized, period)
            projected_bytes += storage["projected_catalog_bytes"]
            reports = _paired_period(job, period, policy, profile)
            for mode in MODES:
                for kind, items in reports[mode].items():
                    full[mode][kind].update(items)
            if period == "overall":
                job.progress("AUDITING_ANNUAL")
                _audit(job, (reports["baseline"], reports["risk"]), {}, [])
                for source in job.sources:
                    verified(Path(source["path"]), source["sha256"])
                selection.validate_feature_receipt(root, job.study, feature)
                runner.check_resources(runner.resource_observation(root), runner.LIMITS)
                annual = {
                    "schema": SCHEMA,
                    "status": "VERIFIED_PERIOD",
                    "period": period,
                    "window_utc_ms": job.study["windows"][period],
                    "matrix_trajectories": job.verified,
                    "study_sha256": runner.sha256(root / "study.json"),
                    "p_admission_sha256": admission_hashes[period],
                    "feature_receipt_sha256": runner.sha256(root / "feature-receipt.json"),
                    "policy": policy,
                    **reports,
                }
                annual_file = root / "annual-publication.json"
                if annual_file.exists():
                    require(runner.read_json(annual_file) == annual, "annual publication changed")
                else:
                    runner.write_json(annual_file, annual)
                job.progress("VERIFIED_ANNUAL", publication_sha256=runner.sha256(annual_file))
        job.period_progress = {}
        baseline, risk = full["baseline"], full["risk"]
        require(
            job.verified == job.study["matrix_trajectories"], "paired calculation is incomplete"
        )
        special = _select_leaders(job, baseline, risk, policy, profile["selection_optimizations"])
        trace = _trace_leaders(
            job, baseline, risk, special, policy, profile["selection_optimizations"]
        )
        job.progress("AUDITING")
        _audit(job, (baseline, risk), special, trace)
        for source in job.sources:
            verified(Path(source["path"]), source["sha256"])
        selection.validate_feature_receipt(root, job.study, feature)
        runner.check_resources(runner.resource_observation(root), runner.LIMITS)
        summary = {
            "schema": SCHEMA,
            "status": "VERIFIED",
            "matrix_trajectories": job.verified,
            "study_sha256": runner.sha256(root / "study.json"),
            "feature_receipt_sha256": runner.sha256(root / "feature-receipt.json"),
            "policy": policy,
            "baseline": baseline,
            "risk": risk,
            "leader_sweeps": special,
            "traces": trace,
            "elapsed_seconds": time.monotonic() - job.started,
            "dependency_wait_seconds": dependency_wait,
            "projected_catalog_bytes": projected_bytes,
            "p_admission_sha256": admission_hashes,
            "annual_publication_sha256": runner.sha256(root / "annual-publication.json"),
            "resources": runner.resource_observation(root),
        }
        runner.write_json(published, summary)
        job.progress("VERIFIED", publication_sha256=runner.sha256(published))
        return summary


def show(
    root: Path, cid: str, period: str, order: str, scope: str, pair: str | None
) -> dict[str, Any]:
    path = root / "publication.json"
    if not path.exists():
        require(period == "overall", "full-history results are not verified yet")
        path = root / "annual-publication.json"
        require(path.is_file(), "annual results are not verified yet")
    manifest = runner.read_json(path)
    study = runner.read_json(verified(root / "study.json", manifest["study_sha256"]))
    pub = Publication(verified(Path(study["parent_publication"]), study["parent_sha256"]))
    require(
        manifest["schema"] == SCHEMA
        and (
            manifest["status"] == "VERIFIED"
            if path.name == "publication.json"
            else manifest["status"] == "VERIFIED_PERIOD" and manifest.get("period") == period
        ),
        "invalid publication",
    )
    require(scope in ("total", *pub.manifest["venues"]), "unknown scope")
    group = next((g for g in GROUPS if cid in pub.ordinals[g]), None)
    require(group is not None, "unknown configuration ID")
    assert group is not None
    ordinal = pub.ordinals[group][cid]
    data: dict[str, Any] = {"id": cid, "period": period, "order": order, "scope": scope}
    data["policy"] = manifest["policy"]
    if pair is not None:
        template, _ = _inputs(pub)
        source_index = next((i for i, s in enumerate(template["sources"]) if s["id"] == pair), -1)
        require(source_index >= 0, "unknown pair")
    for mode in MODES:
        part = next(
            p
            for p in manifest[mode]["parts"][f"{period}/{order}"]
            if Path(p["directory"]).parent.name == group and p["first"] <= ordinal < p["end"]
        )
        path = root / part["directory"]
        verified(path / "details.sqlite", part["index_sha256"])
        verified(path / "details.bin", part["data_sha256"])
        if pair is not None:
            report = _case_row(path, ordinal, "pair_months")
            info = next(row for row in report["pairs"] if row[0] == source_index)
            data[mode] = {
                **{k: v for k, v in report.items() if k != "pairs"},
                "pair": pair,
                "row": info,
            }
            continue
        with closing(DetailCatalog(path)) as cat:
            (start,) = cat.connection.execute(
                "SELECT max(ordinal) FROM records WHERE kind='table' AND scope=? AND ordinal<=?",
                (scope, ordinal),
            ).fetchone()
            (page,) = _blocks(cat, "table", scope, start, start + 1)
            result = dict(zip(page["fields"], page["rows"][ordinal - start], strict=True))
            (months,) = _blocks(cat, "months", "total", ordinal, ordinal + 1)
            (risk,) = _blocks(cat, "risk", "total", ordinal, ordinal + 1)
            require(result["config_id"] == risk["id"] == cid, "selected record identity differs")
            data[mode] = {"overall": result, "months": months["scopes"][scope], "risk": risk}
    if pair is None:
        data["delta"] = {
            key: str(
                Fraction(data["risk"]["overall"][key]) - Fraction(data["baseline"]["overall"][key])
            )
            for key in ("total_pnl", "profit_closed", "rp", "spent_max", "capital", "max_drawdown")
        }
    return data


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    prepare_parser = sub.add_parser("prepare")
    prepare_parser.add_argument("--directory", type=Path, required=True)
    prepare_parser.add_argument("--binary", type=Path, required=True)
    prepare_parser.add_argument("--parent", type=Path, default=selection.DEFAULT_PARENT)
    prepare_parser.add_argument("--closure-progress", type=Path, default=selection.DEFAULT_CLOSURE)
    prepare_parser.add_argument("--archive", type=Path, default=Path("/opt/datasets/crypto_1m"))
    run_parser = sub.add_parser("run")
    run_parser.add_argument("--directory", type=Path, required=True)
    run_parser.add_argument("--wait", action="store_true")
    run_parser.add_argument("--resume", action="store_true")
    query = sub.add_parser("show")
    query.add_argument("--directory", type=Path, required=True)
    query.add_argument("--config", required=True)
    query.add_argument("--period", choices=PERIODS, default="overall")
    query.add_argument("--order", choices=ORDERS, default="olhc")
    query.add_argument("--scope", default="total")
    query.add_argument("--pair")
    args = parser.parse_args()
    root = args.directory.resolve()
    if args.command == "prepare":
        prepare(
            root,
            args.binary.resolve(),
            args.parent.resolve(),
            args.archive.resolve(),
            args.closure_progress.resolve(),
        )
        print(root / "study.json")
        return
    if args.command == "show":
        print(json.dumps(show(root, args.config, args.period, args.order, args.scope, args.pair)))
        return
    with (root / "controller.lock").open("a+b") as owner:
        fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            run(root, resume=args.resume, wait=args.wait)
        except (Exception, KeyboardInterrupt) as error:
            context = {"error": f"{type(error).__name__}: {error}", "status": "FAILED"}
            if (root / "study.json").is_file():
                runner.write_json(root / "failure.json", context)
                current = root / "progress.json"
                previous = runner.read_json(current) if current.exists() else {}
                runner.write_json(current, {**previous, **context})
            raise
    print(root / "publication.json")


if __name__ == "__main__":
    main()
