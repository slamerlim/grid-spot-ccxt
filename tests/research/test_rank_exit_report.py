from fractions import Fraction as F
from itertools import product
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from scripts.rank_exit_report import (
    combined_frontier,
    exchange_rows,
    interaction_order,
    pareto,
    ranking,
    score,
    terms,
)
from scripts.run_rank_exit import BUY_POLICIES, design
from scripts.run_tp_buy_age import leader_configuration
from scripts.tp_adaptive_model import improvement
from scripts.tp_adaptive_panel import DAY_MS

Row = dict[str, Any]


def study() -> tuple[Row, Row]:
    singles, joint = design()
    configs = {c["id"]: c for c in singles}
    prefix = {}
    for cid, cfg in configs.items():
        k, cut, policy = terms(cfg)
        prefix[cid] = {
            o: [
                dict(
                    month=f"{2024 + (10 + i) // 12}-{(10 + i) % 12 + 1:02d}",
                    rp=str((i or -1) + k + cut + BUY_POLICIES.index(policy) + n),
                    peak="100",
                    cost_ms=[str(DAY_MS * (k + i + cut))] * 7,
                    purchases=["15"] * 7,
                    opening="0",
                    buys=[1] * 7,
                    sells=[0] * 7,
                    records=[2] * 7,
                )
                for i in range(12)
            ]
            for n, o in enumerate(("ohlc", "olhc"))
        }
    return dict(
        required=dict(single=singles),
        interactions=joint,
        seed=1234,
        controls={k: {} for k, v in configs.items() if "rank_exit_v1" not in v},
        objectives=["rp", "holding"],
    ), prefix


def test_all_eighteen_settings_and_the_two_unchanged_controls() -> None:
    singles, joint = design()
    assert len(singles) == 10 and len(joint) == 8
    assert {terms(c) for c in singles + joint} == set(product((10, 12), range(3), BUY_POLICIES))
    assert [c for c in singles if "rank_exit_v1" not in c] == [
        leader_configuration(10, days=14, coin=8),
        leader_configuration(12, days=30, coin=5),
    ]
    assert all(
        c["rank_exit_v1"]["resting_buy"] != "cancel" and c["rank_exit_v1"]["lower_tp_points"] > 0
        for c in joint
    )


def test_first_year_orders_every_joint_case_and_rejects_lookahead() -> None:
    st, paths = study()
    first = interaction_order(st, paths)
    assert "hierarchical" in first["method"]
    assert interaction_order(st, paths) == first
    assert {c["id"] for c in first["configurations"]} == {c["id"] for c in st["interactions"]}
    assert len(first["predictions"]) == 8 and first["training_eligible"] == 10
    next(iter(paths.values()))["ohlc"].append({"month": "2025-11"})
    with pytest.raises(ValueError, match="first twelve"):
        interaction_order(st, paths)


def test_nonconsecutive_market_coverage_and_cost_time_survive_projection() -> None:
    _, history = study()
    p = next(iter(history.values()))
    for seq in p.values():
        seq[0]["buys"][6] = 0
        seq[0]["records"][6] = 0
        seq[1]["buys"][6] = 0
        seq[1]["sells"][6] = 1
    cells = exchange_rows(p["ohlc"])
    assert cells["xt"] == dict(records=22, buys=10, sells=1, active=11, available=11)
    s = score(p, 0, 12)
    assert s["possible"] == s["active"] == 83 and "concentration" not in s
    q = s["orders"]["ohlc"]
    assert F(q["pct"]) == sum(F(m["rp"]) for m in p["ohlc"]) / 12
    assert F(q["holding"]) == sum(F(x) for m in p["ohlc"] for x in m["cost_ms"]) / (
        12 * 7 * 15 * DAY_MS
    )
    p["ohlc"][0]["sells"][6] = 1
    with pytest.raises(ValueError, match="no observed market"):
        exchange_rows(p["ohlc"])


def test_two_objective_hypervolume_and_robust_coverage() -> None:
    frontier = np.array([[2.0, 4.0], [4.0, 2.0]])
    assert improvement(
        np.array([[3.0, 3.0], [5.0, 5.0], [1.0, 1.0]]), frontier, np.zeros(2)
    ).tolist() == [1.0, 13.0, 0.0]

    def result(rp: int, days: int, active: int = 150) -> Row:
        return dict(
            rp=str(rp), days=str(days), active=active, possible=150, goal=rp >= 10 and active == 150
        )

    s = {
        "fast": result(10, 2),
        "better_rp": result(11, 5),
        "low": result(6, 5),
        "incomplete": result(20, 1, 149),
        "tie": result(10, 2),
    }
    assert ranking(s) == ["fast", "tie", "better_rp", "low", "incomplete"]
    assert pareto(s) == ["better_rp", "fast", "tie"]
    archive = {"rankings": {"old": {"ohlc": ["13", 150], "olhc": ["12", 150]}}}
    both = combined_frontier(s, archive, {"old": {"ohlc": "3", "olhc": "3"}})
    assert set(both) == {"old", "fast", "tie"}


def test_stopping_a_queued_coordinator_preserves_running_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import multiprocessing as mp
    import os
    import signal
    import sys

    from scripts import research_sweep
    from scripts import run_rank_exit as worker

    ctx = mp.get_context("fork")
    arrived, send = ctx.Pipe(duplex=False)
    progress = tmp_path / "progress.json"
    progress.write_text('{"status":"RUNNING","completed":10}')

    def locked() -> None:
        send.send(True)
        raise BlockingIOError

    monkeypatch.setattr(worker, "prepare", lambda _: {})
    monkeypatch.setattr(research_sweep, "HeavyJobLock", locked)
    monkeypatch.setattr(sys, "argv", ["runner", "run", str(tmp_path)])
    child = ctx.Process(target=worker.main)
    child.start()
    try:
        assert arrived.poll(5) and arrived.recv()
        assert child.pid is not None
        os.kill(child.pid, signal.SIGTERM)
        child.join(3)
        assert child.exitcode == 0
        assert progress.read_text() == '{"status":"RUNNING","completed":10}'
    finally:
        if child.is_alive():
            child.kill()
            child.join()
        arrived.close()
        send.close()
