from __future__ import annotations

import asyncio
import ctypes
import json
import os
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from grid.native.owner import NativeError, Owner
from tests.native.test_runtime import NOW, book, config, fill, market, observation, seed, start


def legacy_fixture_owner(library: Path, directory: Path, configuration: dict[str, Any]) -> Owner:
    # Only the frozen, synthetic v1 comparison fixture predates the policy ABI.
    # A real Owner must refuse it before creating a state directory.
    with pytest.raises(NativeError, match="native instrument policy is missing"):
        Owner(library, directory, configuration)
    assert not directory.exists()
    with patch("grid.native.owner._verify_instrument_policy"):
        return Owner(library, directory, configuration)


def test_future_book_cannot_trigger_portfolio_exit(library: Path, tmp_path: Path) -> None:
    async def scenario() -> None:
        configuration = config(tmp_path)
        owner = Owner(library, tmp_path / "state", configuration)
        try:
            row = market(configuration)
            await seed(owner, row)
            await start(owner)
            buy = min(await owner.call({"type": "commands"}), key=lambda row: int(row["id"]))
            await owner.call({"type": "attempt", "id": buy["id"]})
            await owner.call(
                observation(
                    buy,
                    status="closed",
                    filled=buy["amount"],
                    trades=[fill(buy, "buy", NOW - 100)],
                )
            )
            await owner.call(
                {
                    "type": "book",
                    "market": row["id"],
                    "bid": "104",
                    "ask": "104.01",
                    "observed_ms": NOW + 1000,
                }
            )
            status = await owner.call({"type": "tick", "now_ms": NOW})
            assert status["cycles"]["*"]["signals"] == 0
            assert not status["markets"][0]["global_exit"]
            status = await owner.call({"type": "tick", "now_ms": NOW + 1000})
            assert status["cycles"]["*"]["signals"] == 1
            assert status["markets"][0]["global_exit"]
        finally:
            await owner.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("refresh_rules", [False, True])
def test_queued_buy_rechecks_rules_age_at_send(
    library: Path, tmp_path: Path, refresh_rules: bool
) -> None:
    async def scenario() -> None:
        configuration = config(tmp_path)
        configuration["rules_age_ms"] = 1000
        owner = Owner(library, tmp_path / "state", configuration)
        try:
            row = market(configuration)
            await seed(owner, row)
            await start(owner)
            buy = min(await owner.call({"type": "commands"}), key=lambda row: int(row["id"]))
            at = NOW + 2000
            await owner.call(
                {
                    "type": "book",
                    "market": row["id"],
                    "bid": "100",
                    "ask": "100.01",
                    "observed_ms": at,
                }
            )
            if refresh_rules:
                await owner.call({"type": "market", "market": {**row, "observed_ms": at}})
            await owner.call({"type": "tick", "now_ms": at})
            if refresh_rules:
                attempted = await owner.call({"type": "attempt", "id": buy["id"]})
                assert attempted["status"] == "attempted"
            else:
                with pytest.raises(NativeError, match="fresh market rules"):
                    await owner.call({"type": "attempt", "id": buy["id"]})
        finally:
            await owner.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("include_null_rules", [False, True])
def test_eligible_market_requires_explicit_rules(
    library: Path, tmp_path: Path, include_null_rules: bool
) -> None:
    async def scenario() -> None:
        configuration = config(tmp_path)
        owner = Owner(library, tmp_path / "state", configuration)
        try:
            row = market(configuration)
            if include_null_rules:
                row["rules"] = None
            else:
                del row["rules"]
            with pytest.raises(NativeError, match="rules"):
                await owner.call({"type": "market", "market": row})
        finally:
            await owner.close()

    asyncio.run(scenario())


def test_unknown_selection_option_is_rejected(library: Path, tmp_path: Path) -> None:
    configuration = config(tmp_path)
    configuration["profile"]["configuration"]["portfolio_selection_v1"][
        "first_buy_confirm_reviews"
    ] = 2
    with pytest.raises(NativeError, match="unsupported selection field"):
        Owner(library, tmp_path / "state", configuration)


def test_future_market_rules_cannot_rank_or_reserve(library: Path, tmp_path: Path) -> None:
    async def scenario() -> None:
        configuration = config(tmp_path)
        owner = Owner(library, tmp_path / "state", configuration)
        try:
            row = market(configuration)
            row["observed_ms"] = NOW + 1000
            await seed(owner, row)
            await start(owner)
            status = await owner.call({"type": "status"})
            assert status["selected_count"] == 0
            assert status["markets"][0]["waiting"] == "market_rules_future"
            assert await owner.call({"type": "commands"}) == []
            assert set(status["funds"].values()) == {"10000"}
            at = NOW + 3600000
            await owner.call(
                {
                    "type": "book",
                    "market": row["id"],
                    "bid": "100",
                    "ask": "100.01",
                    "observed_ms": at,
                }
            )
            status = await owner.call({"type": "tick", "now_ms": at})
            assert status["selected_count"] == 1
            assert len(await owner.call({"type": "commands"})) == 18
        finally:
            await owner.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("value", [-1, -(2**63), 2**64 - 1, 253402300740001, 1.5, True])
@pytest.mark.parametrize("operation", ["market", "book", "tick", "bars", "ohlcv"])
def test_timestamp_intake_rejects_unsafe_values(
    library: Path, tmp_path: Path, value: Any, operation: str
) -> None:
    async def scenario() -> None:
        configuration = config(tmp_path)
        owner = Owner(library, tmp_path / "state", configuration)
        try:
            row = market(configuration)
            await seed(owner, row)
            requests = {
                "market": {"type": "market", "market": {**row, "observed_ms": value}},
                "book": {
                    "type": "book",
                    "market": row["id"],
                    "bid": "100",
                    "ask": "100.01",
                    "observed_ms": value,
                },
                "tick": {"type": "tick", "now_ms": value},
                "bars": {"type": "bars", "market": row["id"], "observed_ms": value, "bars": []},
                "ohlcv": {
                    "type": "ohlcv",
                    "market": row["id"],
                    "observed_ms": NOW,
                    "rows": [[value, "100", "100", "100", "100", "1"]],
                },
            }
            with pytest.raises(NativeError, match="timestamp"):
                await owner.call(requests[operation])
        finally:
            await owner.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("value", [-3174563840, 2**32 + 1120403456, True, 1120403456.0])
def test_binary_price_bits_cannot_wrap(library: Path, tmp_path: Path, value: Any) -> None:
    async def scenario() -> None:
        configuration = config(tmp_path)
        owner = Owner(library, tmp_path / "state", configuration)
        try:
            row = market(configuration)
            await owner.call({"type": "market", "market": row})
            with pytest.raises(NativeError, match="price bits"):
                await owner.call(
                    {
                        "type": "bars",
                        "market": row["id"],
                        "observed_ms": NOW,
                        "bars": [[NOW, value]],
                    }
                )
        finally:
            await owner.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(("field", "value"), [("top_k", 93), ("one_per_venue", False)])
def test_selection_values_match_research_admission(
    library: Path, tmp_path: Path, field: str, value: Any
) -> None:
    configuration = config(tmp_path)
    configuration["profile"]["configuration"]["portfolio_selection_v1"][field] = value
    with pytest.raises(NativeError, match="selection|runtime limits|one_per_venue"):
        Owner(library, tmp_path / "state", configuration)


def test_omitted_venue_seat_option_is_supported(library: Path, tmp_path: Path) -> None:
    async def scenario() -> None:
        configuration = config(tmp_path)
        del configuration["profile"]["configuration"]["portfolio_selection_v1"]["one_per_venue"]
        owner = Owner(library, tmp_path / "state", configuration)
        try:
            await seed(owner, market(configuration))
            await start(owner)
            status = await owner.call({"type": "status"})
            commands = await owner.call({"type": "commands"})
            assert status["selected_count"] == 1
            assert len(commands) == 18 and all(command["side"] == "buy" for command in commands)
        finally:
            await owner.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("section", "field", "value"),
    [
        ("configuration", "step_pct", "5.1"),
        ("configuration", "tp_pct", "8.1"),
        ("configuration", "exchange_tp_pct", "-1"),
        ("configuration", "exchange_tp_pct", "0.3"),
        ("configuration", "global_tp_pct", "-1"),
        ("configuration", "global_tp_pct", "0.3"),
        ("strategy_plan_options", "selection_review_minutes", 17),
    ],
)
def test_native_rejects_parameters_outside_shared_research_domain(
    library: Path, tmp_path: Path, section: str, field: str, value: Any
) -> None:
    configuration = config(tmp_path)
    configuration["profile"][section][field] = value
    with pytest.raises(NativeError, match="half-point matrix|invalid portfolio review interval"):
        Owner(library, tmp_path / "state", configuration)


@pytest.mark.parametrize("target", [None, "2.5"])
def test_admitted_scope_targets_control_exit(
    library: Path, tmp_path: Path, target: str | None
) -> None:
    async def scenario() -> None:
        configuration = config(tmp_path)
        profile = configuration["profile"]["configuration"]
        profile["exchange_tp_pct"] = profile["global_tp_pct"] = target
        owner = Owner(library, tmp_path / "state", configuration)
        try:
            row = market(configuration)
            await seed(owner, row)
            await start(owner)
            buy = min(await owner.call({"type": "commands"}), key=lambda row: int(row["id"]))
            await owner.call({"type": "attempt", "id": buy["id"]})
            await owner.call(
                observation(
                    buy,
                    status="closed",
                    filled=buy["amount"],
                    trades=[fill(buy, "seed", NOW - 100)],
                )
            )
            await book(owner, row, "104")
            status = await owner.call({"type": "tick", "now_ms": NOW})
            assert status["cycles"]["*"]["signals"] == (0 if target is None else 1)
            assert status["markets"][0]["global_exit"] is (target is not None)
        finally:
            await owner.close()

    asyncio.run(scenario())


def test_native_optimization_preserves_filled_cycle(library: Path, tmp_path: Path) -> None:
    """Compare native versions; this does not certify exchange or sweep parity."""
    baseline = os.environ.get("GRID_NATIVE_BASELINE_LIBRARY")
    if baseline is None:
        pytest.skip("set GRID_NATIVE_BASELINE_LIBRARY to the frozen native runtime")
    baseline_library = Path(baseline).resolve()
    assert baseline_library.is_file()
    configuration = config(tmp_path, 2)

    async def scenario(selected_library: Path, directory: Path) -> list[dict[str, Any]]:
        constructor = legacy_fixture_owner if selected_library == baseline_library else Owner
        owner = constructor(selected_library, directory, configuration)
        receipts: list[dict[str, Any]] = []

        async def capture() -> None:
            status = await owner.call({"type": "status"})
            commands = await owner.call({"type": "commands"})
            # An absent baseline is exactly zero; optimized storage omits it.
            for cycle in status["cycles"].values():
                cycle["baseline"] = {
                    key: value for key, value in cycle["baseline"].items() if value != "0"
                }
            if status["cycles"]["*"]["signals"]:
                # The former native implementation wrongly discarded selection
                # at scope exit. Direct research conformance now covers retained
                # membership/reentry; this comparison still checks all money,
                # commands and cycle decisions through the original liquidation.
                if selected_library == library:
                    assert all(row["selected"] for row in status["markets"])
                for row in status["markets"]:
                    del row["selected"]
            receipts.append(
                {
                    "funds": status["funds"],
                    "markets": status["markets"],
                    "cycles": status["cycles"],
                    "commands": [
                        {
                            key: command[key]
                            for key in (
                                "id",
                                "market",
                                "kind",
                                "order_id",
                                "order_type",
                                "side",
                                "price",
                                "amount",
                                "status",
                            )
                        }
                        for command in commands
                    ],
                }
            )

        try:
            rows = [market(configuration, i, f"A{i}") for i in range(2)]
            for row in rows:
                await seed(owner, row)
            await start(owner)
            await capture()
            buys = sorted(await owner.call({"type": "commands"}), key=lambda row: int(row["id"]))
            for i, row in enumerate(rows):
                buy = next(command for command in buys if command["market"] == row["id"])
                await owner.call({"type": "attempt", "id": buy["id"]})
                trades = [fill(buy, f"seed-{i}", NOW - 300)]
                if i == 0:
                    trades = [fill(buy, "partial", NOW - 400, "0.4")]
                    await owner.call(observation(buy, trades=trades, filled="0.4"))
                    await capture()
                    trades.append(fill(buy, "remainder", NOW - 300, "0.6"))
                await owner.call(
                    observation(buy, status="closed", filled=buy["amount"], trades=trades)
                )
                await capture()
            first_sell = next(
                command
                for command in await owner.call({"type": "commands"})
                if command["market"] == rows[0]["id"] and command["side"] == "sell"
            )
            await owner.call({"type": "attempt", "id": first_sell["id"]})
            await owner.call(observation(first_sell))
            lower_buy = next(
                command
                for command in buys
                if command["market"] == rows[0]["id"] and command["price"] == "95"
            )
            await owner.call({"type": "attempt", "id": lower_buy["id"]})
            await owner.call(
                observation(
                    lower_buy,
                    status="closed",
                    filled=lower_buy["amount"],
                    trades=[fill(lower_buy, "lower", NOW - 200)],
                )
            )
            await capture()
            cancel = next(
                command
                for command in await owner.call({"type": "commands"})
                if command["kind"] == "Cancel"
            )
            await owner.call({"type": "attempt", "id": cancel["id"]})
            await owner.call(observation(first_sell, status="canceled"))
            await capture()
            for row in rows:
                await book(owner, row, "104")
            await owner.call({"type": "tick", "now_ms": NOW})
            await capture()
            sells = await owner.call({"type": "commands"})
            assert len(sells) == 2 and all(command["side"] == "sell" for command in sells)
            for i, sell in enumerate(sells):
                await owner.call({"type": "attempt", "id": sell["id"]})
                await owner.call(
                    observation(
                        sell,
                        status="closed",
                        filled=sell["amount"],
                        trades=[fill(sell, f"exit-{i}", NOW - 100)],
                    )
                )
                await capture()
            status = await owner.call({"type": "status"})
            assert status["cycles"]["*"]["completed"] == 1
            assert all(row["owned"] == "0" for row in status["markets"])
            assert all(Decimal(value) > 10000 for value in status["funds"].values())
            return receipts
        finally:
            await owner.close()

    expected = asyncio.run(scenario(baseline_library, tmp_path / "baseline"))
    actual = asyncio.run(scenario(library, tmp_path / "candidate"))
    assert actual == expected


def test_previous_round_sell_replay_retains_new_grid(library: Path, tmp_path: Path) -> None:
    async def scenario() -> None:
        configuration = config(tmp_path)
        owner = Owner(library, tmp_path / "state", configuration)
        try:
            row = market(configuration)
            await seed(owner, row)
            await start(owner)
            buy = min(await owner.call({"type": "commands"}), key=lambda row: int(row["id"]))
            await owner.call({"type": "attempt", "id": buy["id"]})
            await owner.call(
                observation(
                    buy,
                    status="closed",
                    filled=buy["amount"],
                    trades=[fill(buy, "seed", NOW - 200)],
                )
            )
            sell = next(
                command
                for command in await owner.call({"type": "commands"})
                if command["side"] == "sell"
            )
            await owner.call({"type": "attempt", "id": sell["id"]})
            report = observation(
                sell,
                status="closed",
                filled=sell["amount"],
                trades=[fill(sell, "pair-tp", NOW - 100)],
            )
            await owner.call(report)
            await owner.call({"type": "tick", "now_ms": NOW})
            commands = await owner.call({"type": "commands"})
            before = await owner.call({"type": "status"})
            assert commands and all(command["side"] == "buy" for command in commands)
            assert min(command["order_id"] for command in commands) > sell["order_id"]
            assert before["markets"][0]["owned"] == "0"
            await owner.call(report)
            after = await owner.call({"type": "status"})
            assert await owner.call({"type": "commands"}) == commands
            for field in ("funds", "markets", "cycles"):
                assert after[field] == before[field]
        finally:
            await owner.close()

    asyncio.run(scenario())


def test_global_scope_name_cannot_be_a_venue(library: Path, tmp_path: Path) -> None:
    configuration = config(tmp_path)
    configuration["venues"][0]["id"] = "*"
    with pytest.raises(NativeError, match="global scope"):
        Owner(library, tmp_path / "invalid-scope", configuration)


def test_binary_version_boundary_and_mixed_journal_format(library: Path, tmp_path: Path) -> None:
    """C ABI format fixture only: normal Owner must reject a binary upgrade."""
    baseline = os.environ.get("GRID_NATIVE_BASELINE_LIBRARY")
    if baseline is None:
        pytest.skip("set GRID_NATIVE_BASELINE_LIBRARY to the frozen native runtime")
    baseline_library = Path(baseline).resolve()
    assert baseline_library.is_file()
    configuration = config(tmp_path)
    directory = tmp_path / "mixed-journal"

    async def prepare() -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
        owner = legacy_fixture_owner(baseline_library, directory, configuration)
        try:
            await seed(owner, market(configuration))
            await start(owner)
            return (
                owner.configuration,
                await owner.call({"type": "status"}),
                await owner.call({"type": "commands"}),
            )
        finally:
            await owner.close()

    declared_config, before, commands = asyncio.run(prepare())
    assert commands
    with pytest.raises(NativeError, match="configuration identity mismatch"):
        Owner(library, directory, configuration)

    # Deliberately keep the old declared config identity to test the decoder.
    # This private test route is not a supported operator migration or arming path.
    sdk = ctypes.CDLL(str(library))
    sdk.grid_runtime_open.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
    sdk.grid_runtime_open.restype = ctypes.c_void_p
    sdk.grid_runtime_call.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    sdk.grid_runtime_call.restype = ctypes.c_char_p
    sdk.grid_runtime_error.argtypes = []
    sdk.grid_runtime_error.restype = ctypes.c_char_p
    sdk.grid_runtime_close.argtypes = [ctypes.c_void_p]
    sdk.grid_runtime_close.restype = None

    def call(handle: int, request: dict[str, Any]) -> Any:
        raw = sdk.grid_runtime_call(handle, Owner._encode(request))
        assert raw is not None, sdk.grid_runtime_error()
        return json.loads(raw)

    handle = sdk.grid_runtime_open(str(directory).encode(), Owner._encode(declared_config))
    assert handle, sdk.grid_runtime_error()
    try:
        restored = call(handle, {"type": "status"})
        assert restored["recovery_hold"] is True
        assert call(handle, {"type": "commands"}) == commands
        for field in ("funds", "markets", "cycles"):
            assert restored[field] == before[field]
        call(
            handle,
            {
                "type": "reconcile",
                "source": "synthetic_account",
                "complete": True,
                "expected_sequence": restored["sequence"],
                "quote_balances": {key: "10000" for key in restored["funds"]},
                "base_balances": {},
                "open_clients": [],
                "unowned_orders": [],
            },
        )
        buy = min(commands, key=lambda row: int(row["id"]))
        call(handle, {"type": "attempt", "id": buy["id"]})
        call(
            handle,
            observation(
                buy,
                status="closed",
                filled=buy["amount"],
                trades=[fill(buy, "mixed-format-buy", NOW - 100)],
            ),
        )
        updated = call(handle, {"type": "status"})
        updated_commands = call(handle, {"type": "commands"})
        assert updated["markets"][0]["owned"] == buy["amount"]
        assert all(command["id"] != buy["id"] for command in updated_commands)
        assert sum(command["side"] == "sell" for command in updated_commands) == 1
    finally:
        sdk.grid_runtime_close(handle)

    handle = sdk.grid_runtime_open(str(directory).encode(), Owner._encode(declared_config))
    assert handle, sdk.grid_runtime_error()
    try:
        reopened = call(handle, {"type": "status"})
        assert reopened["recovery_hold"] is True
        assert call(handle, {"type": "commands"}) == updated_commands
        for field in ("funds", "markets", "cycles"):
            assert reopened[field] == updated[field]
    finally:
        sdk.grid_runtime_close(handle)
