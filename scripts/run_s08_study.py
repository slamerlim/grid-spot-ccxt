"""Publish the original S08 control, then run its fixed experiments after the risk matrix."""

from __future__ import annotations

import argparse
import os
import shutil
import tempfile
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import msgpack  # type: ignore[import-untyped]

from scripts import research_sweep as runner
from scripts import s08_comparison as study
from scripts.portfolio_risk_matrix import _finite_equal
from scripts.research_accounting_output import financial_rows, require, write_shard
from scripts.research_sweep_matrix import _verified_results
from scripts.results_accounting import (
    Publication,
    _blocks,
    shard_descriptor,
    verified,
)
from scripts.results_viewer_jobs import DetailCatalog
from scripts.run_accounting_study import _interrupted_plan

Json = dict[str, Any]
SCOPE = "overall"
GROUP = "shortlist"
REGISTRY = Path(__file__).resolve().parents[1] / "research/backtest_controls.json"
CALENDAR = "venue_own_observed_span_v1"


def frozen(path: Path, value: Json) -> None:
    if path.exists():
        require(runner.read_json(path) == value, f"Frozen input changed: {path}")
    else:
        runner.write_json(path, value)


def source_data(parent: Publication, order: str, cid: str) -> tuple[Json, Json, Json]:
    directory, ordinal = parent._locate("matrix", SCOPE, order, cid)
    scopes = ("total", *parent.manifest["venues"])
    rows = {s: parent.row("matrix", SCOPE, order, s, cid) for s in scopes}
    with closing(DetailCatalog(directory)) as cat:
        (months,) = _blocks(cat, "months", "total", ordinal, ordinal + 1)
        (binding,) = _blocks(cat, "binding", "total", ordinal, ordinal + 1)
    require(
        set(months["scopes"]) == set(scopes)
        and binding["config_id"] == cid
        and all(r["trade_hash"] == binding["trade_hash"] for r in rows.values())
        and binding["pairs"]["rows"] == len(parent.manifest["roster"]),
        "Wrong archive binding",
    )
    return rows, months, binding


def projection(row: Json) -> Json:
    return {k: row[k] for k in ("rp", "spent_max", "trade_hash")}


def check_frame(frame: Json, reference: tuple[Json, Json, Json]) -> None:
    old_rows, old_months, binding = reference
    require(
        frame["id"] == binding["config_id"]
        and frame["trade_hash"] == binding["trade_hash"]
        and frame["pair_fingerprint"] == binding["pairs"],
        "Control trades or pair results differ",
    )
    rows, months = financial_rows(frame)
    require(
        rows.keys() == old_rows.keys() and months == old_months["scopes"],
        "Control months or scopes differ",
    )
    for scope, row in rows.items():
        old = old_rows[scope]
        require(
            row.keys() == old.keys() and all(_finite_equal(row[k], v) for k, v in old.items()),
            f"Control financial results differ for {scope}",
        )


def publish_card(
    public: Path, parent: Publication, key: str, cfg: Json, hourly: dict[str, Path] | None = None
) -> None:
    edition = "hourly" if hourly else "monthly"
    dest = public / edition
    if not dest.exists():
        stage = Path(tempfile.mkdtemp(prefix=f".{edition}-", dir=public))
        try:
            parts = {}
            for order in study.ORDERS:
                path = stage / order
                if hourly:
                    shutil.copytree(hourly[order], path)
                else:
                    rows, months, binding = source_data(parent, order, study.CONTROL)
                    path.mkdir()
                    with closing(DetailCatalog(path, create=True)) as cat:
                        for scope, row in rows.items():
                            cat.put(
                                "table",
                                scope,
                                0,
                                {"fields": list(row), "rows": [list(row.values())]},
                            )
                        cat.put("months", "total", 0, months)
                        cat.put("binding", "total", 0, binding)
                        cat.commit(
                            {"source": parent.sha256, "study": key, "order": order}, complete=True
                        )
                parts[f"{GROUP}/{SCOPE}/{order}"] = [shard_descriptor(path, stage, 0, 1)]
            ids = stage / "configuration-ids.bin"
            ids.write_bytes(msgpack.packb({GROUP: [study.CONTROL]}, use_bin_type=True))
            kept = (
                "venues",
                "source_count",
                "pairs_by_venue",
                "roster",
                "window_utc_ms",
                "historical_records",
                "execution_model",
                "matrix_template_sha256",
                "risk_management",
            )
            manifest = {k: parent.manifest[k] for k in kept}
            manifest.update(
                schema="grid-rp-publication-v1",
                status="VERIFIED",
                scenarios=parts,
                leader_id=study.CONTROL,
                leader_parameters=cfg,
                ids_sha256=runner.sha256(ids),
                parent_publication_sha256=parent.sha256,
                study_sha256=key,
                binary_sha256=parent.manifest["matrix_binary"]["binary_sha256"],
                entry_model="immediate_seed_limit_v1",
                hourly_pending=not hourly,
                expected_configurations=1,
                verified_trajectories=2,
            )
            runner.write_json(stage / "publication.json", manifest)
            pub = Publication(stage / "publication.json")
            for order in study.ORDERS:
                old, months, binding = source_data(parent, order, study.CONTROL)
                folder, index = pub._locate(GROUP, SCOPE, order, study.CONTROL)
                with closing(DetailCatalog(folder)) as cat:
                    for kind, expected in (("months", months), ("binding", binding)):
                        require(
                            list(_blocks(cat, kind, "total", index, index + 1)) == [expected],
                            f"Published {kind} differs",
                        )
                for scope, archived in old.items():
                    row = pub.row(GROUP, SCOPE, order, scope, study.CONTROL)
                    require(
                        row.keys() == archived.keys()
                        and all(_finite_equal(row[k], v) for k, v in archived.items()),
                        f"Published {order}/{scope} differs",
                    )
                    if hourly:
                        days = list(
                            pub.bars(
                                GROUP,
                                SCOPE,
                                order,
                                scope,
                                study.CONTROL,
                                "equity",
                                "day",
                                *study.WINDOW,
                            )
                        )
                        require(
                            bool(days) and (scope != "total" or len(days) == 365),
                            "Incomplete hourly calendar",
                        )
            for p in (stage, *stage.rglob("*")):
                p.chmod(0o755 if p.is_dir() else 0o644)
            os.rename(stage, dest)
        finally:
            if stage.exists():
                shutil.rmtree(stage)
    pub = Publication(dest / "publication.json")
    require(
        pub.manifest["study_sha256"] == key
        and pub.manifest["parent_publication_sha256"] == parent.sha256
        and pub.manifest["hourly_pending"] == (hourly is None),
        "Control edition mismatch",
    )
    # A repeated preparation must never replace the completed hourly edition.
    if hourly or not (public / "current.json").exists():
        runner.write_json(
            public / "current.json", dict(edition=edition, study_sha256=key, sha256=pub.sha256)
        )
    study.card_path(public)


def prepare(work: Path, public: Path, risk: Path) -> None:
    record = runner.read_json(REGISTRY)["controls"][study.CONTROL]
    parent = Publication(verified(Path(record["publication"]), record["publication_sha256"]))
    meta = parent.manifest
    params = msgpack.unpackb(
        verified(parent.root / "matrix-parameters.bin", meta["parameters_sha256"]).read_bytes(),
        raw=False,
    )
    template = runner.read_json(
        verified(parent.root / "matrix-template.json", meta["matrix_template_sha256"])
    )
    require(
        meta["source_count"] == len(template["sources"]) == len(meta["roster"]) == 5212
        and meta["orders"] == list(study.ORDERS)
        and meta["window_utc_ms"][SCOPE] == study.WINDOW
        and meta["historical_records"][SCOPE] == study.RECORDS
        and meta["risk_management"] is False
        and meta["execution_model"] == template["execution_model"] == "limit_orders_v1"
        and len(meta["venues"]) == 7
        and [p["id"] for p in params] == list(parent.ordinals["matrix"]),
        "Baseline differs from the requested annual run",
    )
    native = meta["matrix_binary"]
    verified(Path(native["binary"]), native["binary_sha256"])
    first, extension = study.configurations(), study.configurations(True)
    by_id = {p["id"]: p for p in params}
    reused = {c["id"]: c for c in first if c["id"] in by_id}
    require(
        len(reused) == 3
        and all(by_id[cid] == c for cid, c in reused.items())
        and reused[study.CONTROL] == record["configuration"],
        "Reusable controls differ from the grid",
    )
    predecessor = runner.read_json(risk / "study.json")
    require(
        predecessor["template_sha256"] == meta["matrix_template_sha256"]
        and {a: v["configurations"] for a, v in predecessor["arms"].items()}
        == {"risk": 3600, "profile_risk": 3600, "profile": 101}
        and predecessor["orders"] == list(study.ORDERS),
        "Wrong risk predecessor",
    )
    work.mkdir(parents=True, exist_ok=True)
    public.mkdir(parents=True, exist_ok=True)
    manifest = dict(
        schema="grid-s08-annual-neighbourhood-v1",
        parent=str(parent.path),
        parent_sha256=parent.sha256,
        public=str(public.resolve()),
        risk=str(risk.resolve()),
        risk_study_sha256=runner.sha256(risk / "study.json"),
        baseline=record["configuration"],
        reused=sorted(reused),
        first=first,
        extension=extension,
        binary=native,
        records_per_order=study.RECORDS,
        window=study.WINDOW,
        source_count=5212,
        scoring="100 * net annual RP / (12 * annual peak spent), exact in both orders",
        runtime_limits=meta["runtime_limits"],
    )
    frozen(work / "study.json", manifest)
    key = runner.sha256(work / "study.json")
    if (public / "current.json").exists():
        require(
            runner.read_json(public / "current.json")["study_sha256"] == key, "Public study differs"
        )
    rows = {
        cid: {o: projection(source_data(parent, o, cid)[0]["total"]) for o in study.ORDERS}
        for cid in reused
    }
    publish_card(public, parent, key, reused[study.CONTROL])
    if not (public / "comparison.json").exists():
        study.write_report(public, key, rows, "baseline")
    if not (public / "progress.json").exists():
        runner.write_json(public / "progress.json", dict(study_sha256=key, phase="waiting_risk"))
    print(f"Published control and {len(rows)} archived configurations at {public}", flush=True)


def risk_ready(risk: Path, key: str) -> bool:
    verified(risk / "study.json", key)
    path = risk / "publication.json"
    if not path.exists():
        return False
    receipt = runner.read_json(path)
    require(
        receipt.get("schema") == "grid-matched-controls-risk-v1"
        and receipt.get("status") == "VERIFIED"
        and receipt.get("study_sha256") == key
        and receipt.get("trajectories") == 14602
        and set(receipt.get("reports", {})) == {"profile", "risk", "profile_risk"},
        "Incomplete risk publication",
    )
    for arm, digest in receipt["reports"].items():
        verified(risk / f"{arm}-comparison.md", digest)
        expected = 101 if arm == "profile" else 3600
        for order in study.ORDERS:
            end = 0
            for part in receipt["shards"][f"{arm}/annual/{order}"]:
                require(part["first"] == end < part["end"] <= expected, "Invalid risk batch range")
                end = part["end"]
            require(end == expected, f"Incomplete risk series: {arm}/{order}")
    return True


def checked_batch(path: Path, identity: Json, records: int) -> None:
    receipt = runner.read_json(path / "verified.json")
    require(
        receipt["identity"] == identity and receipt["records"] == records, "Wrong completed batch"
    )
    for filename in ("details.bin", "details.sqlite"):
        verified(path / filename, receipt["files"][filename])


def run_batch(
    work: Path,
    public: Path,
    key: str,
    template: Json,
    binary: Path,
    phase: str,
    order: str,
    cfgs: list[Json],
    reference: tuple[Json, Json, Json] | None = None,
    *,
    records: int = study.RECORDS,
    window: list[int] = study.WINDOW,
) -> Path:
    """Commit one order once; only resume an identically bound native checkpoint."""
    hourly = reference is not None
    branch = work / phase / order
    branch.mkdir(parents=True, exist_ok=True)
    final = branch / "verified"
    identity = dict(study=key, scenario=f"{phase}/{order}", first=0, ids=[c["id"] for c in cfgs])
    if final.exists():
        checked_batch(final, identity, records)
        return final
    attempt = Path(tempfile.mkdtemp(prefix=".000000-", dir=branch))
    active_path = branch / "active.json"
    active = runner.read_json(active_path) if active_path.is_file() else {}
    plan = dict(
        template,
        start_ms=window[0],
        end_ms=window[1],
        configurations=cfgs,
        intraminute_order_v1=order.upper(),
        trace=False,
        balance_statistics="hourly" if hourly else "summary",
        keep_charts=hourly,
        keep_results=False,
        threads=1 if hourly else 32,
        scheduler="dynamic",
        runtime_limits=runner.LIMITS,
        output_dir=str(attempt / "engine"),
        resume=False,
    )
    plan, prior = _interrupted_plan(active, identity, plan, binary, attempt)
    runner.write_json(
        active_path,
        dict(
            **identity,
            identity=identity,
            workdir=str(attempt),
            checkpoint_workdir=str(prior) if prior else None,
        ),
    )
    runner.write_json(
        public / "progress.json",
        dict(study_sha256=key, phase=phase, order=order, configurations=len(cfgs)),
    )
    print(f"{phase}/{order}: {len(cfgs)} configurations", flush=True)
    event = runner.engine_run(
        binary, plan, attempt, attempt / "progress.json", checkpoint_grace_seconds=None
    )
    summary = runner.read_json(verified(attempt / "engine/summary.json", event["summary_sha256"]))
    require(
        event["exit_code"] == 0
        and not event["cancelled"]
        and not event["resource_error"]
        and event["plan_sha256"] == runner.sha256(attempt / "plan.json")
        and event["binary_sha256"] == runner.sha256(binary)
        and summary["intraminute_order_v1"] == order.upper()
        and summary["execution_model"] == "limit_orders_v1"
        and not summary.get("duration_stopped")
        and summary.get("statistics_calendar_scope", CALENDAR) == CALENDAR,
        "Native scenario or own-calendar policy changed",
    )
    # The original binary implements venue-own calendar but predates the explicit summary label.
    summary = dict(summary, statistics_calendar_scope=CALENDAR)
    frames = _verified_results(
        summary,
        cfgs,
        plan["sources"],
        full_history=False,
        expected_records=records,
        binary_sha256=event["binary_sha256"],
        statistics_required=True,
        result_dir=attempt / "engine",
    )
    stage = attempt / "catalog"

    def compare(frame: Json) -> None:
        if reference is not None:
            check_frame(frame, reference)

    series = attempt / "engine/series.bin" if hourly else None
    count = write_shard(stage, frames, 0, identity, series, compare if hourly else None, work)
    require(count == len(cfgs), "Incomplete native batch")
    files = {f: runner.sha256(stage / f) for f in ("details.bin", "details.sqlite")}
    runner.write_json(
        stage / "verified.json",
        dict(
            identity=identity,
            records=records,
            files=files,
            native_series_sha256=runner.sha256(series) if series else None,
            execution={
                k: event[k]
                for k in (
                    "binary_sha256",
                    "plan_sha256",
                    "summary_sha256",
                    "wall_seconds",
                    "observed_peak_rss_bytes",
                )
            },
        ),
    )
    os.rename(stage, final)
    checked_batch(final, identity, records)
    runner.write_json(
        branch / "completed.json", dict(receipt_sha256=runner.sha256(final / "verified.json"))
    )
    shutil.rmtree(attempt)
    if prior and prior.exists():
        shutil.rmtree(prior)
    return final


def add_batch(rows: Json, path: Path, cfgs: list[Json], order: str) -> None:
    with closing(DetailCatalog(path)) as cat:
        count = 0
        for page in _blocks(cat, "table", "total", 0, len(cfgs)):
            for values in page["rows"]:
                row = dict(zip(page["fields"], values, strict=True))
                cid = row["config_id"]
                require(count < len(cfgs) and cfgs[count]["id"] == cid, "Unexpected comparison row")
                payload = projection(row)
                previous = rows.setdefault(cid, {}).setdefault(order, payload)
                require(previous == payload, "Previously published result changed")
                count += 1
        require(count == len(cfgs), "Missing comparison row")


def run_locked(work: Path, key: str, meta: Json) -> None:
    public = Path(meta["public"])
    parent = Publication(verified(Path(meta["parent"]), meta["parent_sha256"]))
    template = runner.read_json(
        verified(parent.root / "matrix-template.json", parent.manifest["matrix_template_sha256"])
    )
    binary = verified(Path(meta["binary"]["binary"]), meta["binary"]["binary_sha256"])
    runner._ACTIVE_JOB_ROOT = work
    runner.LIMITS = meta["runtime_limits"]
    runner.check_resources(runner.resource_observation(work, os.getpid()), runner.LIMITS)
    hourly = {
        order: run_batch(
            work,
            public,
            key,
            template,
            binary,
            "hourly",
            order,
            [meta["baseline"]],
            source_data(parent, order, study.CONTROL),
        )
        for order in study.ORDERS
    }
    publish_card(public, parent, key, meta["baseline"], hourly)
    rows = {
        cid: {o: projection(source_data(parent, o, cid)[0]["total"]) for o in study.ORDERS}
        for cid in meta["reused"]
    }
    for phase in ("first", "extension"):
        cfgs = [c for c in meta[phase] if c["id"] not in rows]
        for order in study.ORDERS:
            catalog = run_batch(work, public, key, template, binary, phase, order, cfgs)
            add_batch(rows, catalog, cfgs, order)
        expected = {
            c["id"] for c in meta["first"] + (meta["extension"] if phase == "extension" else [])
        }
        require(
            set(rows) == expected and all(set(x) == set(study.ORDERS) for x in rows.values()),
            "Comparison has a missing configuration or price order",
        )
        ranked = study.compare_rows(rows)
        study.write_report(public, key, rows, phase)
        if any(r["target"] for r in ranked):
            break
    head, published = study.read_report(public)
    require(published == rows, "Published results differ from the verified financial rows")
    winner = study.compare_rows(published)[0]
    frozen(
        work / "publication.json",
        dict(
            schema="grid-s08-comparison-v1",
            status="VERIFIED",
            study_sha256=key,
            comparison_sha256=head["sha256"],
            configurations=len(rows),
            orders=list(study.ORDERS),
            best_id=winner["id"],
            target_reached=winner["target"],
            records_per_order=study.RECORDS,
            hourly_publication_sha256=study.card_path(public)[1],
            completed_stage=head["phase"],
        ),
    )
    runner.write_json(public / "progress.json", dict(study_sha256=key, phase="complete"))
    print(f"Verified {len(rows)} configurations; best: {winner['id']}", flush=True)


def run(work: Path) -> None:
    from contextlib import ExitStack

    meta = runner.read_json(work / "study.json")
    public = Path(meta["public"])
    key = runner.sha256(work / "study.json")
    require(
        runner.read_json(public / "current.json")["study_sha256"] == key, "Frozen study changed"
    )
    risk = Path(meta["risk"])
    try:
        while not risk_ready(risk, meta["risk_study_sha256"]):
            time.sleep(60)
        with ExitStack() as stack:
            while True:
                try:
                    stack.enter_context(runner.HeavyJobLock())
                except BlockingIOError:
                    runner.write_json(
                        public / "progress.json", dict(study_sha256=key, phase="waiting_lock")
                    )
                    time.sleep(60)
                    continue
                break
            run_locked(work, key, meta)
    except Exception as exc:
        runner.write_json(
            public / "progress.json", dict(study_sha256=key, phase="failed", error=str(exc))
        )
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    prep = sub.add_parser("prepare")
    prep.add_argument("work", type=Path)
    prep.add_argument("--public", type=Path, default=study.PUBLIC)
    prep.add_argument("--after-risk", type=Path, required=True)
    sub.add_parser("run").add_argument("work", type=Path)
    args = parser.parse_args()
    if args.action == "prepare":
        prepare(args.work.resolve(), args.public.resolve(), args.after_risk.resolve())
    else:
        run(args.work.resolve())


if __name__ == "__main__":
    main()
