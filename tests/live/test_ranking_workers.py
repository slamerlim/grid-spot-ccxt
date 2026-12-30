"""Scheduled reviews preserve exact decisions across process boundaries."""

from __future__ import annotations

import asyncio
import multiprocessing
import os
from fractions import Fraction
from multiprocessing.pool import MapResult
from pathlib import Path
from typing import Any

import pytest

from grid.live.config import ranking_cost
from grid.live.owner import LiveError, Owner
from grid.live.selection import MarketCalculations, cost_key
from grid.live.store import Store, _encode_rows, capture_history
from tests.live.test_engine import context
from tests.native.test_runtime import NOW, config, market, seed, start


def test_two_hundred_unique_costs_reuse_existing_workers(monkeypatch: pytest.MonkeyPatch) -> None:
    c = context()
    assert c.rules is not None
    jobs = {
        cost_key(c.profile, c.rules, bid): (c.profile, c.rules, bid)
        for bid in (Fraction(i, 100) for i in range(10000, 10260))
    }
    subset = dict(list(jobs.items())[:200])
    market_pool = MarketCalculations()
    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: {0, 1})
    previous = set(multiprocessing.active_children())
    try:
        serial = market_pool.calculate(subset)
        assert not market_pool.warm
        all_costs = market_pool.calculate(jobs)
        workers = set(multiprocessing.active_children()) - previous
        assert len(workers) == 2
        assert serial == {key: all_costs[key] for key in subset}
        # Check that the smaller review actually reaches the existing pool.
        original = MarketCalculations.parallel
        batches = []

        def record(self: MarketCalculations, operation: Any, rows: Any) -> Any:
            batches.append(len(rows))
            return original(self, operation, rows)

        monkeypatch.setattr(MarketCalculations, "parallel", record)
        assert list(market_pool.calculate(subset).items()) == list(serial.items())
        assert batches == [200]
        assert set(multiprocessing.active_children()) - previous == workers
    finally:
        market_pool.close()
    assert set(multiprocessing.active_children()) == previous


def test_paper_encoding_warms_one_pool_for_the_full_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = context()
    assert c.rules is not None
    jobs = {
        cost_key(c.profile, c.rules, price): (c.profile, c.rules, price)
        for price in (Fraction(i, 100) for i in range(10000, 10260))
    }
    expected = {key: ranking_cost(*job) for key, job in jobs.items()}
    small = dict(list(jobs.items())[:200])
    packets = []
    for i in range(2):
        cid = f"order-{i}"
        history = capture_history(
            {"orders": {cid: {"id": cid, "clientOrderId": cid, "status": "open"}}, "trades": []},
            None,
        )
        assert history is not None and history.expanded
        packets.append((history.pending,))
    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: {0, 1, 2})
    previous = set(multiprocessing.active_children())
    market_pool = MarketCalculations()
    try:
        binary = [_encode_rows(*job) for job in packets]
        assert market_pool.encode_batch(_encode_rows, packets) == binary
        encoded_workers = set(multiprocessing.active_children()) - previous
        assert len(encoded_workers) == 3
        assert market_pool.calculate(small) == {key: expected[key] for key in small}
        assert set(multiprocessing.active_children()) - previous == encoded_workers

        assert list(market_pool.calculate(jobs).items()) == list(expected.items())
        assert market_pool.encode_batch(_encode_rows, packets) == binary
        assert set(multiprocessing.active_children()) - previous == encoded_workers
    finally:
        market_pool.close()
    assert set(multiprocessing.active_children()) == previous


@pytest.mark.parametrize("lost_result", [False, True])
def test_scheduled_review_matches_one_cpu_and_reaps_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lost_result: bool
) -> None:
    async def review(directory: Path, cpus: set[int]) -> tuple[object, object]:
        children = set(multiprocessing.active_children())
        monkeypatch.setattr(os, "sched_getaffinity", lambda pid: cpus)
        owner = Owner(directory, configuration)
        bridge: Any = owner
        try:
            for i in range(260):
                row = market(configuration, i % 7, f"ASSET{i:04d}")
                row["rules"]["min_cost"] = str(85 + i)
                if i % 2:
                    row["rules"].pop("price_tick")
                    row["rules"].update(
                        price_mode="significant", price_digits=5, max_price_decimals=4
                    )
                await seed(bridge, row)
            await start(bridge)
            status = await owner.call({"type": "tick", "now_ms": NOW + 3600000})
            assert status["selected_count"] == 40
            commands = await owner.call({"type": "commands"})
            assert len(commands) > 40
            assert len(set(multiprocessing.active_children()) - children) == (
                len(cpus) if len(cpus) > 1 else 0
            )
            expected = status["markets"], status["funds"], status["cycles"]
            terms = [
                (c["market"], c["side"], c["kind"], c["price"], c["amount"], c["status"])
                for c in commands
            ]
            if lost_result and len(cpus) > 1:

                def timeout(self: object, timeout: float | None = None) -> None:
                    raise multiprocessing.TimeoutError("ranking work did not return")

                with monkeypatch.context() as scope:
                    scope.setattr(MapResult, "get", timeout)
                    with pytest.raises(LiveError, match="ranking work did not return"):
                        await owner.call({"type": "tick", "now_ms": NOW + 7200000})
                assert set(multiprocessing.active_children()) == children
                with pytest.raises(LiveError, match="reopen"):
                    await owner.call({"type": "commands"})
                await owner.close()
                owner = Owner(directory, configuration)
                recovered = await owner.call({"type": "status"})
                assert recovered["recovery_hold"] is True
                assert recovered["now_ms"] == status["now_ms"]
                assert (recovered["markets"], recovered["funds"], recovered["cycles"]) == expected
                status = recovered
        finally:
            await owner.close()
        assert set(multiprocessing.active_children()) == children
        assert Store.verify(directory)["sequence"] == status["sequence"]
        return expected, terms

    configuration = config(tmp_path, 7)
    configuration["book_age_ms"] = 7200000
    for venue in configuration["venues"]:
        venue["allocated_usdt"] = "1000000"
    assert asyncio.run(review(tmp_path / "serial", {0})) == asyncio.run(
        review(tmp_path / "parallel", {0, 1})
    )
