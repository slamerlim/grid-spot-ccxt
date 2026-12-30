"""Observation-triggered exits durably include every changed allocation."""

from __future__ import annotations

import asyncio
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from grid.live.owner import LiveError, Owner
from grid.live.store import Store, decode, encode
from tests.live.test_fast_acknowledgements import financial
from tests.native.test_runtime import NOW, book, config, fill, market, observation, seed, start


@pytest.mark.parametrize("scope", ["venue", "global", "takeover", "completion"])
def test_observation_exit_members_survive_reopen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    records: list[dict[str, Any]] = []
    original = Store.append

    def recorded(store: Store, value: Any) -> None:
        original(store, value)
        records.append(decode(encode(value)))

    monkeypatch.setattr(Store, "append", recorded)

    async def run() -> None:
        configuration = config(tmp_path, 2)
        owner = Owner(tmp_path / "state", configuration)
        rows = [market(configuration, 0, "A"), market(configuration, 1, "B")]
        empty = market(configuration, 0, "C")
        try:
            bridge: Any = owner
            for row in [*rows, empty]:
                await seed(bridge, row)
            await start(bridge)
            commands = await owner.call({"type": "commands"})
            buys = [
                next(c for c in commands if c["market"] == row["id"] and c["price"] == "100")
                for row in rows
            ]
            for index, buy in enumerate(buys):
                await owner.call({"type": "attempt", "id": buy["id"]})
                await owner.call(
                    observation(
                        buy,
                        status="closed",
                        filled=buy["amount"],
                        trades=[fill(buy, f"owned-{index}", NOW - 100)],
                    )
                )

            prices = ("106", "98") if scope in ("venue", "takeover") else ("104", "104")
            for row, price in zip(rows, prices, strict=True):
                await book(bridge, row, price)
            await owner.call(observation(buys[1], status="closed", filled="1"))
            advanced = records[-1]
            assert advanced["input"]["type"] == "advance_after_observation"
            expected = {rows[0]["id"], empty["id"]}
            if scope not in ("venue", "takeover"):
                expected.add(rows[1]["id"])
            assert set(advanced["allocations"]) == expected
            completed_empty = advanced["allocations"][empty["id"]]
            assert completed_empty["state"]["sweep_reseed"] is True
            assert completed_empty["global_exit"] is completed_empty["venue_exit"] is False
            assert completed_empty["exit_episode"] == 0

            if scope == "takeover":
                for row, price in zip(rows, ("105", "107"), strict=True):
                    await book(bridge, row, price)
                status = await owner.call(observation(buys[1], status="closed", filled="1"))
                assert status["cycles"]["v00"]["superseded"] == 1
                assert set(records[-1]["allocations"]) == {row["id"] for row in rows}
                assert all(owner._runtime.allocations[row["id"]].global_exit for row in rows)
            elif scope == "completion":
                sells = await owner.call({"type": "commands"})
                assert len(sells) == 2 and all(c["side"] == "sell" for c in sells)
                for index, sell in enumerate(sells):
                    await owner.call({"type": "attempt", "id": sell["id"]})
                    status = await owner.call(
                        observation(
                            sell,
                            status="closed",
                            filled=sell["amount"],
                            trades=[fill(sell, f"exit-{index}", NOW - 1)],
                        )
                    )
                    assert status["cycles"]["*"]["completed"] == int(index == 1)
            before = await financial(owner)
        finally:
            await owner.close()

        restored = Owner(tmp_path / "state", configuration)
        try:
            after = await financial(restored)
            assert after["status"]["recovery_hold"] is True
            after["status"]["recovery_hold"] = before["status"]["recovery_hold"]
            assert after == before
        finally:
            await restored.close()

    asyncio.run(run())


def test_unrelated_malformed_order_still_refuses_observation(tmp_path: Path) -> None:
    async def run() -> None:
        configuration = config(tmp_path, 2)
        owner = Owner(tmp_path / "state", configuration)
        rows = [market(configuration, i, f"A{i}") for i in range(2)]
        try:
            bridge: Any = owner
            for row in rows:
                await seed(bridge, row)
            await start(bridge)
            command = next(
                c for c in await owner.call({"type": "commands"}) if c["market"] == rows[0]["id"]
            )
            await owner.call({"type": "attempt", "id": command["id"]})

            def corrupt_fixture() -> None:
                owner._runtime.allocations[rows[1]["id"]].state["orders"][0]["filled"] = "bad"

            await asyncio.get_running_loop().run_in_executor(owner._worker, corrupt_fixture)
            with pytest.raises(LiveError, match="invalid decimal"):
                await owner.call(observation(command))
        finally:
            await owner.close()

        restored = Owner(tmp_path / "state", configuration)
        try:
            assert (await restored.call({"type": "status"}))["recovery_hold"] is True
            assert restored._runtime.allocations[rows[1]["id"]].state["orders"][0]["filled"] == "0"
        finally:
            await restored.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "fixture",
    [
        "pnl",
        "global_baseline",
        "venue_baseline",
        "zero_baselines",
        "uncertain",
        "next_call",
        "malformed",
        "missing_field",
        "invalid_first",
    ],
)
def test_open_batch_keeps_dormant_facts_and_clears_transaction_subset(
    tmp_path: Path, fixture: str
) -> None:
    async def run() -> None:
        configuration = config(tmp_path, 2)
        owner = Owner(tmp_path / "state", configuration)
        rows = [market(configuration, 0, "A"), market(configuration, 1, "B")]
        dormant = market(configuration, 0, "DORMANT")
        malformed = fixture in {"malformed", "missing_field", "invalid_first"}
        try:
            bridge: Any = owner
            for row in rows:
                await seed(bridge, row)
            await owner.call({"type": "market", "market": dormant})
            await start(bridge)
            commands = await owner.call({"type": "commands"})
            buy = next(c for c in commands if c["market"] == rows[0]["id"] and c["price"] == "100")
            await owner.call({"type": "attempt", "id": buy["id"]})
            await owner.call(
                observation(
                    buy,
                    status="closed",
                    filled="1",
                    trades=[fill(buy, "held", NOW - 100)],
                )
            )
            pending = [c for c in commands if c["market"] == rows[1]["id"]][:2]

            def install_fixture() -> None:
                runtime = owner._runtime
                state = runtime.allocations[dormant["id"]].state
                if fixture == "pnl":
                    state["realized_pnl"] = "5"
                elif fixture == "global_baseline":
                    runtime.cycles["*"].baseline[dormant["id"]] = Fraction(-5)
                elif fixture == "venue_baseline":
                    runtime.cycles[dormant["venue"]].baseline[dormant["id"]] = Fraction(-10)
                elif fixture in {"zero_baselines", "next_call"}:
                    runtime.cycles["*"].baseline[dormant["id"]] = Fraction(0)
                    runtime.cycles[dormant["venue"]].baseline[dormant["id"]] = Fraction(0)
                elif fixture == "uncertain":
                    state["reconcile_reason"] = "fixture uncertainty"
                elif fixture == "malformed":
                    state["realized_pnl"] = "bad"
                else:
                    del state["realized_pnl"]
                if not malformed:
                    runtime._commit({"type": "test_fixture", "fixture": fixture}, [dormant["id"]])

            # Explicit owner-thread fixtures for conservative dormant handling;
            # malformed fields remain nondurable fault injections.
            await asyncio.get_running_loop().run_in_executor(owner._worker, install_fixture)
            if fixture == "uncertain":
                await book(bridge, rows[0], "104")
            await owner.call({"type": "attempt", "id": pending[0]["id"]})
            report = observation(pending[0])
            if fixture == "invalid_first":
                report["client_id"] = "unowned-client"
            request = {"type": "open_acknowledgements", "reports": [report]}
            if malformed:
                message = {
                    "malformed": "invalid decimal",
                    "missing_field": "realized_pnl",
                    "invalid_first": "unknown supplied client identity",
                }[fixture]
                with pytest.raises(LiveError, match=message):
                    await owner.call(request)
                with pytest.raises(LiveError, match="reopen"):
                    await owner.call({"type": "status"})
            else:
                await owner.call(request)
                status = await owner.call({"type": "status"})
                assert status["cycles"]["*"]["signals"] == int(
                    fixture in {"pnl", "global_baseline"}
                )
                assert status["cycles"]["v00"]["signals"] == int(fixture == "venue_baseline")
                if fixture == "next_call":

                    def change_fixture() -> None:
                        owner._runtime.allocations[dormant["id"]].state["realized_pnl"] = "5"
                        owner._runtime._commit({"type": "test_fixture"}, [dormant["id"]])

                    await asyncio.get_running_loop().run_in_executor(owner._worker, change_fixture)
                    await owner.call({"type": "attempt", "id": pending[1]["id"]})
                    await owner.call(
                        {"type": "open_acknowledgements", "reports": [observation(pending[1])]}
                    )
                    assert (await owner.call({"type": "status"}))["cycles"]["*"]["signals"] == 1
            assert owner._runtime._ack_portfolio_items is None
            assert owner._runtime._ack_changes is None
        finally:
            await owner.close()

        restored = Owner(tmp_path / "state", configuration)
        try:
            assert (await restored.call({"type": "status"}))["recovery_hold"] is True
            assert restored._runtime._ack_portfolio_items is None
            if malformed:
                assert restored._runtime.allocations[dormant["id"]].state["realized_pnl"] == "0"
        finally:
            await restored.close()

    asyncio.run(run())


def test_open_batch_preserves_intermediate_venue_exit_and_global_takeover(tmp_path: Path) -> None:
    async def run() -> None:
        configuration = config(tmp_path, 2)
        owner = Owner(tmp_path / "state", configuration)
        rows = [
            market(configuration, 0, "A"),
            market(configuration, 1, "B"),
            market(configuration, 0, "EMPTY"),
            market(configuration, 1, "REPORT"),
        ]
        try:
            bridge: Any = owner
            for row in rows:
                await seed(bridge, row)
            await start(bridge)
            commands = await owner.call({"type": "commands"})
            for index, row in enumerate(rows[:2]):
                buy = next(c for c in commands if c["market"] == row["id"] and c["price"] == "100")
                await owner.call({"type": "attempt", "id": buy["id"]})
                await owner.call(
                    observation(
                        buy,
                        status="closed",
                        filled="1",
                        trades=[fill(buy, f"held-{index}", NOW - 100)],
                    )
                )
            pending = [c for c in commands if c["market"] == rows[3]["id"]][:2]
            await owner.call({"type": "attempt_batch", "ids": [c["id"] for c in pending]})
            await book(bridge, rows[0], "106")
            await book(bridge, rows[1], "103")
            await owner.call(
                {"type": "open_acknowledgements", "reports": [observation(c) for c in pending]}
            )
            status = await owner.call({"type": "status"})
            # The first report leaves the other venue uncertain, allowing only
            # the venue TP. The second clears that uncertainty and takes over.
            assert status["cycles"]["v00"]["signals"] == 1
            assert status["cycles"]["v00"]["superseded"] == 1
            assert status["cycles"]["*"]["signals"] == 1
            empty = owner._runtime.allocations[rows[2]["id"]]
            assert not empty.global_exit and not empty.venue_exit
            assert empty.state["sweep_reseed"] is True
            before = await financial(owner)
        finally:
            await owner.close()

        restored = Owner(tmp_path / "state", configuration)
        try:
            after = await financial(restored)
            assert after["status"]["recovery_hold"] is True
            after["status"]["recovery_hold"] = before["status"]["recovery_hold"]
            assert after == before
        finally:
            await restored.close()

    asyncio.run(run())
