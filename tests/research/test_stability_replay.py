from __future__ import annotations

import math
from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as runner
from scripts.results_viewer_jobs import _raw_frames

from .test_research_sweep_gap_policy import START, source
from .test_research_sweep_gap_policy import engine as fixture_binary  # noqa: F401
from .test_sweep_limit_orders import trades
from .test_sweep_portfolio_selection import feature_file, observation, plan_for


def fixture(tmp_path: Path) -> dict[str, Any]:
    pair = source(tmp_path / "data", "gate", "A", [100, 90, 65, 65, 130], [0, 1, 5, 9, 10])
    feat = feature_file(tmp_path / "features.bin", [pair], {pair["id"]: [observation(0.3)]})
    plan = plan_for([pair], tmp_path / "complete", feat)
    plan.update(
        buy_age_tp_study_v1=True,
        balance_statistics="daily",
        joint_daily_v1=[[0, 1]],
        threads=2,
    )
    first = plan["configurations"][0]
    first.update(
        record_portfolio_phases_v1=True,
        rank_exit_v1={"resting_buy": "ranked", "lower_tp_points": 0},
        addition_age_v1={"days": 30, "resting_buy": "cancel"},
    )
    plan["configurations"].append(dict(first, id="second", step_pct="5", two_hour_review_v1=True))
    return plan


@pytest.mark.usefixtures("fixture_binary")
def test_recovery_joint(tmp_path: Path, request: pytest.FixtureRequest) -> None:
    binary = request.getfixturevalue("fixture_binary")
    plan = fixture(tmp_path)
    full = tmp_path / "complete"
    answer = runner.engine_run(binary, plan, full)["summary"]["configurations"]
    events = [x for x in trades(full) if x["config_id"] == "selection-fixture"]
    buys = [(F(x["price"]), x["timestamp_ms"] - START) for x in events if x["side"] == "BUY"]
    assert buys == [(100, 0), (90, 300000), (81, 300000), (F("72.9"), 300000)]
    assert events[-1]["side"] == "SELL"
    assert F(events[-1]["quantity"]) == len(buys)
    assert F(events[-1]["price"]) == F(math.ceil(sum(p for p, _ in buys) * 115 / len(buys)), 100)
    frames = list(_raw_frames(full / "engine/series.bin"))
    for w in [1, 2]:
        chunks = [
            r
            for r in frames
            if r["kind"] == "joint_slice_v1" and r["weight"] == w and r["scope"] == "total"
        ]
        assert len(chunks) == 5
        for i in range(9):
            legs = [r for r in frames if r["kind"] == "balance_day_v1" and r["scope"] == "all"]
            assert F(chunks[-1]["ohlc"][i][3]) == sum(
                F(r["ohlc"][i][3]) * (w if r["config_id"] == "second" else 1) for r in legs
            )
    partial = tmp_path / "partial"
    runner.engine_run(
        binary,
        dict(plan, stop_after_blocks=1, output_dir=str(partial / "engine")),
        partial,
        expected_codes=(3,),
    )
    restored = tmp_path / "resumed"
    restored.mkdir()
    resumed = runner.copy_checkpoint(binary, partial, restored)
    assert runner.engine_run(binary, resumed, restored)["summary"]["configurations"] == answer
    assert (restored / "engine/series.bin").read_bytes() == (
        full / "engine/series.bin"
    ).read_bytes()


def fresh_fixture(tmp_path: Path, policy: str, candles: list[tuple[int, ...]]) -> dict[str, Any]:
    import struct

    plan = fixture(tmp_path)
    pair = source(tmp_path / "data", "gate", "A", [100] * len(candles))
    path = Path(pair["path"])
    path.write_bytes(
        b"".join(struct.pack("<qffff", START + 60000 * i, *x) for i, x in enumerate(candles))
    )
    pair["sha256"] = runner.sha256(path)
    feat = feature_file(tmp_path / "features-v2.bin", [pair], {pair["id"]: [observation(0.3)]})
    plan.update(
        sources=[pair],
        selection_features=feat,
        end_ms=pair["last_ms"] + 60000,
        grid_buy_policy_v2=policy,
    )
    return plan


@pytest.mark.parametrize("policy", ["wait", "skip"])
def test_grid_activation_and_recovery(
    tmp_path: Path, request: pytest.FixtureRequest, policy: str
) -> None:
    binary = request.getfixturevalue("fixture_binary")
    plan = fresh_fixture(
        tmp_path, policy, [(100,) * 4, (75,) * 4, (73, 75, 70, 73), (82, 82, 80, 81), (130,) * 4]
    )
    full = tmp_path / "complete"
    answer = runner.engine_run(binary, plan, full)["summary"]["configurations"]
    events = [
        x
        for x in _raw_frames(full / "engine/series.bin")
        if x["kind"] == "portfolio_phase_v1" and x["config_id"] == "selection-fixture"
    ]
    assert F(events[1]["fills"][0][2]) == 90
    first = events[2]
    assert first["at"] == START + (182000 if policy == "wait" else 122000)
    assert F(first["fills"][0][2]) == (81 if policy == "wait" else F("72.9"))
    posted, mark = first["audit"][0][6:]
    assert posted == START + (180000 if policy == "wait" else 60000)
    assert F(mark) == (82 if policy == "wait" else 75)
    assert events[-1]["fills"][0][1] is False
    partial = tmp_path / "partial"
    runner.engine_run(
        binary,
        dict(plan, stop_after_blocks=2, output_dir=str(partial / "engine")),
        partial,
        expected_codes=(3,),
    )
    restored = tmp_path / "resumed"
    restored.mkdir()
    resumed = runner.copy_checkpoint(binary, partial, restored)
    assert runner.engine_run(binary, resumed, restored)["summary"]["configurations"] == answer
    assert (restored / "engine/series.bin").read_bytes() == (
        full / "engine/series.bin"
    ).read_bytes()


@pytest.mark.parametrize("policy", ["wait", "skip"])
def test_same_minute_sale_can_reopen(
    tmp_path: Path, request: pytest.FixtureRequest, policy: str
) -> None:
    binary = request.getfixturevalue("fixture_binary")
    plan = fresh_fixture(tmp_path, policy, [(100, 120, 80, 84), (110, 110, 101, 105)])
    out = tmp_path / "complete"
    runner.engine_run(binary, plan, out)
    events = [x for x in trades(out) if x["config_id"] == "selection-fixture"]
    assert [(x["side"], x["timestamp_ms"] - START) for x in events] == [
        ("BUY", 0),
        ("SELL", 1000),
        ("BUY", 2000),
    ]


@pytest.mark.parametrize("cap", [2, 3])
def test_strict_grid_counts_filled_additions(
    tmp_path: Path, request: pytest.FixtureRequest, cap: int
) -> None:
    binary = request.getfixturevalue("fixture_binary")
    # One opportunity on each minute, including at least one beyond either cap.
    prices = [100, 99, 89, 88, 80, 78, 72, 71, 65, 64, 59, 140]
    plan = fresh_fixture(tmp_path, "skip", [(p,) * 4 for p in prices])
    plan["configurations"][0]["max_additions_v1"] = cap
    folder = tmp_path / "complete"
    results = runner.engine_run(binary, plan, folder)["summary"]["configurations"]
    assert results[0]["max_additions_v1"] == cap
    events = [r for r in trades(folder) if r["config_id"] == "selection-fixture"]
    assert [r["side"] for r in events] == ["BUY"] * (cap + 1) + ["SELL"]


def test_neighbor_controls_change_one_parameter() -> None:
    from scripts.run_stability import arm, neighbors

    for high in (False, True):
        legs: list[dict[str, Any]] = [
            {
                "id": f"strategy-k{k}-venue-seats",
                "portfolio_selection_v1": {"top_k": k, "one_per_venue": True},
            }
            for k in (16, 18, 14)
        ]
        configs = [arm(c, seats) for seats in (True, False) for c in legs]
        for c in configs:
            c["id"] += "-v2-skip"
        neighbors(configs, high)
        assert [c["portfolio_selection_v1"]["top_k"] for c in legs] == [16, 18, 14]
        for i, c in enumerate(configs):
            assert bool(c["portfolio_selection_v1"].get("one_per_venue")) == (i < 3)
            if i % 3 == 0:
                assert c["portfolio_selection_v1"]["top_k"] == (18 if high else 14)
                assert "max_additions_v1" not in c
            else:
                assert c["portfolio_selection_v1"]["top_k"] == (18 if i % 3 == 1 else 14)
                assert c["max_additions_v1"] == (3 if high else 2)


def test_freshness_changes_only_signal_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import run_stability as study

    legs = [
        {
            "id": f"strategy-k{k}-venue-seats",
            "portfolio_selection_v1": {"top_k": k, "one_per_venue": True},
        }
        for k in (16, 18, 14)
    ]
    monkeypatch.setattr(study, "inputs", lambda: ({}, legs))
    monkeypatch.setattr(study, "replay_plan", lambda job, *args: job.plan)
    plans = study.make_inputs(tmp_path / "grid_backtest", tmp_path, freshness=True)
    assert len(plans) == 8
    for n in (12, 24):
        for order in ("ohlc", "olhc"):
            a = plans[f"{n}-{order}-fresh"]
            b = plans[f"{n}-{order}-zero"]
            assert b == dict(a, stale_zero_tp_v1=True)
            assert "delay_buy_1m_v1" not in a and a["grid_buy_policy_v2"] == "skip"
            assert len(a["configurations"]) == 6


def test_split_tp_has_identical_books_and_disjoint_portfolio_pairs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import run_stability as study

    legs = [
        {"id": name, "portfolio_selection_v1": {"top_k": k, "one_per_venue": True}}
        for name, k in zip("ABC", (16, 18, 14), strict=True)
    ]
    monkeypatch.setattr(study, "inputs", lambda: ({}, legs))
    monkeypatch.setattr(study, "replay_plan", lambda job, *args: job.plan)
    plans = study.make_inputs(tmp_path / "grid_backtest", tmp_path, scopes=True)
    assert len(plans) == 4
    for plan in plans.values():
        assert "delay_buy_1m_v1" not in plan and plan["grid_buy_policy_v2"] == "skip"
        assert "stale_zero_tp_v1" not in plan
        configs = plan["configurations"]
        assert len(configs) == len({r["id"] for r in configs}) == 8
        assert plan["joint_daily_v1"] == [[0, 1], [2, 3], [4, 5], [6, 7]]
        for group, mode in zip(
            plan["joint_daily_v1"], ("fresh", "venue", "portfolio", "zero"), strict=True
        ):
            for idx, book in zip(group, legs[1:], strict=True):
                assert configs[idx] == dict(
                    book, id=f"{book['id']}-v2-skip-{mode}", tp_freshness_v1=mode
                )


def test_global_cycle_pairs_change_one_rule(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from scripts import run_stability as study

    legs = [
        dict(id=f"s{k}-t10-e06-g04+strategy", portfolio_selection_v1=dict(one_per_venue=True))
        for k in (1, 2, 3)
    ]
    monkeypatch.setattr(study, "inputs", lambda: ({}, legs))
    plans = study.make_inputs(tmp_path / "engine", tmp_path, cycles=True)
    assert len(plans) == 4
    for name, plan in plans.items():
        assert name.endswith("-cycles") and plan["threads"] == 8
        assert plan["joint_daily_v1"] == [[i, i + 1] for i in range(0, 12, 2)]
        configs = plan["configurations"]
        assert len(configs) == len({c["id"] for c in configs}) == 12
        for i, (e, g) in enumerate([(3, 2), (2, 2), (3, 3)]):
            for j in (0, 1):
                c, d = configs[4 * i + j], configs[4 * i + j + 2]
                assert c["exchange_tp_pct"] == f"{e}.0" and c["global_tp_pct"] == f"{g}.0"
                assert f"-e{e * 2:02d}-g{g * 2:02d}+" in c["id"]
                assert c["tp_freshness_v1"] == "portfolio"
                assert d == dict(
                    c, id=c["id"].removesuffix("-wait") + "-restart", global_minimum_restart_v1=True
                )


def test_shared_right_is_read_only_across_recovery(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    binary = request.getfixturevalue("fixture_binary")
    prices = [100, 99, 89, 88, 80, 78, 72, 71, 65, 64, 59, 58, 52, 140]
    plan = fresh_fixture(tmp_path, "skip", [(p,) * 4 for p in prices])
    a, c = plan["configurations"]
    a["grid_depth_pct"] = "60"
    b = dict(a, id="young", young_five_buys_v1=True)
    plan.update(
        configurations=[a, b, c],
        shared_joint_right_v1=True,
        joint_daily_v1=[[0, 2], [1, 2]],
        threads=3,
    )
    full = tmp_path / "complete"
    results = runner.engine_run(binary, plan, full)["summary"]["configurations"]
    assert sum(x["side"] == "BUY" and x["config_id"] == "young" for x in trades(full)) == 5
    assert sum(x["side"] == "BUY" and x["config_id"] == a["id"] for x in trades(full)) > 5
    frames = list(_raw_frames(full / "engine/series.bin"))
    assert {(x["b"], x["c"], x["weight"]) for x in frames if x["kind"] == "joint_slice_v1"} == {
        (i["id"], c["id"], w) for i in (a, b) for w in (1, 2)
    }
    partial = tmp_path / "partial"
    runner.engine_run(
        binary,
        dict(plan, stop_after_blocks=10, output_dir=str(partial / "engine")),
        partial,
        expected_codes=(3,),
    )
    resumed = tmp_path / "resumed"
    resumed.mkdir()
    restore = runner.copy_checkpoint(binary, partial, resumed)
    assert runner.engine_run(binary, restore, resumed)["summary"]["configurations"] == results
    assert (resumed / "engine/series.bin").read_bytes() == (full / "engine/series.bin").read_bytes()


def test_matched_additions_have_one_shared_c() -> None:
    from scripts.run_stability import PARENTS, addition_books

    originals = [
        dict(id=cid + "-v2-skip", addition_age_v1=dict(days=30, resting_buy="cancel"))
        for _, _, cid in PARENTS[1:]
    ]
    books = addition_books(originals)
    assert len({c["id"] for c in books}) == 5 and max(len(c["id"]) for c in books) <= 128
    assert [c["addition_age_v1"]["days"] for c in books] == [30, 30, 1, 1, 30]
    assert [c.get("young_five_buys_v1", False) for c in books] == [False, True, False, True, False]
    for c in books:
        assert c["global_minimum_restart_v1"] and c["tp_freshness_v1"] == "portfolio"
        assert F(c["global_tp_pct"]) == F(c["exchange_tp_pct"]) == 2


def test_width_preserves_control_and_changes_only_b_top_k() -> None:
    from scripts.run_stability import B_WIDTHS, PARENTS, addition_books, width_books

    originals: list[dict[str, Any]] = [
        dict(
            id=cid + "-v2-skip",
            portfolio_selection_v1=dict(top_k=k, one_per_venue=True),
            addition_age_v1=dict(days=30, resting_buy="cancel"),
        )
        for (_, _, cid), k in zip(PARENTS[1:], (18, 14), strict=True)
    ]
    b, *_, c = addition_books(originals)
    variants = width_books(originals)
    assert variants[-1] == c and len({v["id"] for v in variants}) == 7
    assert B_WIDTHS == (10, 12, 14, 16, 18, 20)
    for k, book in zip(B_WIDTHS, variants[:-1], strict=True):
        assert book == dict(
            b,
            id=b["id"].replace("-k18-", f"-k{k}-"),
            portfolio_selection_v1=dict(b["portfolio_selection_v1"], top_k=k),
        )
    assert variants[4] == b and originals[0]["portfolio_selection_v1"]["top_k"] == 18


def test_archive_templates_do_not_enable_buy_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import run_stability as study

    original: dict[str, Any] = {"delay_buy_1m_v1": True}
    legs = [{"id": k, "portfolio_selection_v1": {"one_per_venue": True}} for k in ("A", "B", "C")]
    monkeypatch.setattr(study, "inputs", lambda: (original, legs))
    plans = study.make_inputs(tmp_path / "engine", tmp_path)
    assert original == {"delay_buy_1m_v1": True}
    assert set(plans) == {
        f"{n}-{order}-{policy}"
        for n in (12, 24)
        for order in ("ohlc", "olhc")
        for policy in ("wait", "skip")
    }
    for name, plan in plans.items():
        assert "delay_buy_1m_v1" not in plan
        assert name.endswith(plan["grid_buy_policy_v2"])
        assert all("-delay" not in c["id"] for c in plan["configurations"])
    for target in (plan, plan["configurations"][0]):
        target["delay_buy_1m_v1"] = True
        with pytest.raises(ValueError, match="archived BUY cooldown"):
            study.replay(tmp_path, tmp_path / "engine", plans)
        del target["delay_buy_1m_v1"]
