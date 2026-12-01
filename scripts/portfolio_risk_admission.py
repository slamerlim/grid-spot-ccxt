"""Admit the independent published LIMIT/P reference for exactly one research period."""

from __future__ import annotations

from pathlib import Path
from typing import Any, BinaryIO

from scripts import replay_accounting_profit as replay_job
from scripts import research_sweep as runner
from scripts import restore_accounting_profit as restore_job
from scripts.research_accounting_output import require
from scripts.results_accounting import Publication, _shard, verified


def _inventory(pub: Publication, output: Path, period: str) -> dict[str, list[str | None]]:
    result = {}
    for group in ("shortlist", "matrix"):
        for order in ("olhc", "ohlc"):
            hashes = []
            end = 0
            for part in pub._parts(group, period, order):
                require(part["first"] == end < part["end"], "P reference shard gap or overlap")
                end = part["end"]
                catalog = _shard(pub.root, part)
                verified(catalog / "details.bin", part["data_sha256"])
                file = output / pub.sha256 / group / period / order / f"{part['first']:06}.bin"
                hashes.append(runner.sha256(file) if file.exists() else None)
            require(
                end == len(pub.ordinals[group]) == pub.manifest["expected_configurations"][group],
                "P reference roster differs",
            )
            result[f"{group}/{period}/{order}"] = hashes
    return result


def verify_period(
    root: Path,
    pub: Publication,
    closure_progress: Path,
    period: str,
    *,
    lock: BinaryIO,
    restore_missing: bool = False,
) -> dict[str, Any]:
    """Verify period-specific P against the LIMIT publication and its independent supplements."""
    require(lock.fileno() == runner._ACTIVE_LOCK_FD, "P admission requires the owned worker")
    require(period in ("overall", "history"), "unexpected P reference period")
    require(not restore_missing or period == "history", "year admission is read-only")
    request_path = closure_progress.parent / "request.json"
    request = runner.read_json(request_path)
    require(
        Path(request["limit_directory"]).resolve() == pub.root.resolve()
        and pub.manifest.get("execution_model") == "limit_orders_v1"
        and pub.manifest["comparison_parent_sha256"] == request["base_publication"],
        "P request refers to another publication",
    )
    verified(pub.path, pub.sha256)
    selected = runner.read_json(verified(pub.root / "study.json", request["limit_study"]))
    require(
        all(pub.manifest.get(k) == v for k, v in selected.items()),
        "P study differs from the LIMIT publication",
    )
    output = Path(request["output"]).resolve()
    receipt = root / f"p-admission-{period}.json"
    seal = root / f"p-admission-{period}-checksum.json"
    status_path = root / f"p-admission-{period}-progress.json"
    inventory = _inventory(pub, output, period)
    if restore_missing:
        for scenario, hashes in inventory.items():
            if None not in hashes:
                continue
            group, _, order = scenario.split("/")
            first = pub._parts(group, period, order)[hashes.index(None)]["first"]

            def report(_: str, start: int, end: int, status: str, *, key: str = scenario) -> None:
                runner.write_json(
                    status_path,
                    dict(scenario=key, first=start, end=end, status=status),
                    durable=False,
                )

            replay_job.replay(
                pub, group, order, [period], output, first=first, on_shard=report, owned_lock=lock
            )
        inventory = _inventory(pub, output, period)

    identity = {
        "schema": "grid-limit-period-profit-admission-v1",
        "status": "VERIFIED_PERIOD",
        "period": period,
        "window_utc_ms": pub.manifest["window_utc_ms"][period],
        "limit_publication": pub.sha256,
        "request_sha256": runner.sha256(request_path),
        "ids_sha256": pub.manifest["ids_sha256"],
        "output": str(output),
        "supplements": inventory,
    }
    if seal.exists():
        digest = runner.read_json(seal)["sha256"]
        saved = runner.read_json(verified(receipt, digest))
        require(all(saved.get(k) == v for k, v in identity.items()), "P admission identity changed")
        return saved

    proofs = {}
    for scenario in inventory:
        group, _, order = scenario.split("/")
        runner.write_json(status_path, dict(status="AUDITING", scenario=scenario), durable=False)
        proofs[scenario] = restore_job.audit_scenario(pub, group, period, order, output)
    require(inventory == _inventory(pub, output, period), "P inputs changed during audit")
    result = {**identity, "scenarios": proofs}
    if receipt.exists():
        require(result == runner.read_json(receipt), "existing P admission differs")
    else:
        runner.write_json(receipt, result)
    runner.write_json(seal, {"sha256": runner.sha256(receipt)})
    runner.write_json(status_path, dict(status="VERIFIED_PERIOD", period=period))
    return result
