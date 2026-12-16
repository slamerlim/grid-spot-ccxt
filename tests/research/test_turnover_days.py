from datetime import UTC, datetime
from fractions import Fraction as F
from itertools import product
from pathlib import Path
from typing import Any

import pytest

from scripts import research_sweep as runner
from scripts.run_turnover_days import TRAIN_MONTHS, configuration, depth_cases, next_two
from scripts.tp_adaptive_panel import DAY_MS
from scripts.turnover_days import frontier, open_inventory, ranking, score, source_days
from tests.research.test_research_sweep_gap_policy import START, source
from tests.research.test_sweep_limit_orders import trades
from tests.research.test_sweep_portfolio_selection import binary, plan_for, result

__all__ = ["binary"]


def path(rp: int, days: int) -> dict[str, Any]:
    return {
        o: [
            dict(
                month=m,
                rp=str(rp + i),
                peak="100",
                opening="0",
                purchases=["10"] * 7,
                closing=["1"] * 7,
                cost_ms=[str(days * 10 * DAY_MS)] * 7,
                buys=[1] * 7,
                sells=[1] * 7,
                records=[4] * 7,
                observed_days=[7] * 7,
                trade_days=[[1, 2] for _ in range(7)],
            )
            for i, m in enumerate(TRAIN_MONTHS)
        ]
        for o in ("ohlc", "olhc")
    }


def test_turnover_activity_and_fold_exposure() -> None:
    p = path(9, 4)
    for o in p:
        for m in p[o]:
            m["records"][6] = 0
            m["trade_days"][6] = [0, 0]
            m["observed_days"][6] = 0
            m["buys"][6] = m["sells"][6] = 0
            m["trade_days"][1] = [1, 1]
        p[o][1]["opening"] = "7"
    s = score(p, 1, 2)
    assert F(s["rp"]) == 10 and s["goal"] and F(s["day_share"]) == F(1, 3)
    a = s["orders"]["ohlc"]
    assert F(a["invested"]) == 77 and F(a["closed_principal"]) == 70
    assert F(a["holding"]) == F(280, 77) and F(a["margin_pct"]) * F(a["monthly_turnover"]) == 10
    assert a["venue_days"]["xt"]["available"] == 0 and a["venue_days"]["bingx"]["active"] == 2
    assert a["venue_days"]["bitfinex"]["active"] == 1
    ages = open_inventory(
        [dict(cost="2", entry_ms=0, venue="gate"), dict(cost="1", entry_ms=DAY_MS, venue="gate")],
        2 * DAY_MS,
    )
    assert F(ages["total"]["position_age_days"]) == F(5, 3) and ages["gate"]["oldest_days"] == "2"
    assert ages["xt"]["position_age_days"] is None


def test_first_year_adaptive_design_and_deduplicated_depths() -> None:
    configs = [configuration(c, k, g) for c, k, g in product((8, 5), (10, 11, 12), (4, 5))]
    initial = [
        configuration(c, k, g)["id"]
        for c, k, g in [(8, 10, 5), (5, 12, 4), (8, 10, 4), (5, 12, 5), (8, 11, 5), (5, 11, 4)]
    ]
    st = dict(matrix=configs, depths=[40, 45], seed=42, controls={k: {} for k in initial[:2]})
    hist = {c["id"]: path(i + 20, 13 - i) for i, c in enumerate(configs)}
    prefix = {k: hist[k] for k in initial}
    for _ in range(3):
        d = next_two(st, prefix)
        assert "hierarchical" in d["method"] and next_two(st, prefix) == d
        for cfg in d["configurations"]:
            assert cfg["id"] not in prefix
            prefix[cfg["id"]] = hist[cfg["id"]]
    result = depth_cases(st, prefix)
    assert len(prefix) == 12 and result["anchors"] == [configs[-1]["id"]]
    assert [c["grid_depth_pct"] for c in result["configurations"]] == ["40", "45"]
    hist[initial[0]]["ohlc"][4]["month"] = "2026-02"
    with pytest.raises(ValueError, match="first-year"):
        depth_cases(st, hist)


def test_minimum_day_share_and_holding_form_frontier() -> None:
    def row(rp: str, days: str, share: str, active: int = 150) -> dict[str, Any]:
        return dict(
            rp=rp,
            days=days,
            day_share=share,
            active=active,
            possible=150,
            goal=F(rp) >= 10 and active == 150,
        )

    scores = dict(
        fast=row("10", "5", "1/4"),
        wide=row("11", "7", "3/4"),
        slow=row("10", "8", "1/5"),
        missing=row("20", "1", "1", 149),
    )
    assert frontier(scores) == ["fast", "wide"] and ranking(scores)[0] == "fast"


def test_utc_days_and_checkpoint(tmp_path: Path, binary: Path) -> None:
    sources = [
        source(
            tmp_path,
            "bingx",
            "A",
            [100, 99, 80, 150, 100, 99, 140],
            [0, 1, 1440, 31 * 1440 - 1, 31 * 1440, 31 * 1440 + 1, 34 * 1440],
        ),
        source(tmp_path, "gate", "B", [100, 99, 85], [0, 1, 34 * 1440]),
    ]
    days = source_days(sources, START, START + 35 * DAY_MS)
    assert days["records"]["bingx"][0] == [2, 1] + [0] * 28 + [1]
    assert days["records"]["bingx"][1] == [2, 0, 0, 1]
    assert days["records"]["gate"][1] == [0, 0, 0, 1]
    plain = plan_for(sources, tmp_path / "plain", top_k=None)
    plain["record_monthly_holding_v1"] = True
    baseline = result(binary, plain, tmp_path / "plain")
    tagged = dict(plain, output_dir=str(tmp_path / "daily/engine"), record_trade_days_v1=True)
    actual = result(binary, tagged, tmp_path / "daily")
    events = trades(tmp_path / "daily")
    assert events == trades(tmp_path / "plain")
    expected: dict[int, list[list[int]]] = {}
    for e in events:
        t = datetime.fromtimestamp(e["timestamp_ms"] // 1000, UTC)
        month = int(t.replace(day=1, hour=0, minute=0, second=0).timestamp()) * 1000
        scope = ["bingx", "gate"].index(e["source_id"].split(":")[0])
        expected.setdefault(month, [[0, 0], [0, 0]])[scope][["BUY", "SELL"].index(e["side"])] |= (
            1 << (t.day - 1)
        )
    assert len(expected) == 2 and any(e["side"] == "SELL" for e in events)
    assert (START + 31 * DAY_MS) in expected

    def financial(frame: dict[str, Any]) -> dict[str, Any]:
        return dict(
            frame,
            aggregate_cycles={
                k: v for k, v in frame["aggregate_cycles"].items() if k != "monthly_trade_days_v1"
            },
        )

    assert financial(actual) == baseline
    assert dict(actual["aggregate_cycles"]["monthly_trade_days_v1"]) == expected
    stopped, resumed = tmp_path / "stopped", tmp_path / "resumed"
    runner.engine_run(
        binary,
        dict(tagged, output_dir=str(stopped / "engine"), stop_after_blocks=3),
        stopped,
        expected_codes=(3,),
    )
    resumed.mkdir()
    assert result(binary, runner.copy_checkpoint(binary, stopped, resumed), resumed) == actual
    assert trades(resumed) == events
