"""The retained execution/failure contract exercised by the Python owner.

These fixtures contain observable financial outcomes, not a translated copy of
the new implementation. They run without any C++ binary or exchange transport.
"""

from __future__ import annotations

import asyncio
import copy
import ctypes
import errno
import inspect
import json
import os
import threading
from pathlib import Path
from typing import Any

import pytest

from grid.live import __main__ as console
from grid.live.owner import LiveError, Owner
from grid.live.store import DetachedAccounts, Store, StoreError, _Backup, encode, identity
from grid.native.connection import OfflineGateway, SyntheticAccount
from tests.native import test_cohesion_audit as cohesion
from tests.native import test_runtime as contract


def test_backup_refuses_replacement_between_verification_and_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        owner = Owner(tmp_path / "state", contract.config(tmp_path))
        destination = tmp_path / "backup"
        confirm = owner._runtime._confirm_backup

        def replace(
            request: dict[str, Any], backup: _Backup, result: dict[str, Any] | Exception
        ) -> dict[str, Any]:
            assert isinstance(result, dict) and result["backup_verified"]
            path = destination / "transactions.bin"
            alternative = destination / "replacement.bin"
            alternative.write_bytes(path.read_bytes())
            alternative.replace(path)
            return confirm(request, backup, result)

        try:
            monkeypatch.setattr(owner._runtime, "_confirm_backup", replace)
            with pytest.raises(LiveError, match="replaced or changed"):
                await owner.call({"type": "backup", "directory": str(destination)})
            assert not owner.send_current(None)
        finally:
            await owner.close()

    asyncio.run(run())


def test_backup_copy_failure_fences_writer_and_preserves_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        state = tmp_path / "state"
        destination = tmp_path / "backup"
        owner = Owner(state, contract.config(tmp_path))
        sync = os.fsync

        def out_of_space(fd: int) -> None:
            if Path(os.readlink(f"/proc/self/fd/{fd}")) == destination / "transactions.bin":
                raise OSError(errno.ENOSPC, "injected backup capacity failure")
            sync(fd)

        try:
            journal = state / "transactions.bin"
            prefix = journal.read_bytes()
            with monkeypatch.context() as patch:
                patch.setattr(os, "fsync", out_of_space)
                with pytest.raises(LiveError, match="backup publication failed"):
                    await owner.call({"type": "backup", "directory": str(destination)})
            assert not owner.send_current(None)
            with pytest.raises(LiveError, match="requires reopen"):
                await owner.call({"type": "status"})
            assert journal.read_bytes().startswith(prefix)
            assert (destination / "transactions.bin").read_bytes() == prefix
            with pytest.raises(StoreError, match="missing backup publication receipt"):
                Store.verify(destination, True)
        finally:
            await owner.close()

    asyncio.run(run())


def test_single_order_gateway_avoids_discarded_status_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.live.test_fast_acknowledgements import financial

    async def run() -> None:
        configuration = contract.config(tmp_path)
        owner = Owner(tmp_path / "state", configuration)
        account = SyntheticAccount()
        gateway = OfflineGateway(owner, account)

        async def dispatch(command: dict[str, Any]) -> dict[str, Any]:
            def unwanted_status() -> dict[str, Any]:
                raise AssertionError("gateway discarded a full runtime status")

            with monkeypatch.context() as scope:
                scope.setattr(owner._runtime, "status", unwanted_status)
                return await gateway.dispatch(command["id"])

        try:
            bridge: Any = owner
            await contract.seed(bridge, contract.market(configuration))
            await contract.start(bridge)
            commands = sorted(await owner.call({"type": "commands"}), key=lambda c: int(c["id"]))
            assert len(commands) == 18
            for command in commands:
                assert (await dispatch(command))["status"] == "open"
            first, second = commands[:2]
            for index, command in enumerate((first, second)):
                if index:
                    await contract.book(bridge, contract.market(configuration), "95")
                await owner.call(
                    contract.observation(
                        command,
                        status="closed",
                        filled=command["amount"],
                        trades=[contract.fill(command, f"buy-{index}", contract.NOW - 2 + index)],
                    )
                )
                pending = await owner.call({"type": "commands"})
                assert len(pending) == 1
                if index == 0:
                    assert pending[0]["side"] == "sell"
                    assert (await dispatch(pending[0]))["status"] == "open"
                else:
                    assert pending[0]["kind"] == "Cancel"
                    assert (await dispatch(pending[0]))["status"] == "canceled"
            replacement = await owner.call({"type": "commands"})
            assert len(replacement) == 1 and replacement[0]["side"] == "sell"
            before = await financial(owner)
            await owner.close()
            owner = Owner(tmp_path / "state", configuration)
            recovered = await financial(owner)
            assert recovered["status"]["recovery_hold"] is True
            recovered["status"]["recovery_hold"] = before["status"]["recovery_hold"]
            assert recovered == before
        finally:
            await owner.close()

    asyncio.run(run())


def python_owner(library: Path, directory: Path, configuration: dict[str, Any]) -> Owner:
    """Adapt the old test constructor only; no native code is used."""
    return Owner(directory, configuration)


CONTRACTS = [
    "test_entire_grid_and_confirmed_sell_replacement",
    "test_native_rechecks_raw_instrument_even_when_unflagged",
    "test_leverage_revocation_keeps_owned_inventory_and_tp",
    "test_venue_cash_isolation_and_more_than_32_venues",
    "test_verified_binary_history_and_corruption",
    "test_profile_changes_and_duplicate_owner_are_refused",
    "test_global_exit_completes_once_for_multiple_allocations",
    "test_actual_fee_overrun_is_posted_and_hold_survives_restart",
    "test_catalogue_rejection_does_not_drop_later_symbols",
    "test_fill_ordering_advances_across_owned_orders",
    "test_cancelled_callers_cannot_overflow_native_queue",
]


@pytest.mark.parametrize("name", CONTRACTS)
def test_retained_execution_contract(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(contract, "Owner", python_owner)
    monkeypatch.setattr(contract, "NativeError", LiveError)
    function = getattr(contract, name)
    available = {
        "library": Path("/unused/no-native-library"),
        "tmp_path": tmp_path,
        "monkeypatch": monkeypatch,
    }
    function(**{name: available[name] for name in inspect.signature(function).parameters})


@pytest.mark.parametrize("defect", ["fee", "identity", "cumulative", "timestamp"])
def test_invalid_batch_is_atomic(
    defect: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(contract, "Owner", python_owner)
    monkeypatch.setattr(contract, "NativeError", LiveError)
    contract.test_invalid_fill_batch_posts_nothing(Path("/unused"), tmp_path, defect)


@pytest.mark.parametrize(
    "name",
    [
        "test_future_book_cannot_trigger_portfolio_exit",
        "test_unknown_selection_option_is_rejected",
        "test_future_market_rules_cannot_rank_or_reserve",
        "test_omitted_venue_seat_option_is_supported",
        "test_previous_round_sell_replay_retains_new_grid",
        "test_global_scope_name_cannot_be_a_venue",
    ],
)
def test_retained_risk_contract(name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cohesion, "Owner", python_owner)
    monkeypatch.setattr(cohesion, "NativeError", LiveError)
    getattr(cohesion, name)(Path("/unused"), tmp_path)


@pytest.mark.parametrize("refresh", [False, True])
def test_dispatch_rechecks_rules(
    refresh: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cohesion, "Owner", python_owner)
    monkeypatch.setattr(cohesion, "NativeError", LiveError)
    cohesion.test_queued_buy_rechecks_rules_age_at_send(Path("/unused"), tmp_path, refresh)


def test_no_native_library_and_binary_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("Python engine must not load a shared library")

    monkeypatch.setattr(ctypes, "CDLL", forbidden)

    async def run() -> None:
        configuration = contract.config(tmp_path)
        directory = tmp_path / "python"
        owner = Owner(directory, configuration)
        try:
            await contract.seed(owner, contract.market(configuration))  # type: ignore[arg-type]
            await contract.start(owner)  # type: ignore[arg-type]
            commands = await owner.call({"type": "commands"})
            assert len(commands) == 18 and {c["side"] for c in commands} == {"buy"}
            await owner.call({"type": "attempt", "id": commands[0]["id"]})
            backup = await owner.call({"type": "backup", "directory": str(tmp_path / "backup")})
            assert backup["backup_verified"] is True
        finally:
            await owner.close()
        restored = Owner(tmp_path / "backup", configuration)
        try:
            status = await restored.call({"type": "status"})
            assert status["implementation"] == "python" and status["recovery_hold"] is True
            assert status["working_orders"] == 18
            assert status["commands"][commands[0]["id"]]["status"] == "attempted"
        finally:
            await restored.close()
        assert Store.verify(tmp_path / "backup", True)["backup_verified"] is True
        assert {path.suffix for path in directory.iterdir()} <= {".bin", ".lock"}

    asyncio.run(run())


def test_cancelled_close_retains_admitted_commit(tmp_path: Path) -> None:
    async def run() -> None:
        configuration = contract.config(tmp_path)
        owner = Owner(tmp_path / "python", configuration)
        entered, release = threading.Event(), threading.Event()
        original = owner._call

        def blocked(request: bytes | DetachedAccounts) -> Any:
            entered.set()
            assert release.wait(5)
            return original(request)

        owner._call = blocked  # type: ignore[method-assign]
        admitted = asyncio.create_task(owner.call({"type": "audit", "kind": "admitted"}))
        while not entered.is_set():
            await asyncio.sleep(0)
        admitted.cancel()
        with pytest.raises(asyncio.CancelledError):
            await admitted
        closing = asyncio.create_task(owner.close())
        await asyncio.sleep(0)
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        release.set()
        await owner.close()
        reopened = Owner(tmp_path / "python", configuration)
        try:
            assert (await reopened.call({"type": "status"}))["sequence"] == 2
        finally:
            await reopened.close()

    asyncio.run(run())


def _cli_example(tmp_path: Path) -> Path:
    # CLI processes in separate test directories still share venue/account locks.
    example = Path(__file__).resolve().parents[2] / "research/python_paper.example.json"
    config = json.loads(example.read_bytes())
    config["profile_path"] = str(example.parent / config["profile_path"])
    for venue in config["venues"]:
        venue["account"] = "test-" + identity([str(tmp_path), venue["id"]])[:24]
    path = tmp_path / "paper.json"
    path.write_text(json.dumps(config))
    return path


def test_python_cli_has_no_library_argument(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from grid.cli import main

    config = _cli_example(tmp_path)
    assert (
        main(["live", "--state", str(tmp_path / "state"), "--config", str(config), "status"]) == 0
    )
    assert '"implementation": "python"' in capsys.readouterr().out
    assert (
        console.main(["--state", str(tmp_path / "state"), "--config", str(config), "status"]) == 0
    )


def test_omitted_scope_targets_disable_them(tmp_path: Path) -> None:
    async def run() -> None:
        configuration = contract.config(tmp_path)
        del configuration["profile"]["configuration"]["exchange_tp_pct"]
        del configuration["profile"]["configuration"]["global_tp_pct"]
        owner = Owner(tmp_path / "state", configuration)
        try:
            assert owner._runtime.venue_target == owner._runtime.global_target == 0
            await contract.seed(owner, contract.market(configuration))  # type: ignore[arg-type]
            await contract.start(owner)  # type: ignore[arg-type]
            assert len(await owner.call({"type": "commands"})) == 18
        finally:
            await owner.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "field,value", [("side", "sell"), ("type", "market"), ("order_type", "market")]
)
def test_conflicting_trade_terms_do_not_post(
    field: str,
    value: str,
    tmp_path: Path,
) -> None:
    async def run() -> None:
        configuration = contract.config(tmp_path)
        directory = tmp_path / "state"
        owner = Owner(directory, configuration)
        try:
            await contract.seed(owner, contract.market(configuration))  # type: ignore[arg-type]
            await contract.start(owner)  # type: ignore[arg-type]
            command = (await owner.call({"type": "commands"}))[0]
            await owner.call({"type": "attempt", "id": command["id"]})
            trade = contract.fill(command, "conflict", contract.NOW)
            trade[field] = value
            before = copy.deepcopy((await owner.call({"type": "status"}))["funds"])
            with pytest.raises(LiveError, match="trade terms conflict"):
                await owner.call(
                    contract.observation(
                        command, status="closed", filled=command["amount"], trades=[trade]
                    )
                )
        finally:
            await owner.close()
        restored = Owner(directory, configuration)
        try:
            status = await restored.call({"type": "status"})
            assert status["funds"] == before
            assert status["markets"][0]["owned"] == "0"
            assert status["recovery_hold"] is True
        finally:
            await restored.close()

    asyncio.run(run())


@pytest.mark.parametrize("operation", ["market", "book", "tick", "bars", "ohlcv"])
@pytest.mark.parametrize("value", [-1, 2**64 - 1, 253402300740001, 1.5, True])
def test_invalid_timestamps_never_enter_state(operation: str, value: Any, tmp_path: Path) -> None:
    async def run() -> None:
        configuration = contract.config(tmp_path)
        owner = Owner(tmp_path / "state", configuration)
        try:
            row = contract.market(configuration)
            await contract.seed(owner, row)  # type: ignore[arg-type]
            requests = {
                "market": {"type": "market", "market": {**row, "observed_ms": value}},
                "book": {
                    "type": "book",
                    "market": row["id"],
                    "bid": "100",
                    "ask": "101",
                    "observed_ms": value,
                },
                "tick": {"type": "tick", "now_ms": value},
                "bars": {"type": "bars", "market": row["id"], "observed_ms": value, "bars": []},
                "ohlcv": {
                    "type": "ohlcv",
                    "market": row["id"],
                    "observed_ms": contract.NOW,
                    "rows": [[value, "100", "100", "100", "100"]],
                },
            }
            with pytest.raises(LiveError):
                await owner.call(requests[operation])
        finally:
            await owner.close()

    asyncio.run(run())


@pytest.mark.parametrize("value", [100, 100.0, True, "NaN", "Infinity"])
def test_nonexact_money_is_rejected(value: Any, tmp_path: Path) -> None:
    async def run() -> None:
        configuration = contract.config(tmp_path)
        owner = Owner(tmp_path / "state", configuration)
        try:
            row = contract.market(configuration)
            await owner.call({"type": "market", "market": row})
            with pytest.raises(LiveError):
                await owner.call(
                    {
                        "type": "book",
                        "market": row["id"],
                        "bid": value,
                        "ask": "101",
                        "observed_ms": contract.NOW,
                    }
                )
        finally:
            await owner.close()

    asyncio.run(run())


def test_cli_binary_replay_requires_fresh_directory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configuration = _cli_example(tmp_path)
    events = tmp_path / "events.bin"
    events.write_bytes(encode([{"type": "audit", "kind": "replay-proof"}]))
    arguments = [
        "--state",
        str(tmp_path / "replay"),
        "--config",
        str(configuration),
        "replay",
        str(events),
    ]
    assert console.main(arguments) == 0
    assert '"sequence": 2' in capsys.readouterr().out
    assert console.main(arguments) == 1
