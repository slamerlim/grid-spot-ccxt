"""Check eligibility using only tiny packet metadata and audited financial rows."""

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from scripts import delist_storage_gate as gate
from scripts.delist_report import MODES, report
from tests.research.test_delist_report import _panel


def _write(path: Path, value: Any) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(value, sort_keys=True).encode()
    path.write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def _prepare(root: Path, patch: pytest.MonkeyPatch, final: bool = False) -> list[dict[str, Any]]:
    rows = [row for i in range(72 if final else 1) for row in _panel(str(i))]
    packets: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        name = f"{row['period']}-{int(row['label']) % 10}-{row['mode']}"
        row.update(
            packet=name,
            config_id="id" + row["label"],
            build_sha256="b" * 64,
            processed_records=321,
            series_sha256="d" * 64,
        )
        packets.setdefault(name, []).append(row)
    batches = []
    for name, cases in packets.items():
        folder = root / "runs" / name
        mode = cases[0]["mode"]
        if mode == "stop_only":
            batches.append(
                dict(
                    name=name.removesuffix("-stop_only"),
                    period=cases[0]["period"],
                    labels=[r["label"] for r in cases],
                    configurations=[dict(id=r["config_id"]) for r in cases],
                )
            )
        summary = dict(
            status="COMPLETE_DIAGNOSTIC",
            duration_stopped=False,
            build_sha256="b" * 64,
            configuration_count=len(cases),
            audit=dict(source_sha256_verified=True),
            intraminute_order_v1=cases[0]["order"],
            processed_records=321,
            delistings_v1=dict(mode=mode, calendar_sha256="c" * 64, sha256="e" * 64),
            portfolio_phases_v1=dict(file="series.bin", sha256="d" * 64),
            binary_configurations=dict(file="configurations.bin", sha256="f" * 64),
        )
        _write(root / "checks" / f"{name}.json", cases)
        _write(
            folder / "verified.json",
            dict(
                summary=summary,
                exit_code=0,
                cancelled=False,
                resource_error=None,
                binary_sha256="b" * 64,
                plan_sha256=_write(folder / "plan.json", {}),
                summary_sha256=_write(folder / "engine/summary.json", summary),
            ),
        )
    parent = root / "parent"
    digest = _write(
        root / "study.json",
        dict(
            parent=str(parent),
            modes=list(MODES),
            binary_sha256="b" * 64,
            calendar_sha256="c" * 64,
            modes_sha256=dict.fromkeys(MODES, "e" * 64),
            batches_sha256=_write(parent / "batches.json", dict(batches=batches)),
        ),
    )
    patch.setattr(gate, "STUDY_SHA", digest)
    _write(
        root / "status.json",
        dict(
            status="COMPLETE" if final else "RUNNING",
            total=864,
            completed=len(rows),
            audited=len(rows),
        ),
    )
    _write(root / "results.json", rows)
    if final:
        report(root, rows, final=True)
    return rows


def test_only_published_cases_and_no_early_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = _prepare(tmp_path, monkeypatch)
    result = gate.eligible(tmp_path)
    assert set(result) == {r["packet"] for r in rows}
    assert result[rows[0]["packet"]] == {"series.bin": "d" * 64, "configurations.bin": "f" * 64}
    with pytest.raises(ValueError, match="incomplete"):
        gate.eligible(tmp_path, final=True)
    _write(tmp_path / "results.json", rows + rows)
    assert gate.eligible(tmp_path) == {}


@pytest.mark.parametrize("fault", ["active", "checks", "summary", "symlink", "traversal", "config"])
def test_reject_wrong_packet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    rows = _prepare(tmp_path, monkeypatch)
    name = rows[0]["packet"]
    folder = tmp_path / "runs" / name
    if fault == "active":
        _write(tmp_path / "status.json", dict(status="RUNNING", audited=len(rows), active=[name]))
    if fault == "checks":
        _write(tmp_path / "checks" / f"{name}.json", [])
    if fault == "summary":
        _write(folder / "engine/summary.json", {})
    if fault == "symlink":
        (folder / "engine").rename(tmp_path / "foreign")
        (folder / "engine").symlink_to(tmp_path / "foreign")
    if fault == "traversal":
        rows[0]["packet"] = "../unknown"
        _write(tmp_path / "results.json", rows)
    if fault == "config":
        rows[0]["config_id"] = "changed"
        _write(tmp_path / "checks" / f"{name}.json", rows[:1])
        _write(tmp_path / "results.json", rows)
    with pytest.raises(ValueError):
        gate.eligible(tmp_path)


def test_final_verification_requires_complete_matching_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _prepare(tmp_path, monkeypatch, final=True)
    assert len(gate.eligible(tmp_path, final=True)) == 120
    _write(tmp_path / "comparison.json", {"final": True})
    with pytest.raises(ValueError, match="final report"):
        gate.eligible(tmp_path, final=True)
