"""Adjacent OPEN evaluation reuses only the just-validated QUOTE reservation."""

from __future__ import annotations

import asyncio
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from grid.live import engine
from grid.live.owner import LiveError, Owner
from tests.live.test_fast_acknowledgements import financial, prepared
from tests.native.test_runtime import NOW, config, fill, observation


async def _acknowledge(
    owner: Owner,
    reports: list[dict[str, Any]],
    reuse: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[str], list[Fraction | None]]:
    original, reserved = engine._reduce_owned, engine.reserved
    reservation_math = engine._reserved_working
    calls: list[str] = []
    supplied: list[Fraction | None] = []

    def counted(
        state: dict[str, Any],
        context: engine.Context,
        currency: str,
        working: dict[int, dict[str, Any]],
        *,
        checking_all: bool = False,
    ) -> Fraction:
        calls.append(currency)
        return reservation_math(state, context, currency, working, checking_all=checking_all)

    def checked(
        state: dict[str, Any],
        event: dict[str, Any],
        context: engine.Context,
        *,
        checked_quote_reserve: Fraction | None = None,
        **proofs: Any,
    ) -> engine.Transition:
        if event["type"] == "reconciled":
            supplied.append(checked_quote_reserve)
            if checked_quote_reserve is not None:
                assert owner._runtime._ack_changes is not None
                assert checked_quote_reserve == reserved(state, context, "QUOTE")
        return original(
            state,
            event,
            context,
            checked_quote_reserve=checked_quote_reserve if reuse else None,
            **proofs,
        )

    with monkeypatch.context() as patch:
        patch.setattr(engine, "_reserved_working", counted)
        patch.setattr(engine, "_reduce_owned", checked)
        await owner.call({"type": "open_acknowledgements", "reports": reports})
    return calls, supplied


@pytest.mark.parametrize("fixture", ["clean", "owned", "dirty_sell", "token_shortfall"])
def test_adjacent_quote_reuse_matches_fresh_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fixture: str
) -> None:
    async def run() -> None:
        configuration = config(tmp_path)
        results = []
        calls: dict[str, list[str]] = {}
        for variant in ("recompute", "reuse"):
            owner, reports = await prepared(
                tmp_path / variant, configuration, "owned" if fixture == "owned" else "clean"
            )
            try:
                if fixture == "dirty_sell":
                    command = next(
                        c for c in owner._runtime.commands.values() if c["price"] == "100"
                    )
                    await owner.call(
                        observation(
                            command,
                            status="closed",
                            filled=command["amount"],
                            trades=[fill(command, "held-for-dirty-sell", NOW)],
                        )
                    )
                    reports = [r for r in reports if r["order_id"] != command["order_id"]]

                def install_fixture(owner: Owner, key: str) -> None:
                    runtime = owner._runtime
                    a = runtime.allocations[key]
                    if fixture == "dirty_sell":
                        assert any(
                            o["side"] == "sell" and not a.bindings[o["id"]]["attempted"]
                            for o in a.state["orders"]
                        )
                        a.state["sell_dirty"] = True
                    elif fixture == "token_shortfall":
                        a.state["orders"][0]["reserves"].append({"currency": "FEE", "amount": "1"})
                    runtime._commit({"type": "test_quote_reuse_fixture"}, [key])

                await asyncio.get_running_loop().run_in_executor(
                    owner._worker, install_fixture, owner, reports[0]["market"]
                )
                calls[variant], supplied = await _acknowledge(
                    owner, reports, variant == "reuse", monkeypatch
                )
                assert supplied
                if fixture == "dirty_sell":
                    assert supplied[0] is None
                    assert any(value is not None for value in supplied[1:])
                else:
                    assert supplied[0] is not None
                if fixture == "token_shortfall":
                    assert "FEE" in calls[variant]
                    assert any(
                        a.state["reconcile_reason"]
                        == "outstanding reservation exceeds allocated funds"
                        for a in owner._runtime.allocations.values()
                    )
                results.append(await financial(owner))
            finally:
                await owner.close()
            restored = Owner(tmp_path / variant, configuration)
            try:
                after = await financial(restored)
                after["status"]["recovery_hold"] = results[-1]["status"]["recovery_hold"]
                assert after == results[-1]
            finally:
                await restored.close()
        assert results[0] == results[1]
        if fixture != "token_shortfall":
            assert calls["reuse"].count("QUOTE") < calls["recompute"].count("QUOTE")
        assert calls["reuse"].count("BASE") == calls["recompute"].count("BASE")
        assert calls["reuse"].count("FEE") == calls["recompute"].count("FEE")

    asyncio.run(run())


class InjectedStop(BaseException):
    pass


@pytest.mark.parametrize("error_type", [RuntimeError, InjectedStop])
def test_reused_quote_failure_retains_only_durable_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error_type: type[BaseException]
) -> None:
    async def run() -> None:
        configuration = config(tmp_path)
        owner, reports = await prepared(tmp_path / "state", configuration)
        before = await financial(owner)
        original = engine._reduce_owned
        reused = 0

        def interrupt(
            state: dict[str, Any],
            event: dict[str, Any],
            context: engine.Context,
            *,
            checked_quote_reserve: Fraction | None = None,
            **proofs: Any,
        ) -> engine.Transition:
            nonlocal reused
            result = original(
                state, event, context, checked_quote_reserve=checked_quote_reserve, **proofs
            )
            if checked_quote_reserve is not None:
                reused += 1
                if reused == 2:
                    raise error_type("interrupted adjacent funding proof")
            return result

        try:
            with monkeypatch.context() as patch:
                patch.setattr(engine, "_reduce_owned", interrupt)
                with pytest.raises((LiveError, InjectedStop), match="adjacent funding proof"):
                    await owner.call({"type": "open_acknowledgements", "reports": reports[:2]})
            assert reused == 2
            assert owner._runtime.failed and owner._runtime._ack_changes is None
            with pytest.raises(LiveError, match="reopen"):
                await owner.call({"type": "status"})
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
