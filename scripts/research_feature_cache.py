"""Local immutable aliases for verified selection-features v2 outputs.

Import only after verifying the raw source manifest and the producing binary.
Hold the existing heavy-job lock while linking, before launching any reader.
Hardlinks change ctime, which the C++ reader checks during replay.
"""

from __future__ import annotations

import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.module1_selection.audit import RECORD
from scripts.research_accounting_output import require
from scripts.research_sweep_matrix import _digest
from scripts.results_accounting import verified
from scripts.token_units import _features, _traded

Row = dict[str, Any]
_PROTECTED = ("/opt/datasets", "/opt/module1_n", "/opt/module_1_multi")


def cache_key(plan: Row, producer_sha256: str) -> str:
    """Keep every input, including non-traded topology sources and event calendars."""
    require(bool(re.fullmatch("[0-9a-f]{64}", producer_sha256)), "bad producer hash")
    require(bool(_traded(plan)), "empty feature trading universe")
    semantic = {k: v for k, v in plan.items() if k != "output_file"}
    return _digest(dict(plan_sha256=_digest(semantic), producer_sha256=producer_sha256))


def _directory(path: Path) -> None:
    require(
        path.resolve() == path and not any(path.is_relative_to(p) for p in _PROTECTED),
        f"unsafe feature directory {path}",
    )


def _regular(path: Path) -> os.stat_result:
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_size > 0, f"bad feature file {path}")
    return info


def _sources(plan: Row) -> str:
    """Bind a preverified raw manifest to the versions present at installation."""
    versions = []
    for source in plan["sources"]:
        info = _regular(Path(source["path"]))
        require(info.st_size == source["records"] * RECORD.size, "raw input size changed")
        versions.append(
            (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        )
    return _digest(versions)


def _output(plan: Row, directory: Path) -> Path:
    path = Path(plan["output_file"])
    require(
        path.parent == directory and str(path) == plan["output_file"] and path.suffix == ".bin",
        "invalid feature output path",
    )
    return path


def _part(output: Path, index: int) -> Path:
    return Path(f"{output}.part-{index}") if index else output


def _read(path: Path, pin: str) -> Row:
    _regular(path)
    require(isinstance(pin, str), "missing JSON checksum")
    return run.read_json(verified(path, pin))


def _validate(directory: Path, plan: Row, receipt: Row) -> list[os.stat_result]:
    output = _output(plan, directory)
    replay = dict(
        plan,
        sources=_traded(plan),
        token_units_v1=plan.get("token_units_v1"),
        selection_review_minutes=plan.get("bar_minutes", 60),
    )
    parts = _features(replay, directory / "plan.json", directory / "receipt.json")["parts"]
    require(parts == receipt["parts"], "changed feature receipt")
    versions = []
    for i, part in enumerate(parts):
        path = _part(output, i)
        require(part["path"] == str(path), "unexpected feature part path or order")
        versions.append(_regular(path))
        verified(path, part["sha256"])
    require(sum(v.st_size for v in versions) == receipt["bytes"], "feature byte count mismatch")
    return versions


def _load(entry: Path, producer: str) -> tuple[Row, str, list[os.stat_result]]:
    _directory(entry)
    info = entry.lstat()
    require(
        entry.is_dir() and info.st_uid == os.geteuid() and not info.st_mode & 0o022,
        "untrusted feature entry",
    )
    _regular(entry / "cache.json")
    seal = run.read_json(entry / "cache.json")
    plan = _read(entry / "plan.json", seal["plan_sha256"])
    require(
        producer == seal["producer_sha256"] and entry.name == cache_key(plan, producer),
        "wrong feature identity",
    )
    require(_sources(plan) == seal["sources"], "raw inputs changed, refresh the source manifest")
    receipt = _read(entry / "receipt.json", seal["receipt_sha256"])
    versions = _validate(entry, plan, receipt)
    require(seal["sizes"] == [v.st_size for v in versions], "changed feature part sizes")
    return receipt, seal["sources"], versions


def _install(
    directory: Path,
    plan: Row,
    receipt: Row,
    sources: str,
    versions: list[os.stat_result],
    producer: str | None = None,
) -> None:
    output = _output(plan, directory)
    directory.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory.parent) as tmp:
        stage = Path(tmp) / "bundle"
        stage.mkdir(mode=0o700)
        parts = []
        for i, part in enumerate(receipt["parts"]):
            source = Path(part["path"])
            destination = _part(output, i)
            alias = stage / destination.name
            before = versions[i]
            require(
                _regular(source).st_ctime_ns == before.st_ctime_ns, "feature changed after hash"
            )
            os.link(source, alias, follow_symlinks=False)
            after = _regular(alias)
            require(
                os.path.samestat(before, after)
                and before.st_mtime_ns == after.st_mtime_ns
                and before.st_size == after.st_size,
                "feature changed while linking",
            )
            parts.append(dict(part, path=str(destination)))
        run.write_json(stage / "plan.json", plan)
        run.write_json(stage / "receipt.json", dict(receipt, parts=parts))
        if producer is not None:
            run.write_json(
                stage / "cache.json",
                dict(
                    producer_sha256=producer,
                    sizes=[v.st_size for v in versions],
                    plan_sha256=run.sha256(stage / "plan.json"),
                    receipt_sha256=run.sha256(stage / "receipt.json"),
                    sources=sources,
                ),
            )
        require(_sources(plan) == sources, "raw inputs changed, refresh the source manifest")
        stage.rename(directory)
        fd = os.open(directory.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def import_features(
    cache_root: Path,
    directory: Path,
    producer_sha256: str,
    *,
    plan_sha256: str,
    receipt_sha256: str,
) -> Path:
    """Pin the original JSON bytes. Never replace an existing cache entry."""
    _directory(directory)
    plan = _read(directory / "plan.json", plan_sha256)
    receipt = _read(directory / "receipt.json", receipt_sha256)
    entry = cache_root / cache_key(plan, producer_sha256)
    _directory(entry)
    sources = _sources(plan)
    versions = _validate(directory, plan, receipt)
    if entry.exists():
        old, stamp, _ = _load(entry, producer_sha256)
        require(
            stamp == sources
            and [p["sha256"] for p in old["parts"]] == [p["sha256"] for p in receipt["parts"]],
            "conflicting cache entry",
        )
    else:
        _install(
            entry,
            dict(plan, output_file=str(entry / "features.bin")),
            receipt,
            sources,
            versions,
            producer_sha256,
        )
    return entry


def restore_features(cache_root: Path, directory: Path, plan: Row, producer_sha256: str) -> bool:
    """Restore a verified hit atomically. A different spec or producer is a miss."""
    _directory(directory)
    _output(plan, directory)
    if directory.exists() and any(directory.iterdir()):
        raise FileExistsError(directory)
    entry = cache_root / cache_key(plan, producer_sha256)
    _directory(entry)
    if not entry.exists():
        return False
    receipt, stamp, versions = _load(entry, producer_sha256)
    _install(directory, plan, receipt, stamp, versions)
    return True
