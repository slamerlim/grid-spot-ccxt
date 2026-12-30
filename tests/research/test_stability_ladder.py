"""Offline LIMIT ladders. Only a previously funded order can fill on a price gap."""

from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as runner
from scripts.results_viewer_jobs import _raw_frames

from .test_research_sweep_gap_policy import START, run_failure, source
from .test_research_sweep_gap_policy import engine as fixture_binary  # noqa: F401
from .test_stability_replay import fresh_fixture
from .test_sweep_limit_orders import trades
from .test_sweep_portfolio_selection import feature_file, observation

MINUTE = 60_000
LEVELS = [F(90), F(81), F("72.90"), F("65.61")]
Row = dict[str, Any]


def ladder(tmp_path: Path, width: int, candles: list[tuple[int, ...]]) -> Row:
    plan = fresh_fixture(tmp_path, "skip", candles)
    plan.update(
        release_closed_pairs_on_venue_tp_v1=True,
        release_closed_pairs_on_global_tp_v1=True,
        reprice_sell_on_scope_tp_v1=True,
        record_tp_signals_v1=True,
        record_exit_episodes_v1=True,
        record_tp_sell_wait_v1=True,
        review_pending_sell_once_after_hour_v1=True,
    )
    for cfg in plan["configurations"]:
        cfg.update(
            global_minimum_restart_v1=True,
            tp_freshness_v1="portfolio",
            global_tp_pct="2",
            exchange_tp_pct="2",
            grid_depth_pct="60",
        )
    if width != 1:
        plan["configurations"][0]["resting_grid_buys_v1"] = width
    return plan


def fills(folder: Path) -> list[Row]:
    return [e for e in trades(folder) if e["config_id"] == "selection-fixture"]


def phases(folder: Path) -> list[Row]:
    return [
        e
        for e in _raw_frames(folder / "engine/series.bin")
        if e["kind"] == "portfolio_phase_v1" and e["config_id"] == "selection-fixture"
    ]


@pytest.mark.parametrize("width", [1, 2, 3])
def test_prefund_each_distinct_minimum_lot(
    tmp_path: Path, request: pytest.FixtureRequest, width: int
) -> None:
    plan = ladder(tmp_path, width, [(100,) * 4, (99, 99, 90, 99)])
    pair = plan["sources"][0]
    pair["rules"]["min_cost"] = "85"
    plan["selection_features"] = feature_file(
        tmp_path / "cost.bin", [pair], {pair["id"]: [observation(0.3)]}
    )
    full = tmp_path / "complete"
    binary = request.getfixturevalue("fixture_binary")
    row = runner.engine_run(binary, plan, full)["summary"]["configurations"][0]
    assert row.get("resting_grid_buys_v1", 1) == width
    # Price equality at 90 leaves the head resting. 81 and 72.90 each need two lots.
    assert [F(e["price"]) for e in fills(full)] == [100]
    expected = sum([F(90), F(162), F("145.8")][:width])
    balances = row["balances"]["total"]
    assert F(balances["quote_used"]) == F(balances["quote_total"]) == expected
    assert F(balances["quote_free"]) == 0
    assert F(balances["capital"]) == F("100.2") + expected
    assert F(balances["spent"]) == 100


@pytest.mark.parametrize("width", [1, 2, 3])
def test_gap_fills_preposted_orders_only(
    tmp_path: Path, request: pytest.FixtureRequest, width: int
) -> None:
    plan = ladder(tmp_path, width, [(100,) * 4, (99,) * 4, (90, 90, 45, 45)])
    full = tmp_path / "complete"
    binary = request.getfixturevalue("fixture_binary")
    row = runner.engine_run(binary, plan, full)["summary"]["configurations"][0]
    orders = LEVELS[:width]
    log = fills(full)
    assert [F(e["price"]) for e in log] == [100, *orders]
    assert {e["timestamp_ms"] for e in log[1:]} == {START + 122_000}
    assert all(F(e["fee"]) == F(e["cost"]) / 500 for e in log)
    # 43.04 is the first eligible level below 45. Its reservation is immediate,
    # but this replacement cannot fill at the observation that created it.
    assert F(row["balances"]["total"]["quote_used"]) == F("43.04")
    assert F(row["total"]["spent"]) == 100 + sum(orders)
    seed, crossing = phases(full)
    assert len(crossing["audit"]) == width
    if width > 1:
        assert seed["audit"][0][8:] == ["0", 0]
    for i, audit in enumerate(crossing["audit"]):
        assert audit[0] == "grid" and audit[6] == START
        assert F(audit[7]) == 100 and F(audit[1]) == 45
        if width > 1:
            assert (F(audit[8]), audit[9]) == (sum(orders[i:]), width - i)
        else:
            assert len(audit) == 8


@pytest.mark.parametrize("stop", [2, 3])
def test_refill_retains_order_age_and_exact_resume(
    tmp_path: Path, request: pytest.FixtureRequest, stop: int
) -> None:
    # At 89 only 90 fills. 81 and 72.90 stay posted. At 88 a new 65.61 joins them.
    plan = ladder(tmp_path, 3, [(100,) * 4, (99,) * 4, (89,) * 4, (88, 88, 40, 40), (130,) * 4])
    binary = request.getfixturevalue("fixture_binary")
    full = tmp_path / "complete"
    expected = runner.engine_run(binary, plan, full)["summary"]["configurations"]
    log = fills(full)
    assert [F(e["price"]) for e in log[:5]] == [100, *LEVELS]
    assert log[5]["side"] == "SELL" and F(log[5]["quantity"]) == 5
    assert sum(e["side"] == "SELL" for e in log) == 1
    assert F(log[5]["price"]) == F("94.19")
    crossing = phases(full)[2]
    assert crossing["at"] == START + 182_000
    assert [(a[6] - START, F(a[7])) for a in crossing["audit"]] == [
        (0, F(100)),
        (0, F(100)),
        (2 * MINUTE, F(89)),
    ]
    assert [F(a[8]) for a in crossing["audit"]] == [sum(LEVELS[i:]) for i in (1, 2, 3)]
    partial = tmp_path / "partial"
    runner.engine_run(
        binary,
        dict(plan, output_dir=str(partial / "engine"), stop_after_blocks=stop),
        partial,
        expected_codes=(3,),
    )
    restored = tmp_path / "restored"
    restored.mkdir()
    resumed = runner.copy_checkpoint(binary, partial, restored)
    assert runner.engine_run(binary, resumed, restored)["summary"]["configurations"] == expected
    for name in ("trades.jsonl", "series.bin"):
        assert (full / "engine" / name).read_bytes() == (restored / "engine" / name).read_bytes()


@pytest.mark.parametrize("target,scope", [("2", "global"), ("15", "venue")])
def test_scope_signal_cancels_all_buys_and_keeps_one_sell(
    tmp_path: Path, request: pytest.FixtureRequest, target: str, scope: str
) -> None:
    plan = ladder(tmp_path, 3, [(x,) * 4 for x in (100, 99, 103, 50, 103, 104)])
    plan["configurations"][0]["global_tp_pct"] = target
    binary = request.getfixturevalue("fixture_binary")
    full = tmp_path / "complete"
    runner.engine_run(binary, plan, full)
    log = fills(full)
    # 50 would have crossed all three BUYs. The old SELL must wait through equality.
    sold = log[1]
    assert sold["side"] == "SELL" and sold["exit_scope"] == scope
    assert (F(sold["price"]), F(sold["quantity"]), sold["timestamp_ms"]) == (
        F(103),
        F(1),
        START + 5 * MINUTE,
    )
    assert sum(e["side"] == "SELL" for e in log) == 1


def test_ladder_expires_before_first_quote_after_gap(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    plan = ladder(tmp_path, 3, [(100,) * 4, (99,) * 4])
    pair = source(tmp_path / "age", "gate", "A", [100, 99, 40], [0, 1, 30 * 1440])
    plan.update(
        sources=[pair],
        end_ms=pair["last_ms"] + MINUTE,
        selection_features=feature_file(
            tmp_path / "age.bin", [pair], {pair["id"]: [observation(0.3)] * 721}
        ),
    )
    full = tmp_path / "complete"
    binary = request.getfixturevalue("fixture_binary")
    row = runner.engine_run(binary, plan, full)["summary"]["configurations"][0]
    assert [F(e["price"]) for e in fills(full)] == [100]
    assert F(row["balances"]["total"]["quote_used"]) == 0
    assert F(row["total"]["spent"]) == 100


def test_prefunded_head_fills_and_lower_bound_is_respected(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    # 90 was already posted at the seed. At 85, two funded levels remain above the floor.
    plan = ladder(tmp_path, 3, [(100,) * 4, (85, 85, 50, 50)])
    plan["configurations"][0]["grid_depth_pct"] = "30"
    full = tmp_path / "complete"
    runner.engine_run(request.getfixturevalue("fixture_binary"), plan, full)
    assert [F(e["price"]) for e in fills(full)] == [100, 90, 81, F("72.90")]
    head, tail = phases(full)[2]["audit"]
    assert head[6] == tail[6] == START
    assert (F(head[8]), head[9]) == (F("153.90"), 2)
    assert (F(tail[8]), tail[9]) == (F("72.90"), 1)


def test_rank_departure_retains_only_one_fill(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    plan = ladder(tmp_path, 3, [(100,) * 4, (99,) * 4])
    old = source(tmp_path / "rank", "gate", "A", [100, 99, 40], [0, 1, 60])
    new = source(tmp_path / "rank", "gate", "B", [100] * 3, [0, 1, 60])
    plan.update(
        sources=[old, new],
        end_ms=old["last_ms"] + MINUTE,
        selection_features=feature_file(
            tmp_path / "rank.bin",
            [old, new],
            {
                old["id"]: [observation(0.3), observation(0.01)],
                new["id"]: [observation(0.1)] * 2,
            },
        ),
    )
    full = tmp_path / "complete"
    binary = request.getfixturevalue("fixture_binary")
    row = runner.engine_run(binary, plan, full)["summary"]["configurations"][0]
    assert [F(e["price"]) for e in fills(full) if e["source_id"] == old["id"]] == [100, 90]
    assert row["rank_counts"]["retained_buy_fills"] == 1
    # The replacement pair B now reserves its own three levels at entry.
    assert [F(e["price"]) for e in fills(full) if e["source_id"] == new["id"]] == [100]
    assert F(row["balances"]["total"]["quote_used"]) == sum(LEVELS[:3])


@pytest.mark.parametrize(
    "changes",
    [
        *[{"resting_grid_buys_v1": x} for x in (0, 1, 4, -1, 2.0, True, "3")],
        {"addition_age_v1": {"days": 1, "resting_buy": "cancel"}},
        {"young_five_buys_v1": True},
        {"max_additions_v1": 2},
    ],
)
def test_unsupported_ladder_fails_closed(
    tmp_path: Path, request: pytest.FixtureRequest, changes: Row
) -> None:
    plan = ladder(tmp_path, 2, [(100,) * 4, (99,) * 4])
    plan["configurations"][0].update(changes)
    binary = request.getfixturevalue("fixture_binary")
    assert "resting_grid_buys_v1" in run_failure(binary, plan, tmp_path)
