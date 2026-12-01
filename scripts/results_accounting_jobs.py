"""One explicitly requested matrix chart replay, served by the existing detail worker."""

from __future__ import annotations

import os
import time
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING, Any

from scripts import research_sweep as runner
from scripts import results_viewer_jobs as jobs

if TYPE_CHECKING:
    from scripts.results_accounting import Publication

ACTION = "accounting-matrix-hours-v1"


def _job(
    pub: Publication, period: str, order: str, config_id: str, root: Path | None = None
) -> Path:
    from scripts.results_accounting import key_digest

    if (
        period not in ("overall", "history")
        or order not in ("olhc", "ohlc")
        or config_id not in pub.ordinals["matrix"]
        or f"matrix/{period}/{order}" not in pub.manifest["scenarios"]
    ):
        raise ValueError("Конфигурация, период или порядок отсутствуют в публикации")
    root = root or Path(os.environ.get("GRID_DETAIL_ROOT", str(jobs.DEFAULT_ROOT)))
    return jobs._job(root, key_digest(ACTION, pub.sha256, period, order, config_id))


def status(pub: Publication, period: str, order: str, config_id: str) -> dict[str, Any]:
    job = _job(pub, period, order, config_id)
    saved = jobs.status(job)
    if saved["status"] == "NOT_CALCULATED":
        return {"status": "NOT_STARTED"}
    if saved["status"] == "RUNNING" and saved.get("attempts"):
        attempt = jobs._checked_attempt(job, saved["attempts"][-1])
        for path in (attempt / "progress.json", attempt / "engine/progress.json"):
            if path.is_file():
                saved["progress"] = runner.read_json(path)
                break
    return saved


def request(pub: Publication, period: str, order: str, config_id: str) -> dict[str, Any]:
    job = _job(pub, period, order, config_id)
    root = job.parent.parent
    with jobs._requests_lock(root):
        current = jobs.status(job)
        if current["status"] == "COMPLETE" or current["status"] in jobs.LIVE:
            return current
        installed = runner.read_json(root / "worker.json")
        if installed.get("accounting_publication") != str(pub.path) or (
            installed.get("accounting_sha256") != pub.sha256
        ):
            raise runner.Blocked("Worker настроен на другую публикацию")
        active = runner.read_json(root / "active.json") if (root / "active.json").is_file() else {}
        if (
            active.get("job_id")
            and jobs.status(jobs._job(root, active["job_id"]))["status"] in jobs.LIVE
        ):
            raise runner.Blocked("Выполняется другая тяжёлая задача")
        job.mkdir(parents=True, exist_ok=True)
        identity = dict(
            action=ACTION,
            publication_sha256=pub.sha256,
            period=period,
            order=order,
            config_id=config_id,
        )
        runner.write_json(job / "request.json", identity)
        queued = {
            **identity,
            "status": "QUEUED",
            "attempts": current.get("attempts", []),
            "created_unix": time.time(),
        }
        runner.write_json(root / "active.json", {"job_id": job.name})
        runner.write_json(job / "status.json", queued)
        return queued


def _verify_catalog(
    directory: Path, descriptor: dict[str, Any], pub_sha: str, period: str, order: str, cid: str
) -> None:
    from scripts.results_accounting import verified

    if directory.is_symlink():
        raise ValueError("Ссылка вместо каталога подробностей")
    for name, key in (("details.bin", "data_sha256"), ("details.sqlite", "index_sha256")):
        path = directory / name
        if path.is_symlink():
            raise ValueError("Ссылка вместо бинарных подробностей")
        verified(path, descriptor[key])
    if (directory / "details.bin").stat().st_size != descriptor["bytes"]:
        raise ValueError("Размер финансовых данных изменился")
    with closing(jobs.DetailCatalog(directory)) as cat:
        if cat.metadata("identity") != {
            "parent": pub_sha,
            "period": period,
            "order": order,
            "config_id": cid,
        }:
            raise ValueError("Бинарный каталог относится к другой конфигурации или периоду")
        if (
            cat.metadata("complete") is not True
            or cat.metadata("committed_bytes") != descriptor["bytes"]
        ):
            raise ValueError("Сохранение финансовых данных не завершено")


def completed(pub: Publication, period: str, order: str, config_id: str) -> Path | None:
    job = _job(pub, period, order, config_id)
    saved = jobs.status(job)
    if saved["status"] != "COMPLETE":
        return None
    attempt = jobs._checked_attempt(job, saved["result_dir"])
    receipt = runner.read_json(attempt / "receipt.json")
    expected = (ACTION, pub.sha256, period, order, config_id)
    if (
        tuple(
            receipt.get(k) for k in ("action", "publication_sha256", "period", "order", "config_id")
        )
        != expected
    ):
        raise ValueError("Подробности относятся к другому прогону")
    _verify_catalog(attempt / "catalog", receipt["shard"], pub.sha256, period, order, config_id)
    return attempt / "catalog"


def run_selected(
    root: Path, installed: dict[str, Any], job: Path, attempt: Path, submission: dict[str, Any]
) -> None:
    """Called only by the sole service owner after taking the shared request."""
    from scripts.results_accounting import open_publication

    current = jobs.status(job)
    try:
        from scripts.run_accounting_study import run_detail

        pub = open_publication(Path(installed["accounting_publication"]))
        period, order, cid = (submission[k] for k in ("period", "order", "config_id"))
        if (
            submission.get("action") != ACTION
            or submission.get("publication_sha256") != pub.sha256
            or installed["accounting_sha256"] != pub.sha256
            or _job(pub, period, order, cid, root) != job
        ):
            raise ValueError("Задание относится к другой публикации или конфигурации")
        with runner.HeavyJobLock():
            previous_root = runner._ACTIVE_JOB_ROOT
            runner._ACTIVE_JOB_ROOT = root
            try:
                runner.check_resources(
                    runner.resource_observation(root, os.getpid()), runner.LIMITS
                )
                descriptor = run_detail(pub, period, order, cid, attempt)
                _verify_catalog(attempt / "catalog", descriptor, pub.sha256, period, order, cid)
                runner.check_resources(
                    runner.resource_observation(root, os.getpid()), runner.LIMITS
                )
            finally:
                runner._ACTIVE_JOB_ROOT = previous_root
        runner.write_json(attempt / "receipt.json", {**submission, "shard": descriptor})
        current.update(status="COMPLETE", result_dir=str(attempt))
    except BlockingIOError:
        current.update(status="FAILED", error="Выполняется другая тяжёлая задача")
    except Exception as error:
        current.update(status="FAILED", error=str(error)[:2048])
    current["finished_unix"] = time.time()
    runner.write_json(job / "status.json", current)
