"""Top-100 window, alias and monthly coverage regressions. No market data required."""

import json
import subprocess
from pathlib import Path

from scripts import research_sweep as run
from scripts.research_sweep_binary import engine_results
from scripts.results_accounting import window_months
from scripts.run_top100_history import make_plan, packets
from scripts.top100_inputs import WINDOWS, normalize, utc

from .test_research_sweep_gap_policy import START, source
from .test_single_daily import single_plan
from .test_sweep_portfolio_selection import binary as binary
from .test_sweep_portfolio_selection import prepare_feature_plan


def test_windows_and_unchanged_ranking_rules(tmp_path: Path) -> None:
    assert WINDOWS["24"] == (utc(2024, 12, 1), utc(2026, 12, 1))
    assert WINDOWS["12"] == (utc(2025, 12, 1), utc(2026, 12, 1))
    assert [window_months(*v) for v in WINDOWS.values()] == [108, 24, 12]
    risk = dict(top_k=16, one_per_venue=True, score="protected", weight="fixed")
    old = dict(id="01", portfolio_selection_v1=risk, step_pct="5.0", tp_pct="8")
    new = normalize(old)
    assert risk["top_k"] == 16
    assert new["portfolio_selection_v1"] == dict(risk, top_k=100)
    assert new == normalize(dict(old, step_pct="5", portfolio_selection_v1=dict(risk, top_k=40)))
    study = dict(
        orders=["OHLC", "OLHC"],
        strategies={
            "a": dict(cache="observed", review=60, configuration=new, aliases=["01", "02"]),
            "b": dict(
                cache="observed",
                review=60,
                configuration=dict(new, id="03", two_hour_review_v1=True),
            ),
        },
    )
    plans = [
        make_plan(tmp_path / name, {}, b, "observed", {}, 1)
        for name, b in packets(study, "observed").items()
    ]
    assert len(plans) == 12
    assert all(
        p["resume"] is False and p["observed_bars_v1"] and "duration_seconds" not in p
        for p in plans
    )
    assert {
        (p["start_ms"], p["end_ms"], p["intraminute_order_v1"], p["configurations"][0]["id"])
        for p in plans
    } == {
        (*w, order, cid)
        for w in WINDOWS.values()
        for order in study["orders"]
        for cid in ("01", "03")
    }


def test_108_calendar_months_including_partial_final_day(tmp_path: Path, binary: Path) -> None:
    start, end = WINDOWS["full"]
    offsets = [(start - START) // 60000, (end - START) // 60000 - 1]
    market = source(tmp_path / "prices", "gate", "A", [100, 101], offsets)
    path, _ = prepare_feature_plan(tmp_path / "features", [market], 1)
    spec = run.read_json(path)
    spec.update(
        schema="grid-portfolio-selection-features-v2",
        start_ms=start,
        end_ms=end,
        bar_minutes=15,
        observed_bars_v1=True,
    )
    run.write_json(path, spec)
    receipt = json.loads(subprocess.check_output([binary, "selection-features", path]))
    assert receipt["frame_count"] > 300000
    plan = single_plan(tmp_path, market, {"parts": receipt["parts"]})
    plan["configurations"][0]["portfolio_selection_v1"]["top_k"] = 100
    plan.update(
        start_ms=start,
        end_ms=end,
        selection_review_minutes=60,
        observed_bars_v1=True,
        result_output="framed_msgpack_v1",
        trace=False,
    )
    folder = tmp_path / "full"
    summary = run.engine_run(binary, plan, folder)["summary"]
    (frame,) = engine_results(folder / "engine", summary)
    dates = frame["performance"]["total"]["monthly"]
    assert len(dates) == 108 and sum(m["complete_month"] for m in dates) == 107
    assert dates[-1]["end_ms"] == end and not dates[-1]["complete_month"]
    assert frame["balances"]["total"]["minutes"] == (end - start) // 60000
    assert summary["processed_records"] == 2 and summary["last_ms"] == end - 57000
