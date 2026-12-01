"""Restore and audit positive realized profits for the archived and LIMIT publications."""

from __future__ import annotations

import argparse
import hashlib
import os
import time
from collections.abc import Callable
from fractions import Fraction
from pathlib import Path
from typing import Any

import msgpack  # type: ignore[import-untyped]

from scripts import research_sweep as runner
from scripts import run_accounting_study as study
from scripts.replay_accounting_profit import replay
from scripts.research_accounting_output import require
from scripts.results_accounting import PROFIT_FIELDS, Publication, profit_metrics, verified
from scripts.results_accounting_profit import DEFAULT_ROOT, ProfitArchive, from_originals


def released(directory: Path, study_hash: str, notify: Callable[[str], None]) -> Publication:
    selected = runner.read_json(verified(directory / "study.json", study_hash))
    require(
        selected.get("execution_model") == study.LIMIT_MODEL
        and selected.get("comparison_parent_sha256") == study.BASE_PUBLICATION_SHA,
        "LIMIT study or comparison parent mismatch",
    )
    release = directory / "viewer-release.json"
    if not release.exists():
        notify("WAITING_FOR_LIMIT_PUBLICATION")
    while not release.exists():
        failure = directory / "failure.json"
        if failure.exists():
            raise RuntimeError(f"LIMIT study failed: {runner.read_json(failure).get('error')}")
        time.sleep(15)
    receipt = runner.read_json(release)
    audit = runner.read_json(directory / "release-audit.json")
    require(
        receipt.get("status") == "ACTIVE"
        and audit.get("status") == "VERIFIED"
        and audit.get("source_hashes_verified") is True
        and receipt["publication_sha256"] == audit["publication_sha256"],
        "LIMIT publication has no matching verification and activation",
    )
    pub = Publication(verified(directory / "publication.json", receipt["publication_sha256"]))
    require(
        all(pub.manifest.get(k) == v for k, v in selected.items()),
        "LIMIT publication differs from study",
    )
    return pub


def audit_scenario(
    pub: Publication, group: str, period: str, order: str, output: Path
) -> dict[str, Any]:
    scopes = ["total", *pub.manifest["venues"]]
    digests = {s: hashlib.sha256() for s in scopes}
    streams = [pub.rows(group, period, order, s) for s in scopes]
    count = 0
    next_resource_check = 0.0
    with ProfitArchive(pub, group, period, order, root=output) as supplements:
        for cid, *snapshot in zip(pub.ordinals[group], *streams, strict=True):
            if count % 128 == 0 and time.monotonic() >= next_resource_check:
                runner.check_resources(
                    runner.resource_observation(output, os.getpid()), runner.LIMITS
                )
                next_resource_check = time.monotonic() + 10
            profits = []
            for scope, raw in zip(scopes, snapshot, strict=True):
                require(
                    raw["config_id"] == cid and raw["trade_hash"] == snapshot[0]["trade_hash"],
                    "configuration order or trade hash mismatch in final audit",
                )
                row = supplements.enrich(raw, scope)
                require(all(k in row for k in PROFIT_FIELDS), f"missing profit for {cid}/{scope}")
                positive, signed = Fraction(row["profit_closed"]), Fraction(row["rp"])
                require(positive >= 0 and positive >= signed, "invalid closed profit or loss")
                if "profit_closed" in raw:
                    require(
                        all(row[k] == v for k, v in profit_metrics(positive, row).items()),
                        "native 30-day closed-profit rates differ",
                    )
                profits.append(positive)
                digests[scope].update(
                    msgpack.packb(
                        [cid, row["trade_hash"], row["rp"], *[row[k] for k in PROFIT_FIELDS]],
                        use_bin_type=True,
                    )
                )
            require(profits[0] == sum(profits[1:]), "portfolio profit differs from the venues")
            count += 1
    require(
        count == pub.manifest["expected_configurations"][group], "wrong final configuration count"
    )
    return {
        "status": "VERIFIED",
        "publication_sha256": pub.sha256,
        "group": group,
        "period": period,
        "order": order,
        "scopes": {s: {"rows": count, "sha256": h.hexdigest()} for s, h in digests.items()},
    }


def restore(limit_dir: Path, study_hash: str, workdir: Path, output: Path) -> None:
    for src in (limit_dir, study.BASE_PUBLICATION.parent):
        require(
            all(not p.resolve().is_relative_to(src.resolve()) for p in (workdir, output)),
            "restore output overlaps a source archive",
        )
    workdir.mkdir(parents=True, exist_ok=True)
    # A second invocation on the same workdir cannot overwrite an active job's progress.
    with runner.acquire_heavy_lock(workdir / ".restore.lock"):
        _restore(limit_dir, study_hash, workdir, output)


def _restore(limit_dir: Path, study_hash: str, workdir: Path, output: Path) -> None:
    state: dict[str, Any] = dict(
        base_publication=study.BASE_PUBLICATION_SHA,
        limit_study=study_hash,
        limit_directory=str(limit_dir.resolve()),
        output=str(output.resolve()),
    )
    identity = workdir / "request.json"
    if identity.exists():
        require(runner.read_json(identity) == state, "restore request does not match existing job")
    else:
        runner.write_json(identity, state)

    def progress(stage: str, **details: Any) -> None:
        runner.write_json(
            workdir / "progress.json",
            {**state, "status": stage, "time_unix": time.time(), **details},
        )

    def scenario_path(label: str, group: str, period: str, order: str) -> Path:
        return workdir / label / group / period / f"{order}.json"

    receipts = {}
    try:
        old = Publication(verified(study.BASE_PUBLICATION, study.BASE_PUBLICATION_SHA))
        new = released(limit_dir, study_hash, progress)
        state["limit_publication"] = new.sha256
        require(
            new.ordinals == old.ordinals and new.manifest["venues"] == old.manifest["venues"],
            "publications have different venues or configurations",
        )
        # Old OHLC matrix and both old shortlist paths have archived native frames.
        # Only unretained scenarios need the engine. Start with the ten new strategies.
        for label, pub, group, orders in (
            ("limit", new, "shortlist", ("olhc", "ohlc")),
            ("limit", new, "matrix", ("olhc", "ohlc")),
            ("archived", old, "matrix", ("olhc",)),
        ):
            for period in ("overall", "history"):
                for order in orders:
                    path = scenario_path(label, group, period, order)
                    scenario = f"{label}/{group}/{period}/{order}"

                    def on_shard(
                        _: str,
                        first: int,
                        end: int,
                        status: str,
                        *,
                        key: str = scenario,
                        sha: str = pub.sha256,
                        dest: Path = path,
                    ) -> None:
                        item = {
                            "status": status,
                            "scenario": key,
                            "first": first,
                            "end": end,
                            "publication_sha256": sha,
                        }
                        runner.write_json(dest, item)
                        progress("RESTORING", current=item)

                    while True:
                        try:
                            replay(pub, group, order, [period], output, on_shard=on_shard)
                            break
                        except BlockingIOError:
                            progress("WAITING_FOR_HEAVY_WORKER", scenario=scenario)
                            time.sleep(15)

        for group, orders in (("shortlist", ("olhc", "ohlc")), ("matrix", ("ohlc",))):
            missing = any(
                not (output / old.sha256 / group / p / o / f"{part['first']:06}.bin").is_file()
                for p in ("overall", "history")
                for o in orders
                for part in old._parts(group, p, o)
            )
            if missing:
                progress("READING_ARCHIVED_FRAMES", group=group)
                from_originals(old, output, [group])

        for label, pub in (("archived", old), ("limit", new)):
            totals = 0
            for group in ("shortlist", "matrix"):
                for period in ("overall", "history"):
                    for order in ("olhc", "ohlc"):
                        key = f"{label}/{group}/{period}/{order}"
                        progress("AUDITING", scenario=key)
                        proof = audit_scenario(pub, group, period, order, output)
                        totals += sum(item["rows"] for item in proof["scopes"].values())
                        dest = scenario_path(label, group, period, order)
                        runner.write_json(dest, proof)
                        receipts[key] = runner.sha256(dest)
            require(
                totals == pub.manifest["verified_trajectories"] * (1 + len(pub.manifest["venues"])),
                "final scenario row count mismatch",
            )
        receipt = {**state, "status": "VERIFIED", "scenarios": receipts}
        runner.write_json(workdir / "receipt.json", receipt)
        progress("VERIFIED", receipt_sha256=runner.sha256(workdir / "receipt.json"))
    except Exception as error:
        progress("FAILED", error=f"{type(error).__name__}: {error}")
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit-dir", required=True, type=Path)
    parser.add_argument("--study-sha256", required=True)
    parser.add_argument("--workdir", required=True, type=Path)
    parser.add_argument("--output", type=Path, default=DEFAULT_ROOT)
    args = parser.parse_args()
    restore(args.limit_dir, args.study_sha256, args.workdir, args.output)
