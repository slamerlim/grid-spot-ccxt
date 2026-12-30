"""Exercise bounded offline dispatch with deterministic handoffs and real receipts."""

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as run
from scripts import run_stability as study
from scripts.run_daily_balances import GIB, ReplayMemory, ReplaySlots
from scripts.run_global_tp_release import EXPECTED

Row = dict[str, Any]


def _plan(threads: int, gib: int) -> Row:
    return dict(
        threads=threads,
        configurations=[{}] * threads,
        resume=False,
        runtime_limits={"rss_bytes": gib * GIB},
    )


def _output(
    binary: Path, plan: Row, folder: Path, memory: ReplayMemory, stopped: threading.Event
) -> Row:
    summary = dict(
        build_sha256=run.sha256(binary),
        configuration_count=len(plan["configurations"]),
        source_count=5212,
        audit=dict(source_sha256_verified=True),
        duration_stopped=False,
        status="COMPLETE_DIAGNOSTIC",
        processed_records=EXPECTED["continuous"],
        daily_balance_series_v1={"workers": plan["threads"]},
    )
    run.write_json(folder / "plan.json", plan)
    run.write_json(folder / "engine/summary.json", summary)
    return dict(
        summary=summary,
        plan_sha256=run.sha256(folder / "plan.json"),
        binary_sha256=run.sha256(binary),
        summary_sha256=run.sha256(folder / "engine/summary.json"),
    )


@pytest.fixture
def binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("GRID_RESEARCH_HEAVY_LOCK", str(tmp_path / "fixture.lock"))
    monkeypatch.delenv("GRID_RESEARCH_HEAVY_LOCK_FD", raising=False)
    binary = tmp_path / "engine"
    binary.write_bytes(b"test fixture")
    return binary


def _grant() -> int:
    fd = run._WORKER_FD.get()
    assert fd is not None
    return os.pread(fd, 1, 0)[0]


def test_replay_reuses_all_released_slots_before_audit(
    tmp_path: Path, binary: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A blocked audit must not delay expansion of a running engine.
    monkeypatch.setattr(os, "sched_getaffinity", lambda _: set(range(32)))
    plans = {name: _plan(4, 1) for name in ("long", "short")}
    for plan in plans.values():
        plan["configurations"] = [{}] * 32
    barrier = threading.Barrier(2)
    expanded = threading.Event()
    fds = set()

    def worker(
        exe: Path, plan: Row, folder: Path, memory: ReplayMemory, stop: threading.Event
    ) -> Row:
        fds.add(run._WORKER_FD.get())
        assert _grant() == 16
        barrier.wait(5)
        if folder.name == "long":
            deadline = time.monotonic() + 5
            while _grant() == 16 and time.monotonic() < deadline:
                time.sleep(0.01)
            assert _grant() == 32
            expanded.set()
        return _output(exe, plan, folder, memory, stop)

    def audit(name: str) -> None:
        assert run._WORKER_FD.get() is None
        if name == "short":
            assert expanded.wait(5)

    monkeypatch.setattr(study, "run_packet", worker)
    study.replay(
        tmp_path / "runs",
        binary,
        plans,
        readers=2,
        engine_threads=32,
        on_verified=audit,
        overlap_audit=True,
    )
    assert len(fds) == 2
    assert all(p["threads"] == 4 for p in plans.values())
    assert run._WORKER_FD.get() is None


@pytest.mark.parametrize("threads", [None, 32])
def test_replay_grants_follow_admission_and_respect_affinity(
    tmp_path: Path, binary: Path, monkeypatch: pytest.MonkeyPatch, threads: int | None
) -> None:
    monkeypatch.setattr(os, "sched_getaffinity", lambda _: set(range(8)))
    plans = {name: _plan(2, 46) for name in ("first", "next")}
    seen = []

    def worker(
        exe: Path, plan: Row, folder: Path, memory: ReplayMemory, stop: threading.Event
    ) -> Row:
        seen.append((folder.name, _grant()))
        return _output(exe, plan, folder, memory, stop)

    monkeypatch.setattr(study, "run_packet", worker)
    study.replay(tmp_path / "runs", binary, plans, readers=2, engine_threads=threads)
    assert seen == [("first", 8), ("next", 8)]


def test_daily_slots_release_only_after_final_packet_on_lane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(os, "sched_getaffinity", lambda _: set(range(32)))
    slots = ReplaySlots({"long": (8, 24), "two": (8, 8)}, 16)
    with slots.packet("long", retire_lane=True):
        with slots.packet("two"):
            assert _grant() == 8
        assert _grant() == 8
        with slots.packet("two", retire_lane=True):
            assert _grant() == 8
        assert _grant() == 16
    assert not slots.running and not slots.widths
    assert run._WORKER_FD.get() is None


@pytest.mark.parametrize("large", [_plan(17, 1), _plan(1, 46)])
def test_dispatch_skips_blocked_head_and_reuses_receipts(
    tmp_path: Path, binary: Path, monkeypatch: pytest.MonkeyPatch, large: Row
) -> None:
    root = tmp_path / "runs"
    plans = dict(long=_plan(16, 45), large=large, short=_plan(16, 45), next=_plan(16, 45))
    released = threading.Event()
    seen: list[str] = []
    caller = threading.get_ident()

    def worker(
        exe: Path, plan: Row, folder: Path, memory: ReplayMemory, stopped: threading.Event
    ) -> Row:
        if folder.name == "long":
            assert released.wait(5)
        elif folder.name == "large":
            assert released.is_set()
        return _output(exe, plan, folder, memory, stopped)

    def ready(name: str) -> None:
        assert threading.get_ident() == caller
        assert (root / name / "verified.json").is_file()
        seen.append(name)
        if name == "next":
            released.set()

    monkeypatch.setattr(study, "run_packet", worker)
    study.replay(root, binary, plans, readers=3, engine_threads=32, on_verified=ready)
    assert seen == ["short", "next", "long", "large"]
    assert run.read_json(root / "status.json")["completed"] == sorted(plans)

    monkeypatch.setattr(study, "run_packet", lambda *_: pytest.fail("replayed verified packet"))
    seen.clear()
    study.replay(root, binary, plans, readers=3, engine_threads=32, on_verified=ready)
    assert sorted(seen) == sorted(plans)
    (root / "long/engine/summary.json").write_bytes(b"invalid")
    seen.clear()
    with pytest.raises(ValueError):
        study.replay(root, binary, plans, readers=1, engine_threads=32, on_verified=ready)
    assert not seen


@pytest.mark.parametrize("failure", ["callback", "worker"])
def test_failure_requests_peer_checkpoint_before_join(
    tmp_path: Path, binary: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    started = threading.Event()
    stopped_peer = threading.Event()
    plans = {name: _plan(1, 1) for name in ("first", "peer", "queued")}

    def worker(
        exe: Path, plan: Row, folder: Path, memory: ReplayMemory, stopped: threading.Event
    ) -> Row:
        if folder.name == "peer":
            started.set()
            assert stopped.wait(5)
            stopped_peer.set()
            raise InterruptedError
        assert folder.name == "first" and started.wait(5)
        if failure == "worker":
            raise RuntimeError("worker")
        return _output(exe, plan, folder, memory, stopped)

    def reject(name: str) -> None:
        raise RuntimeError("callback")

    monkeypatch.setattr(study, "run_packet", worker)
    with pytest.raises(RuntimeError, match=failure):
        study.replay(
            tmp_path / "runs", binary, plans, readers=2, engine_threads=32, on_verified=reject
        )
    assert stopped_peer.is_set()


@pytest.mark.parametrize("threads,gib,readers", [(33, 1, 5), (2, 91, 5), (0, 1, 5), (1, 1, 6)])
def test_inadmissible_queue_fails_before_launch(
    tmp_path: Path,
    binary: Path,
    monkeypatch: pytest.MonkeyPatch,
    threads: int,
    gib: int,
    readers: int,
) -> None:
    monkeypatch.setattr(study, "run_packet", lambda *_: pytest.fail("unexpected launch"))
    with pytest.raises(ValueError, match="replay limits"):
        study.replay(
            tmp_path / "runs",
            binary,
            dict(ok=_plan(1, 1), bad=_plan(threads, gib)),
            readers=readers,
            engine_threads=32,
        )


@pytest.mark.parametrize(
    "long_threads,shared_gib,available_gib,minute",
    [(4, 10, 125, False), (4, 13, 101, False), (5, 13, 101, False), (4, 13, 101, True)],
)
def test_shared_feature_readers_and_independent_audit(
    tmp_path: Path,
    binary: Path,
    monkeypatch: pytest.MonkeyPatch,
    long_threads: int,
    shared_gib: int,
    available_gib: int,
    minute: bool,
) -> None:
    from scripts import run_daily_balances as daily

    feature = tmp_path / "scores"
    with feature.open("wb") as stream:
        stream.truncate(14 * GIB)  # sparse stand-in for the common read-only mapping
    root = tmp_path / "runs"
    fast = tmp_path / "updated"
    fast.write_bytes(b"updated fixture")
    readers = 8
    barrier = threading.Barrier(readers)
    plans: dict[str, Row] = {
        f"job-{n}": dict(
            _plan(long_threads if n < 4 else 8 - long_threads, 20),
            selection_features={"parts": [{"path": str(feature), "sha256": "1" * 64}]},
        )
        for n in range(readers)
    }
    if shared_gib == 13:
        for i, p in enumerate(plans.values()):
            path = "up" if minute and i >= 4 else "either"
            p["windows_features_v1"] = dict(path=str(tmp_path / path), sha256="f" * 64)
            if minute:
                p["minute_balances_v1"] = True
    binaries = dict.fromkeys(plans, fast)
    binaries["job-0"] = binary
    monkeypatch.setattr(daily, "available_ram", lambda: available_gib * GIB)

    def worker(
        exe: Path, plan: Row, folder: Path, memory: ReplayMemory, stopped: threading.Event
    ) -> Row:
        assert exe == binaries[folder.name]
        with memory.reserve(20 * GIB, stopped):
            barrier.wait(5)
            assert memory.shared_readonly == shared_gib * GIB
            assert memory.capacity == (82 if minute else 90) * GIB
            assert memory.free == memory.capacity - (shared_gib + 8 * (20 - shared_gib)) * GIB
            barrier.wait(5)
            return _output(exe, plan, folder, memory, stopped)

    seen: list[str] = []
    monkeypatch.setattr(study, "run_packet", worker)
    study.replay(
        root,
        binary,
        plans,
        readers=readers,
        engine_threads=32,
        packet_binaries=binaries,
        shared_features=True,
        on_verified=seen.append,
        overlap_audit=True,
    )
    assert sorted(seen) == sorted(plans)
    plans["job-1"]["selection_features"]["parts"][0]["sha256"] = "2" * 64
    with pytest.raises(ValueError, match="shared features"):
        study.replay(root, binary, plans, readers=readers, engine_threads=32, shared_features=True)


def test_unshared_minute_packets_still_allow_for_compression() -> None:
    plans = {"a": dict(_plan(4, 20), minute_balances_v1=True)}
    memory = study._feature_memory(plans, shared=False)
    assert memory.free == memory.capacity == 82 * GIB
    assert memory.shared_readonly == 0


def test_windows_share_only_distinct_common_selection_files(tmp_path: Path) -> None:
    feature = tmp_path / "features"
    with feature.open("wb") as out:
        out.truncate(12 * GIB)
    parts = [{"path": str(feature), "sha256": "1" * 64}]
    windows = dict(path=str(tmp_path / "windows"), sha256="f" * 64)
    plan = dict(selection_features={"parts": parts}, windows_features_v1=windows)
    assert study._shared_feature_bytes({"a": plan, "b": plan}) == 11 * GIB
    changed = dict(plan, windows_features_v1=dict(windows, sha256="2" * 64))
    assert study._shared_feature_bytes({"a": plan, "b": changed}) == 10 * GIB
    alias = tmp_path / "alias"
    alias.hardlink_to(feature)
    parts.append(dict(parts[0], path=str(alias)))
    with pytest.raises(ValueError, match="shared features"):
        study._shared_feature_bytes({"a": plan, "b": plan})


def test_eighth_window_reader_waits_below_host_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    memory = ReplayMemory(13 * GIB)
    stop = threading.Event()
    observed = threading.Event()

    def available() -> int:
        observed.set()
        return 101 * GIB - 1

    def final() -> None:
        with memory.reserve(20 * GIB, stop):
            pass

    monkeypatch.setattr("scripts.run_daily_balances.available_ram", available)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with ExitStack() as stack:
            for _ in range(7):
                stack.enter_context(memory.reserve(20 * GIB, stop))
            observed.clear()
            task = pool.submit(final)
            assert observed.wait(3)
            with memory.changed:
                assert len(memory.waiters) == 1 and not task.done()
        task.result(timeout=3)
    assert memory.free + memory.shared_readonly == memory.capacity == 90 * GIB


def test_verified_packet_frees_reader_while_audit_runs(
    tmp_path: Path, binary: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    next_started = threading.Event()

    def worker(
        exe: Path, plan: Row, folder: Path, memory: ReplayMemory, stopped: threading.Event
    ) -> Row:
        if folder.name == "second":
            next_started.set()
        return _output(exe, plan, folder, memory, stopped)

    def audit(name: str) -> None:
        if name == "first":
            assert next_started.wait(5)
        else:
            raise ValueError("failed final audit")

    monkeypatch.setattr(study, "run_packet", worker)
    with pytest.raises(ValueError, match="failed final audit"):
        study.replay(
            tmp_path / "runs",
            binary,
            dict(first=_plan(2, 20), second=_plan(2, 20)),
            readers=1,
            engine_threads=2,
            on_verified=audit,
            overlap_audit=True,
        )


def test_concurrent_audits_drain_before_releasing_study(
    tmp_path: Path, binary: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    barrier = threading.Barrier(2, timeout=5)
    checked: list[str] = []

    def worker(
        exe: Path, plan: Row, folder: Path, memory: ReplayMemory, stopped: threading.Event
    ) -> Row:
        return _output(exe, plan, folder, memory, stopped)

    def audit(name: str) -> None:
        barrier.wait()
        if name == "first":
            raise ValueError("first ledger failed")
        checked.append(name)

    monkeypatch.setattr(study, "run_packet", worker)
    with pytest.raises(ValueError, match="first ledger failed"):
        study.replay(
            tmp_path / "runs",
            binary,
            dict(first=_plan(2, 20), second=_plan(2, 20)),
            readers=2,
            engine_threads=4,
            on_verified=audit,
            overlap_audit=True,
            audit_workers=2,
        )
    assert checked == ["second"]


@pytest.mark.parametrize("completed", [0, 1, 4])
def test_mr_assigns_all_32_slots_to_remaining_packets(tmp_path: Path, completed: int) -> None:
    from scripts.run_mr_study import prepare_workers
    from scripts.stability_metrics import _scientific_hash

    binary = tmp_path / "grid_backtest"
    binary.write_bytes(b"fixture")
    digest = run.sha256(binary)
    plans = {
        f"{months}-{order}-{profile}": _plan(10, 26)
        for months in (12, 24)
        for order in ("ohlc", "olhc")
        for profile in ("P12", "Q10")
    }
    hashes = {name: _scientific_hash(plan) for name, plan in plans.items()}
    for name in list(plans)[:completed]:
        folder = tmp_path / "runs" / name
        run.write_json(folder / "plan.json", plans[name])
        run.write_json(
            folder / "execution-start.json",
            dict(binary_sha256=digest, plan_sha256=run.sha256(folder / "plan.json")),
        )
        run.write_json(folder / "verified.json", {})

    prepare_workers(tmp_path, plans, dict(plans=hashes, binary_sha256=digest), {})
    assigned = [plan["threads"] for plan in plans.values()]
    assert assigned[:completed] == [10] * completed
    assert sum(assigned[completed:]) == 32
    assert assigned[completed:] == sorted(assigned[completed:])
    assert hashes == {name: _scientific_hash(plan) for name, plan in plans.items()}


def test_checked_minute_continuation_keeps_finished_packets(tmp_path: Path) -> None:
    from scripts.run_mr_study import prepare_workers
    from scripts.stability_metrics import _scientific_hash

    old = tmp_path / "grid_backtest"
    new = tmp_path / "optimized/grid_backtest"
    new.parent.mkdir()
    old.write_bytes(b"old")
    new.write_bytes(b"new")
    plans = {
        "done": dict(_plan(4, 20), audit_threads=4),
        "pending": dict(_plan(4, 20), configurations=[{}] * 8),
    }
    hashes = {k: _scientific_hash(p) for k, p in plans.items()}
    study = dict(
        plans=hashes,
        binary_sha256=run.sha256(old),
        adaptive={"stage": "rank"},
        minute_balances_v1=True,
    )
    done = tmp_path / "runs/done"
    run.write_json(done / "plan.json", plans["done"])
    run.write_json(
        done / "execution-start.json",
        dict(binary_sha256=run.sha256(old), plan_sha256=run.sha256(done / "plan.json")),
    )
    run.write_json(done / "verified.json", {})
    ck = tmp_path / "runs/pending/engine/checkpoint.latest.json"
    run.write_json(ck, {"fixture": True})
    state = dict(blocks=12, minute_bytes=700, series="journal")
    packet: Row = dict(
        plan_sha256=hashes["pending"],
        original=state,
        optimized=dict(state),
        checkpoint_sha256=run.sha256(ck),
        start_blocks=1,
        start_minute_bytes=400,
    )
    parity = tmp_path / "optimized/parity.json"
    manifest = tmp_path / "continuation.json"

    def bind() -> Row:
        run.write_json(
            parity,
            dict(
                schema="grid-minute-checkpoint-parity-v1",
                study_sha256="study",
                original=run.sha256(old),
                optimized=run.sha256(new),
                packets={"pending": packet},
            ),
        )
        run.write_json(
            manifest,
            dict(
                schema="grid-mr-continuation-v1",
                study_sha256="study",
                original_binary_sha256=run.sha256(old),
                optimized_binary_sha256=run.sha256(new),
                optimized_packets=["pending"],
                checkpoint_parity_sha256=run.sha256(parity),
            ),
        )
        return dict(study_sha256="study", continuation_sha256=run.sha256(manifest))

    binding = bind()
    assert prepare_workers(tmp_path, plans, study, binding) == {"done": old, "pending": new}
    assert plans["pending"]["resume"] and plans["pending"]["threads"] == 8
    assert not plans["done"]["resume"] and plans["done"]["threads"] == 4
    ck.write_bytes(b"wrong")
    with pytest.raises(ValueError, match="checksum mismatch"):
        prepare_workers(tmp_path, plans, study, binding)
    packet["optimized"]["series"] = "other"
    with pytest.raises(ValueError, match="inconsistent checkpoint"):
        prepare_workers(tmp_path, plans, study, bind())
