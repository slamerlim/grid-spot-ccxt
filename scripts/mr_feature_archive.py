"""Archive or restore the eight retired selection-feature caches, by receipt.

Run python3 -m scripts.mr_feature_archive status|compress|verify|restore.
The command never searches for new caches to retire. Compression is staged in
tmpfs. Restore keeps the verified archives, so the operation can be repeated.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from typing import IO

ROOT = Path("/opt/grid-runs/shared-research-inputs/selection-features-v1")
# Keep a fixed allowlist so later cache additions cannot enter a retirement or
# prevent a restore. RETIREMENT binds these names and the original cache seals.
RETIRED = (
    "22dd4caf5eb5b2dad6207e2274d15afca5359f791c167bbc2ca9a3856fb24dd1",
    "29f3e904d9ff6637f9b2dd2e2e097bb9269daf1aa386826fd7051d622ea93e37",
    "57c74b9af94cca41f1b1f61e06f345d021e0ba074f276ebecd4e1c45f09dda5d",
    "5818592b2e8e962dc91119072772f7813971bf8f93c5fe7ff6f2e0645036b2d2",
    "721796e133a9b392a6e52627b924c26ba89abe15707f75cf7b48ac072faf1463",
    "7a5f8165faf035c0092f262967dbcac865eaba7a9b21516976684ce4604b1df7",
    "8d1127b5ba947d435f449ab3b41ab1b549f5d4730ba18a0423b33480d9f18afe",
    "bbd5a9ac55b5a8493fd9606d445dd642155d500ed3d7797e14b2d76cc8d4a1b4",
)
RETIREMENT = "d566ce734271a99cdb4fa6458a34b33c7c28c1c20dd88792bd77dd1ce6f7ff63"
ZSTD = "/usr/bin/zstd"
GIB = 1 << 30


def check(ok: bool, reason: str) -> None:
    if not ok:
        raise ValueError(reason)


def digest(stream: IO[bytes]) -> str:
    value = hashlib.sha256()
    while chunk := stream.read(4 << 20):
        value.update(chunk)
    return value.hexdigest()


def sha(path: Path) -> str:
    with path.open("rb") as stream:
        return digest(stream)


def inventory() -> dict[str, list[Path]]:
    groups: dict[str, list[Path]] = {}
    directories = [ROOT / name for name in RETIRED]
    pin = hashlib.sha256()
    for folder in directories:
        check(folder.is_dir() and not folder.is_symlink(), "unexpected feature directory")
        pin.update(folder.name.encode())
        pin.update((folder / "cache.json").read_bytes())
    check(pin.hexdigest() == RETIREMENT, "retirement set changed")
    for folder in directories:
        meta = json.loads((folder / "cache.json").read_bytes())
        for name in ("plan", "receipt"):
            check(sha(folder / f"{name}.json") == meta[name + "_sha256"], "metadata changed")
        receipt = json.loads((folder / "receipt.json").read_bytes())
        for i, part in enumerate(receipt["parts"]):
            path = folder / ("features.bin" if not i else f"features.bin.part-{i}")
            check(part["path"] == str(path), "misdirected cache receipt")
            if path.exists():
                check(path.stat().st_size == meta["sizes"][i], "wrong source length")
            groups.setdefault(part["sha256"], []).append(path)
    return groups


def identity(paths: list[Path]) -> tuple[int, int, int, int] | None:
    """Only links wholly contained in a single receipt-hash group are safe."""
    present = []
    for path in paths:
        check(not path.is_symlink(), f"linked path {path}")
        if path.exists():
            info = path.lstat()
            check(stat.S_ISREG(info.st_mode), f"non-file {path}")
            present.append(info)
    if not present:
        return None
    x = present[0]
    check(all(os.path.samestat(x, s) for s in present), "unexpected inode split")
    check(x.st_nlink == len(present), "external hard link")
    return x.st_dev, x.st_ino, x.st_size, x.st_ctime_ns


def idle(paths: list[Path]) -> None:
    """Catch readers with open descriptors or memory mappings, even without fds."""
    targets = {str(p) for p in paths}
    for proc in Path("/proc").glob("[0-9]*"):
        with suppress(FileNotFoundError, ProcessLookupError):
            for fd in (proc / "fd").iterdir():
                with suppress(FileNotFoundError, ProcessLookupError):
                    check(os.readlink(fd) not in targets, f"active file in {proc}")
            with (proc / "maps").open(errors="replace") as f:
                check(not any(row.rstrip().split()[-1] in targets for row in f), f"mmap in {proc}")


def verify_archive(path: Path, expected: str) -> None:
    cmd = [ZSTD, "-dqc", str(path)]
    with subprocess.Popen(cmd, stdout=subprocess.PIPE) as proc:
        assert proc.stdout is not None
        got = digest(proc.stdout)
        check(proc.wait() == 0 and got == expected, f"archive mismatch {path}")


def sync(folder: Path) -> None:
    fd = os.open(folder, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish(source: Path, targets: list[Path], mode: int) -> None:
    with source.open("rb") as stream:
        os.fchmod(stream.fileno(), mode)
        os.fsync(stream.fileno())
    for dest in targets:
        os.link(source, dest)
        sync(dest.parent)


def process(item: tuple[str, list[Path]], action: str) -> None:
    expected, paths = item
    archives = [p.with_name(p.name + ".zst") for p in paths]
    raw, packed = identity(paths), identity(archives)
    check(bool(raw or packed), "missing both raw and compressed data")
    label = paths[0].parent.name[:6] + "/" + paths[0].name
    if action == "status":
        print(label, "links", len(paths), "raw", bool(raw), "zstd", bool(packed))
        return
    source = next((p for p in paths if p.exists()), None)
    archive = next((p for p in archives if p.exists()), None)
    if source:
        check(sha(source) == expected, f"source mismatch {source}")
    if action == "compress" and source and not archive:
        idle(paths)
        with tempfile.TemporaryFile(dir="/dev/shm") as ram:
            subprocess.run([ZSTD, "-q", "-14", "-T7", "-c", str(source)], stdout=ram, check=True)
            check(shutil.disk_usage(ROOT).free > 32 * GIB + 4 * ram.tell(), "disk reserve")
            ram.seek(0)
            with tempfile.NamedTemporaryFile(dir=paths[0].parent) as disk:
                shutil.copyfileobj(ram, disk, 4 << 20)
                disk.flush()
                publish(Path(disk.name), archives, 0o400)
        archive = archives[0]
    if archive:
        packed = identity(archives)
        verify_archive(archive, expected)
        check(identity(archives) == packed, "archive changed")
    if action == "verify":
        check(all(a.exists() for a in archives), f"incomplete archive {label}")
    elif action == "compress" and source:
        check(archive is not None and all(a.exists() for a in archives), "incomplete archive")
        idle(paths)
        check(identity(paths) == raw, "original changed")
        check(identity(archives) == packed, "archive changed")
        for path in paths:
            if path.exists():
                path.unlink()
                sync(path.parent)
    elif action == "restore" and archive:
        if source:
            for p in paths:
                if not p.exists():
                    os.link(source, p)
                    sync(p.parent)
        else:
            check(shutil.disk_usage(ROOT).free > 36 * GIB, "restore needs 4 GiB above reserve")
            with tempfile.NamedTemporaryFile(dir=paths[0].parent) as disk:
                subprocess.run([ZSTD, "-dqc", "--sparse", str(archive)], stdout=disk, check=True)
                check(sha(Path(disk.name)) == expected, "restored bytes differ")
                publish(Path(disk.name), paths, 0o600)
    print(action, label, "OK", expected, flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["status", "compress", "verify", "restore"])
    parser.add_argument("--cache", help="unique leading characters of a cache directory")
    args = parser.parse_args()
    check(ROOT.resolve() == ROOT, "redirected cache root")
    fd = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        groups = inventory()
        if args.cache:
            chosen = [ROOT / name for name in RETIRED if name.startswith(args.cache)]
            check(len(chosen) == 1, "unknown or ambiguous cache")
            groups = {k: v for k, v in groups.items() if any(p.parent == chosen[0] for p in v)}
        if args.action == "compress":
            check(shutil.disk_usage("/dev/shm").free > 18 * GIB, "insufficient tmpfs")
            for group in groups.values():
                identity(group)
            idle([p for paths in groups.values() for p in paths])
        workers = 1 if args.action == "restore" else 4
        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(lambda item: process(item, args.action), groups.items()))
    finally:
        os.close(fd)


if __name__ == "__main__":
    main()
