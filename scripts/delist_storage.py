"""Lossless, packet-at-a-time storage for the offline delisting study."""

from __future__ import annotations

import fcntl
import hashlib
import os
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

from scripts import research_sweep as run
from scripts.research_accounting_output import require

FINANCIAL = ("series.bin", "configurations.bin")
CHECKPOINTS = ("checkpoint.latest.json", "checkpoint.previous.json")
SCHEMA = "grid-delist-zstd-v1"
RESERVE = 32 * 2**30
Row = dict[str, Any]


@contextmanager
def _locked(folder: Path, *, writer: bool = False) -> Iterator[None]:
    # A directory lock also protects a reader starting before the first archive exists.
    require(not folder.is_symlink(), "linked packet")
    fd = os.open(folder / "engine", os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if writer else fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)


def _sync(folder: Path) -> None:
    fd = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _size(path: Path) -> int:
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_size > 0, f"invalid file {path}")
    return info.st_size


def _space(directory: Path, required: int) -> None:
    require(shutil.disk_usage(directory).free >= RESERVE + required, "insufficient disk headroom")


def _decode(archive: Path, info: Row, output: Path | None = None) -> None:
    """Limit expansion to the recorded length. Check the full decoded stream even on reads."""
    require(_size(archive) == info["packed_bytes"], f"archive length mismatch {archive}")
    digest = hashlib.sha256()
    remaining = info["bytes"]
    with subprocess.Popen(["zstd", "-qdc", "--", archive], stdout=subprocess.PIPE) as proc:
        assert proc.stdout is not None
        with proc.stdout, (output or Path(os.devnull)).open("xb" if output else "wb") as dest:
            while block := proc.stdout.read(1024 * 1024):
                remaining -= len(block)
                require(remaining >= 0, "oversize archive")
                digest.update(block)
                if output:
                    dest.write(block)
        require(
            proc.wait() == 0 and remaining == 0 and digest.hexdigest() == info["sha256"],
            f"zstd verification failed {archive}",
        )


def _archive(folder: Path, expected: dict[str, str]) -> tuple[Row, Row]:
    packed = folder / "packed"
    require(not packed.is_symlink(), "linked archive")
    _size(packed / "manifest.json")
    manifest = run.read_json(packed / "manifest.json")
    files: Row = manifest["files"]
    require(
        manifest["schema"] == SCHEMA
        and manifest["packet"] == folder.name
        and set(FINANCIAL) <= files.keys() <= set(FINANCIAL + CHECKPOINTS)
        and set(expected) == set(FINANCIAL),
        "invalid packet archive",
    )
    for name, digest in expected.items():
        require(files[name]["sha256"] == digest, f"wrong packet fingerprint {folder.name}")
    saved = manifest.get("temporary_checkpoints", {})
    require(
        isinstance(saved, dict) and saved.keys() <= set(CHECKPOINTS) - files.keys(),
        "invalid temporary checkpoint names",
    )
    return files, saved


def _manifest(folder: Path, expected: dict[str, str]) -> Row:
    """Financial file lookup for existing archive readers."""
    return _archive(folder, expected)[0]


class PackingPool(ThreadPoolExecutor):
    """Share one compressor budget across all packets, including concurrent audits."""

    def __init__(self, workers: int, *, minute: bool = False) -> None:
        require(1 <= workers <= 8, "invalid archive concurrency")
        # Native Zstd workers share one window and input stream. Running a
        # second such stream could exceed the 8 GiB study allocation.
        require(not minute or workers == 1, "multiple native compression pools")
        self.minute = minute
        super().__init__(max_workers=workers, thread_name_prefix="pack")
        self._space_changed = threading.Condition()
        self._reserved = 0

    @contextmanager
    def reserve(self, folder: Path, needed: int) -> Iterator[None]:
        # Keep the existing disk floor for all outstanding stages together. A
        # later packet may fit once a writer commits and removes its raw files.
        with self._space_changed:
            while shutil.disk_usage(folder).free < RESERVE + self._reserved + needed:
                require(self._reserved > 0, "insufficient disk headroom")
                self._space_changed.wait()
            self._reserved += needed
        try:
            yield
        finally:
            with self._space_changed:
                self._reserved -= needed
                self._space_changed.notify_all()


def _compress(
    source: Path, stage: Path, expected: dict[str, str], *, parallel: bool = False
) -> Row:
    digest = expected[source.name] if source.name in FINANCIAL else run.sha256(source)
    out = stage / (source.name + ".zst")
    size = _size(source)
    flags = ["--single-thread"]
    if parallel and size >= 32 * 2**20:
        # The default ultra window leaves even a 64 MiB input on one
        # worker regardless of -T. Fit a 16 MiB job and an 8 MiB window
        # per lane within the existing budget, keeping checksummed level 22.
        lanes = min(32, len(os.sched_getaffinity(0)), (size + (16 << 20) - 1) // (16 << 20))
        flags = [f"-T{lanes}", "-B16M", "--zstd=wlog=23,ovlog=5"]
    began = time.monotonic()
    with out.open("xb") as stream:
        subprocess.run(
            ["zstd", "--ultra", "-22", "--check", *flags, "-qc", "--", source],
            stdout=stream,
            check=True,
        )
        os.fsync(stream.fileno())
    encoded = time.monotonic()
    info = dict(sha256=digest, bytes=size, packed_bytes=_size(out))
    _decode(out, info)
    if parallel:
        print(
            f"Zstd {source.parent.parent.name} {source.name} {flags[0]} "
            f"{size} -> {info['packed_bytes']} encode={encoded - began:.2f}s "
            f"verify={time.monotonic() - encoded:.2f}s",
            flush=True,
        )
    return info


def _write_archive(
    folder: Path,
    expected: dict[str, str],
    paths: list[Path],
    pool: PackingPool,
    temporary: Row,
) -> None:
    with tempfile.TemporaryDirectory(dir=folder, prefix=".packing-") as tmp:
        stage = Path(tmp)
        tasks: dict[str, Future[Row]] = {}
        try:
            for source in paths:
                if pool.minute:
                    tasks[source.name] = pool.submit(
                        _compress, source, stage, expected, parallel=True
                    )
                else:
                    tasks[source.name] = pool.submit(_compress, source, stage, expected)
            files = {name: task.result() for name, task in tasks.items()}
        finally:
            # On failure all sibling writers must be reaped before removing the stage.
            wait(tasks.values())
        manifest = dict(schema=SCHEMA, packet=folder.name, files=files)
        if temporary:
            manifest["temporary_checkpoints"] = temporary
        run.write_json(stage / "manifest.json", manifest)
        _sync(stage)
        stage.rename(folder / "packed")
        _sync(folder)


def _temporary(folder: Path, saved: Row) -> Row:
    """Return only intact, manifest-bound recovery files that have not been retired."""
    result = {}
    for name, info in saved.items():
        path = folder / "engine" / name
        if path.exists() or path.is_symlink():
            require(
                _size(path) == info["bytes"] and run.sha256(path) == info["sha256"],
                "changed temporary checkpoint",
            )
            result[name] = info
    return result


def pack_packet(folder: Path, expected: dict[str, str], *, pool: PackingPool | None = None) -> Row:
    """Only called on admitted packets. A crash may leave both copies, never neither."""
    with _locked(folder, writer=True), ExitStack() as stack:
        packed = folder / "packed"
        engine = folder / "engine"
        created = not packed.exists()
        if created:
            require(not packed.is_symlink() and set(expected) == set(FINANCIAL), "invalid target")
            paths = [
                engine / k
                for k in FINANCIAL + CHECKPOINTS
                if k in FINANCIAL or (engine / k).exists() or (engine / k).is_symlink()
            ]
            if pool is None:
                pool = stack.enter_context(PackingPool(1))
            temporary: Row = {}
            if pool.minute:
                # These are working copies, retired immediately after the verified
                # report. Keep them in place, also across an interrupted publication.
                for path in paths:
                    if path.name in CHECKPOINTS:
                        temporary[path.name] = dict(bytes=_size(path), sha256=run.sha256(path))
                paths = [p for p in paths if p.name in FINANCIAL]
            # Originals are already reflected in free space. Only the staged
            # output is new. Allow 2% expansion plus 1 MiB of framing per file.
            needed = sum(n + n // 50 + 2**20 for n in map(_size, paths))
            stack.enter_context(pool.reserve(folder, needed))
            _write_archive(folder, expected, paths, pool, temporary)
        files, saved = _archive(folder, expected)
        if not created:
            _temporary(folder, saved)
        duplicates = []
        for name, info in files.items():
            path = engine / name
            if path.exists() or path.is_symlink():
                require(
                    _size(path) == info["bytes"] and run.sha256(path) == info["sha256"],
                    f"source changed {path}",
                )
                duplicates.append(path)
        if duplicates:
            if not created:
                # A previous writer may have stopped after the rename or during removal.
                for name, info in files.items():
                    _decode(packed / (name + ".zst"), info)
                _sync(folder)
            for path in duplicates:
                path.unlink()
            _sync(engine)
        return files


def check_packet(folder: Path, expected: dict[str, str]) -> None:
    """A second full financial check precedes the first irreversible checkpoint deletion."""
    with _locked(folder):
        files, saved = _archive(folder, expected)
        _temporary(folder, saved)
        for name, info in files.items():
            archive = folder / "packed" / (name + ".zst")
            if name in FINANCIAL or archive.exists() or archive.is_symlink():
                _decode(archive, info)


def compress_checkpoints(folder: Path, expected: dict[str, str]) -> None:
    """Move a verified minute packet's recovery files into its lossless archive."""
    check_packet(folder, expected)
    packed = folder / "packed"
    with _locked(folder, writer=True):
        files, saved = _archive(folder, expected)
        if saved:
            require(_temporary(folder, saved) == saved, "missing working checkpoint")
            _space(folder, sum(v["bytes"] * 102 // 100 + 2**20 for v in saved.values()))
            with tempfile.TemporaryDirectory(dir=folder, prefix=".recovery-") as tmp:
                for name, info in saved.items():
                    target = packed / (name + ".zst")
                    if target.exists() or target.is_symlink():
                        # Previous attempt stopped between linking and publishing.
                        compressed = dict(info, packed_bytes=_size(target))
                    else:
                        source = folder / "engine" / name
                        compressed = _compress(source, Path(tmp), expected, parallel=True)
                        require(
                            all(compressed[k] == info[k] for k in ("bytes", "sha256")),
                            "changed working checkpoint",
                        )
                        os.link(Path(tmp) / target.name, target)
                    _decode(target, compressed)
                    files[name] = compressed
                _sync(packed)
                run.write_json(
                    packed / "manifest.json", dict(schema=SCHEMA, packet=folder.name, files=files)
                )
                _sync(packed)
    # Reuse normal recovery. It compares all originals and decodes the entire
    # committed archive again before removing any now-redundant working copies.
    pack_packet(folder, expected)


def check_packets(packets: dict[Path, dict[str, str]], *, workers: int) -> None:
    """Join every verifier before the caller can retire any checkpoints."""
    require(1 <= workers <= 8, "invalid verification concurrency")
    with ThreadPoolExecutor(max_workers=workers) as checks:
        list(checks.map(check_packet, packets.keys(), packets.values()))


def remove_checkpoints(folder: Path, expected: dict[str, str]) -> None:
    """Retire only manifest-bound recovery files after whole-study verification."""
    with _locked(folder, writer=True):
        files, saved = _archive(folder, expected)
        temporary = _temporary(folder, saved)
        for name in CHECKPOINTS:
            path = folder / "packed" / (name + ".zst")
            if name in files and (path.exists() or path.is_symlink()):
                require(_size(path) == files[name]["packed_bytes"], "changed checkpoint")
                path.unlink()
        _sync(folder / "packed")
        for name in temporary:
            (folder / "engine" / name).unlink()
        if temporary:
            _sync(folder / "engine")


def _extract(folder: Path, target: Path, *, checkpoints: bool, series: bool = True) -> None:
    receipt = run.read_json(folder / "verified.json")
    engine = folder / "engine"
    require(run.sha256(engine / "summary.json") == receipt["summary_sha256"], "summary changed")
    summary = run.read_json(engine / "summary.json")
    expected = {
        summary[k]["file"]: summary[k]["sha256"]
        for k in ("portfolio_phases_v1", "binary_configurations")
    }
    files, saved = _archive(folder, expected)
    names = [
        k
        for k in files
        if (k in FINANCIAL and (series or k != "series.bin"))
        or (checkpoints and (folder / "packed" / (k + ".zst")).exists())
    ]
    working = _temporary(folder, saved) if checkpoints else {}
    _space(
        target.parent,
        sum(files[k]["bytes"] for k in names)
        + sum(v["bytes"] for v in working.values())
        + 32 * 2**20,
    )
    target.mkdir(mode=0o700)
    (target / "engine").mkdir()
    for name in ("plan.json", "verified.json", "engine/plan.json", "engine/summary.json"):
        _size(folder / name)
        shutil.copyfile(folder / name, target / name)
    for name in names:
        _decode(folder / "packed" / (name + ".zst"), files[name], target / "engine" / name)
    for name, info in working.items():
        dest = target / "engine" / name
        shutil.copyfile(folder / "engine" / name, dest)
        require(run.sha256(dest) == info["sha256"], "checkpoint export mismatch")


@contextmanager
def packet_files(
    folder: Path, *, series: bool = True, scratch: Path | None = None
) -> Iterator[Path]:
    """Provide the original packet layout for ledger verification or a chart builder."""
    with _locked(folder):
        if not (folder / "packed").exists():
            yield folder
            return
        # The existing audit resolves gate59.json and rank-checks two levels above the packet.
        with tempfile.TemporaryDirectory(
            dir=scratch or folder.parent.parent, prefix=".read-"
        ) as tmp:
            restored = Path(tmp) / folder.name
            _extract(folder, restored, checkpoints=False, series=series)
            yield restored


def export_packet(folder: Path, destination: Path) -> None:
    """Explicitly materialize one packet in a new local directory, never all packets."""
    with _locked(folder), tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        require(not destination.exists() and not destination.is_symlink(), "destination exists")
        target = Path(tmp) / folder.name
        _extract(folder, target, checkpoints=True)
        target.rename(destination)
