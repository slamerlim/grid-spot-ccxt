"""Replay an approved subset against every risk policy and its matched LIMIT baseline.

Uses the frozen MatrixRun of the parent study. Published archive rows may be
shared by reference only after checking their study, policy, identity and bytes.
"""

from __future__ import annotations

import argparse
import hashlib
import os
from collections import defaultdict
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any, cast

from scripts import portfolio_risk_matrix as matrix
from scripts import portfolio_risk_output as output
from scripts import portfolio_selection_study as selection
from scripts import research_sweep as runner
from scripts.research_accounting_output import require
from scripts.results_accounting import PROFIT_FIELDS, _blocks, verified
from scripts.results_accounting_profit import ProfitArchive
from scripts.results_viewer_jobs import DetailCatalog

Case = tuple[str, str]  # original configuration, risk policy or baseline
Json = dict[str, Any]
Locations = dict[tuple[str, str, Case], tuple[str, int]]
BASE = "baseline"


def roster(job: matrix.MatrixRun, proposal: Json, primary: Path) -> dict[str, list[str]]:
    src = proposal["sources"]
    require(
        src["risk_study_sha256"] == runner.sha256(primary / "study.json")
        and src["roster_publication_sha256"] == job.pub.sha256
        and src["matrix_parameters_sha256"] == job.pub.manifest["parameters_sha256"]
        and src["special_parameters_sha256"] == job.pub.manifest["shortlist_parameters_sha256"]
        and [src["year"], src["continuous_history"]]
        == [job.study["windows"][p] for p in matrix.PERIODS]
        and proposal["additional_baseline"] is True
        and proposal["years_and_orders_preserved"] is True,
        "proposal belongs to different inputs or windows",
    )
    groups: dict[str, list[str]] = {g: [] for g in matrix.GROUPS}
    for item in proposal["configurations"]:
        cfg, group = item["parameters"], item["group"]
        require(job.ids.get(cfg["id"]) == (group, cfg), "proposal changes published parameters")
        groups[group].append(cfg["id"])
    ids = sorted(cid for rows in groups.values() for cid in rows)
    digest = hashlib.sha256("".join(cid + "\n" for cid in ids).encode()).hexdigest()
    require(
        len(ids) == len(set(ids)) == proposal["summary"]["n"] == 734
        and digest == proposal["summary"]["sha256_ids_newline"]
        and bool(groups["shortlist"])
        and set(groups["shortlist"]) == set(job.pub.ordinals["shortlist"]),
        "selected configuration roster differs",
    )
    return groups


def native(job: matrix.MatrixRun, case: Case, policies: Json, common: str) -> Json:
    cid, arm = case
    base = job.ids[cid][1]
    return base if arm == BASE else matrix._with_policy(base, policies[arm], suffix=arm != common)


def row_at(cat: DetailCatalog, kind: str, position: int) -> Json:
    (row,) = _blocks(cat, kind, "total", position, position + 1)
    return cast(Json, row)


def check_row(cat: DetailCatalog, ordinal: int, cid: str, cfg: Json) -> Json:
    row = row_at(cat, "risk", ordinal)
    require(
        row["id"] == cfg["id"] and row_at(cat, "binding", ordinal)["config_id"] == row["id"],
        f"catalog contains a different strategy for {cid}",
    )
    expected, actual = cfg.get("portfolio_selection_v1"), row["selection"]
    require(
        (expected is None and actual is None)
        or (
            expected is not None
            and actual is not None
            and all(actual[k] == v for k, v in expected.items())
        ),
        f"catalog contains a different risk policy for {cid}",
    )
    return row


def descriptor(root: Path, receipt: Path, proof: Json) -> Json:
    ident = proof["identity"]
    part = {
        "directory": str(receipt.parent.relative_to(root)),
        "study_directory": str(root),
        "first": ident["first"],
        "end": ident["end"],
        "index_sha256": proof["index_sha256"],
        "data_sha256": proof["data_sha256"],
        "receipt_sha256": runner.sha256(receipt),
    }
    matrix._audit_part(root, part)
    return part


def load_kept(
    job: matrix.MatrixRun,
    primary: Path,
    priority: Path,
    groups: dict[str, list[str]],
    policies: Json,
    common: str,
) -> tuple[Locations, Json]:
    locations: Locations = {}
    parts: Json = {}
    side = runner.read_json(priority / "study.json")
    require(
        side["study_sha256"] == runner.sha256(primary / "study.json")
        and side["binary_sha256"] == job.study["binary_sha256"]
        and side["parent_publication_sha256"] == job.pub.sha256
        and side["feature_sha256"] == job.feature["sha256"]
        and side["window_utc_ms"] == job.study["windows"]["overall"]
        and side["policies"] == list(policies.values())
        and side["common_policy"] == policies[common],
        "priority archive is incompatible",
    )
    for root in (primary, priority):
        stop = runner.read_json(root / "user-stop-receipt.json")
        require(
            stop["status"] == "STOPPED_BY_USER"
            and stop["study_sha256"] == runner.sha256(root / "study.json"),
            "unbound stop receipt",
        )
        for entry in stop["verified_shards"]:
            receipt = (root / entry["proof"]).resolve()
            require(receipt.is_relative_to(root / "catalog"), "archive path outside catalog")
            proof = runner.read_json(verified(receipt, entry["sha256"]))
            ident = proof["identity"]
            require(
                ident["study"] == stop["study_sha256"]
                and not ident["trace"]
                and ident["scenario"] == str(receipt.parent.parent.relative_to(root / "catalog"))
                and ident["end"] - ident["first"] == entry["count"],
                "wrong archived batch",
            )
            mode, period, order, group = ident["scenario"].split("/")[-4:]
            require(
                mode in matrix.MODES
                and period == "overall"
                and order in matrix.ORDERS
                and proof["records"] == job.study["records"][period],
                "archived scenario differs",
            )
            if root == primary:
                arm = BASE if mode == BASE else common
                members = [((cid, arm), job.pub.ordinals[group][cid]) for cid in groups[group]]
            else:
                _, cid, *_ = ident["scenario"].split("/")
                require(
                    cid in side["config_ids"] and job.ids[cid][0] == group,
                    "unknown priority member",
                )
                if cid not in groups[group]:
                    continue
                members = (
                    [((cid, BASE), job.pub.ordinals[group][cid])]
                    if mode == BASE
                    else [((cid, arm), i) for i, arm in enumerate(policies)]
                )
            take = [
                (case, i)
                for case, i in members
                if ident["first"] <= i < ident["end"] and (period, order, case) not in locations
            ]
            if not take:
                continue
            key = str(receipt.parent)
            parts[key] = descriptor(root, receipt, proof)
            with closing(DetailCatalog(receipt.parent)) as cat:
                require(cat.metadata("identity") == ident, "archive receipt differs from its index")
                for case, i in take:
                    check_row(cat, i, case[0], native(job, case, policies, common))
                    locations[period, order, case] = key, i
    return locations, parts


def batches(
    groups: dict[str, list[str]], policies: Json
) -> Iterator[tuple[str, str, str, list[Case]]]:
    # All models of a base can share the same input block. Baselines have their
    # own batch since their native ID equals that of the calibrated risk arm.
    for group in ("shortlist", "matrix"):
        ids = groups[group]
        yield group, BASE, BASE, [(cid, BASE) for cid in ids]
        for first in range(0, len(ids), 28):
            chunk = ids[first : first + 28]
            yield (
                group,
                "risk",
                f"risk-{first:04d}",
                [(cid, arm) for cid in chunk for arm in policies],
            )


def compare_baseline(
    job: matrix.MatrixRun,
    cat: DetailCatalog,
    ordinal: int,
    cid: str,
    period: str,
    order: str,
    archive: ProfitArchive,
) -> None:
    group = job.ids[cid][0]
    pos = job.pub.ordinals[group][cid]
    (previous,) = output.baseline_rows(job.pub, group, period, order, pos, pos + 1)
    binding, historic_months, *tables = previous
    require(
        row_at(cat, "binding", ordinal) == binding,
        f"baseline trades or pair fingerprint changed: {cid}",
    )
    months = row_at(cat, "months", ordinal)["scopes"]
    for scope, old in zip(job.scopes, tables, strict=True):
        old = archive.enrich(old, scope)
        (page_start,) = cat.connection.execute(
            "SELECT max(ordinal) FROM records WHERE kind='table' AND scope=? AND ordinal<=?",
            (scope, ordinal),
        ).fetchone()
        (page,) = _blocks(cat, "table", scope, page_start, page_start + 1)
        row = dict(zip(page["fields"], page["rows"][ordinal - page_start], strict=True))
        require(
            all(k in row for k in PROFIT_FIELDS)
            and all(
                k == "first_buy_replacement_ms" or (k in row and matrix._finite_equal(row[k], v))
                for k, v in old.items()
            ),
            f"baseline {cid}/{scope} accounting differs",
        )
        if period == "overall":
            require(
                all(k in old for k in PROFIT_FIELDS),
                "annual reference lacks verified closure profit",
            )
        require(
            all(
                matrix._finite_equal(a, b)
                for new, prior in zip(months[scope], historic_months["scopes"][scope], strict=True)
                for a, b in zip(new, prior, strict=True)
            ),
            f"baseline {cid}/{scope} months differ",
        )


def finish_period(
    job: matrix.MatrixRun,
    period: str,
    groups: dict[str, list[str]],
    policies: Json,
    common: str,
    locations: Locations,
    parts: Json,
    study_sha: str,
) -> Json:
    expected = {(cid, arm) for ids in groups.values() for cid in ids for arm in (BASE, *policies)}
    scores: Json = {}
    index: Json = {}
    paths: list[str] = []
    archives = {
        (g, o): ProfitArchive(job.pub, g, period, o, root=Path(job.restoration["output"]))
        for g in groups
        for o in matrix.ORDERS
    }
    for order in matrix.ORDERS:
        rows = {
            case: place for (p, o, case), place in locations.items() if (p, o) == (period, order)
        }
        require(rows.keys() == expected, "period has missing or unexpected strategies")
        by_path: dict[str, list[tuple[Case, int]]] = defaultdict(list)
        for case, (path, pos) in rows.items():
            by_path[path].append((case, pos))
        index[order], scores[order] = [], {}
        for path, positions in by_path.items():
            part = parts[path]
            root = Path(part["study_directory"])
            directory = matrix._audit_part(root, part)
            receipt = runner.read_json(
                verified(directory / "verified.json", part["receipt_sha256"])
            )
            if path not in paths:
                paths.append(path)
            path_index = paths.index(path)
            with closing(DetailCatalog(directory)) as cat:
                require(
                    cat.metadata("identity") == receipt["identity"]
                    and receipt["records"] == job.study["records"][period],
                    "period catalog identity changed",
                )
                for (cid, arm), pos in sorted(positions, key=lambda x: x[1]):
                    group = job.ids[cid][0]
                    row = check_row(cat, pos, cid, native(job, (cid, arm), policies, common))
                    if arm == BASE:
                        compare_baseline(job, cat, pos, cid, period, order, archives[group, order])
                    index[order].append([cid, arm, path_index, pos])
                    scores[order][f"{cid}|{arm}"] = row["scores"]
    ranks = output.rankings(scores["olhc"], scores["ohlc"])
    require(
        all(len(items) == len(expected) for items in ranks.values()), "incomplete model ranking"
    )
    receipts = {}
    for name, blob in (
        ("catalog", {"parts": [parts[path] for path in paths], "rows": index}),
        ("rank", {"metrics": ranks, "key_separator": "|"}),
    ):
        target = job.root / f"{name}-{period}.bin"
        receipts[name] = {
            "path": target.name,
            "sha256": matrix._save_binary(
                target, {"study_sha256": study_sha, "period": period, **blob}
            ),
        }
    return {
        "period": period,
        "verified_trajectories": len(expected) * 2,
        **receipts,
        "leaders": {metric: items[0] for metric, items in ranks.items()},
    }


def run(
    primary: Path,
    priority: Path,
    directory: Path,
    proposal_sha: str,
    resume: bool,
    annual_only: bool = False,
) -> None:
    root = directory.resolve()
    job = matrix.MatrixRun(primary)
    prop_file = verified(root / "selection-proposal.json", proposal_sha)
    proposal = runner.read_json(prop_file)
    groups = roster(job, proposal, primary)
    control = job.ids[job.pub.manifest["control_id"]][1]
    policies = {matrix._policy_key(p): p for p in matrix._policies(control)}
    expected = (
        sum(map(len, groups.values()))
        * (len(policies) + 1)
        * len(matrix.ORDERS)
        * len(matrix.PERIODS)
    )
    require(
        len(policies) == proposal["risk_models"] == 36
        and expected == proposal["summary"]["logical"],
        "risk matrix size differs",
    )
    feature = runner.read_json(primary / "feature-receipt.json")
    calibration = runner.read_json(primary / "calibration.json")
    common = matrix._policy_key(calibration["policy"])
    optimized = runner.read_json(primary / "profile.json")["selection_optimizations"]
    p_sha = runner.read_json(primary / "p-admission-overall-checksum.json")["sha256"]
    job.restoration = runner.read_json(verified(primary / "p-admission-overall.json", p_sha))
    require(
        job.restoration["limit_publication"] == job.pub.sha256
        and job.restoration["status"] == "VERIFIED_PERIOD"
        and job.restoration["period"] == "overall"
        and job.restoration["window_utc_ms"] == job.study["windows"]["overall"]
        and policies[common] == calibration["policy"]
        and optimized is True,
        "risk controls differ from their admission",
    )
    job.feature = {k: feature[k] for k in ("path", "sha256", "plan_sha256")}
    original = primary / "study.json"
    identity = {
        "schema": "grid-selected-portfolio-risk-v1",
        "selection_proposal_sha256": proposal_sha,
        "configuration_ids_sha256": proposal["summary"]["sha256_ids_newline"],
        "groups": {g: len(rows) for g, rows in groups.items()},
        "policies": policies,
        "baseline": True,
        "periods": job.study["windows"],
        "records": job.study["records"],
        "orders": list(matrix.ORDERS),
        "expected_trajectories": expected,
        "pairs": len(job.sources),
        "venues": list(job.scopes[1:]),
        "calibrated_policy": common,
        "p_admission_sha256": p_sha,
        "feature": job.feature,
        "feature_source_receipt_sha256": runner.sha256(primary / "feature-receipt.json"),
        "primary_study": str(original),
        "primary_study_sha256": runner.sha256(original),
        "parent_publication_sha256": job.pub.sha256,
        "binary": str(job.binary),
        "binary_sha256": job.study["binary_sha256"],
        "controller_sha256": runner.sha256(Path(__file__)),
        "retained_archives": {
            str(p): runner.sha256(p / "user-stop-receipt.json") for p in (primary, priority)
        },
        "profile_sha256": runner.sha256(primary / "profile.json"),
        "calibration_sha256": runner.sha256(primary / "calibration.json"),
        "threads": 32,
        "base_configurations_per_risk_batch": 28,
        "execution_model": job.template["execution_model"],
        "limits": runner.LIMITS,
        "ranking": proposal["sources"]["ranking_comparison"].split(" Baseline tables")[0],
    }
    require(
        job.template["runtime_limits"] == runner.LIMITS
        and job.template["execution_model"] == "limit_orders_v1"
        and len(job.sources) == 109
        and len(job.scopes) == 6,
        "original execution setup changed",
    )
    job.root = root
    with selection.owned_worker(root):
        study_file = root / "study.json"
        scope_file = root / "execution-scope.json"
        # A later --resume must also respect a previously narrowed execution scope.
        annual_only = annual_only or scope_file.is_file()
        periods = ("overall",) if annual_only else matrix.PERIODS
        period_size = expected // len(matrix.PERIODS)
        run_expected = period_size * len(periods)
        job.study = {**job.study, "matrix_trajectories": run_expected}
        current_controller = identity["controller_sha256"]
        if study_file.exists():
            previous = runner.read_json(study_file)
            if annual_only and current_controller != previous["controller_sha256"]:
                # Preserve the original study/plan identity of committed rows and
                # native checkpoints. Bind the new coordinator separately below.
                verified(
                    root / "runner/run_selected_portfolio_risk.py", previous["controller_sha256"]
                )
                identity["controller_sha256"] = previous["controller_sha256"]
            require(
                resume and previous == identity,
                "explicit compatible resume required",
            )
        else:
            require(
                not (root / "catalog").exists() and not (root / "active.json").exists(),
                "unbound output",
            )
            runner.write_json(study_file, identity)
        require(not (root / "publication.json").exists(), "study already published")
        study_sha = runner.sha256(study_file)
        if annual_only:
            scope = {
                "schema": "grid-execution-scope-v1",
                "study_sha256": study_sha,
                "periods": list(periods),
                "deferred_periods": ["history"],
                "expected_trajectories": run_expected,
                "controller_sha256": current_controller,
                "original_controller_sha256": identity["controller_sha256"],
            }
            if scope_file.exists():
                require(runner.read_json(scope_file) == scope, "annual execution scope changed")
            else:
                runner.write_json(scope_file, scope)
            require(
                not (root / "annual-publication.json").exists(), "annual study already published"
            )
            require(not any((root / "catalog").glob("*/history")), "history already has work")
        if resume and (root / "active.json").exists():
            job.active = runner.read_json(root / "active.json")
        job.progress("VERIFYING_RETAINED_RESULTS")
        selection.validate_feature_receipt(primary, job.study, feature)
        locations, parts = load_kept(job, primary, priority, groups, policies, common)
        kept = set(locations)
        job.verified = len(kept)
        outcomes = {}
        for period in periods:
            for group, mode, name, cases in batches(groups, policies):
                for order in matrix.ORDERS:
                    missing = [c for c in cases if (period, order, c) not in kept]
                    if not missing:
                        continue
                    cfgs = [native(job, c, policies, common) for c in missing]
                    require(
                        len(cfgs) == len({c["id"] for c in cfgs}) <= 1024,
                        "invalid batch IDs or size",
                    )
                    job.period_progress = {
                        "period": period,
                        "order": order,
                        "group": group,
                        "mode": mode,
                        "reused_trajectories": len(kept),
                        "period_expected_trajectories": period_size,
                        "period_verified_trajectories": sum(k[0] == period for k in locations),
                    }
                    part = job.batch(
                        name, group, period, order, cfgs, threads=32, optimized=optimized
                    )
                    directory_path = root / part["directory"]
                    receipt = directory_path / "verified.json"
                    proof = runner.read_json(receipt)
                    require(
                        proof["records"] == job.study["records"][period]
                        and part["end"] - part["first"] == len(missing),
                        "batch coverage changed",
                    )
                    path = str(directory_path)
                    parts[path] = descriptor(root, receipt, proof)
                    with closing(DetailCatalog(directory_path)) as cat:
                        for pos, (case, cfg) in enumerate(zip(missing, cfgs, strict=True)):
                            check_row(cat, pos, case[0], cfg)
                            locations[period, order, case] = path, pos
                    job.verified = len(locations)
                    job.period_progress["period_verified_trajectories"] += len(missing)
                    job.progress("VERIFIED_BATCH", batch=name)
            job.progress("VERIFYING_PERIOD", period=period)
            outcomes[period] = finish_period(
                job, period, groups, policies, common, locations, parts, study_sha
            )
            runner.write_json(
                root / f"verified-{period}.json", {"study_sha256": study_sha, **outcomes[period]}
            )
        require(
            len(locations) == run_expected and set(outcomes) == set(periods),
            "final coverage differs",
        )
        verified(study_file, study_sha)
        verified(prop_file, proposal_sha)
        verified(original, identity["primary_study_sha256"])
        verified(job.binary, identity["binary_sha256"])
        verified(job.pub.path, identity["parent_publication_sha256"])
        for source in job.sources:
            verified(Path(source["path"]), source["sha256"])
        selection.validate_feature_receipt(primary, job.study, feature)
        for result in outcomes.values():
            for key in ("rank", "catalog"):
                verified(root / result[key]["path"], result[key]["sha256"])
        runner.check_resources(runner.resource_observation(root, os.getpid()), runner.LIMITS)
        publication = root / ("annual-publication.json" if annual_only else "publication.json")
        scope_evidence = (
            {"scope_sha256": runner.sha256(scope_file), "deferred_periods": ["history"]}
            if annual_only
            else {}
        )
        runner.write_json(
            publication,
            {
                "schema": identity["schema"],
                "status": "VERIFIED",
                "study_sha256": study_sha,
                "reused_trajectories": len(kept),
                "verified_trajectories": len(locations),
                "periods": outcomes,
                **scope_evidence,
            },
        )
        job.period_progress = {}
        job.progress(
            "VERIFIED_ANNUAL" if annual_only else "VERIFIED",
            publication_sha256=runner.sha256(publication),
            **scope_evidence,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for opt in ("primary", "priority", "directory"):
        parser.add_argument("--" + opt, required=True, type=Path)
    parser.add_argument("--proposal-sha256", required=True)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--annual-only", action="store_true")
    args = parser.parse_args()
    try:
        run(
            args.primary.resolve(),
            args.priority.resolve(),
            args.directory,
            args.proposal_sha256,
            args.resume,
            args.annual_only,
        )
    except (KeyboardInterrupt, Exception) as exc:
        # Leave active.json intact for an explicit compatible resume.
        runner.write_json(
            args.directory / "last-stop.json",
            {
                "status": "STOPPED"
                if isinstance(exc, (KeyboardInterrupt, InterruptedError))
                else "FAILED",
                "type": type(exc).__name__,
                "error": str(exc),
            },
        )
        raise
