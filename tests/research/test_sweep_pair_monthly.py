"""Pair observations reconcile with the exact LIMIT replay across a UTC month boundary."""

from __future__ import annotations

from fractions import Fraction
from pathlib import Path
from typing import Any

from scripts import research_sweep as runner
from scripts.research_sweep_binary import engine_results
from scripts.results_viewer_jobs import _raw_frames

from .test_research_sweep_gap_policy import START, source
from .test_sweep_limit_orders import trades
from .test_sweep_portfolio_selection import HOUR, plan_for, rotating_case
from .test_sweep_portfolio_selection import binary as binary

MINUTE = 60_000


def row_for(binary: Path, plan: dict[str, Any], directory: Path) -> dict[str, Any]:
    event = runner.engine_run(binary, plan, directory)
    (row,) = engine_results(directory / "engine", event["summary"])
    return row


def decoded_rows(
    pair_months: dict[str, Any], source_ordinal: int
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    ordinal, money, quantity, whole, months = pair_months["pairs"][source_ordinal]
    assert ordinal == source_ordinal

    def row(values: list[Any]) -> dict[str, Any]:
        result = dict(zip(pair_months["fields"], values, strict=True))
        for field in ("p", "rp", "pnl", "fees", "peak_spent", "spent", "value"):
            result[field] = Fraction(int(result[field]), int(money))
        result["quantity"] = Fraction(int(result["quantity"]), int(quantity))
        if result["decisions"] is not None:
            result["decisions"] = dict(
                zip(pair_months["decision_fields"], result["decisions"], strict=True)
            )
        return result

    return row(whole), [row(entry) for entry in months]


def test_pair_month_accounting_and_checkpoint(tmp_path: Path, binary: Path) -> None:
    month = 31 * 1440
    a = source(
        tmp_path / "sources",
        "bingx",
        "A",
        [100, 110, 120, 120],
        [month - 2, month - 1, month, month + 1],
    )
    b = source(tmp_path / "sources", "gate", "B", [100], [month - 1])
    c = source(tmp_path / "sources", "okx", "C", [100], [month])
    directory = tmp_path / "full"
    plan = plan_for([c, a, b], directory, top_k=None)
    plan.update(
        balance_statistics="summary",
        result_output="framed_msgpack_v1",
        pair_monthly_v1=True,
        keep_results=False,
    )
    whole = row_for(binary, plan, directory)
    month_report = whole["pair_months"]
    assert month_report["schema"] == "grid-pair-months-v1"
    total_a, (jan_a, feb_a) = decoded_rows(month_report, 0)
    assert [jan_a["ordinal"], feb_a["ordinal"]] == [0, 1]
    assert (jan_a["pnl"], jan_a["p"], jan_a["rp"], jan_a["fees"]) == (
        Fraction("9.8"),
        0,
        0,
        Fraction("0.2"),
    )
    assert (feb_a["pnl"], feb_a["p"], feb_a["rp"], feb_a["fees"]) == (
        Fraction("4.77"),
        Fraction("14.57"),
        Fraction("14.57"),
        Fraction("0.23"),
    )
    assert (jan_a["spent"], feb_a["spent"], feb_a["peak_spent"], total_a["quantity"]) == (
        100,
        0,
        100,
        0,
    )
    total_b, (jan_b, feb_b) = decoded_rows(month_report, 1)
    assert jan_b["last_ms"] == feb_b["last_ms"] == START + (month - 1) * MINUTE + 3000
    assert (feb_b["pnl"], feb_b["spent"], feb_b["value"], total_b["quantity"]) == (0, 100, 100, 1)
    total_c, (feb_c,) = decoded_rows(month_report, 2)
    assert feb_c["ordinal"] == 1 and feb_c["decisions"] is None
    assert sum(row["pnl"] for row in (total_a, total_b, total_c)) == Fraction(
        whole["total"]["total_pnl"]
    )
    exposure = whole["exposure"]["total"]
    assert Fraction(exposure["inventory_cost_minutes"]) == 700
    assert exposure["end_open_positions"] == 2
    assert exposure["end_oldest_open_ms"] == 3 * MINUTE

    baseline = tmp_path / "baseline"
    no_pairs = dict(plan, output_dir=str(baseline / "engine"), pair_monthly_v1=False)
    assert row_for(binary, no_pairs, baseline) == {
        key: value for key, value in whole.items() if key not in {"pair_months", "exposure"}
    }

    paused = tmp_path / "paused"
    stopped = dict(plan, output_dir=str(paused / "engine"), stop_after_blocks=3)
    runner.engine_run(binary, stopped, paused, expected_codes=(3,))
    restored = tmp_path / "resumed"
    restored.mkdir()
    assert row_for(binary, runner.copy_checkpoint(binary, paused, restored), restored) == whole


def test_pair_month_rotation_durations_and_buy_causes(tmp_path: Path, binary: Path) -> None:
    sources, features = rotating_case(tmp_path)
    directory = tmp_path / "rotation"
    plan = plan_for(sources, directory, features)
    plan.update(
        balance_statistics="summary",
        result_output="framed_msgpack_v1",
        pair_monthly_v1=True,
        keep_results=False,
    )
    row = row_for(binary, plan, directory)
    month_report = row["pair_months"]
    _, (old,) = decoded_rows(month_report, 0)
    _, (new,) = decoded_rows(month_report, 1)
    assert old["decisions"]["allowed_ms"] == HOUR
    assert old["decisions"]["admitted"] == 1
    assert old["decisions"]["cancelled"] == 1
    assert old["decisions"]["outside_top"] == 1
    assert new["decisions"]["allowed_ms"] == 2 * MINUTE
    assert new["decisions"]["admitted"] == 1
    assert new["decisions"]["outside_top"] == 1
    assert row["exposure"]["total"]["end_open_positions"] == 1


def test_exposure_groups_assets_across_venues_at_shared_phase(tmp_path: Path, binary: Path) -> None:
    markets = [
        source(tmp_path / "prices", venue, pair, [100])
        for venue, pair in (("bingx", "A"), ("gate", "A"), ("gate", "B"))
    ]
    directory = tmp_path / "exposure"
    plan = plan_for(markets, directory, top_k=None)
    plan.update(
        balance_statistics="summary", result_output="framed_msgpack_v1", pair_monthly_v1=True
    )
    exposure = row_for(binary, plan, directory)["exposure"]
    overall = exposure["total"]
    assert Fraction(overall["peak_asset_cost_share"]) == Fraction(2, 3)
    assert Fraction(overall["peak_venue_cost_share"]) == Fraction(2, 3)
    assert Fraction(overall["inventory_cost_minutes"]) == 300
    assert overall["peak_open_positions"] == 3
    bingx, gate = exposure["venues"]
    assert Fraction(bingx["peak_asset_cost_share"]) == 1
    assert Fraction(gate["peak_asset_cost_share"]) == Fraction(1, 2)


def test_compact_trace_keeps_exact_trade_order_in_existing_checked_stream(
    tmp_path: Path, binary: Path
) -> None:
    sources, features = rotating_case(tmp_path)
    regular, compact = tmp_path / "regular", tmp_path / "compact"
    plan = plan_for(sources, regular, features)
    plan.update(
        balance_statistics="summary", result_output="framed_msgpack_v1", pair_monthly_v1=True
    )
    expected = row_for(binary, plan, regular)
    plan.update(
        output_dir=str(compact / "engine"),
        trace=False,
        trade_trace_v1=True,
        selection_decision_trace=True,
    )
    assert row_for(binary, plan, compact) == expected
    events = list(_raw_frames(compact / "engine" / "series.bin"))
    assert {row["kind"] for row in events} == {"trade_v1", "selection_decision_v1"}
    assert [row["trade"] for row in events if row["kind"] == "trade_v1"] == trades(regular)

    stopped, resumed = tmp_path / "trace-stopped", tmp_path / "trace-resumed"
    runner.engine_run(
        binary,
        dict(plan, output_dir=str(stopped / "engine"), stop_after_blocks=2),
        stopped,
        expected_codes=(3,),
    )
    resumed.mkdir()
    assert row_for(binary, runner.copy_checkpoint(binary, stopped, resumed), resumed) == expected
    assert (resumed / "engine" / "series.bin").read_bytes() == (
        compact / "engine" / "series.bin"
    ).read_bytes()
