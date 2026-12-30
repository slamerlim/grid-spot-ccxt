from __future__ import annotations

import asyncio
import copy
import hashlib
import struct
import threading
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from grid.native import __main__ as console
from grid.native.connection import OfflineGateway, SyntheticAccount
from grid.native.owner import NativeError, Owner, load_configuration

ROOT = Path(__file__).resolve().parents[2]
NOW = 10800000


def config(path: Path, venues: int = 1) -> dict[str, Any]:
    result = load_configuration(ROOT / "research/native_paper.example.json")
    account = "test-" + hashlib.sha256(str(path).encode()).hexdigest()[:24]
    result["venues"] = [
        {"id": f"v{i:02}", "account": account, "allocated_usdt": "10000"} for i in range(venues)
    ]
    return result


def market(configuration: dict[str, Any], venue: int = 0, asset: str = "A") -> dict[str, Any]:
    v = configuration["venues"][venue]
    return {
        "id": f"{v['id']}:{asset}/USDT",
        "venue": v["id"],
        "account": v["account"],
        "symbol": f"{asset}/USDT",
        "base": asset,
        "asset": asset,
        "quote": "USDT",
        "spot": True,
        "leveraged": False,
        "eligible": True,
        "observed_ms": NOW,
        "rules": {
            "price_mode": "tick",
            "price_tick": "0.01",
            "amount_tick": "1",
            "min_amount": "1",
            "min_cost": "85",
        },
    }


async def seed(owner: Owner, row: dict[str, Any]) -> None:
    await owner.call({"type": "market", "market": row})
    await owner.call(
        {
            "type": "ohlcv",
            "market": row["id"],
            "observed_ms": NOW,
            "rows": [
                [0, "100", "100", "100", "100"],
                [3600000, "102", "102", "102", "102"],
                [7200000, "100", "100", "100", "100"],
            ],
        }
    )
    await book(owner, row, "100")


async def book(owner: Owner, row: dict[str, Any], price: str) -> None:
    await owner.call(
        {
            "type": "book",
            "market": row["id"],
            "bid": price,
            "ask": str(Decimal(price) + Decimal(".01")),
            "observed_ms": NOW,
        }
    )


async def start(owner: Owner) -> None:
    status = await owner.call({"type": "status"})
    status = await owner.call(
        {
            "type": "reconcile",
            "source": "synthetic_account",
            "complete": True,
            "expected_sequence": status["sequence"],
            "quote_balances": status["funds"],
            "base_balances": {},
            "open_clients": [],
            "unowned_orders": [],
        }
    )
    await owner.call(
        {
            "type": "resume",
            "actor": "test",
            "reason": "finite invented account",
            "confirmed": True,
            "expected_sequence": status["sequence"],
        }
    )
    await owner.call({"type": "tick", "now_ms": NOW})


def observation(
    command: dict[str, Any],
    *,
    status: str = "open",
    trades: list[dict[str, Any]] | None = None,
    filled: str = "0",
) -> dict[str, Any]:
    return {
        "type": "observation",
        "market": command["market"],
        "order_id": command["order_id"],
        "client_id": command["client_id"],
        "external_id": "fake-" + command["client_id"],
        "status": status,
        "filled": filled,
        "complete": True,
        "trades": trades or [],
    }


def fill(
    command: dict[str, Any], name: str, timestamp: int, amount: str | None = None
) -> dict[str, Any]:
    quantity = command["amount"] if amount is None else amount
    cost = Decimal(quantity) * Decimal(command["price"])
    return {
        "id": name,
        "order": "fake-" + command["client_id"],
        "symbol": command["symbol"],
        "timestamp": timestamp,
        "amount": quantity,
        "price": command["price"],
        "cost": str(cost),
        "fees": [{"currency": "USDT", "cost": str(cost * Decimal(".002"))}],
    }


def test_entire_grid_and_confirmed_sell_replacement(library: Path, tmp_path: Path) -> None:
    async def scenario() -> None:
        c = config(tmp_path)
        owner = Owner(library, tmp_path / "state", c)
        try:
            m = market(c)
            await seed(owner, m)
            await start(owner)
            commands = sorted(
                await owner.call({"type": "commands"}), key=lambda row: int(row["id"])
            )
            assert len(commands) == 18 and all(row["side"] == "buy" for row in commands)
            account = SyntheticAccount()
            gateway = OfflineGateway(owner, account)
            for command in commands:
                await gateway.dispatch(command["id"])
            assert len(account.calls) == 18
            first, second = commands[:2]
            trade = fill(first, "buy-1", NOW - 200)
            report = observation(first, status="closed", trades=[trade], filled=first["amount"])
            await owner.call(report)
            sell = (await owner.call({"type": "commands"}))[0]
            assert sell["side"] == "sell" and sell["amount"] == first["amount"]
            await gateway.dispatch(sell["id"])
            before = await owner.call({"type": "status"})
            await owner.call(report)
            after = await owner.call({"type": "status"})
            assert before["funds"] == after["funds"] and before["markets"] == after["markets"]
            await book(owner, m, "95")
            await owner.call(
                observation(
                    second,
                    status="closed",
                    filled=second["amount"],
                    trades=[fill(second, "buy-2", NOW - 100)],
                )
            )
            pending = await owner.call({"type": "commands"})
            assert len(pending) == 1 and pending[0]["kind"] == "Cancel"
            cancel = await owner.call({"type": "attempt", "id": pending[0]["id"]})
            assert cancel["order_id"] == sell["order_id"]
            # Open cumulative proof cannot authorize a second SELL.
            await owner.call(observation(sell))
            assert await owner.call({"type": "commands"}) == []
            await owner.call(observation(sell, status="canceled"))
            replacement = await owner.call({"type": "commands"})
            assert len(replacement) == 1 and replacement[0]["side"] == "sell"
            assert Decimal(replacement[0]["amount"]) == Decimal(first["amount"]) + Decimal(
                second["amount"]
            )
            assert Decimal(replacement[0]["price"]) < Decimal(sell["price"])
            receipt = await owner.call({"type": "backup", "directory": str(tmp_path / "backup")})
            assert receipt["activated"] is False
            assert {p.name for p in (tmp_path / "state").iterdir()} == {
                "owner.lock",
                "transactions.bin",
                "lookup.bin",
                "lookup_heads.bin",
            }
        finally:
            await owner.close()

    asyncio.run(scenario())


def test_instrument_policy_match_required_before_opening_journal(
    library: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("grid.native.owner.INSTRUMENT_POLICY_SHA256", "0" * 64)
    with pytest.raises(NativeError, match="native instrument policy mismatch"):
        Owner(library, tmp_path / "state", config(tmp_path))
    assert not (tmp_path / "state").exists()


def test_native_rechecks_raw_instrument_even_when_unflagged(library: Path, tmp_path: Path) -> None:
    async def scenario() -> None:
        c = config(tmp_path)
        c["venues"][0]["id"] = "okx"
        owner = Owner(library, tmp_path / "state", c)
        try:
            denied = await owner.call({"type": "market", "market": market(c, asset="XSOXL")})
            assert denied == {"accepted": False, "reason": "leveraged_fund"}
            await seed(owner, market(c, asset="JUP"))
            await start(owner)
            status = await owner.call({"type": "status"})
            assert status["market_count"] == status["selected_count"] == 1
            assert {row["symbol"] for row in await owner.call({"type": "commands"})} == {"JUP/USDT"}
        finally:
            await owner.close()

    asyncio.run(scenario())


def test_leverage_revocation_keeps_owned_inventory_and_tp(library: Path, tmp_path: Path) -> None:
    async def scenario() -> None:
        c = config(tmp_path)
        m = market(c)
        owner = Owner(library, tmp_path / "state", c)
        try:
            await seed(owner, m)
            await start(owner)
            first, second = sorted(
                await owner.call({"type": "commands"}), key=lambda row: int(row["id"])
            )[:2]
            await owner.call({"type": "attempt", "id": first["id"]})
            await owner.call(
                observation(
                    first,
                    status="closed",
                    filled=first["amount"],
                    trades=[fill(first, "buy", NOW - 100)],
                )
            )
            await owner.call({"type": "attempt", "id": second["id"]})
            await owner.call(observation(second))
            response = await owner.call({"type": "market", "market": dict(m, leveraged=True)})
            assert response == {"accepted": False, "reason": "embedded_leverage"}
            pending = await owner.call({"type": "commands"})
            assert sorted((row["kind"], row["side"]) for row in pending) == [
                ("Cancel", "buy"),
                ("PlaceLimit", "sell"),
            ]
            cancel = next(row for row in pending if row["kind"] == "Cancel")
            assert cancel["order_id"] == second["order_id"]
            before = await owner.call({"type": "status"})
            await owner.call({"type": "attempt", "id": cancel["id"]})
            after = await owner.call(observation(second, status="canceled"))
            pool = f"{m['venue']}:{m['account']}"
            assert Decimal(before["funds"][pool]) < Decimal(after["funds"][pool])
            assert after["markets"][0]["owned"] == first["amount"] and not after["selected_count"]
        finally:
            await owner.close()

        owner = Owner(library, tmp_path / "state", c)
        try:
            # Neither restart nor the old unflagged market re-arms the grid.
            assert (await owner.call({"type": "market", "market": m}))["accepted"] is False
            status = await owner.call({"type": "status"})
            assert status["recovery_hold"] and not status["selected_count"]
            await owner.call(
                {
                    "type": "reconcile",
                    "source": "synthetic_account",
                    "complete": True,
                    "expected_sequence": status["sequence"],
                    "quote_balances": status["funds"],
                    "base_balances": {pool + ":" + m["base"]: first["amount"]},
                    "open_clients": [],
                    "unowned_orders": [],
                }
            )
            (sell,) = await owner.call({"type": "commands"})
            assert sell["side"] == "sell" and sell["amount"] == first["amount"]
            await owner.call({"type": "attempt", "id": sell["id"]})
            await owner.call(
                observation(
                    sell,
                    status="closed",
                    filled=sell["amount"],
                    trades=[fill(sell, "sell", NOW - 1)],
                )
            )
            status = await owner.call({"type": "tick", "now_ms": NOW + 3600000})
            assert status["markets"][0]["owned"] == "0" and not status["selected_count"]
            assert await owner.call({"type": "commands"}) == []
        finally:
            await owner.close()

    asyncio.run(scenario())


def test_venue_cash_isolation_and_more_than_32_venues(library: Path, tmp_path: Path) -> None:
    async def scenario() -> None:
        c = config(tmp_path, 40)
        c["venues"][0]["allocated_usdt"] = "1"
        owner = Owner(library, tmp_path / "state", c)
        try:
            for v in range(40):
                await seed(owner, market(c, v, f"A{v:02}"))
            await start(owner)
            status = await owner.call({"type": "status"})
            commands = await owner.call({"type": "commands"})
            assert status["selected_count"] == 40 and len(commands) == 39 * 18
            assert not any(row["venue"] == "v00" for row in commands)
            assert status["funds"]["v00:" + c["venues"][0]["account"]] == "1"
            assert "funding" in status["markets"][0]["waiting"]
            assert all(Decimal(value) >= 0 for value in status["funds"].values())
        finally:
            await owner.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("defect", ["fee", "identity", "cumulative", "timestamp"])
def test_invalid_fill_batch_posts_nothing(library: Path, tmp_path: Path, defect: str) -> None:
    async def scenario() -> None:
        c = config(tmp_path)
        state = tmp_path / "state"
        owner = Owner(library, state, c)
        await seed(owner, market(c))
        await start(owner)
        command = (await owner.call({"type": "commands"}))[0]
        await owner.call({"type": "attempt", "id": command["id"]})
        before = await owner.call({"type": "status"})
        trade = fill(command, "trade", NOW - 1)
        row = observation(command, status="closed", filled=command["amount"], trades=[trade])
        if defect == "fee":
            trade["fees"] = []
        elif defect == "identity":
            trade["order"] = "foreign"
        elif defect == "cumulative":
            row["filled"] = "0"
        else:
            trade["timestamp"] = NOW + 1
        try:
            with pytest.raises(NativeError):
                await owner.call(row)
        finally:
            await owner.close()
        owner = Owner(library, state, c)
        try:
            after = await owner.call({"type": "status"})
            assert after["sequence"] == before["sequence"] + 1  # Refusal audit only.
            assert after["funds"] == before["funds"] and after["markets"] == before["markets"]
            assert after["recovery_hold"] is True
            assert len(await owner.call({"type": "commands"})) == 17
        finally:
            await owner.close()

    asyncio.run(scenario())


def test_verified_binary_history_and_corruption(library: Path, tmp_path: Path) -> None:
    async def scenario() -> None:
        source = tmp_path / "v00_USDT_A.bin"
        source.write_bytes(
            b"".join(
                struct.pack("<qffff", at, price, price, price, price)
                for at, price in [(60000, 100.0), (3600000, 102.0), (NOW - 60000, 100.0)]
            )
        )
        c = config(tmp_path)
        owner = Owner(library, tmp_path / "state", c)
        m = market(c)
        await owner.call({"type": "market", "market": m})
        request = {
            "type": "import_history",
            "market": m["id"],
            "path": str(source),
            "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "begin_ms": 0,
            "end_ms": NOW,
            "observed_ms": NOW,
        }
        try:
            await owner.call(request)
            status = await owner.call({"type": "rank", "now_ms": NOW})
            assert status["selected_count"] == 1
            before = status["sequence"]
            request["sha256"] = "0" * 64
            with pytest.raises(NativeError, match="SHA256"):
                await owner.call(request)
        finally:
            await owner.close()
        owner = Owner(library, tmp_path / "state", c)
        try:
            assert (await owner.call({"type": "status"}))["sequence"] == before + 1
        finally:
            await owner.close()

    asyncio.run(scenario())


def test_profile_changes_and_duplicate_owner_are_refused(library: Path, tmp_path: Path) -> None:
    async def scenario() -> None:
        c = config(tmp_path)
        owner = Owner(library, tmp_path / "state", c)
        try:
            with pytest.raises(NativeError, match="already owned"):
                Owner(library, tmp_path / "other", c)
        finally:
            await owner.close()
        changed = copy.deepcopy(c)
        changed["profile"]["configuration"]["tp_pct"] = "9"
        with pytest.raises(NativeError, match="identity mismatch"):
            Owner(library, tmp_path / "state", changed)
        changed = copy.deepcopy(c)
        changed["live_enabled"] = True
        with pytest.raises(NativeError, match="only explicit"):
            Owner(library, tmp_path / "live", changed)

    asyncio.run(scenario())


def test_global_exit_completes_once_for_multiple_allocations(library: Path, tmp_path: Path) -> None:
    async def scenario() -> None:
        c = config(tmp_path, 2)
        owner = Owner(library, tmp_path / "state", c)
        try:
            markets = [market(c, i, f"A{i}") for i in range(2)]
            for m in markets:
                await seed(owner, m)
            await start(owner)
            buys = sorted(await owner.call({"type": "commands"}), key=lambda row: int(row["id"]))
            for i, m in enumerate(markets):
                buy = next(row for row in buys if row["market"] == m["id"])
                await owner.call({"type": "attempt", "id": buy["id"]})
                await owner.call(
                    observation(
                        buy,
                        status="closed",
                        filled=buy["amount"],
                        trades=[fill(buy, f"b{i}", NOW - 100)],
                    )
                )
            for m in markets:
                await book(owner, m, "104")
            status = await owner.call({"type": "tick", "now_ms": NOW})
            assert status["cycles"]["*"]["signals"] == 1
            assert status["cycles"]["*"]["completed"] == 0
            assert all(row["global_exit"] for row in status["markets"])
            sells = await owner.call({"type": "commands"})
            assert len(sells) == 2 and all(row["side"] == "sell" for row in sells)
            for i, sell in enumerate(sells):
                await owner.call({"type": "attempt", "id": sell["id"]})
                await owner.call(
                    observation(
                        sell,
                        status="closed",
                        filled=sell["amount"],
                        trades=[fill(sell, f"s{i}", NOW - 1)],
                    )
                )
                status = await owner.call({"type": "status"})
                assert status["cycles"]["*"]["completed"] == (1 if i == 1 else 0)
            assert all(row["owned"] == "0" and not row["global_exit"] for row in status["markets"])
            assert all(Decimal(value) > 10000 for value in status["funds"].values())
        finally:
            await owner.close()

    asyncio.run(scenario())


def test_actual_fee_overrun_is_posted_and_hold_survives_restart(
    library: Path, tmp_path: Path
) -> None:
    async def scenario() -> None:
        c = config(tmp_path)
        owner = Owner(library, tmp_path / "state", c)
        try:
            await seed(owner, market(c))
            await start(owner)
            buy = (await owner.call({"type": "commands"}))[0]
            await owner.call({"type": "attempt", "id": buy["id"]})
            trade = fill(buy, "expensive-fee", NOW - 1)
            trade["fees"][0]["cost"] = "20"
            status = await owner.call(
                observation(buy, status="closed", filled=buy["amount"], trades=[trade])
            )
            position = status["markets"][0]
            assert position["owned"] == buy["amount"]
            assert "fee" in position["reconcile_reason"]
            assert Decimal(position["cost"]) == Decimal(buy["amount"]) * Decimal(buy["price"]) + 20
        finally:
            await owner.close()
        owner = Owner(library, tmp_path / "state", c)
        try:
            position = (await owner.call({"type": "status"}))["markets"][0]
            assert "fee" in position["reconcile_reason"] and position["owned"] == buy["amount"]
        finally:
            await owner.close()

    asyncio.run(scenario())


def test_catalogue_rejection_does_not_drop_later_symbols(
    library: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = {
        "id": "A-USDT",
        "symbol": "A/USDT",
        "base": "A",
        "quote": "USDT",
        "baseId": "A",
        "quoteId": "USDT",
        "spot": True,
        "type": "spot",
        "contract": False,
        "active": True,
        "precision": {"price": "0.01", "amount": "1"},
        "limits": {"amount": {"min": "1"}, "cost": {"min": "5"}},
    }

    class Client:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.client = SimpleNamespace(precisionMode=4)
            self.requests = 1
            self.bytes = 100

        async def markets(self) -> dict[str, Any]:
            return {
                "0-bad": dict(raw, symbol="unrelated"),
                "A/USDT": raw,
                "B/USDT": dict(
                    raw, symbol="B/USDT", id="B-USDT", base="B", baseId="B", leveraged=True
                ),
                "BTC3L/USDT": dict(
                    raw, symbol="BTC3L/USDT", id="BTC3L-USDT", base="BTC3L", baseId="BTC3L"
                ),
            }

        async def close(self) -> None:
            pass

    monkeypatch.setattr(console, "PublicClient", Client)

    async def scenario() -> None:
        c = config(tmp_path)
        owner = Owner(library, tmp_path / "state", c)
        try:
            await seed(owner, market(c, asset="B"))
            result = await console.collect(owner, 0, 2)
            venue = result["venues"][0]
            assert venue["complete_catalogue"] and "failure" not in venue
            assert venue["counts"]["rejected_MALFORMED"] == 1
            assert venue["counts"]["filtered"] == 2
            assert venue["counts"]["active_spot_usdt_candidates"] == 1
            assert result["market_count"] == 2 and not result["running"]
            rows = (await owner.call({"type": "status"}))["markets"]
            assert [row["market"] for row in rows] == ["v00:A/USDT", "v00:B/USDT"]
            assert not rows[1]["selected"] and rows[1]["waiting"] == "embedded_leverage"
        finally:
            await owner.close()

    asyncio.run(scenario())


def test_cancelled_callers_cannot_overflow_native_queue(
    library: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        owner = Owner(library, tmp_path / "state", config(tmp_path))
        release = threading.Event()
        original = owner._call

        def blocked(request: bytes) -> Any:
            if not release.wait(10):
                raise RuntimeError("test queue deadline")
            return original(request)

        monkeypatch.setattr(owner, "_call", blocked)
        try:
            tasks = [asyncio.create_task(owner.call({"type": "status"})) for _ in range(64)]
            await asyncio.sleep(0)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            with pytest.raises(NativeError, match="saturated"):
                await owner.call({"type": "status"})
        finally:
            release.set()
            await owner.close()

    asyncio.run(scenario())


def test_fill_ordering_advances_across_owned_orders(library: Path, tmp_path: Path) -> None:
    async def scenario() -> None:
        c = config(tmp_path)
        owner = Owner(library, tmp_path / "state", c)
        try:
            await seed(owner, market(c))
            await start(owner)
            buys = sorted(await owner.call({"type": "commands"}), key=lambda row: int(row["id"]))[
                :2
            ]
            for buy in buys:
                await owner.call({"type": "attempt", "id": buy["id"]})
            first, second = buys
            await owner.call(
                observation(
                    first,
                    status="closed",
                    filled=first["amount"],
                    trades=[fill(first, "first", NOW - 10)],
                )
            )
            before = await owner.call({"type": "status"})
            with pytest.raises(NativeError, match="ordering"):
                await owner.call(
                    observation(
                        second,
                        status="closed",
                        filled=second["amount"],
                        trades=[fill(second, "late", NOW - 20)],
                    )
                )
        finally:
            await owner.close()
        owner = Owner(library, tmp_path / "state", c)
        try:
            after = await owner.call({"type": "status"})
            assert before["funds"] == after["funds"] and before["markets"] == after["markets"]
        finally:
            await owner.close()

    asyncio.run(scenario())
