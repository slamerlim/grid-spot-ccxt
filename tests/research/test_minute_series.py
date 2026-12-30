"""Minute OHLC and exact positive closures on the funded research path."""

import hashlib
import os
import shutil
import subprocess
from fractions import Fraction as F
from pathlib import Path

import pytest

from scripts import minute_series as ms
from scripts import mr_study
from scripts import research_sweep as runner
from scripts.research_sweep_binary import engine_results
from scripts.results_accounting import METRICS
from scripts.stability_metrics import _scientific_hash

from .test_leader_prepost import _job
from .test_research_sweep_gap_policy import engine as engine
from .test_research_sweep_gap_policy import source
from .test_single_daily import single_plan
from .test_sweep_portfolio_selection import feature_file, observation


def test_new_rank_study_uses_minutes_without_changing_frozen_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        mr_study, "_study_plans", lambda root: {"a": {"balance_statistics": "daily"}}
    )
    assert mr_study.plans_for(tmp_path)["a"]["minute_balances_v1"] is True
    runner.write_json(tmp_path / "study.json", {"plans": {"a": "old"}})
    assert "minute_balances_v1" not in mr_study.plans_for(tmp_path)["a"]
    runner.write_json(tmp_path / "study.json", {"minute_balances_v1": True})
    assert mr_study.plans_for(tmp_path)["a"]["minute_balances_v1"] is True


def test_minute_reader_rejects_extra_or_unchecked_frames() -> None:
    def compressed(flag: str) -> bytes:
        return subprocess.run(
            ["zstd", "-qc", flag, "--stream-size=3"], input=b"abc", capture_output=True, check=True
        ).stdout

    frame = compressed("--check")
    assert ms._unpack(frame, 3) == b"abc"
    for data in (frame + frame, frame[:-1], compressed("--no-check")):
        with pytest.raises(ValueError):
            ms._unpack(data, 3)


def test_indexing_checks_whole_tape_including_header(tmp_path: Path) -> None:
    raw = b"\0\0" * (4 * len(METRICS) + 3)
    payload = subprocess.run(
        ["zstd", "-qc", "--check", f"--stream-size={len(raw)}"],
        input=raw,
        check=True,
        capture_output=True,
    ).stdout

    def tape(scale: int) -> bytes:
        return (
            ms.HEADER.pack(
                0x184D2A50,
                ms.HEADER.size - 8,
                b"GMR1",
                0,
                0,
                0,
                1,
                scale,
                0,
                len(raw),
                len(payload),
                hashlib.sha256(payload).digest(),
            )
            + payload
        )

    path = tmp_path / ms.FILE
    info = dict(frames=1, rows=1, sha256=hashlib.sha256(tape(0)).hexdigest())
    for scale in (0, 1):
        path.write_bytes(tape(scale))
        cfg = {"scopes": {"total": dict(start_ms=0, end_ms=ms.MINUTE, positions=[])}}
        if not scale:
            ms._scan(path, info, [cfg], ["total"])
        else:
            # Frame SHA, size and Zstd checksum still pass after a header-only change.
            with pytest.raises(ValueError, match="damaged minute output"):
                ms._scan(path, info, [cfg], ["total"])


def test_minute_prefix_checks_entire_frame_even_when_requesting_first_row() -> None:
    # Three records in each column. Include a negative number wider than an int64.
    unit = (-(2**100)).to_bytes(16, "little", signed=True)
    empty = b"\0\0" * (4 * len(METRICS) + 1)
    frame = b"\x10\0" + unit * 3 + empty + b"\x01\0\x05\x08\x0a"
    prefix = ms._columns(frame, 3, 1)
    assert prefix[0] == [-(2**100)] and prefix[-1] == [5]
    assert prefix == [column[:1] for column in ms._columns(frame, 3, 3)]
    for bad in (frame[:-1], frame + b"\0"):
        with pytest.raises(ValueError):
            ms._columns(bad, 3, 1)


@pytest.mark.parametrize("damage", [None, "series.bin", ms.FILE, "empty"])
def test_checkpoint_copies_both_prefixes_from_one_snapshot(
    tmp_path: Path, engine: Path, damage: str | None
) -> None:
    market = source(tmp_path / "prices", "gate", "A", [100, 90, 80, 120], [0, 1440, 2880, 2881])
    features = feature_file(
        tmp_path / "features.bin", [market], {market["id"]: [observation(0.3)] * 49}
    )
    plan = single_plan(tmp_path, market, features)
    plan.update(minute_balances_v1=True, checkpoint_seconds=0)
    full, paused, resumed = (tmp_path / name for name in ("full", "paused", "resumed"))
    runner.engine_run(engine, plan, full)
    original = paused / "engine"
    runner.engine_run(
        engine,
        dict(plan, output_dir=str(original), stop_after_blocks=1 if damage == "empty" else 3),
        paused,
        expected_codes=(3,),
    )
    fallback = damage in ("series.bin", ms.FILE)
    snapshot = "previous" if fallback else "latest"
    header = runner.read_json(original / f"checkpoint.{snapshot}.json")
    assert (header["minute_offset"] == 0) == (damage == "empty")
    names = {"series.bin": "series_offset", ms.FILE: "minute_offset"}
    for name, key in names.items():
        path = original / name
        raw = path.read_bytes()
        if name == damage:
            assert len(raw) > header[key]
            raw = raw[:-1] + bytes([raw[-1] ^ 1])
        path.write_bytes(raw + b"uncommitted tail")
    resumed.mkdir()
    restored = runner.copy_checkpoint(engine, paused, resumed)
    for name, key in names.items():
        data = (original / name).read_bytes()
        assert data.endswith(b"uncommitted tail")
        assert (resumed / "engine" / name).read_bytes() == data[: header[key]]
    runner.engine_run(engine, restored, resumed)
    for name in (*names, "trades.jsonl"):
        assert (resumed / "engine" / name).read_bytes() == (full / "engine" / name).read_bytes()
    if damage == ms.FILE:
        (original / ms.FILE).write_bytes(b"truncated")
        with pytest.raises(runner.Blocked, match="verified output prefix"):
            runner.copy_checkpoint(engine, paused, tmp_path / "rejected")


@pytest.mark.parametrize(("order", "base"), [("OHLC", 1), ("OLHC", 2)])
def test_worker_grant_preserves_exact_outputs_across_restart(
    tmp_path: Path, engine: Path, order: str, base: int
) -> None:
    plan = _job(tmp_path, [(100, 105, 85, 90), (90, 125, 72, 117)] * 28)
    template = plan["configurations"][0]
    plan.update(
        configurations=[dict(template, id=f"tp-{tp}", tp_pct=str(tp)) for tp in (6, 8, 10)],
        minute_balances_v1=True,
        intraminute_order_v1=order,
        threads=base,
        audit_threads=base,
    )
    full, paused, resumed = (tmp_path / name for name in ("full", "paused", "resumed"))
    baseline = runner.engine_run(engine, plan, full)["summary"]
    assert "replay_workers" not in baseline
    fd = os.memfd_create("test-worker-grant")
    try:
        with runner.worker_grant(fd):
            os.pwrite(fd, bytes([base]), 0)
            runner.engine_run(
                engine,
                dict(plan, output_dir=str(paused / "engine"), stop_after_blocks=19),
                paused,
                expected_codes=(3,),
            )
            progress = runner.read_json(paused / "engine" / "progress.json")
            assert progress["processed_blocks"] == 19
            assert progress["replay_workers"] == dict(base=base, granted=base, strategy=base)
            resumed.mkdir()
            restored = runner.copy_checkpoint(engine, paused, resumed)
            os.pwrite(fd, bytes([4]), 0)
            summary = runner.engine_run(engine, restored, resumed)["summary"]
    finally:
        os.close(fd)
    assert summary["replay_workers"] == {"base": base, "granted": 4, "strategy": 3}
    assert summary["minute_compression"]["workers"] == 4
    assert summary["minute_compression"]["queued_frames"] > 0
    assert summary["daily_balance_series_v1"]["workers"] == base
    assert summary["plan_sha256"] == baseline["plan_sha256"]
    for name in ("series.bin", ms.FILE, "configurations.bin", "trades.jsonl"):
        expected = (full / "engine" / name).read_bytes()
        assert expected and (resumed / "engine" / name).read_bytes() == expected


@pytest.mark.parametrize("grant", [1, 33])
def test_worker_grant_rejects_less_than_base_or_more_than_budget(
    tmp_path: Path, engine: Path, grant: int
) -> None:
    plan = _job(tmp_path, [(100, 105, 85, 90)])
    plan.update(threads=2, minute_balances_v1=True)
    folder = tmp_path / "full"
    fd = os.memfd_create("test-invalid-grant")
    try:
        os.pwrite(fd, bytes([grant]), 0)
        with runner.worker_grant(fd), pytest.raises(ValueError, match="engine exit"):
            runner.engine_run(engine, plan, folder)
    finally:
        os.close(fd)
    assert "invalid replay worker count" in (folder / "stderr.log").read_text()
    assert not (folder / "engine" / "summary.json").exists()


@pytest.mark.parametrize("order", ["OHLC", "OLHC"])
def test_indexed_minutes_and_daily_control(tmp_path: Path, engine: Path, order: str) -> None:
    root = tmp_path / "study"
    packet = "12-" + order.lower() + "-either"
    folder = root / "runs" / packet
    root.mkdir()
    plan = _job(
        root, [(100, 105, 95, 104), (104, 125, 72, 117), (115, 140, 88, 120), (120, 135, 120, 121)]
    )
    plan["intraminute_order_v1"] = order
    old = runner.engine_run(engine, plan, root / "full")
    plan.update(output_dir=str(folder / "engine"), minute_balances_v1=True)
    result = runner.engine_run(engine, plan, folder)
    summary = result["summary"]
    compression = summary["minute_compression"]
    assert compression["owner_wait_seconds"] >= 0
    assert (
        compression["queued_frames"] + compression["synchronous_frames"]
        == summary["minute_balances_v1"]["frames"]
    )
    assert _scientific_hash(plan) == summary["plan_sha256"] != old["summary"]["plan_sha256"]
    for key in ("daily_balance_series_v1", "binary_configurations"):
        assert summary[key]["sha256"] == old["summary"][key]["sha256"]
    (row,) = engine_results(folder / "engine", summary)
    cid = row["id"]
    balances = row["balances"]["total"]
    metrics = row["performance"]["total"]["overall"]
    c = F(balances["capital"])
    lo, hi = balances["start_ms"], balances["end_ms"]
    runner.write_json(folder / "verified.json", result)
    runner.write_json(
        root / "results.json",
        [
            dict(
                config_id=cid,
                packet=packet,
                period=packet[:7],
                scope_days=2,
                spent=balances["spent"],
                total_pnl=row["total"]["total_pnl"],
                realized_pnl=balances["rp_total"],
            )
        ],
    )
    digest = runner.sha256(root / "results.json")
    runner.write_json(
        root / "study.json", dict(minute_balances_v1=True, plans={packet: summary["plan_sha256"]})
    )
    runner.write_json(
        root / "status.json",
        dict(
            status="COMPLETE",
            completed=1,
            total=1,
            study_sha256=runner.sha256(root / "study.json"),
            results_sha256=digest,
            packet_hashes={packet: {}},
        ),
    )
    dest = tmp_path / "results-viewer-ssh" / "minutes"
    args = root, digest, cid, packet[:7]
    assert not ms.has_minutes(*args)
    ms.publish_minutes(root, digest, dest)
    ms.publish_minutes(root, digest, dest)
    assert ms.has_minutes(*args)
    assert runner.read_json(root / "minutes-verified.json")["rows"] == 8
    data = ms.read_minutes(*args, "total", lo, hi, c)
    assert sum(data["profit"]) == F(metrics["net_profit_closed"]) > 0
    assert sum(data["buys"]) == row["total"]["buy_count"] > 0
    assert sum(data["sells"]) == row["total"]["sell_count"] > 0
    assert len(data["bars"]) == 4
    for _, values in data["bars"]:
        for j in (0, 3):
            equity, _, cash, free, used, base, idle, reserved, _ = (v[j] for v in values)
            assert equity + c == cash + base and free + used == cash and idle + reserved == base
        assert all(low <= o <= h and low <= v <= h for o, h, low, v in values)
    part = ms.read_minutes(*args, "total", lo + 60000, hi - 60000, c)
    assert all(part[k] == data[k][1:-1] for k in data)
    with pytest.raises(ValueError):
        ms.read_minutes(*args, "total", lo, hi + 60000, c)
    tape = dest / digest / (packet + ".bin.zst")
    assert tape.samefile(folder / "engine" / ms.FILE)
    with tape.open("r+b") as handle:
        handle.seek(ms.HEADER.size + 8)
        b = handle.read(1)
        handle.seek(-1, 1)
        handle.write(bytes([b[0] ^ 1]))
    with pytest.raises(ValueError):
        ms.publish_minutes(root, digest, dest)
    with pytest.raises(ValueError):
        ms.read_minutes(*args, "total", lo, hi, c)


def test_parallel_duplicate_fails_before_catalogue_activation(tmp_path: Path, engine: Path) -> None:
    root = tmp_path / "study"
    root.mkdir()
    packets = ("12-ohlc-a", "12-ohlc-b")
    folder = root / "runs" / packets[0]
    plan = _job(root, [(100, 105, 95, 104), (104, 125, 72, 117)])
    plan.update(output_dir=str(folder / "engine"), minute_balances_v1=True)
    result = runner.engine_run(engine, plan, folder)
    runner.write_json(folder / "verified.json", result)
    shutil.copytree(folder, folder.with_name(packets[1]))
    runner.write_json(root / "results.json", [{}, {}])
    digest = runner.sha256(root / "results.json")
    runner.write_json(
        root / "study.json", dict(minute_balances_v1=True, plans=dict.fromkeys(packets))
    )
    runner.write_json(
        root / "status.json",
        dict(
            status="COMPLETE",
            completed=2,
            total=2,
            study_sha256=runner.sha256(root / "study.json"),
            results_sha256=digest,
            packet_hashes=dict.fromkeys(packets),
        ),
    )
    dest = tmp_path / "minutes"
    with pytest.raises(ValueError, match="duplicate minute configuration"):
        ms.publish_minutes(root, digest, dest)
    assert not list(dest.iterdir())
    assert not (root / "minutes-verified.json").exists()
