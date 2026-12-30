"""Reuse the 16 verified project-arm cases of the P12/Q10 identity comparison."""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from scripts import delist_storage as storage
from scripts import research_sweep as run
from scripts import run_asset_identity as pilot_run
from scripts import run_venue_funding as funding
from scripts.research_accounting_output import require
from scripts.research_sweep_matrix import _digest
from scripts.results_accounting import verified
from scripts.run_delist_study import PERIODS
from scripts.run_global_tp_release import EXPECTED
from scripts.stability_metrics import _scientific_hash

Row = dict[str, Any]
# Pin the archived input evidence and project packets of the verified comparison.
SEAL = "8ccb3550a4d0cb91b58ab3292af70c3e1b49e3b5b5afbefe2df0e25bec718ccf"
COMPARISON = "b4c8ea0f2e909abc97fd8763c77062f10d871bbfbdd9ab5be452d7bb64819fa6"
PACKETS = tuple(p + "-project" for p in PERIODS)
EVIDENCE = (
    "study.json",
    "registry.json",
    "status.json",
    "feature-build.json",
    "features/observed/plan.json",
    "features/observed/receipt.json",
    "allocations/12-project.json",
    "allocations/24-project.json",
    *(f"checks/{n}.json" for n in PACKETS),
    *(f"calibration/{n}-prior/verified.json" for n in PACKETS),
)
META = ("plan.json", "verified.json", "engine/plan.json", "engine/summary.json")
TAPES = tuple(f"packed/{name}.zst" for name in storage.FINANCIAL)


def _file(root: Path, name: str) -> Path:
    path = root / name
    require(
        path.resolve() == path and path.is_file(), f"missing or linked identity evidence {name}"
    )
    return path


def _seal(root: Path, evidence: Path) -> str:
    checks = {k: run.sha256(_file(evidence, k)) for k in EVIDENCE}
    for name in PACKETS:
        for file in META + TAPES:
            k = f"runs/{name}/{file}"
            checks[k] = run.sha256(_file(root, k))
    return _digest(checks)


def _provenance(root: Path) -> Row:
    evidence = root / "reuse"
    require(_seal(root, evidence) == SEAL, "identity pilot files changed")
    study = run.read_json(evidence / "study.json")
    return dict(
        seal=SEAL,
        study_sha256=run.sha256(evidence / "study.json"),
        comparison_sha256=COMPARISON,
        binary_sha256=study["binary_sha256"],
        registry_sha256=study["registry_sha256"],
        labels=list(pilot_run.LABELS),
        cases=16,
    )


def _stage_packet(source: Path, target: Path) -> None:
    """An atomic local packet shares only the immutable compressed financial data."""
    with storage._locked(source):
        summary = run.read_json(source / "engine/summary.json")
        digests = {
            summary[k]["file"]: summary[k]["sha256"]
            for k in ("portfolio_phases_v1", "binary_configurations")
        }
        files = storage._manifest(source, digests)
        if not target.exists():
            with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
                draft = Path(tmp) / source.name
                (draft / "engine").mkdir(parents=True)
                (draft / "packed").mkdir()
                for k in META:
                    shutil.copyfile(_file(source, k), draft / k)
                for k in TAPES:
                    os.link(_file(source, k), draft / k, follow_symlinks=False)
                run.write_json(
                    draft / "packed/manifest.json",
                    dict(
                        schema=storage.SCHEMA,
                        packet=source.name,
                        files={n: files[n] for n in storage.FINANCIAL},
                    ),
                )
                draft.rename(target)
        require(
            target.resolve() == target
            and all(_file(target, k).samefile(source / k) for k in TAPES),
            "different staged financial packet",
        )
        storage.check_packet(target, digests)


def stage(root: Path, pilot: Path) -> Row:
    require(
        root.resolve() == root and pilot.resolve() == pilot and root != pilot,
        "invalid identity pilot path",
    )
    require(_seal(pilot, pilot) == SEAL, "different identity pilot")
    verified(_file(pilot, "comparison.json"), COMPARISON)
    study = run.read_json(pilot / "study.json")
    verified(_file(pilot, "grid_backtest"), study["binary_sha256"])
    status = run.read_json(pilot / "status.json")
    require(
        status["status"] == "COMPLETE" and status["verified"] == status["total"] == 32,
        "incomplete identity pilot",
    )
    root.mkdir(exist_ok=True)
    evidence = root / "reuse"
    if not evidence.exists():
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            draft = Path(tmp) / "reuse"
            for k in EVIDENCE:
                (draft / k).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(_file(pilot, k), draft / k)
            draft.rename(evidence)
    runs = root / "runs"
    require(runs.resolve() == runs, "linked runs directory")
    runs.mkdir(exist_ok=True)
    for n in PACKETS:
        _stage_packet(pilot / "runs" / n, runs / n)
    return _provenance(root)


def reuse_rows(
    root: Path,
    reuse: Row,
    src: tuple[Row, Row, Row],
    digest: str,
    wallets: dict[int, Row] | None = None,
) -> tuple[list[Row], dict[str, dict[str, str]]]:
    """Check the same strategy, feature content, dated rules and opening wallets."""
    require(
        _provenance(root) == reuse and digest == reuse["binary_sha256"], "unmatched pilot build"
    )
    evidence = root / "reuse"
    idx = funding.inventory()
    results = []
    packets = {}
    for period in PERIODS:
        months = int(period[:2])
        allocations = run.read_json(evidence / f"allocations/{months}-project.json")
        if wallets is not None:
            require(
                all(allocations[k] == wallets[months][k] for k in pilot_run.LABELS),
                "new calibration differs from reused pilot",
            )
        b = pilot_run.batch(idx, period, "project")
        params = funding.plan_for(root, src, b, "equal", allocations)
        expected = pilot_run.funded(params, allocations)
        name = b["name"]
        packet = root / "runs" / name
        plan = run.read_json(packet / "plan.json")
        require(
            _scientific_hash(plan) == _scientific_hash(expected), "unmatched identity replay inputs"
        )
        count = EXPECTED["continuous" if months == 24 else "annual"]
        _, hashes = funding.receipt(packet, plan, digest, count)
        require(
            set(storage._manifest(packet, hashes)) == set(storage.FINANCIAL), "wrong pilot files"
        )
        packets[name] = hashes
        checks = run.read_json(evidence / f"checks/{name}.json")["rows"]
        for r, cfg in zip(checks, expected["configurations"], strict=True):
            kind = r["policy"]
            require(
                r["arm"] == "project"
                and r["period"] == period
                and r["packet"] == name
                and r["config_id"] == cfg["id"] == f"full-{r['label']}-{kind}"
                and r["funding"] == cfg["venue_funding_v1"]
                and r["build_sha256"] == digest
                and r["series_sha256"] == hashes["series.bin"],
                "different reused result",
            )
            results.append(dict(r, funding_policy=funding.POLICIES[kind], policy="B1"))
    require(len(results) == 16, "incomplete pilot reuse")
    return results, packets
