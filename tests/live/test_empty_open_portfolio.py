"""The no-trigger proof lasts only for one exclusive OPEN report group."""

from __future__ import annotations

import asyncio
import copy
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from grid.live.owner import LiveError, Owner
from grid.live.runtime import Runtime
from grid.live.store import Store
from tests.live.test_fast_acknowledgements import financial, prepared
from tests.native.test_runtime import NOW, book, config, fill, market, observation


@pytest.mark.parametrize("phase", ["clean", "uncertain", "paused", "owned", "exiting"])
def test_empty_proof_preserves_finances(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    calls: list[tuple[bool, bool]] = []
    original = Runtime._portfolio

    def observed(runtime: Runtime) -> list[str]:
        grouped = runtime._ack_changes is not None
        skipped = runtime._ack_portfolio_items == ()
        result = original(runtime)
        if grouped:
            calls.append((skipped, runtime._ack_portfolio_items == ()))
        return result

    monkeypatch.setattr(Runtime, "_portfolio", observed)

    async def run() -> None:
        configuration = config(tmp_path, 2)
        results = []
        for mode in ("sequential", "batch"):
            directory = tmp_path / mode
            owner, reports = await prepared(directory, configuration, phase)
            dormant = market(configuration, 0, "DORMANT")
            try:
                await owner.call({"type": "market", "market": dormant})

                def install_balances(runtime: Runtime, key: str) -> None:
                    if phase == "exiting":
                        runtime._exit("*")
                    state = runtime.allocations[key].state
                    # Retained balances without inventory must still update
                    # both peaks and retain distinct realized baselines.
                    state.update(position_principal="7", position_cost="9", realized_pnl="11")
                    runtime.cycles["*"].baseline[key] = Fraction(2)
                    runtime.cycles["v00"].baseline[key] = Fraction(3)
                    runtime._commit({"type": "test_dormant_balances"}, runtime._keys())

                await asyncio.get_running_loop().run_in_executor(
                    owner._worker, install_balances, owner._runtime, dormant["id"]
                )
                calls.clear()
                if mode == "sequential":
                    for report in reports:
                        await owner.call(report)
                else:
                    await owner.call({"type": "open_acknowledgements", "reports": reports})
                    assert len(calls) == len(reports)
                    if phase == "exiting":
                        assert calls == [(False, False)] * len(reports)
                    else:
                        assert calls == [(False, True)] + [(True, True)] * (len(reports) - 1)
                        peak = 107 if phase == "owned" else 7
                        assert owner._runtime.cycles["*"].peak == peak
                        assert owner._runtime.cycles["v00"].peak == peak
                    assert owner._runtime._ack_portfolio_items is None
                    assert owner._runtime._ack_changes is None
                results.append(await financial(owner))
                if mode == "batch":
                    calls.clear()
                    await owner.call({"type": "open_acknowledgements", "reports": reports})
                    assert calls[0][0] is False
                    assert await financial(owner) == results[-1]
            finally:
                await owner.close()
            restored = Owner(directory, configuration)
            try:
                after = await financial(restored)
                assert restored._runtime._ack_portfolio_items is None
                assert after["status"]["recovery_hold"] is True
                after["status"]["recovery_hold"] = results[-1]["status"]["recovery_hold"]
                assert after == results[-1]
            finally:
                await restored.close()
        assert results[0] == results[1]

    asyncio.run(run())


def test_ordinary_fill_after_empty_group_still_triggers_portfolio_exit(tmp_path: Path) -> None:
    async def run() -> None:
        configuration = config(tmp_path)
        owner, reports = await prepared(tmp_path / "state", configuration)
        try:
            command = next(
                row
                for row in owner._runtime.commands.values()
                if row["kind"] == "PlaceLimit" and row["price"] == "100"
            )
            await owner.call({"type": "open_acknowledgements", "reports": reports})
            assert owner._runtime._ack_portfolio_items is None
            await owner.call(
                observation(
                    command,
                    status="closed",
                    filled=command["amount"],
                    trades=[fill(command, "after-empty-proof", NOW - 1)],
                )
            )
            bridge: Any = owner
            await book(bridge, market(configuration, 0, "ASSET0"), "104")
            await owner.call({"type": "tick", "now_ms": NOW})
            assert owner._runtime.cycles["*"].signals == 1
            assert owner._runtime.allocations[command["market"]].global_exit
            before = await financial(owner)
        finally:
            await owner.close()
        restored = Owner(tmp_path / "state", configuration)
        try:
            after = await financial(restored)
            after["status"]["recovery_hold"] = before["status"]["recovery_hold"]
            assert after == before
        finally:
            await restored.close()

    asyncio.run(run())


def test_late_refusal_discards_proof_and_uncommitted_reports(tmp_path: Path) -> None:
    async def run() -> None:
        configuration = config(tmp_path)
        directory = tmp_path / "state"
        owner, reports = await prepared(directory, configuration)
        before = await financial(owner)
        invalid = copy.deepcopy(reports[:2])
        invalid[1]["client_id"] = "unowned-client"
        try:
            with pytest.raises(LiveError, match="unknown supplied client identity"):
                await owner.call({"type": "open_acknowledgements", "reports": invalid})
            assert owner._runtime._ack_portfolio_items is None
            assert owner._runtime._ack_changes is None
            with pytest.raises(LiveError, match="reopen"):
                await owner.call({"type": "status"})
        finally:
            await owner.close()
        restored = Owner(directory, configuration)
        try:
            after = await financial(restored)
            assert after["status"]["recovery_hold"] is True
            after["status"]["recovery_hold"] = before["status"]["recovery_hold"]
            assert after == before
            assert restored._runtime._ack_portfolio_items is None
        finally:
            await restored.close()
        records: list[dict[str, Any]] = []
        with Store(directory) as store:
            store.replay(records.append)
        assert not any(r.get("input", {}).get("type") == "open_acknowledgements" for r in records)

    asyncio.run(run())


def test_next_group_revalidates_dormant_rows(tmp_path: Path) -> None:
    async def run() -> None:
        configuration = config(tmp_path)
        directory = tmp_path / "state"
        owner, reports = await prepared(directory, configuration)
        dormant = market(configuration, 0, "DORMANT")
        try:
            await owner.call({"type": "market", "market": dormant})
            await owner.call({"type": "open_acknowledgements", "reports": reports[:2]})
            before = await financial(owner)

            def corrupt_nondurable_fixture() -> None:
                owner._runtime.allocations[dormant["id"]].state["position_principal"] = "bad"

            await asyncio.get_running_loop().run_in_executor(
                owner._worker, corrupt_nondurable_fixture
            )
            with pytest.raises(LiveError, match="invalid decimal"):
                await owner.call({"type": "open_acknowledgements", "reports": reports[2:4]})
            assert owner._runtime._ack_portfolio_items is None
        finally:
            await owner.close()
        restored = Owner(directory, configuration)
        try:
            after = await financial(restored)
            after["status"]["recovery_hold"] = before["status"]["recovery_hold"]
            assert after == before
        finally:
            await restored.close()

    asyncio.run(run())


@pytest.mark.parametrize("scope", ["*", "v00"])
def test_last_open_can_unblock_tp_after_an_earlier_quiet_group(
    tmp_path: Path, scope: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        cfg = config(tmp_path)
        policy = cfg["profile"]["configuration"]
        policy["global_tp_pct"] = "2" if scope == "*" else None
        policy["exchange_tp_pct"] = "2" if scope == "v00" else None
        signals: list[int] = []
        portfolio = Runtime._portfolio

        def observed(runtime: Runtime) -> list[str]:
            changed = portfolio(runtime)
            signals.append(runtime.cycles[scope].signals)
            return changed

        results = []
        for grouped in (False, True):
            directory = tmp_path / str(grouped)
            owner, reports = await prepared(directory, cfg, "owned")
            runtime = owner._runtime
            try:
                # The first group is below target. The next one has an eligible
                # bid, but every attempted order must be acknowledged first.
                await owner.call({"type": "open_acknowledgements", "reports": reports[:-3]})
                assert runtime._ack_portfolio_items is None
                assert runtime.cycles[scope].signals == 0
                bridge: Any = owner
                await book(bridge, market(cfg, 0, "ASSET0"), "104")
                signals.clear()
                with monkeypatch.context() as patch:
                    patch.setattr(Runtime, "_portfolio", observed)
                    if grouped:
                        await owner.call({"type": "open_acknowledgements", "reports": reports[-3:]})
                    else:
                        for report in reports[-3:]:
                            await owner.call(report)
                assert signals == [0, 0, 1]
                assert runtime._ack_portfolio_items is None
                results.append(await financial(owner))
            finally:
                await owner.close()
            restored = Owner(directory, cfg)
            try:
                after = await financial(restored)
                assert after["status"]["recovery_hold"] is True
                after["status"]["recovery_hold"] = results[-1]["status"]["recovery_hold"]
                assert after == results[-1]
            finally:
                await restored.close()
        assert results[0] == results[1]

    asyncio.run(run())
