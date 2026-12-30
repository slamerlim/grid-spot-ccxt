"""Admit only independently checked, published packets of the frozen delisting study."""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from scripts.delist_report import report
from scripts.research_accounting_output import require

# The study pins the parent roster, engine and all three calendar digests.
STUDY_SHA = "bd2776fb6b7907a9e68204c7a96e3479b9d47c70a6029f2e087f02ea437da85e"
Row = dict[str, Any]


def _read(path: Path, digest: str | None = None) -> bytes:
    require(path.resolve() == path.absolute() and path.is_file(), f"unsafe metadata {path}")
    data = path.read_bytes()
    if digest is not None:
        require(hashlib.sha256(data).hexdigest() == digest, f"changed {path}")
    return data


def _packet(root: Path, study: Row, batch: Row, mode: str, rows: list[Row]) -> dict[str, str]:
    name = f"{batch['name']}-{mode}"
    folder = root / "runs" / name
    checks = json.loads(_read(root / "checks" / f"{name}.json"))
    receipt = json.loads(_read(folder / "verified.json"))
    summary = json.loads(_read(folder / "engine/summary.json", receipt["summary_sha256"]))
    _read(folder / "plan.json", receipt["plan_sha256"])
    series = summary["portfolio_phases_v1"]
    configs = summary["binary_configurations"]
    binding = summary["delistings_v1"]
    require(
        receipt["exit_code"] == 0
        and receipt["cancelled"] is False
        and not receipt["resource_error"]
        and receipt["binary_sha256"] == summary["build_sha256"] == study["binary_sha256"]
        and receipt["summary"] == summary
        and summary["status"] == "COMPLETE_DIAGNOSTIC"
        and summary["duration_stopped"] is False
        and summary["audit"]["source_sha256_verified"] is True
        and binding["mode"] == mode
        and binding["calendar_sha256"] == study["calendar_sha256"]
        and binding["sha256"] == study["modes_sha256"][mode]
        and summary["configuration_count"] == len(rows) == len(batch["labels"])
        and rows == checks,
        f"unverified packet {name}",
    )
    for row, label, cfg in zip(rows, batch["labels"], batch["configurations"], strict=True):
        require(
            row["label"] == label
            and row["config_id"] == cfg["id"]
            and row["period"] == batch["period"]
            and row["mode"] == mode
            and row["build_sha256"] == study["binary_sha256"]
            and row["order"] == summary["intraminute_order_v1"]
            and row["processed_records"] == summary["processed_records"]
            and row["series_sha256"] == series["sha256"],
            f"case mismatch in {name}",
        )
    hashes = {}
    for file, meta in (("series.bin", series), ("configurations.bin", configs)):
        require(
            meta["file"] == file and bool(re.fullmatch("[0-9a-f]{64}", meta["sha256"])),
            f"invalid binary reference in {name}",
        )
        hashes[file] = meta["sha256"]
    return hashes


def eligible(root: Path, *, final: bool = False) -> dict[str, dict[str, str]]:
    """Return expected raw hashes. Final cleanup additionally requires the caller's run lock."""
    return _eligible(root, STUDY_SHA, final=final)


def publication_packets(root: Path, study_sha: str) -> dict[str, dict[str, str]]:
    """Verify a finished sibling study for read-only import. Never grants cleanup rights."""
    from scripts.delist_calendar import MODES
    from scripts.run_delist_study import BATCH_SHA, PARENT, PERIODS

    study = json.loads(_read(root / "study.json", study_sha))
    require(
        study["schema"] == "grid-delist-study-v1"
        and study["parent"] == str(PARENT)
        and study["batches_sha256"] == BATCH_SHA
        and study["comparisons"] == 864
        and study["periods"] == list(PERIODS)
        and study["modes"] == list(MODES),
        "unexpected delisting study",
    )
    return _eligible(root, study_sha, final=True)


def _eligible(root: Path, study_sha: str, *, final: bool) -> dict[str, dict[str, str]]:
    study = json.loads(_read(root / "study.json", study_sha))
    status = json.loads(_read(root / "status.json"))
    active = status.get("active", [])
    if final:
        require(
            status["status"] == "COMPLETE"
            and not active
            and status["completed"] == status["audited"] == status["total"] == 864,
            "study verification incomplete",
        )
    elif not status["audited"]:
        return {}

    rows = json.loads(_read(root / "results.json"))
    # During publication checks and results are replaced before the audited count advances.
    if not final and len(rows) != status["audited"]:
        return {}
    parent = Path(study["parent"])
    batches = json.loads(_read(parent / "batches.json", study["batches_sha256"]))
    expected = {f"{b['name']}-{m}": (b, m) for b in batches["batches"] for m in study["modes"]}
    groups = defaultdict(list)
    for row in rows:
        groups[row["packet"]].append(row)
    require(
        groups.keys() <= expected.keys() and not groups.keys() & set(active),
        "unknown or active packet",
    )
    if final:
        require(
            groups.keys() == expected.keys() and len(groups) == 120 and len(rows) == 864,
            "incomplete final roster",
        )
        with TemporaryDirectory() as tmp:
            report(Path(tmp), rows, final=True)
            # results.json stores sorted keys. The worker renders the report
            # directly from the original rows, whose key order is different.
            require(
                json.loads(_read(root / "comparison.json"))
                == json.loads((Path(tmp) / "comparison.json").read_bytes())
                and _read(root / "comparison.md") == (Path(tmp) / "comparison.md").read_bytes(),
                "inconsistent final report",
            )
    return {name: _packet(root, study, *expected[name], group) for name, group in groups.items()}
