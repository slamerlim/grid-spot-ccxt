"""A reservation proof is valid only inside one adjacent OPEN report segment."""

from __future__ import annotations

import asyncio
import copy
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from grid.live import engine
from grid.live.owner import LiveError, Owner
from tests.live.test_fast_acknowledgements import financial, prepared
from tests.native.test_runtime import config


async def observed_group(
    owner: Owner,
    reports: list[dict[str, Any]],
    reuse: bool,
    replacement: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[Fraction | None], int]:
    runtime = owner._runtime
    original, reserved, portfolio = runtime._observations, engine.reserved, runtime._portfolio
    proofs: list[Fraction | None] = []
    calls = 0
    replaced = False

    def counted(state: dict[str, Any], context: engine.Context, currency: str) -> Fraction:
        nonlocal calls
        calls += currency == "QUOTE"
        return reserved(state, context, currency)

    def observed(
        report: dict[str, Any], *, prior_quote_reserve: Fraction | None = None
    ) -> Fraction | None:
        proofs.append(prior_quote_reserve)
        if prior_quote_reserve is not None:
            a = runtime.allocations[report["market"]]
            assert prior_quote_reserve == reserved(a.state, a.context, "QUOTE")
        return original(report, prior_quote_reserve=prior_quote_reserve if reuse else None)

    def replace_state() -> list[str]:
        nonlocal replaced
        result = portfolio()
        if replacement and not replaced:
            a = runtime.allocations[reports[0]["market"]]
            a.state = copy.deepcopy(a.state)
            replaced = True
        return result

    with monkeypatch.context() as patch:
        patch.setattr(engine, "reserved", counted)
        patch.setattr(runtime, "_observations", observed)
        patch.setattr(runtime, "_portfolio", replace_state)
        await owner.call({"type": "open_acknowledgements", "reports": reports})
    return proofs, calls


@pytest.mark.parametrize(
    "fixture", ["adjacent", "interleaved", "new_grid", "replacement", "exit", "no_rules"]
)
def test_group_quote_proof_matches_full_report_recomputation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fixture: str
) -> None:
    async def run() -> None:
        configuration = config(tmp_path, 2)
        states = []
        counts = []
        for reuse in (False, True):
            directory = tmp_path / str(reuse)
            owner, reports = await prepared(directory, configuration)
            first = reports[:4]
            if fixture == "interleaved":
                second = [r for r in reports if r["market"] != first[0]["market"]]
                selected = [*first[:2], *second[:2], *first[2:]]
            else:
                selected = first
            try:

                def install_fixture(owner: Owner, key: str) -> None:
                    runtime = owner._runtime
                    if fixture == "new_grid":
                        runtime.allocations[key].state["sweep_full_grid_placed"] = False
                    elif fixture == "exit":
                        runtime._exit("*")
                    elif fixture == "no_rules":
                        runtime.allocations[key].context.rules = None
                    runtime._commit({"type": "test_group_quote_fixture"}, runtime._keys())

                await asyncio.get_running_loop().run_in_executor(
                    owner._worker, install_fixture, owner, first[0]["market"]
                )
                proofs, calls = await observed_group(
                    owner, selected, reuse, fixture == "replacement", monkeypatch
                )
                assert proofs[0] is None
                if fixture in {"exit", "no_rules"}:
                    assert all(proof is None for proof in proofs)
                elif fixture == "replacement":
                    assert proofs[1] is None
                    assert all(proof is not None for proof in proofs[2:])
                elif fixture == "interleaved":
                    assert [p is None for p in proofs] == [True, False, True, False, True, False]
                else:
                    assert all(proof is not None for proof in proofs[1:])
                if fixture == "new_grid":
                    assert len(owner._runtime.allocations[first[0]["market"]].state["orders"]) == 36
                counts.append(calls)
                states.append(await financial(owner))
                # Proofs are stack-local; the next batch always starts afresh.
                subsequent, _ = await observed_group(owner, selected, reuse, False, monkeypatch)
                assert subsequent[0] is None
                assert await financial(owner) == states[-1]
            finally:
                await owner.close()
            restored = Owner(directory, configuration)
            try:
                after = await financial(restored)
                after["status"]["recovery_hold"] = states[-1]["status"]["recovery_hold"]
                assert after == states[-1]
            finally:
                await restored.close()
        assert states[0] == states[1]
        if fixture in {"exit", "no_rules"}:
            assert counts[1] == counts[0]
        else:
            assert counts[1] < counts[0]

    asyncio.run(run())


def test_new_group_freshly_validates_malformed_reservation(tmp_path: Path) -> None:
    async def run() -> None:
        configuration = config(tmp_path)
        owner, reports = await prepared(tmp_path / "state", configuration)
        try:
            await owner.call({"type": "open_acknowledgements", "reports": reports[:2]})
            before = await financial(owner)

            def corrupt_nondurable_reserve() -> None:
                state = owner._runtime.allocations[reports[0]["market"]].state
                state["orders"][-1]["reserves"][0]["amount"] = "bad"

            await asyncio.get_running_loop().run_in_executor(
                owner._worker, corrupt_nondurable_reserve
            )
            with pytest.raises(LiveError, match="invalid decimal"):
                await owner.call({"type": "open_acknowledgements", "reports": reports[2:4]})
            assert owner._runtime.failed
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
