"""Exact isolated venue wallets on the native single-strategy LIMIT sweep."""

from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as runner
from scripts.research_sweep_binary import engine_results

from .test_delist_execution import calendar
from .test_leader_prepost import LEVELS, _job, _result
from .test_research_sweep_gap_policy import START, run_failure, source
from .test_research_sweep_gap_policy import engine as engine
from .test_stability_ladder import fills
from .test_sweep_portfolio_selection import feature_file, observation, plan_for
from .test_tp_fast_replay import recover


def test_unlimited_measures_complete_grid_without_changing_fills(
    engine: Path, tmp_path: Path
) -> None:
    plan = _job(tmp_path, [(100,) * 4, (100, 100, 39, 39)])
    cfg = plan["configurations"][0]
    control = _result(engine, plan, tmp_path / "full")
    plan["output_dir"] = str(tmp_path / "measured/engine")
    cfg["measure_venue_funding_v1"] = True
    row = _result(engine, plan, tmp_path / "measured")
    assert row["measure_venue_funding_v1"] and "venue_funding_v1" not in row
    assert row["trade_hash"] == control["trade_hash"]
    assert row["total"] == control["total"]
    assert F(row["balances"]["total"]["capital"]) == F("1207.911")
    assert F(row["balances"]["venues"][0]["capital"]) == F("1207.911")
    cfg["venue_funding_v1"] = {"gate": "1"}
    plan["output_dir"] = str(tmp_path / "conflict/engine")
    assert "funding" in run_failure(engine, plan, tmp_path / "conflict")


def test_unlimited_measures_each_venue_including_unfilled_buys(
    engine: Path, tmp_path: Path
) -> None:
    markets = [
        source(tmp_path / "data", v, v.upper(), [p] * 5) for v, p in (("gate", 100), ("okx", 50))
    ]
    plan = wallet_plan(tmp_path, markets, {"gate": "1", "okx": "1"})
    cfg = plan["configurations"][0]
    del cfg["venue_funding_v1"]
    cfg["measure_venue_funding_v1"] = True
    row = _result(engine, plan, tmp_path / "measured")
    balances = row["balances"]
    demand = {r["venue"]: F(r["capital"]) for r in balances["venues"]}
    assert set(demand) == {"gate", "okx"} and min(demand.values()) > 1
    assert sum(demand.values()) == F(balances["total"]["capital"])
    for r in balances["venues"]:
        assert F(r["capital"]) == (F(r["spent"]) + F(r["quote_used"])) * 501 / 500


def test_fee_boundary_all_or_nothing_and_same_minute(engine: Path, tmp_path: Path) -> None:
    plan = _job(tmp_path, [(100, 100, 39, 39)])
    config = plan["configurations"][0]
    exact = dict(config, id="exact", venue_funding_v1={"gate": "1207.911"})
    short = dict(config, id="short", venue_funding_v1={"gate": "1207.910999"})
    plan.update(configurations=[config, exact, short], threads=3)
    full = tmp_path / "full"
    summary = runner.engine_run(engine, plan, full)["summary"]
    control, funded, refused = engine_results(full / "engine", summary)
    # 100 + 1,105.50 of previously submitted levels plus 0.2% BUY fees.
    assert (100 + sum(LEVELS)) * 501 / 500 == F("1207.911")
    assert control["total"] == funded["total"]
    assert funded["total"]["buy_count"] == 18
    assert F(funded["balances"]["total"]["capital"]) == F("1207.911")
    assert F(funded["venue_funding_v1"]["gate"]["minimum_free"]) == 0
    assert funded["venue_funding_v1"]["gate"]["refusals"] == 0
    assert refused["total"]["buy_count"] == 0
    assert refused["venue_funding_v1"]["gate"]["refusals"] == 1
    assert F(refused["balances"]["total"]["quote_used"]) == 0
    assert F(refused["balances"]["total"]["quote_free"]) == F("1207.910999")


def wallet_plan(
    root: Path, markets: list[dict[str, Any]], budgets: dict[str, str]
) -> dict[str, Any]:
    features = feature_file(
        root / "features.bin", markets, {s["id"]: [observation(0.5)] for s in markets}
    )
    plan = plan_for(markets, root / "full", features, top_k=10)
    plan.update(
        balance_statistics="daily",
        single_daily_v1=True,
        buy_age_tp_study_v1=True,
        grid_buy_policy_v2="skip",
    )
    plan["configurations"][0].update(
        prepost_full_grid_v1=True,
        record_portfolio_phases_v1=True,
        venue_funding_v1=budgets,
    )
    return plan


def test_competing_grids_resume_only_after_local_release(engine: Path, tmp_path: Path) -> None:
    # The old holding remains unsold after the notice. The cancelled BUY
    # notional alone is enough for the second grid. OKX cash cannot help Gate.
    a = source(tmp_path / "data", "gate", "A", [100] * 5)
    b = source(tmp_path / "data", "gate", "B", [50] * 5)
    c = source(tmp_path / "data", "okx", "C", [100] * 5)
    plan = wallet_plan(tmp_path, [a, b, c], {"gate": "344.5878", "okx": "5000"})
    plan["delistings_v1"] = calendar(a, block=2, stop=3)
    full = tmp_path / "full"
    row = runner.engine_run(engine, plan, full)["summary"]["configurations"][0]
    assert [(t["source_id"], t["timestamp_ms"]) for t in fills(full)] == [
        (a["id"], START),
        (c["id"], START),
        (b["id"], START + 120_000),
    ]
    assert F(row["balances"]["total"]["capital"]) == F("5344.5878")
    assert F(row["balances"]["total"]["spent"]) == 250
    assert row["venue_funding_v1"]["gate"]["refusals"] == 1
    assert F(row["venue_funding_v1"]["gate"]["minimum_free"]) == 0
    recover(engine, tmp_path, plan, row, 1)


def test_unfunded_reentry_is_not_an_immediate_seed(engine: Path, tmp_path: Path) -> None:
    plan = _job(tmp_path, [(100,) * 4, (116,) * 4, (100,) * 4])
    plan["configurations"][0].update(
        tp_pct="15", exchange_tp_pct=None, global_tp_pct=None, venue_funding_v1={"gate": "1207.911"}
    )
    row = _result(engine, plan, tmp_path / "full")
    assert [t["side"] for t in fills(tmp_path / "full")] == ["BUY", "SELL"]
    assert row["venue_funding_v1"]["gate"]["refusals"] == 1
    assert F(row["balances"]["total"]["quote_used"]) == 0
    assert F(row["balances"]["total"]["quote_free"]) == F("1207.911") + F("14.57")


@pytest.mark.parametrize("amount", [1.2, 10, "1.0", "01", "1e3", "-1", ".5", "0.0000001", None])
def test_invalid_funding_is_never_ignored(tmp_path: Path, engine: Path, amount: Any) -> None:
    plan = _job(tmp_path, [(100,) * 4])
    plan["configurations"][0]["venue_funding_v1"] = {"gate": amount}
    assert "funding" in run_failure(engine, plan, tmp_path / "invalid")
