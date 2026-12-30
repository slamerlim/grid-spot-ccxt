"""A strict LIMIT can fill in its placement minute, never at its placement point."""

import struct
from fractions import Fraction as F
from math import ceil, floor
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as runner
from scripts.research_sweep_binary import engine_results

from .test_research_sweep_gap_policy import START, run_failure, source
from .test_research_sweep_gap_policy import engine as engine
from .test_single_daily import single_plan
from .test_stability_ladder import fills, phases
from .test_sweep_portfolio_selection import feature_file, observation

Row = dict[str, Any]
# A fixed 5% geometric step, tick 0.01, 60% depth. The eighteenth level is below 40.
LEVELS = [F(floor(10_000 * F(95, 100) ** i), 100) for i in range(1, 18)]


def _job(root: Path, candles: list[tuple[int, ...]], *, minimum: int = 0) -> Row:
    market = source(root / "data", "gate", "A", [100] * len(candles))
    path = Path(market["path"])
    path.write_bytes(
        b"".join(struct.pack("<qffff", START + i * 60_000, *bar) for i, bar in enumerate(candles))
    )
    market["sha256"] = runner.sha256(path)
    market["rules"]["min_cost"] = str(minimum)
    feature = feature_file(root / "features.bin", [market], {market["id"]: [observation(0.3)]})
    plan = single_plan(root, market, feature)
    plan.update(
        result_output="framed_msgpack_v1",
        release_closed_pairs_on_venue_tp_v1=True,
        reprice_sell_on_scope_tp_v1=True,
        reprice_sell_on_new_minute_v1=True,
        record_exit_episodes_v1=True,
        record_tp_sell_wait_v1=True,
    )
    plan["configurations"][0].update(
        prepost_full_grid_v1=True, independent_minute_tp_cycles_v1=True
    )
    return plan


def _result(engine: Path, plan: Row, folder: Path) -> Row:
    summary = runner.engine_run(engine, plan, folder)["summary"]
    (row,) = engine_results(folder / "engine", summary)
    return row


def test_quote_reserved_for_whole_ladder_at_seed(engine: Path, tmp_path: Path) -> None:
    # Equality at 95 leaves the head posted. The deeper levels need multiple lots.
    plan = _job(tmp_path, [(100, 100, 95, 95)], minimum=85)
    row = _result(engine, plan, tmp_path / "full")
    assert row["prepost_full_grid_v1"] is True and row["resting_grid_buys_v1"] == 184
    assert [F(t["price"]) for t in fills(tmp_path / "full")] == [100]
    reserved = sum(x * ceil(85 / x) for x in LEVELS)
    balance = row["balances"]["total"]
    assert F(balance["spent"]) == 100
    assert F(balance["quote_used"]) == F(balance["quote_total"]) == reserved
    assert F(balance["capital"]) == F("100.2") + reserved
    assert F(balance["quote_free"]) == 0


@pytest.mark.parametrize("order,offset", [("OHLC", 2000), ("OLHC", 1000)])
def test_only_previously_funded_buys_in_the_seed_minute(
    engine: Path, tmp_path: Path, order: str, offset: int
) -> None:
    plan = _job(tmp_path, [(100, 100, 39, 39)], minimum=85)
    plan["intraminute_order_v1"] = order
    folder = tmp_path / "full"
    row = _result(engine, plan, folder)
    log = fills(folder)
    buys = log[1 : len(LEVELS) + 1]
    assert log[0]["timestamp_ms"] == START
    assert [F(t["price"]) for t in buys] == LEVELS
    assert all(t["side"] == "BUY" and t["timestamp_ms"] == START + offset for t in buys)
    assert all(F(t["fee"]) == F(t["cost"]) / 500 for t in log)
    seed, crossing, *_ = phases(folder)
    assert seed["audit"][0][8:] == ["0", 0]
    costs = [price * ceil(85 / price) for price in LEVELS]
    assert [F(t["cost"]) for t in buys] == costs
    assert len(crossing["audit"]) == len(LEVELS)
    for i, a in enumerate(crossing["audit"]):
        assert a[0] == "grid" and F(a[1]) == 39
        assert a[6] == START < crossing["at"] and F(a[7]) == 100
        assert (F(a[8]), a[9]) == (sum(costs[i:]), len(LEVELS) - i)
    if order == "OHLC":
        assert F(row["balances"]["total"]["quote_used"]) == 0
        assert F(row["balances"]["total"]["spent"]) == 100 + sum(costs)


@pytest.mark.parametrize("stop", [1, 2])
def test_restores_every_remaining_limit_and_reserve(
    engine: Path, tmp_path: Path, stop: int
) -> None:
    plan = _job(tmp_path, [(100, 100, 91, 91), (90, 90, 80, 80), (39, 39, 39, 39), (115,) * 4])
    full = tmp_path / "full"
    expected = _result(engine, plan, full)
    log = fills(full)
    *buys, sale = log
    assert all(t["side"] == "BUY" for t in buys)
    assert [F(t["price"]) for t in buys] == [100, *LEVELS]
    assert sale["side"] == "SELL" and F(sale["quantity"]) == len(buys)
    # The basket closed individually. A flat TP cannot cancel the next grid
    # and replace it with a seed at the high of this candle.
    assert not expected["aggregate_cycles"]["tp_exit_episodes_v1"]
    assert F(expected["balances"]["total"]["quote_used"]) > 0
    partial = tmp_path / "partial"
    runner.engine_run(
        engine,
        dict(plan, stop_after_blocks=stop, output_dir=str(partial / "engine")),
        partial,
        expected_codes=(3,),
    )
    resume = tmp_path / "resume"
    resume.mkdir()
    continued = runner.copy_checkpoint(engine, partial, resume)
    assert _result(engine, continued, resume) == expected
    for name in ("trades.jsonl", "series.bin", "configurations.bin"):
        assert (full / "engine" / name).read_bytes() == (resume / "engine" / name).read_bytes()


def test_rank_reentry_does_not_backdate_skipped_limits(engine: Path, tmp_path: Path) -> None:
    plan = _job(tmp_path, [(100,) * 4])
    first = source(tmp_path / "rank", "gate", "A", [100, 85, 70, 60], [0, 60, 120, 121])
    second = source(tmp_path / "rank", "gate", "B", [100] * 4, [0, 60, 120, 121])
    features = feature_file(
        tmp_path / "rank.bin",
        [first, second],
        {
            first["id"]: [observation(s) for s in (0.3, 0.01, 0.3)],
            second["id"]: [observation(0.1)] * 3,
        },
    )
    plan.update(
        sources=[first, second], selection_features=features, end_ms=first["last_ms"] + 60_000
    )
    plan["configurations"][0]["portfolio_selection_v1"]["top_k"] = 1
    folder = tmp_path / "full"
    _result(engine, plan, folder)
    log = [t for t in fills(folder) if t["source_id"] == first["id"]]
    assert [F(t["price"]) for t in log] == [100, *(p for p in LEVELS if 60 < p < 70)]
    assert {t["timestamp_ms"] for t in log[1:]} == {START + 121 * 60_000}
    for a in phases(folder)[-1]["audit"]:
        assert a[6] == START + 120 * 60_000 and F(a[7]) == 70


def test_explicit_mode_and_incompatible_policies(engine: Path, tmp_path: Path) -> None:
    plan = _job(tmp_path, [(100,) * 4, (90,) * 4])
    cfg = plan["configurations"][0]
    conflict = [
        dict(plan, delay_buy_1m_v1=True),
        dict(plan, configurations=[dict(cfg, delay_buy_1m_v1=True)]),
        dict(plan, prepost_full_grid_v1=True),
        dict(plan, grid_buy_policy_v2="wait"),
    ]
    changes: list[Row] = [
        *[dict(prepost_full_grid_v1=v) for v in (False, 1, "true")],
        dict(resting_grid_buys_v1=184),
        dict(resting_grid_buys_v1=2),
        dict(first_buy_only_v1=True),
        dict(max_additions_v1=2),
        dict(young_five_buys_v1=True),
        dict(addition_age_v1=dict(days=30, resting_buy="keep")),
        dict(portfolio_selection_v1=dict(cfg["portfolio_selection_v1"], weight="unknown")),
    ]
    for weight in ("raw", "sqrt"):
        partial = dict(
            cfg, portfolio_selection_v1=dict(cfg["portfolio_selection_v1"], weight=weight)
        )
        del partial["prepost_full_grid_v1"]
        conflict.append(dict(plan, configurations=[partial]))
    for change in changes:
        conflict.append(dict(plan, configurations=[dict(cfg, **change)]))
    for i, invalid in enumerate(conflict):
        target = tmp_path / str(i)
        assert run_failure(engine, dict(invalid, output_dir=str(target / "engine")), target)


def test_posted_orders_determine_same_minute_fills(engine: Path, tmp_path: Path) -> None:
    from scripts.results_viewer_jobs import _raw_frames

    plan = _job(tmp_path, [(100, 100, 80, 80)])
    single = dict(plan["configurations"][0], id="single")
    del single["prepost_full_grid_v1"]
    plan["configurations"].append(single)
    folder = tmp_path / "full"
    summary = runner.engine_run(engine, plan, folder)["summary"]
    rows = list(engine_results(folder / "engine", summary))
    assert len(rows) == 2 and all("delay_buy_1m_v1" not in r for r in rows)
    hits = {
        phase["config_id"]: [F(t[2]) for t in phase["fills"]]
        for phase in _raw_frames(folder / "engine/series.bin")
        if phase["kind"] == "portfolio_phase_v1" and phase["at"] == START + 2000
    }
    # The same price crosses four levels, but only existing orders may fill.
    assert hits == {"single": [F(95)], "selection-fixture": LEVELS[:4]}


def test_individual_sell_places_next_grid_before_following_quote(
    engine: Path, tmp_path: Path
) -> None:
    plan = _job(tmp_path, [(100, 110, 96, 96), (96, 96, 94, 94)])
    cfg = plan["configurations"][0]
    cfg["global_tp_pct"] = cfg["exchange_tp_pct"] = "12"
    del cfg["independent_minute_tp_cycles_v1"]
    folder = tmp_path / "full"
    _result(engine, plan, folder)
    _, sale, buys, *_ = phases(folder)
    assert sale["at"] == START + 1000 and sale["audit"][0][0] == "individual"
    assert buys["at"] == START + 2000
    assert [F(t[2]) for t in buys["fills"]] == [F("102.60"), F("97.47")]
    assert all(a[6] == sale["at"] and F(a[7]) == 110 for a in buys["audit"])


@pytest.mark.parametrize("scope", ["venue", "global"])
def test_scope_sell_cancels_whole_grid_before_the_next_drop(
    engine: Path, tmp_path: Path, scope: str
) -> None:
    # The signal appears at 103. The next fresh minute at 39 crosses all 17 old limits.
    # Those BUYs must already be gone. The new SELL at 39 cannot fill at equality.
    plan = _job(tmp_path, [(x,) * 4 for x in (100, 103, 39)])
    plan["configurations"][0].update(
        exchange_tp_pct="2" if scope == "venue" else "5",
        global_tp_pct="2" if scope == "global" else "5",
    )
    folder = tmp_path / "full"
    result = _result(engine, plan, folder)
    assert [F(t["price"]) for t in fills(folder)] == [100]
    assert F(result["balances"]["total"]["quote_used"]) == 0
    assert F(result["balances"]["total"]["spent"]) == 100
