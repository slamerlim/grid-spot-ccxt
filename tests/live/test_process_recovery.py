"""Real process exit after journal sync, before caller acknowledgement/indexing."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import signal
import subprocess
import sys
import time
import venv
from pathlib import Path

import pytest

from grid.exchange.spot import CCXTSpotTransport
from grid.live import __main__ as console
from grid.live.owner import LiveError, Owner
from grid.live.store import (
    _ZERO,
    Store,
    StoreError,
    _frame,
    decode,
    publish,
    read_snapshot,
    restore,
    venue_digest,
)
from grid.live.supervisor import PaperSupervisor
from tests.live.test_supervision import facts, settings
from tests.native.test_runtime import config


def test_failed_session_close_retains_owner_until_peer_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        state = tmp_path / "state"
        configuration = settings(tmp_path, ("okx", "gate"))
        supervisor = PaperSupervisor(Owner(state, configuration), tmp_path / "work")
        peer_waiting = asyncio.Event()
        release_peer = asyncio.Event()
        peer_finished = asyncio.Event()

        async def fail() -> None:
            await peer_waiting.wait()
            raise OSError("reader cleanup failed")

        async def finish_peer() -> None:
            peer_waiting.set()
            await release_peer.wait()
            peer_finished.set()

        monkeypatch.setattr(supervisor.accounts["gate"], "close", fail)
        monkeypatch.setattr(supervisor.accounts["okx"], "close", finish_peer)
        closing = asyncio.create_task(supervisor.close())
        try:
            await asyncio.wait_for(peer_waiting.wait(), 2)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(closing), 0.1)
            with pytest.raises(LiveError, match="cannot acquire/open binary store"):
                Owner(state, configuration)
            with pytest.raises(LiveError, match="already owned"):
                Owner(tmp_path / "second-state", configuration)
        finally:
            release_peer.set()
            with pytest.raises(OSError, match="reader cleanup failed"):
                await closing
            await asyncio.wait_for(peer_finished.wait(), 2)

        reopened = Owner(state, configuration)
        await reopened.close()

    asyncio.run(run())


def test_cli_releases_prestart_attachment_if_the_provider_fails(tmp_path: Path) -> None:
    state = tmp_path / "state"
    workspace = tmp_path / "work"
    configuration = tmp_path / "paper.json"
    configuration.write_text(json.dumps(settings(tmp_path, ("okx",))))
    owned: list[CCXTSpotTransport] = []

    async def attach(supervisor: PaperSupervisor) -> None:
        assert supervisor.owner._paper_workspace is None
        account = supervisor.accounts["okx"].account
        sender = CCXTSpotTransport("okx", account, mock_responses=[])
        reader = CCXTSpotTransport("okx", account, mock_responses=[])
        owned.extend((sender, reader))
        stream = await supervisor.watch_paper_account(sender, reader, {"BTC/USDT": "BTC-USDT"})
        assert not stream.stream.running
        raise ValueError("mock provider failed before startup")

    assert (
        console.main(
            [
                "--state",
                str(state),
                "--config",
                str(configuration),
                "supervise",
                "--workspace",
                str(workspace),
            ],
            attach_accounts=attach,
        )
        == 1
    )
    assert len(owned) == 2 and all(transport._closed for transport in owned)
    assert not workspace.exists()
    assert Store.verify(state)["sequence"] == 1
    with Store(state) as journal:
        records: list[str] = []
        journal.replay(lambda row: records.append(row["input"]["type"]))
    assert records == ["initialize"]


CHILD = r"""
import asyncio
import os
import sys
from pathlib import Path
import pytest_socket
from grid.live.owner import Owner
from grid.live.store import encode
from tests.native.test_runtime import NOW, config, fill, market, observation, seed, start

pytest_socket.disable_socket(allow_unix_socket=True)

async def run():
    root, stage = Path(sys.argv[1]), sys.argv[2]
    owner = Owner(root / "state", config(root))
    await seed(owner, market(owner.configuration))
    await start(owner)
    buy = (await owner.call({"type": "commands"}))[0]
    report = observation(buy, status="closed", filled=buy["amount"],
                         trades=[fill(buy, "durable-buy", NOW)])
    if stage == "fill":
        await owner.call({"type": "attempt", "id": buy["id"]})
        await owner.call(observation(buy))
    (root / "fixture.bin").write_bytes(encode({"buy": buy, "report": report}))
    journal = (root / "state" / "transactions.bin").stat()
    original = os.fsync
    def synced(fd):
        original(fd)
        current = os.fstat(fd)
        if (current.st_dev, current.st_ino) == (journal.st_dev, journal.st_ino):
            os._exit(73)
    os.fsync = synced
    await owner.call({"type": "attempt", "id": buy["id"]} if stage == "attempt" else report)
    raise AssertionError("journal fault was not reached")

asyncio.run(run())
"""


@pytest.mark.parametrize("stage", ["attempt", "fill"])
def test_process_exit_restores_exact_attempt_or_fill_and_verified_backup(
    tmp_path: Path, stage: str
) -> None:
    child = subprocess.run(
        [sys.executable, "-c", CHILD, str(tmp_path), stage],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert child.returncode == 73, child.stderr
    fixture = decode((tmp_path / "fixture.bin").read_bytes())

    async def run() -> None:
        configuration = config(tmp_path)
        owner = Owner(tmp_path / "state", configuration)
        try:
            status = await owner.call({"type": "status"})
            assert status["recovery_hold"] is True
            if stage == "attempt":
                buy = fixture["buy"]
                assert status["commands"][buy["id"]]["status"] == "attempted"
                assert buy["id"] not in {c["id"] for c in await owner.call({"type": "commands"})}
                assert status["markets"][0]["owned"] == "0"
            else:
                assert status["markets"][0]["owned"] == "1"
                assert status["markets"][0]["cost"] == "100.2"
                duplicate = await owner.call(fixture["report"])
                assert duplicate["funds"] == status["funds"]
                assert duplicate["markets"][0]["owned"] == "1"
                assert duplicate["markets"][0]["cost"] == "100.2"
                assert all(c["side"] == "buy" for c in await owner.call({"type": "commands"}))
                status = duplicate
            backup = await owner.call({"type": "backup", "directory": str(tmp_path / "backup")})
            assert backup["backup_verified"] is True and backup["activated"] is False
        finally:
            await owner.close()
        restored = Owner(tmp_path / "backup", configuration)
        try:
            recovered = await restored.call({"type": "status"})
            assert recovered["funds"] == status["funds"]
            assert recovered["markets"] == status["markets"]
            assert recovered["commands"] == status["commands"]
            assert recovered["recovery_hold"] is True
            if stage == "fill":
                duplicate = await restored.call(fixture["report"])
                assert duplicate["funds"] == recovered["funds"]
                assert duplicate["markets"] == recovered["markets"]
            else:
                with pytest.raises(LiveError, match="reconciled"):
                    await restored.call({"type": "attempt", "id": fixture["buy"]["id"]})
        finally:
            await restored.close()

    asyncio.run(run())


REBOOT_CHILD = r"""
import asyncio
import os
import signal
import sys
import time
from pathlib import Path
import pytest_socket
from grid.live.selection import P12_HOURS, feature_hour_ms
from grid.live.store import publish
from tests.live.test_supervision import facts, launch, service, settings
from tests.native.test_runtime import NOW

pytest_socket.disable_socket(allow_unix_socket=True)

async def run():
    root, stage = Path(sys.argv[1]), sys.argv[2]
    boot = sys.argv[3] if len(sys.argv) > 3 else None
    now = time.time_ns() // 1_000_000 if boot else NOW
    worker = await service(root, settings(root), clock=lambda: now)
    if boot:
        current_hour = now // feature_hour_ms * feature_hour_ms
        observed = facts(worker.cfg, at=current_hour)
        observed[0]["market"]["observed_ms"] = now
        observed[1]["observed_ms"] = observed[2]["observed_ms"] = now
        prices = ("100", "102", "100")
        observed[1]["rows"] = [
            [current_hour - (P12_HOURS - index) * feature_hour_ms, *([prices[index % 3]] * 4)]
            for index in range(P12_HOURS)
        ]
        await worker.feed(observed)
        await worker.control("resume", "operator", "paper boot drill", confirmed=True)
        assert (await worker.step())["working_orders"] == 18
        venue = worker.accounts["demo"]
    else:
        venue = await launch(worker)
    if boot == "paused":
        await worker.control("pause", "operator", "paused on purpose")
    control = "emergency_halt" if boot in ("running", "torn") else "resume"
    packet = {
        "session": worker.session, "sequence": 1, "events": [],
        "control": {
            "action": control, "actor": "test", "reason": "old session", "confirmed": True,
        },
    }
    publish(worker.workspace, "input.bin", packet)
    with (worker.workspace / "monitor.bin.partial").open("xb") as out:
        out.write(b"unfinished monitoring")
        out.flush()
        os.fsync(out.fileno())
    venue.match(next(iter(venue.orders)), now - 1)
    rename, write = os.rename, os.write
    input_fault = stage in ("input_pending", "input_torn")
    boundary = "input.bin.partial" if input_fault else "venue.bin.partial"

    def interrupted_rename(source, dest, **kw):
        if source == boundary:
            os.kill(os.getpid(), signal.SIGKILL)
        rename(source, dest, **kw)

    def interrupted_write(fd, payload):
        if os.readlink(f"/proc/self/fd/{fd}").endswith("/" + boundary):
            write(fd, payload[:17])
            os.fsync(fd)
            os.kill(os.getpid(), signal.SIGKILL)
        return write(fd, payload)

    if input_fault:
        await worker._save_accounts()
    if stage in ("torn", "input_torn"):
        os.write = interrupted_write
    else:
        os.rename = interrupted_rename
    if input_fault:
        publish(worker.workspace, "input.bin", dict(packet, sequence=2))
    else:
        await worker._save_accounts()
    raise AssertionError("boot fault boundary not reached")

asyncio.run(run())
"""


@pytest.mark.parametrize("stage", ["complete", "torn", "clock"])
def test_supervisor_reboot_reconciles_the_durable_image_and_rejects_old_control(
    tmp_path: Path, stage: str
) -> None:
    from tests.native.test_runtime import NOW

    child = subprocess.run(
        [sys.executable, "-c", REBOOT_CHILD, str(tmp_path), stage],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert child.returncode == -signal.SIGKILL, child.stderr
    workspace = tmp_path / "work"
    journal = tmp_path / "state/transactions.bin"
    previous_journal = journal.read_bytes()
    prior = (workspace / "venue.bin").read_bytes()
    partial_file = workspace / "venue.bin.partial"
    interrupted = partial_file.read_bytes()
    old_session = read_snapshot(workspace, "input.bin")["session"]

    async def run() -> None:
        worker = PaperSupervisor(
            Owner(tmp_path / "state", settings(tmp_path)),
            workspace,
            clock=lambda: NOW - 1000 if stage == "clock" else NOW + 60001,
        )
        try:
            if stage != "complete":
                failure = StoreError if stage == "torn" else ValueError
                message = "interrupted venue snapshot" if stage == "torn" else "wall clock behind"
                with pytest.raises(failure, match=message):
                    await worker.start()
                assert journal.read_bytes() == previous_journal
                if stage == "torn":
                    assert partial_file.read_bytes() == interrupted
                    assert (workspace / "venue.bin").read_bytes() == prior
                monitor = read_snapshot(workspace, "monitor.bin")
                assert not monitor["status"]["running"] and monitor["status"]["recovery_hold"]
            else:
                status = await worker.start()
                assert not status["running"] and not status["recovery_hold"]
                assert status["markets"][0]["owned"] == "1" and status["working_orders"] == 17
                assert not partial_file.exists()
                assert (workspace / "venue.bin").read_bytes() == interrupted
                status = await worker.step()
                assert not status["running"] and status["markets"][0]["owned"] == "1"
                assert worker.last_input == 0
            assert worker.session != old_session and not worker.accounts["demo"].calls["place"]
            archived = workspace / ("monitor.bin.interrupted-" + worker.session)
            assert archived.read_bytes() == b"unfinished monitoring"
            if stage == "complete":
                await worker.feed(facts(worker.cfg, at=NOW + 60001)[::2])
                await worker.control("resume", "operator", "verified after boot", confirmed=True)
                status = await worker.step()
                orders = worker.accounts["demo"].orders.values()
                assert status["running"] and status["markets"][0]["owned"] == "1"
                assert sum(o["side"] == "sell" and o["status"] == "open" for o in orders) == 1
                assert worker.accounts["demo"].calls.get("place") == 1
        finally:
            await worker.close()

    asyncio.run(run())


def test_paper_service_preflight_requires_the_installed_release(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[2]
    unit = (root / "deploy/grid-paper.service").read_text().replace("\\\n", " ").splitlines()
    (start,) = [
        shlex.split(line.partition("=")[2]) for line in unit if line.startswith("ExecStart=")
    ]
    (check,) = [
        shlex.split(line.partition("=")[2])
        for line in unit
        if line.startswith(f"ExecStartPre={start[0]} ")
    ]
    assert start[0] == "/opt/grid-paper-release/bin/python"
    release = tmp_path / "release"
    venv.create(release, with_pip=False, symlinks=True)
    python = release / "bin" / "python"
    site = Path(
        subprocess.check_output(
            [str(python), "-I", "-c", 'import sysconfig; print(sysconfig.get_path("purelib"))'],
            text=True,
            timeout=10,
        ).strip()
    )
    checkout = tmp_path / "checkout" / "grid"
    checkout.mkdir(parents=True)
    (checkout / "__init__.py").write_text('raise RuntimeError("checkout imported")\n')
    (site / "editable.pth").write_text(f"{checkout.parent}\n")
    args = [str(python), *check[1:-1], str(release)]
    refused = subprocess.run(args, capture_output=True, text=True, timeout=10, check=False)
    assert refused.returncode == 1 and "installed in the pinned release" in refused.stderr

    installed = site / "grid"
    installed.mkdir()
    (installed / "__init__.py").touch()
    subprocess.run(args, check=True, timeout=10)


@pytest.mark.parametrize(
    "prior",
    [
        "running",
        "paused",
        "torn",
        "wrong_account",
        "corrupt_committed",
        "input_pending",
        "input_torn",
        "input_symlink",
    ],
)
def test_paper_boot_service_reopens_the_same_workspace(tmp_path: Path, prior: str) -> None:
    root = Path(__file__).resolve().parents[2]
    workspace = tmp_path / "work"
    state = tmp_path / "state"
    configuration = tmp_path / "paper.json"
    configuration.write_text(json.dumps(settings(tmp_path)))
    committed_fault = prior in ("wrong_account", "corrupt_committed")
    input_fault = prior in ("input_pending", "input_torn")
    bad_link = prior == "input_symlink"
    seeded = subprocess.run(
        [
            sys.executable,
            "-c",
            REBOOT_CHILD,
            str(tmp_path),
            prior if input_fault or prior == "torn" else "complete",
            "running" if committed_fault or input_fault or bad_link else prior,
        ],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert seeded.returncode == -signal.SIGKILL, seeded.stderr
    input_path = workspace / "input.bin"
    previous_input = input_path.read_bytes()
    partial_input = workspace / "input.bin.partial"
    interrupted_input = partial_input.read_bytes() if input_fault else b""
    previous_session = read_snapshot(workspace, "input.bin")["session"]
    journal = state / "transactions.bin"
    previous_journal = journal.read_bytes()
    unit = (root / "deploy/grid-paper.service").read_text().splitlines()
    assert "PrivateTmp=no" in unit
    for directive in ("RequiresMountsFor=", "ReadWritePaths="):
        assert any(
            "/tmp" in line.removeprefix(directive).split()
            for line in unit
            if line.startswith(directive)
        )
    (entry,) = [line.removeprefix("ExecStart=") for line in unit if line.startswith("ExecStart=")]
    paths = {
        "/var/lib/grid-paper/state": str(state),
        "/etc/grid/paper.json": str(configuration),
        "/var/lib/grid-paper/work": str(workspace),
    }
    command = [sys.executable, *(paths.get(arg, arg) for arg in shlex.split(entry)[1:])]
    assert "--resume-after-reboot" in command and "--public-stream" not in command
    if prior == "torn" or committed_fault or bad_link:
        pending = workspace / "venue.bin.partial"
        target = tmp_path / "outside-input"
        if committed_fault:
            pending.rename(tmp_path / "retained-pending.bin")
            pending = workspace / "venue.bin"
            if prior == "wrong_account":
                image = read_snapshot(workspace, "venue.bin")
                image["venues"]["demo"]["account"] = "foreign-invented"
                image["digest"] = venue_digest(image["venues"])
                publish(workspace, "venue.bin", image)
            else:
                pending.write_bytes(b"corrupt committed venue fixture")
        elif bad_link:
            target.write_bytes(b"outside workspace")
            pending = partial_input
            pending.symlink_to(target)
        refused_image = pending.read_bytes()
        refused = subprocess.run(
            [*command, "--cycles", "1"], cwd=root, capture_output=True, text=True, timeout=20
        )
        assert refused.returncode == 1, refused.stderr
        monitor = read_snapshot(workspace, "monitor.bin")
        assert monitor["session"] != previous_session and not monitor["status"]["running"]
        assert monitor["status"]["recovery_hold"] and monitor["input_sequence"] == 0
        assert monitor["status"]["hold_reason"]
        if prior == "wrong_account":
            assert monitor["status"]["hold_reason"] == "account scope changed"
        if bad_link:
            assert pending.is_symlink()
            assert target.read_bytes() == b"outside workspace"
        assert journal.read_bytes() == previous_journal and pending.read_bytes() == refused_image
        assert input_path.read_bytes() == previous_input
        return
    armed = prior != "paused"
    monitor_path = workspace / "monitor.bin"

    def launch_service(previous: str, *, expected_places: int) -> str:
        # Each invocation gets a new PID and reopens the same binary workspace.
        prior_input = input_path.read_bytes()
        with subprocess.Popen(
            command, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        ) as child:
            try:
                deadline = time.monotonic() + 20
                published = False
                while time.monotonic() < deadline and child.poll() is None:
                    before = monitor_path.stat()
                    try:
                        monitor = read_snapshot(workspace, "monitor.bin")
                    except StoreError:
                        if os.path.samestat(before, monitor_path.stat()):
                            raise
                        continue  # The strict reader can catch the inode as it is replaced.
                    status = monitor["status"]
                    if (
                        monitor["session"] != previous
                        and not status["recovery_hold"]
                        and status["running"] is armed
                        and status["working_orders"] == (18 if armed else 17)
                        and monitor["calls"]["demo"].get("place", 0) == expected_places
                    ):
                        if input_fault and expected_places:
                            if not published:
                                assert input_path.read_bytes() == prior_input
                                publish(
                                    workspace,
                                    "input.bin",
                                    dict(
                                        session=monitor["session"],
                                        sequence=1,
                                        events=[],
                                        control=dict(
                                            action="backup",
                                            actor="test",
                                            reason="new session after interrupted input",
                                            confirmed=True,
                                        ),
                                    ),
                                )
                                archived = workspace / (
                                    "input.bin.interrupted-" + monitor["session"]
                                )
                                assert archived.read_bytes() == interrupted_input
                                published = True
                            if monitor["input_sequence"] != 1:
                                time.sleep(0.02)
                                continue
                        break
                    time.sleep(0.02)
                else:
                    error = child.communicate()[1] if child.poll() is not None else "timed out"
                    pytest.fail(f"paper supervisor did not start: {error}")
                status = monitor["status"]
                assert status["running"] is armed and not status["recovery_hold"]
                assert bool(status.get("restart_armed")) is armed
                assert status["markets"][0]["owned"] == "1"
                assert status["working_orders"] == (18 if armed else 17)
                assert monitor["input_sequence"] == int(published)
                if not published:
                    assert input_path.read_bytes() == prior_input
                assert monitor["calls"]["demo"].get("place", 0) == expected_places
                assert not monitor["calls"]["demo"].get("cancel", 0)
                orders = read_snapshot(workspace, "venue.bin")["venues"]["demo"]["orders"]
                assert [o["amount"] for o in orders.values() if o["side"] == "sell"] == (
                    ["1"] if armed else []
                )
                child.send_signal(signal.SIGTERM)
                output, error = child.communicate(timeout=20)
                assert child.returncode == 0, error
                assert json.loads(output)["live_enabled"] is False
                assert (
                    bool(read_snapshot(workspace, "monitor.bin")["status"].get("restart_armed"))
                    is armed
                )
                return str(monitor["session"])
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)

    restarted = launch_service(previous_session, expected_places=int(armed))
    if armed:
        assert launch_service(restarted, expected_places=0) != restarted
    assert journal.read_bytes().startswith(previous_journal)
    if input_fault:
        receipts = [
            (Store.verify(path, require_backup_receipt=True), path)
            for path in (workspace / "backups").iterdir()
        ]
        receipt, backup = max(receipts, key=lambda pair: pair[0]["sequence"])
        destination = tmp_path / "restored"
        assert restore(backup, destination) == receipt
        restored = (destination / "transactions.bin").read_bytes()
        assert restored == (backup / "transactions.bin").read_bytes()
        assert len(restored) > len(previous_journal) and journal.read_bytes().startswith(restored)
    with journal.open("rb") as handle:
        size = os.fstat(handle.fileno()).st_size
        offset, seq, digest = 0, 1, _ZERO
        resumes = 0
        seller_attempts = 0
        while offset < size:
            record, offset, digest = _frame(handle.fileno(), offset, seq, digest, size)
            kind = record["input"]["type"]
            resumes += kind == "resume_after_reboot"
            if kind == "attempt_batch":
                for command in record["command_changes"].values():
                    if command["kind"] == "PlaceLimit" and command["side"] == "sell":
                        assert resumes == 1
                        seller_attempts += 1
            seq += 1
    assert (resumes, seller_attempts) == ((2, 1) if armed else (0, 0))
