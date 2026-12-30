"""Guardrails for the offline, separately timed supervised paper experiment."""

import asyncio
import os
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from grid.live.runtime import HOUR
from grid.live.store import Store, StoreError, decode, read_snapshot
from grid.live.supervisor import PaperSupervisor
from scripts import soak_supervised as soak


def test_top200_invented_roster_and_real_pacing(tmp_path: Path) -> None:
    config = soak.configuration(tmp_path, smoke=False)
    assert config["mode"] == "paper" and not config["live_enabled"]
    assert config["profile"]["configuration"]["portfolio_selection_v1"]["top_k"] == 200
    venues = config["venues"]
    assert len({v["account"] for v in venues}) == 7
    assert all(
        v["allocated_usdt"] == "1000000"
        and v["account"].startswith("invented-soak-")
        and v["requests_per_second"] == 20
        and v["request_weights"]["account"] == 2
        for v in venues
    )
    roster = soak.markets(config, 123)
    assert len({m["symbol"] for m in roster}) == 201
    assert {m["venue"] for m in roster} == set(soak.VENUES)
    assert all(m["quote"] == "USDT" and m["spot"] and not m["leveraged"] for m in roster)


@pytest.mark.parametrize(
    ("elapsed", "wall"),
    [(30_001, 30_001), (10_000, 61_000), (10_000, -1), (-1, 0), (12_001, 10_000)],
)
def test_stalls_and_time_discontinuities_rejected(elapsed: int, wall: int) -> None:
    soak.check_clock(100, 200, 10_100, 10_201)
    with pytest.raises(RuntimeError, match="observation clock gap"):
        soak.check_clock(100, 200, 100 + elapsed, 200 + wall)


def test_exclusive_work_area_and_copy_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(FileExistsError):
        soak.supervise(tmp_path, smoke=True)
    with pytest.raises(RuntimeError, match="absolute"):
        soak.supervise(tmp_path / ".." / "refused", smoke=True)
    monkeypatch.setattr(soak, "MIN_FREE", 0)
    assert soak.capacity(tmp_path, soak.MAX_BYTES - 1) == 0
    with pytest.raises(RuntimeError, match="budget"):
        soak.capacity(tmp_path, soak.MAX_BYTES)
    monkeypatch.setattr(soak, "MIN_FREE", 1 << 63)
    with pytest.raises(RuntimeError, match="budget"):
        soak.capacity(tmp_path)


def test_verified_restore_requires_own_journal_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(soak, "MIN_FREE", 0)
    with Store(tmp_path / "state") as journal:
        journal.replay(lambda _: None)
        journal.append({"event": "own"})
        journal.backup(tmp_path / "own")
        journal.append({"event": "later"})
    with Store(tmp_path / "other") as journal:
        journal.replay(lambda _: None)
        journal.append({"event": "other"})
        journal.backup(tmp_path / "foreign")
    receipt = soak.restore_checked(tmp_path, tmp_path / "own", "good")
    assert receipt["backup_verified"] and not receipt["activated"] and receipt["sequence"] == 1
    with pytest.raises(RuntimeError, match="journal prefix"):
        soak.restore_checked(tmp_path, tmp_path / "foreign", "wrong")
    with (tmp_path / "own/transactions.bin").open("ab") as data:
        data.write(b"torn")
    with pytest.raises(StoreError):
        soak.restore_checked(tmp_path, tmp_path / "own", "torn")
    assert not (tmp_path / "torn").exists()


def test_observer_marks_a_clock_gap_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(soak, "MIN_FREE", 0)
    run = tmp_path / "stalled"
    original = soak.check_clock

    def jump(last: int, prior_utc: int, now: int, wall: int) -> None:
        if (run / "monitor.bin").exists():
            wall += 60_000
        original(last, prior_utc, now, wall)

    monkeypatch.setattr(soak, "check_clock", jump)
    with pytest.raises(RuntimeError, match="observation clock gap"):
        soak.supervise(run, smoke=True)
    status = read_snapshot(run, "monitor.bin")
    assert not status["complete"] and not status["observed_48h"]
    assert status["latest"]["kind"] == "failed"
    assert Store.verify(run / "observer")["sequence"] == status["sequence"] == 2


def test_minute_boundary_requires_new_book_and_rechecks_valuation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 3 * HOUR + soak.MINUTE - 150
    monkeypatch.setattr(soak, "utc", lambda: now)
    pipe = MagicMock()
    trial = soak.Trial(tmp_path, True, pipe, os.getppid())
    trial.rules = trial.hour = 3 * HOUR
    trial.s = MagicMock(spec=PaperSupervisor)
    alert = {"valuation_unavailable": 200}

    async def tick() -> soak.Row:
        nonlocal now
        now += 350
        trial.s.alerts = alert
        return dict(running=True, emergency=False, recovery_hold=False, commands={})

    supervisor = trial.s
    assert isinstance(supervisor, MagicMock)
    supervisor.step.side_effect = tick
    with pytest.raises(RuntimeError, match="unexpected supervision alert"):
        asyncio.run(trial.drain())
    # The first alert was due to a minute rollover. A fresh quote is required
    # despite the sub-second age, and the second alert must remain fatal.
    assert supervisor.step.await_count == supervisor.feed.await_count == 2
    before, after = (call.args[0] for call in supervisor.feed.await_args_list)
    assert len(before) == len(after) == 201
    assert before[0]["observed_ms"] % soak.MINUTE == soak.MINUTE - 150
    assert after[0]["observed_ms"] - before[0]["observed_ms"] == 350
    pipe.send_bytes.assert_called_once()
    event = decode(pipe.send_bytes.call_args.args[0])
    assert event["kind"] == "rollover" and event["alerts"] == alert
