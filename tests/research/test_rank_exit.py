"""Small exact LIMIT traces for an hourly loss of selection."""

from fractions import Fraction as F
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as runner
from tests.research.test_research_sweep_gap_policy import START, source
from tests.research.test_sweep_limit_orders import trades
from tests.research.test_sweep_portfolio_selection import (
    HOUR,
    binary,
    feature_file,
    observation,
    plan_for,
    result,
)

__all__ = ["binary"]


def fixture(
    path: Path, offsets: list[int], prices: list[float], modes: list[str], lower: int, grace: str
) -> tuple[dict[str, Any], str]:
    a = source(path, "bingx", "A", prices, offsets)
    b = source(path, "gate", "B", [100.0] * len(prices), offsets)
    present = observation(0.3)
    low = observation(0.01)
    absent = (0, 0, 0.0, 0, 0.0, 0.0, 0.0)
    features = feature_file(
        path / "features.bin",
        [a, b],
        {
            a["id"]: [{"top": present, "rank": low, "missing": absent}[m] for m in modes],
            b["id"]: [observation(0.1)] * len(modes),
        },
    )
    plan = plan_for([a, b], path / "run", features)
    plan["buy_age_tp_study_v1"] = True
    cfg = plan["configurations"][0]
    cfg["tp_pct"] = "8"
    if lower or grace != "cancel":
        cfg["rank_exit_v1"] = dict(lower_tp_points=lower, resting_buy=grace)
    return plan, a["id"]


@pytest.mark.parametrize(
    ("grace", "reason", "expected"),
    [
        ("cancel", "rank", 0),
        ("ranked", "rank", 1),
        ("ranked", "missing", 0),
        ("ranked_or_missing", "rank", 1),
        ("ranked_or_missing", "missing", 1),
    ],
)
def test_one_existing_buy_only(
    tmp_path: Path, binary: Path, grace: str, reason: str, expected: int
) -> None:
    plan, aid = fixture(
        tmp_path, [0, 1, 60, 61, 120], [100, 100, 45, 30, 20], ["top", reason, reason], 1, grace
    )
    row = result(binary, plan, tmp_path / "run")
    events = [e for e in trades(tmp_path / "run") if e["source_id"] == aid and e["side"] == "BUY"]
    assert [F(e["price"]) for e in events] == [100] + [90] * expected
    counts = row["rank_counts"]
    assert counts["retained_buy_fills"] == counts["offers"] == expected
    assert counts["missing_offers"] == (expected if reason == "missing" else 0)


@pytest.mark.parametrize(("price", "target", "offset"), [(107.5, 107, 1000), (111, 108, 0)])
def test_old_sell_sees_first_fresh_quote(
    tmp_path: Path, binary: Path, price: float, target: int, offset: int
) -> None:
    plan, aid = fixture(
        tmp_path, [0, 1, 60, 61], [100, 100, price, 120], ["top", "rank"], 1, "cancel"
    )
    row = result(binary, plan, tmp_path / "run")
    (sell,) = [e for e in trades(tmp_path / "run") if e["source_id"] == aid and e["side"] == "SELL"]
    assert (F(sell["price"]), sell["timestamp_ms"]) == (F(target), START + HOUR + offset)
    assert row["rank_counts"]["reduced_tp_closures"] == (target == 107)


def test_equal_and_return_to_top_keep_target(tmp_path: Path, binary: Path) -> None:
    plan, aid = fixture(
        tmp_path,
        [0, 60, 61, 120, 121, 122],
        [100, 100, 107, 107, 107, 107.5],
        ["top", "rank", "top"],
        1,
        "cancel",
    )
    row = result(binary, plan, tmp_path / "run")
    (sell,) = [e for e in trades(tmp_path / "run") if e["source_id"] == aid and e["side"] == "SELL"]
    assert (F(sell["price"]), sell["timestamp_ms"]) == (F(107), START + 122 * 60000)
    assert row["rank_counts"]["reduced_tp_closures"] == 1


def test_deadline_resume_and_new_average(tmp_path: Path, binary: Path) -> None:
    plan, aid = fixture(
        tmp_path,
        [0, 60, 61, 62, 120, 121],
        [100, 95, 86, 103, 88, 110],
        ["top", "rank", "rank"],
        2,
        "ranked",
    )
    full = result(binary, plan, tmp_path / "run")
    expected = trades(tmp_path / "run")
    old = [e for e in expected if e["source_id"] == aid]
    # (100+90)/2 * 1.06 with no intermediate price rounding.
    assert [F(e["price"]) for e in old] == [100, 90, F("100.7")]
    assert full["rank_counts"]["reduced_tp_closures"] == 1
    stopped, restored = tmp_path / "stopped", tmp_path / "restored"
    runner.engine_run(
        binary,
        dict(plan, output_dir=str(stopped / "engine"), stop_after_blocks=2),
        stopped,
        expected_codes=(3,),
    )
    restored.mkdir()
    resumed = runner.copy_checkpoint(binary, stopped, restored)
    assert result(binary, resumed, restored) == full
    assert trades(restored) == expected


@pytest.mark.parametrize("scope", ["exchange_tp_pct", "global_tp_pct"])
def test_scope_preempts_retained_buy(tmp_path: Path, binary: Path, scope: str) -> None:
    plan, aid = fixture(
        tmp_path, [0, 60, 61, 62], [100, 106, 44, 110], ["top", "rank"], 1, "ranked"
    )
    plan["configurations"][0][scope] = "2"
    row = result(binary, plan, tmp_path / "run")
    events = [e for e in trades(tmp_path / "run") if e["source_id"] == aid]
    assert [e["side"] for e in events] == ["BUY", "SELL"]
    assert events[-1]["exit_scope"] == ("global" if scope == "global_tp_pct" else "venue")
    assert (
        row["rank_counts"]["retained_buy_fills"] == row["rank_counts"]["reduced_tp_closures"] == 0
    )


def test_deadline_during_gap(tmp_path: Path, binary: Path) -> None:
    plan, aid = fixture(
        tmp_path, [0, 60, 120, 180], [100, 95, 45, 40], ["top", "rank", "rank", "rank"], 0, "ranked"
    )
    row = result(binary, plan, tmp_path / "run")
    assert [e["side"] for e in trades(tmp_path / "run") if e["source_id"] == aid] == ["BUY"]
    assert row["rank_counts"]["offers"] == 1 and row["rank_counts"]["retained_buy_fills"] == 0


@pytest.mark.parametrize(("mode", "fills"), [("ranked", 0), ("ranked_or_missing", 1)])
def test_missing_score_during_outstanding_hour(
    tmp_path: Path, binary: Path, mode: str, fills: int
) -> None:
    # Rank lost at 01:10. The next review at 02:00 precedes the 02:10 expiry.
    plan, aid = fixture(
        tmp_path, [0, 70, 120, 121], [100, 99, 45, 40], ["top", "rank", "missing"], 0, mode
    )
    row = result(binary, plan, tmp_path / "run")
    assert row["rank_counts"]["offers"] == 1
    assert row["rank_counts"]["retained_buy_fills"] == fills
    assert len([e for e in trades(tmp_path / "run") if e["source_id"] == aid]) == 1 + fills


@pytest.mark.parametrize(
    ("reason", "cross", "fills"),
    [("rank", 179, 1), ("rank", 180, 0), ("rank", 181, 0), ("missing", 179, 0)],
)
def test_two_hour_review_one_hour_buy(
    tmp_path: Path, binary: Path, reason: str, cross: int, fills: int
) -> None:
    plan, aid = fixture(
        tmp_path,
        [0, 60, 120, cross, 240],
        [100, 98, 95, 85, 85],
        ["top", "missing", reason, reason, reason],
        1,
        "ranked",
    )
    plan.update(selection_review_minutes=120, rank_review_120m_v1=True)
    row = result(binary, plan, tmp_path / "run")
    events = [e for e in trades(tmp_path / "run") if e["source_id"] == aid and e["side"] == "BUY"]
    assert [(e["timestamp_ms"] - START, F(e["price"])) for e in events] == (
        [(0, F(100))] + ([(cross * 60000, F(90))] if fills else [])
    )
    assert row["rank_counts"]["offers"] == int(reason == "rank")
    assert row["rank_counts"]["retained_buy_fills"] == fills
    if reason == "rank" and cross == 179:
        stopped, restored = tmp_path / "stopped", tmp_path / "restored"
        runner.engine_run(
            binary,
            dict(plan, output_dir=str(stopped / "engine"), stop_after_blocks=3),
            stopped,
            expected_codes=(3,),
        )
        restored.mkdir()
        resumed = runner.copy_checkpoint(binary, stopped, restored)
        assert result(binary, resumed, restored) == row
        assert trades(restored) == trades(tmp_path / "run")


def test_two_hour_rank_exit_needs_explicit_policy(tmp_path: Path, binary: Path) -> None:
    plan, _ = fixture(tmp_path, [0, 60, 120], [100, 99, 85], ["top", "top", "rank"], 0, "ranked")
    ex = runner.engine_run(
        binary, dict(plan, selection_review_minutes=120), tmp_path / "run", expected_codes=(1, 2)
    )
    assert ex["exit_code"] != 0
    assert "rank exit requires" in (tmp_path / "run" / "stderr.log").read_text()
