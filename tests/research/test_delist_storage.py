"""Closed audit gates, crash boundaries and packet-level byte identity."""

import hashlib
import json
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import compact_delist as workflow
from scripts import delist_storage as store
from scripts.research_sweep import sha256

pytestmark = pytest.mark.skipif(not shutil.which("zstd"), reason="requires the zstd CLI")


def packet(root: Path, key: str) -> tuple[Path, dict[str, str]]:
    folder = root / "runs" / key
    engine = folder / "engine"
    engine.mkdir(parents=True)
    for name in store.FINANCIAL + store.CHECKPOINTS:
        (engine / name).write_bytes((key + "/" + name).encode() * 400)
    hashes = {k: sha256(engine / k) for k in store.FINANCIAL}
    summary = dict(
        portfolio_phases_v1=dict(file="series.bin", sha256=hashes["series.bin"]),
        binary_configurations=dict(file="configurations.bin", sha256=hashes["configurations.bin"]),
    )
    (engine / "summary.json").write_text(json.dumps(summary))
    (folder / "verified.json").write_text(
        json.dumps(dict(summary_sha256=sha256(engine / "summary.json")))
    )
    (engine / "plan.json").write_bytes(b"{}")
    (folder / "plan.json").write_bytes(b"{}")
    return folder, hashes


@pytest.fixture(autouse=True)
def reserve_for_test(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "RESERVE", 0)


def test_reader_restores_only_requested_packet(tmp_path: Path) -> None:
    a, sha = packet(tmp_path, "a")
    b, other = packet(tmp_path, "b")
    with store.packet_files(a) as view:
        assert view == a
    info = store.pack_packet(a, sha)
    store.pack_packet(b, other)
    assert store.pack_packet(a, sha) == info
    with store.packet_files(a, series=False) as view:
        assert sha256(view / "engine/configurations.bin") == sha["configurations.bin"]
        assert not (view / "engine/series.bin").exists()
    assert not (a / "engine/series.bin").exists()
    with pytest.raises(RuntimeError, match="consumer"), store.packet_files(a) as view:
        assert view.name == a.name and view.parent.parent == tmp_path
        assert not (view.parent / "b").exists()
        for k in store.FINANCIAL:
            assert sha256(view / "engine" / k) == sha[k]
        assert not (view / "engine/checkpoint.latest.json").exists()
        raise RuntimeError("consumer error")
    assert not view.exists()
    dest = tmp_path / "out"
    store.export_packet(a, dest)
    for k, d in info.items():
        assert sha256(dest / "engine" / k) == d["sha256"]
    with pytest.raises(ValueError, match="exists"):
        store.export_packet(b, dest)


@pytest.mark.parametrize("fault", ["corrupt", "wrong_digest", "no_space", "symlink"])
def test_preserve_all_originals_on_failure(
    tmp_path: Path, fault: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, sha = packet(tmp_path, "a")
    if fault == "corrupt":
        monkeypatch.setattr(
            store, "_decode", lambda *args: (_ for _ in ()).throw(ValueError("bad content"))
        )
    elif fault == "wrong_digest":
        sha["series.bin"] = hashlib.sha256(b"wrong").hexdigest()
    elif fault == "no_space":
        monkeypatch.setattr(store, "RESERVE", 2**62)
    else:
        location = a / "engine/checkpoint.latest.json"
        location.rename(tmp_path / "elsewhere")
        location.symlink_to(tmp_path / "elsewhere")
    before = {f: f.read_bytes() for f in (a / "engine").iterdir()}
    with pytest.raises(ValueError):
        store.pack_packet(a, sha)
    assert not (a / "packed").exists()
    assert before == {f: f.read_bytes() for f in (a / "engine").iterdir()}


def test_crash_after_commit_recovers_before_pruning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, sha = packet(tmp_path, "a")
    with monkeypatch.context() as ctx:

        def crash(path: Path) -> None:
            if path == a:
                raise OSError("lost power")

        ctx.setattr(store, "_sync", crash)
        with pytest.raises(OSError, match="power"):
            store.pack_packet(a, sha)
    source = a / "engine/series.bin"
    assert source.is_file()
    packed = a / "packed/series.bin.zst"
    data = packed.read_bytes()
    packed.write_bytes(data[:-1])
    with pytest.raises(ValueError, match="length"):
        store.pack_packet(a, sha)
    assert source.is_file()
    packed.write_bytes(data)
    store.pack_packet(a, sha)
    assert not source.exists()
    store.check_packet(a, sha)


def test_final_cleanup_requires_every_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, one = packet(tmp_path, "a")
    b, two = packet(tmp_path, "b")
    idle, _ = packet(tmp_path, "idle")
    monkeypatch.setattr(workflow, "eligible", lambda root, final: {"a": one, "b": two})
    workflow.compact(tmp_path, final=False)
    assert (idle / "engine/checkpoint.latest.json").is_file()
    checkpoints = [p / "packed" / (k + ".zst") for p in (a, b) for k in store.CHECKPOINTS]
    assert all(f.exists() for f in checkpoints)
    damaged = b / "packed/configurations.bin.zst"
    data = damaged.read_bytes()
    damaged.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
    with pytest.raises(ValueError):
        workflow.compact(tmp_path, final=True)
    assert all(f.exists() for f in checkpoints)
    damaged.write_bytes(data)
    workflow.compact(tmp_path, final=True)
    workflow.compact(tmp_path, final=True)
    assert not any(f.exists() for f in checkpoints)
    assert (idle / "engine/checkpoint.latest.json").is_file()
    with store.packet_files(a) as view:
        assert sha256(view / "engine/series.bin") == one["series.bin"]


def test_one_bounded_pool_across_packets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    items = dict(packet(tmp_path, key) for key in ("annual", "continuous"))
    start = threading.Barrier(2, timeout=5)
    participants = set()
    lock = threading.Lock()
    compress = store._compress

    def record(source: Path, stage: Path, expected: dict[str, str]) -> store.Row:
        with lock:
            participants.add(threading.get_ident())
        start.wait()
        return compress(source, stage, expected)

    monkeypatch.setattr(store, "_compress", record)
    with store.PackingPool(2) as pool, ThreadPoolExecutor(2) as callers:
        jobs = [callers.submit(store.pack_packet, p, h, pool=pool) for p, h in items.items()]
        for job in jobs:
            assert set(job.result()) == set(store.FINANCIAL + store.CHECKPOINTS)
    assert len(participants) == 2
    store.check_packets(items, workers=2)
    broken = tmp_path / "runs/annual/packed/series.bin.zst"
    broken.write_bytes(b"broken")
    with pytest.raises(ValueError):
        store.check_packets(items, workers=2)
    assert all((p / "packed" / (k + ".zst")).is_file() for p in items for k in store.CHECKPOINTS)
    with pytest.raises(ValueError):
        store.PackingPool(9)


def test_archive_disk_reservations_wait_and_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checked = threading.Event()

    def disk_usage(path: Path) -> SimpleNamespace:
        checked.set()
        return SimpleNamespace(free=150)

    monkeypatch.setattr(shutil, "disk_usage", disk_usage)
    with store.PackingPool(2) as pool, ThreadPoolExecutor(1) as callers:

        def reserve() -> None:
            with pool.reserve(tmp_path, 100):
                pass

        with pool.reserve(tmp_path, 100):
            checked.clear()
            waiting = callers.submit(reserve)
            assert checked.wait(5) and not waiting.done()
        waiting.result(timeout=5)
        with pytest.raises(ValueError, match="headroom"), pool.reserve(tmp_path, 151):
            pytest.fail("overcommitted disk")


def test_parallel_failure_joins_other_writers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, expected = packet(tmp_path, "broken")
    started = threading.Barrier(2, timeout=5)
    completed = threading.Event()
    compress = store._compress

    def fault(source: Path, stage: Path, hashes: dict[str, str]) -> store.Row:
        if source.name in store.FINANCIAL:
            started.wait()
        if source.name == "series.bin":
            raise ValueError("failed archive")
        result = compress(source, stage, hashes)
        if source.name == "configurations.bin":
            completed.set()
        return result

    monkeypatch.setattr(store, "_compress", fault)
    with store.PackingPool(2) as pool:
        with pytest.raises(ValueError, match="failed archive"):
            store.pack_packet(folder, expected, pool=pool)
        assert completed.is_set()
        assert not list(folder.glob(".packing-*")) and not (folder / "packed").exists()
        assert all((folder / "engine" / k).exists() for k in store.FINANCIAL + store.CHECKPOINTS)


def test_minute_pack_preserves_recovery_and_exact_financial_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, hashes = packet(tmp_path, "minute")
    engine = folder / "engine"
    checkpoints = {name: sha256(engine / name) for name in store.CHECKPOINTS}
    # Exercise a native multi-job frame even when the runner has a single CPU.
    series = engine / "series.bin"
    with series.open("ab") as stream:
        stream.truncate(32 << 20)
    hashes[series.name] = sha256(series)
    summary = json.loads((engine / "summary.json").read_text())
    summary["portfolio_phases_v1"]["sha256"] = hashes[series.name]
    (engine / "summary.json").write_text(json.dumps(summary))
    (folder / "verified.json").write_text(
        json.dumps(dict(summary_sha256=sha256(engine / "summary.json")))
    )
    monkeypatch.setattr(store.os, "sched_getaffinity", lambda pid: {0, 1, 2, 3})
    with pytest.raises(ValueError, match="multiple native"):
        store.PackingPool(2, minute=True)
    with store.PackingPool(1, minute=True) as pool:
        files = store.pack_packet(folder, hashes, pool=pool)
        assert store.pack_packet(folder, hashes, pool=pool) == files
    assert set(files) == set(store.FINANCIAL)
    assert set((folder / "packed").glob("checkpoint*")) == set()
    assert {name: sha256(engine / name) for name in store.CHECKPOINTS} == checkpoints
    scratch = tmp_path / "ram"
    scratch.mkdir()
    with store.packet_files(folder, scratch=scratch) as view:
        assert (
            view.is_relative_to(scratch)
            and sha256(view / "engine/series.bin") == hashes[series.name]
        )
    assert not list(scratch.iterdir())
    dest = tmp_path / "export"
    store.export_packet(folder, dest)
    for name, digest in (hashes | checkpoints).items():
        assert sha256(dest / "engine" / name) == digest
    store.check_packet(folder, hashes)
    store.remove_checkpoints(folder, hashes)
    store.remove_checkpoints(folder, hashes)
    store.check_packet(folder, hashes)
    assert not any((engine / name).exists() for name in checkpoints)
    store.export_packet(folder, tmp_path / "after")
    assert not list((tmp_path / "after/engine").glob("checkpoint*"))


@pytest.mark.parametrize("fault", ["digest", "symlink", "path", "overlap"])
def test_minute_retirement_rejects_changed_working_copy(tmp_path: Path, fault: str) -> None:
    folder, hashes = packet(tmp_path, "minute")
    with store.PackingPool(1, minute=True) as pool:
        store.pack_packet(folder, hashes, pool=pool)
    target = folder / "engine/checkpoint.previous.json"
    if fault == "digest":
        target.write_bytes(b"X" * target.stat().st_size)
    elif fault == "symlink":
        target.rename(tmp_path / "elsewhere")
        target.symlink_to(tmp_path / "elsewhere")
    else:
        manifest = folder / "packed/manifest.json"
        info = json.loads(manifest.read_text())
        extra = "../plan.json" if fault == "path" else "series.bin"
        info["temporary_checkpoints"][extra] = info["temporary_checkpoints"][target.name]
        manifest.write_text(json.dumps(info))
    for action in (store.check_packet, store.remove_checkpoints):
        with pytest.raises(ValueError):
            action(folder, hashes)
    assert (folder / "engine/checkpoint.latest.json").is_file()
    assert target.exists()


def test_minute_checkpoint_compression_survives_interrupted_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, hashes = packet(tmp_path, "verified")
    engine = folder / "engine"
    checks = {k: sha256(engine / k) for k in store.CHECKPOINTS}
    with store.PackingPool(1, minute=True) as pool:
        store.pack_packet(folder, hashes, pool=pool)
    old = (folder / "packed/manifest.json").read_bytes()

    def fail(*args: object) -> None:
        raise OSError("interrupted commit")

    with monkeypatch.context() as patch:
        patch.setattr(store.run, "write_json", fail)
        with pytest.raises(OSError, match="interrupted commit"):
            store.compress_checkpoints(folder, hashes)
    assert (folder / "packed/manifest.json").read_bytes() == old
    assert all(sha256(engine / k) == v for k, v in checks.items())
    store.compress_checkpoints(folder, hashes)
    store.compress_checkpoints(folder, hashes)
    assert not any((engine / k).exists() for k in checks)
    store.export_packet(folder, tmp_path / "restored")
    for name, digest in (hashes | checks).items():
        assert sha256(tmp_path / "restored/engine" / name) == digest
    store.check_packet(folder, hashes)
    store.remove_checkpoints(folder, hashes)
    store.check_packet(folder, hashes)


def test_checkpoint_repack_rejects_unverified_archive(tmp_path: Path) -> None:
    folder, hashes = packet(tmp_path, "bad")
    with store.PackingPool(1, minute=True) as pool:
        store.pack_packet(folder, hashes, pool=pool)
    (folder / "packed/checkpoint.latest.json.zst").write_bytes(b"broken")
    with pytest.raises(ValueError):
        store.compress_checkpoints(folder, hashes)
    assert all((folder / "engine" / k).exists() for k in store.CHECKPOINTS)
