"""Replay the annual control and five former leaders against every selection policy."""

from __future__ import annotations

import argparse
import os
from contextlib import closing
from pathlib import Path
from typing import Any

from scripts import portfolio_risk_matrix as matrix
from scripts import portfolio_risk_priority_report as report
from scripts import portfolio_risk_priority_worker as worker
from scripts import portfolio_selection_study as selection
from scripts import research_sweep as runner
from scripts.research_accounting_output import require
from scripts.results_accounting import _blocks, verified
from scripts.results_viewer_jobs import DetailCatalog

LEADERS = (
    "s01-t08-e10-g08-d55",
    "s01-t08-e10-g08",
    "s02-t16-e10-g24-d50",
    "s02-t10-e14-g24",
    "s01-t08-e10-g08-d40",
)
PERIOD = "overall"


def _table_row(cat: DetailCatalog, ordinal: int, scope: str) -> dict[str, Any]:
    (start,) = cat.connection.execute(
        "SELECT max(ordinal) FROM records WHERE kind='table' AND scope=? AND ordinal<=?",
        (scope, ordinal),
    ).fetchone()
    require(start is not None, "missing financial table page")
    (page,) = _blocks(cat, "table", scope, start, start + 1)
    return dict(zip(page["fields"], page["rows"][ordinal - start], strict=True))


def _check_common(
    job: matrix.MatrixRun,
    primary: Path,
    primary_sha: str,
    cid: str,
    order: str,
    side_part: dict[str, Any],
    common_index: int,
    common: dict[str, Any],
) -> dict[str, Any]:
    """Compare the same native ID to the primary's atomically published risk shard."""
    group = job.ids[cid][0]
    ordinal = job.pub.ordinals[group][cid]
    scenario = f"risk/{PERIOD}/{order}/{group}"
    candidates = []
    for path in (primary / "catalog" / scenario).glob("[0-9]*/verified.json"):
        receipt = runner.read_json(path)
        identity = receipt["identity"]
        require(
            identity["study"] == primary_sha
            and identity["scenario"] == scenario
            and path.parent.name == f"{identity['first']:06d}",
            "primary common-policy catalog identity changed",
        )
        if identity["first"] <= ordinal < identity["end"]:
            candidates.append((path, receipt))
    if not candidates:
        return {"status": "PRIMARY_BATCH_PENDING", "ordinal": ordinal}
    require(len(candidates) == 1, "overlapping verified primary risk batches")
    path, receipt = candidates[0]
    identity = receipt["identity"]
    parent_part = {
        "directory": str(path.parent.relative_to(primary)),
        "first": identity["first"],
        "end": identity["end"],
        "index_sha256": receipt["index_sha256"],
        "data_sha256": receipt["data_sha256"],
    }
    require(receipt["records"] == job.study["records"][PERIOD], "primary common-policy calendar")
    original = matrix._audit_part(primary, parent_part)
    repeated = matrix._audit_part(job.root, side_part)
    with closing(DetailCatalog(original)) as left, closing(DetailCatalog(repeated)) as right:
        require(left.metadata("identity") == identity, "primary risk catalog differs from receipt")
        for kind in ("binding", "risk", "months", "pair_months"):
            (before,) = _blocks(left, kind, "total", ordinal, ordinal + 1)
            (after,) = _blocks(right, kind, "total", common_index, common_index + 1)
            require(before == after, f"common policy differs in {cid}/{order}/{kind}")
            if kind == "binding":
                require(before["config_id"] == cid, "primary common-policy ordinal differs")
            elif kind == "risk":
                require(
                    all(before["selection"].get(k) == v for k, v in common.items()),
                    "primary common policy differs",
                )
        for scope in job.scopes:
            require(
                _table_row(left, ordinal, scope) == _table_row(right, common_index, scope),
                f"common policy totals differ in {cid}/{order}/{scope}",
            )
    return {"status": "MATCH", "ordinal": ordinal, **parent_part}


def _run(primary: Path, directory: Path, resources: dict[str, Any]) -> dict[str, Any]:
    job = matrix.MatrixRun(primary)
    primary_sha = runner.sha256(primary / "study.json")
    read = runner.read_json
    closure_sha = read(primary / "p-admission-overall-checksum.json")["sha256"]
    job.restoration = read(verified(primary / "p-admission-overall.json", closure_sha))
    require(
        job.restoration["period"] == PERIOD
        and job.restoration["status"] == "VERIFIED_PERIOD"
        and job.restoration["limit_publication"] == job.pub.sha256
        and job.restoration["window_utc_ms"] == job.study["windows"][PERIOD],
        "annual closure-profit admission differs",
    )
    hashes = {
        name: runner.sha256(primary / name)
        for name in ("feature-receipt.json", "profile.json", "calibration.json")
    }
    feature = read(verified(primary / "feature-receipt.json", hashes["feature-receipt.json"]))
    selection.validate_feature_receipt(primary, job.study, feature)
    job.feature = {k: feature[k] for k in ("path", "sha256", "plan_sha256")}
    common = read(verified(primary / "calibration.json", hashes["calibration.json"]))["policy"]
    optimized = read(verified(primary / "profile.json", hashes["profile.json"]))[
        "selection_optimizations"
    ]
    ids = [job.pub.manifest["control_id"], *LEADERS]
    policies = matrix._policies(job.ids[ids[0]][1])
    keys = [matrix._policy_key(policy) for policy in policies]
    require(
        len(ids) == len(set(ids)) == 6
        and [job.ids[cid][0] for cid in ids] == ["shortlist"] + ["matrix"] * 5
        and len(keys) == len(set(keys)) == 36
        and common in policies
        and type(optimized) is bool,
        "priority roster or calibrated policy differs",
    )
    expected = len(ids) * (len(policies) + 1) * len(matrix.ORDERS)
    threads = len(resources["cpus"])
    require(1 <= threads <= 2, "priority execution requires one or two CPUs")
    job.template.update(audit_threads=threads, runtime_limits=resources["limits"])
    job.root = directory
    job.study = {**job.study, "matrix_trajectories": expected}
    side_code = {
        Path(path).name: runner.sha256(Path(path))
        for path in (__file__, report.__file__, worker.__file__)
    }
    identity = {
        "schema": "grid-risk-priority-annual-v1",
        "study_sha256": primary_sha,
        "primary_directory": str(primary),
        "parent_publication_sha256": job.pub.sha256,
        "binary_sha256": job.study["binary_sha256"],
        "p_admission_sha256": closure_sha,
        "inputs_sha256": hashes,
        "code_sha256": side_code,
        "feature_sha256": feature["sha256"],
        "period": PERIOD,
        "window_utc_ms": job.study["windows"][PERIOD],
        "expected_records_per_trajectory": job.study["records"][PERIOD],
        "config_ids": ids,
        "venues": list(job.scopes[1:]),
        "orders": list(matrix.ORDERS),
        "policies": policies,
        "common_policy": common,
        "policy_id_rule": "original ID for baseline and common policy, suffixed ID otherwise",
        "selection_optimizations": optimized,
        "trajectories": expected,
        "threads": threads,
        "runtime_limits": resources["limits"],
    }
    study_path = directory / "study.json"
    if study_path.exists():
        require(read(study_path) == identity, "priority study differs from its frozen inputs")
    else:
        require(
            not any(
                (directory / name).exists()
                for name in ("catalog", "active.json", "publication.json")
            ),
            "priority output contains unbound results",
        )
        runner.write_json(study_path, identity)
    study_sha = runner.sha256(study_path)
    publication = directory / "publication.json"
    if publication.exists():
        saved = read(publication)
        require(
            saved["status"] == "COMPLETED" and saved["study_sha256"] == study_sha,
            "existing priority publication differs",
        )
        verified(directory / saved["report"]["path"], saved["report"]["sha256"])
        for by_order in saved["catalog"].values():
            for by_mode in by_order.values():
                for part in by_mode.values():
                    matrix._audit_part(directory, part)
        return saved

    active = directory / "active.json"
    if active.is_file():
        job.active = read(active)
    parts: dict[str, Any] = {}
    for cid in ids:
        group, base = job.ids[cid]
        ordinal = job.pub.ordinals[group][cid]
        risk = [matrix._with_policy(base, p, suffix=p != common) for p in policies]
        require(len({c["id"] for c in risk}) == len(risk), "duplicate policy variant ID")
        parts[cid] = {}
        for order in matrix.ORDERS:
            parts[cid][order] = {}
            for mode, configurations, first in (("baseline", [base], ordinal), ("risk", risk, 0)):
                runner.check_resources(
                    runner.resource_observation(directory, os.getpid()), resources["limits"]
                )
                job.period_progress = {
                    "config_id": cid,
                    "order": order,
                    "mode": mode,
                    "period": PERIOD,
                }
                part = job.batch(
                    f"priority/{cid}/{mode}",
                    group,
                    PERIOD,
                    order,
                    configurations,
                    first,
                    parent=mode == "baseline",
                    threads=threads,
                    optimized=optimized,
                )
                require(
                    (part["first"], part["end"]) == (first, first + len(configurations))
                    and part["measurements"]["records"] == job.study["records"][PERIOD],
                    "priority result coverage differs from requested annual replay",
                )
                parts[cid][order][mode] = part
                job.verified += len(configurations)
                job.progress("VERIFIED_BATCH")
    job.period_progress = {}
    job.progress("AUDITING")
    require(job.verified == expected, "incomplete priority matrix")
    overlap = {
        cid: {
            order: _check_common(
                job,
                primary,
                primary_sha,
                cid,
                order,
                parts[cid][order]["risk"],
                policies.index(common),
                common,
            )
            for order in matrix.ORDERS
        }
        for cid in ids
    }
    for source in job.sources:
        verified(Path(source["path"]), source["sha256"])
    selection.validate_feature_receipt(primary, job.study, feature)
    verified(primary / "study.json", primary_sha)
    verified(job.binary, job.study["binary_sha256"])
    verified(job.pub.path, job.pub.sha256)
    verified(primary / "p-admission-overall.json", closure_sha)
    for name, checksum in hashes.items():
        verified(primary / name, checksum)
    runner.check_resources(runner.resource_observation(directory, os.getpid()), resources["limits"])
    result = report.publish(directory, ids, policies, parts, study_sha, common)
    result["primary_common_comparison"] = overlap
    result["resources"] = resources
    runner.write_json(publication, result)
    job.progress("VERIFIED", publication_sha256=runner.sha256(publication))
    return result


def run(primary: Path, directory: Path) -> dict[str, Any]:
    primary, directory = primary.resolve(), directory.resolve()
    with worker.priority_worker(primary, directory) as resources:
        try:
            return _run(primary, directory, resources)
        except (Exception, KeyboardInterrupt) as exc:
            runner.write_json(
                directory / "failure.json", {"type": type(exc).__name__, "error": str(exc)}
            )
            raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--primary", type=Path, required=True)
    parser.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    run(args.primary, args.directory)


if __name__ == "__main__":
    main()
