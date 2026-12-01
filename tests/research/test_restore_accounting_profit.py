from __future__ import annotations

import time
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scripts import research_sweep as runner
from scripts import restore_accounting_profit as job
from scripts import run_accounting_study as study
from scripts.results_accounting import profit_metrics


def test_positive_profit_final_audit_is_exact_and_covers_scopes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runner, "check_resources", lambda *_: None)
    base = dict(
        config_id="a",
        trade_hash="ab" * 32,
        rp="5",
        minutes=43200,
        spent_max="100",
        spent_median="0",
        spent_mean="20",
    )
    first = dict(base, **profit_metrics(Fraction(8), base))
    rows = {"total": first, "okx": dict(first)}
    pub: Any = SimpleNamespace(
        manifest={"venues": ["okx"], "expected_configurations": {"shortlist": 1}},
        sha256="cc" * 32,
        ordinals={"shortlist": {"a": 0}},
        rows=lambda _g, _p, _o, s: iter([rows[s]]),
    )

    def audit() -> dict[str, Any]:
        return job.audit_scenario(pub, "shortlist", "overall", "olhc", tmp_path)

    scopes = audit()["scopes"]
    assert scopes["total"]["rows"] == 1 and scopes["total"]["sha256"] == scopes["okx"]["sha256"]
    assert audit()["scopes"] == scopes
    rows["okx"]["profit_30d_pct_max"] = "0/1"
    with pytest.raises(ValueError, match="rates differ"):
        audit()
    rows["okx"] = dict(base, **profit_metrics(Fraction(7), base))
    with pytest.raises(ValueError, match="portfolio profit differs"):
        audit()


def test_restore_waits_then_skips_available_archives_and_binds_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archived, limit, workflow, output = (tmp_path / k for k in ("old", "limit", "work", "output"))
    for folder in (archived, limit):
        folder.mkdir()
    old_path = archived / "publication.json"
    runner.write_json(old_path, {"id": "old"})
    old_sha = runner.sha256(old_path)
    monkeypatch.setattr(study, "BASE_PUBLICATION", old_path)
    monkeypatch.setattr(study, "BASE_PUBLICATION_SHA", old_sha)
    inputs = dict(execution_model=study.LIMIT_MODEL, comparison_parent_sha256=old_sha)
    runner.write_json(limit / "study.json", inputs)
    sha = runner.sha256(limit / "study.json")
    new_path = limit / "publication.json"
    runner.write_json(new_path, inputs)
    new_sha = runner.sha256(new_path)

    def pub(path: Path) -> Any:
        return SimpleNamespace(
            sha256=runner.sha256(path),
            manifest=dict(inputs, venues=["okx"], verified_trajectories=8),
            ordinals={"shortlist": {"a": 0}, "matrix": {"b": 0}},
            _parts=lambda *_: [{"first": 0, "end": 1}],
        )

    monkeypatch.setattr(job, "Publication", pub)
    events: list[str] = []

    def wait(_: int) -> None:
        status = runner.read_json(workflow / "progress.json")["status"]
        events.append(status)
        if status == "WAITING_FOR_LIMIT_PUBLICATION":
            proof = dict(status="VERIFIED", source_hashes_verified=True, publication_sha256=new_sha)
            runner.write_json(limit / "release-audit.json", proof)
            runner.write_json(limit / "viewer-release.json", dict(proof, status="ACTIVE"))

    monkeypatch.setattr(time, "sleep", wait)
    for group, orders in (("shortlist", ["olhc", "ohlc"]), ("matrix", ["ohlc"])):
        for order in orders:
            for period in ("overall", "history"):
                saved = output / old_sha / group / period / order / "000000.bin"
                saved.parent.mkdir(parents=True, exist_ok=True)
                saved.touch()
    calls: list[tuple[str, str, str, str]] = []
    busy = True

    def replay(pub: Any, group: str, order: str, periods: list[str], root: Path, **kw: Any) -> int:
        nonlocal busy
        if busy:
            busy = False
            raise BlockingIOError()
        calls.append((pub.sha256, group, periods[0], order))
        kw["on_shard"](periods[0], 0, 1, "VERIFIED_REPLAY")
        return 1

    monkeypatch.setattr(job, "replay", replay)
    monkeypatch.setattr(
        job, "audit_scenario", lambda *a: {"scopes": {"total": {"rows": 1}, "okx": {"rows": 1}}}
    )
    monkeypatch.setattr(job, "from_originals", lambda *_: pytest.fail("duplicate extraction"))
    job.restore(limit, sha, workflow, output)
    assert events == ["WAITING_FOR_LIMIT_PUBLICATION", "WAITING_FOR_HEAVY_WORKER"]
    assert len(calls) == 10 and calls[0][0:2] == (new_sha, "shortlist")
    receipt = runner.read_json(workflow / "receipt.json")
    assert len(receipt["scenarios"]) == 16 and receipt["status"] == "VERIFIED"
    assert runner.read_json(workflow / "progress.json")["receipt_sha256"] == runner.sha256(
        workflow / "receipt.json"
    )
    for name, expected in receipt["scenarios"].items():
        assert runner.sha256(workflow / (name + ".json")) == expected
    monkeypatch.setattr(
        job, "audit_scenario", lambda *_: pytest.fail("should not reaudit when invalid study")
    )
    runner.write_json(limit / "study.json", {**inputs, "changed": True})
    with pytest.raises(ValueError, match="checksum mismatch"):
        job.restore(limit, sha, workflow, output)
    assert runner.read_json(workflow / "progress.json")["status"] == "FAILED"
