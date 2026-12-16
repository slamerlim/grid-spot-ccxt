from fractions import Fraction as F
from pathlib import Path

import pytest

from scripts import research_sweep as runner
from tests.research.test_research_sweep_gap_policy import START, engine, run_failure, source
from tests.research.test_sweep_limit_orders import plan_for, trades

__all__ = ["engine"]
DAY = 1440


@pytest.mark.parametrize("days", [14, 21, 30, 45, 60])
@pytest.mark.parametrize("resting", ["cancel", "keep"])
@pytest.mark.parametrize("stop", [2, 3])
def test_additions_at_deadline_and_resume(
    tmp_path: Path, engine: Path, days: int, resting: str, stop: int
) -> None:
    boundary = days * DAY
    a = source(
        tmp_path,
        "gate",
        "A",
        [100, 92, 65, 50, 120, 75],
        [0, boundary - 1, boundary, boundary + 1, boundary + 2, boundary + 3],
    )
    job = tmp_path / "complete"
    plan = plan_for([a], job, global_tp="15")
    plan.update(balance_statistics="summary", buy_age_tp_study_v1=True)
    plan["configurations"][0]["addition_age_v1"] = {"days": days, "resting_buy": resting}
    result = runner.engine_run(engine, plan, job)["summary"]["configurations"]
    log = trades(job)
    buys = [
        F(t["price"])
        for t in log
        if t["side"] == "BUY" and t["timestamp_ms"] < START + (boundary + 2) * 60_000
    ]
    assert buys == ([100, 90] if resting == "keep" else [100])
    assert all(F(t["fee"]) == F(t["cost"]) / 500 for t in log)
    sale = next(t for t in log if t["side"] == "SELL")
    assert any(t["side"] == "BUY" and t["timestamp_ms"] > sale["timestamp_ms"] for t in log)
    paused = tmp_path / "paused"
    runner.engine_run(
        engine,
        dict(plan, output_dir=str(paused / "engine"), stop_after_blocks=stop),
        paused,
        expected_codes=(3,),
    )
    restored = tmp_path / "restored"
    restored.mkdir()
    resume = runner.copy_checkpoint(engine, paused, restored)
    assert runner.engine_run(engine, resume, restored)["summary"]["configurations"] == result
    assert trades(restored) == log


def test_cancel_during_market_gap(tmp_path: Path, engine: Path) -> None:
    a = source(tmp_path, "gate", "A", [100, 95], [0, 1])
    b = source(tmp_path, "okx", "B", [100, 100], [0, 30 * DAY])
    for policy, reserve in (("cancel", 0), ("keep", 90)):
        dest = tmp_path / policy
        plan = plan_for([a, b], dest, global_tp="15")
        plan.update(balance_statistics="summary", buy_age_tp_study_v1=True)
        plan["configurations"][0]["addition_age_v1"] = {"days": 30, "resting_buy": policy}
        result = runner.engine_run(engine, plan, dest)["summary"]["configurations"][0]
        assert F(result["balances"]["total"]["quote_used"]) == 2 * reserve
        assert [t["side"] for t in trades(dest)] == ["BUY", "BUY"]


@pytest.mark.parametrize("trigger", [506, 511])
def test_global_one_percent_limit(tmp_path: Path, engine: Path, trigger: int) -> None:
    # 499 to 506 realizes exactly 4.99 after fees. At 511 both scopes qualify.
    market = source(tmp_path, "okx", "A", [499, 505, trigger, trigger, trigger + 1])
    dest = tmp_path / "trial"
    plan = plan_for([market], dest, venue_tp="2", global_tp="1")
    assert "aggregate TP outside" in run_failure(engine, plan, tmp_path)
    plan["buy_age_tp_study_v1"] = True
    runner.engine_run(engine, plan, dest)
    sell = next(t for t in trades(dest) if t["side"] == "SELL")
    assert (sell["exit_scope"], F(sell["price"]), sell["timestamp_ms"]) == (
        "global",
        F(trigger),
        START + 240_000,
    )


@pytest.mark.parametrize(("days", "policy"), [(29, "keep"), (60, "sell"), (True, "cancel")])
def test_invalid_age_policy(tmp_path: Path, engine: Path, days: object, policy: str) -> None:
    market = source(tmp_path, "okx", "A", [100, 101])
    plan = plan_for([market], tmp_path / "trial")
    plan["buy_age_tp_study_v1"] = True
    plan["configurations"][0]["addition_age_v1"] = {"days": days, "resting_buy": policy}
    assert "invalid BUY age" in run_failure(engine, plan, tmp_path)


@pytest.mark.parametrize("cap", [2, 3])
def test_cap_counts_fills_releases_reserve_and_resets_at_sale(
    tmp_path: Path, engine: Path, cap: int
) -> None:
    market = source(tmp_path, "gate", "A", [100, 45, 44, 140, 40, 39, 38, 140])
    job = tmp_path / "full"
    plan = plan_for([market], job, global_tp="15")
    plan.update(buy_age_tp_study_v1=True, balance_statistics="summary")
    plan["configurations"][0].update(
        max_additions_v1=cap, addition_age_v1=dict(days=21, resting_buy="cancel")
    )
    result = runner.engine_run(engine, plan, job)["summary"]["configurations"]
    log = trades(job)
    buys: list[F] = []
    closed = 0
    for row in log:
        if row["side"] == "BUY":
            buys.append(F(row["price"]))
        else:
            assert len(buys) == cap + 1
            if closed == 0:
                assert buys == [F(100), F(90), F(81), F("72.9")][: cap + 1]
            assert F(row["quantity"]) == len(buys)
            buys = []
            closed += 1
    assert closed == 2 and result[0]["max_additions_v1"] == cap
    short = tmp_path / "short"
    truncated = source(short, "gate", "A", [100, 45, 44])
    end = runner.engine_run(
        engine, dict(plan, sources=[truncated], output_dir=str(short / "engine")), short
    )
    assert F(end["summary"]["configurations"][0]["balances"]["total"]["quote_used"]) == 0
    paused, restored = tmp_path / "paused", tmp_path / "restored"
    runner.engine_run(
        engine,
        dict(plan, output_dir=str(paused / "engine"), stop_after_blocks=2),
        paused,
        expected_codes=(3,),
    )
    restored.mkdir()
    resume = runner.copy_checkpoint(engine, paused, restored)
    assert runner.engine_run(engine, resume, restored)["summary"]["configurations"] == result
    assert trades(restored) == log


@pytest.mark.parametrize(
    ("flag", "cap"), [(False, 2), (True, 0), (True, 4), (True, True), (True, "2")]
)
def test_cap_requires_explicit_study_and_supported_value(
    tmp_path: Path, engine: Path, flag: bool, cap: object
) -> None:
    plan = plan_for([source(tmp_path, "okx", "A", [100, 90])], tmp_path / "trial")
    plan["buy_age_tp_study_v1"] = flag
    plan["configurations"][0]["max_additions_v1"] = cap
    assert "maximum number of filled additions" in run_failure(engine, plan, tmp_path)


@pytest.mark.parametrize("stop", [1, 2])
def test_day_one_cancels_before_fill(tmp_path: Path, engine: Path, stop: int) -> None:
    test_additions_at_deadline_and_resume(tmp_path, engine, 1, "cancel", stop)


@pytest.mark.parametrize("entry, capped", [(30 * DAY - 1, True), (30 * DAY, False)])
def test_first_fill_age_fixes_cap_across_day_30(
    tmp_path: Path, engine: Path, entry: int, capped: bool
) -> None:
    s = source(
        tmp_path, "gate", "Y", [100, 100, 45, 44, 140], [0, entry, entry + 1, entry + 2, entry + 3]
    )
    folder = tmp_path / "trial"
    plan = plan_for([s], folder, global_tp="15")
    plan.update(
        start_ms=START + entry * 60000, buy_age_tp_study_v1=True, balance_statistics="summary"
    )
    plan["configurations"][0].update(
        young_five_buys_v1=True, addition_age_v1=dict(days=1, resting_buy="cancel")
    )
    row = runner.engine_run(engine, plan, folder)["summary"]["configurations"][0]
    assert row["young_five_buys_v1"] is True
    fills = trades(folder)
    assert fills[0]["timestamp_ms"] == START + entry * 60000
    assert fills[-1]["side"] == "SELL"
    assert (sum(t["side"] == "BUY" for t in fills) == 5) is capped
    assert F(fills[-1]["quantity"]) == len(fills) - 1 >= 5


@pytest.mark.parametrize(
    "changes", [dict(young_five_buys_v1=False), dict(young_five_buys_v1=True, max_additions_v1=3)]
)
def test_ambiguous_young_cap_rejected(
    tmp_path: Path, engine: Path, changes: dict[str, object]
) -> None:
    job = plan_for([source(tmp_path, "gate", "A", [100, 101])], tmp_path / "invalid")
    job["buy_age_tp_study_v1"] = True
    job["configurations"][0].update(changes)
    assert "invalid young position" in run_failure(engine, job, tmp_path)
