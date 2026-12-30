"""Offline safety and round-trip tests for retired feature tables."""

import hashlib
import json
from pathlib import Path

import pytest

from scripts import mr_feature_archive as archive


@pytest.fixture
def table(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[str, list[Path]]:
    monkeypatch.setattr(archive, "ROOT", tmp_path)
    monkeypatch.setattr(archive, "GIB", 1024)
    a, b = (tmp_path / d / "features.bin" for d in ("cache-a", "cache-b"))
    for path in (a, b):
        path.parent.mkdir()
    a.write_bytes(bytes(128 * 1024) + b"end")
    b.hardlink_to(a)
    return archive.sha(a), [a, b]


def test_pinned_inventory(table: tuple[str, list[Path]], monkeypatch: pytest.MonkeyPatch) -> None:
    expected, paths = table
    pin = hashlib.sha256()
    for path in paths:
        plan, receipt = (path.parent / name for name in ("plan.json", "receipt.json"))
        plan.write_text("{}")
        receipt.write_text(json.dumps({"parts": [{"path": str(path), "sha256": expected}]}))
        seal = path.parent / "cache.json"
        seal.write_text(
            json.dumps(
                {
                    "sizes": [path.stat().st_size],
                    "plan_sha256": archive.sha(plan),
                    "receipt_sha256": archive.sha(receipt),
                }
            )
        )
        pin.update(path.parent.name.encode())
        pin.update(seal.read_bytes())
    monkeypatch.setattr(archive, "RETIREMENT", pin.hexdigest())
    monkeypatch.setattr(archive, "RETIRED", tuple(p.parent.name for p in paths))
    (paths[0].parent.parent / "future-cache").mkdir()
    assert archive.inventory() == {expected: paths}
    (paths[0].parent / "receipt.json").write_text("{}")
    with pytest.raises(ValueError, match="metadata changed"):
        archive.inventory()
    (paths[0].parent / "cache.json").write_text("{}")
    with pytest.raises(ValueError, match="retirement set changed"):
        archive.inventory()


def test_refuses_unsafe_inputs(table: tuple[str, list[Path]]) -> None:
    _, (a, b) = table
    link = a.parent / "external"
    link.hardlink_to(a)
    with pytest.raises(ValueError, match="external hard link"):
        archive.process(table, "compress")
    link.unlink()
    b.unlink()
    b.symlink_to(a)
    with pytest.raises(ValueError, match="linked path"):
        archive.process(table, "compress")
    b.unlink()
    b.hardlink_to(a)
    a.write_bytes(b"drift")
    with pytest.raises(ValueError, match="source mismatch"):
        archive.process(table, "compress")
    assert b.read_bytes() == b"drift"


@pytest.mark.skipif(not Path("/proc/self/fd").exists(), reason="requires Linux procfs")
def test_busy_file(table: tuple[str, list[Path]], monkeypatch: pytest.MonkeyPatch) -> None:
    _, (a, b) = table
    # Only scan ourselves. CI users may lack permission to read another user's maps.
    monkeypatch.setattr(Path, "glob", lambda *_: iter([Path("/proc/self")]))
    with b.open("rb"), pytest.raises(ValueError, match="active file"):
        archive.process(table, "compress")
    assert a.samefile(b)


@pytest.mark.skipif(not Path(archive.ZSTD).is_file(), reason="requires zstd")
def test_lossless_round_trip_and_corruption(
    table: tuple[str, list[Path]], monkeypatch: pytest.MonkeyPatch
) -> None:
    expected, (a, b) = table
    monkeypatch.setattr(archive, "idle", lambda _: None)
    archive.process(table, "compress")
    archive.process(table, "verify")
    assert not a.exists() and not b.exists()
    z = a.with_suffix(".bin.zst")
    assert z.samefile(b.with_suffix(".bin.zst"))
    archive.process(table, "restore")
    assert a.samefile(b) and archive.sha(a) == expected
    z.chmod(0o600)
    z.write_bytes(b"truncated")
    with pytest.raises(ValueError, match="archive mismatch"):
        archive.process(table, "compress")
    assert a.samefile(b) and archive.sha(a) == expected
