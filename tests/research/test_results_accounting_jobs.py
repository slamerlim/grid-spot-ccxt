from __future__ import annotations

import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from scripts import research_sweep as runner
from scripts import results_accounting as results
from scripts import results_accounting_jobs as jobs
from scripts import results_viewer_jobs as owner


def test_single_owned_chart_replay_validates_request_and_saved_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "jobs"
    root.mkdir()
    monkeypatch.setenv("GRID_DETAIL_ROOT", str(root))
    monkeypatch.setenv("GRID_RESEARCH_HEAVY_LOCK", str(tmp_path / "heavy.lock"))
    pub = cast(
        results.Publication,
        SimpleNamespace(
            sha256="abcd",
            path=tmp_path / "published.json",
            ordinals={"matrix": {"a": 0, "b": 1}},
            manifest={"scenarios": {"matrix/overall/ohlc": [], "matrix/history/ohlc": []}},
        ),
    )
    installed = {"accounting_publication": str(pub.path), "accounting_sha256": pub.sha256}
    runner.write_json(root / "worker.json", installed)
    args = (pub, "overall", "ohlc", "a")
    assert jobs.completed(*args) is None and jobs.status(*args)["status"] == "NOT_STARTED"
    assert results.matrix_peak_jobs(pub, "overall", "ohlc") == ()
    for invalid in (
        (pub, "unknown", "ohlc", "a"),
        (pub, "overall", "olhc", "a"),
        (pub, "overall", "ohlc", "../../etc/shadow"),
    ):
        with pytest.raises(ValueError):
            jobs.request(*invalid)
    first = jobs.request(*args)
    assert jobs.request(*args) == first and first["status"] == "QUEUED"
    with pytest.raises(runner.Blocked, match="тяжёлая"):
        jobs.request(pub, "overall", "ohlc", "b")
    job = owner._job(root, runner.read_json(root / "active.json")["job_id"])
    attempt = job / "attempts/0"
    attempt.mkdir(parents=True)
    runner.write_json(
        job / "status.json", {**first, "status": "RUNNING", "attempts": [str(attempt)]}
    )
    runner.write_json(attempt / "progress.json", {"processed_records": 101})
    assert jobs.status(*args)["progress"]["processed_records"] == 101
    assert results.matrix_peak_jobs(pub, "overall", "ohlc") == ()
    monkeypatch.setattr(results, "open_publication", lambda _: pub)
    calls = []

    def simulate(
        publication: results.Publication, period: str, order: str, cid: str, directory: Path
    ) -> dict[str, Any]:
        assert (publication, period, order, cid) == args
        calls.append(cid)
        with pytest.raises(BlockingIOError):
            runner.acquire_heavy_lock(tmp_path / "heavy.lock")
        output = directory / "catalog"
        output.mkdir()
        with closing(owner.DetailCatalog(output, create=True)) as catalog:
            catalog.put("hours", "total", 0, {"data": ["1/2"]})
            catalog.commit(
                {"parent": publication.sha256, "period": period, "order": order, "config_id": cid},
                complete=True,
            )
        return results.shard_descriptor(output, directory, 0, 1)

    monkeypatch.setitem(
        sys.modules, "scripts.run_accounting_study", SimpleNamespace(run_detail=simulate)
    )
    jobs.run_selected(root, installed, job, attempt, runner.read_json(job / "request.json"))
    assert jobs.completed(*args) == attempt / "catalog"
    assert results.matrix_peak_jobs(pub, "overall", "ohlc") == ("a",)
    assert results.matrix_peak_jobs(pub, "history", "ohlc") == ()
    assert results.matrix_peak_jobs(pub, "overall", "olhc") == ()
    receipt = runner.read_json(attempt / "receipt.json")
    with pytest.raises(ValueError, match="другой конфигурации"):
        jobs._verify_catalog(
            attempt / "catalog", receipt["shard"], pub.sha256, "history", "ohlc", "a"
        )
    assert jobs.completed(pub, "history", "ohlc", "a") is None
    assert jobs.request(*args)["status"] == "COMPLETE" and calls == ["a"]
    with (attempt / "catalog/details.bin").open("ab") as out:
        out.write(b"tail")
    with pytest.raises(ValueError, match="checksum|Размер"):
        jobs.completed(*args)
