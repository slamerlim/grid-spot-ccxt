"""Full-precision daily balances across shared LIMIT batches and checkpoint boundaries."""

from __future__ import annotations

import os
import struct
from collections import defaultdict
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as runner
from scripts.research_sweep_reference import expanded_configuration
from scripts.results_accounting import DAY
from scripts.results_viewer_jobs import _raw_frames

from .test_research_sweep_gap_policy import START, source
from .test_sweep_limit_orders import plan_for


def _bars(folder: Path) -> list[dict[str, Any]]:
    return list(_raw_frames(folder / "engine/series.bin"))


def _daily(rows: list[dict[str, Any]]) -> dict[tuple[str, int], list[list[str]]]:
    groups: dict[tuple[str, int], list[list[list[str]]]] = defaultdict(list)
    for r in rows:
        groups[r["scope"], r["hour_ms"] // DAY * DAY].append(r["ohlc"])
    return {
        key: [
            [
                m[0][0],
                max((x[1] for x in m), key=Fraction),
                min((x[2] for x in m), key=Fraction),
                m[-1][3],
            ]
            for m in zip(*candles, strict=True)
        ]
        for key, candles in groups.items()
    }


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
def test_daily_batch_replay(tmp_path: Path, order: str) -> None:
    path = os.getenv("GRID_SWEEP_TEST_BINARY")
    if not path:
        pytest.skip("set GRID_SWEEP_TEST_BINARY")
    engine = Path(path)
    prices = tmp_path / "prices"
    sources = [
        source(prices, "bingx", "A", [100, 110, 92, 115, 119, 118], [0, 1, 1439, 1440, 1441, 5761]),
        source(prices, "gate", "B", [100, 90, 105, 99, 106], [0, 1, 1439, 1441, 5761]),
        source(prices, "okx", "C", [7, 7, 4], [1439, 1441, 1442]),
    ]
    # A crossing inside one minute and a gap of more than two UTC days.
    p = Path(sources[0]["path"])
    with p.open("r+b") as f:
        f.seek(24)
        f.write(struct.pack("<q4f", START + 60000, 110, 120, 89, 110))
    sources[0]["sha256"] = runner.sha256(p)
    configs = [expanded_configuration(i * 29) for i in range(32)]
    plan = dict(
        plan_for(sources, tmp_path),
        configurations=configs,
        balance_statistics="daily",
        intraminute_order_v1=order,
        trace=False,
        threads=32,
        scheduler="dynamic",
    )

    def run(name: str, **kwargs: Any) -> dict[str, Any]:
        directory = tmp_path / name
        native = dict(plan, output_dir=str(directory / "engine"), **kwargs)
        summary: dict[str, Any] = runner.engine_run(engine, native, directory)["summary"]
        return summary

    full = run("full")
    ref = run("serial", threads=1)
    baseline = run("summary", balance_statistics="summary")
    assert full["configurations"] == ref["configurations"] == baseline["configurations"]
    assert full["daily_balance_series_v1"]["workers"] == 32
    assert full["daily_balance_series_v1"]["sha256"] == runner.sha256(
        tmp_path / "full/engine/series.bin"
    )
    daily = _bars(tmp_path / "full")
    assert daily == _bars(tmp_path / "serial")
    assert {r["config_id"] for r in daily} == {c["id"] for c in configs}
    assert all(r["kind"] in {"balance_day_v1", "balance_tp_start_v1"} for r in daily)
    for i in [0, 3, 31]:
        hourly = run(f"hour-{i}", configurations=[configs[i]], balance_statistics="hourly")
        assert hourly["configurations"][0] == full["configurations"][i]
        expected = _daily(_bars(tmp_path / f"hour-{i}"))
        selected = [
            r for r in daily if r["config_id"] == configs[i]["id"] and r["kind"] == "balance_day_v1"
        ]
        assert len(selected) == len(expected)
        assert {(r["scope"], r["day_ms"]): r["ohlc"] for r in selected} == expected

    start = tmp_path / "stopped"
    partial = dict(plan, output_dir=str(start / "engine"), stop_after_blocks=4)
    runner.engine_run(engine, partial, start, expected_codes=(3,))
    target = tmp_path / "resume"
    target.mkdir()
    restored = runner.copy_checkpoint(engine, start, target)
    assert (
        runner.engine_run(engine, restored, target)["summary"]["configurations"]
        == full["configurations"]
    )
    assert _bars(target) == daily


def test_daily_index_checks_every_day_and_fails_closed(tmp_path: Path) -> None:
    from scripts.research_daily import publish
    from scripts.results_accounting import METRICS, RP_30D_FIELDS
    from scripts.results_daily import read_days

    binary = os.getenv("GRID_SWEEP_TEST_BINARY")
    if not binary:
        pytest.skip("set GRID_SWEEP_TEST_BINARY")
    directory = tmp_path / "job"
    plan = plan_for(
        [source(tmp_path / "prices", "gate", "X", [100, 80, 94, 110], [0, 61, 60000, 97000])],
        directory,
    )
    plan.update(balance_statistics="daily", trace=False)
    summary = runner.engine_run(Path(binary), plan, directory)["summary"]
    frame = summary["configurations"][0]
    token = "a" * 32
    source_sha = "b" * 64
    fills = frame["trade_hash"]
    binds = {frame["id"]: dict(uid=token, source=source_sha, trade_hash=fills)}
    root = tmp_path / "published"
    raw = directory / "engine/series.bin"

    def store() -> Path:
        return publish(root, dict(test=True), [frame], raw, binds, lambda: None)

    folder = store()
    for name, obs in (
        ("total", frame["balances"]["total"]),
        ("gate", frame["balances"]["venues"][0]),
    ):
        stats = dict(spent_max=obs["spent_max"], rp=obs["rp_total"])
        entry = read_days(root, token, source_sha, fills, name, stats)
        assert entry
        meta, bars = entry
        assert len(bars) == 68
        assert meta["start_ms"] == START
        assert all(meta[k] == obs[k] for k in RP_30D_FIELDS if k in obs)
        if "committed_mean" in obs:
            changed = dict(stats, committed_mean=str(Fraction(obs["committed_mean"]) + 1))
            with pytest.raises(ValueError, match="показатели капитала"):
                read_days(root, token, source_sha, fills, name, changed)
        assert [r[0] for r in bars] == [START + i * DAY for i in range(len(bars))]
        for key, edges in zip(METRICS, bars[-1][1], strict=True):
            assert Fraction(edges[3]) == Fraction(obs["rp_total" if key == "rp" else key])
        assert read_days(root, "wrong", source_sha, fills, name, stats) is None
        assert read_days(root, token, "wrong", fills, name, stats) is None
        with pytest.raises(ValueError, match="другому"):
            read_days(root, token, source_sha, "wrong", name, stats)
    pointer = (root / "current.json").read_bytes()
    total = frame["balances"]["total"]
    if "committed_mean" in total:
        for field in ("committed_max", "rp_30d_over_committed_mean_pct"):
            original = total[field]
            total[field] = "-123456"
            with pytest.raises(ValueError, match="committed capital"):
                store()
            total[field] = original
            assert (root / "current.json").read_bytes() == pointer
    raw.write_bytes(raw.read_bytes()[:-1])
    with pytest.raises(ValueError):
        store()
    assert (root / "current.json").read_bytes() == pointer
    (folder / "details.bin").write_bytes(b"corrupted")
    with pytest.raises(ValueError, match="checksum"):
        read_days(root, token, source_sha, fills, "total", stats)


def test_scheduling_respects_plan_identity_and_worker_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts.run_daily_balances import Batch, batches, execute, waves

    path = os.getenv("GRID_SWEEP_TEST_BINARY")
    if not path:
        pytest.skip("set GRID_SWEEP_TEST_BINARY")
    binary = Path(path)
    # The test jobs only consume generated fixtures and have a private lock.
    monkeypatch.setenv("GRID_RESEARCH_HEAVY_LOCK", str(tmp_path / "test.lock"))
    plan = plan_for([source(tmp_path / "prices", "gate", "ABC", [150, 125, 130, 155])], tmp_path)
    template = dict(plan, trace=False, balance_statistics="summary")

    def job(start: int, end: int, order: str) -> Batch:
        return Batch(
            binary,
            dict(
                template,
                configurations=[expanded_configuration(i) for i in range(start, end)],
                intraminute_order_v1=order,
            ),
        )

    jobs = [job(0, 8, "OLHC"), job(8, 16, "OLHC"), job(0, 16, "OHLC")]
    scheduled = list(waves(batches(jobs)))
    assert [[job.slots for job in group] for group in scheduled] == [[16, 16]]
    assert [len(b.plan["configurations"]) for b in batches([job(0, 160, "OHLC")])] == [144, 16]
    assert len(batches([jobs[0], jobs[0]])) == 2
    output = execute(jobs, tmp_path / "run")
    assert len(output) == 2
    reports = [runner.read_json(f / "engine/summary.json") for f in output]
    assert {s["intraminute_order_v1"] for s in reports} == {"OHLC", "OLHC"}
    assert sum(s["daily_balance_series_v1"]["workers"] for s in reports) == 32


def test_match_original_packet_digests_after_merging(tmp_path: Path) -> None:
    from scripts.publish_daily_balances import _matched_frames
    from scripts.research_sweep_matrix import _digest

    checks = []
    summary = dict(
        audit={"hash": "test"}, processed_records=400, source_count=2, intraminute_order_v1="OLHC"
    )
    frames = [dict(id=k, trade_hash=str(k), rp="2/7") for k in range(3)]
    for i, part in enumerate([frames[:2], frames[2:]]):
        orig = dict(
            summary,
            configuration_count=len(part),
            fingerprint={"configurations_sha256": _digest(part)},
        )
        path = tmp_path / f"{i}.json"
        runner.write_json(path, {"execution": {"summary": orig}})
        checks.append(
            dict(verified=str(path), verified_sha256=runner.sha256(path), count=len(part))
        )
    assert list(_matched_frames(frames, summary, checks)) == frames
    for bad in (
        frames[:-1],
        frames + [frames[1]],
        [*frames[:2], dict(frames[2], rp="3/7")],
        frames[::-1],
    ):
        with pytest.raises(ValueError):
            list(_matched_frames(bad, summary, checks))
    with pytest.raises(ValueError, match="coverage"):
        list(_matched_frames(frames, dict(summary, processed_records=399), checks))


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
def test_ranked_columns_match_every_source_and_checkpoint(tmp_path: Path, order: str) -> None:
    from .test_sweep_portfolio_selection import plan_for as ranked_plan
    from .test_sweep_portfolio_selection import rotating_case

    path = os.getenv("GRID_SWEEP_TEST_BINARY")
    if not path:
        pytest.skip("set GRID_SWEEP_TEST_BINARY")
    binary = Path(path)
    sources, features = rotating_case(tmp_path)
    plan = ranked_plan(sources, tmp_path, features)
    plan.update(balance_statistics="daily", intraminute_order_v1=order, max_timestamp_groups=128)
    plan["configurations"][0].update(exchange_tp_pct="2", global_tp_pct="4")

    def replay(directory: Path, **updates: Any) -> Any:
        p = dict(plan, output_dir=str(directory / "engine"), **updates)
        return runner.engine_run(binary, p, directory)["summary"]["configurations"]

    ref, fast = tmp_path / "ref", tmp_path / "fast"
    assert replay(ref, selection_optimizations=False) == replay(fast)
    paused, restored = tmp_path / "paused", tmp_path / "restored"
    interrupted = dict(
        plan, output_dir=str(paused / "engine"), stop_after_blocks=1, max_timestamp_groups=2
    )
    runner.engine_run(binary, interrupted, paused, expected_codes=(3,))
    restored.mkdir()
    resumed = runner.copy_checkpoint(binary, paused, restored)
    runner.engine_run(binary, resumed, restored)
    for f in ("trades.jsonl", "pairs.jsonl", "series.bin"):
        original = (ref / "engine" / f).read_bytes()
        assert original == (fast / "engine" / f).read_bytes()
        assert original == (restored / "engine" / f).read_bytes()


def test_daily_signal_frames_count_one_origin_and_reject_double_counts(tmp_path: Path) -> None:
    from scripts.research_daily import checked_signals, publish
    from scripts.results_daily import read_days

    path = os.getenv("GRID_SWEEP_TEST_BINARY")
    if not path:
        pytest.skip("set GRID_SWEEP_TEST_BINARY")
    src = [
        source(tmp_path / "prices", "bingx", "A", [100, 103, 102, 103, 104, 104]),
        source(tmp_path / "prices", "gate", "B", [100, 98, 110, 110, 110, 112]),
    ]
    job = tmp_path / "job"
    plan = plan_for(src, job, venue_tp="2", global_tp="4")
    plan.update(balance_statistics="daily", trace=False)
    summary = runner.engine_run(Path(path), plan, job)["summary"]
    assert summary["daily_balance_series_v1"]["tp_starts"]
    frame = summary["configurations"][0]
    binding = dict(uid="test", source="archive", trade_hash=frame["trade_hash"])
    root = tmp_path / "publish"
    publish(
        root,
        {"tp_starts": True},
        [frame],
        job / "engine/series.bin",
        {frame["id"]: binding},
        lambda: None,
    )
    total = frame["balances"]["total"]
    detail = read_days(
        root,
        "test",
        "archive",
        frame["trade_hash"],
        "total",
        dict(spent_max=total["spent_max"], rp=total["rp_total"]),
    )
    assert detail
    tp = detail[0]["signals"]
    assert tp["global_tp"] == [1]
    assert tp["venues"] == {"bingx": [1], "gate": [0]}
    assert tp["starts_utc"] == {"total": [START + 120000], "bingx": [START + 60000], "gate": []}
    scopes = ["total", "bingx", "gate"]
    for events in [
        [(START, "total"), (START, "gate")],
        [(START, "gate"), (START, "total")],
        [(START, "gate"), (START, "gate")],
    ]:
        with pytest.raises(ValueError, match="duplicate"):
            checked_signals(scopes, events, [START, START + DAY], frame["aggregate_cycles"])
    for events in ([], [(START, "bingx")]):
        with pytest.raises(ValueError, match="incomplete global"):
            checked_signals(scopes, events, [START, START + DAY], frame["aggregate_cycles"])


def test_parallel_readers_stay_within_cpu_and_rss_budgets(tmp_path: Path) -> None:
    from scripts.run_daily_balances import LIMITS, Batch, parallel_lanes, replay_plan

    jobs = [
        Batch(
            tmp_path / "worker",
            dict(start_ms=0, end_ms=DAY * 730, configurations=list(range(n)), audit_threads=16),
        )
        for n in (59, 84, 23, 15, 14, 9, 6, 3, 2, 1)
    ]
    lanes = parallel_lanes(jobs, 6)
    assert sum(lane[0][1] for lane in lanes) == 32
    assert {id(j) for lane in lanes for j, _ in lane} == {id(j) for j in jobs}
    assert sum(len(lane) for lane in lanes) == len(jobs)
    for lane in lanes:
        for job, budget in lane:
            p = replay_plan(job, tmp_path, budget, len(lanes))
            assert 1 <= p["threads"] <= p["audit_threads"] == budget == lane[0][1]
            assert p["runtime_limits"]["rss_bytes"] * len(lanes) <= LIMITS["rss_bytes"]


def test_daily_oversize_input_and_manifest_limits(tmp_path: Path) -> None:
    from scripts.publish_daily_selection import matches_plan
    from scripts.research_sweep_matrix import _digest
    from scripts.run_daily_balances import GIB, LIMITS, Batch, replay_plan

    parts = []
    for i in range(2):
        path = tmp_path / f"cache{i}"
        with path.open("wb") as file:
            file.truncate(7 * GIB)
        parts.append(dict(path=str(path)))
    job = Batch(
        tmp_path / "worker",
        dict(configurations=[{"id": "test"}], selection_features=dict(parts=parts), resume=False),
    )
    plan = replay_plan(job, tmp_path, 5, 6)
    assert LIMITS["rss_bytes"] == 90 * GIB
    assert runner.LIMITS["rss_bytes"] == 64 * GIB
    assert plan["runtime_limits"]["rss_bytes"] == 18 * GIB
    batch = dict(plan=_digest(plan), initial_resume=False, retry_rss=[18 * GIB, 36 * GIB])
    retry = dict(plan, runtime_limits=dict(plan["runtime_limits"], rss_bytes=36 * GIB), resume=True)
    assert matches_plan(retry, batch)
    assert not matches_plan(retry, {"plan": batch["plan"]})
    assert not matches_plan(dict(retry, configurations=[]), batch)
    assert not matches_plan(
        dict(retry, runtime_limits=dict(retry["runtime_limits"], rss_bytes=37 * GIB)), batch
    )


def test_memory_retry_waits_for_other_worker_without_cancelling_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from scripts import run_daily_balances as daily

    memory = daily.ReplayMemory()
    stopped = threading.Event()
    too_large = threading.Event()
    released = threading.Event()
    calls = []
    plan = dict(runtime_limits=dict(daily.LIMITS, rss_bytes=18 * daily.GIB), resume=False)

    def worker(
        binary: Path, active: dict[str, Any], folder: Path, *args: Any, **kw: Any
    ) -> dict[str, Any]:
        assert not kw["stop_requested"]()
        calls.append(active["runtime_limits"]["rss_bytes"] // daily.GIB)
        if len(calls) == 1:
            runner.write_json(folder / "execution-start.json", {})
            too_large.set()
            raise runner.ResourceLimit("declared RSS limit cannot hold minimum research state")
        assert released.is_set() and not active["resume"]
        assert not (folder / "execution-start.json").exists()
        return {"exit_code": 0}

    monkeypatch.setattr(daily, "available_ram", lambda: 120 * daily.GIB)
    monkeypatch.setattr(runner, "engine_run", worker)
    with ThreadPoolExecutor(max_workers=1) as workers:
        with memory.reserve(60 * daily.GIB, stopped):
            f = workers.submit(
                daily.run_packet, tmp_path / "worker", plan, tmp_path / "job", memory, stopped
            )
            assert too_large.wait(timeout=3)
            with memory.changed:
                assert memory.changed.wait_for(lambda: memory.free == 30 * daily.GIB, timeout=3)
            assert not stopped.is_set() and not f.done()
            assert (
                runner.read_json(tmp_path / "job/waiting.json")["requested_rss"] == 36 * daily.GIB
            )
            released.set()
        assert f.result(timeout=3) == {"exit_code": 0}
    assert memory.free == 90 * daily.GIB and calls == [18, 36] and not stopped.is_set()


def test_memory_retry_resumes_native_daily_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from scripts import run_daily_balances as daily

    path = os.getenv("GRID_SWEEP_TEST_BINARY")
    if not path:
        pytest.skip("set GRID_SWEEP_TEST_BINARY")
    engine = Path(path)
    job = tmp_path / "retry"
    sources = [
        source(
            tmp_path / "prices",
            "gate",
            "ABC",
            [125, 100, 130, 90, 135, 150],
            [0, 1440, 1441, 2880, 2881, 3000],
        )
    ]
    plan = dict(
        plan_for(sources, tmp_path),
        trace=False,
        balance_statistics="daily",
        resume=False,
        output_dir=str(job / "engine"),
        runtime_limits=dict(daily.LIMITS, rss_bytes=8 * daily.GIB),
    )
    reference = tmp_path / "reference"
    real_run = runner.engine_run
    control = real_run(engine, dict(plan, output_dir=str(reference / "engine")), reference)
    calls = []

    def simulate_limit(
        binary: Path, p: dict[str, Any], folder: Path, *args: Any, **kwargs: Any
    ) -> dict[str, Any]:
        calls.append(p["resume"])
        if len(calls) == 1:
            real_run(binary, dict(p, stop_after_blocks=2), folder, expected_codes=(3,))
            raise runner.ResourceLimit("rss_bytes=9000000000 violates rss_bytes=8589934592")
        assert p["runtime_limits"]["rss_bytes"] == 16 * daily.GIB
        return real_run(binary, p, folder, *args, **kwargs)

    monkeypatch.setattr(runner, "engine_run", simulate_limit)
    result = daily.run_packet(engine, plan, job, daily.ReplayMemory(), threading.Event())
    assert calls == [False, True]
    assert runner.read_json(job / "engine/plan.json")["stop_after_blocks"] == 2
    assert result["summary"]["configurations"] == control["summary"]["configurations"]
    assert runner.sha256(job / "engine/series.bin") == runner.sha256(
        reference / "engine/series.bin"
    )


def test_unadmittable_daily_packet_does_not_stop_the_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import run_daily_balances as daily

    monkeypatch.setenv("GRID_RESEARCH_HEAVY_LOCK", str(tmp_path / "heavy.lock"))
    called = []

    def simulate(
        binary: Path, p: dict[str, Any], folder: Path, *args: Any, **kwargs: Any
    ) -> dict[str, Any]:
        assert not kwargs["stop_requested"]()
        called.append(binary.name)
        if binary.name == "oversized":
            raise runner.ResourceLimit("research RSS limit exceeded")
        return dict(
            summary=dict(
                configuration_count=1,
                daily_balance_series_v1=dict(workers=1),
                audit=dict(source_sha256_verified=True),
                duration_stopped=False,
            )
        )

    monkeypatch.setattr(runner, "engine_run", simulate)
    monkeypatch.setattr(daily, "available_ram", lambda: 120 * daily.GIB)
    plan = dict(
        configurations=[{"id": "test"}],
        start_ms=0,
        end_ms=DAY,
        statistics_mode="monthly_v1",
        balance_statistics="daily",
    )
    jobs = [daily.Batch(tmp_path / name, plan) for name in ("oversized", "independent")]
    with pytest.raises(daily.PacketTooLarge):
        daily.execute(jobs, tmp_path / "daily", readers=1)
    assert called == ["oversized", "independent"]


def test_daily_waits_for_host_ram_and_does_not_retry_disk_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from scripts import run_daily_balances as daily

    low = threading.Event()
    available = 32 * daily.GIB

    def observe() -> int:
        low.set()
        return available

    monkeypatch.setattr(daily, "available_ram", observe)
    memory = daily.ReplayMemory()
    calls = []

    def simulate(*args: Any, **kwargs: Any) -> None:
        calls.append(True)
        raise runner.ResourceLimit("free_disk_bytes=0 violates min_free_disk_bytes=34359738368")

    monkeypatch.setattr(runner, "engine_run", simulate)
    plan = dict(runtime_limits=dict(daily.LIMITS, rss_bytes=12 * daily.GIB))
    with ThreadPoolExecutor(max_workers=1) as workers:
        f = workers.submit(
            daily.run_packet,
            tmp_path / "worker",
            plan,
            tmp_path / "case",
            memory,
            threading.Event(),
        )
        try:
            assert low.wait(timeout=2)
            assert not calls and not f.done()
        finally:
            with memory.changed:
                available = 90 * daily.GIB
                memory.changed.notify_all()
        with pytest.raises(runner.ResourceLimit, match="free_disk_bytes"):
            f.result(timeout=3)
    assert len(calls) == 1 and memory.free == daily.LIMITS["rss_bytes"]


def test_daily_reservations_count_unallocated_pages_and_prevent_barging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from scripts import run_daily_balances as daily

    memory = daily.ReplayMemory()
    stop = threading.Event()
    observed = threading.Event()
    order: list[int] = []

    def snapshot() -> int:
        observed.set()
        return 52 * daily.GIB  # 20 GiB above the floor, unchanged until pages are touched

    def run(size: int) -> None:
        with memory.reserve(size * daily.GIB, stop, size * daily.GIB):
            order.append(size)

    monkeypatch.setattr(daily, "available_ram", snapshot)
    with ThreadPoolExecutor(max_workers=2) as pool:
        with memory.reserve(12 * daily.GIB, stop):
            # A 2nd large packet sees the same MemAvailable. The small one could
            # fit but must not keep the older large one waiting for its turn.
            pending = []
            for size in (18, 8):
                observed.clear()
                pending.append(pool.submit(run, size))
                assert observed.wait(3)
                with memory.changed:
                    assert len(memory.waiters) == len(pending) and not order
        for task in pending:
            task.result(timeout=3)
    assert order == [18, 8]
    assert not memory.waiters and memory.free == memory.capacity


@pytest.mark.parametrize("host_pressure", [False, True])
def test_six_simultaneous_memory_retries_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_pressure: bool
) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from scripts import run_daily_balances as daily

    memory = daily.ReplayMemory()
    stop = threading.Event()
    started = threading.Barrier(6, timeout=5)
    calls: list[list[int]] = [[] for _ in range(6)]
    monkeypatch.setattr(daily, "available_ram", lambda: 118 * daily.GIB)

    def simulate(
        binary: Path, plan: dict[str, Any], folder: Path, *args: Any, **kwargs: Any
    ) -> dict[str, Any]:
        history = calls[int(folder.name)]
        history.append(plan["runtime_limits"]["rss_bytes"] // daily.GIB)
        if len(history) == 1:
            started.wait()
            if host_pressure:
                raise runner.ResourceLimit("host available-memory floor reached")
        if not host_pressure and history[-1] < 48:
            raise runner.ResourceLimit("research RSS limit exceeded")
        if host_pressure:
            assert memory.free == 0  # Host-pressure retries have exclusive admission.
        return {"exit_code": 0}

    monkeypatch.setattr(runner, "engine_run", simulate)
    plan = dict(runtime_limits=dict(daily.LIMITS, rss_bytes=12 * daily.GIB))
    with ThreadPoolExecutor(max_workers=6) as pool:
        tasks = [
            pool.submit(
                daily.run_packet, tmp_path / "worker", plan, tmp_path / str(i), memory, stop
            )
            for i in range(6)
        ]
        try:
            assert all(task.result(timeout=8)["exit_code"] == 0 for task in tasks)
        finally:
            stop.set()
    assert calls == [[12, 12] if host_pressure else [12, 24, 48]] * 6
    assert memory.free == memory.capacity and not memory.waiters
